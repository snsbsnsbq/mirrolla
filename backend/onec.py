"""HTTP-клиент интеграции с 1С УНФ.

Обращается к веб-сервису `WebAssistant`, опубликованному на сервере УНФ.
Каждая функция сервиса вызывается по адресу `{ONEC_BASE_URL}/{ИмяФункции}`
методом POST с JSON-телом-параметром и Basic-авторизацией.

Функции сервиса:
- ``ProductInformation`` — информация о продукции (дерево номенклатуры);
- ``ProductBalances``    — остатки продукции;
- ``ProductSales``       — продажи продукции за период.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from config import ONEC_BASE_URL, ONEC_PASSWORD, ONEC_TIMEOUT, ONEC_USER

# Ретраи при транзиентных сбоях 1С (сеть/таймаут/5xx/429/не-JSON).
# ONEC_RETRIES — число повторных попыток сверх первой (0 = без ретраев).
ONEC_RETRIES = 2
# Базовая пауза между попытками (экспоненциальный backoff), секунды.
ONEC_RETRY_BACKOFF = 0.5


class OneCError(RuntimeError):
    """Ошибка при обращении к веб-сервису 1С."""


def _base_url() -> str:
    base = (ONEC_BASE_URL or "").strip().rstrip("/")
    if not base:
        raise OneCError(
            "Не задан ONEC_BASE_URL для интеграции с 1С (укажите его в .env)"
        )
    return base


class _RetryableOneCError(OneCError):
    """Транзиентная ошибка 1С — имеет смысл повторить запрос."""


async def _attempt(url: str, name: str, payload: Any) -> Any:
    """Одна попытка вызова. Транзиентные сбои поднимают _RetryableOneCError."""
    auth = (ONEC_USER or "", ONEC_PASSWORD or "")
    try:
        async with httpx.AsyncClient(timeout=ONEC_TIMEOUT) as client:
            response = await client.post(
                url,
                json=payload if payload is not None else [],
                auth=auth,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        # Сеть/таймаут/обрыв — транзиентно, повторяем.
        raise _RetryableOneCError(f"Не удалось связаться с 1С ({url}): {exc}") from exc

    if response.status_code == 401:
        # Ошибка авторизации не лечится повтором.
        raise OneCError("1С отклонила авторизацию: проверьте ONEC_USER/ONEC_PASSWORD")
    if response.status_code == 429 or response.status_code >= 500:
        snippet = response.text[:300]
        raise _RetryableOneCError(
            f"1С вернула ошибку {response.status_code} для {name}: {snippet}"
        )
    if response.status_code >= 400:
        # Прочие 4xx — клиентские, повтор не поможет.
        snippet = response.text[:300]
        raise OneCError(
            f"1С вернула ошибку {response.status_code} для {name}: {snippet}"
        )

    try:
        return response.json()
    except ValueError as exc:
        # Пустой/не-JSON ответ часто отдаёт прокси при перегрузке — повторяем.
        snippet = response.text[:300]
        raise _RetryableOneCError(
            f"1С вернула не-JSON ответ для {name}: {snippet}"
        ) from exc


async def call_function(name: str, payload: Any = None) -> Any:
    """Вызвать функцию веб-сервиса 1С и вернуть распарсенный JSON-ответ.

    Транзиентные сбои (сеть, таймаут, 5xx, 429, не-JSON) повторяются до
    ``ONEC_RETRIES`` раз с экспоненциальным backoff (``ONEC_RETRY_BACKOFF``).
    Ошибки авторизации и прочие 4xx не повторяются.

    :param name: имя функции сервиса (например, ``ProductInformation``).
    :param payload: параметр функции (массив кодов или структура). Если
        ``None`` — отправляется пустое тело.
    :raises OneCError: при сетевой ошибке, коде ответа != 2xx или невалидном JSON.
    """
    url = f"{_base_url()}/{name}"
    last_exc: OneCError | None = None
    for attempt in range(ONEC_RETRIES + 1):
        try:
            return await _attempt(url, name, payload)
        except _RetryableOneCError as exc:
            last_exc = exc
            if attempt >= ONEC_RETRIES:
                break
            await asyncio.sleep(ONEC_RETRY_BACKOFF * (2 ** attempt))
        # Нетранзиентные OneCError пробрасываются из _attempt без повтора.
    raise last_exc if last_exc is not None else OneCError(
        f"Не удалось выполнить запрос к 1С для {name}"
    )
