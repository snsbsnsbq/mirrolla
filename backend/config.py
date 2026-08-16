"""Чтение переменных окружения из корневого .env репозитория."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(REPO_ROOT / ".env")

MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    ).split(",")
    if origin.strip()
]

MONGODB_URI = os.getenv(
    "MONGODB_URI",
    "mongodb://mirrolla:change_me@localhost:27017/mirrolla?authSource=admin",
)
MONGO_DB = os.getenv("MONGO_DB", "mirrolla")
MONGO_SALES_COLLECTION = os.getenv("MONGO_SALES_COLLECTION", "sales")
# Коллекция со снэпшотом остатков из 1С (ProductBalances), обновляется по расписанию.
MONGO_BALANCE_COLLECTION = os.getenv("MONGO_BALANCE_COLLECTION", "product_balances")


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


def openai_api_key() -> str | None:
    return os.getenv("OPENAI_API_KEY")


def openai_base_url() -> str | None:
    return os.getenv("OPENAI_BASE_URL")
