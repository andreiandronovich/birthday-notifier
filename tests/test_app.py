from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.calendar import local_now
from app.clock import utcnow
from app.delivery import MemorySender
from app.importer import parse_document
from app.main import create_app
from app.greetings import GreetingSubject
from app.models import AllowUser, AuditLog, BotUser, Person, SentReminder
from app.reminders import run_reminder_tick
from app.store import (
    add_allow_user,
    apply_upsert,
    get_settings,
    issue_login_token,
    list_people,
    people_for_window,
    record_denial,
    register_start,
)
from app.texts import DigestLine, TODAY_EMPTY, format_today
from tests.conftest import ROOT, load_json, make_settings

UTC = timezone.utc
NOTE = "Вымышленная запись для тестов."


async def _login(app, client: AsyncClient, user_id: int = 111) -> None:
    async with app.state.sessionmaker() as session:
        token = await issue_login_token(session, user_id)
        await session.commit()
    assert token
    preview = await client.get(f"/login?token={token}")
    assert preview.status_code == 200
    assert "Войти" in preview.text
    response = await client.post("/login", data={"token": token}, follow_redirects=False)
    assert response.status_code == 303


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match
    return match.group(1)


async def _import_sample(app) -> None:
    result = parse_document((ROOT / "fixtures" / "birthdays.sample.json").read_bytes())
    assert not result.errors
    async with app.state.sessionmaker() as session:
        await apply_upsert(session, result.drafts)
        await session.commit()


@pytest.mark.parametrize(
    ("allowed", "admins", "status", "body"),
    [
        ([111], [111], 200, {"status": "ok"}),
        ([], [], 503, {"status": "misconfigured"}),
    ],
)
async def test_health(tmp_path, allowed, admins, status, body) -> None:
    application = create_app(
        make_settings(
            tmp_path,
            allowed_telegram_user_ids=allowed,
            admin_telegram_user_ids=admins,
            allowed_chat_ids=[],
        ),
        start_background=False,
    )
    async with application.router.lifespan_context(application):
        transport = ASGITransport(app=application)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/health")
    assert response.status_code == status
    assert response.json() == body
    assert "Анна" not in response.text
    assert "ALLOWED_TELEGRAM_USER_IDS" not in response.text


async def test_login_is_single_use_and_hides_people(app, client) -> None:
    await _import_sample(app)
    async with app.state.sessionmaker() as session:
        token = await issue_login_token(session, 111)
        await session.commit()
    preview = await client.get(f"/login?token={token}")
    assert preview.status_code == 200
    assert "Войти" in preview.text
    again = await client.get(f"/login?token={token}")
    assert again.status_code == 200
    first = await client.post("/login", data={"token": token}, follow_redirects=True)
    assert first.status_code == 200
    assert "Ближайшие дни" in first.text
    client.cookies.clear()
    second = await client.post("/login", data={"token": token})
    assert second.status_code == 400
    assert "Ссылка недействительна" in second.text
    for person in load_json("birthdays.sample.json")["people"]:
        assert person["name"] not in second.text


async def test_expired_login_link_does_not_open_session(app, client) -> None:
    async with app.state.sessionmaker() as session:
        token = await issue_login_token(session, 111)
        from app.models import LoginToken
        from app.security import hash_token

        row = await session.scalar(select(LoginToken).where(LoginToken.token_hash == hash_token(token)))
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()
    response = await client.get(f"/login?token={token}", follow_redirects=False)
    assert response.status_code == 400
    page = await client.get("/people", follow_redirects=False)
    assert page.status_code == 303


async def test_login_rate_limit(app) -> None:
    async with app.state.sessionmaker() as session:
        for _ in range(5):
            assert await issue_login_token(session, 111)
        assert await issue_login_token(session, 111) is None


async def test_csrf_blocks_person_create(app, client) -> None:
    await _login(app, client)
    before = await client.get("/people")
    response = await client.post("/people/new", data={"name": "Анна Образцова", "day": "14", "month": "3"})
    assert response.status_code == 403
    assert "Анна Образцова" not in response.text
    after = await client.get("/people")
    assert after.text == before.text


