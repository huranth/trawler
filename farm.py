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


def count_flag(argv: list[str]) -> tuple[int | None, list[str]]:
    """Accept ``--100`` as shorthand for ``--count 100``."""
    count, rest = None, []
    for arg in argv:
        match = re.fullmatch(r"--(\d{1,4})", arg)
        if match:
            count = int(match.group(1))
        else:
            rest.append(arg)
    return count, rest


def short_key(key: str) -> str:
    """Readable key stub for the progress line; never the whole secret."""
    return f"{key[:14]}..{key[-4:]}" if key else ""


class Farm:
    """Serial farmer; one key per account or a recorded failure."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.out = Path(cfg["out_dir"])
        self.out.mkdir(parents=True, exist_ok=True)
        self.ledger = self.out / "ledger.jsonl"
        self.keys_file = self.out / "keys.txt"
        self.client = th.TokenHarbor(cfg)
        self.warp = warp.Warp(cfg)
        self.rotate_each = bool(cfg["warp"]["rotate_each"])
        self.keys = 0
        self.misses = 0

    async def validate(self, key: str) -> dict[str, Any]:
        """A key only counts if the API answers with it."""
        url = f"{self.cfg['site'].rstrip('/')}{self.cfg['api']['models_path']}"
        timeout = self.cfg["timeouts"]["page"]
        try:
            async with httpx.AsyncClient(
                timeout=timeout, trust_env=False
            ) as client:
                reply = await client.get(
                    url, headers={"Authorization": f"Bearer {key}"}
                )
                if reply.status_code != 200:
                    return {"live": False, "status": reply.status_code}
                models = reply.json().get("data") or []
        except (httpx.HTTPError, ValueError) as exc:
            return {"live": False, "reason": type(exc).__name__}
        free = [
            model.get("id")
            for model in models
            if str(model.get("tier", "")).lower() in ("free", "low")
            or model.get("free") is True
        ]
        return {
            "live": True,
            "status": 200,
            "models": len(models),
            "free_models": len(free),
        }

    async def exit_for_account(self) -> str:
        """Fresh WARP identity per account, unless the run says otherwise."""
        if self.rotate_each:
            await asyncio.to_thread(self.warp.rotate)
        return await asyncio.to_thread(self.warp.clean)

    async def attempt(self, browser: Any, idx: int) -> dict[str, Any]:
        """One pass over the whole flow; returns the record either way."""
        cfg = self.cfg
        rec: dict[str, Any] = {
            "idx": idx,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        try:
            rec["exit"] = await self.exit_for_account()
        except warp.WarpError as exc:
            return {**rec, "reason": f"warp:{exc}"}

        box = mailboxes.make(cfg)
        rec.update(
            email=box.address,
            password=th.password(cfg["password"]),
            label=th.label(cfg["label_prefix"]),
        )
        if hasattr(box, "epin"):
            rec["epin"] = box.epin

        ctx = await self.client.new_context(browser, cfg["warp"]["proxy"])
        try:
            page = await ctx.new_page()
            await self._activate(page, rec, box)
        except (PlaywrightError, OSError) as exc:
            rec["reason"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        finally:
            await self._save_state(ctx, rec, box)
            await ctx.close()
        return rec

    async def _save_state(
        self, ctx: Any, rec: dict[str, Any], box: Any
    ) -> None:
        if not rec.get("key"):
            return
        path = self.out / f"{box.address.replace('@', '_at_')}.state.json"
        try:
            await ctx.storage_state(path=str(path))
        except (PlaywrightError, OSError) as exc:
            LOG.warning("state not saved for %s: %s", box.address, exc)
            return
        rec["state_file"] = str(path)

    async def _activate(self, page: Any, rec: dict[str, Any], box: Any) -> None:
        """Signup through key mint; every step records its own outcome."""
        signup = await self.client.signup(page, rec["email"], rec["password"])
        rec["signup"] = signup
        if not signup["ok"]:
            rec["reason"] = signup["reason"]
            return

        rec["verify_presses"] = await self.client.request_verification_mail(
            page
        )
        link = await box.wait_for_link(
            self.cfg["site"],
            self.cfg["timeouts"]["mail_wait"],
            self.cfg["timeouts"]["mail_poll"],
        )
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
        if not rec.get("live"):
            rec["reason"] = "key-dead-on-arrival"

    def record(self, rec: dict[str, Any]) -> None:
        """Append to the ledger, then to the keys file when it earned it."""
        good = bool(rec.get("key")) and rec.get("live") is True
        with self.ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(rec) + "\n")
        if good:
            with self.keys_file.open("a", encoding="utf-8") as handle:
                handle.write(rec["key"] + "\n")
            self.keys += 1
        else:
            self.misses += 1
        done = self.keys + self.misses
        state = "ok  " if good else "fail"
        detail = short_key(rec.get("key") or "") or rec.get("reason", "?")
        print(f"[{done:>3}] {state} {detail:<24} {rec['email']}", flush=True)

    async def run(self) -> int:
        """Walk the requested count and return the process exit code."""
        count = app_config.positive(self.cfg["count"], "count")
        retries = app_config.positive(self.cfg["retries"], "retries")
        print(
            f"farm: {count} accounts | proxy {self.cfg['warp']['proxy']} | "
            f"rotate_each={self.rotate_each}",
            flush=True,
        )
        started = time.time()
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=bool(self.cfg["headless"]),
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
            )
            try:
                for idx in range(count):
                    self.record(await self._with_retries(browser, idx, retries))
            finally:
                await browser.close()
        self._summary(started, count)
        return self.exit_code()

    async def _with_retries(
        self, browser: Any, idx: int, retries: int
    ) -> dict[str, Any]:
        rec: dict[str, Any] = {}
        for attempt in range(1, retries + 1):
            rec = await self.attempt(browser, idx)
            rec["attempt"] = attempt
            if rec.get("key") or attempt == retries:
                return rec
            LOG.info(
                "retry %s/%s after %s", attempt, retries, rec.get("reason")
            )
            await asyncio.sleep(3 * attempt)
        return rec

    def exit_code(self) -> int:
        """Running the whole batch and getting nothing is a failure."""
        return 0 if self.keys else 1

    def _summary(self, started: float, count: int) -> None:
        spent = time.time() - started
        rate = count / spent * 60 if spent else 0.0
        print(f"\nkeys: {self.keys}/{count} -> {self.keys_file}")
        print(f"time: {spent / 60:.1f} min ({rate:.1f} acct/min)")
        if self.misses:
            print(f"misses: {self.misses} — reasons in {self.ledger}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Token Harbor key farmer")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--count", type=int)
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument(
        "--keep-warp",
        action="store_true",
        help="only rotate when the precheck asks for a captcha",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    shorthand, rest = count_flag(argv if argv is not None else sys.argv[1:])
    args = build_parser().parse_args(rest)
    cfg = app_config.load(args.config)
    requested = shorthand if shorthand is not None else args.count
    if requested is not None:
        cfg["count"] = app_config.positive(requested, "count")
    if args.headed:
        cfg["headless"] = False
    if args.headless:
        cfg["headless"] = True
    if args.keep_warp:
        cfg["warp"]["rotate_each"] = False
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return asyncio.run(Farm(cfg).run())


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
