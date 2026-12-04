from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.access import broadcast_chat_ids, broadcast_user_ids
from app.calendar import age_for_message, age_looks_wrong, local_now, next_occasion, parse_hhmm, valid_birth
from app.clock import as_utc, utcnow
from app.db import transaction
from app.delivery import RecipientBlocked
from app.importer import PersonDraft, parse_document
from app.greetings import GreetingSubject
from app.models import BotUser, Person, SentReminder
from app.security import csrf_ok, read_session, session_payload
from app.store import (
    add_allow_user,
    add_chat,
    allowed_chat_id_set,
    allowed_user_ids,
    apply_replace,
    apply_upsert,
    audit,
    consume_login_token,
    login_token_usable,
    create_person,
    delete_import_preview,
    delete_person,
    deliver_broadcast,
    get_settings,
    list_allow_users,
    list_audit,
    list_bot_users,
    list_broadcasts,
    list_chats,
    list_denials,
    list_people,
    load_broadcast_draft,
    remembered_names,
    load_import_preview,
    people_for_window,
    plan_replace,
    remove_allow_user,
    remove_chat,
    save_broadcast_draft,
    save_import_preview,
    save_settings,
    set_chat_reminders,
    update_person,
    user_record,
)
from app.reminders import send_reminder_now
from app.texts import format_day_month

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
log = logging.getLogger("birthday.admin")
FLASH = {
    "saved": "Сохранено.",
    "sent_now": "Напоминание отправлено.",
    "empty_now": "В ближайшие 30 дней дней рождения нет, сообщение не отправлялось.",
    "imported": "Импорт выполнен.",
    "sent": "Сообщение отправлено.",
    "deleted": "Запись удалена.",
    "access": "Список доступа обновлён.",
}


@dataclass
class Admin:
    user_id: int
    csrf: str


def _redirect(path: str, code: str | None = None) -> RedirectResponse:
    target = path if not code else f"{path}?ok={code}"
    return RedirectResponse(target, status_code=303)


def _flash(request: Request) -> str:
    return FLASH.get(request.query_params.get("ok", ""), "")


async def _admin(request: Request) -> Admin | RedirectResponse:
    payload = read_session(request.cookies.get("bn_session"), request.app.state.settings.session_secret)
    if payload is None:
        return _redirect("/login")
    async with request.app.state.sessionmaker() as session:
        user = await user_record(session, int(payload["uid"]))
    if user is None or user.role != "admin":
        return _redirect("/login")
    return Admin(int(payload["uid"]), str(payload["csrf"]))


def _page(request: Request, name: str, context: dict, status_code: int = 200) -> HTMLResponse:
    context.setdefault("flash", _flash(request))
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def _stale(request: Request) -> HTMLResponse:
    return _page(request, "stale.html", {"title": "Сессия"}, status_code=403)


async def _form_admin(request: Request) -> tuple[Admin, dict] | Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    form = await request.form()
    data: dict = {}
    for key in form.keys():
        values = form.getlist(key)
        data[key] = values if len(values) > 1 else values[0]
    token = data.get("csrf")
    if isinstance(token, list):
        token = token[-1]
    if not csrf_ok(str(token) if token is not None else None, admin.csrf):
        return _stale(request)
    return admin, data


def _draft_from_form(data: dict, *, source_key: str | None = None) -> tuple[PersonDraft | None, str | None]:
    name = " ".join(str(data.get("name") or "").split())
    if not name:
        return None, "Укажите имя."
    try:
        day = int(str(data.get("day") or ""))
        month = int(str(data.get("month") or ""))
    except ValueError:
        return None, "День и месяц должны быть числами."
    year_text = str(data.get("year") or "").strip()
    year: int | None
    if not year_text:
        year = None
    else:
        try:
            year = int(year_text)
        except ValueError:
            return None, "Год должен быть числом."
    if not valid_birth(day, month, year):
        return None, "Такой даты не бывает."
    telegram_text = str(data.get("telegram_user_id") or "").strip()
    telegram: int | None = None
    if telegram_text:
        if not telegram_text.lstrip("-").isdigit():
            return None, "Telegram ID должен быть числом."
        telegram = int(telegram_text)
    aliases = [part.strip() for part in str(data.get("aliases") or "").split(",") if part.strip()]
    relation = " ".join(str(data.get("relation") or "").split()) or None
    notes = str(data.get("notes") or "")
    active = str(data.get("active") or "") == "on"
    return (
        PersonDraft(
            source_key=source_key,
            name=name,
            aliases=aliases,
            relation=relation,
            day=day,
            month=month,
            year=year,
            telegram_user_id=telegram,
            active=active,
            notes=notes,
            has_aliases=True,
            has_relation=True,
            has_telegram=True,
            has_active=True,
            has_notes=True,
        ),
        None,
    )


