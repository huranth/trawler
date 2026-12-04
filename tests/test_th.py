"""Site client helpers: passwords, labels, page signals, key parsing."""

from __future__ import annotations

import asyncio
import json

import pytest

import config
import th


def test_password_keeps_length_and_suffix() -> None:
    policy = {"length": 16, "suffix": "!7a"}
    secret = th.password(policy)
    assert len(secret) == 16
    assert secret.endswith("!7a")


def test_password_is_random() -> None:
    policy = {"length": 16, "suffix": "!7a"}
    assert th.password(policy) != th.password(policy)


def test_label_shape() -> None:
    name = th.label("lab")
    prefix, tail = name.split("-")
    assert prefix == "lab"
    assert len(tail) == 6
    assert all(char in "0123456789abcdef" for char in tail)


def test_blocked_reason_matches_case_insensitively() -> None:
    assert th.blocked_reason("Email domain is THROWAWAY") == "throwaway"


def test_blocked_reason_none_on_clean_page() -> None:
    assert th.blocked_reason("Welcome back") is None


def test_confirm_failed_on_expired_token() -> None:
    assert th.confirm_failed("This link has expired") is True


def test_confirm_failed_on_success_page() -> None:
    assert th.confirm_failed("Email verified") is False


def test_parse_privacy_reads_flag() -> None:
    body = json.dumps({"free_models_enabled": True, "consent_version": 2})
    state = th.parse_privacy(body)
    assert state["free_models_enabled"] is True
    assert state["readable"] is True


def test_parse_privacy_marks_html_as_unreadable() -> None:
    state = th.parse_privacy("<html>500</html>")
    assert state["free_models_enabled"] is False
    assert state["readable"] is False


def test_key_result_reads_plaintext() -> None:
    body = json.dumps(
        {"key": {"id": "k1", "last4": "wxyz"}, "plaintext": "thk_live_demo"}
    )
    result = th.parse_key_result({"status": 201, "body": body})
    assert result["ok"] is True
    assert result["key"] == "thk_live_demo"
    assert result["last4"] == "wxyz"


def test_key_result_survives_string_key_field() -> None:
    body = json.dumps({"key": "thk_live_demo", "plaintext": "thk_live_demo"})
    result = th.parse_key_result({"status": 201, "body": body})
    assert result["ok"] is True
    assert result["key_id"] is None


def test_key_result_rejects_non_json() -> None:
    result = th.parse_key_result({"status": 500, "body": "boom"})
    assert result["ok"] is False
    assert result["raw"] == "boom"


class FakePage:
    """Just enough page for the consent helpers: goto, wait, evaluate."""

    def __init__(self, flags: list[bool]) -> None:
        self.flags = list(flags)
        self.clicks = 0

    async def goto(self, url: str, **_: object) -> None:
        self.url = url

    async def wait_for_timeout(self, _millis: float) -> None:
        return None

    async def evaluate(self, script: str, *args: object) -> object:
        if "querySelectorAll" in script:
            self.clicks += 1
            return True
        if not self.flags:
            raise AssertionError("more consent reads than the test scripted")
        flag = self.flags.pop(0)
        return json.dumps({"free_models_enabled": flag})


def _client() -> th.TokenHarbor:
    return th.TokenHarbor(config.load("missing.json"))


@pytest.mark.parametrize(
    ("flags", "ok", "how", "clicks"),
    [
        ([True], True, "already-on", 0),
        ([False, True], True, "click:True", 1),
        ([False, False, False, False], False, "click", 3),
    ],
)
def test_free_models_consent(
    flags: list[bool], ok: bool, how: str, clicks: int
) -> None:
    page = FakePage(flags)
    result = asyncio.run(_client().enable_free_models(page))
    assert result["ok"] is ok
    assert result["how"] == how
    assert page.clicks == clicks


class FakeNavPage:
    """Page that lands on a chosen URL and shows chosen text."""

    def __init__(self, url: str, text: str) -> None:
        self.url = ""
        self.landing = url
        self.text = text

    async def goto(self, url: str, **_: object) -> None:
        self.url = self.landing

    async def wait_for_timeout(self, _millis: float) -> None:
        return None

    async def inner_text(self, _selector: str) -> str:
        return self.text


class SignupPage(FakeNavPage):
    """Signup form that lands on the dashboard once it is submitted."""

    def __init__(self) -> None:
        super().__init__("https://lab.test/dashboard", "Welcome")
        self.filled: list[tuple[str, str]] = []
        self.clicked: list[str] = []
        self.touched: list[str] = []

    async def wait_for_selector(self, selector: str, timeout: float) -> None:
        self.touched.append(selector)

    async def fill(self, selector: str, value: str, timeout: float) -> None:
        self.filled.append((selector, value))

    async def check(self, selector: str, timeout: float) -> None:
        self.touched.append(selector)

    async def click(self, selector: str, timeout: float) -> None:
        self.clicked.append(selector)


def test_signup_fills_the_form_then_submits_it() -> None:
    page = SignupPage()
    client = _client()
    result = asyncio.run(client.signup(page, "lab@mail.test", "pw-1"))
    assert result["ok"] is True
    assert page.filled == [
        (client.selectors["email"], "lab@mail.test"),
        (client.selectors["password"], "pw-1"),
    ]
    assert page.touched == [
        client.selectors["email"],
        client.selectors["age_checkbox"],
    ]
    assert page.clicked == [client.selectors["submit"]]


