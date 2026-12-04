"""Cloudflare WARP control.

WARP runs in proxy mode, so it never touches the machine's routing table and
Chromium reaches it as an ordinary SOCKS5 proxy. Every account gets a fresh
registration: an exit starts collecting Turnstile after a signup or two, so
rotation is per account.

``Warp.clean`` is the cheap gate: ask the site's own precheck whether this
exit needs a captcha. One request, no browser, no signup spent.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from typing import Any

import httpx

STATUS_RE = re.compile(r"Status update:\s*(\w+)")


class WarpError(RuntimeError):
    """WARP itself is unhealthy or refused to change identity."""


def parse_status(output: str) -> str:
    """Read the daemon state out of ``warp-cli status``."""
    match = STATUS_RE.search(output)
    return match.group(1).lower() if match else "unknown"


def parse_precheck(payload: str) -> bool:
    """Map the precheck body to 'needs captcha'. Unreadable means yes."""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return True
    if not isinstance(data, dict):
        return True
    return bool(data.get("needCaptcha", True))


class Warp:
    """Thin wrapper over the WARP CLI plus exit-IP checks through its proxy."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.warp = cfg["warp"]
        self.timeouts = cfg["timeouts"]
        self.site = cfg["site"].rstrip("/")
        self.proxy = self.warp["proxy"]
        self.headers = {"User-Agent": cfg["user_agent"]}

    def cli(self, *args: str, timeout: float = 60.0) -> str:
        """Run one warp-cli command; WARP prints its answer to either stream."""
        proc = subprocess.run(
            [self.warp["cli"], "--accept-tos", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return f"{proc.stdout or ''}{proc.stderr or ''}".strip()

    def status(self) -> str:
        return parse_status(self.cli("status"))

    def connect(self) -> None:
        self.cli("connect")

    def disconnect(self) -> None:
        self.cli("disconnect")

    def _client(self) -> httpx.Client:
        return httpx.Client(
            proxy=self.proxy,
            timeout=self.timeouts["warp_ip"],
            trust_env=False,
            headers=self.headers,
        )

    def exit_ip(self, timeout: float | None = None) -> str:
        """The public address this machine presents through WARP."""
        try:
            with httpx.Client(
                proxy=self.proxy,
                timeout=timeout or self.timeouts["warp_ip"],
                trust_env=False,
                headers=self.headers,
            ) as client:
                body = client.get(self.warp["ip_service"]).json()
        except (httpx.HTTPError, ValueError) as exc:
            raise WarpError(f"proxy unreachable: {type(exc).__name__}") from exc
        return str(body.get("ip", "")) if isinstance(body, dict) else ""

    def ensure(self) -> None:
        """Bring the daemon up and prove the proxy answers."""
        if self.status() != "connected":
            self.connect()
        for _ in range(int(self.warp["boot_attempts"])):
            try:
                self.exit_ip(timeout=self.timeouts["warp_ip"] / 2)
                return
            except WarpError:
                time.sleep(self.warp["boot_poll"])
        raise WarpError("WARP did not come up")

    def rotate(self) -> str:
        """Delete the registration, make a new one, return the new exit IP."""
        try:
            previous = self.exit_ip(timeout=self.timeouts["precheck"])
        except WarpError:
            previous = ""
        self.disconnect()
        self.cli("registration", "delete")
        self.cli("registration", "new", timeout=90.0)
        self.connect()
        time.sleep(self.warp["rotate_settle"])

        deadline = time.time() + self.timeouts["warp_rotate"]
        latest = ""
        while time.time() < deadline:
            try:
                latest = self.exit_ip(timeout=self.timeouts["precheck"])
                if latest and latest != previous:
                    return latest
            except WarpError:
                latest = latest or ""
            time.sleep(self.warp["rotate_poll"])
        raise WarpError(f"rotation gave no new exit (last={latest or 'none'})")

    def needs_captcha(self) -> bool:
        """Ask the site's precheck about this exit."""
        url = f"{self.site}{self.cfg['precheck_path']}"
        try:
            with self._client() as client:
                reply = client.get(url)
        except httpx.HTTPError as exc:
            raise WarpError(f"precheck failed: {type(exc).__name__}") from exc
        return parse_precheck(reply.text)

    def clean(self) -> str:
        """Rotate until the precheck says this exit can sign up unaided."""
        self.ensure()
        latest = ""
        for attempt in range(1, int(self.warp["attempts"]) + 1):
            try:
                if not self.needs_captcha():
                    return self.exit_ip()
            except WarpError:
                pass
            latest = self.rotate()
            print(f"    warp: rotated ({attempt}) -> {latest}", flush=True)
        raise WarpError(
            f"no clean exit after retries (last={latest or 'none'})"
        )
