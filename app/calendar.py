from __future__ import annotations

import calendar
from datetime import date, datetime, time
from zoneinfo import ZoneInfo


def is_leap(year: int) -> bool:
    return calendar.isleap(year)


def valid_birth(day: int, month: int, year: int | None) -> bool:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    if year is not None and not (1900 <= year <= 2100):
        return False
    if month == 2 and day == 29 and year is None:
        return True
    try:
        if month == 2 and day == 29:
            date(year, 2, 29)  # type: ignore[arg-type]
            return True
        date(2000, month, day)
        return True
    except (TypeError, ValueError):
        return False


def birthday_in_year(month: int, day: int, year: int) -> date:
    if month == 2 and day == 29 and not is_leap(year):
        return date(year, 2, 28)
    return date(year, month, day)


def next_occasion(today: date, month: int, day: int) -> date:
    this_year = birthday_in_year(month, day, today.year)
    if this_year >= today:
        return this_year
    return birthday_in_year(month, day, today.year + 1)


def raw_age(occasion: date, birth_year: int | None) -> int | None:
    if birth_year is None:
        return None
    return occasion.year - birth_year


def age_for_message(occasion: date, birth_year: int | None, include_age: bool) -> int | None:
    if not include_age:
        return None
    age = raw_age(occasion, birth_year)
    if age is None or age < 0 or age > 120:
        return None
    return age


def age_looks_wrong(occasion: date, birth_year: int | None) -> bool:
    age = raw_age(occasion, birth_year)
    return age is not None and (age < 0 or age > 120)


def local_now(moment: datetime, timezone_name: str) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("UTC"))
    return moment.astimezone(ZoneInfo(timezone_name))


def parse_hhmm(value: str) -> time:
    hour, minute = value.split(":")
    parsed = time(int(hour), int(minute))
    if f"{parsed.hour:02d}:{parsed.minute:02d}" != f"{int(hour):02d}:{int(minute):02d}":
        raise ValueError(value)
    return parsed


def _minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def within_send_window(moment: datetime, timezone_name: str, reminder_time: str, catchup_until: str) -> str:
    """Return 'wait', 'send', or 'miss'. The catch-up minute is still a send minute."""
    local = local_now(moment, timezone_name)
    current = local.hour * 60 + local.minute
    if current < _minutes(parse_hhmm(reminder_time)):
        return "wait"
    if current > _minutes(parse_hhmm(catchup_until)):
        return "miss"
    return "send"
