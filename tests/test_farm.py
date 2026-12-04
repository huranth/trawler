"""Driver helpers: the count shorthand, retries, key stubs and ledger writes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from support import StubAsyncClient

import config
import farm
import warp


def test_count_shorthand_is_picked_up() -> None:
    count, rest = farm.count_flag(["--100", "--headed"])
    assert count == 100
    assert rest == ["--headed"]


def test_no_shorthand_leaves_args_alone() -> None:
    count, rest = farm.count_flag(["--count", "5"])
    assert count is None
    assert rest == ["--count", "5"]


def test_large_shorthand_reaches_validation() -> None:
    count, rest = farm.count_flag(["--10000"])
    assert count == 10000
    assert rest == []


def test_key_tail_prefers_last4() -> None:
    assert farm.key_tail({"last4": "wxyz"}) == "..wxyz"


def test_key_tail_falls_back_to_reason() -> None:
    assert (
        farm.key_tail({"reason": "no-confirmation-mail"})
        == "no-confirmation-mail"
    )


def _farm(tmp_path: Path) -> farm.Farm:
    cfg = config.load(tmp_path / "absent.json")
    cfg["out_dir"] = str(tmp_path / "out")
    return farm.Farm(cfg)


def test_output_paths_come_from_config(tmp_path: Path) -> None:
    cfg = config.load(tmp_path / "absent.json")
    cfg["out_dir"] = str(tmp_path / "out")
    cfg["paths"]["ledger"] = "run.jsonl"
    cfg["paths"]["keys"] = "live.txt"
    runner = farm.Farm(cfg)
    assert runner.ledger.name == "run.jsonl"
    assert runner.keys_file.name == "live.txt"


def test_record_writes_key_only_when_live(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.record({"email": "a@lab.test", "key": "thk_live_x", "live": True})
    runner.record({"email": "b@lab.test", "reason": "no-confirmation-mail"})
    assert runner.keys_file.read_text().strip() == "thk_live_x"
    rows = runner.ledger.read_text().splitlines()
    assert len(rows) == 2
    assert json.loads(rows[1])["reason"] == "no-confirmation-mail"
    assert runner.keys == 1
    assert runner.misses == 1


def test_record_survives_a_record_without_email(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.record({"reason": "warp:down"})
    assert runner.misses == 1
    assert not runner.keys_file.exists()


def test_record_rejects_key_without_live_flag(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.record({"email": "c@lab.test", "key": "thk_live_y", "live": False})
    assert runner.keys == 0
    assert not runner.keys_file.exists()


def test_exit_code_zero_only_when_the_whole_batch_landed(
    tmp_path: Path,
) -> None:
    runner = _farm(tmp_path)
    assert runner.exit_code() == 1
    runner.keys = 1
    assert runner.exit_code() == 0
    runner.misses = 1
    assert runner.exit_code() == 1


class StubSite:
    """Site client that answers from the test instead of the browser."""

    def __init__(self, free: dict, mint: dict | None = None) -> None:
        self.free = free
        self.mint = mint
        self.minted = False

    async def enable_free_models(self, _page: object) -> dict:
        return self.free

    async def create_key(self, _page: object, _label: str) -> dict:
        self.minted = True
        assert self.mint is not None
        return self.mint


def test_mint_stops_when_consent_never_sticks(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.client = StubSite({"ok": False, "state": {}, "how": "no-effect"})
    rec: dict = {"label": "lab-1"}
    asyncio.run(runner._mint(None, rec))
    assert runner.client.minted is False
    assert "key" not in rec
    assert rec["reason"] == "free-models-no-effect"


def test_mint_records_a_dead_key(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.client = StubSite(
        {"ok": True, "state": {}, "how": "click:True"},
        {"ok": True, "key": "thk_live_x", "last4": "wxyz", "key_id": "k1"},
    )

    async def dead(_key: str) -> dict:
        return {"live": False, "status": 401}

    runner.validate = dead
    rec: dict = {"label": "lab-1"}
    asyncio.run(runner._mint(None, rec))
    assert rec["live"] is False
    assert rec["reason"] == "key-dead-on-arrival"


def test_attempt_records_a_warp_failure_without_crashing(
    tmp_path: Path,
) -> None:
    runner = _farm(tmp_path)

    async def down() -> str:
        raise warp.WarpError("WARP did not come up")

    runner.exit_for_account = down
    rec = asyncio.run(runner.attempt(browser=None, idx=0))
    assert rec["reason"] == "warp:WARP did not come up"
    assert rec["email"].endswith("@" + runner.cfg["email_domain"])


def test_retries_a_dead_key_until_it_lives(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    answers = [
        {"key": "thk_live_a", "live": False, "reason": "key-dead-on-arrival"},
        {"key": "thk_live_b", "live": True},
    ]

    async def attempt(_browser: object, _idx: int) -> dict:
        return dict(answers.pop(0))

    runner.attempt = attempt
    runner.cfg["timeouts"]["retry_backoff"] = 0.0
    rec = asyncio.run(runner._with_retries(None, 0, 3))
    assert rec["live"] is True
    assert rec["attempt"] == 2
    assert rec["earlier"] == [
        {"key": "thk_live_a", "reason": "key-dead-on-arrival"}
    ]


def test_retries_stop_at_the_budget(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    calls = 0

    async def attempt(_browser: object, _idx: int) -> dict:
        nonlocal calls
        calls += 1
        return {"key": "thk_live_a", "live": False, "reason": "dead"}

    runner.attempt = attempt
    runner.cfg["timeouts"]["retry_backoff"] = 0.0
    rec = asyncio.run(runner._with_retries(None, 0, 3))
    assert calls == 3
    assert rec["live"] is False
    assert len(rec["earlier"]) == 2


def _models(
    monkeypatch: pytest.MonkeyPatch, body: object, seen: dict | None = None
) -> None:
    """Point the farm's HTTP client at one canned ``/v1/models`` body."""

    def client(**kwargs: object) -> StubAsyncClient:
        if seen is not None:
            seen.update(kwargs)
        return StubAsyncClient(body)

    monkeypatch.setattr(farm.httpx, "AsyncClient", client)


