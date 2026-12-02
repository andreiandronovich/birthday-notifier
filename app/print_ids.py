from __future__ import annotations

import asyncio
import os
import sys

from aiogram import Bot
from aiogram.exceptions import TelegramConflictError

from app.texts import POLLING_CONFLICT


async def _run() -> int:
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        print("Не задан BOT_TOKEN.", file=sys.stderr)
        return 1
    bot = Bot(token)
    try:
        updates = await bot.get_updates(limit=20, timeout=1)
    except TelegramConflictError:
        print(POLLING_CONFLICT, file=sys.stderr)
        return 1
    finally:
        await bot.session.close()
    printed = False
    for update in updates:
        message = update.message or update.edited_message
        member = update.my_chat_member
        user = None
        chat = None
        if message is not None:
            user = message.from_user
            chat = message.chat
        elif member is not None:
            user = member.from_user
            chat = member.chat
        if user is None or chat is None:
            continue
        name = " ".join(part for part in (user.first_name, user.last_name) if part)
        print(f"user_id={user.id} chat_id={chat.id} name={name}")
        printed = True
    if not printed:
        print("Нет новых сообщений. Напишите боту в личке и повторите.", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    sys.exit(asyncio.run(_run()))


if __name__ == "__main__":
    main()
