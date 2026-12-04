from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from aiogram import Bot
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.admin.routes import router as admin_router
from app.bot import TelegramSender, build_dispatcher, poll_forever
from app.clock import utcnow
from app.config import Settings
from app.db import create_schema, make_engine, make_sessionmaker, transaction
from app.delivery import MemorySender
from app.greetings import make_greeter
from app.reminders import run_reminder_tick
from app.store import list_gaps, seed

log = logging.getLogger("birthday")
STATIC_DIR = Path(__file__).parent / "admin" / "static"


def create_app(settings: Settings | None = None, *, start_background: bool = True) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = asyncio.Event()
        tasks: list[asyncio.Task] = []
        app.state.settings = settings
        app.state.sender = MemorySender()
        app.state.sessionmaker = None
        app.state.engine = None
        if settings.database_url:
            engine = make_engine(settings.database_url)
            app.state.engine = engine
            app.state.sessionmaker = make_sessionmaker(engine)
            if settings.auto_create_schema:
                await create_schema(engine)
            async with transaction(app.state.sessionmaker) as session:
                await seed(session, settings, utcnow())
                gaps = await list_gaps(session, settings)
            if gaps:
                log.warning("misconfigured missing=%s", ",".join(gaps))
            elif start_background:
                bot = Bot(settings.bot_token)
                app.state.bot = bot
                app.state.sender = TelegramSender(bot)
                dispatcher = build_dispatcher(app.state.sessionmaker, settings)
                tasks.append(asyncio.create_task(poll_forever(bot, dispatcher, stop)))
                tasks.append(asyncio.create_task(_remind(app, stop)))
        else:
            log.warning("misconfigured missing=DATABASE_URL")
        yield
        stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        bot = getattr(app.state, "bot", None)
        if bot is not None:
            await bot.session.close()
        if app.state.engine is not None:
            await app.state.engine.dispose()

    app = FastAPI(title="Birthday Notifier", lifespan=lifespan)
    app.state.settings = settings
    app.state.greeter = make_greeter(settings.openai_api_key, settings.openai_model)
    app.state.start_background = start_background

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/health")
    async def health():
        if app.state.sessionmaker is None:
            log.warning("misconfigured missing=DATABASE_URL")
            return JSONResponse({"status": "misconfigured"}, status_code=503)
        try:
            async with app.state.sessionmaker() as session:
                gaps = await list_gaps(session, settings)
        except Exception as exc:
            log.error("health failed: %s", type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        if gaps:
            log.warning("misconfigured missing=%s", ",".join(gaps))
            return JSONResponse({"status": "misconfigured"}, status_code=503)
        return JSONResponse({"status": "ok"})

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(admin_router)
    return app


async def _remind(app: FastAPI, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            async with transaction(app.state.sessionmaker) as session:
                await run_reminder_tick(
                    session,
                    now=utcnow(),
                    sender=app.state.sender,
                    greeter=app.state.greeter,
                )
        except Exception as exc:
            log.error("reminder tick failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
            return
        except TimeoutError:
            continue


app = create_app()
