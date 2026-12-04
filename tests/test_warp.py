"""WARP output parsing, precheck mapping, CLI errors, exit address checks."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest
from support import StubClient

import config
import warp


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("Status update: Connected\nNetwork: healthy", "connected"),
        ("Status update: Disconnected\nReason: manual", "disconnected"),
        ("Status update: Connecting", "connecting"),
        ("", "unknown"),
        ("garbage", "unknown"),
    ],
)
def test_parse_status(output: str, expected: str) -> None:
    assert warp.parse_status(output) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ('{"needCaptcha": false, "token": "x"}', False),
        ('{"needCaptcha": true}', True),
        ("{}", True),
        ("not json", True),
        ("[]", True),
    ],
)
def test_parse_precheck(payload: str, expected: bool) -> None:
    assert warp.parse_precheck(payload) == expected


def _warp() -> warp.Warp:
    return warp.Warp(config.load("missing.json"))


class Done:
    """Stand-in for a finished subprocess."""

    def __init__(
        self, stdout: str = "", stderr: str = "", code: int = 0
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = code


def _raise(exc: BaseException):
    def fake(*_: Any, **__: Any) -> Done:
        raise exc

    return fake


def test_cli_raises_when_the_binary_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        warp.subprocess, "run", _raise(FileNotFoundError("nope"))
    )
    with pytest.raises(warp.WarpError, match="not runnable"):
        _warp().status()


def test_cli_raises_when_the_daemon_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hung = subprocess.TimeoutExpired(cmd="warp-cli", timeout=60)
    monkeypatch.setattr(warp.subprocess, "run", _raise(hung))
    with pytest.raises(warp.WarpError, match="timed out"):
        _warp().status()


def test_cli_keeps_a_tolerated_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        warp.subprocess,
        "run",
        lambda *_, **__: Done("nothing registered", code=1),
    )
    assert _warp().cli("registration", "delete") == "nothing registered"


def test_cli_raises_on_a_fatal_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        warp.subprocess, "run", lambda *_, **__: Done("quota", code=3)
    )
    with pytest.raises(warp.WarpError, match="exited 3: quota"):
        _warp().cli("registration", "new", must=True)


def _stub_client(monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
    def client(_self: warp.Warp, timeout: float | None = None) -> StubClient:
        return StubClient(body)

    monkeypatch.setattr(warp.Warp, "_client", client)


def test_exit_ip_reads_the_address(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_client(monkeypatch, {"ip": "203.0.113.7"})
    assert _warp().exit_ip() == "203.0.113.7"


@pytest.mark.parametrize("body", [{}, {"ip": ""}, ["203.0.113.7"], "text"])
def test_exit_ip_refuses_a_body_without_an_address(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    _stub_client(monkeypatch, body)
    with pytest.raises(warp.WarpError, match="no address"):
        _warp().exit_ip()


def test_ensure_gives_up_when_the_proxy_never_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _warp()
    unit.warp.update(boot_attempts=1, boot_poll=0.0)
    monkeypatch.setattr(warp.Warp, "cli", lambda self, *_, **__: "connected")

    def down(self: warp.Warp, timeout: float | None = None) -> str:
        raise warp.WarpError("proxy unreachable")

    monkeypatch.setattr(warp.Warp, "exit_ip", down)
    with pytest.raises(warp.WarpError, match="did not come up"):
        unit.ensure()


def test_rotate_gives_up_when_the_address_never_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _warp()
    unit.warp.update(rotate_settle=0.0, rotate_poll=0.0, timeout_rotate=0.01)
    monkeypatch.setattr(warp.Warp, "cli", lambda self, *_, **__: "")
    monkeypatch.setattr(
        warp.Warp, "exit_ip", lambda self, timeout=None: "203.0.113.7"
    )
    with pytest.raises(warp.WarpError, match="no new exit"):
        unit.rotate()


def test_clean_returns_an_exit_that_needs_no_captcha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _warp()
    monkeypatch.setattr(warp.Warp, "ensure", lambda self: None)
    monkeypatch.setattr(warp.Warp, "needs_captcha", lambda self: False)
    monkeypatch.setattr(
        warp.Warp, "exit_ip", lambda self, timeout=None: "203.0.113.9"
    )
    assert unit.clean() == "203.0.113.9"


def test_clean_rotates_past_a_flagged_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _warp()
    unit.warp["attempts"] = 2
    flags = [True, False]
    monkeypatch.setattr(warp.Warp, "ensure", lambda self: None)
    monkeypatch.setattr(warp.Warp, "needs_captcha", lambda self: flags.pop(0))
    monkeypatch.setattr(warp.Warp, "rotate", lambda self: "203.0.113.8")
    monkeypatch.setattr(
        warp.Warp, "exit_ip", lambda self, timeout=None: "203.0.113.9"
    )
    assert unit.clean() == "203.0.113.9"
    assert flags == []


def test_clean_rotates_when_the_precheck_itself_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _warp()
    unit.warp["attempts"] = 2
    probes: list[int] = []

    def precheck(_self: warp.Warp) -> bool:
        probes.append(1)
        if len(probes) == 1:
            raise warp.WarpError("probe timed out")
        return False

    monkeypatch.setattr(warp.Warp, "ensure", lambda self: None)
    monkeypatch.setattr(warp.Warp, "needs_captcha", precheck)
    monkeypatch.setattr(warp.Warp, "rotate", lambda self: "203.0.113.8")
    monkeypatch.setattr(
        warp.Warp, "exit_ip", lambda self, timeout=None: "203.0.113.9"
    )
    assert unit.clean() == "203.0.113.9"
    assert len(probes) == 2


def test_clean_does_not_rotate_after_the_last_precheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _warp()
    unit.warp["attempts"] = 2
    rotations: list[int] = []
    monkeypatch.setattr(warp.Warp, "ensure", lambda self: None)
    monkeypatch.setattr(warp.Warp, "needs_captcha", lambda self: True)

    def rotate(_self: warp.Warp) -> str:
        rotations.append(1)
        return "203.0.113.8"

    monkeypatch.setattr(warp.Warp, "rotate", rotate)
    with pytest.raises(warp.WarpError, match="wanted a captcha"):
        unit.clean()
    assert len(rotations) == 1
