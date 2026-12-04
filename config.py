"""Configuration for the farmer.

Defaults live here in one place; ``config.json`` overrides what an operator
actually tunes (machine-local WARP binary, batch count). Nothing else in the
tree carries a literal path, URL, timeout or selector.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "site": "https://tokenharbor.ai",
    "signup_path": "/login?mode=signup",
    "dashboard_path": "/dashboard",
    "keys_page_path": "/dashboard/api-keys",
    "models_path": "/v1/models",
    "precheck_path": "/api/auth/signup-precheck?fp=",
    "privacy_path": "/api/me/privacy",
    "keys_post_path": "/api/keys",
    "count": 5,
    "headless": True,
    "retries": 3,
    "out_dir": "accounts",
    "label_prefix": "lab",
    "email_domain": "mailto.plus",
    "locale": "en-US",
    "viewport": {"width": 1440, "height": 900},
    "user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "browser_args": [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
    ],
    "password": {"length": 16, "suffix": "!7a"},
    "paths": {
        "ledger": "ledger.jsonl",
        "keys": "keys.txt",
        "state_suffix": ".state.json",
    },
    "selectors": {
        "email": "input[name=email]",
        "password": "input[name=password]",
        "age_checkbox": "input[type=checkbox]",
        "submit": "button[type=submit]",
    },
    "timeouts": {
        "page": 60.0,
        "element": 45.0,
        "settle": 3.5,
        "verify_round": 4.0,
        "mail_wait": 180.0,
        "mail_poll": 6.0,
        "click_wait": 5.0,
        "poll": 0.5,
        "retry_backoff": 3.0,
    },
    "rounds": {"signup": 60, "verify": 3, "consent": 3, "unreadable": 3},
    "warp": {
        "cli": "warp-cli",
        "proxy": "socks5://127.0.0.1:40000",
        "ip_service": "https://api64.ipify.org?format=json",
        "rotate_each": True,
        "attempts": 6,
        "boot_attempts": 20,
        "boot_poll": 2.0,
        "rotate_poll": 2.0,
        "rotate_settle": 5.0,
        "timeout_cli": 60.0,
        "timeout_register": 90.0,
        "timeout_ip": 25.0,
        "timeout_probe": 12.0,
        "timeout_rotate": 45.0,
        "timeout_precheck": 20.0,
    },
    "mail": {
        "api": "https://tempmail.plus/api",
        "mails_path": "/mails",
        "list_limit": 20,
        "read_limit": 3,
        "local_prefix": "th",
        "local_alphabet": "abcdefghijklmnopqrstuvwxyz0123456789",
        "local_size": 12,
        "epin_low": 1000,
        "epin_high": 9999,
    },
}


class ConfigError(RuntimeError):
    """Raised when the config file exists but cannot be used."""


# Quoting widths for text that reaches a log or the ledger: enough to identify
# the page or body, short enough that a whole dump never lands in a record.
ERROR_CHARS = 160
RAW_CHARS = 200
BODY_CHARS = 400
REASON_CHARS = 120

# Name of the override file an operator edits; the only path the tool assumes.
CONFIG_FILE = "config.json"


def merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursive dict merge; ``override`` wins, unknown keys are kept.

    The base is deep-copied: callers edit what they get, and a shallow copy
    would let one caller's tweak rewrite ``DEFAULTS`` for every later load.
    """
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def load(path: str | Path = CONFIG_FILE) -> dict[str, Any]:
    """Read ``path`` over the defaults. Missing file means defaults only."""
    file = Path(path)
    if not file.exists():
        return validate(merge(DEFAULTS, {}))
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{file}: invalid JSON at line {exc.lineno}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{file}: unreadable ({exc})") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{file}: top level must be an object")
    return validate(merge(DEFAULTS, raw))


def positive(value: Any, name: str) -> int:
    """Validate a count that has to be a whole number of one or more."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ConfigError(f"{name} must be a positive integer, got {value!r}")
    return value


def numbers(
    cfg: dict[str, Any], prefix: str = ""
) -> Iterator[tuple[str, int | float]]:
    """Every numeric leaf under its dotted name, so one walk checks them all."""
    for key, value in cfg.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            yield from numbers(value, f"{name}.")
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield name, value


def pick(cfg: dict[str, Any], name: str) -> Any:
    """Value at a dotted name; a missing key is a config error, not a crash."""
    node: Any = cfg
    for part in name.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError(f"{name} is missing")
        node = node[part]
    return node


def validate(cfg: dict[str, Any]) -> dict[str, Any]:
    """Refuse a config whose numbers cannot drive a run.

    The walk follows ``DEFAULTS``: an int default has to arrive as a positive
    int, a float default as a positive number. A new default is checked
    without a second list to keep in step.
    """
    for name, want in numbers(DEFAULTS):
        value = pick(cfg, name)
        if isinstance(want, int):
            positive(value, name)
        elif (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or value <= 0
        ):
            raise ConfigError(
                f"{name} must be a positive number, got {value!r}"
            )
    return cfg


def url(cfg: dict[str, Any], path_key: str) -> str:
    """Join the site with a configured path."""
    return f"{cfg['site'].rstrip('/')}{cfg[path_key]}"
