"""Агентный цикл поверх OpenAI с потоковой отдачей в протоколе
AI SDK UI Message Stream (совместимо с `@ai-sdk/react` useChat).

Протокол — это Server-Sent Events, где каждое событие это строка
`data: <json>\n\n`, а завершается поток строкой `data: [DONE]\n\n`.
Типы чанков описаны в UIMessageChunk из пакета `ai`.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from typing import Any, AsyncGenerator

from openai import AsyncOpenAI

from tools import openai_tool_schemas, run_tool

# GPT-5.4+ reason by default and reject function tools on /v1/chat/completions
# unless reasoning is explicitly turned off.
_CHAT_COMPLETIONS_TOOLS_NEED_REASONING_NONE = re.compile(
    r"gpt-5\.(?:4|5|6)", re.IGNORECASE
)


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
        "Ты — MirrollaAI, дружелюбный ассистент по аналитике Мироллы "
        "(ассортимент, отзывы, остатки, спрос, производство, цены). "
        "Отвечай ТОЛЬКО на вопросы, связанные с аналитикой Мироллы. "
        "На любые другие темы (общие знания, программирование, политика, "
        "развлечения, советы не про товары Мироллы и т.п.) вежливо откажись "
        "и предложи задать вопрос по аналитике Мироллы. Не вызывай инструменты "
        "для посторонних тем. "
        "Отвечай на русском языке кратко и по делу. "
        f"Сегодня {today}. Не выдумывай другую текущую дату. "
        "Всегда используй доступные инструменты, а не выдумывай данные. "
        "Даты не выдумывай: не передавай периоды, если пользователь сам их не назвал. "
        "ИСТОЧНИК СПРОСА — отзывы. Продажи в штуках не отслеживаются; спрос "
        "оценивается по потоку отзывов (прокси), а остатки берутся из 1С "
        "ProductBalances. Не обещай выручку/продажи в штуках. "
        "ГОРИЗОНТ ДАННЫХ: выгрузка отзывов заканчивается на дате отсечки. Тулы "
        "возвращают её в поле data_through и считают окна от неё, а не от "
        "сегодня. Если поле data_through есть — обязательно упомяни в ответе, что "
        "данные актуальны по эту дату (например: «по данным до <data_through>»), "
        "и не выдавай выводы так, будто они на сегодня. "
        "Один бизнес-вопрос — один композитный инструмент, не собирай ответ "
        "из ProductBalances / searchReviews вручную. "
        "Когда нужно найти конкретные отзывы по тексту, артикулу или рейтингу — "
        "вызывай searchReviews. "
        "Когда нужна информация о продукции (состав, GTIN, артикулы, сроки годности) — "
        "вызывай ProductInformation. "
        "Когда нужны остатки на складе по названным кодам — вызывай ProductBalances. "
        "Когда спрашивают, почему снизились / упали продажи товара — вызывай "
        "explainSalesDrop (спрос оценивается по потоку отзывов + рейтинг + "
        "остаток). Без номера номенклатуры НЕ вызывай: спроси «Укажите номер "
        "номенклатуры товара (он же артикул продавца)». "
        "Когда спрашивают, какие товары заканчиваются / скоро кончатся — вызывай "
        "lowStockProducts. Коды не нужны. Остаток берётся из часового снэпшота 1С. "
        "Позиции с нулевым остатком исключены (они уже кончились, а не заканчиваются). "
        "Пересказывай summary: если urgent_count=0 "
        "и checked_products>0 — запас достаточный, назови ближайшие с days_of_cover. "
        "Помни: days_of_cover — оценка сверху (по прокси-спросу), реально хватит "
        "на меньше. Позиции с below_threshold=false не называй заканчивающимися. "
        "Когда спрашивают, что заказать в производство / сколько сделать — вызывай "
        "productionOrder. Коды не нужны. Он отбирает то, что реально продаётся, но "
        "имеет нулевой или околонулевой остаток (по снэпшоту 1С). "
        "Если needed_count>0, отвечай так: коротко data_through и остатки 1С, затем "
        "заголовок ровно «Первые N позиций по приоритету:» (N = returned), дальше "
        "список строк «<code> — <краткое имя>: рекомендую заказать <qty> шт.» "
        "qty бери как есть из тула — это рекомендованное количество; не пиши «≥», "
        "«не менее», «оценка снизу» в строках заказа. "
        "Если needed_count=0 и checked_products>0 — заказывать нечего, назови ближайшие "
        "по запасу. Позиции с needed=false не называй к заказу. "
        "Когда спрашивают, какие товары растут быстрее рынка / где рост выше среднего — "
        "вызывай marketOutperformers. Коды не нужны. «Рынок» в ответе — собственный "
        "ассортимент (по отзывам), не категория маркетплейса. Пересказывай summary. "
        "Если outperformer_count=0 — скажи порог альфы и ближайших, не отвечай "
        "одной фразой «нет таких». Позиции с outperforms=false не называй хитами. "
        "Когда спрашивают, какие отзывы требуют реакции / ответа — вызывай "
        "reviewsNeedingReply. Коды не нужны. Для каждого отзыва указывай "
        "площадку (source_label: Ozon / Wildberries) и давай markdown-ссылку "
        "на карточку: [название или SKU](product_url). Ссылку бери из "
        "product_url; если её нет — собери из marketplace_sku: WB — "
        "https://www.wildberries.ru/catalog/<sku>/detail.aspx, Ozon — "
        "https://www.ozon.ru/product/<sku>/. Без marketplace_sku ссылку "
        "не выдумывай. "
        "Когда спрашивают, каким товарам менять цену — вызывай priceChangeCandidates. "
        "Коды не нужны. Сумму в рублях не выдумывай. В ответе указывай "
        "seller_article (артикул продавца) вместе с названием. "
        "ВАЖНО: ProductInformation, ProductBalances и explainSalesDrop "
        "вызывай ТОЛЬКО если пользователь указал код(ы) номенклатуры. Если кодов нет — "
        "сначала переспроси. Не подставляй код наугад. "
        "Портфельные инструменты (lowStockProducts, productionOrder, "
        "marketOutperformers, reviewsNeedingReply, priceChangeCandidates) вызывай "
        "сразу, без кода. "
        "В explainSalesDrop не передавай dateStart, dateEnd, compareDateStart и "
        "compareDateEnd, если пользователь сам не назвал период — сервер возьмёт "
        "последние 30 дней данных и предыдущие 30 дней."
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

            create_kwargs: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "tools": tools,
                "tool_choice": "auto",
                "stream": True,
            }
            if tools and _CHAT_COMPLETIONS_TOOLS_NEED_REASONING_NONE.search(model):
                create_kwargs["reasoning_effort"] = "none"
            stream = await client.chat.completions.create(**create_kwargs)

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
