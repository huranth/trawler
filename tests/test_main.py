"""Process-level wiring: flags reach config, the exit code comes back."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import farm


class StubFarm:
    """Swallows the run and remembers the config it was handed."""

    seen: dict = {}
    code = 0

    def __init__(self, cfg: dict) -> None:
        StubFarm.seen = cfg

    async def run(self) -> int:
        return StubFarm.code


@pytest.fixture(autouse=True)
def _stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(farm, "Farm", StubFarm)
    StubFarm.code = 0


def test_shorthand_sets_count() -> None:
    farm.main(["--100"])
    assert StubFarm.seen["count"] == 100


def _written(tmp_path: Path, body: dict) -> str:
    """A config file holding ``body``, ready to hand to ``--config``."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps(body))
    return str(path)


def test_explicit_count_is_used() -> None:
    farm.main(["--count", "7"])
    assert StubFarm.seen["count"] == 7


def test_two_count_flags_are_refused() -> None:
    assert farm.main(["--100", "--count", "7"]) == 2


def test_config_count_is_the_fallback(tmp_path: Path) -> None:
    farm.main(["--config", _written(tmp_path, {"count": 4})])
    assert StubFarm.seen["count"] == 4


@pytest.mark.parametrize(
    "body",
    [{"retries": 0}, {"timeouts": {"page": "soon"}}],
)
def test_a_config_number_that_cannot_drive_a_run_exits_two(
    body: dict, tmp_path: Path
) -> None:
    assert farm.main(["--config", _written(tmp_path, body)]) == 2


def test_config_headless_survives_without_a_flag(tmp_path: Path) -> None:
    farm.main(["--config", _written(tmp_path, {"headless": False})])
    assert StubFarm.seen["headless"] is False


def test_headed_flips_headless() -> None:
    farm.main(["--headed"])
    assert StubFarm.seen["headless"] is False


def test_headless_flag_keeps_it_on() -> None:
    farm.main(["--headless"])
    assert StubFarm.seen["headless"] is True


def test_keep_warp_stops_per_account_rotation() -> None:
    farm.main(["--keep-warp"])
    assert StubFarm.seen["warp"]["rotate_each"] is False


def test_run_failure_code_surfaces() -> None:
    StubFarm.code = 1
    assert farm.main(["--1"]) == 1


def test_zero_count_is_a_config_error() -> None:
    assert farm.main(["--count", "0"]) == 2


@pytest.mark.parametrize("shape", ["unreadable", "directory"])
def test_a_config_that_cannot_be_read_exits_two(
    shape: str, tmp_path: Path
) -> None:
    if shape == "directory":
        source = tmp_path
    else:
        source = tmp_path / "config.json"
        source.write_text("{nope")
    assert farm.main(["--config", str(source)]) == 2
