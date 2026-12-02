from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from app.texts import (
    ADMIN_GO_PRIVATE,
    ADMIN_ONLY,
    HELP,
    START_GROUP,
    START_PRIVATE,
    denial_text,
)


class Decision(str, Enum):
    ALLOW = "allow"
    DENY = "deny"
    SILENT = "silent"


@dataclass(frozen=True)
class CommandOutcome:
    decision: Decision
    text: str | None = None
    record_denial: bool = False
    register_start: bool = False
    send_login_link: bool = False


def can_drop_admin(admin_ids: set[int], target_id: int) -> bool:
    return len(admin_ids - {target_id}) >= 1


def broadcast_user_ids(
    requested: list[int],
    allowed_ids: set[int],
    started_ids: set[int],
) -> list[int]:
    seen: list[int] = []
    for user_id in requested:
        if user_id in allowed_ids and user_id in started_ids and user_id not in seen:
            seen.append(user_id)
    return seen


def broadcast_chat_ids(requested: list[int], allowed_chat_ids: set[int]) -> list[int]:
    seen: list[int] = []
    for chat_id in requested:
        if chat_id in allowed_chat_ids and chat_id not in seen:
            seen.append(chat_id)
    return seen


@dataclass(frozen=True)
class MembershipAction:
    leave: bool
    notify_user_id: int | None
    notify_text: str | None


def membership_action(
    *,
    chat_allowed: bool,
    actor_is_admin: bool,
    actor_id: int,
    title: str | None,
    chat_id: int,
    joined: bool,
) -> MembershipAction:
    if not joined or chat_allowed:
        return MembershipAction(False, None, None)
    if actor_is_admin:
        from app.texts import pending_chat_text

        return MembershipAction(False, actor_id, pending_chat_text(title, chat_id))
    return MembershipAction(True, None, None)


def evaluate_command(
    *,
    command: str,
    user_id: int,
    chat_type: str,
    user_allowed: bool,
    user_is_admin: bool,
    chat_allowed: bool,
    today_text: str = "",
    upcoming_text: str = "",
) -> CommandOutcome:
    private = chat_type == "private"
    if not private and not chat_allowed:
        return CommandOutcome(Decision.SILENT)
    if not user_allowed:
        return CommandOutcome(
            Decision.DENY,
            denial_text(user_id),
            record_denial=True,
            register_start=private,
        )
    if command == "start":
        if private:
            return CommandOutcome(Decision.ALLOW, START_PRIVATE, register_start=True)
        return CommandOutcome(Decision.ALLOW, START_GROUP)
    if command == "help":
        text = HELP if not user_is_admin else HELP + "\n/admin — ссылка в панель"
        return CommandOutcome(Decision.ALLOW, text)
    if command == "today":
        return CommandOutcome(Decision.ALLOW, today_text)
    if command == "upcoming":
        return CommandOutcome(Decision.ALLOW, upcoming_text)
    if command == "admin":
        if not user_is_admin:
            return CommandOutcome(Decision.ALLOW, ADMIN_ONLY)
        if not private:
            return CommandOutcome(Decision.ALLOW, ADMIN_GO_PRIVATE)
        return CommandOutcome(Decision.ALLOW, send_login_link=True)
    return CommandOutcome(Decision.SILENT)
