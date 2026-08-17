"""FastAPI-приложение MirrollaAI.

Эндпоинт `/api/chat` совместим с `@ai-sdk/react` useChat и стримит ответ
в протоколе AI SDK UI Message Stream. Модель — OpenAI, с поддержкой
вызова инструментов (function calling).
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from openai import AsyncOpenAI

from balances import balance_refresh_loop
from config import (
    ENABLE_BALANCE_SNAPSHOT,
    ENABLE_SALES_SNAPSHOT,
    MODEL,
    openai_api_key,
    openai_base_url,
)
from db import close_mongo, connect_mongo, get_mongo_client
from sales_snapshot import sales_refresh_loop
from stream import stream_chat
from tools import openai_tool_schemas


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await connect_mongo()
    # Фоновые снэпшоты можно отключить (read-only экземпляр) через ENV-флаги.
    tasks: list[asyncio.Task] = []
    if ENABLE_BALANCE_SNAPSHOT:
        # Снэпшот остатков из 1С раз в час.
        tasks.append(asyncio.create_task(balance_refresh_loop()))
    if ENABLE_SALES_SNAPSHOT:
        # Дневной снэпшот продаж из 1С раз в сутки
        # (первый прогон наполняет историю за 180 дней).
        tasks.append(asyncio.create_task(sales_refresh_loop()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await close_mongo()


app = FastAPI(title="MirrollaAI Backend", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


def get_client() -> AsyncOpenAI:
    api_key = openai_api_key()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY не задан. Укажите его в .env в корне репозитория")
    base_url = openai_base_url()  # опционально: совместимые провайдеры
    return AsyncOpenAI(api_key=api_key, base_url=base_url) if base_url else AsyncOpenAI(
        api_key=api_key
    )


@app.get("/api/health")
async def health() -> dict[str, object]:
    mongo_ok = False
    try:
        await get_mongo_client().admin.command("ping")
        mongo_ok = True
    except Exception:  # noqa: BLE001
        pass
    return {
        "status": "ok",
        "model": MODEL,
        "tools": [t["function"]["name"] for t in openai_tool_schemas()],
        "openai_key_configured": bool(openai_api_key()),
        "mongo": mongo_ok,
    }


@app.post("/api/chat")
async def chat(request: Request):
    body = await request.json()
    messages = body.get("messages", [])

    try:
        client = get_client()
    except RuntimeError as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})

    generator = stream_chat(client, MODEL, messages)

    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "x-vercel-ai-ui-message-stream": "v1",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
