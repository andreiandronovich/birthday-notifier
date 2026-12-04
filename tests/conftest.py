from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]


def load_json(name: str):
    return json.loads((ROOT / "fixtures" / name).read_text(encoding="utf-8"))


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "bot_token": "test-token",
        "session_secret": "test-session-secret",
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        "app_base_url": "http://127.0.0.1:8741",
        "port": 8741,
        "allowed_telegram_user_ids": [111, 222],
        "admin_telegram_user_ids": [111],
        "allowed_chat_ids": [-100500],
        "default_timezone": "Europe/Minsk",
        "default_reminder_time": "09:00",
        "default_catchup_until": "21:00",
        "openai_api_key": "",
        "auto_create_schema": True,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
async def app(tmp_path):
    application = create_app(make_settings(tmp_path), start_background=False)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
