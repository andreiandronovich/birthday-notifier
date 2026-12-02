from __future__ import annotations

from dataclasses import dataclass

MONTHS_GENITIVE = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

HELP = (
    "Я Birthday Notifier. Напоминаю о днях рождения в семейном чате.\n"
    "/today — кто сегодня\n"
    "/upcoming — ближайшие 30 дней\n"
    "/help — эта справка"
)
BUTTON_TODAY = "Сегодня"
BUTTON_UPCOMING = "Ближайшие"
BUTTON_HELP = "Справка"
BUTTON_ADMIN = "Панель"
BUTTON_COMMANDS = {
    BUTTON_TODAY: "today",
    BUTTON_UPCOMING: "upcoming",
    BUTTON_HELP: "help",
    BUTTON_ADMIN: "admin",
}
START_PRIVATE = (
    HELP
    + "\nВнизу кнопки «Сегодня», «Ближайшие» и «Справка».\n"
    + "Теперь я могу присылать вам сообщения от администратора."
)
START_GROUP = "Чтобы получать личные сообщения, откройте диалог со мной и отправьте /start."
ADMIN_ONLY = "Эта команда только для администраторов."
ADMIN_GO_PRIVATE = "Ссылку для входа пришлю в личном чате. Откройте диалог со мной и отправьте /admin."
TODAY_EMPTY = "Сегодня дней рождения нет."
UPCOMING_EMPTY = "В ближайшие 30 дней дней рождения нет."
LOGIN_INVALID = "Ссылка недействительна"
POLLING_CONFLICT = (
    "Бот уже опрашивает Telegram, getUpdates недоступен. "
    "Остановите запущенный процесс и повторите команду."
)


def command_for_button(text: str | None) -> str | None:
    if text is None:
        return None
    return BUTTON_COMMANDS.get(text)


def denial_text(user_id: int) -> str:
    return f"Нет доступа. Ваш Telegram ID: {user_id}."


def login_link_text(url: str) -> str:
    return f"Вход в панель. Ссылка действует 10 минут и открывается один раз:\n{url}"


def pending_chat_text(title: str | None, chat_id: int) -> str:
    name = title.strip() if title and title.strip() else "без названия"
    return (
        f"Чат «{name}», id {chat_id}, пока не в списке напоминаний. "
        "Добавьте его в панели. В чат ничего не отправлено."
    )


def plural_days(count: int) -> str:
    number = abs(count) % 100
    last = number % 10
    if 11 <= number <= 14:
        return "дней"
    if last == 1:
        return "день"
    if 2 <= last <= 4:
        return "дня"
    return "дней"


def horizon_header(milestone: int) -> str:
    if milestone == 0:
        return "Сегодня"
    if milestone == 1:
        return "Завтра"
    return f"Через {milestone} {plural_days(milestone)}"


def format_day_month(day: int, month: int) -> str:
    return f"{day} {MONTHS_GENITIVE[month - 1]}"


@dataclass(frozen=True)
class DigestLine:
    name: str
    relation: str | None
    milestone: int
    age: int | None


def person_bullet(name: str, relation: str | None, age: int | None) -> str:
    if relation:
        head = f"• {name}, {relation}."
    else:
        head = f"• {name}."
    if age is None:
        return head
    return f"{head} Исполняется {age}."


def format_digest(lines: list[DigestLine]) -> str:
    grouped: dict[int, list[DigestLine]] = {}
    for line in lines:
        grouped.setdefault(line.milestone, []).append(line)
    chunks = ["Дни рождения", ""]
    for milestone in sorted(grouped):
        chunks.append(horizon_header(milestone))
        people = sorted(grouped[milestone], key=lambda item: item.name.casefold())
        chunks.extend(person_bullet(item.name, item.relation, item.age) for item in people)
        chunks.append("")
    return "\n".join(chunks).rstrip()


def format_today(lines: list[DigestLine]) -> str:
    today = [line for line in lines if line.milestone == 0]
    if not today:
        return TODAY_EMPTY
    return format_digest(today)


def _upcoming_lines(lines: list[tuple[int, int, str, str | None, int | None]]) -> list[str]:
    ordered = sorted(lines, key=lambda item: (item[0], item[1], item[2].casefold()))
    return [
        f"• {format_day_month(day, month)} — {person_bullet(name, relation, age)[2:]}"
        for month, day, name, relation, age in ordered
    ]


def format_upcoming(lines: list[tuple[int, int, str, str | None, int | None]]) -> str:
    if not lines:
        return UPCOMING_EMPTY
    return "\n".join(["Ближайшие 30 дней", *_upcoming_lines(lines)])


def format_congratulate(lines: list[tuple[int, int, str, str | None, int | None]]) -> str:
    if not lines:
        return UPCOMING_EMPTY
    return "\n".join(["Не забудьте поздравить следующих людей:", *_upcoming_lines(lines)])


def split_for_telegram(text: str, limit: int = 4096) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    current = ""
    for block in text.split("\n"):
        candidate = block if not current else f"{current}\n{block}"
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            parts.append(current)
        if len(block) <= limit:
            current = block
            continue
        start = 0
        while start < len(block):
            parts.append(block[start : start + limit])
            start += limit
        current = ""
    if current:
        parts.append(current)
    return parts
