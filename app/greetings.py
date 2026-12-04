from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.texts import format_day_month, horizon_header

log = logging.getLogger("birthday.greetings")
API_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = "gpt-6-luna"

GREETING_SYSTEM = (
    "Ты пишешь короткое поздравление с днём рождения для семейного чата. "
    "Язык — русский. Два или три предложения, тепло и просто, без пафоса. "
    "Можно одну лёгкую шутку. Без markdown, списков, хештегов и эмодзи. "
    "Не выдумывай факты: используй только имя, родство, дату и возраст, если они даны. "
    "Не упоминай, что текст написала модель."
)
ASIDE_SYSTEM = (
    "Ты добавляешь одно забавное предложение к семейному напоминанию о днях рождения. "
    "Ровно одно предложение на русском, доброе, без насмешки над человеком. "
    "Без markdown и эмодзи. Не повторяй весь список и не выдумывай биографию."
)


class GreetingError(Exception):
    """The model did not return a usable greeting. The message is a short code, never the key."""


@dataclass(frozen=True)
class GreetingSubject:
    name: str
    relation: str | None
    day: int
    month: int
    age: int | None
    days_until: int


class Greeter(Protocol):
    async def greeting(self, person: GreetingSubject) -> str: ...

    async def aside(self, people: list[GreetingSubject]) -> str: ...


def greeting_request(person: GreetingSubject) -> str:
    lines = [
        f"Имя: {person.name}",
        f"Дата: {format_day_month(person.day, person.month)}",
        f"Когда: {horizon_header(person.days_until).lower()}",
    ]
    if person.relation:
        lines.append(f"Кем приходится: {person.relation}")
    if person.age is not None:
        lines.append(f"Исполняется лет: {person.age}")
    return "\n".join(lines)


def aside_request(people: list[GreetingSubject]) -> str:
    lines = ["Напоминание про этих людей:"]
    for person in people:
        bits = [person.name, horizon_header(person.days_until).lower()]
        if person.relation:
            bits.append(person.relation)
        if person.age is not None:
            bits.append(f"{person.age} лет")
        lines.append("— " + ", ".join(bits))
    return "\n".join(lines)


def first_sentence(text: str, limit: int = 240) -> str:
    cleaned = " ".join(text.replace("\n", " ").split()).strip().strip('"').strip()
    if cleaned.startswith("«"):
        cleaned = cleaned[1:].strip()
    if cleaned.endswith("»"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        return ""
    end = len(cleaned)
    for index, char in enumerate(cleaned):
        if char in ".!?" and index > 0:
            end = index + 1
            break
    sentence = cleaned[:end].strip()
    if len(sentence) > limit:
        sentence = sentence[:limit].rstrip()
    return sentence


def clean_greeting(text: str, limit: int = 900) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if "\n" in cleaned:
            cleaned = cleaned.split("\n", 1)[1]
        cleaned = cleaned.strip("`").strip()
    cleaned = cleaned.strip().strip('"').strip()
    if cleaned.startswith("«") and cleaned.endswith("»"):
        cleaned = cleaned[1:-1].strip()
    cleaned = "\n".join(line.rstrip() for line in cleaned.splitlines()).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def completion_text(payload: dict) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise GreetingError("parse")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise GreetingError("parse")
    content = message.get("content")
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "".join(parts)
    raise GreetingError("parse")


class OpenAIGreeter:
    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 15,
    ) -> None:
        self.api_key = api_key
        self.model = model.strip() or DEFAULT_MODEL
        self._client = client
        self._timeout = timeout

    async def greeting(self, person: GreetingSubject) -> str:
        text = clean_greeting(await self._complete(GREETING_SYSTEM, greeting_request(person), 300))
        if not text:
            raise GreetingError("empty")
        return text

    async def aside(self, people: list[GreetingSubject]) -> str:
        if not people:
            return ""
        return first_sentence(await self._complete(ASIDE_SYSTEM, aside_request(people), 120))

    async def _complete(self, system: str, user: str, max_tokens: int) -> str:
        payload = {
            "model": self.model,
            "reasoning_effort": "none",
            "max_completion_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            if self._client is not None:
                response = await self._client.post(API_URL, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    response = await client.post(API_URL, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            log.error("openai greeting failed: %s", type(exc).__name__)
            raise GreetingError("transport") from exc
        if response.status_code >= 400:
            log.error("openai greeting failed status=%s", response.status_code)
            raise GreetingError("status")
        try:
            return completion_text(response.json())
        except GreetingError:
            raise
        except Exception as exc:
            log.error("openai greeting failed: %s", type(exc).__name__)
            raise GreetingError("parse") from exc


def make_greeter(api_key: str, model: str = DEFAULT_MODEL) -> OpenAIGreeter | None:
    key = api_key.strip()
    if not key:
        return None
    return OpenAIGreeter(key, model.strip() or DEFAULT_MODEL)


async def attach_aside(body: str, greeter: Greeter | None, people: list[GreetingSubject]) -> str:
    if greeter is None or not people:
        return body
    try:
        sentence = first_sentence(await greeter.aside(people))
    except Exception as exc:
        log.error("reminder aside failed: %s", type(exc).__name__)
        return body
    if not sentence:
        return body
    return f"{body}\n\n{sentence}"
