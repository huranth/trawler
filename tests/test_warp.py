"""WARP output parsing and precheck mapping."""

from __future__ import annotations

import pytest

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