async def test_access_page_lists_people_who_pressed_start(app, client) -> None:
    async with app.state.sessionmaker() as session:
        await register_start(session, user_id=222, username="cousin", first_name="Cousin")
        await session.commit()
    await _login(app, client)
    page = await client.get("/access")
    assert page.status_code == 200
    assert "Открыли бота" in page.text
    assert "222" in page.text
    assert "@cousin" in page.text
    assert "Cousin" in page.text
    assert "семья" in page.text
    assert "в списке" in page.text


async def test_access_list_shows_username_saved_when_the_bot_was_opened(app, client) -> None:
    async with app.state.sessionmaker() as session:
        await record_denial(session, user_id=333, username="guest", first_name="Guest", chat_type="private")
        await add_allow_user(session, 333, "member")
        await session.commit()
    await _login(app, client)
    page = await client.get("/access")
    assert page.status_code == 200
    assert "333" in page.text
    assert "@guest" in page.text
    assert "Guest" in page.text
    assert "username появится после /start" not in page.text.split("333", 1)[1].split("</li>", 1)[0]


async def test_last_admin_cannot_be_removed(app, client) -> None:
    await _login(app, client)
    page = await client.get("/access")
    response = await client.post("/access/users/111/remove", data={"csrf": _csrf(page.text)})
    assert response.status_code == 400
    assert "последнего администратора" in response.text
    async with app.state.sessionmaker() as session:
        admin = await session.get(AllowUser, 111)
        assert admin is not None
        assert admin.role == "admin"


async def test_invalid_import_keeps_existing_people(app, client) -> None:
    await _import_sample(app)
    await _login(app, client)
    page = await client.get("/import")
    response = await client.post(
        "/import",
        data={"csrf": _csrf(page.text), "mode": "upsert"},
        files={"file": ("bad.json", (ROOT / "fixtures" / "birthdays.invalid.json").read_bytes(), "application/json")},
    )
    assert response.status_code == 400
    async with app.state.sessionmaker() as session:
        people = list(await session.scalars(select(Person)))
    assert len(people) == 8
    assert {person.name for person in people} == {item["name"] for item in load_json("birthdays.sample.json")["people"]}


async def test_alt_import_does_not_store_phone(app, client) -> None:
    await _login(app, client)
    page = await client.get("/import")
    payload = (ROOT / "fixtures" / "birthdays.alt-shapes.json").read_bytes()
    response = await client.post(
        "/import",
        data={"csrf": _csrf(page.text), "mode": "upsert"},
        files={"file": ("alt.json", payload, "application/json")},
    )
    assert response.status_code == 200
    assert "+375000000000" not in response.text
    assert "phone" in response.text
    async with app.state.sessionmaker() as session:
        people = list(await session.scalars(select(Person)))
    blob = " ".join(
        " ".join(str(getattr(person, column)) for column in ("name", "relation", "notes", "aliases"))
        for person in people
    )
    assert "+375000000000" not in blob
    assert len(people) == 5


async def test_broadcast_skips_unknown_ids_and_blocked_users(app, client) -> None:
    app.state.sender = MemorySender(blocked={222})
    async with app.state.sessionmaker() as session:
        await register_start(session, user_id=111, username="owner", first_name="Owner")
        await register_start(session, user_id=222, username="cousin", first_name="Cousin")
        await session.commit()
    await _login(app, client)
    page = await client.get("/broadcast")
    preview = await client.post(
        "/broadcast",
        data={
            "csrf": _csrf(page.text),
            "body": "Проверка связи",
            "user_id": ["111", "222", "999"],
        },
    )
    assert preview.status_code == 200
    assert "999" not in preview.text
    token = re.search(r'name="draft" value="([^"]+)"', preview.text)
    assert token
    confirm_page = await client.get("/broadcast")
    sent = await client.post(
        "/broadcast/confirm",
        data={"csrf": _csrf(confirm_page.text), "draft": token.group(1)},
        follow_redirects=True,
    )
    assert sent.status_code == 200
    assert [chat_id for chat_id, _text in app.state.sender.messages] == [111]
    async with app.state.sessionmaker() as session:
        blocked = await session.get(BotUser, 222)
        assert blocked is not None
        assert blocked.dm_available is False


