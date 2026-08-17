"""Наполнение MongoDB дневным снэпшотом продаж из 1С (ProductSales).

Скрипт перебирает последние N дней (по умолчанию 180) и для каждого дня дёргает
веб-сервис 1С ``ProductSales`` за период ``[день; день+1)`` (конец периода
исключительно — запрос за один день). Ненулевые продажи складываются в коллекцию
снэпшота: один документ на пару (день, код). Нулевые продажи не хранятся.

Запуск (после `docker compose up`, MongoDB слушает localhost):
    pip install -r seed_bd/requirements.txt
    python seed_bd/seed_sales.py                 # последние 180 дней
    python seed_bd/seed_sales.py --days 90        # произвольная глубина

Повторный запуск идемпотентен: документы дня перезаписываются по стабильному
``_id`` (``YYYYMMDD:<code>``), устаревшие коды за день удаляются.

Это ручной аналог фоновой задачи backend (`sales_snapshot.py`), которая держит
снэпшот свежим ежедневно.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from pymongo import MongoClient, UpdateOne

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
load_dotenv(REPO_ROOT / ".env")

MONGODB_URI = os.getenv(
    "MONGODB_URI",
    "mongodb://mirrolla:change_me@localhost:27017/mirrolla?authSource=admin",
)
MONGO_DB = os.getenv("MONGO_DB", "mirrolla")
MONGO_COLLECTION = os.getenv("MONGO_SALES_SNAPSHOT_COLLECTION", "product_sales")

ONEC_BASE_URL = os.getenv(
    "ONEC_BASE_URL", "http://192.168.201.250/Sklad_Server/hs/WebAssistant"
)
ONEC_USER = os.getenv("ONEC_USER", "WebAssistant")
ONEC_PASSWORD = os.getenv("ONEC_PASSWORD", "WebAssistant")
ONEC_TIMEOUT = float(os.getenv("ONEC_TIMEOUT", "60"))

DEFAULT_DAYS = int(os.getenv("SALES_SNAPSHOT_DAYS", "180"))
WORKERS = max(1, int(os.getenv("SALES_SNAPSHOT_CONCURRENCY", "6")))
RETRIES = 2
META_ID = "product_sales"


def _day_key(day: date) -> str:
    return day.strftime("%Y%m%d")


def _to_float(value) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def fetch_day(day: date) -> dict[str, dict]:
    """Забрать НЕнулевые продажи за один день ``day`` (период day .. day+1)."""
    payload = json.dumps(
        {"dateStart": _day_key(day), "dateEnd": _day_key(day + timedelta(days=1))}
    ).encode("utf-8")
    token = base64.b64encode(f"{ONEC_USER}:{ONEC_PASSWORD}".encode()).decode()
    url = f"{ONEC_BASE_URL.rstrip('/')}/ProductSales"

    last_err: Exception | None = None
    for attempt in range(RETRIES + 1):
        req = urllib.request.Request(
            url,
            data=payload,
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Basic {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=ONEC_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, ValueError, TimeoutError) as exc:
            last_err = exc
            if attempt >= RETRIES:
                raise
    else:  # pragma: no cover
        raise last_err  # type: ignore[misc]

    rows = data if isinstance(data, list) else []
    out: dict[str, dict] = {}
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


def store_day(collection, day: date, sales: dict[str, dict]) -> int:
    day_dt = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    ops = [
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
        collection.bulk_write(ops, ordered=False)
    keep = [f"{_day_key(day)}:{code}" for code in sales]
    collection.delete_many({"date": day_dt, "_id": {"$nin": keep}})
    return len(ops)


def main(argv) -> int:
    parser = argparse.ArgumentParser(description="Seed снэпшота продаж из 1С")
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"Глубина истории в днях (по умолчанию {DEFAULT_DAYS})",
    )
    args = parser.parse_args(argv)
    days = max(1, args.days)

    today = datetime.now(timezone.utc).date()
    start_day = today - timedelta(days=days - 1)
    day_list = [start_day + timedelta(days=i) for i in range(days)]

    print(f"Подключение к MongoDB: {MONGO_DB}.{MONGO_COLLECTION}", flush=True)
    client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=10000)
    client.admin.command("ping")
    collection = client[MONGO_DB][MONGO_COLLECTION]
    collection.create_index("date")
    collection.create_index("code")

    print(
        f"Наполнение продаж за {start_day}..{today} "
        f"({days} дн., 1С: {ONEC_BASE_URL})",
        flush=True,
    )

    total_written = 0
    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(fetch_day, day): day for day in day_list}
        for fut in as_completed(futures):
            day = futures[fut]
            try:
                sales = fut.result()
            except Exception as exc:  # noqa: BLE001
                print(f"  ! день {day} пропущен: {exc}", flush=True)
                continue
            total_written += store_day(collection, day, sales)
            done += 1
            if done % 10 == 0 or done == days:
                print(f"  ...обработано дней {done}/{days}", flush=True)

    # Подрезать окно снэпшота (на случай уменьшения глубины).
    cutoff = datetime(
        start_day.year, start_day.month, start_day.day, tzinfo=timezone.utc
    )
    pruned = collection.delete_many({"date": {"$lt": cutoff}}).deleted_count

    now = datetime.now(timezone.utc)
    count = collection.count_documents({})
    last_doc = collection.find_one({}, sort=[("date", -1)], projection={"date": 1})
    client[MONGO_DB][f"{MONGO_COLLECTION}_meta"].update_one(
        {"_id": META_ID},
        {
            "$set": {
                "refreshed_at": now,
                "days": days,
                "count": count,
                "last_date": (last_doc or {}).get("date"),
            }
        },
        upsert=True,
    )

    print("\n=== Готово ===", flush=True)
    print(f"Записей продаж:        {total_written}", flush=True)
    print(f"Удалено старых:        {pruned}", flush=True)
    print(f"Всего в коллекции:     {count}", flush=True)
    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
