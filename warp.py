"""Cloudflare WARP control.

WARP runs in proxy mode, so it never touches the machine's routing table and
Chromium reaches it as an ordinary SOCKS5 proxy. Every account gets a fresh
registration: an exit starts collecting Turnstile after a signup or two, so
rotation is per account.

``Warp.clean`` is the cheap gate: ask the site's own precheck whether this
exit needs a captcha. One request, no browser, no signup spent.
"""

from __future__ import annotations

import re
import subprocess
import time
from typing import Any

import httpx

import config as app_config
import th

LOG_PREFIX = "    warp:"

STATUS_RE = re.compile(r"Status update:\s*(\w+)")


class WarpError(RuntimeError):
    """WARP itself is unhealthy or refused to change identity."""


def parse_status(output: str) -> str:
    """Read the daemon state out of ``warp-cli status``."""
    match = STATUS_RE.search(output)
    return match.group(1).lower() if match else "unknown"


def parse_precheck(payload: str) -> bool:
    """Map the precheck body to 'needs captcha'. Unreadable means yes."""
    return bool((th.json_object(payload) or {}).get("needCaptcha", True))


class Warp:
    """Thin wrapper over the WARP CLI plus exit-IP checks through its proxy."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        """Hold the proxy, the CLI handle and the user agent the site sees."""
        self.cfg = cfg
        self.warp = cfg["warp"]
        self.proxy = self.warp["proxy"]
        self.headers = {"User-Agent": cfg["user_agent"]}

    def cli(
        self, *args: str, timeout: float | None = None, must: bool = False
    ) -> str:
        """Run one warp-cli command; WARP prints its answer to either stream.

        ``must`` is for commands whose failure is fatal. It stays off for
        ``registration delete``, which refuses when nothing is registered.
        """
        try:
            proc = subprocess.run(
                [self.warp["cli"], "--accept-tos", *args],
                capture_output=True,
                text=True,
                timeout=timeout or self.warp["timeout_cli"],
                check=False,
            )
        except OSError as exc:
            raise WarpError(f"{self.warp['cli']} not runnable: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise WarpError(f"warp-cli {' '.join(args)} timed out") from exc
        out = f"{proc.stdout or ''}{proc.stderr or ''}".strip()
        if must and proc.returncode:
            command = " ".join(args)
            said = out[: app_config.ERROR_CHARS]
            raise WarpError(
                f"warp-cli {command} exited {proc.returncode}: {said}"
            )
        return out

    def status(self) -> str:
        """Daemon state as one lowercase word."""
        return parse_status(self.cli("status"))

    def connect(self) -> None:
        """Ask the daemon to bring the tunnel up."""
        self.cli("connect")

    def disconnect(self) -> None:
        """Ask the daemon to drop the tunnel before re-registering."""
        self.cli("disconnect")

    def _client(self, timeout: float | None = None) -> httpx.Client:
        """Client that always exits through WARP and ignores shell proxies."""
        return httpx.Client(
            proxy=self.proxy,
            timeout=timeout or self.warp["timeout_ip"],
            trust_env=False,
            headers=self.headers,
        )

    def exit_ip(self, timeout: float | None = None) -> str:
        """The public address this machine presents through WARP."""
        try:
            with self._client(timeout) as client:
                body = client.get(self.warp["ip_service"]).json()
        except (httpx.HTTPError, ValueError) as exc:
            raise WarpError(f"proxy unreachable: {type(exc).__name__}") from exc
        ip = body.get("ip") if isinstance(body, dict) else None
        if not ip:
            raise WarpError("exit address service gave no address")
        return str(ip)

    def ensure(self) -> None:
        """Bring the daemon up and prove the proxy answers."""
        if self.status() != "connected":
            self.connect()
        for _ in range(int(self.warp["boot_attempts"])):
            try:
                self.exit_ip(timeout=self.warp["timeout_probe"])
                return
            except WarpError:
                time.sleep(self.warp["boot_poll"])
        raise WarpError("WARP did not come up")

    def rotate(self) -> str:
        """Delete the registration, make a new one, return the new exit IP."""
        try:
            previous = self.exit_ip(timeout=self.warp["timeout_precheck"])
        except WarpError:
            previous = ""
        self.disconnect()
        self.cli("registration", "delete")
        self.cli(
            "registration",
            "new",
            timeout=self.warp["timeout_register"],
            must=True,
        )
        self.connect()
        time.sleep(self.warp["rotate_settle"])
        return self._await_new_exit(previous)

    def _await_new_exit(self, previous: str) -> str:
        """Poll until the exit differs from ``previous`` or the clock drains."""
        deadline = time.time() + self.warp["timeout_rotate"]
        latest = ""
        while time.time() < deadline:
            try:
                latest = self.exit_ip(timeout=self.warp["timeout_precheck"])
            except WarpError:
                latest = latest or ""
            else:
                if latest and latest != previous:
                    return latest
            time.sleep(self.warp["rotate_poll"])
        raise WarpError(f"rotation gave no new exit (last={latest or 'none'})")

    def needs_captcha(self) -> bool:
        """Ask the site's precheck about this exit."""
        try:
            with self._client(timeout=self.warp["timeout_precheck"]) as client:
                reply = client.get(app_config.url(self.cfg, "precheck_path"))
        except httpx.HTTPError as exc:
            raise WarpError(f"precheck failed: {type(exc).__name__}") from exc
        return parse_precheck(reply.text)

    def clean(self) -> str:
        """Rotate until the precheck says this exit can sign up unaided."""
        self.ensure()
        latest = ""
        attempts = int(self.warp["attempts"])
        for attempt in range(1, attempts + 1):
            try:
                if self.needs_captcha():
                    raise WarpError("precheck wants a captcha")
                return self.exit_ip()
            except WarpError as exc:
                print(f"{LOG_PREFIX} {attempt}/{attempts}: {exc}", flush=True)
            if attempt == attempts:
                break
            latest = self.rotate()
            print(f"{LOG_PREFIX} rotated ({attempt}) -> {latest}", flush=True)
        raise WarpError(
            f"{attempts} exits all wanted a captcha (last={latest or 'none'})"
        )
