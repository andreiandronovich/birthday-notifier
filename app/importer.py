from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime

from app.calendar import valid_birth

MAX_IMPORT_BYTES = 1_048_576
NAME_KEYS = ("name", "full_name", "fio", "фио")
RELATION_KEYS = ("relation", "role", "relationship", "кто")
DATE_KEYS = ("birthday", "birth_date", "birthDate", "date", "др")
RELATION_LABELS = {
    "son": "сын",
    "daughter": "дочь",
    "father": "отец",
    "mother": "мать",
    "friend_male": "друг",
    "friend_female": "подруга",
}
KNOWN_KEYS = {
    "id",
    "aliases",
    "day",
    "month",
    "year",
    "birth",
    "telegram_user_id",
    "active",
    "notes",
    "note",
    "firstName",
    "lastName",
    "relations",
    *NAME_KEYS,
    *RELATION_KEYS,
    *DATE_KEYS,
}


@dataclass
class PersonDraft:
    source_key: str | None
    name: str
    aliases: list[str]
    relation: str | None
    day: int
    month: int
    year: int | None
    telegram_user_id: int | None
    active: bool
    notes: str
    has_aliases: bool = False
    has_relation: bool = False
    has_telegram: bool = False
    has_active: bool = False
    has_notes: bool = False


@dataclass
class ParseResult:
    drafts: list[PersonDraft] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    ignored_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize_name(name: str) -> str:
    return " ".join(name.casefold().split())


def parse_document(raw: bytes) -> ParseResult:
    if len(raw) > MAX_IMPORT_BYTES:
        return ParseResult(errors=["Файл больше 1 МБ."])
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ParseResult(errors=["Файл должен быть в кодировке UTF-8."])
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return ParseResult(errors=["Файл не является JSON."])
    return parse_payload(payload)


def parse_payload(payload: object) -> ParseResult:
    result = ParseResult()
    rows, structural = _rows(payload, result)
    if structural:
        return result
    seen_ids: set[str] = set()
    seen_natural: set[tuple[str, int, int]] = set()
    for index, row in enumerate(rows, start=1):
        draft, row_errors, ignored = _parse_row(row, index)
        for key in ignored:
            if key not in result.ignored_keys:
                result.ignored_keys.append(key)
        if row_errors:
            result.errors.extend(row_errors)
            continue
        assert draft is not None
        if draft.source_key:
            if draft.source_key in seen_ids:
                result.errors.append(f"Строка {index}: повторяющийся id.")
                continue
            seen_ids.add(draft.source_key)
        natural = (normalize_name(draft.name), draft.month, draft.day)
        if natural in seen_natural:
            result.warnings.append(f"Строка {index}: повторяется имя и дата.")
        seen_natural.add(natural)
        result.drafts.append(draft)
    if result.errors:
        result.drafts = []
    return result


def _rows(payload: object, result: ParseResult) -> tuple[list[object], bool]:
    if isinstance(payload, list):
        return payload, False
    if isinstance(payload, dict):
        for key in payload:
            if key not in {"version", "people"} and key not in result.ignored_keys:
                result.ignored_keys.append(str(key))
        if "version" in payload and payload["version"] != 1:
            result.errors.append("Поддерживается только version 1.")
            return [], True
        people = payload.get("people")
        if not isinstance(people, list):
            result.errors.append("В файле нет списка people.")
            return [], True
        return people, False
    result.errors.append("JSON должен быть списком или объектом со списком people.")
    return [], True


def _parse_row(row: object, index: int) -> tuple[PersonDraft | None, list[str], list[str]]:
    if not isinstance(row, dict):
        return None, [f"Строка {index}: ожидался объект."], []
    ignored = [str(key) for key in row if key not in KNOWN_KEYS]
    errors: list[str] = []
    name = _person_name(row)
    if not name:
        errors.append(f"Строка {index}: нет имени.")
    day, month, year, date_error = _extract_date(row)
    if date_error:
        errors.append(f"Строка {index}: {date_error}")
    elif day is None or month is None or not valid_birth(day, month, year):
        errors.append(f"Строка {index}: некорректная дата.")
    aliases, alias_error, has_aliases = _aliases(row)
    if alias_error:
        errors.append(f"Строка {index}: {alias_error}")
    relation, has_relation, relation_error = _relation(row)
    if relation_error:
        errors.append(f"Строка {index}: {relation_error}")
    telegram, has_telegram, telegram_error = _telegram(row)
    if telegram_error:
        errors.append(f"Строка {index}: {telegram_error}")
    active, has_active, active_error = _active(row)
    if active_error:
        errors.append(f"Строка {index}: {active_error}")
    notes, has_notes = _notes(row)
    source_key = row.get("id")
    if source_key is not None and (not isinstance(source_key, str) or not source_key.strip()):
        errors.append(f"Строка {index}: некорректный id.")
        source_key = None
    if errors or name is None or day is None or month is None:
        return None, errors, ignored
    return (
        PersonDraft(
            source_key=source_key.strip() if isinstance(source_key, str) else None,
            name=name,
            aliases=aliases,
            relation=relation,
            day=day,
            month=month,
            year=year,
            telegram_user_id=telegram,
            active=active,
            notes=notes,
            has_aliases=has_aliases,
            has_relation=has_relation,
            has_telegram=has_telegram,
            has_active=has_active,
            has_notes=has_notes,
        ),
        [],
        ignored,
    )