async def test_reminders_follow_the_calendar(app) -> None:
    await _import_sample(app)
    sender = MemorySender()

    async def tick(moment: datetime) -> list[tuple[int, str]]:
        async with app.state.sessionmaker() as session:
            sent = await run_reminder_tick(session, now=moment, sender=sender)
            await session.commit()
            return sent

    assert await tick(datetime(2026, 3, 14, 5, 0, tzinfo=UTC)) == []
    sent = await tick(datetime(2026, 3, 14, 7, 0, tzinfo=UTC))
    assert len(sent) == 1
    text = sent[0][1]
    assert "Анна Образцова" in text
    assert "Исполняется 34" in text
    assert NOTE not in text
    assert "Егор Черновик" not in text
    assert await tick(datetime(2026, 3, 14, 7, 5, tzinfo=UTC)) == []
    assert len(sender.messages) == 1

    sender.messages.clear()
    assert await tick(datetime(2026, 6, 1, 7, 0, tzinfo=UTC)) == []

    week = await tick(datetime(2026, 3, 7, 7, 0, tzinfo=UTC))
    assert "Через 7 дней" in week[0][1]
    tomorrow = await tick(datetime(2026, 3, 13, 7, 0, tzinfo=UTC))
    assert "Завтра" in tomorrow[0][1]

    leap = await tick(datetime(2026, 2, 28, 7, 0, tzinfo=UTC))
    assert "Вера Примерная" in leap[0][1]
    assert "Исполняется 26" in leap[0][1]

    async with app.state.sessionmaker() as session:
        vera = await session.scalar(select(Person).where(Person.name == "Вера Примерная"))
        vera.birth_year = None
        await session.commit()
    no_year = await tick(datetime(2028, 2, 29, 7, 0, tzinfo=UTC))
    assert "Вера Примерная" in no_year[0][1]
    assert "Исполняется" not in no_year[0][1]

    missed_sender = MemorySender()
    async with app.state.sessionmaker() as session:
        await run_reminder_tick(session, now=datetime(2026, 7, 5, 18, 30, tzinfo=UTC), sender=missed_sender)
        await session.commit()
        missed = list(await session.scalars(select(SentReminder).where(SentReminder.status == "missed")))
    assert missed_sender.messages == []
    assert missed
    assert all(row.status == "missed" for row in missed)
    async with app.state.sessionmaker() as session:
        people = await list_people(session)
        settings_row = await get_settings(session)
        rows = people_for_window(people, date(2026, 5, 9), settings_row.include_age, None, {0})
        today_text = format_today(
            [DigestLine(row["person"].name, row["person"].relation, 0, row["age"]) for row in rows]
        )
    assert today_text == TODAY_EMPTY
    assert "Егор Черновик" not in today_text


class _ScriptedGreeter:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.subjects: list[GreetingSubject] = []

    async def greeting(self, person: GreetingSubject) -> str:
        self.subjects.append(person)
        if self.fail:
            raise RuntimeError("down")
        return f"С днём рождения, {person.name}!"

    async def aside(self, people: list[GreetingSubject]) -> str:
        if self.fail:
            raise RuntimeError("down")
        return "Пусть торт будет больше планов на год."


async def test_reminder_adds_a_funny_line_and_still_sends_if_the_model_fails(app) -> None:
    await _import_sample(app)
    sender = MemorySender()
    broken = _ScriptedGreeter(fail=True)
    async with app.state.sessionmaker() as session:
        failed = await run_reminder_tick(
            session,
            now=datetime(2026, 3, 7, 7, 0, tzinfo=UTC),
            sender=sender,
            greeter=broken,
        )
        await session.commit()
    assert failed
    assert "Через 7 дней" in failed[0][1]
    assert "Пусть торт" not in failed[0][1]

    sender.messages.clear()
    async with app.state.sessionmaker() as session:
        sent = await run_reminder_tick(
            session,
            now=datetime(2026, 3, 14, 7, 0, tzinfo=UTC),
            sender=sender,
            greeter=_ScriptedGreeter(),
        )
        await session.commit()
    assert "Анна Образцова" in sent[0][1]
    assert sent[0][1].endswith("Пусть торт будет больше планов на год.")


