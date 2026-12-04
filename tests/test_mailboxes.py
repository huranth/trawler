"""Inbox polling and shared link handling."""

from __future__ import annotations

import asyncio

import pytest

import config
from mailboxes import Inbox, TempMail


class FakeInbox(Inbox):
    """Inbox with canned bodies, so the polling logic runs without network."""

    def __init__(self, bodies: list[str]) -> None:
        self.bodies = bodies

    async def messages(self) -> list[dict[str, str]]:
        return [
            {"id": str(i), "subject": "s", "body": body}
            for i, body in enumerate(self.bodies)
        ]


def test_links_unescapes_and_trims() -> None:
    box = FakeInbox([])
    box._cached = [
        {
            "id": "1",
            "subject": "s",
            "body": '<a href="https://lab.test/verify?token=ab&amp;x=1">go</a>.',
        }
    ]
    assert box.links("lab.test") == ["https://lab.test/verify?token=ab&x=1"]


def test_links_skips_other_hosts() -> None:
    box = FakeInbox([])
    box._cached = [
        {"id": "1", "subject": "s", "body": "https://elsewhere.test/v?token=x"}
    ]
    assert box.links("lab.test") == []


def test_links_trims_sentence_punctuation() -> None:
    box = FakeInbox([])
    box._cached = [
        {
            "id": "1",
            "subject": "s",
            "body": "open https://lab.test/v?t=abc. Thanks",
        }
    ]
    assert box.links("lab.test") == ["https://lab.test/v?t=abc"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            "read https://lab.test/verify?token=abc now",
            "https://lab.test/verify?token=abc",
        ),
        ("nothing here", None),
    ],
)
def test_wait_for_link(body: str, expected: str | None) -> None:
    box = FakeInbox([body])
    got = asyncio.run(box.wait_for_link("lab.test", timeout=0.2, poll=0.01))
    assert got == expected


def test_wait_for_code_reads_six_digits() -> None:
    box = FakeInbox(["your code is 123456"])
    code = asyncio.run(box.wait_for_code(timeout=1.0, poll=0.01))
    assert code == "123456"


def test_temp_mail_address_uses_configured_domain() -> None:
    cfg = config.load("missing.json")
    box = TempMail(cfg)
    assert box.address.endswith("@" + cfg["email_domain"])
    assert box.epin.isdigit()
    assert len(box.epin) == 4
