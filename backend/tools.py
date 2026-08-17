"""AI-инструменты (tools), которые LLM может вызывать.

Каждый инструмент описывается JSON-схемой для OpenAI function calling и
имеет Python-реализацию. Реестр `TOOLS` связывает имя инструмента с его
описанием и обработчиком.

Источник СПРОСА — реальные продажи в штуках из 1С: дневной снэпшот
`ProductSales` (см. `sales_snapshot.py`, коллекция `product_sales`). Спрос
считается как продажи/день по коду номенклатуры за окно. Остатки — из часового
снэпшота `ProductBalances` (см. `balances.py`). Коллекция отзывов `sales`
(Ozon/Wildberries) используется только для качественных сигналов: рейтинг,
негатив, жалобы на цену и очередь ответов. Все три источника связаны по
одному ключу: `code` = `seller_article` = код номенклатуры 1С.

ВАЖНО про горизонт данных: снэпшот продаж имеет дату отсечки (последний день с
продажами). Портфельные тулы привязывают окна к этой дате, а не к «сегодня»,
и возвращают её в поле `data_through`.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from balances import get_balance_snapshot_or_refresh
from db import (
    sales_collection,
    serialize_doc,
)
from onec import OneCError, call_function
from sales_snapshot import (
    NO_SALES_NOTE,
    get_code_sales,
    get_sales_demand_by_code,
    latest_sales_date,
)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


# --- Общие хелперы --------------------------------------------------------


def _escape_regex(value: str) -> str:
    return re.escape(value)


def _normalize_codes(value: Any) -> list[str]:
    """Привести параметр `codes` к списку строковых кодов номенклатуры."""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    return [str(item).strip() for item in items if str(item).strip()]


_DATE_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_1C = re.compile(r"^\d{8}$")


def _parse_date(value: str) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if _DATE_ISO.fullmatch(raw):
            return datetime.strptime(raw, "%Y-%m-%d").date()
        if _DATE_1C.fullmatch(raw):
            return datetime.strptime(raw, "%Y%m%d").date()
    except ValueError:
        return None
    return None


def _to_onec_date(value: date | str) -> str:
    """Дата для веб-сервиса 1С: ГГГГММДД."""
    parsed = value if isinstance(value, date) else _parse_date(str(value))
    if parsed is None:
        raise ValueError(f"Некорректная дата: {value!r}")
    return parsed.strftime("%Y%m%d")


def _to_float(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _arg_int(
    args: dict[str, Any], name: str, default: int, lo: int, hi: int
) -> int:
    raw = args.get(name)
    try:
        value = int(default if raw is None or raw == "" else raw)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _arg_float(
    args: dict[str, Any],
    name: str,
    default: float,
    lo: float,
    hi: float | None = None,
) -> float:
    raw = args.get(name)
    try:
        value = float(default if raw is None or raw == "" else raw)
    except (TypeError, ValueError):
        value = default
    value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def _utc_midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)


def _period_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    start_dt = _utc_midnight(start)
    end_dt = _utc_midnight(end + timedelta(days=1))
    return start_dt, end_dt


def _windows(
    anchor: date, window_days: int
) -> tuple[datetime, datetime, datetime, datetime]:
    """Два смежных окна по window_days дней, оканчивающихся датой отсечки."""
    now_start = _utc_midnight(anchor - timedelta(days=window_days - 1))
    now_end = _utc_midnight(anchor + timedelta(days=1))
    prev_start = _utc_midnight(anchor - timedelta(days=2 * window_days - 1))
    prev_end = now_start
    return now_start, now_end, prev_start, prev_end


def _growth_pct(now: float, prev: float) -> float | None:
    """Сырой процент роста. None, если в прошлом окне не было базы."""
    if prev <= 0:
        return None
    return round((now - prev) / prev * 100, 1)


def _trend_evidence(now: float, prev: float) -> str:
    """Было → стало: абсолютный прирост и процент, чтобы 2000→2500 не проигрывало 1→32."""
    delta = now - prev
    if prev <= 0:
        return f"продажи 0 → {now:g} шт ({delta:+g}, новая позиция)"
    pct = (now - prev) / prev * 100
    return f"продажи {prev:g} → {now:g} шт ({delta:+g}, {pct:+.0f}%)"


def _clip_text(value: Any, limit: int = 240) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


_NO_REVIEWS_NOTE = (
    "В коллекции sales нет отзывов за окно. Загрузите выгрузку маркетплейсов: "
    "python seed_bd/seed.py"
)
_SOURCE_LABELS = {
    "ozon": "Ozon",
    "wildberries": "Wildberries",
}


def _source_label(source: Any) -> str | None:
    raw = str(source or "").strip()
    if not raw:
        return None
    return _SOURCE_LABELS.get(raw.lower(), raw)


def _marketplace_product_url(source: Any, sku: Any) -> str | None:
    """Публичная карточка товара по SKU площадки."""
    sku_s = str(sku or "").strip()
    if not sku_s:
        return None
    src = str(source or "").strip().lower()
    if src == "wildberries":
        return f"https://www.wildberries.ru/catalog/{sku_s}/detail.aspx"
    if src == "ozon":
        return f"https://www.ozon.ru/product/{sku_s}/"
    return None
_PRICE_RE = (
    r"дорог|дешевл|цен[аыуе]|акци|скидк|переплат|"
    r"за так(ую|ие) (цену|деньги)|не стоит"
)


# --- Дата отсечки данных --------------------------------------------------


async def _latest_review_date() -> date | None:
    """Последняя дата публикации отзыва — горизонт (отсечка) данных."""
    try:
        doc = await sales_collection().find_one(
            {"published_at": {"$type": "date"}},
            sort=[("published_at", -1)],
            projection={"published_at": 1},
        )
    except Exception:  # noqa: BLE001
        return None
    published = (doc or {}).get("published_at")
    if isinstance(published, datetime):
        return published.date()
    return None


# --- Спрос по отзывам -----------------------------------------------------


async def _review_demand_by_code(
    start: datetime, end_exclusive: datetime
) -> dict[str, dict[str, Any]]:
    """Спрос-прокси по коду (=seller_article) за окно: число отзывов, рейтинг.

    Возвращает по каждому коду: count (отзывов), name, rated, avg_rating,
    low (число оценок 1–2), low_share.
    """
    pipeline: list[dict[str, Any]] = [
        {
            "$match": {
                "published_at": {"$gte": start, "$lt": end_exclusive},
                "seller_article": {"$type": "string"},
            }
        },
        {
            "$group": {
                "_id": "$seller_article",
                "count": {"$sum": 1},
                "name": {"$max": "$product_name"},
                "rated": {"$sum": {"$cond": [{"$isNumber": "$rating"}, 1, 0]}},
                "rating_sum": {
                    "$sum": {"$cond": [{"$isNumber": "$rating"}, "$rating", 0]}
                },
                "low": {"$sum": {"$cond": [{"$lte": ["$rating", 2]}, 1, 0]}},
            }
        },
    ]
    out: dict[str, dict[str, Any]] = {}
    try:
        async for doc in sales_collection().aggregate(pipeline):
            code = str(doc.get("_id") or "").strip()
            if not code:
                continue
            count = int(doc.get("count") or 0)
            rated = int(doc.get("rated") or 0)
            low = int(doc.get("low") or 0)
            rating_sum = _to_float(doc.get("rating_sum"))
            out[code] = {
                "count": count,
                "name": doc.get("name"),
                "rated": rated,
                "avg_rating": round(rating_sum / rated, 2) if rated else None,
                "low": low,
                "low_share": round(low / rated, 2) if rated else None,
            }
    except Exception:  # noqa: BLE001
        return {}
    return out


async def _price_complaints_by_code(
    start: datetime, end_exclusive: datetime
) -> dict[str, int]:
    """Число отзывов с жалобами на цену по коду за окно."""
    text_match = {"$regex": _PRICE_RE, "$options": "i"}
    pipeline: list[dict[str, Any]] = [
        {
            "$match": {
                "published_at": {"$gte": start, "$lt": end_exclusive},
                "seller_article": {"$type": "string"},
                "$or": [
                    {"review_text": text_match},
                    {"cons": text_match},
                    {"pros": text_match},
                ],
            }
        },
        {"$group": {"_id": "$seller_article", "count": {"$sum": 1}}},
    ]
    out: dict[str, int] = {}
    try:
        async for doc in sales_collection().aggregate(pipeline):
            code = str(doc.get("_id") or "").strip()
            if code:
                out[code] = int(doc.get("count") or 0)
    except Exception:  # noqa: BLE001
        return {}
    return out


def _review_stats(docs: list[dict[str, Any]]) -> dict[str, Any]:
    ratings = [
        int(doc["rating"])
        for doc in docs
        if isinstance(doc.get("rating"), (int, float))
    ]
    low = sum(1 for rating in ratings if rating <= 2)
    complaints: list[str] = []
    for doc in docs:
        rating = doc.get("rating")
        if not isinstance(rating, (int, float)) or rating > 2:
            continue
        text = (doc.get("cons") or doc.get("review_text") or "").strip()
        if text:
            complaints.append(text[:240])
        if len(complaints) >= 5:
            break
    return {
        "count": len(docs),
        "rated": len(ratings),
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "low_share": round(low / len(ratings), 2) if ratings else None,
        "complaints": complaints,
    }


# --- Интеграция с 1С УНФ (только остатки/справочник, без снэпшотов) -------


def _walk_products(node: Any) -> list[dict[str, Any]]:
    """Разобрать дерево ответа 1С в плоский список узлов."""
    out: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            out.extend(_walk_products(item))
        return out
    if not isinstance(node, dict):
        return out
    out.append(node)
    for key in ("children", "items", "products"):
        if key in node:
            out.extend(_walk_products(node[key]))
    return out


def _find_by_code(rows: Any, code: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for row in _walk_products(rows):
        if str(row.get("code") or "").strip() == code:
            matched.append(row)
    return matched


async def _safe_onec(name: str, payload: Any) -> tuple[Any, str | None]:
    try:
        return await call_function(name, payload), None
    except OneCError as exc:
        return None, str(exc)


_NEED_NOMENCLATURE = (
    "Укажите номер номенклатуры товара (он же артикул продавца)."
)


async def _product_information(args: dict[str, Any]) -> dict[str, Any]:
    """Информация о продукции из 1С (дерево номенклатуры)."""
    codes = _normalize_codes(args.get("codes"))
    if not codes:
        return {"error": _NEED_NOMENCLATURE}
    try:
        data = await call_function("ProductInformation", codes)
    except OneCError as exc:
        return {"error": str(exc)}
    return {"count": len(data) if isinstance(data, list) else None, "products": data}


async def _product_balances(args: dict[str, Any]) -> dict[str, Any]:
    """Остатки продукции из 1С."""
    codes = _normalize_codes(args.get("codes"))
    if not codes:
        return {"error": _NEED_NOMENCLATURE}
    try:
        data = await call_function("ProductBalances", codes)
    except OneCError as exc:
        return {"error": str(exc)}
    return {"count": len(data) if isinstance(data, list) else None, "balances": data}


async def _product_sales_1c(args: dict[str, Any]) -> dict[str, Any]:
    """Продажи продукции из 1С за период (ProductSales)."""
    codes = _normalize_codes(args.get("codes"))
    if not codes:
        return {"error": _NEED_NOMENCLATURE}
    today = date.today()
    date_end = _parse_date(str(args.get("dateEnd") or "")) or today
    date_start = _parse_date(str(args.get("dateStart") or "")) or (
        date_end - timedelta(days=29)
    )
    if date_start > date_end:
        date_start, date_end = date_end, date_start
    limit = _arg_int(args, "limit", 50, 1, 200)
    payload = {
        "dateStart": _to_onec_date(date_start),
        "dateEnd": _to_onec_date(date_end),
        "codes": codes,
    }
    try:
        data = await call_function("ProductSales", payload)
    except OneCError as exc:
        return {"error": str(exc)}

    rows = [row for row in (data if isinstance(data, list) else []) if isinstance(row, dict)]
    rows.sort(key=lambda r: _to_float(r.get("quantity")), reverse=True)
    returned = rows[:limit]
    return {
        "period": {
            "from": date_start.isoformat(),
            "to": date_end.isoformat(),
            "dateStart": payload["dateStart"],
            "dateEnd": payload["dateEnd"],
        },
        "codes": codes,
        "total_rows": len(rows),
        "returned": len(returned),
        "sales": returned,
        "limitations": [
            "Продажи из 1С УНФ (учёт), не маркетплейс и не поток отзывов",
            "1С отдаёт итог за период без разбивки по дням",
        ],
    }


# --- searchReviews --------------------------------------------------------


async def _search_reviews(args: dict[str, Any]) -> dict[str, Any]:
    """Читает отзывы из MongoDB с фильтрами по источнику, рейтингу и тексту."""
    query = str(args.get("query") or "").strip()
    source = str(args.get("source") or "").strip().lower()
    seller_article = str(args.get("seller_article") or "").strip()
    product_name = str(args.get("product_name") or "").strip()
    min_rating = args.get("min_rating")
    max_rating = args.get("max_rating")
    limit = _arg_int(args, "limit", 10, 1, 50)

    filt: dict[str, Any] = {}
    if source in {"ozon", "wildberries"}:
        filt["source"] = source
    if seller_article:
        filt["seller_article"] = seller_article
    if product_name:
        filt["product_name"] = {
            "$regex": _escape_regex(product_name),
            "$options": "i",
        }

    rating_filt: dict[str, Any] = {}
    if min_rating is not None:
        try:
            rating_filt["$gte"] = int(min_rating)
        except (TypeError, ValueError):
            pass
    if max_rating is not None:
        try:
            rating_filt["$lte"] = int(max_rating)
        except (TypeError, ValueError):
            pass
    if rating_filt:
        filt["rating"] = rating_filt

    if query:
        regex = {"$regex": _escape_regex(query), "$options": "i"}
        filt["$or"] = [
            {"review_text": regex},
            {"product_name": regex},
            {"pros": regex},
            {"cons": regex},
            {"brand": regex},
            {"seller_article": regex},
        ]

    try:
        collection = sales_collection()
        total = await collection.count_documents(filt)
        cursor = (
            collection.find(filt, {"raw": 0})
            .sort("published_at", -1)
            .limit(limit)
        )
        docs = [serialize_doc(doc) async for doc in cursor]
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Не удалось прочитать отзывы из MongoDB: {exc}"}

    return {
        "total": total,
        "returned": len(docs),
        "reviews": docs,
    }


# --- explainSalesDrop -----------------------------------------------------


def _resolve_periods(
    args: dict[str, Any], anchor: date
) -> tuple[date, date, date, date] | dict[str, str]:
    """Периоды анализа. По умолчанию — последние 30 дней данных и предыдущие 30."""
    date_end = _parse_date(str(args.get("dateEnd") or "")) or anchor
    date_start = _parse_date(str(args.get("dateStart") or "")) or (
        date_end - timedelta(days=29)
    )
    if date_start > date_end:
        date_start, date_end = date_end, date_start

    span = (date_end - date_start).days + 1
    prev_start = _parse_date(str(args.get("compareDateStart") or ""))
    prev_end = _parse_date(str(args.get("compareDateEnd") or ""))
    if (prev_start is None) != (prev_end is None):
        return {
            "error": (
                "Для сравнения нужны оба параметра compareDateStart и compareDateEnd"
            )
        }
    if prev_start is None or prev_end is None:
        prev_end = date_start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=span - 1)
    elif prev_start > prev_end:
        prev_start, prev_end = prev_end, prev_start
    return date_start, date_end, prev_start, prev_end


def _build_hypotheses(
    *,
    qty_now: float,
    qty_prev: float,
    delta_pct: float | None,
    dropped: bool,
    balance: float | None,
    reviews_now: dict[str, Any] | None,
    reviews_prev: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Гипотезы причин по продажам 1С (штуки), остатку и рейтингу отзывов."""
    hyps: list[dict[str, Any]] = []
    if qty_prev <= 0 and qty_now <= 0:
        hyps.append(
            {
                "cause": "no_sales",
                "confidence": "high",
                "evidence": "продаж не было ни в текущем, ни в предыдущем окне",
            }
        )
        return hyps

    if dropped:
        hyps.append(
            {
                "cause": "demand_drop",
                "confidence": "medium",
                "evidence": (
                    f"продажи {qty_prev:g} → {qty_now:g} шт"
                    + (f" ({delta_pct:g}%)" if delta_pct is not None else "")
                ),
            }
        )
    elif qty_now > qty_prev:
        hyps.append(
            {
                "cause": "demand_grew",
                "confidence": "medium",
                "evidence": (
                    f"продажи выросли {qty_prev:g} → {qty_now:g} шт"
                    + (f" ({delta_pct:g}%)" if delta_pct is not None else "")
                ),
            }
        )
    else:
        hyps.append(
            {
                "cause": "no_drop",
                "confidence": "medium",
                "evidence": f"продажи не снизились: {qty_prev:g} → {qty_now:g} шт",
            }
        )

    if balance is not None:
        if balance <= 0:
            hyps.append(
                {
                    "cause": "stockout",
                    "confidence": "high",
                    "evidence": "текущий остаток в 1С равен 0 — вероятен out-of-stock",
                }
            )

    avg_now = (reviews_now or {}).get("avg_rating")
    avg_prev = (reviews_prev or {}).get("avg_rating")
    if (
        isinstance(avg_now, (int, float))
        and isinstance(avg_prev, (int, float))
        and avg_now + 0.3 <= avg_prev
    ):
        hyps.append(
            {
                "cause": "rating_drop",
                "confidence": "high",
                "evidence": f"средний рейтинг {avg_prev} → {avg_now}",
            }
        )
    low_share = (reviews_now or {}).get("low_share")
    if isinstance(low_share, (int, float)) and low_share >= 0.3:
        hyps.append(
            {
                "cause": "negative_reviews",
                "confidence": "medium",
                "evidence": (
                    f"доля оценок 1–2 звезды в текущем окне: {low_share:.0%}"
                ),
            }
        )

    known = {h["cause"] for h in hyps} - {"demand_drop", "demand_grew", "no_drop"}
    if dropped and not known:
        hyps.append(
            {
                "cause": "unknown",
                "confidence": "low",
                "evidence": (
                    "в доступных данных нет явной причины: нет цены, рекламы и "
                    "выдачи; остаток ненулевой"
                ),
            }
        )
    return hyps