async def test_playground_generates_a_greeting_and_sends_it(app, client) -> None:
    await _import_sample(app)
    app.state.sender = MemorySender(blocked={222})
    closed = await client.get("/playground", follow_redirects=False)
    assert closed.status_code == 303
    await _login(app, client)
    async with app.state.sessionmaker() as session:
        anna = await session.scalar(select(Person).where(Person.name == "Анна Образцова"))
        assert anna is not None
        anna.notes = "секретная заметка"
        relation = anna.relation
        await register_start(session, user_id=111, username="owner", first_name="Owner")
        await register_start(session, user_id=222, username="cousin", first_name="Cousin")
        await session.commit()
        person_id = anna.id
    page = await client.get("/playground")
    assert "Playground" in page.text
    assert "Анна Образцова" in page.text
    assert "OPENAI_API_KEY" in page.text
    missing = await client.post("/playground", data={"csrf": _csrf(page.text), "person_id": str(person_id)})
    assert missing.status_code == 400
    assert "OPENAI_API_KEY" in missing.text
    assert app.state.sender.messages == []

    greeter = _ScriptedGreeter()
    app.state.greeter = greeter
    page = await client.get("/playground")
    generated = await client.post("/playground", data={"csrf": _csrf(page.text), "person_id": str(person_id)})
    assert generated.status_code == 200
    assert "С днём рождения, Анна Образцова!" in generated.text
    assert "секретная заметка" not in generated.text
    assert greeter.subjects[0].name == "Анна Образцова"
    assert greeter.subjects[0].relation == relation
    sent = await client.post(
        "/playground/send",
        data={
            "csrf": _csrf(generated.text),
            "person_id": str(person_id),
            "body": "С днём рождения, Анна Образцова!",
            "target": "chat:-100500",
        },
    )
    assert "Поздравление отправлено" in sent.text
    assert app.state.sender.messages == [(-100500, "С днём рождения, Анна Образцова!")]
    again = await client.post(
        "/playground/send",
        data={
            "csrf": _csrf(sent.text),
            "body": "С днём рождения, Анна Образцова!",
            "target": "user:111",
        },
    )
    assert "Поздравление отправлено" in again.text
    assert app.state.sender.messages[-1] == (111, "С днём рождения, Анна Образцова!")
    refused = await client.post(
        "/playground/send",
        data={
            "csrf": _csrf(again.text),
            "body": "С днём рождения, Анна Образцова!",
            "target": "user:999",
        },
    )
    assert refused.status_code == 400
    assert "уже нажал /start" in refused.text
    assert len(app.state.sender.messages) == 2
    blocked = await client.post(
        "/playground/send",
        data={
            "csrf": _csrf(refused.text),
            "body": "С днём рождения, Анна Образцова!",
            "target": "user:222",
        },
    )
    assert blocked.status_code == 400
    assert "закрыт" in blocked.text
    async with app.state.sessionmaker() as session:
        cousin = await session.get(BotUser, 222)
        assert cousin is not None
        assert cousin.dm_available is False
        row = await session.scalar(select(AuditLog).where(AuditLog.action == "greeting"))
    assert row is not None

    app.state.greeter = _ScriptedGreeter(fail=True)
    page = await client.get("/playground")
    failed = await client.post("/playground", data={"csrf": _csrf(page.text), "person_id": str(person_id)})
    assert failed.status_code == 400
    assert "Не получилось сгенерировать" in failed.text


async def test_manual_reminder_includes_the_funny_line(app, client) -> None:
    await _import_sample(app)
    app.state.sender = MemorySender()
    app.state.greeter = _ScriptedGreeter()
    async with app.state.sessionmaker() as session:
        today = local_now(utcnow(), "Europe/Minsk").date()
        anna = await session.scalar(select(Person).where(Person.name == "Анна Образцова"))
        for person in await session.scalars(select(Person)):
            person.active = person.id == anna.id
        anna.birth_month = today.month
        anna.birth_day = today.day
        await session.commit()
    await _login(app, client)
    page = await client.get("/settings")
    sent = await client.post(
        "/settings/send",
        data={"csrf": _csrf(page.text), "chat_id": "-100500"},
        follow_redirects=True,
    )
    assert "Напоминание отправлено" in sent.text
    text = app.state.sender.messages[0][1]
    assert text.startswith("Не забудьте поздравить следующих людей:")
    assert text.endswith("Пусть торт будет больше планов на год.")


