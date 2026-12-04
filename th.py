"""Token Harbor client.

Flow the site enforces, in order:

1. ``/login?mode=signup`` — a Next.js server-action form; the account and the
   session cookie land together, straight on the dashboard.
2. ``POST /api/me/send-verification-email`` — but the button swallows its first
   press, so it takes press, reload, press.
3. ``/verify-email?token=...`` — opens the API lock.
4. ``POST /api/me/privacy`` — free models; the request carries the notice the
   user was shown, which is why the UI click is the stable path.
5. ``POST /api/keys`` — 201 with the plaintext key.
"""

from __future__ import annotations

import json
import random
import string
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

import config as app_config

STEALTH = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""

BLOCK_MARKERS = (
    "throwaway",
    "not supported for new accounts",
    "too many attempts",
    "pause",
    "network limit",
    "busy right now",
    "signed up recently",
    "unavailable in your",
)

FREE_BUTTON_JS = """
() => {
  const b = Array.from(document.querySelectorAll('button'))
    .find(e => /enable free models|turn on free/i.test(e.innerText.trim()));
  if (!b) return false;
  b.click();
  return true;
}
"""

VERIFY_BUTTON_JS = """
() => {
  const b = Array.from(document.querySelectorAll('button'))
    .find(e => /verify email|resend/i.test(e.innerText.trim()));
  if (!b) return false;
  b.click();
  return true;
}
"""

FREE_POST_JS = """
async (notice) => await fetch('/api/me/privacy', {
  method: 'POST',
  headers: {'content-type': 'application/json'},
  credentials: 'include',
  body: JSON.stringify({
    free_models_enabled: true,
    shown_text: notice,
    screen: 'consent_modal',
    path: '/dashboard',
  }),
})
"""


def password(policy: dict[str, Any]) -> str:
    """Random password long enough for their check, with a fixed tail."""
    suffix = str(policy["suffix"])
    alphabet = string.ascii_letters + string.digits
    body = "".join(
        random.SystemRandom().choice(alphabet)
        for _ in range(int(policy["length"]) - len(suffix))
    )
    return body + suffix


def label(prefix: str) -> str:
    """Key label; the site only stores it, so shape is ours."""
    tail = "".join(
        random.SystemRandom().choice("0123456789abcdef") for _ in range(6)
    )
    return f"{prefix}-{tail}"


def blocked_reason(text: str) -> str | None:
    """First block marker the page text carries, lowercased."""
    lowered = text.lower()
    for marker in BLOCK_MARKERS:
        if marker in lowered:
            return marker
    return None


def confirm_failed(text: str) -> bool:
    """The confirm page says the token is no good."""
    lowered = text.lower()
    return any(
        word in lowered for word in ("expired", "invalid", "already used")
    )


def parse_privacy(payload: str) -> dict[str, Any]:
    """Privacy state from the API body; unreadable answers as not enabled."""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return {"free_models_enabled": False, "raw": payload[:200]}
    return data if isinstance(data, dict) else {"free_models_enabled": False}


def parse_key_result(result: dict[str, Any]) -> dict[str, Any]:
    """Mint response mapped onto the fields the farm stores."""
    try:
        data = json.loads(result.get("body") or "")
    except json.JSONDecodeError:
        data = {}
    plain = data.get("plaintext")
    key = data.get("key") or {}
    return {
        "ok": result.get("status") in (200, 201) and bool(plain),
        "status": result.get("status"),
        "key": plain,
        "key_id": key.get("id"),
        "last4": key.get("last4"),
        "raw": None if plain else (result.get("body") or "")[:400],
    }


