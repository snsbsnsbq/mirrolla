"""Дневной снэпшот продаж из 1С (ProductSales) в MongoDB.

Веб-сервис 1С ``ProductSales`` отдаёт итог продаж по каждой номенклатуре за
период ``[dateStart; dateEnd)`` — конец периода ИСКЛЮЧИТЕЛЬНО (запрос с
``dateStart == dateEnd`` возвращает нули; один день = ``day .. day+1``).
Разбивки по дням сервис не даёт, поэтому за дневной детализацией мы дёргаем его
по одному дню.

Снэпшот хранится в коллекции продаж: один документ на пару (день, код)::

    {"_id": "YYYYMMDD:<code>", "date": <utc midnight>, "code": ..., "name": ...,
     "quantity": <float>}

Нулевые/отрицательные продажи не храним. Аналитические тулы читают спрос в
штуках из этого снэпшота, а не из потока отзывов и не ходят в 1С на каждый
запрос.

Эквивалент вызова за один день::

    curl -X POST '{ONEC_BASE_URL}/ProductSales' \
         -H 'Content-Type: application/json' -u WebAssistant:WebAssistant \
         --data '{"dateStart":"20260805","dateEnd":"20260806"}'
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from pymongo import UpdateOne

from config import (
    SALES_SNAPSHOT_CONCURRENCY,
    SALES_SNAPSHOT_DAYS,
    SALES_SNAPSHOT_INTERVAL_SEC,
)
from db import sales_snapshot_collection, sales_snapshot_meta_collection
from onec import OneCError, call_function

logger = logging.getLogger(__name__)

_META_ID = "product_sales"

# Заметка для тулов, когда снэпшот продаж пуст (не наполнен).
NO_SALES_NOTE = (
    "Снэпшот продаж пуст. Наполните его выгрузкой из 1С: "
    "python seed_bd/seed_sales.py (или дождитесь фоновой задачи)."
)


def _to_float(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _utc_midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)


def _day_key(day: date) -> str:
    return day.strftime("%Y%m%d")


async def _fetch_day(day: date) -> dict[str, dict[str, Any]]:
    """Забрать НЕнулевые продажи за один день ``day`` (период day .. day+1)."""
    payload = {
        "dateStart": _day_key(day),
        "dateEnd": _day_key(day + timedelta(days=1)),
    }
    data = await call_function("ProductSales", payload)
    rows = data if isinstance(data, list) else []
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        qty = _to_float(row.get("quantity"))
        if qty <= 0:  # нулевые/отрицательные продажи не храним
            continue
        slot = out.setdefault(code, {"quantity": 0.0, "name": None})
        slot["quantity"] += qty
        if slot["name"] is None and row.get("name"):
            slot["name"] = str(row.get("name"))
    return out


async def _refresh_range(start_day: date, end_day: date) -> tuple[int, int]:
    """Обновить снэпшот за диапазон дней [start_day; end_day] включительно.

    Возвращает (число записанных документов, число охваченных дней). Каждый день
    забирается отдельным запросом (ограничение параллелизма — из конфигурации);
    записи по дню полностью переписываются (устаревшие коды за день удаляются).
    """
    days = [
        start_day + timedelta(days=i)
        for i in range((end_day - start_day).days + 1)
    ]
    if not days:
        return 0, 0

    sem = asyncio.Semaphore(max(1, SALES_SNAPSHOT_CONCURRENCY))
    coll = sales_snapshot_collection()
    written = 0

    async def handle(day: date) -> int:
        async with sem:
            try:
                sales = await _fetch_day(day)
            except OneCError as exc:
                logger.warning("Снэпшот продаж за %s не обновлён: %s", day, exc)
                return 0
        day_dt = _utc_midnight(day)
        ops: list[UpdateOne] = [
            UpdateOne(
                {"_id": f"{_day_key(day)}:{code}"},
                {
                    "$set": {
                        "date": day_dt,
                        "code": code,
                        "name": slot["name"],
                        "quantity": slot["quantity"],
                    }
                },
                upsert=True,
            )
            for code, slot in sales.items()
        ]
        if ops:
            await coll.bulk_write(ops, ordered=False)
        # Убрать коды, пропавшие из свежей выгрузки за этот день (коррекции в 1С).
        keep = [f"{_day_key(day)}:{code}" for code in sales]
        await coll.delete_many({"date": day_dt, "_id": {"$nin": keep}})
        return len(ops)

    results = await asyncio.gather(*(handle(day) for day in days))
    written = sum(results)
    return written, len(days)


async def _ensure_indexes() -> None:
    coll = sales_snapshot_collection()
    await coll.create_index("date")
    await coll.create_index("code")


async def _prune_older_than(cutoff: date) -> int:
    """Удалить продажи старше окна снэпшота (день < cutoff)."""
    res = await sales_snapshot_collection().delete_many(
        {"date": {"$lt": _utc_midnight(cutoff)}}
    )
    return res.deleted_count or 0


async def _update_meta(now: datetime, days: int) -> None:
    coll = sales_snapshot_collection()
    count = await coll.count_documents({})
    last_doc = await coll.find_one({}, sort=[("date", -1)], projection={"date": 1})
    last_date = (last_doc or {}).get("date")
    await sales_snapshot_meta_collection().update_one(
        {"_id": _META_ID},
        {
            "$set": {
                "refreshed_at": now,
                "days": days,
                "count": count,
                "last_date": last_date,
            }
        },
        upsert=True,
    )


async def refresh_sales_snapshot(days: int | None = None) -> dict[str, Any]:
    """Полностью наполнить снэпшот продаж за последние ``days`` дней.

    Это же — «seed»: перебирает каждый день окна и складывает ненулевые продажи.
    Используется при холодном старте и вручную. Возвращает итог операции.
    """
    days = int(days or SALES_SNAPSHOT_DAYS)
    await _ensure_indexes()
    today = datetime.now(timezone.utc).date()
    start_day = today - timedelta(days=days - 1)
    logger.info("Наполнение снэпшота продаж за %s..%s (%d дн.)", start_day, today, days)
    written, covered = await _refresh_range(start_day, today)
    await _prune_older_than(start_day)
    now = datetime.now(timezone.utc)
    await _update_meta(now, days)
    logger.info(
        "Снэпшот продаж наполнен: %d записей за %d дн.", written, covered
    )
    return {
        "ok": True,
        "written": written,
        "days": covered,
        "from": start_day.isoformat(),
        "to": today.isoformat(),
        "refreshed_at": now.isoformat(),
    }


async def refresh_recent_sales(tail_days: int = 3) -> dict[str, Any]:
    """Догрузить недавние дни (новый день + хвост на коррекции) и подрезать окно.

    Быстрый ежедневный проход: не перечитывает все 180 дней, а обновляет диапазон
    от последнего дня в снэпшоте (минус хвост) до сегодня. Если снэпшот пуст —
    делает полное наполнение.
    """
    last = await latest_sales_date()
    if last is None:
        return await refresh_sales_snapshot()

    await _ensure_indexes()
    today = datetime.now(timezone.utc).date()
    window_start = today - timedelta(days=SALES_SNAPSHOT_DAYS - 1)
    start_day = min(last, today) - timedelta(days=max(0, tail_days))
    if start_day < window_start:
        start_day = window_start
    written, covered = await _refresh_range(start_day, today)
    pruned = await _prune_older_than(window_start)
    now = datetime.now(timezone.utc)
    await _update_meta(now, SALES_SNAPSHOT_DAYS)
    logger.info(
        "Снэпшот продаж обновлён: %d записей за %d дн. (удалено старых: %d)",
        written,
        covered,
        pruned,
    )
    return {
        "ok": True,
        "written": written,
        "days": covered,
        "pruned": pruned,
        "from": start_day.isoformat(),
        "to": today.isoformat(),
        "refreshed_at": now.isoformat(),
    }


async def latest_sales_date() -> date | None:
    """Последний день с продажами в снэпшоте — горизонт (отсечка) данных."""
    doc = await sales_snapshot_collection().find_one(
        {}, sort=[("date", -1)], projection={"date": 1}
    )
    day = (doc or {}).get("date")
    if isinstance(day, datetime):
        return day.date()
    return None


async def sales_meta() -> dict[str, Any]:
    return await sales_snapshot_meta_collection().find_one({"_id": _META_ID}) or {}


async def get_sales_demand_by_code(
    start: datetime, end_exclusive: datetime
) -> dict[str, dict[str, Any]]:
    """Продажи в штуках по коду за окно ``[start; end_exclusive)`` из снэпшота.

    Возвращает по каждому коду: ``quantity`` (сумма продаж, шт) и ``name``.
    Коды без продаж в окне в снэпшоте отсутствуют и в выдачу не попадают.
    """
    pipeline: list[dict[str, Any]] = [
        {"$match": {"date": {"$gte": start, "$lt": end_exclusive}}},
        {
            "$group": {
                "_id": "$code",
                "quantity": {"$sum": "$quantity"},
                "name": {"$max": "$name"},
            }
        },
    ]
    out: dict[str, dict[str, Any]] = {}
    try:
        async for doc in sales_snapshot_collection().aggregate(pipeline):
            code = str(doc.get("_id") or "").strip()
            if not code:
                continue
            qty = _to_float(doc.get("quantity"))
            if qty <= 0:
                continue
            out[code] = {"quantity": qty, "name": doc.get("name")}
    except Exception:  # noqa: BLE001
        return {}
    return out


async def get_code_sales(
    code: str, start: datetime, end_exclusive: datetime
) -> float:
    """Сумма продаж (шт) одного кода за окно ``[start; end_exclusive)``."""
    pipeline: list[dict[str, Any]] = [
        {
            "$match": {
                "code": code,
                "date": {"$gte": start, "$lt": end_exclusive},
            }
        },
        {"$group": {"_id": None, "quantity": {"$sum": "$quantity"}}},
    ]
    try:
        async for doc in sales_snapshot_collection().aggregate(pipeline):
            return _to_float(doc.get("quantity"))
    except Exception:  # noqa: BLE001
        return 0.0
    return 0.0


async def sales_refresh_loop() -> None:
    """Фоновый цикл: раз в сутки обновлять снэпшот продаж.

    Первый прогон при пустом снэпшоте наполняет всю историю за
    ``SALES_SNAPSHOT_DAYS`` дней; далее — только недавние дни и подрезка окна.
    """
    while True:
        try:
            await refresh_recent_sales()
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка в цикле обновления снэпшота продаж")
        await asyncio.sleep(SALES_SNAPSHOT_INTERVAL_SEC)


async def _main() -> None:
    """CLI-наполнение снэпшота продаж (seed) из backend-контейнера."""
    import argparse

    from db import close_mongo, connect_mongo

    parser = argparse.ArgumentParser(description="Seed снэпшота продаж из 1С")
    parser.add_argument(
        "--days",
        type=int,
        default=SALES_SNAPSHOT_DAYS,
        help=f"Глубина истории в днях (по умолчанию {SALES_SNAPSHOT_DAYS})",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    await connect_mongo()
    try:
        result = await refresh_sales_snapshot(days=args.days)
        print(result)
    finally:
        await close_mongo()


if __name__ == "__main__":
    asyncio.run(_main())
