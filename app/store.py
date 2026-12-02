from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.access import broadcast_chat_ids, broadcast_user_ids, can_drop_admin
from app.calendar import age_for_message, next_occasion, valid_birth
from app.clock import as_utc, utcnow
from app.config import Settings
from app.delivery import MessageSender, RecipientBlocked
from app.importer import PersonDraft, normalize_name
from app.models import (
    AccessDenial,
    AllowChat,
    AllowUser,
    AppSetting,
    AuditLog,
    BotUser,
    Broadcast,
    BroadcastDraft,
    ImportPreview,
    LoginToken,
    Person,
    SentReminder,
)
from app.security import LOGIN_TTL, hash_token, new_token

log = logging.getLogger("birthday.store")


@dataclass
class ReplacePlan:
    added: list[str]
    updated: list[str]
    deactivated: list[str]


async def seed(session: AsyncSession, settings: Settings, now: datetime | None = None) -> None:
    moment = now or utcnow()
    user_count = await session.scalar(select(func.count()).select_from(AllowUser))
    if not user_count:
        admins = set(settings.admin_telegram_user_ids)
        for user_id in sorted(set(settings.allowed_telegram_user_ids) | admins):
            session.add(
                AllowUser(
                    telegram_user_id=user_id,
                    role="admin" if user_id in admins else "member",
                    created_at=moment,
                )
            )
    chat_count = await session.scalar(select(func.count()).select_from(AllowChat))
    if not chat_count:
        for chat_id in settings.allowed_chat_ids:
            session.add(
                AllowChat(chat_id=chat_id, title="", reminders_enabled=True, created_at=moment)
            )
    if await session.get(AppSetting, 1) is None:
        session.add(
            AppSetting(
                id=1,
                timezone=settings.default_timezone,
                reminder_time=settings.default_reminder_time,
                catchup_until=settings.default_catchup_until,
                advance_days=[7, 1, 0],
                include_age=True,
            )
        )


async def list_gaps(session: AsyncSession, settings: Settings) -> list[str]:
    missing: list[str] = []
    if not settings.bot_token.strip():
        missing.append("BOT_TOKEN")
    if not settings.session_secret.strip():
        missing.append("SESSION_SECRET")
    if not settings.database_url.strip():
        missing.append("DATABASE_URL")
        return missing
    allowed = await session.scalar(select(func.count()).select_from(AllowUser))
    admins = await session.scalar(
        select(func.count()).select_from(AllowUser).where(AllowUser.role == "admin")
    )
    if not allowed:
        missing.append("ALLOWED_TELEGRAM_USER_IDS")
    if not admins:
        missing.append("ADMIN_TELEGRAM_USER_IDS")
    return missing


async def get_settings(session: AsyncSession) -> AppSetting:
    row = await session.get(AppSetting, 1)
    if row is None:
        raise RuntimeError("settings row is missing")
    return row


async def audit(session: AsyncSession, actor_id: int | None, action: str, meta: dict | None = None) -> None:
    session.add(
        AuditLog(
            actor_telegram_id=actor_id,
            action=action,
            meta=meta or {},
            created_at=utcnow(),
        )
    )


async def allowed_user_ids(session: AsyncSession) -> set[int]:
    rows = await session.scalars(select(AllowUser.telegram_user_id))
    return set(rows)


async def admin_ids(session: AsyncSession) -> set[int]:
    rows = await session.scalars(
        select(AllowUser.telegram_user_id).where(AllowUser.role == "admin")
    )
    return set(rows)


async def allowed_chat_id_set(session: AsyncSession) -> set[int]:
    rows = await session.scalars(select(AllowChat.chat_id))
    return set(rows)


async def user_record(session: AsyncSession, user_id: int) -> AllowUser | None:
    return await session.get(AllowUser, user_id)


def _apply_draft(person: Person, draft: PersonDraft, *, creating: bool) -> None:
    person.name = draft.name
    person.normalized_name = normalize_name(draft.name)
    person.birth_day = draft.day
    person.birth_month = draft.month
    person.birth_year = draft.year
    if draft.source_key:
        person.source_key = draft.source_key
    if creating or draft.has_aliases:
        person.aliases = draft.aliases
    if creating or draft.has_relation:
        person.relation = draft.relation
    if creating or draft.has_telegram:
        person.telegram_user_id = draft.telegram_user_id
    if creating or draft.has_active:
        person.active = draft.active
    if creating or draft.has_notes:
        person.notes = draft.notes
    person.updated_at = utcnow()


