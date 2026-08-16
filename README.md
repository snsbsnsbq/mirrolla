# MirrollaAI

Чат-ассистент для работы с отзывами маркетплейсов и остатками 1С.

## Запуск

Нужны [Docker](https://docs.docker.com/get-docker/) и Docker Compose v2.

1. Скопируйте переменные окружения и заполните секреты:

```bash
cp .env.example .env
```

Обязательно укажите `OPENAI_API_KEY` и `MONGO_ROOT_PASSWORD`.

2. Соберите и запустите стек:

```bash
docker compose up -d --build
```

3. Откройте http://localhost:8080

Проверка API: http://localhost:8000/api/health

Остановка: `docker compose down`. Данные MongoDB сохраняются в volume `mirrolla_mongodb_data`.

## Seed отзывов (`seed_bd`)

Скрипт загружает Excel-выгрузки Ozon и Wildberries в коллекцию `sales`.
Запускается **после** `docker compose up`: MongoDB уже слушает `localhost:27017`, URI берётся из `.env`.

Повторный запуск идемпотентен: документы перезаписываются по стабильному `_id`.

1. Положите `.xlsx` в каталог `seed_bd/`. Автопоиск:

   - `озон*.xlsx`, `*ozon*.xlsx`
   - `Отзывы ВБ*.xlsx`, `*wb*.xlsx`

2. Загрузите данные:

```bash
pip install -r seed_bd/requirements.txt
python seed_bd/seed.py
```

Явно указать файлы:

```bash
python seed_bd/seed.py seed_bd/"озон 17.03-16.04.xlsx" seed_bd/"Отзывы ВБ 17.03-17.06.2026.xlsx"
```

Файлы `.xlsx` в git не коммитятся. Схема документов — в [seed_bd/README.md](seed_bd/README.md).

## Сервисы и порты

| Сервис    | URL                     | Описание                           |
|-----------|-------------------------|------------------------------------|
| frontend  | http://localhost:8080   | UI, `/api` проксируется на backend |
| backend   | http://localhost:8000   | FastAPI (`/api/chat`, `/api/health`) |
| mongodb   | localhost:27017         | MongoDB 7                          |

Порты можно переопределить в `.env`: `FRONTEND_PORT`, `BACKEND_PORT`, `MONGO_PORT`.

Если веб-сервис 1С крутится на машине-хосте, в `ONEC_BASE_URL` можно использовать `host.docker.internal`.

## Переменные окружения

См. [.env.example](.env.example). Для контейнера `backend` `MONGODB_URI` подставляется автоматически
(`mongodb://…@mongodb:27017/…`). Значение `MONGODB_URI` из `.env` с `localhost` нужно скрипту `seed_bd`.
