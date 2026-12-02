from __future__ import annotations

from datetime import date, datetime, timezone

from app.calendar import birthday_in_year, local_now, next_occasion, valid_birth, within_send_window
from app.texts import DigestLine, format_digest, plural_days, split_for_telegram

UTC = timezone.utc


def test_minsk_date_crosses_midnight_utc() -> None:
    assert local_now(datetime(2026, 3, 13, 23, 30, tzinfo=UTC), "Europe/Minsk").date() == date(2026, 3, 14)
    assert local_now(datetime(2026, 3, 13, 20, 30, tzinfo=UTC), "Europe/Minsk").date() == date(2026, 3, 13)


def test_leap_day_rules() -> None:
    assert birthday_in_year(2, 29, 2026) == date(2026, 2, 28)
    assert birthday_in_year(2, 29, 2028) == date(2028, 2, 29)
    assert next_occasion(date(2026, 2, 28), 2, 29) == date(2026, 2, 28)
    assert valid_birth(29, 2, 2000)
    assert valid_birth(29, 2, None)
    assert not valid_birth(29, 2, 1900)
    assert not valid_birth(31, 4, 1991)


def test_send_window_includes_catchup_minute() -> None:
    morning = datetime(2026, 3, 14, 5, 0, tzinfo=UTC)
    send = datetime(2026, 3, 14, 7, 0, tzinfo=UTC)
    last_minute = datetime(2026, 3, 14, 18, 0, tzinfo=UTC)
    after = datetime(2026, 3, 14, 18, 1, tzinfo=UTC)
    assert within_send_window(morning, "Europe/Minsk", "09:00", "21:00") == "wait"
    assert within_send_window(send, "Europe/Minsk", "09:00", "21:00") == "send"
    assert within_send_window(last_minute, "Europe/Minsk", "09:00", "21:00") == "send"
    assert within_send_window(after, "Europe/Minsk", "09:00", "21:00") == "miss"


def test_digest_matches_the_family_layout() -> None:
    text = format_digest(
        [
            DigestLine("Вера Примерная", "тётя", 7, 26),
            DigestLine("Борис Тестов", "дядя", 1, None),
            DigestLine("Анна Образцова", "сестра", 0, 34),
        ]
    )
    assert text == (
        "Дни рождения\n"
        "\n"
        "Сегодня\n"
        "• Анна Образцова, сестра. Исполняется 34.\n"
        "\n"
        "Завтра\n"
        "• Борис Тестов, дядя.\n"
        "\n"
        "Через 7 дней\n"
        "• Вера Примерная, тётя. Исполняется 26."
    )


def test_plural_days() -> None:
    assert plural_days(1) == "день"
    assert plural_days(2) == "дня"
    assert plural_days(5) == "дней"
    assert plural_days(21) == "день"


def test_long_digest_is_split_without_dropping_names() -> None:
    lines = [DigestLine("Анна Образцова", "сестра", 0, None) for _ in range(40)]
    parts = split_for_telegram(format_digest(lines), limit=120)
    joined = "".join(parts)
    assert len(parts) > 1
    assert all(len(part) <= 120 for part in parts)
    assert joined.count("Анна Образцова") == 40
