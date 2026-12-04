"""Process-level wiring: flags reach config, the exit code comes back."""

from __future__ import annotations

import pytest

import config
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
def stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(farm, "Farm", StubFarm)
    StubFarm.code = 0


def test_shorthand_sets_count() -> None:
    farm.main(["--100"])
    assert StubFarm.seen["count"] == 100


def test_explicit_count_wins_over_config() -> None:
    assert config.DEFAULTS["count"] != 7
    farm.main(["--count", "7"])
    assert StubFarm.seen["count"] == 7


def test_headed_flips_headless() -> None:
    farm.main(["--headed"])
    assert StubFarm.seen["headless"] is False


def test_keep_warp_stops_per_account_rotation() -> None:
    farm.main(["--keep-warp"])
    assert StubFarm.seen["warp"]["rotate_each"] is False


def test_run_failure_code_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    StubFarm.code = 1
    assert farm.main(["--1"]) == 1


def test_zero_count_is_rejected() -> None:
    with pytest.raises(config.ConfigError):
        farm.main(["--count", "0"])
