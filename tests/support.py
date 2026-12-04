"""Doubles shared by the tests: one canned HTTP reply, nothing else."""

from __future__ import annotations

from typing import Any


class StubReply:
    """httpx reply stand-in carrying whatever body the test wants."""

    def __init__(self, body: Any, status: int = 200) -> None:
        self.body = body
        self.status_code = status

    def json(self) -> Any:
        return self.body