async def _explain_sales_drop(args: dict[str, Any]) -> dict[str, Any]:
    """Почему упали продажи: продажи 1С за два окна + рейтинг отзывов + остаток."""
    codes = _normalize_codes(args.get("code")) or _normalize_codes(args.get("codes"))
    if not codes:
        return {
            "error": (
                "Нужен номер номенклатуры товара (он же seller_article в отзывах). "
                "Спроси его у пользователя и вызови инструмент повторно."
            )
        }
    code = codes[0]

    anchor = await latest_sales_date()
    if anchor is None:
        return {"error": NO_SALES_NOTE}
    periods = _resolve_periods(args, anchor)
    if isinstance(periods, dict):
        return periods
    date_start, date_end, prev_start, prev_end = periods

    now_from, now_until = _period_bounds(date_start, date_end)
    prev_from, prev_until = _period_bounds(prev_start, prev_end)

    balances_task = _safe_onec("ProductBalances", [code])
    # Продажи в штуках по окнам — из снэпшота 1С.
    qty_now = await get_code_sales(code, now_from, now_until)
    qty_prev = await get_code_sales(code, prev_from, prev_until)
    # Отзывы за окна — для рейтинга и негатива (качественный сигнал).
    try:
        cursor = sales_collection().find(
            {
                "seller_article": code,
                "published_at": {"$gte": prev_from, "$lt": now_until},
            },
            {"raw": 0},
        )
        docs: list[dict[str, Any]] = [serialize_doc(doc) async for doc in cursor]
    except Exception:  # noqa: BLE001
        docs = []
    (balances, balances_err) = await balances_task

    now_docs: list[dict[str, Any]] = []
    prev_docs: list[dict[str, Any]] = []
    for doc in docs:
        published = doc.get("published_at")
        if isinstance(published, str):
            try:
                published = datetime.fromisoformat(published)
            except ValueError:
                published = None
        if not isinstance(published, datetime):
            continue
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        if now_from <= published < now_until:
            now_docs.append(doc)
        elif prev_from <= published < prev_until:
            prev_docs.append(doc)

    reviews_now_stats = _review_stats(now_docs)
    reviews_prev_stats = _review_stats(prev_docs)

    balance_rows = _find_by_code(balances, code)
    balance = (
        sum(_to_float(row.get("balance")) for row in balance_rows)
        if balance_rows
        else None
    )
    if balance is None and not balances_err and isinstance(balances, list):
        balance = 0.0

    product_name = (
        next((d.get("product_name") for d in now_docs if d.get("product_name")), None)
        or next((d.get("product_name") for d in prev_docs if d.get("product_name")), None)
        or (balance_rows[0].get("name") if balance_rows else None)
    )

    if qty_prev > 0:
        delta_pct = round((qty_now - qty_prev) / qty_prev * 100, 1)
    elif qty_now > 0:
        delta_pct = 100.0
    else:
        delta_pct = None
    dropped = qty_now < qty_prev

    result: dict[str, Any] = {
        "product": {"code": code, "seller_article": code, "name": product_name},
        "data_through": anchor.isoformat(),
        "current_period": {
            "from": date_start.isoformat(),
            "to": date_end.isoformat(),
            "sales_units": qty_now,
        },
        "previous_period": {
            "from": prev_start.isoformat(),
            "to": prev_end.isoformat(),
            "sales_units": qty_prev,
        },
        "delta": qty_now - qty_prev,
        "delta_pct": delta_pct,
        "dropped": dropped,
        "balance": balance,
        "reviews": {"current": reviews_now_stats, "previous": reviews_prev_stats},
        "hypotheses": _build_hypotheses(
            qty_now=qty_now,
            qty_prev=qty_prev,
            delta_pct=delta_pct,
            dropped=dropped,
            balance=balance,
            reviews_now=reviews_now_stats,
            reviews_prev=reviews_prev_stats,
        ),
        "limitations": [
            "Спрос — продажи 1С в штуках (отгрузки учётки), не FBO маркетплейса",
            "Рейтинг и негатив — из отзывов за те же окна (качественный сигнал)",
            "Остаток — текущий из 1С ProductBalances, истории остатков нет",
            "Нет данных о цене, рекламе и выдаче на маркетплейсе",
            f"Данные продаж доступны по {anchor.isoformat()} включительно",
        ],
    }
    if balances_err:
        result["source_errors"] = {"ProductBalances": balances_err}
    return result