class VerifyPage(FakeNavPage):
    """Dashboard whose Verify button answers from a scripted list."""

    def __init__(self, presses: list[bool]) -> None:
        super().__init__("https://lab.test/dashboard", "")
        self.presses = presses
        self.events: list[str] = []

    async def evaluate(self, _script: str, *_args: object) -> object:
        self.events.append("press")
        return self.presses.pop(0)

    async def reload(self, **_: object) -> None:
        self.events.append("reload")


def test_verify_presses_then_reloads_between_rounds() -> None:
    page = VerifyPage([True, True, False])
    presses = asyncio.run(_client().request_verification_mail(page))
    assert presses == [True, True, False]
    assert page.events == ["press", "reload", "press", "reload", "press"]


class KeyPage(FakeNavPage):
    """Keys page that answers the mint POST with a canned reply."""

    def __init__(self, status: int, body: str) -> None:
        super().__init__("https://lab.test/dashboard/api-keys", "")
        self.reply = {"status": status, "body": body}

    async def evaluate(self, _script: str, _args: object) -> object:
        return self.reply


def test_create_key_sends_the_label_and_reads_the_plaintext() -> None:
    body = json.dumps(
        {"plaintext": "thk_live_x", "key": {"id": "k1", "last4": "wxyz"}}
    )
    result = asyncio.run(_client().create_key(KeyPage(201, body), "lab-1"))
    assert result["ok"] is True
    assert result["key"] == "thk_live_x"
    assert result["last4"] == "wxyz"


def test_create_key_reports_a_refused_mint() -> None:
    result = asyncio.run(
        _client().create_key(KeyPage(429, '{"error":"slow down"}'), "lab-1")
    )
    assert result["ok"] is False
    assert result["raw"] == '{"error":"slow down"}'


@pytest.mark.parametrize(
    ("landing", "text", "ok", "reason"),
    [
        ("https://lab.test/dashboard", "Email verified", True, None),
        ("https://lab.test/login", "Please sign in", False, "not-confirmed"),
    ],
)
def test_confirm_email_needs_a_dashboard_landing(
    landing: str, text: str, ok: bool, reason: str | None
) -> None:
    page = FakeNavPage(landing, text)
    result = asyncio.run(
        _client().confirm_email(page, "https://lab.test/v?t=1")
    )
    assert result["ok"] is ok
    assert result["reason"] == reason


def test_confirm_email_rejects_an_expired_token() -> None:
    page = FakeNavPage("https://lab.test/verify", "This link has expired")
    result = asyncio.run(
        _client().confirm_email(page, "https://lab.test/v?t=1")
    )
    assert result["ok"] is False
    assert result["reason"].startswith("This link has expired")


def test_signup_outcome_stops_when_the_page_never_reads() -> None:
    class Blank:
        url = "https://lab.test/login"

        async def wait_for_timeout(self, _millis: float) -> None:
            return None

        async def inner_text(self, _selector: str) -> str:
            raise th.PlaywrightError("target closed")

    result = asyncio.run(_client()._signup_outcome(Blank()))
    assert result["reason"] == "page-unreadable"


def test_parse_privacy_rejects_a_json_array() -> None:
    state = th.parse_privacy("[]")
    assert state["readable"] is False
    assert state["free_models_enabled"] is False


def test_privacy_marks_an_unreadable_page() -> None:
    class Dead:
        async def evaluate(self, _script: str, *_args: object) -> object:
            raise th.PlaywrightError("page closed")

    state = asyncio.run(_client().privacy(Dead()))
    assert state["free_models_enabled"] is False
    assert state["readable"] is False


def test_stealth_script_speaks_the_configured_locale() -> None:
    script = th.stealth_script("de-DE")
    assert '"de-DE"' in script
    assert '"de"' in script
    assert "webdriver" in script


def test_check_age_survives_a_box_that_is_already_ticked() -> None:
    seen: list[float] = []

    class Page:
        async def check(self, _selector: str, timeout: float) -> None:
            seen.append(timeout)
            raise th.PlaywrightError("already checked")

    assert asyncio.run(_client()._check_age(Page(), "input")) is None
    assert seen == [45_000.0]


class NoticePage(FakeNavPage):
    """Page with no consent button, so the notice POST is the only path."""

    def __init__(self) -> None:
        super().__init__("https://lab.test/dashboard", "")
        self.posted: list | None = None

    async def evaluate(self, script: str, *args: object) -> object:
        if "shown_text" in script:
            self.posted = list(args[0])
            return None
        if "[role=dialog]" in script:
            return "we train on your prompts"
        if "querySelectorAll" in script:
            return False
        return json.dumps({"free_models_enabled": True})


def test_consent_post_carries_the_configured_dashboard_path() -> None:
    cfg = config.load("missing.json")
    cfg["dashboard_path"] = "/workspace"
    client = th.TokenHarbor(cfg)
    page = NoticePage()
    result = asyncio.run(client._free_models_from_notice(page))
    assert result["ok"] is True
    assert page.posted == [
        client.privacy_path,
        "we train on your prompts",
        "/workspace",
    ]
