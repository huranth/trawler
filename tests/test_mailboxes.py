"""Inbox polling and shared link handling."""

from __future__ import annotations

import asyncio

import httpx
import pytest

import config
import mailboxes
from mailboxes import Inbox, TempMail


class FakeInbox(Inbox):
    """Inbox with canned bodies, so the polling logic runs without network."""

    def __init__(self, bodies: list[str]) -> None:
        super().__init__()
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


def test_temp_mail_address_uses_configured_domain() -> None:
    cfg = config.load("missing.json")
    box = TempMail(cfg)
    assert box.address.endswith("@" + cfg["email_domain"])
    assert len(box.epin) == 4
    assert int(box.epin) >= cfg["mail"]["epin_low"]
    assert int(box.epin) <= cfg["mail"]["epin_high"]


def test_temp_mail_rejects_a_list_body(monkeypatch) -> None:
    cfg = config.load("missing.json")
    box = TempMail(cfg)

    class Reply:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> list:
            return []

    class Client:
        def __enter__(self) -> "Client":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def get(self, url: str, params: dict) -> Reply:
            return Reply()

    monkeypatch.setattr(box, "_client", lambda: Client())
    with pytest.raises(ValueError, match="not an object"):
        box._list()


def test_poll_reason_drops_the_url_and_keeps_the_status() -> None:
    request = httpx.Request("GET", "https://tempmail.plus/api?email=a@b&epin=1")
    response = httpx.Response(429, request=request)
    exc = httpx.HTTPStatusError("429", request=request, response=response)
    assert mailboxes.poll_reason(exc) == "HTTPStatusError 429"


def test_poll_reason_drops_a_connection_url() -> None:
    exc = httpx.ConnectError("failed for https://tempmail.plus/x?email=a")
    assert mailboxes.poll_reason(exc) == "ConnectError"


def test_temp_mail_reads_only_the_newest_few(monkeypatch) -> None:
    cfg = config.load("missing.json")
    box = TempMail(cfg)
    rows = [{"mail_id": str(n), "subject": "s"} for n in range(9)]
    reads: list[str] = []

    monkeypatch.setattr(box, "_list", lambda: rows)
    monkeypatch.setattr(
        box, "_read", lambda mail_id: reads.append(mail_id) or "body"
    )
    fetched = box._fetch()
    assert len(fetched) == cfg["mail"]["read_limit"]
    assert reads == ["0", "1", "2"]