# --- lowStockProducts -----------------------------------------------------


async def _low_stock_products(args: dict[str, Any]) -> dict[str, Any]:
    """Что скоро закончится: спрос по продажам 1С (шт/день) + остаток из 1С."""
    window_days = _arg_int(args, "window_days", 30, 1, 180)
    threshold_days = _arg_float(args, "threshold_days", 14.0, 0.0)
    limit = _arg_int(args, "limit", 20, 1, 100)

    anchor = await latest_sales_date()
    if anchor is None:
        return {"note": NO_SALES_NOTE, "checked_products": 0, "products": []}
    now_start, now_end, _, _ = _windows(anchor, window_days)
    demand = await get_sales_demand_by_code(now_start, now_end)
    if not demand:
        return {
            "window_days": window_days,
            "data_through": anchor.isoformat(),
            "checked_products": 0,
            "returned": 0,
            "products": [],
            "note": NO_SALES_NOTE,
        }

    balance_by_code, name_by_code, refreshed_at = await get_balance_snapshot_or_refresh()

    items: list[dict[str, Any]] = []
    zero_stock_skipped = 0
    for code, d in demand.items():
        units = float(d["quantity"])
        v = units / window_days
        if v <= 0:
            continue
        stock = balance_by_code.get(code, 0.0)
        # Нулевые балансы не считаем «заканчивающимися»: товара уже нет на складе
        # (снят с производства / уже кончился), это отдельный сигнал.
        if stock <= 0:
            zero_stock_skipped += 1
            continue
        days_of_cover = stock / v
        below = days_of_cover < threshold_days
        items.append(
            {
                "code": code,
                "seller_article": code,
                "name": name_by_code.get(code) or d.get("name"),
                "demand_units": round(units, 2),
                "demand_per_day": round(v, 2),
                "stock": stock,
                "days_of_cover": round(days_of_cover, 1),
                "below_threshold": below,
                "evidence": (
                    f"{v:.2f} шт/день за {window_days} дн. (продажи 1С {units:g} шт), "
                    f"остаток {stock:g} → хватит ~{days_of_cover:.0f} дн."
                ),
            }
        )

    items.sort(key=lambda it: it["days_of_cover"])
    urgent = [it for it in items if it["below_threshold"]]
    returned = urgent[:limit] if urgent else items[:limit]
    min_cover = items[0]["days_of_cover"] if items else None
    if not items:
        summary = (
            f"За {window_days} дн. нет товаров с продажами и ненулевым остатком — "
            f"список пуст (нулевых балансов пропущено: {zero_stock_skipped})."
        )
    elif not urgent:
        summary = (
            f"Проверено {len(items)} товаров с продажами за {window_days} дн. "
            f"Ни один не заканчивается: покрытие всех ≥ "
            f"{threshold_days:g} дн. Минимум ~{min_cover} дн. Ниже — ближайшие "
            f"по запасу, это не срочные позиции."
        )
    else:
        summary = (
            f"Проверено {len(items)} товаров с продажами за {window_days} дн. "
            f"Ниже порога {threshold_days:g} дн.: {len(urgent)}."
        )
    return {
        "window_days": window_days,
        "threshold_days": threshold_days,
        "data_through": anchor.isoformat(),
        "balances_as_of": refreshed_at.isoformat() if refreshed_at else None,
        "checked_products": len(items),
        "urgent_count": len(urgent),
        "zero_stock_skipped": zero_stock_skipped,
        "min_days_of_cover": min_cover,
        "summary": summary,
        "returned": len(returned),
        "products": returned,
        "limitations": [
            "Скорость — продажи 1С в штуках/день за окно (отгрузки из учётной "
            "системы), не FBO-продажи маркетплейса",
            "Остаток — из часового снэпшота 1С ProductBalances (склад учётки), "
            "не FBO маркетплейса; истории остатков нет",
            "Позиции с нулевым остатком исключены (они уже кончились, а не "
            "«заканчиваются»)",
            f"Данные продаж доступны по {anchor.isoformat()} включительно",
        ],
    }


# --- productionOrder ------------------------------------------------------


