"""Driver helpers: the count shorthand, key stubs and ledger writes."""

from __future__ import annotations

import json
from pathlib import Path

import config
import farm


def test_count_shorthand_is_picked_up() -> None:
    count, rest = farm.count_flag(["--100", "--headed"])
    assert count == 100
    assert rest == ["--headed"]


def test_no_shorthand_leaves_args_alone() -> None:
    count, rest = farm.count_flag(["--count", "5"])
    assert count is None
    assert rest == ["--count", "5"]


def test_short_key_never_shows_the_middle() -> None:
    stub = farm.short_key("thk_live_abcdefghijklmnopqrstuvwxyz012345")
    assert stub.startswith("thk_live_abcde")
    assert stub.endswith("2345")
    assert "ghijkl" not in stub


def test_short_key_empty() -> None:
    assert farm.short_key("") == ""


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
