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

import th

LOG = logging.getLogger(__name__)

LINK_RE = re.compile(r"""https?://[^\s"'<>)]+""", re.I)
LINK_TAIL = ".,;:)\"'"
POLL_ERRORS = (httpx.HTTPError, OSError, ValueError)


def hopeless(exc: BaseException) -> bool:
    """True for a mail API answer that will not change inside the window.

    A refused epin or a moved path stays refused; a rate limit, a server
    error or a dropped connection may not.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    code = exc.response.status_code
    return 400 <= code < 500 and code != 429


def poll_reason(exc: BaseException) -> str:
    """Error name and HTTP status only: the URL carries the address and epin."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{type(exc).__name__} {exc.response.status_code}"
    return type(exc).__name__


class Inbox:
    """Shared polling over a provider-specific ``messages`` call."""

    address: str = ""

    def __init__(self) -> None:
        """Start with nothing cached; the first refresh fills it."""
        self._cached: list[dict[str, str]] = []

    async def messages(self) -> list[dict[str, str]]:
        """Newest-first mail as ``{id, subject, body}``; provider fills it."""
        raise NotImplementedError

    async def _refresh(self) -> None:
        """Replace the cache; a provider error leaves the last good list."""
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

    async def _poll(
        self, match: Callable[[], str | None], timeout: float, poll: float
    ) -> str | None:
        """Refresh until ``match`` finds something or the window closes."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = await self._attempt(match)
            if found is not None:
                return found
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll, remaining))
        return None

    async def _attempt(self, match: Callable[[], str | None]) -> str | None:
        """One refresh and match; a hopeless answer is raised, not retried."""
        try:
            await self._refresh()
        except POLL_ERRORS as exc:
            if hopeless(exc):
                raise
            LOG.warning("inbox poll failed: %s", poll_reason(exc))
            return None
        return match()

    async def wait_for_link(
        self, needle: str, timeout: float, poll: float
    ) -> str | None:
        """First matching link, or ``None`` when the window closes."""
        return await self._poll(
            lambda: next(iter(self.links(needle)), None), timeout, poll
        )


class TempMail(Inbox):
    """tempmail.plus inbox; the domain that passes and actually receives."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        """Pick the address and the epin that reads it, both from config."""
        super().__init__()
        self.cfg = cfg
        self.mail = cfg["mail"]
        low, high = int(self.mail["epin_low"]), int(self.mail["epin_high"])
        self.epin = str(secrets.randbelow(high - low + 1) + low)
        local = str(self.mail["local_prefix"]) + th.random_string(
            str(self.mail["local_alphabet"]), int(self.mail["local_size"])
        )
        self.address = f"{local}@{cfg['email_domain']}"
        self._bodies: dict[str, str] = {}

    def _client(self) -> httpx.Client:
        """Mail API client; the machine's shell proxy would break it."""
        timeout = float(self.cfg["timeouts"]["page"])
        return httpx.Client(timeout=timeout, trust_env=False)

    def _json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """One mail API call, with the object-shape check at the edge."""
        with self._client() as client:
            reply = client.get(url, params=params)
            reply.raise_for_status()
            data = reply.json()
        if not isinstance(data, dict):
            raise ValueError("mail body is not an object")
        return data

    def _list(self) -> list[dict[str, Any]]:
        """The newest mails as rows, whatever junk the list carries dropped."""
        data = self._json(
            f"{self.mail['api']}{self.mail['mails_path']}",
            {
                "email": self.address,
                "epin": self.epin,
                "limit": self.mail["list_limit"],
            },
        )
        rows = data.get("mail_list") or []
        if not isinstance(rows, list):
            raise ValueError("mail_list is not a list")
        return [row for row in rows if isinstance(row, dict)]

    def _read(self, mail_id: str) -> str:
        """Body and HTML of one mail, fetched once and kept once non-empty.

        The list can show a mail a moment before its body exists; caching that
        empty answer would keep it empty for every later poll.
        """
        if mail_id in self._bodies:
            return self._bodies[mail_id]
        data = self._json(
            f"{self.mail['api']}{self.mail['mails_path']}/{mail_id}",
            {"email": self.address, "epin": self.epin},
        )
        body = f"{data.get('body') or ''} {data.get('html') or ''}"
        if body.strip():
            self._bodies[mail_id] = body
        return body

    async def messages(self) -> list[dict[str, str]]:
        """Newest-first mail; the blocking HTTP calls run off the loop."""
        return await asyncio.to_thread(self._fetch)

    def _fetch(self) -> list[dict[str, str]]:
        """Bodies for the newest few only; every other mail costs a request."""
        limit = int(self.mail["read_limit"])
        return [
            {
                "id": str(row.get("mail_id", "")),
                "subject": str(row.get("subject", "")),
                "body": self._read(str(row.get("mail_id", ""))),
            }
            for row in self._list()[:limit]
        ]


def make(cfg: dict[str, Any]) -> TempMail:
    """The inbox the farmer uses. One provider is wired today."""
    return TempMail(cfg)