async def _production_order(args: dict[str, Any]) -> dict[str, Any]:
    """Что заказать в производство: горизонт × спрос(продажи 1С/день) − остаток."""
    window_days = _arg_int(args, "window_days", 30, 1, 180)
    lead_time_days = _arg_int(args, "lead_time_days", 21, 1, 180)
    target_cover_days = _arg_int(args, "target_cover_days", 30, 1, 180)
    near_zero_days = _arg_float(args, "near_zero_days", 10.0, 0.0)
    min_units = _arg_float(args, "min_units", 1.0, 0.0)
    limit = _arg_int(args, "limit", 20, 1, 100)

    anchor = await latest_sales_date()
    if anchor is None:
        return {"note": NO_SALES_NOTE, "checked_products": 0, "products": []}
    now_start, now_end, _, _ = _windows(anchor, window_days)
    demand = await get_sales_demand_by_code(now_start, now_end)
    if not demand:
        return {
            "window_days": window_days,
            "data_through": anchor.isoformat(),
            "checked_products": 0,
            "returned": 0,
            "products": [],
            "note": NO_SALES_NOTE,
        }

    balance_by_code, name_by_code, refreshed_at = await get_balance_snapshot_or_refresh()

    horizon = lead_time_days + target_cover_days
    items: list[dict[str, Any]] = []
    for code, d in demand.items():
        units = float(d["quantity"])
        v = units / window_days
        if v <= 0:
            continue
        stock = balance_by_code.get(code, 0.0)
        days_of_cover = stock / v
        need = horizon * v - stock
        qty = max(0, math.ceil(need - 1e-9)) if need > 0 else 0
        # К заказу: то, что реально продаётся (продажи 1С), но чей остаток
        # нулевой или околонулевой (быстро кончается). Товары с большим запасом
        # не трогаем, даже если формально qty > 0.
        sells = units >= min_units
        near_zero = stock <= 0 or days_of_cover <= near_zero_days
        needed = sells and near_zero and qty >= 1
        items.append(
            {
                "code": code,
                "seller_article": code,
                "name": name_by_code.get(code) or d.get("name"),
                "qty": qty,
                "needed": needed,
                "sells": sells,
                "near_zero": near_zero,
                "demand_units": round(units, 2),
                "demand_per_day": round(v, 2),
                "stock": stock,
                "days_of_cover": round(days_of_cover, 1),
                "lead_time_days": lead_time_days,
                "target_cover_days": target_cover_days,
                "evidence": (
                    f"{v:.2f} шт/день (продажи 1С {units:g} шт), остаток {stock:g} "
                    f"(~{days_of_cover:.0f} дн.), цель {horizon} дн. (производство "
                    f"{lead_time_days} + запас {target_cover_days}) → рекомендую "
                    f"заказать {qty:g} шт"
                ),
            }
        )

    # Сначала нужные к заказу, затем по остроте: меньше запаса и больше qty.
    items.sort(
        key=lambda it: (0 if it["needed"] else 1, it["days_of_cover"], -it["qty"])
    )
    needed = [it for it in items if it["needed"]]
    returned = needed[:limit] if needed else items[:limit]
    min_cover = min((it["days_of_cover"] for it in items), default=None)
    if not items:
        summary = f"За {window_days} дн. нет товаров с продажами — заказывать нечего."
    elif not needed:
        summary = (
            f"Проверено {len(items)} товаров с продажами за {window_days} дн. "
            f"К заказу ничего: у продающихся позиций остаток не околонулевой "
            f"(порог {near_zero_days:g} дн.). Минимальное покрытие ~{min_cover} дн."
        )
    else:
        summary = (
            f"Проверено {len(items)} товаров с продажами за {window_days} дн. "
            f"К заказу: {len(needed)} позиций — реально продаются, но остаток "
            f"нулевой/околонулевой (≤ {near_zero_days:g} дн.). В ответе: заголовок "
            f"«Первые {len(returned)} позиций по приоритету:», по каждой строке "
            f"«код — имя: рекомендую заказать <qty> шт» (qty на горизонт "
            f"{horizon} дн., {lead_time_days}+{target_cover_days})."
        )
    return {
        "window_days": window_days,
        "lead_time_days": lead_time_days,
        "target_cover_days": target_cover_days,
        "horizon_days": horizon,
        "near_zero_days": near_zero_days,
        "min_units": min_units,
        "data_through": anchor.isoformat(),
        "balances_as_of": refreshed_at.isoformat() if refreshed_at else None,
        "checked_products": len(items),
        "needed_count": len(needed),
        "min_days_of_cover": min_cover,
        "summary": summary,
        "returned": len(returned),
        "products": returned,
        "limitations": [
            "Скорость — продажи 1С в штуках/день за окно (отгрузки из учётной "
            "системы), не FBO-продажи маркетплейса",
            "К заказу отбираются только продающиеся позиции с нулевым/околонулевым "
            "остатком; товары с большим запасом не предлагаются",
            "Срок производства и целевой запас — заданные параметры, не из 1С",
            "Нет незавершённого производства, MOQ и размещённых заказов",
            "Остаток — из часового снэпшота 1С ProductBalances, не FBO маркетплейса",
            f"Данные продаж доступны по {anchor.isoformat()} включительно",
        ],
    }


# --- marketOutperformers --------------------------------------------------


async def _market_outperformers(args: dict[str, Any]) -> dict[str, Any]:
    """Кто растёт быстрее рынка по продажам 1С (штуки)."""
    window_days = _arg_int(args, "window_days", 30, 1, 180)
    min_alpha = _arg_float(args, "min_alpha", 0.20, 0.0, 5.0)
    min_units = _arg_float(args, "min_units", 5.0, 0.0)
    limit = _arg_int(args, "limit", 20, 1, 100)

    anchor = await latest_sales_date()
    if anchor is None:
        return {"note": NO_SALES_NOTE, "checked_products": 0, "products": []}
    now_start, now_end, prev_start, prev_end = _windows(anchor, window_days)
    demand_now = await get_sales_demand_by_code(now_start, now_end)
    demand_prev = await get_sales_demand_by_code(prev_start, prev_end)
    if not demand_now and not demand_prev:
        return {
            "window_days": window_days,
            "data_through": anchor.isoformat(),
            "checked_products": 0,
            "returned": 0,
            "products": [],
            "note": NO_SALES_NOTE,
        }

    now_by = {c: float(d["quantity"]) for c, d in demand_now.items()}
    prev_by = {c: float(d["quantity"]) for c, d in demand_prev.items()}
    market_now = sum(now_by.values())
    market_prev = sum(prev_by.values())
    if market_prev <= 0:
        return {
            "window_days": window_days,
            "data_through": anchor.isoformat(),
            "checked_products": len(set(now_by) | set(prev_by)),
            "returned": 0,
            "products": [],
            "note": "В предыдущем окне нет продаж — не с чем сравнить рост.",
        }
    market_growth = market_now / market_prev - 1.0
    codes = sorted(set(now_by) | set(prev_by))

    comparable: list[dict[str, Any]] = []
    skipped = 0
    for code in codes:
        prev = prev_by.get(code, 0.0)
        now = now_by.get(code, 0.0)
        if prev < min_units and now < min_units:
            skipped += 1
            continue
        name = (demand_now.get(code) or demand_prev.get(code) or {}).get("name")
        share_now = now / market_now if market_now else 0.0
        share_prev = prev / market_prev if market_prev else 0.0
        is_new = prev <= 0
        delta = now - prev
        expected = prev * (1.0 + market_growth)
        excess = now - expected
        if is_new:
            evidence = (
                f"{_trend_evidence(now, prev)}; вклад {share_now:.1%}"
            )
            growth_pct = None
            alpha_pp = None
            outperforms = now >= min_units
        else:
            sku_growth = now / prev - 1.0
            alpha = sku_growth - market_growth
            evidence = (
                f"продажи {prev:g} → {now:g} шт ({delta:+g}, {sku_growth:+.0%} vs "
                f"рынок {market_growth:+.0%}, альфа {alpha:+.0%})"
            )
            growth_pct = round(sku_growth * 100, 1)
            alpha_pp = round(alpha * 100, 1)
            outperforms = alpha >= min_alpha
        comparable.append(
            {
                "code": code,
                "seller_article": code,
                "name": name,
                "sales_now": round(now, 2),
                "sales_prev": round(prev, 2),
                "delta": round(delta, 2),
                "excess_units": round(excess, 2),
                "growth_pct": growth_pct,
                "market_growth_pct": round(market_growth * 100, 1),
                "alpha_pp": alpha_pp,
                "outperforms": outperforms,
                "is_new": is_new,
                "share_now_pct": round(share_now * 100, 2),
                "share_prev_pct": round(share_prev * 100, 2),
                "evidence": evidence,
            }
        )

    # Объёмный вклад, не сырой %: 2000→2500 важнее, чем 1→32 (+3100%).
    comparable.sort(
        key=lambda it: (
            0 if it["outperforms"] else 1,
            -(it.get("excess_units") or 0),
            -(it.get("delta") or 0),
        )
    )
    winners = [it for it in comparable if it["outperforms"]]
    returned = winners[:limit] if winners else comparable[:limit]
    alphas = [it["alpha_pp"] for it in comparable if it.get("alpha_pp") is not None]
    best_alpha = max(alphas) if alphas else None
    if not comparable:
        summary = (
            f"Рынок (свой ассортимент по продажам) {market_prev:g} → {market_now:g} "
            f"шт ({market_growth:+.0%}). Нет SKU с ≥ {min_units:g} шт — "
            f"сравнивать некого."
        )
    elif not winners:
        summary = (
            f"Рынок (свой ассортимент по продажам) {market_prev:g} → {market_now:g} "
            f"шт ({market_growth:+.0%}) за {window_days} дн. Сравнимых SKU: "
            f"{len(comparable)}. Никто не обгоняет рынок на {min_alpha:.0%}: "
            f"лучшая альфа {best_alpha:+.1f} п.п."
        )
    else:
        new_winners = sum(1 for it in winners if it.get("is_new"))
        summary = (
            f"Рынок (свой ассортимент по продажам) {market_prev:g} → {market_now:g} "
            f"шт ({market_growth:+.0%}). Сравнимых SKU: {len(comparable)}. "
            f"Обгоняют рынок: {len(winners)}"
            + (f", из них новых: {new_winners}." if new_winners else ".")
        )
    return {
        "window_days": window_days,
        "current_period": {
            "from": (anchor - timedelta(days=window_days - 1)).isoformat(),
            "to": anchor.isoformat(),
        },
        "previous_period": {
            "from": (anchor - timedelta(days=2 * window_days - 1)).isoformat(),
            "to": (anchor - timedelta(days=window_days)).isoformat(),
        },
        "data_through": anchor.isoformat(),
        "market_sales_now": round(market_now, 2),
        "market_sales_prev": round(market_prev, 2),
        "market_growth_pct": round(market_growth * 100, 1),
        "min_alpha": min_alpha,
        "min_units": min_units,
        "checked_products": len(codes),
        "comparable_products": len(comparable),
        "skipped_low_history": skipped,
        "outperformer_count": len(winners),
        "best_alpha_pp": best_alpha,
        "summary": summary,
        "returned": len(returned),
        "products": returned,
        "limitations": [
            "Сигнал роста — продажи 1С в штуках (отгрузки учётки), не FBO "
            "маркетплейса и не выручка в рублях",
            "«Рынок» — весь собственный ассортимент по продажам 1С, не категория "
            "Ozon/WB и не конкуренты",
            "Ранжирование по excess_units (штуки сверх ожидаемого от рынка), "
            "не по сырому проценту: крупный абсолютный прирост выше мелкого "
            "1→32 с большой относительной динамикой",
            f"Данные продаж доступны по {anchor.isoformat()} включительно",
        ],
    }


