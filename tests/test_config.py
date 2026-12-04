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


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"timeouts": {"page": "soon"}}, "timeouts.page"),
        ({"rounds": {"verify": 0}}, "rounds.verify"),
        ({"headless": "false"}, "headless"),
        ({"site": "  "}, "site"),
    ],
)
def test_a_value_that_cannot_drive_a_run_is_refused(
    override: dict, field: str, tmp_path: Path
) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(override))
    with pytest.raises(config.ConfigError, match=field):
        config.load(path)


def test_the_walk_finds_every_leaf_under_its_dotted_name() -> None:
    found = dict(config.leaves({"a": 1, "b": {"c": 2.5, "d": "x", "e": True}}))
    assert found == {"a": 1, "b.c": 2.5, "b.d": "x", "b.e": True}


def test_a_relative_output_folder_resolves_against_the_tool(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"out_dir": "somewhere"}))
    out = config.load(path)["out_dir"]
    assert Path(out).is_absolute()
    assert Path(out) == config.BASE / "somewhere"


def test_an_absolute_output_folder_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"out_dir": str(tmp_path / "out")}))
    assert config.load(path)["out_dir"] == str(tmp_path / "out")
