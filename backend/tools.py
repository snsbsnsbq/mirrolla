"""AI-инструменты (tools), которые LLM может вызывать.

Каждый инструмент описывается JSON-схемой для OpenAI function calling и
имеет Python-реализацию. Реестр `TOOLS` связывает имя инструмента с его
описанием и обработчиком.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from db import sales_collection, serialize_doc
from onec import OneCError, call_function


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


# --- Реализации инструментов ---------------------------------------------


def _escape_regex(value: str) -> str:
    return re.escape(value)


async def _search_sales(args: dict[str, Any]) -> dict[str, Any]:
    """Читает продажи из MongoDB с фильтрами по источнику, рейтингу и тексту."""
    query = str(args.get("query") or "").strip()
    source = str(args.get("source") or "").strip().lower()
    seller_article = str(args.get("seller_article") or "").strip()
    product_name = str(args.get("product_name") or "").strip()
    min_rating = args.get("min_rating")
    max_rating = args.get("max_rating")
    try:
        limit = int(args.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 50))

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
        return {"error": f"Не удалось прочитать продажи из MongoDB: {exc}"}

    return {
        "total": total,
        "returned": len(docs),
        "sales": docs,
    }


# --- Интеграция с 1С УНФ --------------------------------------------------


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


def _walk_products(node: Any) -> list[dict[str, Any]]:
    """Разобрать дерево ProductInformation в плоский список узлов."""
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


def _period_bounds(
    start: date, end: date
) -> tuple[datetime, datetime]:
    start_dt = datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc)
    end_dt = datetime.combine(
        end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
    )
    return start_dt, end_dt


def _resolve_periods(
    args: dict[str, Any],
) -> tuple[date, date, date, date] | dict[str, str]:
    today = date.today()
    date_end = _parse_date(str(args.get("dateEnd") or "")) or today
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
    hyps: list[dict[str, Any]] = []
    if qty_prev <= 0 and qty_now <= 0:
        hyps.append(
            {
                "cause": "no_sales",
                "confidence": "high",
                "evidence": "продаж не было ни в текущем, ни в предыдущем периоде",
            }
        )
        return hyps

    if dropped:
        hyps.append(
            {
                "cause": "sales_drop",
                "confidence": "high",
                "evidence": (
                    f"продажи {qty_prev:g} → {qty_now:g}"
                    + (f" ({delta_pct:g}%)" if delta_pct is not None else "")
                ),
            }
        )
    elif qty_now > qty_prev:
        hyps.append(
            {
                "cause": "sales_grew",
                "confidence": "high",
                "evidence": (
                    f"продажи выросли {qty_prev:g} → {qty_now:g}"
                    + (f" ({delta_pct:g}%)" if delta_pct is not None else "")
                ),
            }
        )
    else:
        hyps.append(
            {
                "cause": "no_drop",
                "confidence": "high",
                "evidence": f"продажи не снизились: {qty_prev:g} → {qty_now:g}",
            }
        )

    if balance is not None:
        if balance <= 0 and qty_prev > 0:
            hyps.append(
                {
                    "cause": "stockout",
                    "confidence": "medium",
                    "evidence": (
                        f"текущий остаток 0 шт при продажах {qty_prev:g} "
                        "в предыдущем периоде (истории остатков нет)"
                    ),
                }
            )
        elif qty_now > 0 and balance < max(qty_now * 0.15, 1):
            hyps.append(
                {
                    "cause": "low_stock",
                    "confidence": "low",
                    "evidence": (
                        f"остаток {balance:g} шт мал относительно текущих "
                        f"продаж {qty_now:g}"
                    ),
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
                    f"доля оценок 1–2 звезды в текущем периоде: {low_share:.0%}"
                ),
            }
        )

    known_causes = {h["cause"] for h in hyps} - {"sales_drop", "sales_grew", "no_drop"}
    if dropped and not known_causes:
        hyps.append(
            {
                "cause": "unknown",
                "confidence": "low",
                "evidence": (
                    "в доступных данных нет явной причины: нет цены, рекламы, "
                    "выдачи и истории остатков"
                ),
            }
        )
    return hyps


async def _product_information(args: dict[str, Any]) -> dict[str, Any]:
    """Информация о продукции из 1С (дерево номенклатуры)."""
    codes = _normalize_codes(args.get("codes"))
    try:
        data = await call_function("ProductInformation", codes)
    except OneCError as exc:
        return {"error": str(exc)}
    return {"count": len(data) if isinstance(data, list) else None, "products": data}


async def _product_balances(args: dict[str, Any]) -> dict[str, Any]:
    """Остатки продукции из 1С."""
    codes = _normalize_codes(args.get("codes"))
    try:
        data = await call_function("ProductBalances", codes)
    except OneCError as exc:
        return {"error": str(exc)}
    return {"count": len(data) if isinstance(data, list) else None, "balances": data}


async def _product_sales_1c(args: dict[str, Any]) -> dict[str, Any]:
    """Продажи продукции из 1С за период."""
    date_start = str(args.get("dateStart") or "").strip()
    date_end = str(args.get("dateEnd") or "").strip()
    if not date_start or not date_end:
        return {"error": "Нужно указать dateStart и dateEnd (формат YYYY-MM-DD)"}
    try:
        payload: dict[str, Any] = {
            "dateStart": _to_onec_date(date_start),
            "dateEnd": _to_onec_date(date_end),
            "codes": _normalize_codes(args.get("codes")),
        }
    except ValueError:
        return {"error": "Даты должны быть в формате YYYY-MM-DD"}
    try:
        data = await call_function("ProductSales", payload)
    except OneCError as exc:
        return {"error": str(exc)}
    return {"count": len(data) if isinstance(data, list) else None, "sales": data}


async def _safe_onec(name: str, payload: Any) -> tuple[Any, str | None]:
    try:
        return await call_function(name, payload), None
    except OneCError as exc:
        return None, str(exc)


async def _explain_sales_drop(args: dict[str, Any]) -> dict[str, Any]:
    """Сравнить продажи товара за два периода и собрать гипотезы причин падения."""
    codes = _normalize_codes(args.get("code")) or _normalize_codes(args.get("codes"))
    if not codes:
        return {
            "error": (
                "Нужен номер номенклатуры товара. Спроси его у пользователя "
                "и вызови инструмент повторно."
            )
        }
    code = codes[0]

    periods = _resolve_periods(args)
    if isinstance(periods, dict):
        return periods
    date_start, date_end, prev_start, prev_end = periods

    sales_now_task = _safe_onec(
        "ProductSales",
        {
            "dateStart": _to_onec_date(date_start),
            "dateEnd": _to_onec_date(date_end),
            "codes": [code],
        },
    )
    sales_prev_task = _safe_onec(
        "ProductSales",
        {
            "dateStart": _to_onec_date(prev_start),
            "dateEnd": _to_onec_date(prev_end),
            "codes": [code],
        },
    )
    balances_task = _safe_onec("ProductBalances", [code])
    info_task = _safe_onec("ProductInformation", [code])

    (sales_now, sales_now_err), (sales_prev, sales_prev_err), (
        balances,
        balances_err,
    ), (info, info_err) = await asyncio.gather(
        sales_now_task, sales_prev_task, balances_task, info_task
    )

    errors: dict[str, str] = {}
    if sales_now_err:
        errors["ProductSales_current"] = sales_now_err
    if sales_prev_err:
        errors["ProductSales_previous"] = sales_prev_err
    if balances_err:
        errors["ProductBalances"] = balances_err
    if info_err:
        errors["ProductInformation"] = info_err
    if sales_now_err and sales_prev_err:
        return {"error": "Не удалось получить продажи из 1С", "details": errors}

    qty_now = sum(_to_float(row.get("quantity")) for row in _find_by_code(sales_now, code))
    qty_prev = sum(
        _to_float(row.get("quantity")) for row in _find_by_code(sales_prev, code)
    )
    balance_rows = _find_by_code(balances, code)
    balance = (
        sum(_to_float(row.get("balance")) for row in balance_rows)
        if balance_rows
        else None
    )
    if balance is None and not balances_err and isinstance(balances, list):
        balance = 0.0

    info_row = next(iter(_find_by_code(info, code)), None)
    sales_row = next(iter(_find_by_code(sales_now, code)), None) or next(
        iter(_find_by_code(sales_prev, code)), None
    )
    product_name = (
        (info_row or {}).get("name")
        or (sales_row or {}).get("name")
        or (balance_rows[0].get("name") if balance_rows else None)
    )
    article_ozon = (info_row or {}).get("articleOzon") or None
    article_wb = (info_row or {}).get("articleWb") or None
    gtin = (info_row or {}).get("gtin") or None

    if qty_prev > 0:
        delta_pct = round((qty_now - qty_prev) / qty_prev * 100, 1)
    elif qty_now > 0:
        delta_pct = 100.0
    else:
        delta_pct = None
    dropped = qty_now < qty_prev

    reviews_block: dict[str, Any] | None = None
    reviews_now_stats: dict[str, Any] | None = None
    reviews_prev_stats: dict[str, Any] | None = None
    or_clauses: list[dict[str, Any]] = []
    for value, fields in (
        (article_ozon, ("seller_article", "marketplace_sku")),
        (article_wb, ("seller_article", "marketplace_sku")),
        (gtin, ("barcode",)),
    ):
        text = str(value).strip() if value else ""
        if not text:
            continue
        for field in fields:
            clause = {field: text}
            if clause not in or_clauses:
                or_clauses.append(clause)
    name_text = str(product_name or "").strip()
    if name_text:
        or_clauses.append(
            {"product_name": {"$regex": _escape_regex(name_text), "$options": "i"}}
        )

    if or_clauses:
        current_from, current_until = _period_bounds(date_start, date_end)
        prev_from, prev_until = _period_bounds(prev_start, prev_end)
        try:
            collection = sales_collection()
            cursor = collection.find(
                {
                    "$or": or_clauses,
                    "published_at": {"$gte": prev_from, "$lt": current_until},
                },
                {"raw": 0},
            )
            docs: list[dict[str, Any]] = []
            async for doc in cursor:
                serialized = serialize_doc(doc)
                if serialized:
                    docs.append(serialized)
        except Exception as exc:  # noqa: BLE001
            reviews_block = {"error": f"Не удалось прочитать отзывы: {exc}"}
        else:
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
                if current_from <= published < current_until:
                    now_docs.append(doc)
                elif prev_from <= published < prev_until:
                    prev_docs.append(doc)
            reviews_now_stats = _review_stats(now_docs)
            reviews_prev_stats = _review_stats(prev_docs)
            reviews_block = {
                "matched_by": [
                    key
                    for key, val in (
                        ("articleOzon", article_ozon),
                        ("articleWb", article_wb),
                        ("gtin", gtin),
                        ("name", name_text or None),
                    )
                    if val
                ],
                "current": reviews_now_stats,
                "previous": reviews_prev_stats,
            }
    else:
        reviews_block = {
            "matched_by": [],
            "note": "Нет артикулов/названия для сопоставления с отзывами маркетплейсов",
        }

    result: dict[str, Any] = {
        "product": {
            "code": code,
            "name": product_name,
            "articleOzon": article_ozon or None,
            "articleWb": article_wb or None,
            "gtin": gtin or None,
        },
        "current_period": {
            "from": date_start.isoformat(),
            "to": date_end.isoformat(),
            "qty": qty_now,
        },
        "previous_period": {
            "from": prev_start.isoformat(),
            "to": prev_end.isoformat(),
            "qty": qty_prev,
        },
        "delta": qty_now - qty_prev,
        "delta_pct": delta_pct,
        "dropped": dropped,
        "balance": balance,
        "reviews": reviews_block,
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
            "Нет истории остатков — неизвестно, был ли out-of-stock в прошлом периоде",
            "Нет данных о цене, рекламе и выдаче на маркетплейсе",
            "Продажи 1С — итог за период без разбивки по дням",
        ],
    }
    if errors:
        result["source_errors"] = errors
    return result


# --- Реестр --------------------------------------------------------------

_TOOL_LIST: list[Tool] = [
    Tool(
        name="searchSales",
        description=(
            "Найти продажи в MongoDB (Ozon и Wildberries). "
            "Используй, когда нужно посмотреть продажи, рейтинг, плюсы/минусы "
            "или жалобы на товар."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Текст для поиска в продаже, названии товара, плюсах/минусах, бренде."
                    ),
                },
                "source": {
                    "type": "string",
                    "enum": ["ozon", "wildberries"],
                    "description": "Маркетплейс-источник продаж.",
                },
                "seller_article": {
                    "type": "string",
                    "description": "Артикул продавца.",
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
                    "description": "Сколько продаж вернуть (1–50, по умолчанию 10).",
                },
            },
            "required": [],
        },
        handler=_search_sales,
    ),
    Tool(
        name="ProductInformation",
        description=(
            "Получить из 1С УНФ информацию о продукции (номенклатуре): "
            "наименование, GTIN, артикулы Ozon/WB, производитель, состав, "
            "срок годности, условия хранения, СГР, ГОСТ, ТУ и т.д. "
            "Если коды не указаны — возвращается всё дерево номенклатуры."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Массив кодов номенклатуры. Пусто — вся продукция деревом."
                    ),
                },
            },
            "required": [],
        },
        handler=_product_information,
    ),
    Tool(
        name="ProductBalances",
        description=(
            "Получить из 1С УНФ остатки продукции (количество на складе). "
            "Если коды не указаны — возвращаются остатки по всей продукции."
        ),
        parameters={
            "type": "object",
            "properties": {
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Массив кодов номенклатуры. Пусто — вся продукция."
                    ),
                },
            },
            "required": [],
        },
        handler=_product_balances,
    ),
    Tool(
        name="ProductSales",
        description=(
            "Получить из 1С УНФ продажи продукции за период "
            "(код, наименование, количество продаж). "
            "Даты обязательны; коды опциональны — пусто означает всю продукцию."
        ),
        parameters={
            "type": "object",
            "properties": {
                "dateStart": {
                    "type": "string",
                    "description": "Дата начала анализа, формат YYYY-MM-DD.",
                },
                "dateEnd": {
                    "type": "string",
                    "description": "Дата окончания анализа, формат YYYY-MM-DD.",
                },
                "codes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Массив кодов номенклатуры. Пусто — вся продукция."
                    ),
                },
            },
            "required": ["dateStart", "dateEnd"],
        },
        handler=_product_sales_1c,
    ),
    Tool(
        name="explainSalesDrop",
        description=(
            "Диагностика, почему снизились продажи товара: сравнивает продажи "
            "из 1С за два периода, текущий остаток и отзывы маркетплейсов. "
            "Вызывай, когда спрашивают «почему упали продажи» / «почему товар "
            "хуже продаётся». "
            "ОБЯЗАТЕЛЬНО: вызывай ТОЛЬКО если пользователь уже назвал номер "
            "(код) номенклатуры. Если кода нет — НЕ вызывай этот инструмент, "
            "сначала спроси номер номенклатуры. "
            "Даты не выдумывай: не передавай dateStart/dateEnd/compareDateStart/"
            "compareDateEnd, если пользователь сам не назвал период."
        ),
        parameters={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": (
                        "Номер (код) номенклатуры товара в 1С. Обязателен. "
                        "Не выдумывай и не подставляй наугад."
                    ),
                },
                "dateStart": {
                    "type": "string",
                    "description": (
                        "Начало исследуемого периода, YYYY-MM-DD. "
                        "Передавай ТОЛЬКО если пользователь явно назвал даты. "
                        "Иначе не указывай параметр — сервер возьмёт последние 30 дней."
                    ),
                },
                "dateEnd": {
                    "type": "string",
                    "description": (
                        "Конец исследуемого периода, YYYY-MM-DD. "
                        "Передавай ТОЛЬКО если пользователь явно назвал даты."
                    ),
                },
                "compareDateStart": {
                    "type": "string",
                    "description": (
                        "Начало периода сравнения, YYYY-MM-DD. "
                        "Передавай ТОЛЬКО если пользователь явно назвал даты сравнения."
                    ),
                },
                "compareDateEnd": {
                    "type": "string",
                    "description": (
                        "Конец периода сравнения, YYYY-MM-DD. "
                        "Передавай ТОЛЬКО если пользователь явно назвал даты сравнения."
                    ),
                },
            },
            "required": ["code"],
        },
        handler=_explain_sales_drop,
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