# --- reviewsNeedingReply --------------------------------------------------


async def _reviews_needing_reply(args: dict[str, Any]) -> dict[str, Any]:
    """Неотвеченные негативные отзывы, которые стоит закрыть в первую очередь."""
    window_days = _arg_int(args, "window_days", 14, 1, 180)
    max_rating = _arg_int(args, "max_rating", 2, 1, 5)
    limit = _arg_int(args, "limit", 20, 1, 50)

    anchor = await _latest_review_date()
    if anchor is None:
        return {"note": _NO_REVIEWS_NOTE, "total_unanswered": 0, "reviews": []}
    since = _utc_midnight(anchor - timedelta(days=window_days - 1))
    until = _utc_midnight(anchor + timedelta(days=1))
    now = datetime.now(timezone.utc)
    filt: dict[str, Any] = {
        "rating": {"$lte": max_rating, "$gte": 1},
        "published_at": {"$gte": since, "$lt": until},
        "$or": [
            {"source": "wildberries", "$nor": [{"seller_reply": {"$gt": ""}}]},
            {"source": "ozon", "$nor": [{"answers_count": {"$gt": 0}}]},
        ],
    }
    try:
        total = await sales_collection().count_documents(filt)
        cursor = (
            sales_collection()
            .find(filt, {"raw": 0})
            .sort("published_at", -1)
            .limit(500)
        )
        docs = [serialize_doc(doc) async for doc in cursor]
        docs = [doc for doc in docs if doc]
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Не удалось прочитать отзывы: {exc}"}

    def _age_days(doc: dict[str, Any]) -> float:
        published = doc.get("published_at")
        if isinstance(published, str):
            try:
                published = datetime.fromisoformat(published)
            except ValueError:
                published = None
        if isinstance(published, datetime) and published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        if not isinstance(published, datetime):
            return 0.0
        return max(0.0, (now - published).total_seconds() / 86400)

    scored: list[dict[str, Any]] = []
    for doc in docs:
        rating = int(doc.get("rating") or max_rating)
        photos = int(doc.get("photos_count") or 0)
        videos = int(doc.get("videos_count") or 0)
        helpful = int(doc.get("helpful_plus") or 0)
        age = _age_days(doc)
        recency = max(0.0, 14.0 - age)
        score = (
            (3 - min(rating, 3)) * 100
            + photos * 5
            + videos * 8
            + helpful
            + recency * 2
            + age * 0.5
        )
        snippet = _clip_text(doc.get("cons") or doc.get("review_text"))
        why = [f"{rating}★ без ответа"]
        if photos or videos:
            why.append("есть фото/видео")
        if age >= 7:
            why.append(f"без ответа {age:.0f} дн.")
        source = doc.get("source")
        marketplace_sku = doc.get("marketplace_sku")
        scored.append(
            {
                "id": doc.get("_id"),
                "source": source,
                "source_label": _source_label(source),
                "seller_article": doc.get("seller_article"),
                "marketplace_sku": marketplace_sku,
                "product_url": _marketplace_product_url(source, marketplace_sku),
                "product_name": doc.get("product_name"),
                "rating": rating,
                "published_at": doc.get("published_at"),
                "age_days": round(age, 1),
                "snippet": snippet,
                "score": round(score, 1),
                "why": why,
            }
        )

    scored.sort(key=lambda it: -it["score"])
    returned = scored[:limit]

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for doc in scored:
        source = str(doc.get("source") or "")
        article = str(doc.get("seller_article") or "").strip()
        name = str(doc.get("product_name") or "").strip()
        key = (source, article or name or "unknown")
        sku = str(doc.get("marketplace_sku") or "").strip()
        slot = grouped.setdefault(
            key,
            {
                "source": source or None,
                "source_label": _source_label(source),
                "seller_article": article or None,
                "marketplace_sku": sku or None,
                "product_url": _marketplace_product_url(source, sku),
                "product_name": name or None,
                "unanswered": 0,
            },
        )
        if sku and not slot.get("marketplace_sku"):
            slot["marketplace_sku"] = sku
            slot["product_url"] = _marketplace_product_url(source, sku)
        slot["unanswered"] += 1
        if name and not slot.get("product_name"):
            slot["product_name"] = name
    products = sorted(grouped.values(), key=lambda it: -it["unanswered"])[:limit]

    return {
        "window_days": window_days,
        "max_rating": max_rating,
        "data_through": anchor.isoformat(),
        "total_unanswered": total,
        "returned": len(returned),
        "reviews": returned,
        "products": products,
        "limitations": [
            "Ozon: нет ответа, если answers_count пустой или 0; WB: нет seller_reply",
            "Оценки 3–5★ в очередь не попадают",
            "Текст ответа не генерируется — только приоритет реакции",
            f"Окно привязано к последней дате отзывов ({anchor.isoformat()})",
        ],
    }


# --- priceChangeCandidates ------------------------------------------------


async def _price_change_candidates(args: dict[str, Any]) -> dict[str, Any]:
    """Направление смены цены по продажам 1С, рейтингу и жалобам на цену.

    Спрос — продажи в штуках из снэпшота 1С; рейтинг и жалобы на цену — из
    отзывов (качественный сигнал) за те же окна.
    """
    window_days = _arg_int(args, "window_days", 30, 1, 180)
    min_units = _arg_float(args, "min_units", 10.0, 0.0)
    limit = _arg_int(args, "limit", 20, 1, 100)

    anchor = await latest_sales_date()
    if anchor is None:
        return {"note": NO_SALES_NOTE, "checked_products": 0, "products": []}
    now_start, now_end, prev_start, prev_end = _windows(anchor, window_days)
    demand_now = await get_sales_demand_by_code(now_start, now_end)
    demand_prev = await get_sales_demand_by_code(prev_start, prev_end)
    # Рейтинг и жалобы на цену — из отзывов за те же окна (качественный сигнал).
    reviews_now = await _review_demand_by_code(now_start, now_end)
    reviews_prev = await _review_demand_by_code(prev_start, prev_end)
    complaints = await _price_complaints_by_code(prev_start, now_end)
    if not demand_now and not demand_prev:
        return {
            "window_days": window_days,
            "data_through": anchor.isoformat(),
            "checked_products": 0,
            "returned": 0,
            "products": [],
            "note": NO_SALES_NOTE,
        }

    codes = sorted(set(demand_now) | set(demand_prev))
    items: list[dict[str, Any]] = []
    skipped_explained = 0
    for code in codes:
        dn = demand_now.get(code) or {}
        dp = demand_prev.get(code) or {}
        now_qty = float(dn.get("quantity") or 0)
        prev_qty = float(dp.get("quantity") or 0)
        if now_qty < min_units and prev_qty < min_units:
            continue
        rn = reviews_now.get(code) or {}
        rp = reviews_prev.get(code) or {}
        avg_now = rn.get("avg_rating")
        avg_prev = rp.get("avg_rating")
        rating_drop = (
            isinstance(avg_now, (int, float))
            and isinstance(avg_prev, (int, float))
            and avg_now + 0.3 <= avg_prev
        )
        high_rating = isinstance(avg_now, (int, float)) and avg_now >= 4.0
        price_hits = int(complaints.get(code) or 0)
        dropped = prev_qty > 0 and now_qty < prev_qty * 0.85
        grew = prev_qty > 0 and now_qty > prev_qty * 1.20

        direction: str | None = None
        confidence = "low"
        why: list[str] = []
        if dropped and rating_drop:
            skipped_explained += 1
            continue
        if dropped:
            direction = "lower"
            confidence = "high" if price_hits >= 2 else ("medium" if price_hits else "low")
            why.append(f"продажи {prev_qty:g} → {now_qty:g} шт")
            if price_hits:
                why.append(f"жалоб на цену: {price_hits}")
        elif price_hits >= 3 and not grew:
            direction = "lower"
            confidence = "medium"
            why.append(f"жалоб на цену в отзывах: {price_hits}")
        elif grew and high_rating and price_hits == 0:
            direction = "raise"
            confidence = "low"
            why.append(
                f"продажи растут {prev_qty:g} → {now_qty:g} шт, рейтинг {avg_now}, "
                f"жалоб на цену нет"
            )
        if not direction:
            continue

        delta_pct = (
            round((now_qty - prev_qty) / prev_qty * 100, 1) if prev_qty else None
        )
        items.append(
            {
                "code": code,
                "seller_article": code,
                "name": dn.get("name") or dp.get("name"),
                "direction": direction,
                "confidence": confidence,
                "sales_now": round(now_qty, 2),
                "sales_prev": round(prev_qty, 2),
                "delta_pct": delta_pct,
                "avg_rating": avg_now,
                "price_complaints": price_hits,
                "evidence": "; ".join(why),
            }
        )

    rank = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda it: (rank.get(it["confidence"], 9), it["direction"] != "lower"))
    returned = items[:limit]
    return {
        "window_days": window_days,
        "data_through": anchor.isoformat(),
        "checked_products": len(codes),
        "skipped_explained_by_rating": skipped_explained,
        "returned": len(returned),
        "products": returned,
        "limitations": [
            "Спрос — продажи 1С в штуках (отгрузки учётки), сумму в рублях "
            "считать нельзя, только направление",
            "Рейтинг и жалобы на цену берутся из отзывов за то же окно",
            "Нет остатка/стока в расчёте — падение из-за out-of-stock не отсеивается",
            "Сигнал «поднять цену» слабый без эластичности",
            f"Данные продаж доступны по {anchor.isoformat()} включительно",
        ],
    }


