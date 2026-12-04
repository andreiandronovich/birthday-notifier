from __future__ import annotations

import json

import httpx
import pytest

from app.greetings import (
    GreetingError,
    GreetingSubject,
    OpenAIGreeter,
    attach_aside,
    clean_greeting,
    completion_text,
    first_sentence,
    greeting_request,
    make_greeter,
)


ANNA = GreetingSubject("Анна Образцова", "сестра", 14, 3, 34, 0)


def test_greeting_request_lists_only_public_facts() -> None:
    text = greeting_request(ANNA)
    assert text == "\n".join(
        [
            "Имя: Анна Образцова",
            "Дата: 14 марта",
            "Когда: сегодня",
            "Кем приходится: сестра",
            "Исполняется лет: 34",
        ]
    )
    assert "замет" not in text.casefold()


def test_greeting_request_skips_missing_relation_and_age() -> None:
    text = greeting_request(GreetingSubject("Борис", None, 1, 6, None, 7))
    assert "Кем приходится" not in text
    assert "Исполняется" not in text
    assert "через 7 дней" in text


def test_first_sentence_keeps_one_line() -> None:
    assert first_sentence("Пусть торт будет больше. И свечей тоже.") == "Пусть торт будет больше."
    assert first_sentence("«Ура!»") == "Ура!"


def test_clean_greeting_strips_fences() -> None:
    assert clean_greeting("```\nС днём рождения!\n```") == "С днём рождения!"


def test_completion_text_reads_a_parts_list() -> None:
    payload = {"choices": [{"message": {"content": [{"type": "text", "text": "Привет"}]}}]}
    assert completion_text(payload) == "Привет"


def test_make_greeter_needs_a_key() -> None:
    assert make_greeter("  ") is None
    greeter = make_greeter("secret", "  ")
    assert greeter is not None
    assert greeter.model == "gpt-6-luna"


async def test_openai_greeter_posts_the_cheap_model() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "С днём рождения, Анна!"}}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        greeter = OpenAIGreeter("secret-key", client=client)
        text = await greeter.greeting(ANNA)
    assert text == "С днём рождения, Анна!"
    assert seen["auth"] == "Bearer secret-key"
    assert seen["body"]["model"] == "gpt-6-luna"
    assert seen["body"]["reasoning_effort"] == "none"
    assert seen["body"]["messages"][1]["content"] == greeting_request(ANNA)
    assert "secret-key" not in json.dumps(seen["body"])


async def test_openai_error_does_not_echo_the_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "bad key secret-key"}})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        greeter = OpenAIGreeter("secret-key", client=client)
        with pytest.raises(GreetingError) as caught:
            await greeter.greeting(ANNA)
    assert "secret-key" not in str(caught.value)


class _Aside:
    def __init__(self, result: str | Exception) -> None:
        self.result = result

    async def greeting(self, person: GreetingSubject) -> str:
        return "не используется"

    async def aside(self, people: list[GreetingSubject]) -> str:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


async def test_attach_aside_appends_one_sentence() -> None:
    body = await attach_aside("Дни рождения", _Aside("Пусть торт будет больше. И всё."), [ANNA])
    assert body == "Дни рождения\n\nПусть торт будет больше."


async def test_attach_aside_keeps_the_reminder_when_the_model_fails() -> None:
    body = await attach_aside("Дни рождения", _Aside(RuntimeError("down")), [ANNA])
    assert body == "Дни рождения"
