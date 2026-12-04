from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.calendar import age_for_message, local_now, next_occasion, within_send_window
from app.clock import as_utc, utcnow
from app.delivery import MessageSender
from app.greetings import Greeter, GreetingSubject, attach_aside
from app.models import AllowChat, AppSetting, Person, SentReminder
from app.store import people_for_window
from app.texts import DigestLine, format_congratulate, format_digest, split_for_telegram

log = logging.getLogger("birthday.reminders")
LOCK_KEY = 8741001
STALE_AFTER = timedelta(minutes=2)


async def run_reminder_tick(
    session: AsyncSession,
    *,
    now: datetime,
    sender: MessageSender,
    greeter: Greeter | None = None,
) -> list[tuple[int, str]]:
    connection = await session.connection()
    if connection.dialect.name == "postgresql":
        await connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": LOCK_KEY})
        try:
            return await _tick(session, now=now, sender=sender, greeter=greeter)
        finally:
            await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": LOCK_KEY})
    return await _tick(session, now=now, sender=sender, greeter=greeter)


async def _tick(
    session: AsyncSession,
    *,
    now: datetime,
    sender: MessageSender,
    greeter: Greeter | None = None,
) -> list[tuple[int, str]]:
    settings = await session.get(AppSetting, 1)
    if settings is None:
        return []
    window = within_send_window(now, settings.timezone, settings.reminder_time, settings.catchup_until)
    if window == "wait":
        return []
    today = local_now(now, settings.timezone).date()
    milestones = {int(day) for day in settings.advance_days}
    people = list(await session.scalars(select(Person).where(Person.active.is_(True))))
    chats = list(
        await session.scalars(select(AllowChat).where(AllowChat.reminders_enabled.is_(True)))
    )
    due = []
    for person in people:
        occasion = next_occasion(today, person.birth_month, person.birth_day)
        delta = (occasion - today).days
        if delta not in milestones:
            continue
        due.append((person, occasion, delta, age_for_message(occasion, person.birth_year, settings.include_age)))
    if not due or not chats:
        return []
    sent: list[tuple[int, str]] = []
    for chat in chats:
        claimed: list[tuple[Person, SentReminder, DigestLine]] = []
        for person, occasion, delta, age in due:
            row = await session.scalar(
                select(SentReminder).where(
                    SentReminder.person_id == person.id,
                    SentReminder.occasion_date == occasion,
                    SentReminder.milestone_days == delta,
                    SentReminder.chat_id == chat.chat_id,
                )
            )
            if window == "miss":
                await _mark_missed(session, row, person, occasion, delta, chat.chat_id, now)
                continue
            if not _can_send(row, now):
                continue
            if row is None:
                row = SentReminder(
                    person_id=person.id,
                    occasion_date=occasion,
                    milestone_days=delta,
                    chat_id=chat.chat_id,
                    status="sending",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.status = "sending"
                row.updated_at = now
            claimed.append(
                (
                    person,
                    row,
                    DigestLine(name=person.name, relation=person.relation, milestone=delta, age=age),
                )
            )
        if window == "miss" or not claimed:
            continue
        await session.flush()
        body = await attach_aside(
            format_digest([line for _, _, line in claimed]),
            greeter,
            [_subject(person, line.age, line.milestone) for person, _, line in claimed],
        )
        try:
            for part in split_for_telegram(body):
                await sender.send_message(chat.chat_id, part)
        except Exception as exc:
            log.error("reminder send failed: %s", type(exc).__name__)
            for _, row, _ in claimed:
                row.status = "failed"
                row.updated_at = utcnow()
            continue
        for _, row, _ in claimed:
            row.status = "sent"
            row.updated_at = utcnow()
        sent.append((chat.chat_id, body))
        log.info("reminder_sent chat_id=%s people=%s", chat.chat_id, len(claimed))
    return sent


@dataclass(frozen=True)
class ManualReminder:
    status: str
    people: int = 0


async def send_reminder_now(
    session: AsyncSession,
    *,
    chat_id: int,
    now: datetime,
    sender: MessageSender,
    greeter: Greeter | None = None,
) -> ManualReminder:
    settings = await session.get(AppSetting, 1)
    chat = await session.get(AllowChat, chat_id)
    if settings is None or chat is None:
        return ManualReminder("unknown")
    today = local_now(now, settings.timezone).date()
    people = list(await session.scalars(select(Person).where(Person.active.is_(True))))
    rows = people_for_window(people, today, settings.include_age, 30, None)
    if not rows:
        return ManualReminder("empty")
    body = await attach_aside(
        format_congratulate(
            [
                (row["occasion"].month, row["occasion"].day, row["person"].name, row["person"].relation, row["age"])
                for row in rows
            ]
        ),
        greeter,
        [
            _subject(row["person"], row["age"], row["delta"])
            for row in rows
        ],
    )
    try:
        for part in split_for_telegram(body):
            await sender.send_message(chat.chat_id, part)
    except Exception as exc:
        log.error("manual reminder failed: %s", type(exc).__name__)
        return ManualReminder("failed", len(rows))
    log.info("reminder_sent_now chat_id=%s people=%s", chat.chat_id, len(rows))
    return ManualReminder("sent", len(rows))


def _subject(person: Person, age: int | None, days_until: int) -> GreetingSubject:
    return GreetingSubject(
        name=person.name,
        relation=person.relation,
        day=person.birth_day,
        month=person.birth_month,
        age=age,
        days_until=days_until,
    )


def _can_send(row: SentReminder | None, now: datetime) -> bool:
    if row is None:
        return True
    if row.status in {"sent", "missed"}:
        return False
    if row.status == "failed":
        return True
    if row.status == "sending":
        return now - as_utc(row.updated_at) >= STALE_AFTER
    return False


async def _mark_missed(
    session: AsyncSession,
    row: SentReminder | None,
    person: Person,
    occasion,
    delta: int,
    chat_id: int,
    now: datetime,
) -> None:
    if row is not None and row.status == "sent":
        return
    if row is None:
        session.add(
            SentReminder(
                person_id=person.id,
                occasion_date=occasion,
                milestone_days=delta,
                chat_id=chat_id,
                status="missed",
                created_at=now,
                updated_at=now,
            )
        )
        return
    if row.status != "missed":
        row.status = "missed"
        row.updated_at = now