class TokenHarbor:
    """Browser-side client for the signup, verification and key endpoints."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.site = cfg["site"].rstrip("/")
        self.selectors = cfg["selectors"]
        self.timeouts = cfg["timeouts"]
        self.signup_url = app_config.url(cfg, "signup_path")
        self.dashboard_url = app_config.url(cfg, "dashboard_path")
        self.keys_url = app_config.url(cfg, "keys_path")

    async def new_context(
        self, browser: Browser, proxy_url: str | None
    ) -> BrowserContext:
        """A context shaped like a normal desktop Chrome on a WARP exit."""
        ctx = await browser.new_context(
            user_agent=self.cfg["user_agent"],
            locale="en-US",
            viewport={"width": 1440, "height": 900},
            proxy={"server": proxy_url} if proxy_url else None,
        )
        await ctx.add_init_script(STEALTH)
        return ctx

    async def _goto(self, page: Page, url: str) -> None:
        await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=self.timeouts["page"] * 1000,
        )

    async def signup(
        self, page: Page, address: str, secret: str
    ) -> dict[str, Any]:
        """Create the account. Returns ``{ok, reason?, url}``."""
        sel = self.selectors
        await self._goto(page, self.signup_url)
        await page.wait_for_selector(
            sel["email"], timeout=self.timeouts["element"] * 1000
        )
        await page.fill(sel["email"], address)
        await page.fill(sel["password"], secret)
        if sel.get("age_checkbox"):
            await self._check_age(page, sel["age_checkbox"])
        await page.click(sel["submit"])
        return await self._signup_outcome(page)

    async def _check_age(self, page: Page, selector: str) -> None:
        try:
            await page.check(selector)
        except PlaywrightError:
            # Some renders ship the checkbox already ticked; nothing to do.
            return

    async def _signup_outcome(self, page: Page) -> dict[str, Any]:
        rounds = int(self.timeouts["signup_rounds"])
        for _ in range(rounds):
            await page.wait_for_timeout(500)
            if "/dashboard" in page.url:
                return {"ok": True, "url": page.url}
            text = await self._body_text(page)
            reason = blocked_reason(text)
            if reason:
                return {"ok": False, "reason": reason, "url": page.url}
            if "confirm your email" in text.lower():
                return {"ok": False, "reason": "needs-code", "url": page.url}
        return {"ok": False, "reason": "no-progress", "url": page.url}

    async def _body_text(self, page: Page) -> str:
        try:
            return await page.inner_text("body")
        except PlaywrightError:
            return ""

    async def request_verification_mail(
        self, page: Page, rounds: int = 3
    ) -> list[str]:
        """Press Verify email, reload, press again; log each round."""
        log: list[str] = []
        await self._goto(page, self.dashboard_url)
        await page.wait_for_timeout(self.timeouts["settle"] * 1000)
        for rnd in range(1, rounds + 1):
            pressed = await page.evaluate(VERIFY_BUTTON_JS)
            log.append(f"r{rnd}:{pressed}")
            if not pressed:
                break
            await page.wait_for_timeout(self.timeouts["verify_round"] * 1000)
            await page.reload(wait_until="domcontentloaded")
            await page.wait_for_timeout(self.timeouts["settle"] * 1000)
        return log

    async def confirm_email(self, page: Page, link: str) -> dict[str, Any]:
        """Open the mailed link inside the logged-in context."""
        try:
            await self._goto(page, link)
            await page.wait_for_timeout(self.timeouts["verify_round"] * 1000)
            text = await self._body_text(page)
        except PlaywrightError as exc:
            return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        if confirm_failed(text):
            return {"ok": False, "url": page.url, "reason": text[:120]}
        return {"ok": True, "url": page.url, "reason": None}

    async def privacy(self, page: Page) -> dict[str, Any]:
        """Current consent state, straight from the API."""
        try:
            payload = await page.evaluate(
                """async () => await (await fetch('/api/me/privacy',
                     {credentials: 'include'})).text()"""
            )
        except PlaywrightError:
            return {"free_models_enabled": False}
        return parse_privacy(payload)

    async def enable_free_models(
        self, page: Page, rounds: int = 3
    ) -> dict[str, Any]:
        """Click the dashboard consent button, then confirm it stuck."""
        state = await self.privacy(page)
        if state.get("free_models_enabled"):
            return {"ok": True, "state": state, "how": "already-on"}

        result: dict[str, Any] = {
            "ok": False,
            "state": state,
            "how": "no-attempt",
        }
        for _ in range(rounds):
            result = await self._free_models_round(page)
            if result["ok"]:
                return result
        return result

    async def _free_models_round(self, page: Page) -> dict[str, Any]:
        await self._goto(page, self.dashboard_url)
        await page.wait_for_timeout(self.timeouts["settle"] * 1000)
        pressed = await page.evaluate(FREE_BUTTON_JS)
        await page.wait_for_timeout(self.timeouts["click_wait"] * 1000)
        state = await self.privacy(page)
        if state.get("free_models_enabled"):
            return {"ok": True, "state": state, "how": f"click:{pressed}"}
        if pressed:
            return {"ok": False, "state": state, "how": "click"}
        return await self._free_models_from_notice(page)

    async def _free_models_from_notice(self, page: Page) -> dict[str, Any]:
        """Fallback: post the notice text the modal is showing."""
        try:
            notice = await page.evaluate(
                """() => {
                  const el = document.querySelector('[role=dialog]');
                  return el ? el.innerText : '';
                }"""
            )
        except PlaywrightError:
            notice = ""
        if not notice:
            return {"ok": False, "state": {}, "how": "no-button"}
        try:
            await page.evaluate(FREE_POST_JS, notice)
        except PlaywrightError:
            return {"ok": False, "state": {}, "how": "post-failed"}
        await page.wait_for_timeout(self.timeouts["click_wait"] * 1000)
        state = await self.privacy(page)
        return {
            "ok": bool(state.get("free_models_enabled")),
            "state": state,
            "how": "notice-post",
        }

    async def create_key(self, page: Page, key_label: str) -> dict[str, Any]:
        """Mint a key through the endpoint the UI calls, from page context."""
        await self._goto(page, self.keys_url)
        await page.wait_for_timeout(self.timeouts["settle"] * 1000)
        result = await page.evaluate(
            """async (label) => {
              const r = await fetch('/api/keys', {
                method: 'POST',
                headers: {'content-type': 'application/json'},
                body: JSON.stringify({label}),
                credentials: 'include',
              });
              return {status: r.status, body: await r.text()};
            }""",
            key_label,
        )
        return parse_key_result(result)
