"""Driver helpers: the count shorthand, retries, key stubs and ledger writes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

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


def test_exit_code_zero_only_with_a_key(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    assert runner.exit_code() == 1
    runner.keys = 1
    assert runner.exit_code() == 0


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


def test_retries_stop_at_the_budget(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    calls = 0

    async def attempt(_browser: object, _idx: int) -> dict:
        nonlocal calls
        calls += 1
        return {"key": "thk_live_a", "live": False}

    runner.attempt = attempt
    runner.cfg["timeouts"]["retry_backoff"] = 0.0
    rec = asyncio.run(runner._with_retries(None, 0, 3))
    assert calls == 3
    assert rec["live"] is False


def _models(monkeypatch: pytest.MonkeyPatch, body: object) -> None:
    """Point the farm's HTTP client at one canned ``/v1/models`` body."""

    class Reply:
        status_code = 200

        def json(self) -> object:
            return body

    class Client:
        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def get(self, *_args: object, **_kwargs: object) -> Reply:
            return Reply()

    monkeypatch.setattr(farm.httpx, "AsyncClient", lambda **_: Client())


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