def test_validate_leaves_through_the_warp_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    runner.cfg["warp"]["proxy"] = "socks5://127.0.0.1:9999"
    seen: dict = {}
    _models(monkeypatch, {"data": []}, seen)
    asyncio.run(runner.validate("thk_live_x"))
    assert seen["proxy"] == "socks5://127.0.0.1:9999"
    assert seen["trust_env"] is False


def test_validate_rejects_a_models_body_that_is_not_a_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    _models(monkeypatch, {"data": {}})
    result = asyncio.run(runner.validate("thk_live_x"))
    assert result["live"] is False
    assert result["reason"] == "bad-models-body"


def test_validate_counts_free_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    _models(
        monkeypatch,
        {
            "data": [
                {"id": "a", "tier": "free"},
                {"id": "b", "free": True},
                {"id": "c", "tier": "paid"},
                "junk",
            ]
        },
    )
    result = asyncio.run(runner.validate("thk_live_x"))
    assert result["models"] == 3
    assert result["free_models"] == 2


class StubBox:
    """Inbox that hands back a fixed link, or nothing."""

    address = "lab@mail.test"

    def __init__(self, link: str | None) -> None:
        self.link = link

    async def wait_for_link(self, *_args: object) -> str | None:
        return self.link


class StubFlow:
    """Site client that stops at whichever step the test picks."""

    def __init__(
        self,
        signup: dict,
        confirm: dict | None = None,
        presses: list[bool] | None = None,
    ) -> None:
        self.signup_result = signup
        self.confirm_result = confirm
        self.presses = [True] if presses is None else presses
        self.confirmed_with = ""

    async def signup(self, _page: object, _email: str, _secret: str) -> dict:
        return self.signup_result

    async def request_verification_mail(self, _page: object) -> list[bool]:
        return list(self.presses)

    async def confirm_email(self, _page: object, link: str) -> dict:
        self.confirmed_with = link
        assert self.confirm_result is not None
        return self.confirm_result


@pytest.mark.parametrize(
    "case",
    [
        ({"ok": False, "reason": "throwaway"}, [True], False, "throwaway"),
        ({"ok": True}, [False], True, "no-verify-button"),
        ({"ok": True}, [True], True, "no-confirmation-mail"),
    ],
)
def test_activate_stops_where_the_flow_breaks(
    case: tuple[dict, list[bool], bool, str], tmp_path: Path
) -> None:
    signup, presses, kept, reason = case
    runner = _farm(tmp_path)
    runner.client = StubFlow(signup, presses=presses)
    rec: dict = {"email": "lab@mail.test", "password": "x"}
    asyncio.run(runner._activate(None, rec, StubBox(None)))
    assert rec["reason"] == reason
    assert ("verify_presses" in rec) is kept


def test_activate_records_a_refused_confirmation(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    site = StubFlow({"ok": True}, {"ok": False, "reason": "not-confirmed"})
    runner.client = site
    rec: dict = {"email": "lab@mail.test", "password": "x"}
    link = "https://lab.test/v?t=1"
    asyncio.run(runner._activate(None, rec, StubBox(link)))
    assert rec["confirmed"] is False
    assert rec["reason"] == "confirm:not-confirmed"
    assert site.confirmed_with == link


def test_save_state_keeps_the_run_alive_when_disk_refuses(
    tmp_path: Path,
) -> None:
    runner = _farm(tmp_path)

    class Full:
        async def storage_state(
            self, *_args: object, **_kwargs: object
        ) -> None:
            raise OSError("disk full")

    rec: dict = {"key": "thk_live_x"}
    asyncio.run(runner._save_state(Full(), rec, StubBox(None)))
    assert "state_file" not in rec


def test_close_keeps_a_close_error_off_the_record(tmp_path: Path) -> None:
    runner = _farm(tmp_path)

    class Gone:
        async def close(self) -> None:
            raise farm.PlaywrightError("target closed")

    assert asyncio.run(runner._close(Gone())) is None


def test_browse_turns_a_dead_browser_into_a_reason(tmp_path: Path) -> None:
    runner = _farm(tmp_path)

    async def refuse(_browser: object, _proxy: str) -> object:
        raise farm.PlaywrightError("browser has been closed")

    runner.client.new_context = refuse
    rec: dict = {}
    asyncio.run(runner._browse(None, rec, StubBox(None)))
    assert rec["reason"].startswith("Error: browser has been closed")
