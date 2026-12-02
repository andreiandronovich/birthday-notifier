from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramConflictError, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    ChatMemberUpdated,
    KeyboardButton,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
)

from app.access import Decision, evaluate_command, membership_action
from app.calendar import local_now
from app.clock import utcnow
from app.config import Settings
from app.db import transaction
from app.delivery import RecipientBlocked
from app.store import (
    admin_ids,
    allowed_chat_id_set,
    allowed_user_ids,
    get_settings,
    issue_login_token,
    list_people,
    people_for_window,
    record_denial,
    register_start,
)
from app.texts import (
    BUTTON_ADMIN,
    BUTTON_HELP,
    BUTTON_TODAY,
    BUTTON_UPCOMING,
    DigestLine,
    command_for_button,
    format_today,
    format_upcoming,
    login_link_text,
)

log = logging.getLogger("birthday.bot")
JOINED = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}
ABSENT = {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}


class TelegramSender:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def send_message(self, chat_id: int, text: str) -> None:
        try:
            await self.bot.send_message(chat_id, text)
        except TelegramForbiddenError as exc:
            raise RecipientBlocked(str(chat_id)) from exc


def build_dispatcher(sessionmaker, settings: Settings) -> Dispatcher:
    router = Router()
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    @router.message(CommandStart())
    async def on_start(message: Message) -> None:
        await _on_command(message, "start", sessionmaker, settings)

    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        await _on_command(message, "help", sessionmaker, settings)

    @router.message(Command("today"))
    async def on_today(message: Message) -> None:
        await _on_command(message, "today", sessionmaker, settings)

    @router.message(Command("upcoming"))
    async def on_upcoming(message: Message) -> None:
        await _on_command(message, "upcoming", sessionmaker, settings)

    @router.message(Command("admin"))
    async def on_admin(message: Message) -> None:
        await _on_command(message, "admin", sessionmaker, settings)

    @router.message(F.text)
    async def on_button(message: Message) -> None:
        command = command_for_button(message.text)
        if command is None:
            return
        await _on_command(message, command, sessionmaker, settings)

    @router.my_chat_member()
    async def on_membership(event: ChatMemberUpdated) -> None:
        await _on_membership(event, sessionmaker)

    return dispatcher


async def _on_command(message: Message, command: str, sessionmaker, settings: Settings) -> None:
    user = message.from_user
    if user is None:
        return
    chat_type = "private" if message.chat.type == ChatType.PRIVATE else "group"
    async with transaction(sessionmaker) as session:
        allowed = await allowed_user_ids(session)
        admins = await admin_ids(session)
        chats = await allowed_chat_id_set(session)
        app_settings = await get_settings(session)
        today = local_now(utcnow(), app_settings.timezone).date()
        people = await list_people(session)
        today_rows = people_for_window(people, today, app_settings.include_age, None, {0})
        upcoming_rows = people_for_window(people, today, app_settings.include_age, 30, None)
        outcome = evaluate_command(
            command=command,
            user_id=user.id,
            chat_type=chat_type,
            user_allowed=user.id in allowed,
            user_is_admin=user.id in admins,
            chat_allowed=message.chat.id in chats,
            today_text=format_today(
                [
                    DigestLine(row["person"].name, row["person"].relation, 0, row["age"])
                    for row in today_rows
                ]
            ),
            upcoming_text=format_upcoming(
                [
                    (
                        row["occasion"].month,
                        row["occasion"].day,
                        row["person"].name,
                        row["person"].relation,
                        row["age"],
                    )
                    for row in upcoming_rows
                ]
            ),
        )
        if outcome.record_denial:
            await record_denial(
                session,
                user_id=user.id,
                username=user.username,
                first_name=user.first_name,
                chat_type=chat_type,
            )
            log.info("denied user_id=%s chat_type=%s", user.id, chat_type)
        if outcome.register_start:
            await register_start(
                session,
                user_id=user.id,
                username=user.username,
                first_name=user.first_name,
            )
        link = None
        if outcome.send_login_link:
            token = await issue_login_token(session, user.id)
            if token:
                link = f"{settings.app_base_url.rstrip('/')}/login?token={token}"
        show_keyboard = chat_type == "private" and user.id in allowed
        admin_keyboard = user.id in admins
    if outcome.decision is Decision.SILENT:
        return
    markup = _private_keyboard(admin_keyboard) if show_keyboard else None
    if link:
        await message.answer(
            login_link_text(link),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=markup,
        )
        return
    if outcome.text:
        await message.answer(outcome.text, reply_markup=markup)


async def _on_membership(event: ChatMemberUpdated, sessionmaker) -> None:
    actor = event.from_user
    joined = event.new_chat_member.status in JOINED and event.old_chat_member.status in ABSENT
    async with transaction(sessionmaker) as session:
        chats = await allowed_chat_id_set(session)
        admins = await admin_ids(session)
        action = membership_action(
            chat_allowed=event.chat.id in chats,
            actor_is_admin=actor.id in admins,
            actor_id=actor.id,
            title=event.chat.title,
            chat_id=event.chat.id,
            joined=joined,
        )
    if action.leave:
        log.info("leave chat_id=%s", event.chat.id)
        await event.bot.leave_chat(event.chat.id)
        return
    if action.notify_user_id and action.notify_text:
        try:
            await event.bot.send_message(action.notify_user_id, action.notify_text)
        except Exception as exc:
            log.error("chat notify failed: %s", type(exc).__name__)


def _private_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text=BUTTON_TODAY), KeyboardButton(text=BUTTON_UPCOMING)],
        [KeyboardButton(text=BUTTON_HELP)],
    ]
    if is_admin:
        rows.append([KeyboardButton(text=BUTTON_ADMIN)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


async def install_commands(bot: Bot) -> None:
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="today", description="Кто сегодня"),
                BotCommand(command="upcoming", description="Ближайшие 30 дней"),
                BotCommand(command="help", description="Справка"),
            ]
        )
    except Exception as exc:
        log.error("commands setup failed: %s", type(exc).__name__)


async def poll_forever(bot: Bot, dispatcher: Dispatcher, stop: asyncio.Event) -> None:
    await install_commands(bot)
    delay = 2
    while not stop.is_set():
        try:
            await dispatcher.start_polling(
                bot,
                allowed_updates=["message", "my_chat_member"],
                handle_signals=False,
            )
            return
        except TelegramConflictError:
            log.warning("polling conflict")
        except Exception as exc:
            log.error("polling stopped: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
            return
        except TimeoutError:
            delay = min(delay * 2, 60)
