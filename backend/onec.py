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

from typing import Any

import httpx

from config import ONEC_BASE_URL, ONEC_PASSWORD, ONEC_TIMEOUT, ONEC_USER


class OneCError(RuntimeError):
    """Ошибка при обращении к веб-сервису 1С."""


def _base_url() -> str:
    base = (ONEC_BASE_URL or "").strip().rstrip("/")
    if not base:
        raise OneCError(
            "Не задан ONEC_BASE_URL для интеграции с 1С (укажите его в .env)"
        )
    return base


async def call_function(name: str, payload: Any = None) -> Any:
    """Вызвать функцию веб-сервиса 1С и вернуть распарсенный JSON-ответ.

    :param name: имя функции сервиса (например, ``ProductInformation``).
    :param payload: параметр функции (массив кодов или структура). Если
        ``None`` — отправляется пустое тело.
    :raises OneCError: при сетевой ошибке, коде ответа != 2xx или невалидном JSON.
    """
    url = f"{_base_url()}/{name}"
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
        raise OneCError(f"Не удалось связаться с 1С ({url}): {exc}") from exc

    if response.status_code == 401:
        raise OneCError("1С отклонила авторизацию: проверьте ONEC_USER/ONEC_PASSWORD")
    if response.status_code >= 400:
        snippet = response.text[:300]
        raise OneCError(
            f"1С вернула ошибку {response.status_code} для {name}: {snippet}"
        )

    try:
        return response.json()
    except ValueError as exc:
        snippet = response.text[:300]
        raise OneCError(
            f"1С вернула не-JSON ответ для {name}: {snippet}"
        ) from exc
