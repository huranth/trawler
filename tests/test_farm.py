"""Driver helpers: the count shorthand, retries, key stubs and ledger writes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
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


def test_a_file_that_will_not_tighten_its_mode_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_path: Path, _mode: int) -> None:
        raise OSError("read-only volume")

    monkeypatch.setattr(Path, "chmod", refuse)
    farm.owner_only(tmp_path / "keys.txt")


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


def _mint_with(tmp_path: Path, verdict: dict) -> dict:
    """Run ``_mint`` past a canned validation answer; hand back the record."""
    runner = _farm(tmp_path)
    runner.client = StubSite(
        {"ok": True, "state": {}, "how": "click:True"},
        {"ok": True, "key": "thk_live_x", "last4": "wxyz", "key_id": "k1"},
    )

    async def canned(_key: str) -> dict:
        return dict(verdict)

    runner.validate = canned
    rec: dict = {"label": "lab-1"}
    asyncio.run(runner._mint(None, rec))
    return rec


def test_mint_records_a_dead_key(tmp_path: Path) -> None:
    rec = _mint_with(tmp_path, {"live": False, "status": 401})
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
    # The epin is the only way back into that mailbox later; lose it and the
    # account is a dead row in the ledger.
    assert len(rec["epin"]) == 4
    assert rec["epin"].isdigit()


def test_retries_a_failed_attempt_until_one_lands(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    answers = [
        {
            "email": "first@lab.test",
            "password": "pw-1",
            "epin": "1234",
            "reason": "no-confirmation-mail",
        },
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
        {
            "email": "first@lab.test",
            "password": "pw-1",
            "epin": "1234",
            "reason": "no-confirmation-mail",
        }
    ]


def _retry_run(tmp_path: Path, answer: dict) -> tuple[int, dict]:
    """Retry one account that always answers the same, counting attempts."""
    runner = _farm(tmp_path)
    calls = 0

    async def attempt(_browser: object, _idx: int) -> dict:
        nonlocal calls
        calls += 1
        return dict(answer)

    runner.attempt = attempt
    runner.cfg["timeouts"]["retry_backoff"] = 0.0
    rec = asyncio.run(runner._with_retries(None, 0, 3))
    return calls, rec


def test_a_minted_key_stops_the_retries(tmp_path: Path) -> None:
    calls, rec = _retry_run(
        tmp_path, {"key": "thk_live_a", "live": False, "reason": "unverified"}
    )
    assert calls == 1
    assert rec["key"] == "thk_live_a"
    assert "earlier" not in rec


def test_retries_stop_at_the_budget(tmp_path: Path) -> None:
    calls, rec = _retry_run(tmp_path, {"reason": "no-confirmation-mail"})
    assert calls == 3
    assert rec["reason"] == "no-confirmation-mail"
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


def test_validate_keeps_a_key_whose_body_shape_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    _models(monkeypatch, {"data": {}})
    result = asyncio.run(runner.validate("thk_live_x"))
    assert result["live"] is True
    assert result["status"] == 200
    assert result["models"] == 0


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


def test_mint_marks_a_key_it_could_not_check(tmp_path: Path) -> None:
    rec = _mint_with(tmp_path, {"live": False, "reason": "ConnectError"})
    assert rec["reason"] == "key-unverified"
    assert rec["key"] == "thk_live_x"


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


class FakeCtx:
    """Context that records what the farmer did to it, in order."""

    def __init__(self) -> None:
        self.events: list[str] = []

    async def storage_state(self, path: str) -> None:
        self.events.append("state")
        Path(path).write_text("{}")

    async def close(self) -> None:
        self.events.append("close")


def test_park_closes_a_context_that_earned_no_key(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    ctx = FakeCtx()
    asyncio.run(runner._park(ctx, {"reason": "no-progress"}, StubBox(None)))
    assert ctx.events == ["close"]
    assert runner._held is None


def test_flush_saves_the_session_then_closes_it(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    ctx = FakeCtx()
    rec: dict = {"key": "thk_live_x"}
    runner._held = (ctx, StubBox(None), rec)
    asyncio.run(runner._flush_state())
    assert ctx.events == ["state", "close"]
    assert rec["state_file"].endswith(".state.json")
    assert runner._held is None


def test_drop_held_closes_without_saving(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    ctx = FakeCtx()
    runner._held = (ctx, StubBox(None), {"key": "thk_live_x"})
    asyncio.run(runner._drop_held())
    assert ctx.events == ["close"]
    assert runner._held is None


def test_run_records_the_row_before_it_saves_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    runner.cfg["count"] = 1
    order: list[str] = []

    async def attempt(_browser: object, _idx: int) -> dict:
        return {"email": "lab@mail.test", "key": "thk_live_x", "live": True}

    def record(_rec: dict) -> None:
        order.append("record")

    async def flush() -> None:
        order.append("flush")

    runner.attempt = attempt
    runner.record = record
    runner._flush_state = flush
    browser = FakeBrowser()
    _run_batch(runner, monkeypatch, browser)
    assert order == ["record", "flush"]
    assert browser.closed is True


class FakeBrowser:
    """Browser that only has to remember being closed."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeChromium:
    """Chromium stand-in: launch hands back the browser it was given."""

    def __init__(self, browser: FakeBrowser) -> None:
        self.browser = browser

    async def launch(self, **_kwargs: object) -> FakeBrowser:
        return self.browser


