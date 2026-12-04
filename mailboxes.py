"""Receiving mailboxes.

tokenharbor delivers to ``@mailto.plus`` (tempmail.plus) and rejects the usual
disposable domains at signup. That inbox is API-only: list, read, done - no
account, no IMAP. An address and its epin are enough to read it, so both go
into the ledger with each account.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from typing import Any, Callable

import httpx

LOG = logging.getLogger(__name__)

CODE_RE = re.compile(r"\b(\d{6})\b")
LINK_RE = re.compile(r"""https?://[^\s"'<>)]+""", re.I)
LINK_TAIL = ".,;:)\"'"
POLL_ERRORS = (httpx.HTTPError, OSError, ValueError)


class Inbox:
    """Shared polling over a provider-specific ``messages`` call."""

    address: str = ""
    _cached: list[dict[str, str]] = []

    async def messages(self) -> list[dict[str, str]]:
        """Newest-first mail as ``{id, subject, body}``; provider fills it."""
        raise NotImplementedError

    async def _refresh(self) -> None:
        self._cached = await self.messages()

    def links(self, needle: str) -> list[str]:
        """Every link in the cached mail whose URL contains ``needle``."""
        found: list[str] = []
        for message in self._cached:
            body = message["body"].replace("&amp;", "&")
            for link in LINK_RE.findall(body):
                if needle in link:
                    found.append(link.rstrip(LINK_TAIL))
        return found

    def code(self) -> str | None:
        """First six-digit code found in the cached mail."""
        for message in self._cached:
            hit = CODE_RE.search(message["body"])
            if hit:
                return hit.group(1)
        return None

    async def _poll(
        self, match: Callable[[], str | None], timeout: float, poll: float
    ) -> str | None:
        """Refresh until ``match`` finds something or the window closes."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                await self._refresh()
            except POLL_ERRORS as exc:
                LOG.warning("inbox poll failed: %s", type(exc).__name__)
            else:
                found = match()
                if found is not None:
                    return found
            await asyncio.sleep(poll)
        return None

    async def wait_for_link(
        self, needle: str, timeout: float, poll: float
    ) -> str | None:
        """First matching link, or ``None`` when the window closes."""
        return await self._poll(
            lambda: next(iter(self.links(needle)), None), timeout, poll
        )

    async def wait_for_code(self, timeout: float, poll: float) -> str | None:
        """Six-digit code if the site ever goes back to codes."""
        return await self._poll(self.code, timeout, poll)


class TempMail(Inbox):
    """tempmail.plus inbox; the domain that passes and actually receives."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        self.mail = cfg["mail"]
        low, high = int(self.mail["epin_low"]), int(self.mail["epin_high"])
        self.epin = str(secrets.randbelow(high - low) + low)
        local = "th" + "".join(
            secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789")
            for _ in range(12)
        )
        self.address = f"{local}@{cfg['email_domain']}"
        self._cached: list[dict[str, str]] = []

    def _client(self) -> httpx.Client:
        """Mail API client; the machine's shell proxy would break it."""
        timeout = float(self.cfg["timeouts"]["page"])
        return httpx.Client(timeout=timeout, trust_env=False)

    def _list(self) -> list[dict[str, Any]]:
        with self._client() as client:
            reply = client.get(
                f"{self.mail['api']}/mails",
                params={
                    "email": self.address,
                    "epin": self.epin,
                    "limit": self.mail["list_limit"],
                },
            )
            reply.raise_for_status()
            data = reply.json()
        return data.get("mail_list") or []

    def _read(self, mail_id: str) -> str:
        with self._client() as client:
            reply = client.get(
                f"{self.mail['api']}/mails/{mail_id}",
                params={"email": self.address, "epin": self.epin},
            )
            reply.raise_for_status()
            data = reply.json()
        return f"{data.get('body') or ''} {data.get('html') or ''}"

    async def messages(self) -> list[dict[str, str]]:
        return await asyncio.to_thread(self._fetch)

    def _fetch(self) -> list[dict[str, str]]:
        return [
            {
                "id": str(item.get("mail_id", "")),
                "subject": str(item.get("subject", "")),
                "body": self._read(str(item.get("mail_id", ""))),
            }
            for item in self._list()
        ]


def make(cfg: dict[str, Any]) -> Inbox:
    """The inbox the farmer uses. One provider is wired today."""
    return TempMail(cfg)
