"""Чтение переменных окружения из корневого .env репозитория."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")

MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

MONGODB_URI = os.getenv(
    "MONGODB_URI",
    "mongodb://mirrolla:change_me@localhost:27017/mirrolla?authSource=admin",
)
MONGO_DB = os.getenv("MONGO_DB", "mirrolla")
MONGO_SALES_COLLECTION = os.getenv("MONGO_SALES_COLLECTION", "sales")
# Коллекция со снэпшотом остатков из 1С (ProductBalances), обновляется по расписанию.
MONGO_BALANCE_COLLECTION = os.getenv("MONGO_BALANCE_COLLECTION", "product_balances")
# Коллекция с дневным снэпшотом продаж из 1С (ProductSales): один документ на
# (день, код), нулевые продажи не храним.
MONGO_SALES_SNAPSHOT_COLLECTION = os.getenv(
    "MONGO_SALES_SNAPSHOT_COLLECTION", "product_sales"
)


# --- Интеграция с 1С УНФ (веб-сервис WebAssistant) ---
# Базовый URL сервиса: http://<АдресСервера>/<ИмяWeb>/hs/WebAssistant
ONEC_BASE_URL = os.getenv(
    "ONEC_BASE_URL",
    "http://192.168.201.250/Sklad_Server/hs/WebAssistant",
)
ONEC_USER = os.getenv("ONEC_USER", "WebAssistant")
ONEC_PASSWORD = os.getenv("ONEC_PASSWORD", "WebAssistant")
ONEC_TIMEOUT = 30.0

# Периодичность обновления снэпшота остатков (сек). По умолчанию — раз в час.
try:
    BALANCE_SNAPSHOT_INTERVAL_SEC = int(
        os.getenv("BALANCE_SNAPSHOT_INTERVAL_SEC", "3600")
    )
except ValueError:
    BALANCE_SNAPSHOT_INTERVAL_SEC = 3600

# Глубина снэпшота продаж (дней истории). По умолчанию — 180 дней.
try:
    SALES_SNAPSHOT_DAYS = int(os.getenv("SALES_SNAPSHOT_DAYS", "180"))
except ValueError:
    SALES_SNAPSHOT_DAYS = 180

# Периодичность обновления снэпшота продаж (сек). По умолчанию — раз в сутки.
try:
    SALES_SNAPSHOT_INTERVAL_SEC = int(
        os.getenv("SALES_SNAPSHOT_INTERVAL_SEC", "86400")
    )
except ValueError:
    SALES_SNAPSHOT_INTERVAL_SEC = 86400

# Ограничение параллельных запросов к 1С при наполнении снэпшота продаж.
try:
    SALES_SNAPSHOT_CONCURRENCY = int(os.getenv("SALES_SNAPSHOT_CONCURRENCY", "6"))
except ValueError:
    SALES_SNAPSHOT_CONCURRENCY = 6


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Фоновые снэпшоты (остатки/продажи) пишут в общие коллекции. Для «read-only»
# экземпляра (напр. второй стек этой ветки на другой базе-читалке) их можно
# отключить, чтобы не дублировать нагрузку на 1С и записи в общую БД.
ENABLE_BALANCE_SNAPSHOT = _env_bool("ENABLE_BALANCE_SNAPSHOT", True)
ENABLE_SALES_SNAPSHOT = _env_bool("ENABLE_SALES_SNAPSHOT", True)


def openai_api_key() -> str | None:
    return os.getenv("OPENAI_API_KEY")


def openai_base_url() -> str | None:
    return os.getenv("OPENAI_BASE_URL")