# --- managerAnalyticsReport (аналитический модуль) ------------------------


def _report_name(
    code: str,
    name_by_code: dict[str, str],
    demand_now: dict[str, dict[str, Any]],
    demand_prev: dict[str, dict[str, Any]],
) -> str | None:
    """Лучшее доступное имя товара: снэпшот 1С, затем текущее/прошлое окно."""
    return (
        name_by_code.get(code)
        or (demand_now.get(code) or {}).get("name")
        or (demand_prev.get(code) or {}).get("name")
    )


async def _manager_analytics_report(args: dict[str, Any]) -> dict[str, Any]:
    """Сводный отчёт менеджеру: рост/падение, критические остатки, негатив.

    Композитный инструмент. Спрос — продажи 1С в штуках за два смежных окна по
    window_days; остаток — часовой снэпшот 1С ProductBalances; негатив — из
    отзывов. Собирает пять блоков: топ растущих, топ падающих, критические
    остатки, товары с негативом и приоритезированные рекомендации менеджеру.
    """
    window_days = _arg_int(args, "window_days", 30, 1, 180)
    limit = _arg_int(args, "limit", 10, 1, 50)
    min_units = _arg_float(args, "min_units", 5.0, 0.0)
    critical_days = _arg_float(args, "critical_days", 7.0, 0.0)
    negative_min = _arg_int(args, "negative_min", 2, 1, 100)

    anchor = await latest_sales_date()
    if anchor is None:
        return {"note": NO_SALES_NOTE, "checked_products": 0}

    now_start, now_end, prev_start, prev_end = _windows(anchor, window_days)
    demand_now = await get_sales_demand_by_code(now_start, now_end)
    demand_prev = await get_sales_demand_by_code(prev_start, prev_end)
    # Негатив/рейтинг — из отзывов за текущее окно (качественный сигнал).
    reviews_now = await _review_demand_by_code(now_start, now_end)
    if not demand_now and not demand_prev:
        return {
            "window_days": window_days,
            "data_through": anchor.isoformat(),
            "checked_products": 0,
            "note": NO_SALES_NOTE,
        }

    balance_by_code, name_by_code, refreshed_at = (
        await get_balance_snapshot_or_refresh()
    )

    now_by = {c: float(d["quantity"]) for c, d in demand_now.items()}
    prev_by = {c: float(d["quantity"]) for c, d in demand_prev.items()}
    codes = sorted(set(now_by) | set(prev_by))

    # --- Рост / падение спроса (по продажам 1С) ---------------------------
    trend: list[dict[str, Any]] = []
    for code in codes:
        now_qty = now_by.get(code, 0.0)
        prev_qty = prev_by.get(code, 0.0)
        # Отсекаем шум: должна быть база хотя бы в одном окне.
        if now_qty < min_units and prev_qty < min_units:
            continue
        is_new = prev_qty <= 0
        growth_pct = _growth_pct(now_qty, prev_qty)
        trend.append(
            {
                "code": code,
                "seller_article": code,
                "name": _report_name(code, name_by_code, demand_now, demand_prev),
                "sales_now": round(now_qty, 2),
                "sales_prev": round(prev_qty, 2),
                "delta": round(now_qty - prev_qty, 2),
                "growth_pct": growth_pct,
                "is_new": is_new,
                "stock": balance_by_code.get(code, 0.0),
                "evidence": _trend_evidence(now_qty, prev_qty),
            }
        )

    growing_pool = [
        it
        for it in trend
        if it["sales_now"] >= min_units
        and (it["is_new"] or (it["growth_pct"] is not None and it["growth_pct"] > 0))
    ]
    # По абсолютному приросту (объём × темп), не по сырому %: 2000→2500 выше 1→32.
    growing_pool.sort(
        key=lambda it: (
            -it["delta"],
            -(it["growth_pct"] if it["growth_pct"] is not None else 0),
            -it["sales_now"],
        )
    )
    top_growing = growing_pool[:limit]

    declining_pool = [
        it
        for it in trend
        if not it["is_new"]
        and it["sales_prev"] >= min_units
        and it["growth_pct"] is not None
        and it["growth_pct"] < 0
    ]
    declining_pool.sort(
        key=lambda it: (
            it["delta"],
            it["growth_pct"] if it["growth_pct"] is not None else 0,
        )
    )
    top_declining = declining_pool[:limit]

    # --- Критические остатки ---------------------------------------------
    critical_pool: list[dict[str, Any]] = []
    for code, qty in now_by.items():
        if qty <= 0:
            continue
        v = qty / window_days
        stock = balance_by_code.get(code, 0.0)
        days_of_cover = stock / v if v > 0 else float("inf")
        out_of_stock = stock <= 0
        critical = out_of_stock or days_of_cover < critical_days
        if not critical:
            continue
        cover = None if math.isinf(days_of_cover) else round(days_of_cover, 1)
        critical_pool.append(
            {
                "code": code,
                "seller_article": code,
                "name": _report_name(code, name_by_code, demand_now, demand_prev),
                "stock": stock,
                "demand_units": round(qty, 2),
                "demand_per_day": round(v, 2),
                "days_of_cover": cover,
                "out_of_stock": out_of_stock,
                "evidence": (
                    "продаётся, но остаток 0 в 1С — out-of-stock"
                    if out_of_stock
                    else (
                        f"{v:.2f} шт/день, остаток {stock:g} → хватит "
                        f"~{cover:g} дн. (< {critical_days:g})"
                    )
                ),
            }
        )
    # Сначала полный out-of-stock, затем по наименьшему покрытию.
    critical_pool.sort(
        key=lambda it: (
            0 if it["out_of_stock"] else 1,
            it["days_of_cover"] if it["days_of_cover"] is not None else 1e9,
            -it["demand_per_day"],
        )
    )
    critical_stock = critical_pool[:limit]

    # --- Товары с негативными отзывами (из отзывов) ----------------------
    negative_pool: list[dict[str, Any]] = []
    for code, d in reviews_now.items():
        low = int(d.get("low") or 0)
        low_share = d.get("low_share")
        rated = int(d.get("rated") or 0)
        if low < negative_min:
            continue
        negative_pool.append(
            {
                "code": code,
                "seller_article": code,
                "name": _report_name(code, name_by_code, demand_now, demand_prev),
                "low_reviews": low,
                "rated": rated,
                "avg_rating": d.get("avg_rating"),
                "low_share": low_share,
                "sales_now": round(now_by.get(code, 0.0), 2),
                "evidence": (
                    f"{low} оценок 1–2★ из {rated}"
                    + (
                        f" ({low_share:.0%} негатива)"
                        if isinstance(low_share, (int, float))
                        else ""
                    )
                    + (
                        f", средний {d['avg_rating']}"
                        if d.get("avg_rating") is not None
                        else ""
                    )
                ),
            }
        )
    negative_pool.sort(
        key=lambda it: (
            -it["low_reviews"],
            -(it["low_share"] or 0),
        )
    )
    negative_reviews = negative_pool[:limit]

    # --- Рекомендации менеджеру ------------------------------------------
    recommendations: list[dict[str, Any]] = []
    if critical_stock:
        oos = [it for it in critical_stock if it["out_of_stock"]]
        focus = oos or critical_stock
        recommendations.append(
            {
                "priority": "high",
                "topic": "stock",
                "action": (
                    "Срочно пополнить/запустить в производство критические позиции"
                    + (
                        " (есть полный out-of-stock при живом спросе)"
                        if oos
                        else ""
                    )
                ),
                "codes": [it["code"] for it in focus[:5]],
                "evidence": (
                    f"{len(critical_stock)} позиций с покрытием < {critical_days:g} дн."
                    + (f", из них {len(oos)} с нулевым остатком" if oos else "")
                ),
                "next_tool": "productionOrder",
            }
        )
    if top_declining:
        recommendations.append(
            {
                "priority": "high",
                "topic": "demand_drop",
                "action": (
                    "Разобрать причины падения спроса у топ-позиций "
                    "(остаток, рейтинг, цена)"
                ),
                "codes": [it["code"] for it in top_declining[:5]],
                "evidence": (
                    f"{len(declining_pool)} товаров с падением продаж; "
                    f"худший {top_declining[0]['code']} "
                    f"({top_declining[0]['delta']:+g}, "
                    f"{top_declining[0]['growth_pct']:+g}%)"
                ),
                "next_tool": "explainSalesDrop",
            }
        )
    if negative_reviews:
        recommendations.append(
            {
                "priority": "medium",
                "topic": "reviews",
                "action": (
                    "Отработать негатив: ответить на 1–2★ и устранить причины жалоб"
                ),
                "codes": [it["code"] for it in negative_reviews[:5]],
                "evidence": (
                    f"{len(negative_pool)} товаров с ≥{negative_min} низкими оценками "
                    f"за {window_days} дн."
                ),
                "next_tool": "reviewsNeedingReply",
            }
        )
    if top_growing:
        recommendations.append(
            {
                "priority": "medium",
                "topic": "growth",
                "action": (
                    "Поддержать растущие позиции: обеспечить остатки под спрос, "
                    "рассмотреть повышение цены у хитов с высоким рейтингом"
                ),
                "codes": [it["code"] for it in top_growing[:5]],
                "evidence": (
                    f"{len(growing_pool)} растущих позиций; лидер "
                    f"{top_growing[0]['code']} "
                    f"({top_growing[0]['delta']:+g}"
                    + (
                        f", {top_growing[0]['growth_pct']:+g}%"
                        if top_growing[0].get("growth_pct") is not None
                        else ", новая позиция"
                    )
                    + ")"
                ),
                "next_tool": "priceChangeCandidates",
            }
        )
    if not recommendations:
        recommendations.append(
            {
                "priority": "low",
                "topic": "none",
                "action": (
                    "Явных рисков и точек роста по отзывам и остаткам не выявлено — "
                    "продолжать мониторинг"
                ),
                "codes": [],
                "evidence": "нет сигналов выше порогов",
            }
        )

    summary = (
        f"Отчёт за {window_days} дн. (данные по {anchor.isoformat()}). "
        f"Проанализировано {len(codes)} товаров с продажами. "
        f"Растущих: {len(growing_pool)}, падающих: {len(declining_pool)}, "
        f"критических по остатку: {len(critical_pool)}, "
        f"с негативом: {len(negative_pool)}."
    )

    return {
        "window_days": window_days,
        "current_period": {
            "from": (anchor - timedelta(days=window_days - 1)).isoformat(),
            "to": anchor.isoformat(),
        },
        "previous_period": {
            "from": (anchor - timedelta(days=2 * window_days - 1)).isoformat(),
            "to": (anchor - timedelta(days=window_days)).isoformat(),
        },
        "data_through": anchor.isoformat(),
        "balances_as_of": refreshed_at.isoformat() if refreshed_at else None,
        "checked_products": len(codes),
        "min_units": min_units,
        "critical_days": critical_days,
        "negative_min": negative_min,
        "summary": summary,
        "top_growing": top_growing,
        "top_declining": top_declining,
        "critical_stock": critical_stock,
        "negative_reviews": negative_reviews,
        "recommendations": recommendations,
        "limitations": [
            "Спрос — продажи 1С в штуках (отгрузки учётки); рост/падение отражают "
            "динамику продаж, выручку в рублях считать нельзя",
            "«Рынок»/портфель — собственный ассортимент по продажам 1С, не "
            "категория Ozon/WB и не конкуренты",
            "Остаток — из часового снэпшота 1С ProductBalances (склад учётки), "
            "не FBO маркетплейса; истории остатков нет",
            "Негатив/рейтинг — из отзывов Ozon/WB за текущее окно",
            "Падающие отбираются при базе ≥ min_units в прошлом окне, растущие — "
            "при ≥ min_units в текущем; малые выборки в отчёт не попадают",
            "Топ растущих/падающих ранжируется по абсолютному приросту продаж "
            "(delta), не по сырому проценту: 2000→2500 (+500) выше, чем "
            "1→32 (+3100%); в evidence всегда штуки и процент",
            f"Данные продаж доступны по {anchor.isoformat()} включительно",
        ],
    }


