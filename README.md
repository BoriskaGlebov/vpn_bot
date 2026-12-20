<p align="center">
  <h1 align="center">VPN Boriska Bot</h1>
  <p align="center">Telegram-бот + внутренний HTTP API для продажи и управления VPN-доступом (Amnezia/WireGuard и Remnawave), подписками, рефералами и MTProto-прокси.</p>
</p>

<p align="center">
  <img alt="CI" src="https://github.com/BoriskaGlebov/vpn_bot/actions/workflows/ci.yml/badge.svg">
  <img alt="Python" src="https://img.shields.io/badge/python-3.12-blue">
  <img alt="Code style" src="https://img.shields.io/badge/code%20style-black-000000">
  <img alt="Types" src="https://img.shields.io/badge/types-mypy-blue">
</p>

---

## Содержание

- [Обзор](#обзор)
- [Архитектура](#архитектура)
- [Технологии](#технологии)
- [Структура репозитория](#структура-репозитория)
- [Требования](#требования)
- [Быстрый старт](#быстрый-старт)
- [Конфигурация](#конфигурация)
  - [Переменные окружения (`.env`)](#переменные-окружения-env)
  - [Не получается войти в админ-панель (SQLAdmin)](#не-получается-войти-в-админ-панель-sqladmin)
  - [Настройки приложения (`app_config*.toml`)](#настройки-приложения-app_configtoml)
  - [Добавить или вывести VPN-ноду](#добавить-или-вывести-vpn-ноду)
  - [Каскад AWG-Router (РФ-вход)](#каскад-awg-router-рф-вход)
- [Запуск](#запуск)
- [Миграции базы данных](#миграции-базы-данных)
- [Тесты и качество кода](#тесты-и-качество-кода)
  - [Матрица версий в CI](#матрица-версий-в-ci)
  - [Сверка `.env.example`](#сверка-envexample)
- [Платежи](#платежи)
- [MTProto-прокси (telemt)](#mtproto-прокси-telemt)
- [Персистентный SSH-agent на деплой-хосте](#персистентный-ssh-agent-на-деплой-хосте)
- [Nginx](#nginx)
- [Эксплуатационные заметки](#эксплуатационные-заметки)
- [Лицензия](#лицензия)

---

## Обзор

Проект решает три связанные задачи одним репозиторием:

- **Продажа VPN-доступа** через Telegram — выдача конфигов Amnezia/WireGuard и подписок Remnawave, лимиты на пользователя, несколько VPN-нод/локаций. Зарубежные локации выдаются каскадом через РФ-вход (обход блокировок РКН) — см. [«Каскад AWG-Router»](#каскад-awg-router-рф-вход).
- **Подписки и монетизация** — тарифы (стандарт/премиум/founder), триал-период, оплата картой через платёжный шлюз (Platega) или вручную администратором, реферальная программа с бонусами.
- **MTProto-прокси** (telemt) как дополнительный продукт для тех же пользователей.

Технически это два независимо разворачиваемых FastAPI-приложения (bot-сервис и api-сервис) плюс общий код в `shared/`.

## Архитектура

| | `bot/` | `api/` |
|---|---|---|
| Что это | Telegram-бот на **aiogram 3**, обёрнутый в FastAPI (webhook/polling) | Внутренний HTTP API + админ-панель **SQLAdmin** |
| Кто вызывает | Telegram, платёжный шлюз (webhook) | Только `bot/` (по HTTP, с общим секретом) |
| БД | Не имеет прямого доступа к БД | Единственный сервис, работающий с PostgreSQL напрямую |
| Порт / root path | `8088` / `/bot` | `8089` / `/api` |
| Swagger | `http://localhost:8088/bot/docs` | `http://localhost:8089/api/docs` |
| Health-check | `GET /bot/health` | `GET /api/health` |
| Точка входа | `bot/main.py` | `api/main.py` |

Слои внутри каждого фичевого модуля выдержаны единообразно:

- **`bot/<feature>/`**: `router.py` (хендлеры aiogram) → `services.py` (бизнес-логика) → `adapter.py` (HTTP-вызовы к `api/` через `bot/integrations/api_client.py`) → `schemas.py`.
  Процесс `bot/` никогда не обращается к Postgres напрямую — только через `api/`.
- **`api/<feature>/`**: `router.py` (FastAPI-роуты) → `services.py` → `dao.py` (SQLAlchemy, наследует `api/core/dao/base.py`) → `models.py` (ORM) → `schemas.py` → `admin.py` (SQLAdmin-представление).

Composition root бота — `bot/core/container.py` (`Container`): здесь собираются общий `RedisClient`/`APIClient`, адаптеры и сервисы, которые затем передаются роутерам в `lifespan` (`bot/main.py`).

`shared/` — код, используемый обоими сервисами: загрузка конфигурации (`shared/config/`), интерфейсы Redis/HTTPX-клиентов (`shared/interfaces/`), общие enum'ы.

`ai_service/` и `bot/ai/` — заготовки под AI/LLM-функциональность (Yandex AI Studio + LangChain + pgvector), на данный момент в основном отключены/не завершены и не участвуют в рабочем флоу.

## Технологии

- **Python 3.12**, [Poetry](https://python-poetry.org/) — управление зависимостями
- **aiogram 3** — Telegram-бот
- **FastAPI** + **Uvicorn** — оба HTTP-сервиса
- **SQLAlchemy 2 (async)** + **Alembic** — доступ к БД и миграции
- **PostgreSQL** — основная БД
- **Redis** — кэш, блокировки, хранение временных сообщений/состояний
- **SQLAdmin** — админ-панель поверх `api/`
- **APScheduler** — плановая проверка подписок (истечение, удаление конфигов)
- **httpx** — HTTP-клиент для вызовов `bot/` → `api/` и к внешним сервисам (панель Remnawave, платёжный шлюз)
- **loguru** — логирование
- **pytest / pytest-asyncio / pytest-cov** — тесты и покрытие
- **black, isort, ruff, mypy, pydocstyle, pre-commit** — статический анализ и стиль кода
- **Docker / Docker Compose** — развёртывание

## Структура репозитория

```
vpn_bot/
├── bot/                  # Telegram-бот + FastAPI (webhook/polling)
│   ├── payment/          # Провайдеры оплаты (Platega), вебхук платежей
│   ├── subscription/     # Подписки, тарифы
│   ├── vpn/               # Amnezia/WireGuard + Remnawave интеграции
│   ├── referrals/         # Реферальная программа
│   ├── scheduler/         # Ежедневная проверка подписок (cron)
│   ├── admin/, users/, news/, help/, ...
│   ├── core/               # Container (DI), конфигурация, фильтры
│   ├── integrations/       # APIClient — HTTP-клиент к api/
│   └── tests/{unit,integration}/
├── api/                   # Внутренний API + SQLAdmin
│   ├── payment/, subscription/, vpn/, referrals/, users/, scheduler/, admin/, news/
│   ├── core/               # BaseDAO, конфигурация, middleware, exception handlers
│   ├── migrations/         # Alembic (несмотря на alembic.ini рядом с корнем — ревизии лежат здесь)
│   └── tests/unit/
├── shared/                 # Общий код bot/ и api/
│   ├── config/              # Загрузка настроек (toml + .env)
│   ├── interfaces/          # Абстракции Redis/HTTPX-клиентов
│   └── enums/
├── ai_service/, bot/ai/     # AI/LLM-заготовки (WIP, в основном отключены)
├── telemt-config/           # Конфигурация MTProto-прокси (telemt)
├── app_config.toml,
│   app_config.develop.toml,
│   app_config.local.toml    # Несекретные настройки приложения (см. "Конфигурация")
├── .env.example              # Шаблон секретов
├── docker-compose.*.yml      # common / develop / local / prod
├── nginx.conf, nginx_test.conf
├── makefile                  # Частые команды (см. ниже)
└── pyproject.toml, ruff.toml, pytest.ini, alembic.ini
```

## Требования

- Python 3.12 — та же версия, что в образах (`python:3.12-slim` в `bot/Dockerfile` и `api/Dockerfile`)
- Poetry 2.5.3 — зафиксирована как `POETRY_VERSION` в обоих Dockerfile и как дефолт `poetry-version` в `.github/actions/setup-poetry`; CI блокирующей ячейкой проверяет ровно эту пару. `poetry.lock` сгенерирован ею (`lock-version = "2.1"`), под более старой Poetry его не перегенерировать
- PostgreSQL 14+
- Redis 6+
- (опционально) S3-совместимое хранилище — для медиа справки (например, Yandex Object Storage)
- Docker + Docker Compose — для развёртывания через контейнеры

> В `docker-compose.*.yml` этого репозитория **нет** сервисов Postgres/Redis — они подключаются как внешние (либо локально установлены, либо подняты отдельным compose-стеком в тех же Docker-сетях `infrastructure_net`/`shared_net`).

## Быстрый старт

```bash
git clone git@github.com:BoriskaGlebov/vpn_bot.git
cd vpn_bot

# Зависимости (pyproject.toml в режиме package-mode = false — корневой проект
# не ставится, флаг --no-root не нужен)
poetry install --with dev        # с dev-инструментами (тесты, линтеры)
# poetry install --without dev   # только рантайм, для прод-образа

# Секреты — скопировать шаблон
cp .env.example .env
# Заполнить BOT_TOKEN, DB_PASSWORD, REDIS_PASSWORD, INTERNAL_API_SECRET и т.д. — см. ниже

# Несекретные настройки — свериться с app_config.toml / app_config.develop.toml
# (хосты VPN-нод, тарифы, лимиты и пр.) и поправить под своё окружение

# Миграции
alembic upgrade head    # или: make rev-up

# Запуск обоих сервисов (в двух терминалах). Именно через -m: оба main.py
# используют абсолютные импорты (bot.*, api.*), а `python bot/main.py` кладёт
# в sys.path сам каталог bot/ и падает с ModuleNotFoundError: No module named 'bot'.
python -m bot.main      # http://localhost:8088/bot/docs  (или make run-bot)
python -m api.main      # http://localhost:8089/api/docs  (или make run-api)
```

Либо через Docker Compose — см. [«Запуск»](#запуск).

## Конфигурация

Настройки собираются `pydantic-settings` из **двух источников**, и это важно не путать:

1. **`.env` / `.env.dev` / `.env.local`** — только секреты и то, что меняется от инстанса к инстансу (токены, пароли, ключи API). Более специфичный файл переопределяет более общий. Актуальный список — в `.env.example`.
2. **`app_config.toml` / `app_config.develop.toml`** — все остальные настройки: хосты VPN-нод, тарифы, лимиты, cron-расписание, уровни логирования и т.д. Переменная `STAGE` выбирает **ровно один** из этих файлов как полный конфиг окружения — `app_config.toml` при `STAGE=prod` (по умолчанию), иначе `app_config.develop.toml`. Это разные физические окружения (разные сервера, учётные данные, VPN-ноды), поэтому файлы не объединяются между собой: настройка, добавленная только в `app_config.toml`, на develop не появляется сама по себе. Поверх выбранного файла, независимо от `STAGE`, всегда дополнительно мёрджится `app_config.local.toml`, если он существует, — это личные оверрайды разработчика.

Незнакомые ключи в `.env`-файлах молча игнорируются (`extra="ignore"`).

> **Локально `STAGE` переменной окружения не переключается.** `.env.dev` и `.env.local`
> читаются с `override=True` (так и нужно для секретов: более специфичный файл побеждает),
> и `STAGE` попадает под то же правило — `STAGE=prod python bot/main.py` на машине
> разработчика всё равно загрузит develop-конфиг. Чтобы посмотреть другую стадию: править
> `STAGE` в `.env.local` либо читать TOML напрямую (`tomllib`), минуя загрузчик. На серверах
> этого эффекта нет: CI кладёт на каждый хост ровно один dotenv (`.env` на проде, `.env.dev`
> на develop), в образ `.env*` не копируется, а переменные приходят в контейнер от
> `env_file` в compose — перетирать `STAGE` там нечем (см. закрытую #429).

### Переменные окружения (`.env`)

| Группа | Переменные | Назначение |
|---|---|---|
| Stage | `STAGE` | `prod` → `app_config.toml`; любое другое значение (`develop`, `local` и т.д.) → `app_config.develop.toml`. `app_config.local.toml` мёрджится поверх выбранного файла независимо от `STAGE` |
| Core / Bot | `BOT_TOKEN` | Токен Telegram-бота |
| Telemt | `TELEMT_SECRET_HELLO` | Секрет MTProto-прокси |
| Remnawave | `REMNAWAVE_TOKEN` | Bearer-токен панели Remnawave (хост/порт/squads/`tier_map` — в `app_config*.toml`, `[remnawave]`; обязателен при `[remnawave] enabled=true`) |
| Remnawave | `REMNAWAVE_EXTRA_HEADERS` | Доп. заголовки к запросам панели (JSON-объект) — байпас forward-auth reverse-proxy перед панелью (TinyAuth). Необязательно; значение — валидный JSON (**пустая строка ломает старт** — если не нужен, не задавай переменную или `{}`) |
| AWG-Router (каскад) | `AWGR_PASSWORD` | Пароль панели AWG-Router на РФ-входе (адрес/префикс/выходы — в `app_config*.toml`, `[awgr]`). **Обязателен при `[awgr] enabled=true`**: с пустым значением настройки не проходят валидацию и сервис не стартует — см. [«Каскад AWG-Router»](#каскад-awg-router-рф-вход) |
| AWG-Router (каскад) | `AWGR_TOTP_SECRET` | base32-секрет TOTP панели. Нужен, только если на панели включена двухфакторная проверка; пустой — бот логинится одним паролем. Если 2FA включена, а секрет не задан, панель отвечает `need_code`, и бот поднимает ошибку настройки, а не пытается повторять запрос |
| Database | `DB_PASSWORD` | Пароль PostgreSQL (хост/порт/юзер/имя БД — в `app_config*.toml`, `[db]`) |
| Redis | `REDIS_PASSWORD` | Пароль Redis (хост/порт/БД — в `app_config*.toml`, `[redis]`) |
| Object Storage | `ACCESS_KEY`, `SECRET_KEY` | Доступ к S3-совместимому бакету для медиа справки |
| Backup | `BACKUP_ENCRYPTION_KEY` | Fernet-ключ шифрования бэкапов конфигов VPN-контейнеров (`backup.sh` → `bot/vpn/utils/backup_containers.py`) перед загрузкой в S3; генерируется один раз `Fernet.generate_key()` |
| AI (опционально) | `SECRET_KEY_AI`, `YANDEX_FOLDER_ID` | Yandex AI Studio; актуально только при локальной разработке AI-части |
| API service | `SESSION_SECRET` | Ключ сессий админ-панели (SQLAdmin). Обязателен — без значения по умолчанию, `api/` не поднимется без него |
| API service | `ADMIN_PANEL_USER`, `ADMIN_PANEL_PASSWORD_HASH` | Логин и хеш пароля входа в SQLAdmin — отдельные от учётных данных PostgreSQL (см. [«Не получается войти в админ-панель»](#не-получается-войти-в-админ-панель-sqladmin)) |
| API service | ~~`SKIP_INIT` / `SKIP_AI_INIT` / `ACCESS_KEY_AI`~~ | **Ни одно из имён код не читает** (`grep -rn "skip_init\|SKIP_AI_INIT\|ACCESS_KEY_AI" --include="*.py"` пуст). Из `.github/workflows/ci.yml` удалены — задавать не нужно. Расхождения такого рода ловит `make env-check` |
| Платежи | `MERCHANT_ID`, `API_KEY` | Учётные данные платёжного шлюза (Platega) |
| Internal | `INTERNAL_API_SECRET` | Общий секрет для запросов `bot/` → `api/` (заголовок `X-Internal-Secret`). Обязателен — без значения по умолчанию, `api/` не поднимется без него; значение должно совпадать с тем, что использует `bot/` |
| Internal (api → bot) | `BOT_INTERNAL_API_KEY` | Ключ обратного канала `api/` → `bot/` (заголовок `X-API-Key`, эндпоинты `bot/internal/router.py`, сейчас `POST /internal/vpn/revoke` — отзыв доступа конфига на нодах; `api/` сам к панелям не ходит). Одно значение в окружении обоих сервисов. Необязателен: пустой ключ выключает канал (бот отвечает 403, клиент в `api/` не шлёт запросов) — закрыто по умолчанию. Адрес бота для `api/` — `BotChannelSettings` (`api/core/config.py`, по умолчанию `vpn_bot:8088`) |

### Не получается войти в админ-панель (SQLAdmin)

Логин и пароль входа в SQLAdmin (`/api/admin`) не связаны с учётными данными
PostgreSQL — это отдельная пара `ADMIN_PANEL_USER` / `ADMIN_PANEL_PASSWORD_HASH`
(см. `api/users/auth_admin.py`). Хеш — не bcrypt и не «обычный» sha256, а
PBKDF2-HMAC-SHA256 собственного формата: `pbkdf2_sha256.<iterations>.<salt_b64>.<hash_b64>`.

Если вход не проходит ни с каким паролем — почти наверняка `ADMIN_PANEL_PASSWORD_HASH`
не задан: по умолчанию это пустая строка, и при пустом хеше `login()` всегда
возвращает `False` (fail-closed), независимо от введённого пароля.

Чтобы задать или пересоздать пароль:

```bash
poetry run python -c "from api.users.auth_admin import hash_password; print(hash_password('НОВЫЙ_ПАРОЛЬ'))"
```

Команда выводит строку вида `pbkdf2_sha256.310000.<salt>.<hash>` — её целиком
(без кавычек) нужно положить в переменную `ADMIN_PANEL_PASSWORD_HASH` там, где
реально запущен сервис `api/`:

- локально — в `.env`/`.env.local`, заодно проверить `ADMIN_PANEL_USER`
  (по умолчанию `admin`);
- на деплое — в GitHub Secret, из которого заполняется `env_file` для Docker
  Compose. Разделитель полей хеша — `.`, а не `$`: Compose интерполирует
  `$VAR`/`${VAR}` внутри значений из `env_file`, и при разделителе `$` часть
  хеша после каждого `$` тихо обрезалась бы до пустой строки.

После изменения переменной сервис `api/` нужно перезапустить — pydantic-settings
читает `.env`/окружение только при старте процесса.

### Настройки приложения (`app_config*.toml`)

Основные секции (см. `app_config.toml` как образец, значения — примеры):

```toml
[core]
max_configs_per_user = 10
admin_ids = [123456789]           # Telegram ID администраторов
logger_level_stdout = "INFO"
timezone = "Europe/Moscow"        # IANA-имя; settings.core.tzinfo вместо datetime.UTC везде в bot/ и api/

[bot]
base_site = "https://example.com/bot"
use_polling = false               # false → вебхук на base_site/webhook

[scheduler]
cron_hour = 8                     # прод: ежедневная проверка подписок в 08:00
cron_minute = 0

[pricing]
price_map = { 1 = 149, 3 = 399, 6 = 749, 12 = 1390, 7 = 0 }         # стандарт
price_map_premium = { 1 = 249, 3 = 699, 6 = 1290, 12 = 2490, 7 = 0 }
price_map_founder = { 1 = 199, 3 = 549, 6 = 1049, 12 = 1990, 7 = 0 }

[payment]
gateway_commission_rates = [0.11, 0.12]   # известные надбавки, которые Platega перекладывает на клиента сверх цены — сверка суммы вебхука проверяет их все

[api]
url = "api"
port = 8089

[vpn.nodes.<name>]                # одна секция на каждую VPN-ноду/локацию
host = "vpn.example.com"
username = "vpn_user"
container = "amnezia-awg2"
use_local = true                  # true — бот и VPN на одном сервере
location_prefix = "XX"            # показывается пользователю на кнопке (не <name>)
flag = "🏳️"
country = "Страна (Город)"        # полное название для текста сообщений и колонки «Страна» в админке
premium = false                   # true — нода только для премиум-подписчиков
enabled = true                    # false — кнопки этой локации в боте нет, нода остаётся в конфиге
cascade_exit = "GERMANY"          # опционально: выдавать конфиг этой локации каскадом через
                                  # панель AWG-Router (см. [awgr] ниже). Имя выхода из панели,
                                  # имя его интерфейса (awgr5) или внутренний id (u1a2b3c).
                                  # Не задан — прежняя прямая выдача по SSH в контейнер ноды

[vpn.nodes.<name>.proxy]          # опционально — MTProto-прокси на этой ноде
prefix = "proxy-example"
container = "telemt"
port = 443

[vpn.legacy_nodes.<name>]         # опционально, по умолчанию секции нет: нужна, только если
location_prefix = "XX"            # [vpn.nodes.<name>] удалена, но в БД остались VPNConfig
flag = "🏳️"                       # с её node_name — админке нужно показать их страну.
country = "Страна (Город)"        # Только отображение, без хостов и учётных данных

[remnawave]                       # опционально — одна панель Remnawave на всю установку
api_url = "remnawave-panel.example.com"
api_port = 443
api_scheme = "https"
api_prefix = "/api"
enabled = true                    # false или отсутствие секции — бот стартует без Remnawave
protocols = ["vless_reality_tcp", "vless_reality_xhttp"]
                                  # протоколы, раскатанные на серверах панели — пишутся
                                  # в VPNConfig.protocol при выдаче подписки. Панель про них
                                  # не спрашиваем: лишний запрос ради поля для отображения

[remnawave.squads]                # наборы internal squad панели по уровню доступа;
standard = ["<uuid>"]             # UUID берутся из самой панели (Internal Squads)
premium = ["<uuid>", "<uuid>"]
founder = ["<uuid>", "<uuid>"]
admin = ["<uuid>"]                # канареечный набор для admin_ids, см. tier_map ниже

[remnawave.tier_map]              # SubscriptionType → ключ в [remnawave.squads]
trial = "standard"                # обязаны быть замаплены ВСЕ типы подписки,
standard = "standard"             # иначе настройки не пройдут валидацию на старте
premium = "premium"
founder = "founder"
ultimate = "premium"
admin = "admin"                   # обязателен: админы из core.admin_ids получают этот
                                  # набор вместо своего тарифа

[awgr]                            # опционально — панель AWG-Router на РФ-входе (каскад)
api_url = "panel.example.ru"      # все четыре поля читаются из строки браузера, которой
api_port = 2737                   # открываете панель: https://panel.example.ru:2737/<base_path>/
api_scheme = "https"
base_path = "<secret-path>"       # PANEL_BASE_PATH самой панели; под ним живут ВСЕ её адреса
client_host = "ru.example.ru"     # адрес РФ-входа в конфигах клиентов — домен, а не IP, чтобы
                                  # смена IP сервера не ломала выданные конфиги. Обязан быть
                                  # среди адресов панели («Сервер» → адрес для клиентов либо
                                  # дополнительные), сверяется на старте бота
entry_node = "ru"                 # ключ ноды в [vpn.nodes], на которой стоит панель
enabled = true                    # false или отсутствие секции — каскада нет, кнопки локаций
                                  # работают прямым путём по SSH

[awgr.tier_exits]                 # опционально — группы выходов кнопки «RU авто»: панель сама
standard = ["GERMANY"]            # распределяет клиента между выходами его тарифа. Пустая
premium = ["GERMANY", "SOFIA"]    # секция (или её отсутствие) — кнопки «RU авто» нет

[awgr.tier_map]                   # SubscriptionType → ключ в [awgr.tier_exits]; обязаны быть
trial = "standard"                # замаплены ВСЕ типы подписки, иначе настройки не пройдут
standard = "standard"             # валидацию на старте
premium = "premium"
founder = "premium"
ultimate = "premium"
admin = "premium"                 # админы из core.admin_ids получают этот набор вместо тарифа

[db]
host = "postgres"
port = 5432
user = "vpn_user"
database = "vpn_boriska_db"

[redis]
host = "redis"
port = 6379
db = 0
default_expire = 43200            # секунд, 12 часов

[bucket]
bucket_name = "vpn-bot-images"
prefix = "media/"
endpoint_url = "https://storage.yandexcloud.net"

[ai]
model_name = "intfloat/multilingual-e5-small"
embedding_dim = 256
normalize = true
```

### Добавить или вывести VPN-ноду

Правится только конфиг — в коде никаких карт `нода → страна/флаг` нет (#441).

**Добавить ноду:**

1. Завести секцию `[vpn.nodes.<name>]` в `app_config.toml` (прод) и/или
   `app_config.develop.toml` (develop) — файлы не объединяются между собой, нода появится
   только там, куда её добавили.
2. Заполнить отображение: `location_prefix`, `flag`, `country`. Без них падает
   `api/tests/unit/test_vpn_locations_config.py` — это и есть напоминание.
3. Если на ноде поднят MTProto-прокси — добавить `[vpn.nodes.<name>.proxy]`.
4. Если ключ ноды лежал в `[vpn.legacy_nodes]` — убрать его оттуда: страна не должна
   задаваться дважды, пересечение секций тоже проверяется тестом.

Код править не нужно: `standard_nodes()`/`premium_nodes()` и отображение локации
собираются из конфига.

**Вывести ноду из эксплуатации:** удалить секцию `[vpn.nodes.<name>]`. Если выданные по
этой ноде `VPNConfig` остаются в БД (например, чистка отложена) — перенести ключ в
`[vpn.legacy_nodes.<name>]`, оставив только `location_prefix`, `flag`, `country`, иначе
админка покажет у таких записей прочерк вместо страны. Если конфиги удаляются вместе с
нодой, секция не нужна — так и сделано сейчас, она пуста.

### Каскад AWG-Router (РФ-вход)

РКН блокирует прямые подключения к зарубежным нодам, поэтому локации выдаются **каскадом**:
клиент подключается к РФ-входу, а панель [AWG-Router](https://github.com/r-slashslash/AWG-Router)
на нём уводит его трафик на выход (exit) в нужной стране.

```
клиент ──AmneziaWG──▶ РФ-вход (vps09, панель AWG-Router) ──туннель выхода──▶ нода страны ──▶ интернет
```

Маршрут задаётся **на панели для конкретного клиента**, по его публичному ключу: подсети для
этого не нужны и не используются — в правилах панели вообще нет условия «от какого клиента»,
только «куда» и «через что».

Две кнопки на разных механизмах:

| Кнопка | Что прописывается клиенту на панели | Кто выбирает страну |
|---|---|---|
| Локация (DE, SOF, …) | `outbound = up:<выход>` из `cascade_exit` ноды | пользователь, страна фиксирована |
| «🇷🇺 AmneziaRU авто» | личное правило «весь интернет → группа выходов тарифа» (`[awgr.tier_exits]`) | балансировщик панели: по загрузке выходов, с уводом с упавшего |

**Как завести выход и подключить локацию:**

1. В панели создать выход: его конфигом служит обычный клиентский `.conf`, выпущенный на
   ноде этой страны. Запомнить имя выхода.
2. Прописать это имя в `cascade_exit` соответствующей `[vpn.nodes.<name>]`. Принимаются имя
   из панели, имя интерфейса (`awgr5`) и внутренний id (`u1a2b3c`) — имя читаемее.
3. Перезапустить бота и посмотреть лог: на старте он сверяет все `cascade_exit` и группы
   `[awgr.tier_exits]` с реальными выходами панели. Опечатка в имени видна сразу
   (`Каскад: выход 'SOFIAрр' ... не подтверждён панелью`), а не у первого пользователя.
   То же самое без перезапуска — `python -m scripts.awgr_exits`.

**Адрес РФ-входа в конфигах.** В `Endpoint` выданных конфигов должен стоять домен, а не IP,
иначе смена IP сервера сломает все выданные конфиги. Домен задаётся в `[awgr] client_host`,
но принять его обязана и сама панель: он должен быть выбран как адрес для клиентов либо
добавлен в «Сервер → Дополнительные адреса». Бот сверяет это на старте и пишет в лог, что
именно нужно поправить.

**Российский трафик остаётся в России — настраивается в панели, а не в боте.** В
«Маршрутизации» нужны правила с выходом **«Напрямую»** (трафик уходит с самого РФ-входа),
стоящие **выше** правил со страной выхода: панель проверяет правила сверху вниз и
останавливается на первом совпавшем. Готовый набор даёт кнопка «Применить для России» —
она заводит список сетей страны (`kind: country`, id списка равен коду страны) и список зон
`.ru/.su/.рф` с российским DNS. Сети и домены в одном правиле не смешиваются, поэтому
правил получается два.

Дальше бот разбирается сам, и два режима наследуют **разные** подмножества общих правил —
это продуктовое решение, а не деталь реализации:

| | Кнопка локации (Польша, Болгария, …) | Кнопка «🇷🇺 AmneziaRU авто» |
|---|---|---|
| Страну выбрал | пользователь | балансировщик панели по тарифу |
| «Напрямую» и «блок» (RU-сегмент) | наследуются | наследуются |
| Точечные правила со страной («эти домены — через Болгарию») | **не наследуются** | наследуются |
| Весь остальной трафик | выход выбранной страны | группа выходов тарифа |

Смысл различия: взявший Польшу должен получать **весь** зарубежный трафик через Польшу —
иначе он выбирал страну зря. Если страна для конкретного сервиса важна (нейросети и прочее
с привязкой к региону), пользователь берёт кнопку этой страны. Если не важна — берёт «RU
авто», и тогда распределением и точечными исключениями распоряжается администратор.

Собственные правила клиента вытесняют общие целиком, поэтому оба режима работают на своих
правилах (`rules_mode: custom`), а бот копирует в них нужное подмножество. Копия снимается в
момент выдачи: правка общих правил доедет до уже выданных конфигов при следующей оплате
(пересборка группы) или при выдаче нового конфига.

Своим DNS правила (поле у правила по доменам) панель резолвит **через выход этого же
правила** — то есть «домены Болгарии резолвит болгарский DNS» выражается. А вот к правилу
«весь трафик» DNS не прицепить: панель принимает `dns` только у правил по доменам, и у
клиента в конфиге одна строка `DNS =`.

**Прямой путь никуда не делся.** `cascade_exit` у ноды — это и есть переключатель: задан —
локация идёт через панель, не задан — прежняя прямая выдача по SSH в контейнер ноды. Путь
сохранён намеренно, как резерв на случай недоступности панели (#458). Удаление выданного
конфига всегда идёт тем путём, которым он был выдан (по `VPNConfig.backend`), а не текущими
настройками — иначе, переключив ноду на каскад, вы оставили бы ранее выданные конфиги без
отзыва доступа.

**Если панель управляет тем же контейнером, что и нода.** AWG-Router по умолчанию
подхватывает контейнер `amnezia-awg2` на своём хосте. Если на этот же контейнер указывает
`[vpn.nodes.<name>]`, то пиры, созданные ботом по SSH, панель видит как клиентов «как у
всех» и ведёт по своим общим правилам — «прямым» такой конфиг остаётся только по способу
выдачи. Поэтому у РФ-входа своя кнопка локации не нужна: доступ к нему даёт «RU авто», а
нода остаётся в конфиге с `enabled = false` ради `entry_node` и удаления старых конфигов.

## Запуск

**Локально (без Docker)** — см. [«Быстрый старт»](#быстрый-старт). При `USE_POLLING=false` (или `use_polling = false` в toml) бот выставляет вебхук на `base_site/webhook`; при `true` — снимает вебхук и переходит на polling.

**Docker Compose** (рекомендуется для прод/staging):

```bash
# develop
docker compose -f docker-compose.develop.yml --env-file .env.dev up -d --build
docker compose -f docker-compose.develop.yml down

# prod
docker compose -f docker-compose.prod.yml --env-file .env up -d --build
```

Через `makefile` те же команды короче (используют переменную `STAGE`, по умолчанию `develop`):

```bash
make compose-up            # STAGE=develop by default
make compose-up STAGE=prod
make compose-down
```

Compose-файлы поднимают `vpn_bot` (bot-сервис), `api` и `nginx_vpn_bot`; Postgres/Redis подключаются как внешние сервисы через Docker-сети `infrastructure_net`/`shared_net`.

## Миграции базы данных

Несмотря на то, что `alembic.ini` лежит в корне репозитория, `script_location` указывает на `api/migrations` — это единственное место, где реально хранятся ревизии.

```bash
alembic upgrade head                       # применить все миграции
alembic revision --autogenerate -m "msg"   # создать новую ревизию

# то же через make
make rev-up
make rev MSG="add new column"
make rev-down                              # откатить последнюю
```

## Тесты и качество кода

```bash
pytest -q                                          # весь набор (bot/tests + api/tests)
pytest bot/tests/unit/test_vpn_service.py           # один файл
pytest -m vpn                                       # по маркеру (см. pytest.ini)
make pytests                                        # всё кроме integration (как job test в CI)
make pytests-integration                            # только integration — ходят в живой Telegram API

make coverage                                       # тесты + отчёт покрытия
# -> терминал (term-missing) + htmlcov/index.html
```

Маркеры (`pytest.ini`): `admin`, `dao`, `dialogs`, `help`, `middleware`, `subscription`, `users`, `utils`, `vpn`, `bot`, `integration`, `referrals`, `news`, `info`.

Стиль и типы — зеркалируют CI (`.github/workflows/ci.yml`) и pre-commit:

```bash
poetry run black --check .
poetry run isort --check-only --profile black .
poetry run ruff check .
poetry run ruff format --check .
poetry run pydocstyle .
poetry run mypy .
poetry run python scripts/check_env_template.py

make pre-commit      # pre-commit run --all-files
make env-check       # сверить .env.example с локальными .env* и с CI
make ci-checks       # весь набор проверок + тесты одной командой
```

`ruff.toml`/`[tool.mypy]` в `pyproject.toml` исключают из проверок `*/migrations/*`, `bot/tests/` и `api/tests/` — остальной код, включая `bot/vpn/utils/`, проверяется обоими. Коды и исключения pydocstyle — в `[tool.pydocstyle]` в `pyproject.toml` (единый источник для pre-commit и CI).

### Матрица версий в CI

Job `lint` гоняется на трёх ячейках, из которых блокирующая — одна:

| Python | Poetry | Блокирует | Зачем |
|---|---|---|---|
| 3.12 | 2.5.3 | да | ровно то, что крутится в контейнерах (`python:3.12-slim` + `POETRY_VERSION` из Dockerfile) и на хосте (Ubuntu 24.04 → Python 3.12) |
| 3.12 | latest | нет | `poetry.lock` сгенерирован уже Poetry 2.x (`lock-version = 2.1`), так что ломаться может пара «новый poetry / старый формат» |
| 3.14 | latest | нет | Python 3.14 — дефолт в Ubuntu 26.04 LTS; чтобы переезд на новый сервер не стал сюрпризом, но и не блокировал сегодняшний деплой |

Неблокирующие ячейки помечены `continue-on-error: true` — они краснеют в логе, но
не держат `test` и деплой.

### Сверка `.env.example`

Сами `.env*` в git не лежат, поэтому шаблон легко разъезжается с боевым окружением.
`scripts/check_env_template.py` сверяет `.env.example` с переменными, которые видно
в репозитории: что CI пишет в `.env`/`.env.dev` при деплое и что передаёт тестовым
джобам. С флагом `--local` (так зовёт `make env-check`) добавляет к сверке локальные
`.env`, `.env.dev`, `.env.local`, `.env.test`. Если переменная нужна в шаблоне
намеренно, но нигде не задаётся (как `TELEMT_SECRET_HELLO`, который читает не
приложение, а контейнер telemt), — её место в словаре `TEMPLATE_ONLY` внутри скрипта.

## Платежи

Оплата подписки картой идёт через провайдера **Platega** (`bot/payment/providers/platega.py`, интерфейс `BasePaymentProvider`). Поток:

1. `bot/subscription/` создаёт транзакцию (`api/payment`) и получает от Platega ссылку на оплату.
2. Platega шлёт результат на `POST /payment-webhook` (`bot/payment/router.py`) — подпись проверяется по заголовкам `X-MerchantId`/`X-Secret` (`PlategaProvider.verify_webhook`, сравнение constant-time).
3. `PaymentWebhookService` разбирает событие и вызывает подтверждение/отмену на `api/` (эндпоинты `api/payment/router.py` под `POST /payment/transaction/webhook/{confirm,cancel}` — защищены отдельным заголовком `X-Internal-Secret`, так как у вебхука нет Telegram-контекста пользователя).
4. При успехе продлевается подписка в БД и Remnawave-конфиги на панели (срок `expireAt` + squad'ы под новый тариф), начисляется реферальный бонус приглашавшему (если применимо). Ошибка панели не откатывает прошедшую оплату — только логируется.

Подтверждение администратором вручную (перевод не через платёжный шлюз) идёт отдельным путём — `POST /payment/transaction/admin/confirm`.

## MTProto-прокси (telemt)

Вместо socks5 используется MTProto-прокси на базе [telemt](https://github.com/An0nX/telemt-docker) (образ `whn0thacked/telemt-docker`, сервис `telemt` в `docker-compose.prod.yml`).

Подготовка конфигурации на сервере:

```bash
mkdir -p ./telemt-config
touch ./telemt-config/telemt.toml
chmod 777 ./telemt-config
chmod 666 ./telemt-config/telemt.toml

# секрет (16 байт / 32 hex-символа) — подставить в telemt.toml
openssl rand -hex 16
```

Заполните `telemt.toml` по документации upstream-репозитория и запустите через нужный `docker-compose.*.yml` — volume `./telemt-config` уже смонтирован в сервис.

Замечания по продакшну:
- Убедитесь, что контейнер имеет доступ к публичному порту прокси (обычно 443).
- Если у сервера два публичных IP и нужно обслуживать оба через один nginx — запускайте nginx в `network_mode: host` (или эквиваленте), иначе он будет видеть только один IP.

## Персистентный SSH-agent на деплой-хосте

Бот подключается к удалённым VPN-нодам (`use_local = false` в `[vpn.nodes.<name>]`, см. [«Настройки приложения»](#настройки-приложения-app_configtoml)) по SSH через `asyncssh` с `agent_forwarding=True` (`bot/vpn/utils/amnezia_wg.py`, `docker_ssh_client.py`, `mtproto.py`). Сокет ssh-agent пробрасывается в контейнер бота с хоста (`docker-compose.develop.yml`/`docker-compose.prod.yml`: `$SSH_AUTH_SOCK:/ssh-agent`).

**Зачем нужна отдельная настройка хоста.** Раньше ssh-agent поднимался ad-hoc прямо внутри SSH-скрипта деплоя в CI (`eval $(ssh-agent)`) — такой процесс живёт на случайном временном пути и не переживает рестарт контейнера бота или ребут сервера, поэтому ключи «терялись» и приходилось заново гонять деплой через CI, чтобы их добавить. Решение — постоянный ssh-agent на хосте с **фиксированным** путём сокета, поднимаемый через systemd и не зависящий от того, когда в последний раз запускался деплой.

### Предусловия

| Хост | Пользователь | Путь репозитория | SSH-ключи (без passphrase) |
|---|---|---|---|
| develop (vps-01, amn-boris.ru) | `prod_server` | `/opt/vpn_bot` | `~/.ssh/xray_boriska` (main-нода — `use_local`, отдельный ключ не нужен) |
| prod (vps-05, boris-guard.pro) | `vpn_user` | `/opt/vpn_bot` | `~/.ssh/vps05-to-vps02`, `~/.ssh/vps05-to-vps03`, `~/.ssh/vps05-to-vps04` |

Единый формат имён ключей: `<src>-to-<dst>` (приватный) / `<src>-to-<dst>.pub` (публичный),
комментарий в `.pub` — `<src>-><dst>`, например `vps05-to-vps02` / `vps05->vps02`.

Ключи должны быть **без passphrase** — автозагрузка ключей при старте агента (`ExecStartPost` в unit-файле) выполняется неинтерактивно; ключ с паролем будет молча пропущен и не подхватится после ребута до ручного `ssh-add`.

### Установка (один раз на каждом хосте)

Выполняется от имени деплой-пользователя (`prod_server` / `vpn_user`), не root:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/ssh-agent.service ~/.config/systemd/user/ssh-agent.service
# отредактировать в скопированном файле обе строки ExecStartPost — подставить
# пути к ключам конкретного хоста (см. таблицу выше)

systemctl --user daemon-reload
systemctl --user enable --now ssh-agent.service
```

Затем от root (или через `sudo`) — обязательно, иначе агент не переживёт отсутствие активной SSH-сессии:

```bash
sudo loginctl enable-linger <username>   # prod_server или vpn_user
```

Проверка, что ключи подхватились:

```bash
SSH_AUTH_SOCK=/run/user/$(id -u)/ssh-agent.socket ssh-add -l
```

### Проверка после ребута

Один раз стоит явно перезагрузить хост и убедиться, что агент поднимается сам, без участия CI и без интерактивного логина:

```bash
sudo reboot
# после того как хост снова доступен:
ssh <user>@<host> 'systemctl --user status ssh-agent.service && SSH_AUTH_SOCK=/run/user/$(id -u)/ssh-agent.socket ssh-add -l'
```

### Troubleshooting

- Логи агента: `journalctl --user -u ssh-agent.service`.
- Если `loginctl enable-linger` недоступен на конкретном хосте (редкие hardened-конфигурации) — запасной вариант: тот же unit, но system-level (`/etc/systemd/system/ssh-agent-<user>.service` с `User=<username>` и явным `RuntimeDirectory=`), который не зависит от PAM-сессий, но требует root для установки и изменения.
- CI (`.github/workflows/ci.yml`, jobs `deploy_develop`/`deploy_prod`) ожидает сокет строго по пути `/run/user/$(id -u)/ssh-agent.socket` и завершится с понятной ошибкой, если персистентный агент не поднят — в этом случае проверить `systemctl --user status ssh-agent.service` на соответствующем хосте.

## Nginx

`nginx.conf` (prod, vps-05/boris-guard.pro) и `nginx_test.conf` (develop, vps-01/amn-boris.ru) —
это НЕ полноценные nginx.conf, а conf.d-фрагменты для общего edge-nginx
(boriska_guard_infra, roles/nginx_edge), уже поднятого на обоих хостах через ansible.
CI (`deploy_prod`/`deploy_develop`) кладёт нужный файл на сервер в
`/opt/nginx-edge/conf.d/vpn-bot.conf` и перезагружает `nginx_edge`. Для чистой
локальной разработки (`docker-compose.local.yml`, `STAGE=local`) используется
отдельный `nginx_local.conf` — полноценный standalone nginx.conf со своим TLS.

## Эксплуатационные заметки

<details>
<summary>Лимит конфигов AmneziaWG выше 256 (по умолчанию WireGuard ограничен подсетью /24)</summary>

```bash
Address = 10.8.0.1/16
# перезапуск wg
wg-quick down /opt/amnezia/awg/awg0.conf 2>/dev/null
wg-quick up /opt/amnezia/awg/awg0.conf

# очищаем старые правила
iptables -F
iptables -t nat -F

# разрешаем туннель
iptables -A INPUT -i wg0 -j ACCEPT
iptables -A OUTPUT -o wg0 -j ACCEPT
iptables -A FORWARD -i wg0 -j ACCEPT
iptables -A FORWARD -m state --state ESTABLISHED,RELATED -j ACCEPT

# FORWARD + NAT для новой подсети (интерфейсы — под ваш сервер)
iptables -A FORWARD -i wg0 -o eth0 -s 10.8.0.0/16 -j ACCEPT
iptables -A FORWARD -i wg0 -o eth1 -s 10.8.0.0/16 -j ACCEPT
iptables -t nat -A POSTROUTING -s 10.8.0.0/16 -o eth0 -j MASQUERADE
iptables -t nat -A POSTROUTING -s 10.8.0.0/16 -o eth1 -j MASQUERADE
```
</details>

<details>
<summary>3proxy — файл пользователей для прокси-сервера</summary>

`users.txt`:
```
proxy_user:CL:j88WSiGkjVdbLWxZ
```

В `3proxy.cfg` подключить его:
```
users $/usr/local/3proxy/conf/users.txt
```
</details>

<details>
<summary>Установка PyTorch (нужен для AI-части) — нестандартный индекс пакетов</summary>

```bash
poetry run pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cpu
```
</details>

## Лицензия

В репозитории нет файла `LICENSE` — лицензия формально не определена, проект по умолчанию закрытый (all rights reserved). Если планируется открыть код — добавьте `LICENSE` и обновите этот раздел.
