from __future__ import annotations

from typing import Protocol


class RecipientBlocked(Exception):
    """The recipient has not started the bot or has blocked it."""


class MessageSender(Protocol):
    async def send_message(self, chat_id: int, text: str) -> None: ...


class MemorySender:
    def __init__(self, blocked: set[int] | None = None) -> None:
        self.messages: list[tuple[int, str]] = []
        self.blocked = blocked or set()

    async def send_message(self, chat_id: int, text: str) -> None:
        if chat_id in self.blocked:
            raise RecipientBlocked(str(chat_id))
        self.messages.append((chat_id, text))
