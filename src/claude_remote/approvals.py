"""Pending approval requests: one future per question put to the human."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass


@dataclass
class _Pending:
    chat_id: int
    future: asyncio.Future[bool]


class ApprovalBroker:
    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self._pending: dict[str, _Pending] = {}

    def open(self, chat_id: int) -> str:
        """Register a request and return its id, to be embedded in the buttons."""
        request_id = secrets.token_hex(4)
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = _Pending(chat_id, future)
        return request_id

    async def wait(self, request_id: str) -> bool | None:
        """The human's answer, or None if nobody answered in time."""
        pending = self._pending[request_id]
        try:
            async with asyncio.timeout(self._timeout):
                return await pending.future
        except TimeoutError:
            return None
        finally:
            self._pending.pop(request_id, None)

    def resolve(self, request_id: str, chat_id: int, approved: bool) -> bool:
        """Answer a request. False if it is unknown, expired or from another chat."""
        pending = self._pending.get(request_id)
        if pending is None or pending.chat_id != chat_id or pending.future.done():
            return False
        pending.future.set_result(approved)
        return True

    def deny_all(self, chat_id: int) -> None:
        """Refuse everything still open for a chat, e.g. when its turn is stopped."""
        for pending in self._pending.values():
            if pending.chat_id == chat_id and not pending.future.done():
                pending.future.set_result(False)
