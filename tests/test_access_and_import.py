from __future__ import annotations

import json

import jsonschema

from app.access import Decision, broadcast_user_ids, can_drop_admin, evaluate_command, membership_action
from app.config import Settings
from app.importer import parse_document
from app.texts import command_for_button, denial_text
from tests.conftest import ROOT, load_json


def test_canonical_sample_matches_schema() -> None:
    schema = load_json("birthdays.schema.json")
    jsonschema.validate(load_json("birthdays.sample.json"), schema)


def test_alt_shapes_drop_phone_and_keep_expected_people() -> None:
    raw = (ROOT / "fixtures" / "birthdays.alt-shapes.json").read_bytes()
    phone = "+375000000000"
    result = parse_document(raw)
    rendered = json.dumps(
        {
            "errors": result.errors,
            "ignored": result.ignored_keys,
            "warnings": result.warnings,
            "names": [draft.name for draft in result.drafts],
        },
        ensure_ascii=False,
    )
    assert result.errors == []
    assert result.ignored_keys == ["phone"]
    assert phone not in rendered
    by_name = {draft.name: draft for draft in result.drafts}
    assert by_name["Кирилл Форматов"].day == 3
    assert by_name["Кирилл Форматов"].month == 11
    assert by_name["Кирилл Форматов"].year == 1988
    assert by_name["Кирилл Форматов"].relation == "кум"
    assert by_name["Кирилл Форматов"].active is True
    assert by_name["Лариса Форматова"].day == 29
    assert by_name["Лариса Форматова"].month == 2
    assert by_name["Лариса Форматова"].year == 1996
    assert by_name["Лариса Форматова"].relation == "кума"
    assert by_name["Мирон Форматов"].year is None
    assert by_name["Мирон Форматов"].month == 12
    assert by_name["Мирон Форматов"].day == 8
    assert by_name["Нина Архивная"].active is False
    assert by_name["Олег Лишний"].month == 6
    assert not hasattr(by_name["Олег Лишний"], "phone")


def test_camel_case_export_maps_names_dates_and_roles() -> None:
    raw = (ROOT / "fixtures" / "birthdays.camel.json").read_bytes()
    result = parse_document(raw)
    rendered = json.dumps(
        {"errors": result.errors, "ignored": result.ignored_keys, "warnings": result.warnings},
        ensure_ascii=False,
    )
    assert result.errors == []
    assert result.ignored_keys == ["gender", "createdAt", "updatedAt"]
    assert "2020-01-01T00:00:00.000Z" not in rendered
    by_name = {draft.name: draft for draft in result.drafts}
    kirill = by_name["Кирилл Форматов"]
    assert kirill.source_key == "camel-kirill"
    assert kirill.day == 3 and kirill.month == 11 and kirill.year == 1988
    assert kirill.relation == "отец"
    assert kirill.notes == "только для панели"
    larisa = by_name["Лариса Форматова"]
    assert larisa.relation is None
    assert larisa.day == 29 and larisa.month == 2 and larisa.year == 1996


def test_invalid_file_is_rejected_without_drafts() -> None:
    result = parse_document((ROOT / "fixtures" / "birthdays.invalid.json").read_bytes())
    assert result.drafts == []
    assert len(result.errors) == 5
    assert any(error.startswith("Строка 1") for error in result.errors)
    assert any(error.startswith("Строка 4") for error in result.errors)


def test_russian_buttons_map_to_commands() -> None:
    assert command_for_button("Сегодня") == "today"
    assert command_for_button("Ближайшие") == "upcoming"
    assert command_for_button("Справка") == "help"
    assert command_for_button("Панель") == "admin"
    assert command_for_button("привет") is None


def test_denial_hides_fixture_names() -> None:
    sample = load_json("birthdays.sample.json")
    outcome = evaluate_command(
        command="today",
        user_id=50,
        chat_type="group",
        user_allowed=False,
        user_is_admin=False,
        chat_allowed=True,
        today_text="Анна Образцова",
    )
    assert outcome.decision is Decision.DENY
    assert outcome.record_denial
    assert outcome.register_start is False
    assert outcome.text == denial_text(50)
    private = evaluate_command(
        command="start",
        user_id=50,
        chat_type="private",
        user_allowed=False,
        user_is_admin=False,
        chat_allowed=False,
    )
    assert private.register_start is True
    for person in sample["people"]:
        assert person["name"] not in (outcome.text or "")


def test_guest_and_unknown_chat() -> None:
    guest = evaluate_command(
        command="today",
        user_id=50,
        chat_type="group",
        user_allowed=False,
        user_is_admin=False,
        chat_allowed=True,
        today_text="секрет",
    )
    assert guest.text is not None
    assert "секрет" not in guest.text
    silent = evaluate_command(
        command="today",
        user_id=111,
        chat_type="group",
        user_allowed=True,
        user_is_admin=True,
        chat_allowed=False,
        today_text="Анна Образцова",
    )
    assert silent.decision is Decision.SILENT
    assert silent.text is None


def test_last_admin_and_broadcast_filter() -> None:
    assert not can_drop_admin({111}, 111)
    assert can_drop_admin({111, 333}, 111)
    assert broadcast_user_ids([111, 999, 111], {111, 222}, {111}) == [111]


def test_env_lists_are_comma_separated(monkeypatch) -> None:
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_IDS", "111, 222")
    monkeypatch.setenv("ADMIN_TELEGRAM_USER_IDS", "111")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "-100500")
    settings = Settings(_env_file=None)
    assert settings.allowed_telegram_user_ids == [111, 222]
    assert settings.admin_telegram_user_ids == [111]
    assert settings.allowed_chat_ids == [-100500]


def test_stranger_is_removed_from_unknown_chat_and_admin_is_not() -> None:
    stranger = membership_action(
        chat_allowed=False,
        actor_is_admin=False,
        actor_id=50,
        title="Семья",
        chat_id=-100500,
        joined=True,
    )
    assert stranger.leave
    assert stranger.notify_text is None
    admin = membership_action(
        chat_allowed=False,
        actor_is_admin=True,
        actor_id=111,
        title="Семья",
        chat_id=-100500,
        joined=True,
    )
    assert not admin.leave
    assert admin.notify_user_id == 111
    assert admin.notify_text is not None
    assert "-100500" in admin.notify_text
    assert "Семья" in admin.notify_text
    for person in load_json("birthdays.sample.json")["people"]:
        assert person["name"] not in admin.notify_text