def _person_form(person: Person | None) -> dict:
    if person is None:
        return {
            "name": "",
            "aliases": "",
            "relation": "",
            "day": "",
            "month": "",
            "year": "",
            "telegram_user_id": "",
            "active": True,
            "notes": "",
            "age_warning": False,
        }
    return {
        "name": person.name,
        "aliases": ", ".join(person.aliases or []),
        "relation": person.relation or "",
        "day": person.birth_day,
        "month": person.birth_month,
        "year": "" if person.birth_year is None else person.birth_year,
        "telegram_user_id": "" if person.telegram_user_id is None else person.telegram_user_id,
        "active": person.active,
        "notes": person.notes,
        "age_warning": False,
    }


def _set_cookie(response: Response, request: Request, user_id: int) -> None:
    settings = request.app.state.settings
    value, _csrf = session_payload(user_id, settings.session_secret)
    response.set_cookie(
        "bn_session",
        value,
        max_age=60 * 60 * 12,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


@router.get("/login", response_class=HTMLResponse)
async def login_get(request: Request) -> Response:
    token = request.query_params.get("token", "")
    if not token:
        return _page(request, "login.html", {"title": "Вход", "invalid": False, "token": ""})
    async with request.app.state.sessionmaker() as session:
        usable = await login_token_usable(session, token)
    if not usable:
        return _page(request, "login.html", {"title": "Вход", "invalid": True, "token": ""}, status_code=400)
    return _page(request, "login.html", {"title": "Вход", "invalid": False, "token": token})


@router.post("/login")
async def login_post(request: Request) -> Response:
    form = await request.form()
    token = str(form.get("token") or "")
    async with transaction(request.app.state.sessionmaker) as session:
        user_id = await consume_login_token(session, token)
        if user_id is not None:
            await audit(session, user_id, "login", {})
    if user_id is None:
        return _page(request, "login.html", {"title": "Вход", "invalid": True, "token": ""}, status_code=400)
    response = _redirect("/")
    _set_cookie(response, request, user_id)
    return response


@router.post("/logout")
async def logout(request: Request) -> Response:
    admin = await _form_admin(request)
    if not isinstance(admin, tuple):
        return admin
    response = _redirect("/login")
    response.delete_cookie("bn_session", path="/")
    return response


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    async with request.app.state.sessionmaker() as session:
        settings_row = await get_settings(session)
        people = await list_people(session)
        today = local_now(utcnow(), settings_row.timezone).date()
        upcoming = people_for_window(people, today, settings_row.include_age, 30, None)
        sent_rows = list(
            await session.scalars(
                select(SentReminder)
                .options(selectinload(SentReminder.person))
                .where(SentReminder.status == "sent")
                .order_by(SentReminder.updated_at.desc())
                .limit(8)
            )
        )
        missed_rows = list(
            await session.scalars(
                select(SentReminder)
                .options(selectinload(SentReminder.person))
                .where(SentReminder.status == "missed")
                .order_by(SentReminder.updated_at.desc())
                .limit(30)
            )
        )
        upcoming_view = [
            {
                "when": format_day_month(item["occasion"].day, item["occasion"].month),
                "name": item["person"].name,
                "relation": item["person"].relation or "",
                "age": item["age"],
                "delta": item["delta"],
            }
            for item in sorted(upcoming, key=lambda item: (item["occasion"], item["person"].name.casefold()))
        ]
        sent_view = [
            {"name": row.person.name, "when": row.occasion_date.isoformat(), "chat_id": row.chat_id}
            for row in sent_rows
        ]
        missed_view = [
            {"name": row.person.name, "chat_id": row.chat_id}
            for row in missed_rows
            if local_now(as_utc(row.updated_at), settings_row.timezone).date() == today
        ]
        today_label = today.isoformat()
    return _page(
        request,
        "dashboard.html",
        {
            "title": "Сегодня",
            "admin": admin,
            "upcoming": upcoming_view,
            "sent": sent_view,
            "missed": missed_view,
            "today": today_label,
        },
    )


@router.get("/people", response_class=HTMLResponse)
async def people_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    async with request.app.state.sessionmaker() as session:
        people = await list_people(session)
    return _page(
        request,
        "people.html",
        {
            "title": "Люди",
            "admin": admin,
            "people": [
                {
                    "id": person.id,
                    "name": person.name,
                    "when": format_day_month(person.birth_day, person.birth_month),
                    "relation": person.relation or "",
                    "active": person.active,
                }
                for person in people
            ],
        },
    )


@router.get("/people/new", response_class=HTMLResponse)
async def person_new(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    return _page(
        request,
        "person_form.html",
        {"title": "Новый человек", "admin": admin, "person": None, "form": _person_form(None), "error": ""},
    )


@router.post("/people/new")
async def person_create(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    draft, error = _draft_from_form(data)
    if draft is None:
        return _page(
            request,
            "person_form.html",
            {"title": "Новый человек", "admin": admin, "person": None, "form": _form_values(data), "error": error},
            status_code=400,
        )
    async with transaction(request.app.state.sessionmaker) as session:
        person = await create_person(session, draft)
        await audit(session, admin.user_id, "person_create", {"person_id": person.id})
    return _redirect(f"/people/{person.id}", "saved")


@router.get("/people/{person_id}", response_class=HTMLResponse)
async def person_edit(request: Request, person_id: int) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    async with request.app.state.sessionmaker() as session:
        person = await session.get(Person, person_id)
        settings_row = await get_settings(session)
    if person is None:
        return _redirect("/people")
    today = local_now(utcnow(), settings_row.timezone).date()
    form = _person_form(person)
    occasion = next_occasion(today, person.birth_month, person.birth_day)
    form["age_warning"] = age_looks_wrong(occasion, person.birth_year)
    return _page(
        request,
        "person_form.html",
        {"title": person.name, "admin": admin, "person": person, "form": form, "error": ""},
    )


@router.post("/people/{person_id}")
async def person_update(request: Request, person_id: int) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    async with transaction(request.app.state.sessionmaker) as session:
        person = await session.get(Person, person_id)
        if person is None:
            return _redirect("/people")
        draft, error = _draft_from_form(data, source_key=person.source_key)
        if draft is None:
            form = _form_values(data)
            return _page(
                request,
                "person_form.html",
                {"title": person.name, "admin": admin, "person": person, "form": form, "error": error},
                status_code=400,
            )
        await update_person(session, person, draft)
        await audit(session, admin.user_id, "person_update", {"person_id": person.id})
    return _redirect(f"/people/{person_id}", "saved")


@router.post("/people/{person_id}/delete")
async def person_delete(request: Request, person_id: int) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    async with transaction(request.app.state.sessionmaker) as session:
        person = await session.get(Person, person_id)
        if person is None:
            return _redirect("/people")
        if str(data.get("confirm_name") or "") != person.name:
            form = _person_form(person)
            return _page(
                request,
                "person_form.html",
                {
                    "title": person.name,
                    "admin": admin,
                    "person": person,
                    "form": form,
                    "error": "Имя не совпало, запись на месте.",
                },
                status_code=400,
            )
        await delete_person(session, person_id)
        await audit(session, admin.user_id, "person_delete", {"person_id": person_id})
    return _redirect("/people", "deleted")


@router.get("/import", response_class=HTMLResponse)
async def import_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    return _page(request, "import.html", {"title": "Импорт", "admin": admin, "errors": [], "ignored": [], "warnings": []})


@router.post("/import")
async def import_post(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    upload = data.get("file")
    mode = str(data.get("mode") or "upsert")
    raw = b""
    if upload is not None and hasattr(upload, "read"):
        raw = await upload.read()
    result = parse_document(raw)
    if result.errors or not raw:
        errors = result.errors or ["Выберите JSON-файл."]
        return _page(
            request,
            "import.html",
            {
                "title": "Импорт",
                "admin": admin,
                "errors": errors,
                "ignored": result.ignored_keys,
                "warnings": [],
            },
            status_code=400,
        )
    async with transaction(request.app.state.sessionmaker) as session:
        if mode == "replace":
            plan = await plan_replace(session, result.drafts)
            token = await save_import_preview(session, admin.user_id, result.drafts)
            await audit(session, admin.user_id, "import_preview", {"count": len(result.drafts)})
            return _page(
                request,
                "import_plan.html",
                {
                    "title": "План замены",
                    "admin": admin,
                    "plan": plan,
                    "token": token,
                    "ignored": result.ignored_keys,
                    "warnings": result.warnings,
                },
            )
        added, updated = await apply_upsert(session, result.drafts)
        await audit(session, admin.user_id, "import", {"added": added, "updated": updated})
    return _page(
        request,
        "import.html",
        {
            "title": "Импорт",
            "admin": admin,
            "errors": [],
            "ignored": result.ignored_keys,
            "warnings": result.warnings,
            "flash": f"Добавлено: {added}. Обновлено: {updated}.",
        },
    )


@router.post("/import/confirm")
async def import_confirm(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    token = str(data.get("preview") or "")
    async with transaction(request.app.state.sessionmaker) as session:
        drafts = await load_import_preview(session, token, admin.user_id)
        if drafts is None:
            return _redirect("/import")
        plan = await apply_replace(session, drafts)
        await delete_import_preview(session, token)
        await audit(
            session,
            admin.user_id,
            "import_replace",
            {"added": len(plan.added), "updated": len(plan.updated), "deactivated": len(plan.deactivated)},
        )
    return _redirect("/people", "imported")


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    async with request.app.state.sessionmaker() as session:
        row = await get_settings(session)
        chats = await list_chats(session)
    return _page(
        request,
        "settings.html",
        {"title": "Напоминания", "admin": admin, "settings": row, "chats": chats, "error": ""},
    )


@router.post("/settings")
async def settings_save(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    timezone_name = str(data.get("timezone") or "").strip()
    reminder = str(data.get("reminder_time") or "").strip()
    catchup = str(data.get("catchup_until") or "").strip()
    try:
        ZoneInfo(timezone_name)
        parse_hhmm(reminder)
        parse_hhmm(catchup)
    except (ZoneInfoNotFoundError, ValueError):
        return await _settings_error(request, admin, "Проверьте пояс и время в формате ЧЧ:ММ.")
    reminder_minutes = _minutes(reminder)
    catchup_minutes = _minutes(catchup)
    if catchup_minutes < reminder_minutes:
        return await _settings_error(request, admin, "Время догона должно быть не раньше времени отправки.")
    days: list[int] = []
    for part in str(data.get("advance_days") or "").replace(" ", "").split(","):
        if not part:
            continue
        if not part.isdigit():
            return await _settings_error(request, admin, "Горизонты — это дни через запятую, например 7, 1, 0.")
        days.append(int(part))
    if not days:
        return await _settings_error(request, admin, "Укажите хотя бы один горизонт.")
    include_age = str(data.get("include_age") or "") == "on"
    enabled = {int(item) for item in _many(data, "chat_enabled") if str(item).lstrip("-").isdigit()}
    async with transaction(request.app.state.sessionmaker) as session:
        await save_settings(
            session,
            timezone_name=timezone_name,
            reminder_time=reminder,
            catchup_until=catchup,
            advance_days=days,
            include_age=include_age,
        )
        chats = await list_chats(session)
        for chat in chats:
            await set_chat_reminders(session, chat.chat_id, chat.chat_id in enabled)
        await audit(session, admin.user_id, "settings", {})
    return _redirect("/settings", "saved")


@router.post("/settings/send")
async def settings_send_now(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    raw = str(data.get("chat_id") or "").strip()
    if not raw.lstrip("-").isdigit():
        return await _settings_error(request, admin, "Выберите чат.")
    chat_id = int(raw)
    async with transaction(request.app.state.sessionmaker) as session:
        result = await send_reminder_now(
            session,
            chat_id=chat_id,
            now=utcnow(),
            sender=request.app.state.sender,
            greeter=request.app.state.greeter,
        )
        if result.status == "sent":
            await audit(session, admin.user_id, "reminder_now", {"chat_id": chat_id, "people": result.people})
    if result.status == "sent":
        return _redirect("/settings", "sent_now")
    if result.status == "empty":
        return _redirect("/settings", "empty_now")
    if result.status == "unknown":
        return await _settings_error(request, admin, "Этот чат не в списке доступа.")
    return await _settings_error(request, admin, "Не получилось отправить. Проверьте, что бот всё ещё в этом чате.")


@router.get("/broadcast", response_class=HTMLResponse)
async def broadcast_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    async with request.app.state.sessionmaker() as session:
        allowed = {user.telegram_user_id for user in await list_allow_users(session)}
        users = [user for user in await list_bot_users(session) if user.telegram_user_id in allowed and user.dm_available]
        chats = await list_chats(session)
        history = await list_broadcasts(session)
    return _page(
        request,
        "broadcast.html",
        {"title": "Сообщение", "admin": admin, "users": users, "chats": chats, "history": history, "error": ""},
    )


@router.post("/broadcast")
async def broadcast_preview(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    body = str(data.get("body") or "").strip()
    if not body:
        return _redirect("/broadcast")
    if len(body) > 4096:
        return _page(request, "broadcast.html", await _broadcast_context(request, admin, "Текст длиннее 4096 символов."), status_code=400)
    chat_ids = [int(item) for item in _many(data, "chat_id") if str(item).lstrip("-").isdigit()]
    user_ids = [int(item) for item in _many(data, "user_id") if str(item).lstrip("-").isdigit()]
    async with transaction(request.app.state.sessionmaker) as session:
        from app.access import broadcast_chat_ids, broadcast_user_ids
        from app.store import allowed_chat_id_set, allowed_user_ids

        chats = broadcast_chat_ids(chat_ids, await allowed_chat_id_set(session))
        started = {
            user.telegram_user_id
            for user in await list_bot_users(session)
            if user.dm_available
        }
        users = broadcast_user_ids(user_ids, await allowed_user_ids(session), started)
        if not chats and not users:
            allowed = {user.telegram_user_id for user in await list_allow_users(session)}
            visible_users = [
                user for user in await list_bot_users(session) if user.telegram_user_id in allowed and user.dm_available
            ]
            visible_chats = await list_chats(session)
            history = await list_broadcasts(session)
            return _page(
                request,
                "broadcast.html",
                {
                    "title": "Сообщение",
                    "admin": admin,
                    "users": visible_users,
                    "chats": visible_chats,
                    "history": history,
                    "error": "Выберите чат из списка или человека, который уже нажал /start.",
                },
                status_code=400,
            )
        token = await save_broadcast_draft(
            session, admin_id=admin.user_id, body=body, chat_ids=chats, user_ids=users
        )
    return _page(
        request,
        "broadcast_confirm.html",
        {
            "title": "Подтверждение",
            "admin": admin,
            "body": body,
            "chat_count": len(chats),
            "user_count": len(users),
            "token": token,
        },
    )


@router.post("/broadcast/confirm")
async def broadcast_send(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    token = str(data.get("draft") or "")
    async with transaction(request.app.state.sessionmaker) as session:
        draft = await load_broadcast_draft(session, token, admin.user_id)
        if draft is None:
            return _redirect("/broadcast")
        sender = request.app.state.sender
        await deliver_broadcast(
            session,
            actor_id=admin.user_id,
            body=draft.body,
            chat_ids=list(draft.chat_ids),
            user_ids=list(draft.user_ids),
            sender=sender,
        )
        await session.delete(draft)
    return _redirect("/broadcast", "sent")


@router.get("/playground", response_class=HTMLResponse)
async def playground_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    return _page(request, "playground.html", await _playground_context(request, admin))


@router.post("/playground")
async def playground_generate(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    person_id = _person_id(data.get("person_id"))
    context = await _playground_context(request, admin, person_id=person_id)
    if person_id is None:
        context["error"] = "Выберите человека."
        return _page(request, "playground.html", context, status_code=400)
    async with request.app.state.sessionmaker() as session:
        person = await session.get(Person, person_id)
        settings_row = await get_settings(session)
    if person is None or settings_row is None:
        context["error"] = "Этого человека нет в списке."
        return _page(request, "playground.html", context, status_code=400)
    greeter = request.app.state.greeter
    if greeter is None:
        context["error"] = "Задайте OPENAI_API_KEY в переменных сервиса. Без ключа напоминания уходят как раньше."
        return _page(request, "playground.html", context, status_code=400)
    today = local_now(utcnow(), settings_row.timezone).date()
    occasion = next_occasion(today, person.birth_month, person.birth_day)
    subject = GreetingSubject(
        name=person.name,
        relation=person.relation,
        day=person.birth_day,
        month=person.birth_month,
        age=age_for_message(occasion, person.birth_year, settings_row.include_age),
        days_until=(occasion - today).days,
    )
    try:
        context["body"] = await greeter.greeting(subject)
    except Exception as exc:
        log.error("playground greeting failed: %s", type(exc).__name__)
        context["error"] = "Не получилось сгенерировать. Попробуйте ещё раз."
        return _page(request, "playground.html", context, status_code=400)
    return _page(request, "playground.html", context)


@router.post("/playground/send")
async def playground_send(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    body = str(data.get("body") or "").strip()
    person_id = _person_id(data.get("person_id"))
    context = await _playground_context(request, admin, person_id=person_id, body=body)
    if not body:
        context["error"] = "Текст пустой."
        return _page(request, "playground.html", context, status_code=400)
    if len(body) > 4096:
        context["error"] = "Текст длиннее 4096 символов."
        return _page(request, "playground.html", context, status_code=400)
    destination = _destination(str(data.get("target") or ""))
    if destination is None:
        context["error"] = "Выберите чат или человека."
        return _page(request, "playground.html", context, status_code=400)
    kind, target = destination
    async with transaction(request.app.state.sessionmaker) as session:
        if kind == "chat":
            chats = broadcast_chat_ids([target], await allowed_chat_id_set(session))
            users: list[int] = []
        else:
            chats = []
            started = {
                user.telegram_user_id
                for user in await list_bot_users(session)
                if user.dm_available
            }
            users = broadcast_user_ids([target], await allowed_user_ids(session), started)
        chosen = [*chats, *users]
        if not chosen:
            context["error"] = "Выберите чат из списка или человека, который уже нажал /start."
            return _page(request, "playground.html", context, status_code=400)
        chat_id = chosen[0]
        try:
            await request.app.state.sender.send_message(chat_id, body)
        except RecipientBlocked:
            bot_user = await session.get(BotUser, chat_id)
            if bot_user is not None:
                bot_user.dm_available = False
            context["error"] = "Этот человек не может получить сообщение: бот для него закрыт."
            return _page(request, "playground.html", context, status_code=400)
        except Exception as exc:
            log.error("playground send failed: %s", type(exc).__name__)
            context["error"] = "Не получилось отправить. Проверьте, что бот всё ещё в этом чате."
            return _page(request, "playground.html", context, status_code=400)
        await audit(session, admin.user_id, "greeting", {"chat_id": chat_id})
    context["notice"] = "Поздравление отправлено."
    return _page(request, "playground.html", context)


@router.get("/access", response_class=HTMLResponse)
async def access_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    return _page(request, "access.html", await _access_context(request, admin, ""))


@router.post("/access/users")
async def access_user_add(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    raw = str(data.get("telegram_user_id") or "").strip()
    role = str(data.get("role") or "member")
    if not raw.lstrip("-").isdigit():
        return await _access_error(request, admin, "Telegram ID должен быть числом.")
    error: str | None = None
    async with transaction(request.app.state.sessionmaker) as session:
        error = await add_allow_user(session, int(raw), role)
        if not error:
            await audit(session, admin.user_id, "access_user", {"telegram_user_id": int(raw)})
    if error:
        return await _access_error(request, admin, error)
    return _redirect("/access", "access")


@router.post("/access/users/{user_id}/remove")
async def access_user_remove(request: Request, user_id: int) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, _data = parsed
    error: str | None = None
    async with transaction(request.app.state.sessionmaker) as session:
        error = await remove_allow_user(session, user_id)
        if not error:
            await audit(session, admin.user_id, "access_remove", {"telegram_user_id": user_id})
    if error:
        return await _access_error(request, admin, error)
    return _redirect("/access", "access")


@router.post("/access/chats")
async def access_chat_add(request: Request) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, data = parsed
    raw = str(data.get("chat_id") or "").strip()
    if not raw.lstrip("-").isdigit():
        return await _access_error(request, admin, "ID чата должен быть числом.")
    async with transaction(request.app.state.sessionmaker) as session:
        await add_chat(session, int(raw), str(data.get("title") or ""))
        await audit(session, admin.user_id, "access_chat", {"chat_id": int(raw)})
    return _redirect("/access", "access")


@router.post("/access/chats/{chat_id}/remove")
async def access_chat_remove(request: Request, chat_id: int) -> Response:
    parsed = await _form_admin(request)
    if not isinstance(parsed, tuple):
        return parsed
    admin, _data = parsed
    async with transaction(request.app.state.sessionmaker) as session:
        await remove_chat(session, chat_id)
        await audit(session, admin.user_id, "access_chat_remove", {"chat_id": chat_id})
    return _redirect("/access", "access")


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request) -> Response:
    admin = await _admin(request)
    if isinstance(admin, RedirectResponse):
        return admin
    async with request.app.state.sessionmaker() as session:
        rows = await list_audit(session)
    return _page(request, "audit.html", {"title": "Журнал", "admin": admin, "rows": rows})


def _form_values(data: dict) -> dict:
    return {
        "name": str(data.get("name") or ""),
        "aliases": str(data.get("aliases") or ""),
        "relation": str(data.get("relation") or ""),
        "day": str(data.get("day") or ""),
        "month": str(data.get("month") or ""),
        "year": str(data.get("year") or ""),
        "telegram_user_id": str(data.get("telegram_user_id") or ""),
        "active": str(data.get("active") or "") == "on",
        "notes": str(data.get("notes") or ""),
        "age_warning": False,
    }


def _many(data: dict, key: str) -> list:
    value = data.get(key)
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _person_id(value: object) -> int | None:
    text = str(value or "").strip()
    if not text.isdigit():
        return None
    return int(text)


def _destination(value: str) -> tuple[str, int] | None:
    kind, sep, raw = value.partition(":")
    if sep != ":" or kind not in {"chat", "user"} or not raw.lstrip("-").isdigit():
        return None
    return kind, int(raw)


async def _playground_context(
    request: Request,
    admin: Admin,
    *,
    person_id: int | None = None,
    body: str = "",
    error: str = "",
    notice: str = "",
) -> dict:
    async with request.app.state.sessionmaker() as session:
        people = await list_people(session)
        chats = await list_chats(session)
        allowed = {user.telegram_user_id for user in await list_allow_users(session)}
        users = [
            user
            for user in await list_bot_users(session)
            if user.telegram_user_id in allowed and user.dm_available
        ]
    return {
        "title": "Playground",
        "admin": admin,
        "people": people,
        "chats": chats,
        "users": users,
        "person_id": person_id,
        "body": body,
        "error": error,
        "notice": notice,
        "configured": request.app.state.greeter is not None,
    }


def _minutes(value: str) -> int:
    parsed = parse_hhmm(value)
    return parsed.hour * 60 + parsed.minute


async def _settings_error(request: Request, admin: Admin, error: str) -> HTMLResponse:
    async with request.app.state.sessionmaker() as session:
        row = await get_settings(session)
        chats = await list_chats(session)
    return _page(
        request,
        "settings.html",
        {"title": "Напоминания", "admin": admin, "settings": row, "chats": chats, "error": error},
        status_code=400,
    )


async def _broadcast_context(request: Request, admin: Admin, error: str) -> dict:
    async with request.app.state.sessionmaker() as session:
        allowed = {user.telegram_user_id for user in await list_allow_users(session)}
        users = [user for user in await list_bot_users(session) if user.telegram_user_id in allowed and user.dm_available]
        chats = await list_chats(session)
        history = await list_broadcasts(session)
    return {
        "title": "Сообщение",
        "admin": admin,
        "users": users,
        "chats": chats,
        "history": history,
        "error": error,
    }


async def _access_context(request: Request, admin: Admin, error: str) -> dict:
    async with request.app.state.sessionmaker() as session:
        users = await list_allow_users(session)
        allowed = {user.telegram_user_id for user in users}
        known = await remembered_names(session)
        chats = await list_chats(session)
        denials = await list_denials(session)
        access_users = []
        for user in users:
            username, first_name = known.get(user.telegram_user_id, ("", ""))
            access_users.append(
                {
                    "telegram_user_id": user.telegram_user_id,
                    "role": user.role,
                    "username": username,
                    "first_name": first_name,
                }
            )
        started = [
            {
                "telegram_user_id": person.telegram_user_id,
                "first_name": person.first_name or "",
                "username": person.username or "",
                "started_at": person.started_at,
                "allowed": person.telegram_user_id in allowed,
                "dm_available": person.dm_available,
            }
            for person in await list_bot_users(session)
        ]
    return {
        "title": "Доступ",
        "admin": admin,
        "users": access_users,
        "chats": chats,
        "denials": denials,
        "started": started,
        "error": error,
    }


async def _access_error(request: Request, admin: Admin, error: str) -> HTMLResponse:
    return _page(request, "access.html", await _access_context(request, admin, error), status_code=400)
