"""Асинхронный клиент MongoDB (Motor)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from bson import ObjectId
from motor.motor_asyncio import (
    AsyncIOMotorClient,
    AsyncIOMotorCollection,
    AsyncIOMotorDatabase,
)

from config import (
    MONGO_BALANCE_COLLECTION,
    MONGO_DB,
    MONGO_SALES_COLLECTION,
    MONGO_SALES_SNAPSHOT_COLLECTION,
    MONGODB_URI,
)

_client: AsyncIOMotorClient | None = None


async def connect_mongo() -> None:
    global _client
    if _client is not None:
        return
    _client = AsyncIOMotorClient(MONGODB_URI, serverSelectionTimeoutMS=5000)
    await _client.admin.command("ping")


async def close_mongo() -> None:
    global _client
    if _client is None:
        return
    _client.close()
    _client = None


def get_mongo_client() -> AsyncIOMotorClient:
    if _client is None:
        raise RuntimeError("MongoDB не подключена")
    return _client


def get_db() -> AsyncIOMotorDatabase:
    return get_mongo_client()[MONGO_DB]


def sales_collection() -> AsyncIOMotorCollection:
    return get_db()[MONGO_SALES_COLLECTION]


def balance_collection() -> AsyncIOMotorCollection:
    """Снэпшот остатков по коду номенклатуры (один документ на код)."""
    return get_db()[MONGO_BALANCE_COLLECTION]


def balance_meta_collection() -> AsyncIOMotorCollection:
    """Метаданные снэпшота остатков (время обновления, число позиций)."""
    return get_db()[f"{MONGO_BALANCE_COLLECTION}_meta"]


def sales_snapshot_collection() -> AsyncIOMotorCollection:
    """Дневной снэпшот продаж из 1С (один документ на день+код)."""
    return get_db()[MONGO_SALES_SNAPSHOT_COLLECTION]


def sales_snapshot_meta_collection() -> AsyncIOMotorCollection:
    """Метаданные снэпшота продаж (время обновления, глубина, число позиций)."""
    return get_db()[f"{MONGO_SALES_SNAPSHOT_COLLECTION}_meta"]


def serialize_value(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: serialize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [serialize_value(v) for v in value]
    return value


def serialize_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    if doc is None:
        return None
    return serialize_value(doc)