class FakePlaywright:
    """Playwright stand-in; the farm only reaches for ``chromium.launch``."""

    def __init__(self, browser: FakeBrowser) -> None:
        self.chromium = FakeChromium(browser)

    async def __aenter__(self) -> FakePlaywright:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


def _run_batch(
    runner: farm.Farm, monkeypatch: pytest.MonkeyPatch, browser: FakeBrowser
) -> None:
    """Drive ``run`` with a fake browser instead of a real one."""
    monkeypatch.setattr(
        farm, "async_playwright", lambda: FakePlaywright(browser)
    )
    asyncio.run(runner.run())


def test_a_new_batch_starts_the_key_file_fresh(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.keys_file.write_text("thk_live_from_yesterday\n")
    runner._open_batch()
    assert runner.keys_file.read_text() == ""


def test_a_second_batch_keeps_only_its_own_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    runner.cfg["count"] = 1
    keys = ["thk_live_first", "thk_live_second"]

    async def attempt(_browser: object, _idx: int) -> dict:
        return {"email": "lab@mail.test", "key": keys.pop(0), "live": True}

    runner.attempt = attempt
    _run_batch(runner, monkeypatch, FakeBrowser())
    _run_batch(runner, monkeypatch, FakeBrowser())
    assert runner.keys_file.read_text().splitlines() == ["thk_live_second"]
    assert len(runner.ledger.read_text().splitlines()) == 2


def test_a_run_that_cannot_start_a_browser_leaves_no_stale_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _farm(tmp_path)
    runner.keys_file.write_text("thk_live_from_yesterday\n")

    class DeadChromium:
        async def launch(self, **_kwargs: object) -> object:
            raise farm.PlaywrightError("no browser here")

    class DeadPlaywright:
        chromium = DeadChromium()

        async def __aenter__(self) -> DeadPlaywright:
            return self

        async def __aexit__(self, *_args: object) -> bool:
            return False

    monkeypatch.setattr(farm, "async_playwright", lambda: DeadPlaywright())
    with pytest.raises(farm.PlaywrightError):
        asyncio.run(runner.run())
    assert runner.keys_file.read_text() == ""


def test_activate_records_a_broken_inbox_as_a_reason(tmp_path: Path) -> None:
    runner = _farm(tmp_path)
    runner.client = StubFlow({"ok": True}, None, presses=[True])

    class Down:
        address = "lab@mail.test"

        async def wait_for_link(self, *_args: object) -> str | None:
            raise httpx.ConnectError("down")

    rec: dict = {"email": "lab@mail.test", "password": "pw-1", "label": "lab-1"}
    asyncio.run(runner._activate(None, rec, Down()))
    assert rec["reason"] == "mail:ConnectError"
