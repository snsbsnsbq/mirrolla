"""Наполнение MongoDB продажами из выгрузок маркетплейсов (Ozon, Wildberries).

Скрипт читает Excel-файлы (.xlsx), определяет формат по набору колонок,
приводит колонки с общей сущностью к единому виду (унифицированная схема)
и загружает документы в MongoDB.

Запуск:
    python seed_bd/seed.py                 # авто-поиск файлов рядом со скриптом
    python seed_bd/seed.py file1.xlsx ...  # явно указать файлы

Повторный запуск идемпотентен: документы перезаписываются по стабильному _id,
поэтому дубликаты не появляются.
"""

from __future__ import annotations

import glob
import hashlib
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from pymongo import MongoClient, ReplaceOne
from pymongo.errors import BulkWriteError

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
load_dotenv(REPO_ROOT / ".env")

MONGODB_URI = os.getenv(
    "MONGODB_URI",
    "mongodb://mirrolla:change_me@localhost:27017/mirrolla?authSource=admin",
)
MONGO_DB = os.getenv("MONGO_DB", "mirrolla")
MONGO_COLLECTION = os.getenv("MONGO_SALES_COLLECTION", "sales")

BATCH_SIZE = 1000


# ---------------------------------------------------------------------------
# Хелперы приведения типов
# ---------------------------------------------------------------------------
def clean(value):
    """NaN / NaT / пустые строки -> None, иначе значение как есть."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if value is pd.NaT:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def to_str(value):
    value = clean(value)
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def to_int(value):
    value = clean(value)
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def to_dt(value):
    """Приводит дату к timezone-aware datetime (UTC)."""
    value = clean(value)
    if value is None:
        return None
    ts = pd.to_datetime(value, utc=True, errors="coerce")
    if ts is pd.NaT or pd.isna(ts):
        return None
    py = ts.to_pydatetime()
    if py.tzinfo is None:
        py = py.replace(tzinfo=timezone.utc)
    return py


def stable_id(source: str, *parts) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    digest = hashlib.md5(raw.encode("utf-8")).hexdigest()
    return f"{source}:{digest}"


# ---------------------------------------------------------------------------
# Унифицированная схема
# ---------------------------------------------------------------------------
# Общие поля (единый вид) для всех источников:
#   source, review_id, seller_article, marketplace_sku, product_name, brand,
#   rating, review_text, pros, cons, author_name, region, color, size,
#   barcode, published_at, photos_count, videos_count, answers_count,
#   seller_reply, helpful_plus, helpful_minus, order_number, receipt_status,
#   review_status
# Плюс raw — исходная строка для трассируемости.

# Наборы колонок для распознавания формата
OZON_MARKERS = {"Артикул", "SKU", "Название товара", "Оценка", "Дата публикации"}
WB_MARKERS = {"ID отзыва", "Артикул продавца", "Артикул WB", "Количество звезд"}


def detect_source(columns) -> str | None:
    cols = set(columns)
    if WB_MARKERS.issubset(cols):
        return "wildberries"
    if OZON_MARKERS.issubset(cols):
        return "ozon"
    return None


def normalize_ozon(row: dict) -> dict:
    order_number = to_str(row.get("Номер заказа"))
    published_at = to_dt(row.get("Дата публикации"))
    seller_article = to_str(row.get("Артикул"))
    review_text = clean(row.get("Текст отзыва"))
    return {
        "_id": stable_id("ozon", order_number, seller_article, published_at, review_text),
        "source": "ozon",
        "review_id": None,
        "seller_article": seller_article,
        "marketplace_sku": to_str(row.get("SKU")),
        "product_name": clean(row.get("Название товара")),
        "brand": None,
        "rating": to_int(row.get("Оценка")),
        "review_text": review_text,
        "pros": None,
        "cons": None,
        "author_name": None,
        "region": None,
        "color": None,
        "size": None,
        "barcode": None,
        "published_at": published_at,
        "photos_count": to_int(row.get("Количество фото")),
        "videos_count": to_int(row.get("Количество видео")),
        "answers_count": to_int(row.get("Количество ответов на отзыв")),
        "seller_reply": None,
        "helpful_plus": None,
        "helpful_minus": None,
        "order_number": order_number,
        "receipt_status": clean(row.get("Статус получения")),
        "review_status": clean(row.get("Статус отзыва")),
    }


def normalize_wb(row: dict) -> dict:
    review_id = to_str(row.get("ID отзыва"))
    return {
        "_id": stable_id("wb", review_id),
        "source": "wildberries",
        "review_id": review_id,
        "seller_article": to_str(row.get("Артикул продавца")),
        "marketplace_sku": to_str(row.get("Артикул WB")),
        "product_name": None,
        "brand": clean(row.get("Бренд")),
        "rating": to_int(row.get("Количество звезд")),
        "review_text": clean(row.get("Текст отзыва")),
        "pros": clean(row.get("Достоинства")),
        "cons": clean(row.get("Недостатки")),
        "author_name": clean(row.get("Имя")),
        "region": clean(row.get("Регион")),
        "color": clean(row.get("Цвет")),
        "size": to_str(row.get("Размер")),
        "barcode": to_str(row.get("Штрихкод")),
        "published_at": to_dt(row.get("Дата")),
        "photos_count": None,
        "videos_count": None,
        "answers_count": None,
        "seller_reply": clean(row.get("Ответ")),
        "helpful_plus": to_int(row.get("Полезность (количество плюсов)")),
        "helpful_minus": to_int(row.get("Полезность (количество минусов)")),
        "order_number": None,
        "receipt_status": None,
        "review_status": None,
    }


NORMALIZERS = {"ozon": normalize_ozon, "wildberries": normalize_wb}


def iter_docs(path: Path):
    xls = pd.ExcelFile(path)
    for sheet in xls.sheet_names:
        df = pd.read_excel(path, sheet_name=sheet)
        source = detect_source(df.columns)
        if source is None:
            print(f"  ! пропущен лист '{sheet}': неизвестный формат колонок", flush=True)
            continue
        normalize = NORMALIZERS[source]
        raw_cols = list(df.columns)
        print(f"  лист '{sheet}': формат={source}, строк={len(df)}", flush=True)
        # обрабатываем срезами, чтобы не материализовать все строки сразу
        for start in range(0, len(df), BATCH_SIZE):
            chunk = df.iloc[start:start + BATCH_SIZE]
            for record in chunk.to_dict(orient="records"):
                doc = normalize(record)
                doc["raw"] = {c: clean(record.get(c)) for c in raw_cols}
                yield doc


def bulk_upsert(collection, docs):
    ops = [ReplaceOne({"_id": d["_id"]}, d, upsert=True) for d in docs]
    if not ops:
        return 0, 0
    try:
        res = collection.bulk_write(ops, ordered=False)
    except BulkWriteError as exc:
        print("  ! ошибки bulk_write:", exc.details.get("writeErrors", [])[:3], flush=True)
        raise
    return res.upserted_count, res.modified_count


def resolve_files(argv) -> list[Path]:
    if argv:
        return [Path(a).resolve() for a in argv]
    patterns = ["озон*.xlsx", "Отзывы ВБ*.xlsx", "*ozon*.xlsx", "*wb*.xlsx"]
    found: list[Path] = []
    for pattern in patterns:
        found.extend(Path(p) for p in glob.glob(str(SCRIPT_DIR / pattern)))
    seen, unique = set(), []
    for p in found:
        if p not in seen and p.is_file():
            seen.add(p)
            unique.append(p)
    return unique


def main(argv):
    files = resolve_files(argv)
    if not files:
        print("Не найдено ни одного .xlsx файла для загрузки.")
        return 1

    print(f"Подключение к MongoDB: {MONGO_DB}.{MONGO_COLLECTION}", flush=True)
    client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=10000)
    client.admin.command("ping")
    collection = client[MONGO_DB][MONGO_COLLECTION]

    for field in ("source", "seller_article", "marketplace_sku", "rating", "published_at"):
        collection.create_index(field)

    total_up = total_mod = total_docs = 0
    for path in files:
        if not path.is_file():
            print(f"Файл не найден: {path}", flush=True)
            continue
        print(f"\nОбработка: {path.name}", flush=True)
        batch = []
        for doc in iter_docs(path):
            batch.append(doc)
            total_docs += 1
            if len(batch) >= BATCH_SIZE:
                up, mod = bulk_upsert(collection, batch)
                total_up += up
                total_mod += mod
                batch.clear()
                print(f"  ...загружено {total_docs}", flush=True)
        if batch:
            up, mod = bulk_upsert(collection, batch)
            total_up += up
            total_mod += mod

    print("\n=== Готово ===", flush=True)
    print(f"Обработано документов: {total_docs}", flush=True)
    print(f"Добавлено новых:       {total_up}", flush=True)
    print(f"Обновлено существующих: {total_mod}", flush=True)
    print(f"Всего в коллекции:     {collection.count_documents({})}", flush=True)
    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
