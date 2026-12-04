"""Token Harbor account + key farmer.

One account at a time, on purpose: WARP exposes a single exit, and their
signup scoring starts asking for Turnstile after a signup or two from the same
address, so a fresh registration per account is what keeps the run clean.

Per account: WARP rotate -> precheck gate -> signup -> press Verify email
twice -> confirmation link from the inbox -> confirm -> enable free models ->
mint key -> validate against ``/v1/models`` -> ledger + keys file.

Usage:
    python farm.py                  # count from config.json
    python farm.py --100            # 100 accounts
    python farm.py --20 --headed    # watch it work
    python farm.py --100 --keep-warp

Exit codes: 0 every account produced a live key, 1 anything less, 2 bad config.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

import config as app_config
import mailboxes
import th
import warp

LOG = logging.getLogger("farm")

# Files holding account passwords, epins and live keys stay owner-only.
PRIVATE_MODE = 0o600


def count_flag(argv: list[str]) -> tuple[int | None, list[str]]:
    """Accept ``--100`` as shorthand for ``--count 100``."""
    count, rest = None, []
    for arg in argv:
        match = re.fullmatch(r"--(\d+)", arg)
        if match:
            count = int(match.group(1))
        else:
            rest.append(arg)
    return count, rest


def key_tail(rec: dict[str, Any]) -> str:
    """Last four digits of a key, or the failure reason."""
    tail = rec.get("last4")
    if tail:
        return f"..{tail}"
    return rec.get("reason") or "?"


def models_from(payload: Any) -> list[dict[str, Any]] | None:
    """Model rows out of the API body; ``None`` when the shape is wrong."""
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


def is_free(model: dict[str, Any]) -> bool:
    """Free-route model: the tier says so, or the flag does."""
    tier = str(model.get("tier", "")).lower()
    return tier in ("free", "low") or model.get("free") is True


def compact(rec: dict[str, Any]) -> dict[str, Any]:
    """What the ledger keeps of an attempt a retry replaced.

    The account exists on the site even though the attempt failed, so its
    password and epin stay beside the address: without them it cannot be
    opened again.
    """
    fields = ("email", "password", "epin", "reason")
    return {name: rec[name] for name in fields if rec.get(name)}


def owner_only(path: Path) -> None:
    """Owner-only mode; Windows ignores the bits, POSIX does not."""
    try:
        path.chmod(PRIVATE_MODE)
    except OSError as exc:
        LOG.warning("could not tighten %s: %s", path.name, type(exc).__name__)


def requested_count(
    shorthand: int | None, explicit: int | None, default: Any
) -> int:
    """Count from ``--100``, ``--count`` or config; two flags is a mistake."""
    if shorthand is not None and explicit is not None:
        raise app_config.ConfigError("give --100 or --count, not both")
    chosen = shorthand if shorthand is not None else explicit
    return app_config.positive(default if chosen is None else chosen, "count")


class Farm:
    """Serial farmer; one key per account or a recorded failure."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        """Resolve the output folder and wire the browser, WARP and inbox."""
        self.cfg = cfg
        self.out = Path(cfg["out_dir"])
        self.out.mkdir(parents=True, exist_ok=True)
        self.ledger = self.out / cfg["paths"]["ledger"]
        self.keys_file = self.out / cfg["paths"]["keys"]
        self.client = th.TokenHarbor(cfg)
        self.warp = warp.Warp(cfg)
        self.rotate_each = bool(cfg["warp"]["rotate_each"])
        self.keys = 0
        self.misses = 0
        self._held: tuple[Any, Any, dict[str, Any]] | None = None

    async def validate(self, key: str) -> dict[str, Any]:
        """A key only counts if the API answers with it.

        The check goes through the same WARP exit the signup used; asking from
        the machine's own address is the one place the rotation must not leak.
        """
        url = app_config.url(self.cfg, "models_path")
        try:
            async with httpx.AsyncClient(
                proxy=self.cfg["warp"]["proxy"],
                timeout=self.cfg["timeouts"]["page"],
                trust_env=False,
            ) as client:
                reply = await client.get(
                    url, headers={"Authorization": f"Bearer {key}"}
                )
                if reply.status_code != 200:
                    return {"live": False, "status": reply.status_code}
                payload = reply.json()
        except (httpx.HTTPError, ValueError) as exc:
            return {"live": False, "reason": type(exc).__name__}
        rows = models_from(payload) or []
        return {
            "live": True,
            "status": 200,
            "models": len(rows),
            "free_models": sum(1 for row in rows if is_free(row)),
        }

    async def exit_for_account(self) -> str:
        """Fresh WARP identity per account, unless the run says otherwise."""
        if self.rotate_each:
            await asyncio.to_thread(self.warp.rotate)
        return await asyncio.to_thread(self.warp.clean)

    async def attempt(self, browser: Any, idx: int) -> dict[str, Any]:
        """One pass over the whole flow; returns the record either way."""
        rec: dict[str, Any] = {
            "idx": idx,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        box = mailboxes.make(self.cfg)
        rec.update(
            email=box.address,
            password=th.password(self.cfg["password"]),
            label=th.label(self.cfg["label_prefix"]),
            epin=box.epin,
        )

        try:
            rec["exit"] = await self.exit_for_account()
        except warp.WarpError as exc:
            rec["reason"] = f"warp:{exc}"
            return rec
        await self._browse(browser, rec, box)
        return rec

    async def _browse(
        self, browser: Any, rec: dict[str, Any], box: Any
    ) -> None:
        """Browser phase; a broken page records a miss, never ends the run."""
        ctx = None
        try:
            ctx = await self.client.new_context(
                browser, self.cfg["warp"]["proxy"]
            )
            page = await ctx.new_page()
            await self._activate(page, rec, box)
        except (PlaywrightError, OSError) as exc:
            rec["reason"] = (
                f"{type(exc).__name__}: {str(exc)[: app_config.ERROR_CHARS]}"
            )
        finally:
            if ctx is not None:
                await self._park(ctx, rec, box)

    async def _park(self, ctx: Any, rec: dict[str, Any], box: Any) -> None:
        """Keep a keyed context until its ledger row lands, else close it."""
        if rec.get("key"):
            self._held = (ctx, box, rec)
        else:
            await self._close(ctx)

    async def _flush_state(self) -> None:
        """Save the held session and close it; called after the ledger row."""
        held, self._held = self._held, None
        if held is None:
            return
        ctx, box, rec = held
        try:
            await self._save_state(ctx, rec, box)
        finally:
            await self._close(ctx)

    async def _drop_held(self) -> None:
        """Close a context the run never got far enough to record."""
        held, self._held = self._held, None
        if held is not None:
            await self._close(held[0])

    async def _close(self, ctx: Any) -> None:
        """Close the context without a close error replacing the real reason."""
        try:
            await ctx.close()
        except (PlaywrightError, OSError) as exc:
            LOG.warning("context did not close: %s", type(exc).__name__)

    async def _save_state(
        self, ctx: Any, rec: dict[str, Any], box: Any
    ) -> None:
        """Keep the browser session for an account that produced a key."""
        if not rec.get("key"):
            return
        suffix = self.cfg["paths"]["state_suffix"]
        local = box.address.replace("@", "_at_")
        path = self.out / f"{local}{suffix}"
        try:
            await ctx.storage_state(path=str(path))
        except (PlaywrightError, OSError) as exc:
            LOG.warning("state not saved for %s: %s", box.address, exc)
            return
        owner_only(path)
        rec["state_file"] = str(path)

    async def _activate(self, page: Any, rec: dict[str, Any], box: Any) -> None:
        """Signup through confirmation; each step records its own outcome."""
        signup = await self.client.signup(page, rec["email"], rec["password"])
        rec["signup"] = signup
        if not signup["ok"]:
            rec["reason"] = signup["reason"]
            return

        presses = await self.client.request_verification_mail(page)
        rec["verify_presses"] = presses
        if not any(presses):
            rec["reason"] = "no-verify-button"
            return

        try:
            link = await box.wait_for_link(
                self.cfg["site"],
                self.cfg["timeouts"]["mail_wait"],
                self.cfg["timeouts"]["mail_poll"],
            )
        except mailboxes.POLL_ERRORS as exc:
            rec["reason"] = f"mail:{mailboxes.poll_reason(exc)}"
            return
        if not link:
            rec["reason"] = "no-confirmation-mail"
            return

        confirm = await self.client.confirm_email(page, link)
        rec["confirmed"] = confirm["ok"]
        if not confirm["ok"]:
            rec["reason"] = f"confirm:{confirm.get('reason')}"
            return
        await self._mint(page, rec)

    async def _mint(self, page: Any, rec: dict[str, Any]) -> None:
        """Free models on, key out, key proved against the live API."""
        free = await self.client.enable_free_models(page)
        rec["free_models_enabled"] = free["ok"]
        rec["privacy"] = free.get("state")
        if not free["ok"]:
            rec["reason"] = f"free-models-{free['how']}"
            return

        mint = await self.client.create_key(page, rec["label"])
        rec.update(
            key=mint.get("key"),
            key_id=mint.get("key_id"),
            last4=mint.get("last4"),
        )
        if not mint["ok"]:
            rec["reason"] = f"key-mint-{mint['status']}"
            return

        rec.update(await self.validate(rec["key"]))
        if rec.get("live"):
            return
        # No status means the check never reached the API: the key is
        # unproven, not refused, and the record has to say which.
        rec["reason"] = (
            "key-dead-on-arrival" if "status" in rec else "key-unverified"
        )

    def _open_batch(self) -> None:
        """Start a fresh keys file; the ledger keeps every run's history.

        One file per run, or it fills with tokens nobody reads. Anything an
        operator wants to keep from an earlier run is in the ledger.
        """
        self.keys_file.write_text("", encoding="utf-8")
        owner_only(self.keys_file)
        self.keys = 0
        self.misses = 0

    def record(self, rec: dict[str, Any]) -> None:
        """Append to the ledger, then to the keys file when it earned it."""
        good = bool(rec.get("key")) and rec.get("live") is True
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + "\n")
        owner_only(self.ledger)
        if good:
            with self.keys_file.open("a", encoding="utf-8") as handle:
                handle.write(rec["key"] + "\n")
            owner_only(self.keys_file)
            self.keys += 1
        else:
            self.misses += 1
        done = self.keys + self.misses
        state = "ok  " if good else "fail"
        print(
            f"[{done:>3}] {state} {key_tail(rec):<8} {rec.get('email', '-')}",
            flush=True,
        )

    async def run(self) -> int:
        """Walk the requested count and return the process exit code."""
        count = int(self.cfg["count"])
        retries = int(self.cfg["retries"])
        print(
            f"farm: {count} accounts | proxy {self.cfg['warp']['proxy']} | "
            f"rotate_each={self.rotate_each}",
            flush=True,
        )
        started = time.time()
        # Before the browser: the file means "what this run minted", so a run
        # that dies at launch leaves it empty, not last run's keys.
        self._open_batch()
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=bool(self.cfg["headless"]),
                args=list(self.cfg["browser_args"]),
            )
            try:
                for idx in range(count):
                    rec = await self._with_retries(browser, idx, retries)
                    self.record(rec)
                    await self._flush_state()
            finally:
                await self._drop_held()
                await browser.close()
        self._summary(started, count)
        return self.exit_code()

    async def _with_retries(
        self, browser: Any, idx: int, retries: int
    ) -> dict[str, Any]:
        """Retry an account until a key comes back or the budget runs out.

        A mint stops the loop even when the check could not confirm it: the
        account already carries a key the site counts, and spending another
        account on a network blip loses both. The failed attempt rides along in
        ``earlier`` with the credentials that still open it.
        """
        earlier: list[dict[str, Any]] = []
        rec: dict[str, Any] = {}
        for attempt in range(1, retries + 1):
            rec = await self.attempt(browser, idx)
            rec["attempt"] = attempt
            if earlier:
                rec["earlier"] = earlier
            if rec.get("key") or attempt == retries:
                return rec
            earlier.append(compact(rec))
            LOG.info(
                "retry %s/%s after %s", attempt, retries, rec.get("reason")
            )
            await asyncio.sleep(self.cfg["timeouts"]["retry_backoff"] * attempt)
        return rec

    def exit_code(self) -> int:
        """Zero only when every account in the batch produced a live key."""
        return 0 if self.keys and not self.misses else 1

    def _summary(self, started: float, count: int) -> None:
        """Timing and totals, printed once the batch ends."""
        spent = time.time() - started
        rate = count / spent * 60 if spent else 0.0
        print(f"\nkeys: {self.keys}/{count} -> {self.keys_file}")
        print(f"time: {spent / 60:.1f} min ({rate:.1f} acct/min)")
        if self.misses:
            print(f"misses: {self.misses} - reasons in {self.ledger}")


def build_parser() -> argparse.ArgumentParser:
    """CLI flags; count also accepts the ``--100`` shorthand upstream."""
    parser = argparse.ArgumentParser(description="Token Harbor key farmer")
    parser.add_argument("--config", default=app_config.CONFIG_FILE)
    parser.add_argument("--count", type=int)
    screen = parser.add_mutually_exclusive_group()
    screen.add_argument("--headed", dest="headless", action="store_false")
    screen.add_argument("--headless", dest="headless", action="store_true")
    # Without this, the first action's default (True) always wins and the
    # config file never gets a say in headless.
    screen.set_defaults(headless=None)
    parser.add_argument(
        "--keep-warp",
        action="store_true",
        help="only rotate when the precheck asks for a captcha",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse flags, load config, run the batch; 2 means bad config."""
    shorthand, rest = count_flag(argv if argv is not None else sys.argv[1:])
    args = build_parser().parse_args(rest)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = app_config.load(args.config)
        cfg["count"] = requested_count(shorthand, args.count, cfg["count"])
    except app_config.ConfigError as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 2
    if args.headless is not None:
        cfg["headless"] = args.headless
    if args.keep_warp:
        cfg["warp"]["rotate_each"] = False
    return asyncio.run(Farm(cfg).run())


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
