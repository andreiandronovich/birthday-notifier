from __future__ import annotations

from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def parse_id_list(value: object) -> list[int]:
    if value is None:
        return []
    if isinstance(value, list):
        return [int(item) for item in value]
    if isinstance(value, int):
        return [value]
    text = str(value).strip()
    if not text:
        return []
    return [int(part.strip()) for part in text.split(",") if part.strip()]


def normalize_database_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    if url.startswith("sqlite://") and not url.startswith("sqlite+aiosqlite://"):
        return "sqlite+aiosqlite://" + url[len("sqlite://") :]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bot_token: str = Field(default="", alias="BOT_TOKEN")
    session_secret: str = Field(default="", alias="SESSION_SECRET")
    database_url: str = Field(default="", alias="DATABASE_URL")
    app_base_url: str = Field(default="http://127.0.0.1:8741", alias="APP_BASE_URL")
    port: int = Field(default=8741, alias="PORT")
    allowed_telegram_user_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list, alias="ALLOWED_TELEGRAM_USER_IDS"
    )
    admin_telegram_user_ids: Annotated[list[int], NoDecode] = Field(
        default_factory=list, alias="ADMIN_TELEGRAM_USER_IDS"
    )
    allowed_chat_ids: Annotated[list[int], NoDecode] = Field(default_factory=list, alias="ALLOWED_CHAT_IDS")
    default_timezone: str = Field(default="Europe/Minsk", alias="DEFAULT_TIMEZONE")
    default_reminder_time: str = Field(default="09:00", alias="DEFAULT_REMINDER_TIME")
    default_catchup_until: str = Field(default="21:00", alias="DEFAULT_CATCHUP_UNTIL")
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    openai_model: str = Field(default="gpt-6-luna", alias="OPENAI_MODEL")
    auto_create_schema: bool = False

    @field_validator(
        "allowed_telegram_user_ids",
        "admin_telegram_user_ids",
        "allowed_chat_ids",
        mode="before",
    )
    @classmethod
    def _parse_ids(cls, value: object) -> list[int]:
        return parse_id_list(value)

    @field_validator("database_url")
    @classmethod
    def _normalize_db(cls, value: str) -> str:
        return normalize_database_url(value.strip())

    @field_validator("openai_api_key", "openai_model")
    @classmethod
    def _strip_openai(cls, value: str) -> str:
        return value.strip()

    @field_validator("openai_model")
    @classmethod
    def _default_model(cls, value: str) -> str:
        return value or "gpt-6-luna"

    @property
    def cookie_secure(self) -> bool:
        return self.app_base_url.lower().startswith("https://")


def secret_gaps(settings: Settings) -> list[str]:
    missing: list[str] = []
    if not settings.bot_token.strip():
        missing.append("BOT_TOKEN")
    if not settings.session_secret.strip():
        missing.append("SESSION_SECRET")
    if not settings.database_url.strip():
        missing.append("DATABASE_URL")
    return missing
