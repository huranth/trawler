"""Site client helpers: passwords, labels, page signals, key parsing."""

from __future__ import annotations

import asyncio
import json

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
    assert th.parse_privacy(body)["free_models_enabled"] is True


def test_parse_privacy_survives_html_error_page() -> None:
    state = th.parse_privacy("<html>500</html>")
    assert state["free_models_enabled"] is False


def test_key_result_reads_plaintext() -> None:
    body = json.dumps(
        {"key": {"id": "k1", "last4": "wxyz"}, "plaintext": "thk_live_demo"}
    )
    result = th.parse_key_result({"status": 201, "body": body})
    assert result["ok"] is True
    assert result["key"] == "thk_live_demo"
    assert result["last4"] == "wxyz"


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
        flag = self.flags.pop(0) if self.flags else True
        return json.dumps({"free_models_enabled": flag})


def _client() -> th.TokenHarbor:
    return th.TokenHarbor(config.load("missing.json"))


def test_free_models_already_on_skips_the_click() -> None:
    page = FakePage([True])
    result = asyncio.run(_client().enable_free_models(page))
    assert result["ok"] is True
    assert result["how"] == "already-on"
    assert page.clicks == 0


def test_free_models_clicks_then_confirms() -> None:
    page = FakePage([False, True])
    result = asyncio.run(_client().enable_free_models(page))
    assert result["ok"] is True
    assert result["how"] == "click:True"
    assert page.clicks == 1