# --- Реестр --------------------------------------------------------------

_TOOL_LIST: list[Tool] = [
    Tool(
        name="searchReviews",
        description=(
            "Найти отзывы в MongoDB (Ozon и Wildberries). "
            "Используй, когда нужно посмотреть конкретные отзывы, рейтинг, "
            "плюсы/минусы или жалобы на товар. Не используй для очереди "
            "«какие отзывы требуют ответа» — для этого reviewsNeedingReply."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Текст для поиска в отзыве, названии товара, плюсах/минусах, бренде."
                    ),
                },
                "source": {
                    "type": "string",
                    "enum": ["ozon", "wildberries"],
                    "description": "Маркетплейс-источник отзывов.",
                },
                "seller_article": {
                    "type": "string",
                    "description": "Артикул продавца (он же код номенклатуры 1С).",
                },
                "product_name": {
                    "type": "string",
                    "description": "Часть названия товара.",
                },
                "min_rating": {
                    "type": "integer",
                    "description": "Минимальная оценка (1–5).",
                },
                "max_rating": {
                    "type": "integer",
                    "description": "Максимальная оценка (1–5).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Сколько отзывов вернуть (1–50, по умолчанию 10).",
                },
            },
            "required": [],
        },
        handler=_search_reviews,
    ),
    Tool(
        name="ProductInformation",
        description=(
            "Получить из 1С УНФ информацию о продукции (номенклатуре): "
            "наименование, GTIN, артикулы Ozon/WB, производитель, состав, "
            "срок годности, условия хранения, СГР, ГОСТ, ТУ и т.д. "
            "Вызывай ТОЛЬКО с кодами номенклатуры. Если пользователь коды не "
            "назвал — не вызывай, сначала спроси номер номенклатуры."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Массив кодов номенклатуры. Обязателен, не оставляй пустым.",
                },
            },
            "required": ["codes"],
        },
        handler=_product_information,
    ),
    Tool(
        name="ProductBalances",
        description=(
            "Получить из 1С УНФ остатки продукции (количество на складе) по "
            "массиву кодов. Вызывай ТОЛЬКО с кодами номенклатуры. Если пользователь "
            "коды не назвал — не вызывай, сначала спроси номер номенклатуры."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Массив кодов номенклатуры. Обязателен, не оставляй пустым.",
                },
            },
            "required": ["codes"],
        },
        handler=_product_balances,
    ),
    Tool(
        name="ProductSales",
        description=(
            "Получить из 1С УНФ продажи продукции за период "
            "(код, наименование, количество). Вызывай, когда спрашивают "
            "продажи из учётки / сколько продали в штуках по 1С. "
            "Вызывай ТОЛЬКО с кодами номенклатуры. Если пользователь коды не "
            "назвал — не вызывай, сначала спроси номер номенклатуры. "
            "Даты передавай, если пользователь их назвал; иначе сервер "
            "возьмёт последние 30 дней. В 1С уходят dateStart/dateEnd "
            "как ГГГГММДД и codes как массив."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Массив кодов номенклатуры. Обязателен, не оставляй пустым.",
                },
                "dateStart": {
                    "type": "string",
                    "description": (
                        "Начало периода, YYYY-MM-DD или YYYYMMDD. "
                        "Если не указано — 29 дней до dateEnd."
                    ),
                },
                "dateEnd": {
                    "type": "string",
                    "description": (
                        "Конец периода, YYYY-MM-DD или YYYYMMDD. "
                        "Если не указано — сегодня."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Сколько позиций вернуть (1–200, по умолчанию 50), "
                        "по убыванию quantity."
                    ),
                },
            },
            "required": ["codes"],
        },
        handler=_product_sales_1c,
    ),
    Tool(
        name="explainSalesDrop",
        description=(
            "Диагностика, почему упали продажи товара: сравнивает продажи 1С "
            "(штуки) за два периода, средний рейтинг отзывов, негатив и текущий "
            "остаток из 1С. Вызывай на «почему упали продажи» / «почему товар "
            "хуже продаётся». "
            "ОБЯЗАТЕЛЬНО: вызывай ТОЛЬКО если пользователь уже назвал номер "
            "(код) номенклатуры (он же seller_article). Если кода нет — сначала "
            "спроси его. Даты не выдумывай: не передавай периоды, если "
            "пользователь их не назвал — сервер возьмёт последние 30 дней данных."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": (
                        "Номер (код) номенклатуры товара в 1С (= seller_article). "
                        "Обязателен. Не выдумывай и не подставляй наугад."
                    ),
                },
                "dateStart": {
                    "type": "string",
                    "description": (
                        "Начало исследуемого периода, YYYY-MM-DD. Передавай ТОЛЬКО "
                        "если пользователь явно назвал даты."
                    ),
                },
                "dateEnd": {
                    "type": "string",
                    "description": (
                        "Конец исследуемого периода, YYYY-MM-DD. Передавай ТОЛЬКО "
                        "если пользователь явно назвал даты."
                    ),
                },
                "compareDateStart": {
                    "type": "string",
                    "description": (
                        "Начало периода сравнения, YYYY-MM-DD. Только если названо."
                    ),
                },
                "compareDateEnd": {
                    "type": "string",
                    "description": (
                        "Конец периода сравнения, YYYY-MM-DD. Только если названо."
                    ),
                },
            },
            "required": ["code"],
        },
        handler=_explain_sales_drop,
    ),
    Tool(
        name="lowStockProducts",
        description=(
            "Какие товары скоро закончатся. Скорость спроса считается по продажам "
            "1С (штуки/день), остаток — из часового снэпшота 1С ProductBalances; "
            "days_of_cover — остаток / скорость продаж. Позиции с НУЛЕВЫМ остатком "
            "исключаются (они уже кончились, а не «заканчиваются»). Возвращает "
            "товары с покрытием ниже порога (below_threshold=true). Если срочных "
            "нет — вернёт ближайшие по запасу. Вызывай на «какие товары "
            "заканчиваются», «что скоро кончится». Коды не нужны. Отвечай по "
            "summary; не выдумывай «нет продаж», если checked_products > 0."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_days": {
                    "type": "integer",
                    "description": (
                        "Окно для расчёта средней скорости, дней (1–180, по умолч. 30)."
                    ),
                },
                "threshold_days": {
                    "type": "number",
                    "description": (
                        "Порог: показывать товары, которых хватит менее чем на "
                        "столько дней (по умолчанию 14)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Сколько товаров вернуть (1–100, по умолчанию 20).",
                },
            },
            "required": [],
        },
        handler=_low_stock_products,
    ),
    Tool(
        name="productionOrder",
        description=(
            "Что заказать в производство. Отбирает то, что РЕАЛЬНО продаётся "
            "(спрос по продажам 1С в штуках), но чей остаток нулевой или "
            "околонулевой (быстро кончается). Остаток — из часового снэпшота 1С; qty = "
            "(срок производства + целевой запас) × скорость − остаток. Вызывай на "
            "«что произвести», «что заказать в производство». Коды не нужны. "
            "Если needed_count>0 — заголовок «Первые N позиций по приоритету:» "
            "(N=returned) и строки «код — имя: рекомендую заказать <qty> шт»; "
            "не пиши «≥». Если needed_count=0 — заказывать нечего. Позиции с "
            "needed=false не называй заказом."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_days": {
                    "type": "integer",
                    "description": "Окно для скорости, дней (1–180, по умолчанию 30).",
                },
                "lead_time_days": {
                    "type": "integer",
                    "description": "Срок производства, дней (1–180, по умолчанию 21).",
                },
                "target_cover_days": {
                    "type": "integer",
                    "description": (
                        "Целевой запас после поступления, дней (1–180, по умолч. 30)."
                    ),
                },
                "near_zero_days": {
                    "type": "number",
                    "description": (
                        "Порог «околонулевого» остатка в днях покрытия: к заказу "
                        "берутся позиции, которых хватит не более чем на столько "
                        "дней (по умолчанию 10)."
                    ),
                },
                "min_units": {
                    "type": "number",
                    "description": (
                        "Минимум продаж (штук) в окне, чтобы считать товар "
                        "«реально продаётся» (по умолчанию 1)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Сколько позиций вернуть (1–100, по умолчанию 20).",
                },
            },
            "required": [],
        },
        handler=_production_order,
    ),
    Tool(
        name="marketOutperformers",
        description=(
            "Какие товары растут быстрее рынка по продажам 1С (штуки). "
            "«Рынок» — весь собственный ассортимент по продажам, не категория "
            "маркетплейса. Сравнивает рост SKU с ростом портфеля за два окна. "
            "Сортирует по абсолютному вкладу (excess_units), не по сырому %: "
            "крупный прирост выше мелкого 1→32 с большой относительной динамикой. "
            "Вызывай на «что растёт быстрее рынка», «какие хиты». Коды не нужны. "
            "Отвечай по summary; позиции с outperforms=false не называй хитами."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_days": {
                    "type": "integer",
                    "description": (
                        "Длина каждого окна сравнения, дней (1–180, по умолчанию 30)."
                    ),
                },
                "min_alpha": {
                    "type": "number",
                    "description": (
                        "Минимальный отрыв от рынка (0.2 = +20 п.п., по умолч. 0.2)."
                    ),
                },
                "min_units": {
                    "type": "number",
                    "description": (
                        "Минимум продаж (штук) в окне, чтобы учитывать SKU "
                        "(по умолчанию 5)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Сколько товаров вернуть (1–100, по умолчанию 20).",
                },
            },
            "required": [],
        },
        handler=_market_outperformers,
    ),
    Tool(
        name="reviewsNeedingReply",
        description=(
            "Какие отзывы требуют реакции: неотвеченные оценки 1–2★ за окно, "
            "отсортированные по срочности (рейтинг, фото/видео, давность). "
            "В каждом отзыве есть source_label (Ozon/Wildberries), "
            "marketplace_sku и product_url — ссылка на карточку товара. "
            "Вызывай на «какие отзывы ответить», «негатив без ответа». "
            "Коды не нужны. Не подменяй searchReviews."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_days": {
                    "type": "integer",
                    "description": (
                        "За сколько дней смотреть отзывы (1–180, по умолчанию 14)."
                    ),
                },
                "max_rating": {
                    "type": "integer",
                    "description": "Максимальная оценка в очереди (1–5, по умолчанию 2).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Сколько отзывов вернуть (1–50, по умолчанию 20).",
                },
            },
            "required": [],
        },
        handler=_reviews_needing_reply,
    ),
    Tool(
        name="priceChangeCandidates",
        description=(
            "Какие товары требуют изменения цены. Без суммы в рублях: только "
            "направление lower/raise по падению продаж 1С (штуки), жалобам "
            "«дорого» в отзывах или росту продаж при высоком рейтинге. Вызывай на "
            "«кому менять цену», «где дорого». Коды не нужны. В каждой позиции "
            "есть seller_article — указывай его в ответе вместе с названием."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_days": {
                    "type": "integer",
                    "description": (
                        "Окно сравнения спроса, дней (1–180, по умолчанию 30)."
                    ),
                },
                "min_units": {
                    "type": "number",
                    "description": (
                        "Минимум продаж (штук) в окне, чтобы учитывать SKU "
                        "(по умолчанию 10)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Сколько товаров вернуть (1–100, по умолчанию 20).",
                },
            },
            "required": [],
        },
        handler=_price_change_candidates,
    ),
    Tool(
        name="managerAnalyticsReport",
        description=(
            "Сводный аналитический отчёт менеджеру одним вызовом. Собирает пять "
            "блоков: топ растущих товаров, топ падающих, товары с критическими "
            "остатками, товары с негативными отзывами и приоритезированные "
            "рекомендации. Спрос — продажи 1С (штуки), остаток — снэпшот 1С, "
            "негатив — отзывы. "
            "Вызывай на «сделай отчёт», «аналитический отчёт», «сводка / дайджест "
            "по ассортименту», «отчёт менеджеру», «общая аналитика», «что "
            "происходит с товарами». Коды не нужны. Не собирай такой отчёт из "
            "отдельных тулов вручную — используй этот. "
            "В ответе оформи 5 разделов заголовками и, где есть данные, списками "
            "«<seller_article> — <имя>: <evidence>»; обязательно перескажи блок "
            "recommendations. Пустые блоки помечай как «сигналов нет». Упомяни "
            "data_through. Не выдумывай выручку в рублях. Топ растущих/падающих "
            "уже отсортирован по абсолютному приросту продаж — не переставляй по %."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_days": {
                    "type": "integer",
                    "description": (
                        "Длина каждого окна сравнения, дней (1–180, по умолчанию 30)."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Сколько позиций в каждом топе (1–50, по умолчанию 10)."
                    ),
                },
                "min_units": {
                    "type": "number",
                    "description": (
                        "Минимум продаж (штук) в окне, чтобы товар попал в "
                        "рост/падение (по умолчанию 5)."
                    ),
                },
                "critical_days": {
                    "type": "number",
                    "description": (
                        "Порог критического остатка в днях покрытия (по умолч. 7)."
                    ),
                },
                "negative_min": {
                    "type": "integer",
                    "description": (
                        "Минимум оценок 1–2★ за окно, чтобы товар попал в блок "
                        "негатива (по умолчанию 2)."
                    ),
                },
            },
            "required": [],
        },
        handler=_manager_analytics_report,
    ),
]

TOOLS: dict[str, Tool] = {tool.name: tool for tool in _TOOL_LIST}


def openai_tool_schemas() -> list[dict[str, Any]]:
    return [tool.to_openai_schema() for tool in _TOOL_LIST]


async def run_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    tool = TOOLS.get(name)
    if tool is None:
        return {"error": f"Неизвестный инструмент: {name}"}
    result = tool.handler(args)
    if inspect.isawaitable(result):
        return await result
    return result
