"""Config loading, merging and validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import config


def test_missing_file_returns_defaults(tmp_path: Path) -> None:
    cfg = config.load(tmp_path / "absent.json")
    assert cfg["site"] == config.DEFAULTS["site"]
    assert cfg["timeouts"]["page"] == config.DEFAULTS["timeouts"]["page"]


def test_override_wins_and_unknown_keys_survive(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"site": "https://lab.test", "extra": 1}))
    cfg = config.load(path)
    assert cfg["site"] == "https://lab.test"
    assert cfg["extra"] == 1


def test_nested_override_keeps_siblings(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"warp": {"rotate_each": False}}))
    cfg = config.load(path)
    assert cfg["warp"]["rotate_each"] is False
    assert cfg["warp"]["proxy"] == config.DEFAULTS["warp"]["proxy"]


def test_invalid_json_names_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{nope")
    with pytest.raises(config.ConfigError, match="invalid JSON"):
        config.load(path)


def test_non_object_top_level_rejected(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("[1, 2]")
    with pytest.raises(config.ConfigError, match="top level"):
        config.load(path)


@pytest.mark.parametrize("value", [0, -3, True, "5", 1.5, None])
def test_positive_rejects_bad_counts(value: object) -> None:
    with pytest.raises(config.ConfigError):
        config.positive(value, "count")


def test_positive_accepts_one() -> None:
    assert config.positive(1, "count") == 1


def test_url_joins_without_double_slash() -> None:
    cfg = {"site": "https://lab.test/", "dashboard_path": "/dashboard"}
    assert config.url(cfg, "dashboard_path") == "https://lab.test/dashboard"


def test_a_loaded_config_cannot_edit_the_defaults(tmp_path: Path) -> None:
    first = config.load(tmp_path / "absent.json")
    first["timeouts"]["page"] = 1.0
    first["warp"]["rotate_each"] = False
    second = config.load(tmp_path / "absent.json")
    assert second["timeouts"]["page"] == config.DEFAULTS["timeouts"]["page"]
    assert second["warp"]["rotate_each"] is True


def test_an_unreadable_config_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(config.ConfigError, match="unreadable"):
        config.load(tmp_path)


def test_validate_refuses_a_timeout_that_is_not_a_number(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"timeouts": {"page": "soon"}}))
    with pytest.raises(config.ConfigError, match="timeouts.page"):
        config.load(path)


def test_validate_refuses_a_zero_round_count(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"rounds": {"verify": 0}}))
    with pytest.raises(config.ConfigError, match="rounds.verify"):
        config.load(path)


def test_numbers_walk_finds_the_nested_leaves() -> None:
    found = dict(config.numbers({"a": 1, "b": {"c": 2.5, "d": "x", "e": True}}))
    assert found == {"a": 1, "b.c": 2.5}
