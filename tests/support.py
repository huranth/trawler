"""Doubles shared by the tests: one canned HTTP reply and its clients."""

from __future__ import annotations

from typing import Any


class StubReply:
    """httpx reply stand-in carrying whatever body the test wants."""

    def __init__(self, body: Any, status: int = 200) -> None:
        self.body = body
        self.status_code = status

    def json(self) -> Any:
        """The canned body, exactly as it was handed in."""
        return self.body

    def raise_for_status(self) -> None:
        """Never raises: every double answers 200 unless it says otherwise."""
        return None


class StubClient:
    """Sync httpx.Client stand-in returning one canned reply."""

    def __init__(self, body: Any) -> None:
        self.reply = StubReply(body)

    def __enter__(self) -> "StubClient":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get(self, *_args: object, **_kwargs: object) -> StubReply:
        """The canned reply, whatever URL was asked for."""
        return self.reply


class StubAsyncClient:
    """Async httpx.AsyncClient stand-in returning one canned reply."""

    def __init__(self, body: Any) -> None:
        self.reply = StubReply(body)

    async def __aenter__(self) -> "StubAsyncClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def get(self, *_args: object, **_kwargs: object) -> StubReply:
        """The canned reply, whatever URL was asked for."""
        return self.reply
