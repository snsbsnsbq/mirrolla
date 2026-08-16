"""Агентный цикл поверх OpenAI с потоковой отдачей в протоколе
AI SDK UI Message Stream (совместимо с `@ai-sdk/react` useChat).

Протокол — это Server-Sent Events, где каждое событие это строка
`data: <json>\n\n`, а завершается поток строкой `data: [DONE]\n\n`.
Типы чанков описаны в UIMessageChunk из пакета `ai`.
"""

from __future__ import annotations

import json
import uuid
from datetime import date
from typing import Any, AsyncGenerator

from openai import AsyncOpenAI

from tools import openai_tool_schemas, run_tool


def _sse(chunk: dict[str, Any]) -> str:
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def ui_messages_to_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Преобразовать UIMessage[] из фронтенда в формат сообщений OpenAI.

    Восстанавливаем текст, а также вызовы инструментов из истории, чтобы у
    модели был полноценный контекст предыдущих turn'ов.
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        parts = msg.get("parts", []) or []

        if role == "user":
            text = "".join(
                p.get("text", "") for p in parts if p.get("type") == "text"
            )
            out.append({"role": "user", "content": text})
            continue

        if role == "assistant":
            text = "".join(
                p.get("text", "") for p in parts if p.get("type") == "text"
            )
            tool_calls = []
            tool_results: list[dict[str, Any]] = []
            for p in parts:
                ptype = p.get("type", "")
                if ptype.startswith("tool-"):
                    tool_name = ptype[len("tool-") :]
                    call_id = p.get("toolCallId") or _new_id("call")
                    tool_calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": tool_name,
                                "arguments": json.dumps(
                                    p.get("input", {}), ensure_ascii=False
                                ),
                            },
                        }
                    )
                    if "output" in p and p.get("output") is not None:
                        tool_results.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": json.dumps(
                                    p.get("output"), ensure_ascii=False
                                ),
                            }
                        )

            assistant_msg: dict[str, Any] = {"role": "assistant"}
            assistant_msg["content"] = text or None
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            out.append(assistant_msg)
            out.extend(tool_results)
            continue

        # системные / прочие роли — пропускаем текст, если есть
        text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
        if text:
            out.append({"role": role or "user", "content": text})

    return out


def system_prompt() -> str:
    today = date.today().isoformat()
    return (
        "Ты — MirrollaAI, дружелюбный ассистент по аналитике маркетплейсов. "
        "Отвечай на русском языке кратко и по делу. "
        f"Сегодня {today}. Не выдумывай другую текущую дату. "
        "Когда нужно посмотреть продажи и отзывы с маркетплейсов — вызывай searchSales. "
        "Когда нужна информация о продукции (состав, GTIN, артикулы, сроки годности) — "
        "вызывай ProductInformation. "
        "Когда нужны остатки на складе — вызывай ProductBalances. "
        "Когда нужны продажи из учётной системы 1С за период — вызывай ProductSales. "
        "Когда спрашивают, почему снизились / упали продажи товара — вызывай "
        "explainSalesDrop. Не собирай этот ответ из других инструментов. "
        "Всегда используй доступные инструменты, а не выдумывай данные. "
        "ВАЖНО: инструменты 1С (ProductInformation, ProductBalances, ProductSales, "
        "explainSalesDrop) вызывай ТОЛЬКО если пользователь указал код номенклатуры "
        "или несколько кодов номенклатуры. Если код(ы) не указаны — не вызывай эти "
        "инструменты, а сначала переспроси у пользователя код номенклатуры. "
        "Для explainSalesDrop это строго обязательно: без номера номенклатуры "
        "НЕ вызывай инструмент. Спроси: «Укажите номер номенклатуры товара». "
        "Не подставляй код наугад и не ищи его через другие инструменты. "
        "Даты не выдумывай. В explainSalesDrop не передавай dateStart, dateEnd, "
        "compareDateStart и compareDateEnd, если пользователь сам не назвал период — "
        "сервер сам возьмёт последние 30 дней и предыдущие 30 дней."
    )


async def stream_chat(
    client: AsyncOpenAI,
    model: str,
    ui_messages: list[dict[str, Any]],
    max_steps: int = 5,
) -> AsyncGenerator[str, None]:
    """Основной генератор SSE-чанков для одного запроса /api/chat."""

    messages = [{"role": "system", "content": system_prompt()}]
    messages.extend(ui_messages_to_openai(ui_messages))
    tools = openai_tool_schemas()

    yield _sse({"type": "start", "messageId": _new_id("msg")})

    try:
        for _ in range(max_steps):
            yield _sse({"type": "start-step"})

            stream = await client.chat.completions.create(
                model=model,
                messages=messages,
                tools=tools,
                tool_choice="auto",
                stream=True,
            )

            text_id: str | None = None
            text_buffer = ""
            # Накопление частичных tool_call по индексу.
            tool_calls: dict[int, dict[str, Any]] = {}
            finish_reason: str | None = None

            async for event in stream:
                if not event.choices:
                    continue
                choice = event.choices[0]
                delta = choice.delta

                if choice.finish_reason:
                    finish_reason = choice.finish_reason

                # Текстовые дельты
                if getattr(delta, "content", None):
                    if text_id is None:
                        text_id = _new_id("txt")
                        yield _sse({"type": "text-start", "id": text_id})
                    text_buffer += delta.content
                    yield _sse(
                        {"type": "text-delta", "id": text_id, "delta": delta.content}
                    )

                # Дельты вызовов инструментов
                for tc in getattr(delta, "tool_calls", None) or []:
                    idx = tc.index
                    slot = tool_calls.setdefault(
                        idx, {"id": None, "name": "", "arguments": ""}
                    )
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["name"] = tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["arguments"] += tc.function.arguments

            if text_id is not None:
                yield _sse({"type": "text-end", "id": text_id})

            # Нет вызовов инструментов — финальный ответ получен.
            if not tool_calls:
                yield _sse({"type": "finish-step"})
                break

            # Зафиксировать assistant-сообщение с вызовами для следующего turn'а.
            assistant_tool_calls = []
            for idx in sorted(tool_calls):
                slot = tool_calls[idx]
                call_id = slot["id"] or _new_id("call")
                slot["id"] = call_id
                assistant_tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": slot["name"],
                            "arguments": slot["arguments"] or "{}",
                        },
                    }
                )
            messages.append(
                {
                    "role": "assistant",
                    "content": text_buffer or None,
                    "tool_calls": assistant_tool_calls,
                }
            )

            # Выполнить каждый инструмент; результат уходит только модели.
            for idx in sorted(tool_calls):
                slot = tool_calls[idx]
                call_id = slot["id"]
                name = slot["name"]
                try:
                    args = json.loads(slot["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}

                # Инструмент выполняется «за кулисами»: во фронтенд не отдаём
                # ни вход, ни выход — пользователь увидит только финальный ответ.
                result = await run_tool(name, args)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

            yield _sse({"type": "finish-step"})
            # Цикл продолжается: модель получит результаты инструментов.

        yield _sse({"type": "finish"})
    except Exception as exc:  # noqa: BLE001
        yield _sse({"type": "error", "errorText": str(exc)})

    yield "data: [DONE]\n\n"
