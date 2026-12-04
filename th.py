"""Token Harbor client.

Flow the site enforces, in order:

1. ``/login?mode=signup`` - a Next.js server-action form; the account and the
   session cookie land together, straight on the dashboard.
2. ``POST /api/me/send-verification-email`` - but the button swallows its first
   press, so it takes press, reload, press.
3. ``/verify-email?token=...`` - opens the API lock, landing on the dashboard.
4. ``POST /api/me/privacy`` - free models; the request carries the notice the
   user was shown, which is why the UI click is the stable path.
5. ``POST /api/keys`` - 201 with the plaintext key.
"""

from __future__ import annotations

import json
import logging
import secrets
import string
import time
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

import config as app_config

LOG = logging.getLogger(__name__)

STEALTH = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => %s});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
"""


def stealth_script(locale: str) -> str:
    """Init script hiding the automation flags, in the configured language."""
    base = locale.split("-")[0]
    languages = [json.dumps(locale), json.dumps(base)]
    return STEALTH % f"[{', '.join(languages)}]"


# Hex tail on a key label: six characters, enough to tell two runs apart in the
# site's own key list without making the label unreadable.
LABEL_TAIL = 3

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

CONFIRM_MARKERS = ("expired", "invalid", "already used")

CLICK_BUTTON_JS = """
(pattern) => {
  const b = Array.from(document.querySelectorAll('button'))
    .find(e => new RegExp(pattern, 'i').test(e.innerText.trim()));
  if (!b) return false;
  b.click();
  return true;
}
"""

# Button text the site renders; the regex runs in the page, not here.
VERIFY_TEXT = "verify email|resend"
FREE_TEXT = "enable free models|turn on free"

PRIVACY_GET_JS = """
async (path) => await (await fetch(path, {credentials: 'include'})).text()
"""

FREE_POST_JS = """
async ([path, notice, screen]) => await fetch(path, {
  method: 'POST',
  headers: {'content-type': 'application/json'},
  credentials: 'include',
  body: JSON.stringify({
    free_models_enabled: true,
    shown_text: notice,
    screen: 'consent_modal',
    path: screen,
  }),
})
"""

KEY_POST_JS = """
async ([path, label]) => {
  const r = await fetch(path, {
    method: 'POST',
    headers: {'content-type': 'application/json'},
    body: JSON.stringify({label}),
    credentials: 'include',
  });
  return {status: r.status, body: await r.text()};
}
"""

NOTICE_JS = """
() => {
  const el = document.querySelector('[role=dialog]');
  return el ? el.innerText : '';
}
"""


def random_string(alphabet: str, size: int) -> str:
    """Random string from ``alphabet``, for inbox locals and passwords."""
    return "".join(secrets.choice(alphabet) for _ in range(size))


def password(policy: dict[str, Any]) -> str:
    """Random password long enough for their check, with a fixed tail."""
    suffix = str(policy["suffix"])
    body = random_string(
        string.ascii_letters + string.digits,
        int(policy["length"]) - len(suffix),
    )
    return body + suffix


def label(prefix: str) -> str:
    """Key label; the site only stores it, so shape is ours."""
    return f"{prefix}-{secrets.token_hex(LABEL_TAIL)}"


def first_marker(text: str, markers: tuple[str, ...]) -> str | None:
    """First marker the lowercased page text carries."""
    lowered = text.lower()
    for marker in markers:
        if marker in lowered:
            return marker
    return None


def blocked_reason(text: str) -> str | None:
    """Signup refusal in the page text, quoted their way."""
    return first_marker(text, BLOCK_MARKERS)


def confirm_failed(text: str) -> bool:
    """The confirm page says the token is no good."""
    return first_marker(text, CONFIRM_MARKERS) is not None


def json_object(payload: str) -> dict[str, Any] | None:
    """Parse a body that should be a JSON object; ``None`` when it isn't."""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def parse_privacy(payload: str) -> dict[str, Any]:
    """Privacy state from the API body; unreadable answers as not enabled."""
    state = json_object(payload)
    if state is None:
        return {
            "free_models_enabled": False,
            "raw": payload[: app_config.RAW_CHARS],
            "readable": False,
        }
    return {**state, "readable": True}


