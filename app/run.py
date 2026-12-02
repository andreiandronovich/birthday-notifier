from __future__ import annotations

import os

import uvicorn
from alembic import command
from alembic.config import Config

from app.config import Settings


def main() -> None:
    settings = Settings()
    if settings.database_url:
        os.environ["DATABASE_URL"] = settings.database_url
        command.upgrade(Config("alembic.ini"), "head")
    uvicorn.run("app.main:app", host="0.0.0.0", port=settings.port)


if __name__ == "__main__":
    main()
