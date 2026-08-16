"""Снэпшот остатков из 1С (ProductBalances) в MongoDB.

Раз в час фоновая задача дёргает функцию 1С ``ProductBalances`` с пустым телом
(=по всей продукции) и сохраняет остатки в коллекцию снэпшота. Тулы читают
остатки из этого снэпшота, а не ходят в 1С на каждый запрос: это даёт
стабильную картину и снимает нагрузку с УНФ.

Эквивалент вызова:
    curl -X POST '{ONEC_BASE_URL}/ProductBalances' \
         -H 'Content-Type: application/json' -u WebAssistant:WebAssistant --data ''
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from pymongo import UpdateOne

from config import BALANCE_SNAPSHOT_INTERVAL_SEC
from db import balance_collection, balance_meta_collection
from onec import OneCError, call_function

logger = logging.getLogger(__name__)

_META_ID = "product_balances"


def _to_float(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _walk(node: Any) -> list[dict[str, Any]]:
    """Разобрать (возможно вложенный) ответ 1С в плоский список узлов."""
    out: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            out.extend(_walk(item))
        return out
    if not isinstance(node, dict):
        return out
    out.append(node)
    for key in ("children", "items", "products"):
        if key in node:
            out.extend(_walk(node[key]))
    return out


async def refresh_balance_snapshot() -> dict[str, Any]:
    """Забрать все остатки из 1С и переписать снэпшот в MongoDB.

    Возвращает результат операции: ``ok``, ``count`` и ``refreshed_at`` при
    успехе или ``error`` при сбое (снэпшот тогда не трогаем).
    """
    try:
        data = await call_function("ProductBalances", [])
    except OneCError as exc:
        logger.warning("Снэпшот остатков не обновлён (1С недоступна): %s", exc)
        return {"ok": False, "error": str(exc)}

    now = datetime.now(timezone.utc)
    agg: dict[str, dict[str, Any]] = {}
    for row in _walk(data):
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        slot = agg.setdefault(code, {"balance": 0.0, "name": None})
        slot["balance"] += _to_float(row.get("balance"))
        if slot["name"] is None and row.get("name"):
            slot["name"] = str(row.get("name"))

    if not agg:
        # Пустой/битый ответ — не затираем прошлый снэпшот.
        logger.warning("Снэпшот остатков не обновлён: 1С вернула пустой список")
        return {"ok": False, "error": "1С вернула пустой список остатков"}

    coll = balance_collection()
    ops = [
        UpdateOne(
            {"_id": code},
            {
                "$set": {
                    "code": code,
                    "name": slot["name"],
                    "balance": slot["balance"],
                    "refreshed_at": now,
                }
            },
            upsert=True,
        )
        for code, slot in agg.items()
    ]
    await coll.bulk_write(ops, ordered=False)
    # Убрать коды, пропавшие из свежей выгрузки (не обновлены в этот прогон).
    await coll.delete_many({"refreshed_at": {"$lt": now}})
    await balance_meta_collection().update_one(
        {"_id": _META_ID},
        {"$set": {"refreshed_at": now, "count": len(agg)}},
        upsert=True,
    )
    logger.info("Снэпшот остатков обновлён: %d позиций", len(agg))
    return {"ok": True, "count": len(agg), "refreshed_at": now.isoformat()}


async def get_balance_snapshot() -> tuple[dict[str, float], dict[str, str], datetime | None]:
    """Прочитать снэпшот остатков: остаток и имя по коду + время обновления."""
    balance_by_code: dict[str, float] = {}
    name_by_code: dict[str, str] = {}
    cursor = balance_collection().find(
        {}, {"code": 1, "name": 1, "balance": 1}
    )
    async for doc in cursor:
        code = str(doc.get("code") or doc.get("_id") or "").strip()
        if not code:
            continue
        balance_by_code[code] = _to_float(doc.get("balance"))
        if doc.get("name"):
            name_by_code[code] = str(doc.get("name"))
    meta = await balance_meta_collection().find_one({"_id": _META_ID})
    refreshed_at = (meta or {}).get("refreshed_at")
    return balance_by_code, name_by_code, refreshed_at


async def get_balance_snapshot_or_refresh() -> tuple[
    dict[str, float], dict[str, str], datetime | None
]:
    """Снэпшот остатков; если он пуст (первый запуск) — сразу его наполнить."""
    balances, names, refreshed_at = await get_balance_snapshot()
    if balances:
        return balances, names, refreshed_at
    await refresh_balance_snapshot()
    return await get_balance_snapshot()


async def balance_refresh_loop() -> None:
    """Фоновый цикл: обновлять снэпшот раз в ``BALANCE_SNAPSHOT_INTERVAL_SEC``."""
    while True:
        try:
            await refresh_balance_snapshot()
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка в цикле обновления снэпшота остатков")
        await asyncio.sleep(BALANCE_SNAPSHOT_INTERVAL_SEC)