def _person_name(row: dict[str, object]) -> str | None:
    name = _first_text(row, NAME_KEYS)
    if name:
        return name
    parts: list[str] = []
    for key in ("firstName", "lastName"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(" ".join(value.split()))
    return " ".join(parts) or None


def _relation(row: dict[str, object]) -> tuple[str | None, bool, str | None]:
    text, has_text = _optional_text(row, RELATION_KEYS)
    if has_text:
        return text, True, None
    if "relations" not in row:
        return None, False, None
    value = row["relations"]
    if value is None or value == []:
        return None, True, None
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        return None, True, "некорректные связи."
    labels = [RELATION_LABELS.get(item.strip(), item.strip()) for item in value]
    return ", ".join(labels), True, None


def _first_text(row: dict[str, object], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return None


def _optional_text(row: dict[str, object], keys: tuple[str, ...]) -> tuple[str | None, bool]:
    for key in keys:
        if key not in row:
            continue
        value = row.get(key)
        if value is None:
            return None, True
        if isinstance(value, str):
            text = " ".join(value.split())
            return (text or None), True
        return None, True
    return None, False


def _aliases(row: dict[str, object]) -> tuple[list[str], str | None, bool]:
    if "aliases" not in row:
        return [], None, False
    value = row["aliases"]
    if value is None:
        return [], None, True
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()], None, True
    if isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value):
        return [item.strip() for item in value], None, True
    return [], "некорректные псевдонимы.", True


def _telegram(row: dict[str, object]) -> tuple[int | None, bool, str | None]:
    if "telegram_user_id" not in row:
        return None, False, None
    value = row["telegram_user_id"]
    if value is None or value == "":
        return None, True, None
    if isinstance(value, int):
        return value, True, None
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value), True, None
    return None, True, "некорректный telegram_user_id."


def _active(row: dict[str, object]) -> tuple[bool, bool, str | None]:
    if "active" not in row:
        return True, False, None
    value = row["active"]
    if isinstance(value, bool):
        return value, True, None
    return True, True, "поле active должно быть true или false."


def _notes(row: dict[str, object]) -> tuple[str, bool]:
    for key in ("notes", "note"):
        if key not in row:
            continue
        value = row[key]
        if value is None:
            return "", True
        return str(value), True
    return "", False


def _extract_date(row: dict[str, object]) -> tuple[int | None, int | None, int | None, str | None]:
    found: list[tuple[int, int, int | None]] = []
    if "day" in row or "month" in row or "year" in row:
        parsed = _parts(row.get("day"), row.get("month"), row.get("year"))
        if parsed is None:
            return None, None, None, "некорректная дата."
        found.append(parsed)
    if "birth" in row:
        birth = row["birth"]
        if not isinstance(birth, dict):
            return None, None, None, "некорректная дата."
        parsed = _parts(birth.get("day"), birth.get("month"), birth.get("year"))
        if parsed is None:
            return None, None, None, "некорректная дата."
        found.append(parsed)
    for key in DATE_KEYS:
        if key not in row or row[key] in (None, ""):
            continue
        value = row[key]
        if not isinstance(value, str):
            return None, None, None, "некорректная дата."
        parsed_string = _parse_date_string(value.strip())
        if parsed_string is None:
            return None, None, None, "некорректная дата."
        found.append(parsed_string)
    if not found:
        return None, None, None, "нет даты."
    first = found[0]
    if any(item != first for item in found[1:]):
        return None, None, None, "несколько разных дат."
    return first[0], first[1], first[2], None


def _parts(day: object, month: object, year: object) -> tuple[int, int, int | None] | None:
    if isinstance(day, bool) or isinstance(month, bool) or isinstance(year, bool):
        return None
    if not isinstance(day, int) or not isinstance(month, int):
        return None
    if year is None:
        return day, month, None
    if not isinstance(year, int):
        return None
    return day, month, year


def _parse_date_string(value: str) -> tuple[int, int, int] | None:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y"):
        try:
            parsed = datetime.strptime(value, fmt)
        except ValueError:
            continue
        return parsed.day, parsed.month, parsed.year
    return None