async def test_settings_can_send_a_reminder_now(app, client) -> None:
    await _import_sample(app)
    app.state.sender = MemorySender()
    async with app.state.sessionmaker() as session:
        for person in await session.scalars(select(Person)):
            person.active = False
        await session.commit()
    await _login(app, client)
    page = await client.get("/settings")
    assert "Не забудьте поздравить следующих людей" in page.text
    empty = await client.post(
        "/settings/send",
        data={"csrf": _csrf(page.text), "chat_id": "-100500"},
        follow_redirects=True,
    )
    assert "сообщение не отправлялось" in empty.text
    assert app.state.sender.messages == []

    async with app.state.sessionmaker() as session:
        today = local_now(utcnow(), "Europe/Minsk").date()
        soon = today + timedelta(days=30)
        later = today + timedelta(days=31)
        anna = await session.scalar(select(Person).where(Person.name == "Анна Образцова"))
        boris = await session.scalar(select(Person).where(Person.name == "Борис Тестов"))
        vera = await session.scalar(select(Person).where(Person.name == "Вера Примерная"))
        anna.active = True
        anna.birth_month = today.month
        anna.birth_day = today.day
        anna.birth_year = today.year - 30
        boris.active = True
        boris.birth_month = soon.month
        boris.birth_day = soon.day
        boris.birth_year = None
        vera.active = True
        vera.birth_month = later.month
        vera.birth_day = later.day
        await session.commit()
    page = await client.get("/settings")
    sent = await client.post(
        "/settings/send",
        data={"csrf": _csrf(page.text), "chat_id": "-100500"},
        follow_redirects=True,
    )
    assert "Напоминание отправлено" in sent.text
    assert len(app.state.sender.messages) == 1
    text = app.state.sender.messages[0][1]
    assert app.state.sender.messages[0][0] == -100500
    assert text.startswith("Не забудьте поздравить следующих людей:")
    assert "Анна Образцова" in text
    assert "Борис Тестов" in text
    assert "Вера Примерная" not in text
    assert "Егор Черновик" not in text
    assert NOTE not in text
    async with app.state.sessionmaker() as session:
        rows = list(await session.scalars(select(SentReminder)))
    assert rows == []

    page = await client.get("/settings")
    await client.post(
        "/settings/send",
        data={"csrf": _csrf(page.text), "chat_id": "-100500"},
        follow_redirects=True,
    )
    assert len(app.state.sender.messages) == 2

    app.state.sender = _FailingSender()
    page = await client.get("/settings")
    failed = await client.post(
        "/settings/send",
        data={"csrf": _csrf(page.text), "chat_id": "-100500"},
        follow_redirects=True,
    )
    assert failed.status_code == 400
    assert "Не получилось отправить" in failed.text

    page = await client.get("/settings")
    unknown = await client.post(
        "/settings/send",
        data={"csrf": _csrf(page.text), "chat_id": "999"},
        follow_redirects=True,
    )
    assert unknown.status_code == 400
    assert "не в списке доступа" in unknown.text


class _FailingSender:
    async def send_message(self, chat_id: int, text: str) -> None:
        raise RuntimeError("down")


def test_alembic_upgrade_on_sqlite(tmp_path, monkeypatch) -> None:
    from alembic import command
    from alembic.config import Config

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'migrated.db'}")
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")


def test_empty_allowed_env_still_seeds_admin(tmp_path) -> None:
    application = create_app(
        make_settings(tmp_path, allowed_telegram_user_ids=[], admin_telegram_user_ids=[111]),
        start_background=False,
    )

    async def check() -> int:
        async with application.router.lifespan_context(application):
            transport = ASGITransport(app=application)
            async with AsyncClient(transport=transport, base_url="http://test") as http:
                response = await http.get("/health")
            async with application.state.sessionmaker() as session:
                user = await session.get(AllowUser, 111)
            assert user is not None
            assert user.role == "admin"
            return response.status_code

    import asyncio

    assert asyncio.run(check()) == 200