async def find_person(session: AsyncSession, draft: PersonDraft) -> Person | None:
    if draft.source_key:
        found = await session.scalar(select(Person).where(Person.source_key == draft.source_key))
        if found is not None:
            return found
    return await session.scalar(
        select(Person).where(
            Person.normalized_name == normalize_name(draft.name),
            Person.birth_month == draft.month,
            Person.birth_day == draft.day,
        )
    )


async def apply_upsert(session: AsyncSession, drafts: list[PersonDraft]) -> tuple[int, int]:
    added = 0
    updated = 0
    for draft in drafts:
        if not valid_birth(draft.day, draft.month, draft.year):
            continue
        person = await find_person(session, draft)
        if person is None:
            person = Person(
                source_key=draft.source_key,
                name=draft.name,
                normalized_name=normalize_name(draft.name),
                aliases=draft.aliases if draft.has_aliases else [],
                relation=draft.relation if draft.has_relation else None,
                birth_day=draft.day,
                birth_month=draft.month,
                birth_year=draft.year,
                telegram_user_id=draft.telegram_user_id if draft.has_telegram else None,
                active=draft.active if draft.has_active else True,
                notes=draft.notes if draft.has_notes else "",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            session.add(person)
            added += 1
        else:
            _apply_draft(person, draft, creating=False)
            updated += 1
    return added, updated


async def plan_replace(session: AsyncSession, drafts: list[PersonDraft]) -> ReplacePlan:
    existing = list(await session.scalars(select(Person)))
    matched: set[int] = set()
    added: list[str] = []
    updated: list[str] = []
    for draft in drafts:
        person = await find_person(session, draft)
        if person is None:
            added.append(draft.name)
        else:
            updated.append(person.name)
            matched.add(person.id)
    deactivated = [person.name for person in existing if person.active and person.id not in matched]
    return ReplacePlan(added=added, updated=updated, deactivated=deactivated)


async def apply_replace(session: AsyncSession, drafts: list[PersonDraft]) -> ReplacePlan:
    plan = await plan_replace(session, drafts)
    await apply_upsert(session, drafts)
    matched: set[int] = set()
    for draft in drafts:
        person = await find_person(session, draft)
        if person is not None:
            matched.add(person.id)
    existing = list(await session.scalars(select(Person)))
    for person in existing:
        if person.active and person.id not in matched:
            person.active = False
            person.updated_at = utcnow()
    return plan


def draft_to_dict(draft: PersonDraft) -> dict:
    return asdict(draft)


def draft_from_dict(payload: dict) -> PersonDraft:
    return PersonDraft(**payload)


async def save_import_preview(
    session: AsyncSession, admin_id: int, drafts: list[PersonDraft]
) -> str:
    token = new_token()
    session.add(
        ImportPreview(
            token=token,
            admin_telegram_id=admin_id,
            payload=[draft_to_dict(draft) for draft in drafts],
            created_at=utcnow(),
        )
    )
    return token


async def load_import_preview(session: AsyncSession, token: str, admin_id: int) -> list[PersonDraft] | None:
    row = await session.scalar(select(ImportPreview).where(ImportPreview.token == token))
    if row is None or row.admin_telegram_id != admin_id:
        return None
    return [draft_from_dict(item) for item in row.payload]


async def delete_import_preview(session: AsyncSession, token: str) -> None:
    await session.execute(delete(ImportPreview).where(ImportPreview.token == token))


async def create_person(session: AsyncSession, draft: PersonDraft) -> Person:
    person = Person(
        source_key=draft.source_key,
        name=draft.name,
        normalized_name=normalize_name(draft.name),
        aliases=draft.aliases,
        relation=draft.relation,
        birth_day=draft.day,
        birth_month=draft.month,
        birth_year=draft.year,
        telegram_user_id=draft.telegram_user_id,
        active=draft.active,
        notes=draft.notes,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    session.add(person)
    await session.flush()
    return person


async def update_person(session: AsyncSession, person: Person, draft: PersonDraft) -> None:
    _apply_draft(person, draft, creating=True)


async def delete_person(session: AsyncSession, person_id: int) -> bool:
    person = await session.get(Person, person_id)
    if person is None:
        return False
    await session.execute(delete(SentReminder).where(SentReminder.person_id == person.id))
    await session.delete(person)
    return True


async def list_people(session: AsyncSession) -> list[Person]:
    rows = await session.scalars(select(Person).order_by(Person.birth_month, Person.birth_day, Person.name))
    return list(rows)


async def issue_login_token(session: AsyncSession, user_id: int, now: datetime | None = None) -> str | None:
    moment = now or utcnow()
    user = await session.get(AllowUser, user_id)
    if user is None or user.role != "admin":
        return None
    recent = await session.scalar(
        select(func.count())
        .select_from(LoginToken)
        .where(
            LoginToken.telegram_user_id == user_id,
            LoginToken.created_at >= moment - timedelta(hours=1),
        )
    )
    if recent and recent >= 5:
        return None
    token = new_token()
    session.add(
        LoginToken(
            token_hash=hash_token(token),
            telegram_user_id=user_id,
            expires_at=moment + LOGIN_TTL,
            created_at=moment,
        )
    )
    return token


async def login_token_usable(session: AsyncSession, token: str, now: datetime | None = None) -> bool:
    moment = now or utcnow()
    row = await session.scalar(select(LoginToken).where(LoginToken.token_hash == hash_token(token)))
    if row is None or row.used_at is not None or as_utc(row.expires_at) <= moment:
        return False
    user = await session.get(AllowUser, row.telegram_user_id)
    return user is not None and user.role == "admin"


async def consume_login_token(session: AsyncSession, token: str, now: datetime | None = None) -> int | None:
    moment = now or utcnow()
    if not await login_token_usable(session, token, moment):
        return None
    result = await session.execute(
        update(LoginToken)
        .where(LoginToken.token_hash == hash_token(token), LoginToken.used_at.is_(None))
        .values(used_at=moment)
        .returning(LoginToken.telegram_user_id)
    )
    return result.scalar_one_or_none()


async def record_denial(
    session: AsyncSession,
    *,
    user_id: int,
    username: str | None,
    first_name: str | None,
    chat_type: str,
    now: datetime | None = None,
) -> None:
    session.add(
        AccessDenial(
            telegram_user_id=user_id,
            username=username,
            first_name=first_name,
            chat_type="private" if chat_type == "private" else "group",
            created_at=now or utcnow(),
        )
    )


async def register_start(
    session: AsyncSession,
    *,
    user_id: int,
    username: str | None,
    first_name: str | None,
    now: datetime | None = None,
) -> None:
    moment = now or utcnow()
    row = await session.get(BotUser, user_id)
    if row is None:
        session.add(
            BotUser(
                telegram_user_id=user_id,
                username=username,
                first_name=first_name,
                started_at=moment,
                last_seen_at=moment,
                dm_available=True,
            )
        )
        return
    row.username = username
    row.first_name = first_name
    row.last_seen_at = moment
    row.dm_available = True


async def remembered_names(session: AsyncSession) -> dict[int, tuple[str, str]]:
    names: dict[int, tuple[str, str]] = {}
    denials = await session.scalars(
        select(AccessDenial).order_by(AccessDenial.created_at.asc(), AccessDenial.id.asc())
    )
    for row in denials:
        username, first_name = names.get(row.telegram_user_id, ("", ""))
        if row.username:
            username = row.username
        if row.first_name:
            first_name = row.first_name
        names[row.telegram_user_id] = (username, first_name)
    for person in await list_bot_users(session):
        username, first_name = names.get(person.telegram_user_id, ("", ""))
        if person.username:
            username = person.username
        if person.first_name:
            first_name = person.first_name
        names[person.telegram_user_id] = (username, first_name)
    return names


async def list_denials(session: AsyncSession) -> list[AccessDenial]:
    rows = await session.scalars(select(AccessDenial).order_by(AccessDenial.created_at.desc()).limit(100))
    return list(rows)


async def list_bot_users(session: AsyncSession) -> list[BotUser]:
    rows = await session.scalars(select(BotUser).order_by(BotUser.started_at))
    return list(rows)


async def list_allow_users(session: AsyncSession) -> list[AllowUser]:
    rows = await session.scalars(select(AllowUser).order_by(AllowUser.telegram_user_id))
    return list(rows)


async def list_chats(session: AsyncSession) -> list[AllowChat]:
    rows = await session.scalars(select(AllowChat).order_by(AllowChat.chat_id))
    return list(rows)


async def add_allow_user(session: AsyncSession, user_id: int, role: str) -> str | None:
    if role not in {"member", "admin"}:
        return "Неизвестная роль."
    existing = await session.get(AllowUser, user_id)
    if existing is None:
        session.add(AllowUser(telegram_user_id=user_id, role=role, created_at=utcnow()))
        return None
    if existing.role == "admin" and role != "admin":
        admins = await admin_ids(session)
        if not can_drop_admin(admins, user_id):
            return "Нельзя убрать последнего администратора."
    existing.role = role
    return None


async def remove_allow_user(session: AsyncSession, user_id: int) -> str | None:
    existing = await session.get(AllowUser, user_id)
    if existing is None:
        return None
    if existing.role == "admin":
        admins = await admin_ids(session)
        if not can_drop_admin(admins, user_id):
            return "Нельзя убрать последнего администратора."
    await session.delete(existing)
    return None


async def add_chat(session: AsyncSession, chat_id: int, title: str) -> None:
    existing = await session.get(AllowChat, chat_id)
    if existing is None:
        session.add(
            AllowChat(chat_id=chat_id, title=title.strip(), reminders_enabled=True, created_at=utcnow())
        )
        return
    if title.strip():
        existing.title = title.strip()


async def set_chat_reminders(session: AsyncSession, chat_id: int, enabled: bool) -> None:
    chat = await session.get(AllowChat, chat_id)
    if chat is not None:
        chat.reminders_enabled = enabled


async def remove_chat(session: AsyncSession, chat_id: int) -> None:
    chat = await session.get(AllowChat, chat_id)
    if chat is not None:
        await session.delete(chat)


async def save_settings(
    session: AsyncSession,
    *,
    timezone_name: str,
    reminder_time: str,
    catchup_until: str,
    advance_days: list[int],
    include_age: bool,
) -> None:
    row = await get_settings(session)
    row.timezone = timezone_name
    row.reminder_time = reminder_time
    row.catchup_until = catchup_until
    row.advance_days = advance_days
    row.include_age = include_age


async def list_audit(session: AsyncSession) -> list[AuditLog]:
    rows = await session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(80))
    return list(rows)


async def save_broadcast_draft(
    session: AsyncSession,
    *,
    admin_id: int,
    body: str,
    chat_ids: list[int],
    user_ids: list[int],
) -> str:
    token = new_token()
    session.add(
        BroadcastDraft(
            token=token,
            admin_telegram_id=admin_id,
            body=body,
            chat_ids=chat_ids,
            user_ids=user_ids,
            created_at=utcnow(),
        )
    )
    return token


async def load_broadcast_draft(session: AsyncSession, token: str, admin_id: int) -> BroadcastDraft | None:
    row = await session.scalar(select(BroadcastDraft).where(BroadcastDraft.token == token))
    if row is None or row.admin_telegram_id != admin_id:
        return None
    return row


async def deliver_broadcast(
    session: AsyncSession,
    *,
    actor_id: int,
    body: str,
    chat_ids: list[int],
    user_ids: list[int],
    sender: MessageSender,
) -> dict:
    allowed_users = await allowed_user_ids(session)
    allowed_chats = await allowed_chat_id_set(session)
    started_rows = await session.scalars(select(BotUser).where(BotUser.dm_available.is_(True)))
    started = {row.telegram_user_id for row in started_rows}
    chats = broadcast_chat_ids([int(item) for item in chat_ids], allowed_chats)
    users = broadcast_user_ids([int(item) for item in user_ids], allowed_users, started)
    delivered: list[int] = []
    blocked: list[int] = []
    for chat_id in [*chats, *users]:
        try:
            await sender.send_message(chat_id, body)
        except RecipientBlocked:
            blocked.append(chat_id)
            bot_user = await session.get(BotUser, chat_id)
            if bot_user is not None:
                bot_user.dm_available = False
            continue
        except Exception as exc:
            log.error("broadcast recipient failed: %s", type(exc).__name__)
            continue
        delivered.append(chat_id)
    session.add(
        Broadcast(
            actor_telegram_id=actor_id,
            body=body,
            target_summary=f"delivered={len(delivered)};blocked={len(blocked)}",
            status="sent",
            created_at=utcnow(),
        )
    )
    await audit(
        session,
        actor_id,
        "broadcast",
        {"delivered": len(delivered), "blocked": len(blocked)},
    )
    return {"delivered": delivered, "blocked": blocked, "chats": chats, "users": users}


async def list_broadcasts(session: AsyncSession) -> list[Broadcast]:
    rows = await session.scalars(select(Broadcast).order_by(Broadcast.id.desc()).limit(20))
    return list(rows)


def people_for_window(people: list[Person], today: date, include_age: bool, limit_days: int | None, milestones: set[int] | None):
    found = []
    for person in people:
        if not person.active:
            continue
        occasion = next_occasion(today, person.birth_month, person.birth_day)
        delta = (occasion - today).days
        if milestones is not None and delta not in milestones:
            continue
        if limit_days is not None and delta > limit_days:
            continue
        found.append(
            {
                "person": person,
                "occasion": occasion,
                "delta": delta,
                "age": age_for_message(occasion, person.birth_year, include_age),
            }
        )
    return found