def parse_key_result(result: dict[str, Any]) -> dict[str, Any]:
    """Mint response mapped onto the fields the farm stores."""
    data = json_object(result.get("body") or "") or {}
    plain = data.get("plaintext")
    key = data.get("key")
    if not isinstance(key, dict):
        key = {}
    return {
        "ok": result.get("status") in (200, 201) and bool(plain),
        "status": result.get("status"),
        "key": plain,
        "key_id": key.get("id"),
        "last4": key.get("last4"),
        "raw": None
        if plain
        else (result.get("body") or "")[: app_config.BODY_CHARS],
    }


class TokenHarbor:
    """Browser-side client for the signup, verification and key endpoints."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        """Read the selectors, timing and endpoint paths once, at startup."""
        self.cfg = cfg
        self.selectors = cfg["selectors"]
        self.timeouts = cfg["timeouts"]
        self.rounds = cfg["rounds"]
        self.dashboard_path = cfg["dashboard_path"]
        self.privacy_path = cfg["privacy_path"]
        self.keys_post_path = cfg["keys_post_path"]
        self.signup_url = app_config.url(cfg, "signup_path")
        self.dashboard_url = app_config.url(cfg, "dashboard_path")
        self.keys_url = app_config.url(cfg, "keys_page_path")

    async def new_context(
        self, browser: Browser, proxy_url: str | None
    ) -> BrowserContext:
        """A context shaped like a normal desktop Chrome on a WARP exit."""
        ctx = await browser.new_context(
            user_agent=self.cfg["user_agent"],
            locale=self.cfg["locale"],
            viewport=self.cfg["viewport"],
            proxy={"server": proxy_url} if proxy_url else None,
        )
        await ctx.add_init_script(stealth_script(self.cfg["locale"]))
        return ctx

    def _ms(self, key: str) -> float:
        """Configured seconds as the milliseconds Playwright wants."""
        return float(self.timeouts[key]) * 1000

    async def _goto(self, page: Page, url: str) -> None:
        """Navigate and wait only for the document, not for their JS."""
        await page.goto(
            url, wait_until="domcontentloaded", timeout=self._ms("page")
        )

    async def _goto_settled(self, page: Page, url: str) -> None:
        """Load a page and give the client-side render time to land."""
        await self._goto(page, url)
        await page.wait_for_timeout(self._ms("settle"))

    async def _body_text(self, page: Page) -> str:
        """Visible text; a dead page logs the failure and reads as empty."""
        try:
            return await page.inner_text("body")
        except PlaywrightError as exc:
            LOG.debug("page text unreadable: %s", type(exc).__name__)
            return ""

    async def signup(
        self, page: Page, address: str, secret: str
    ) -> dict[str, Any]:
        """Create the account. Returns ``{ok, reason?, url}``."""
        sel = self.selectors
        await self._goto(page, self.signup_url)
        await page.wait_for_selector(sel["email"], timeout=self._ms("element"))
        await page.fill(sel["email"], address, timeout=self._ms("element"))
        await page.fill(sel["password"], secret, timeout=self._ms("element"))
        if sel.get("age_checkbox"):
            await self._check_age(page, sel["age_checkbox"])
        await page.click(sel["submit"], timeout=self._ms("element"))
        return await self._signup_outcome(page)

    async def _check_age(self, page: Page, selector: str) -> None:
        """Tick the 18+ gate; some renders ship it already ticked."""
        try:
            await page.check(selector, timeout=self._ms("element"))
        except PlaywrightError as exc:
            # Already ticked is fine; anything else surfaces as no-progress.
            LOG.info("age gate not clicked: %s", type(exc).__name__)

    async def _page_verdict(self, page: Page) -> str | None:
        """Why the signup page is not the dashboard; ``None`` means wait."""
        text = await self._body_text(page)
        if not text:
            return "page-unreadable"
        reason = blocked_reason(text)
        if reason:
            return reason
        return "needs-code" if "confirm your email" in text.lower() else None

    async def _signup_outcome(self, page: Page) -> dict[str, Any]:
        """Read the form result: dashboard, a refusal, or a dead end.

        The window comes from the page timeout, not from a round count: a slow
        signup that finishes late is worth waiting for, and calling it
        ``no-progress`` early spends a second account on the same address.
        """
        blanks = 0
        deadline = time.monotonic() + float(self.timeouts["page"])
        while time.monotonic() < deadline:
            await page.wait_for_timeout(self._ms("poll"))
            if self.dashboard_path in page.url:
                return {"ok": True, "url": page.url}
            reason = await self._page_verdict(page)
            if reason != "page-unreadable":
                blanks = 0
                if reason:
                    return {"ok": False, "reason": reason, "url": page.url}
                continue
            # A page that reads empty this often has closed under us; waiting
            # out the whole budget would just hide the real reason.
            blanks += 1
            if blanks >= int(self.rounds["unreadable"]):
                return {"ok": False, "reason": reason, "url": page.url}
        return {"ok": False, "reason": "no-progress", "url": page.url}

    async def request_verification_mail(self, page: Page) -> list[bool]:
        """Press Verify email, reload, press again; one flag per round."""
        presses: list[bool] = []
        await self._goto_settled(page, self.dashboard_url)
        for _ in range(int(self.rounds["verify"])):
            pressed = bool(await page.evaluate(CLICK_BUTTON_JS, VERIFY_TEXT))
            presses.append(pressed)
            if not pressed:
                break
            await page.wait_for_timeout(self._ms("verify_round"))
            await page.reload(
                wait_until="domcontentloaded", timeout=self._ms("page")
            )
            await page.wait_for_timeout(self._ms("settle"))
        return presses

    async def confirm_email(self, page: Page, link: str) -> dict[str, Any]:
        """Open the mailed link; only a dashboard landing counts."""
        try:
            await self._goto(page, link)
            await page.wait_for_timeout(self._ms("verify_round"))
            text = await self._body_text(page)
        except PlaywrightError as exc:
            said = f"{type(exc).__name__}: {exc}"[: app_config.REASON_CHARS]
            return {"ok": False, "reason": said}
        if confirm_failed(text):
            return {
                "ok": False,
                "url": page.url,
                "reason": text[: app_config.REASON_CHARS],
            }
        if self.dashboard_path not in page.url:
            return {"ok": False, "url": page.url, "reason": "not-confirmed"}
        return {"ok": True, "url": page.url, "reason": None}

    async def privacy(self, page: Page) -> dict[str, Any]:
        """Consent state from the API; unreadable answers say so."""
        try:
            payload = await page.evaluate(PRIVACY_GET_JS, self.privacy_path)
        except PlaywrightError as exc:
            LOG.warning("privacy read failed: %s", type(exc).__name__)
            return {"free_models_enabled": False, "readable": False}
        return parse_privacy(payload)

    async def enable_free_models(self, page: Page) -> dict[str, Any]:
        """Click the dashboard consent button, then confirm it stuck."""
        state = await self.privacy(page)
        if state.get("free_models_enabled"):
            return {"ok": True, "state": state, "how": "already-on"}

        result: dict[str, Any] = {
            "ok": False,
            "state": state,
            "how": "no-attempt",
        }
        for _ in range(int(self.rounds["consent"])):
            result = await self._free_models_round(page)
            if result["ok"]:
                return result
        return result

    async def _free_models_round(self, page: Page) -> dict[str, Any]:
        """One consent attempt: click the button, else post the notice."""
        await self._goto_settled(page, self.dashboard_url)
        pressed = await page.evaluate(CLICK_BUTTON_JS, FREE_TEXT)
        await page.wait_for_timeout(self._ms("click_wait"))
        state = await self.privacy(page)
        if state.get("free_models_enabled"):
            return {"ok": True, "state": state, "how": f"click:{pressed}"}
        if pressed:
            return {"ok": False, "state": state, "how": "click"}
        return await self._free_models_from_notice(page)

    async def _free_models_from_notice(self, page: Page) -> dict[str, Any]:
        """Fallback: post the notice text the modal is showing."""
        try:
            notice = await page.evaluate(NOTICE_JS)
        except PlaywrightError:
            notice = ""
        if not notice:
            return {"ok": False, "state": {}, "how": "no-button"}
        try:
            await page.evaluate(
                FREE_POST_JS, [self.privacy_path, notice, self.dashboard_path]
            )
        except PlaywrightError:
            return {"ok": False, "state": {}, "how": "post-failed"}
        await page.wait_for_timeout(self._ms("click_wait"))
        state = await self.privacy(page)
        return {
            "ok": bool(state.get("free_models_enabled")),
            "state": state,
            "how": "notice-post",
        }

    async def create_key(self, page: Page, key_label: str) -> dict[str, Any]:
        """Mint a key through the endpoint the UI calls, from page context."""
        await self._goto_settled(page, self.keys_url)
        result = await page.evaluate(
            KEY_POST_JS, [self.keys_post_path, key_label]
        )
        return parse_key_result(result)
