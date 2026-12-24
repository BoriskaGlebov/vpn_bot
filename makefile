# ==== Makefile для Docker Compose + Alembic + Tests + CI ======================

# -------------------- Основные переменные --------------------
DC ?= docker compose
STAGE ?= develop
SERVICE ?= vpn_bot
DB_SERVICE ?= postgres
ALEMBIC ?= alembic
MSG ?=
PYTHON ?= poetry run python

# Compose файлы
COMPOSE_COMMON = -f docker-compose.common.yml
COMPOSE_DEV    = $(COMPOSE_COMMON) -f docker-compose.develop.yml
COMPOSE_PROD   = $(COMPOSE_COMMON) -f docker-compose.prod.yml
COMPOSE_LOCAL  = $(COMPOSE_COMMON) -f docker-compose.local.yml


# На проде nginx_vpn_bot не поднимается (общий edge-nginx снаружи, см.
# nginx.conf) — сервис спрятан за профилем standalone-nginx, который
# активируем только для local/develop.
ifeq ($(STAGE),prod)
  COMPOSE_FILES = $(COMPOSE_PROD)
  ENV_FILE = .env
  PROFILE_FLAG =
else ifeq ($(STAGE),local)
  COMPOSE_FILES = $(COMPOSE_LOCAL)
  ENV_FILE = .env.local
  PROFILE_FLAG = --profile standalone-nginx
else
  COMPOSE_FILES = $(COMPOSE_DEV)
  ENV_FILE = .env.dev
  # На develop bot/api теперь живут за общим edge-nginx (vps-01, amn-boris.ru,
  # см. nginx_test.conf) — свой standalone-nginx здесь не нужен, как и на prod.
  PROFILE_FLAG =
endif


# ===================== Основные команды =====================

.PHONY: help compose-up compose-down rev rev-up rev-down \
        infra-up infra-down pre-commit ci-checks env-check \
        pytests pytests-integration \
        init-db init-redis run-bot full-up coverage

help:
	@echo ""
	@echo "🧭 Доступные команды Makefile:"
	@echo "────────────────────────────────────────────"
	@echo "  compose-up           — поднять контейнеры (основной compose)"
	@echo "  compose-down         — остановить контейнеры"
	@echo ""
	@echo "  run-bot              — запуск основного бота (bot/main.py)"
	@echo "  run-api              — запуск api сервиса (api/main.py)"
	@echo ""
	@echo "  rev MSG='msg'        — создать новую Alembic ревизию"
	@echo "  rev-up               — применить все миграции"
	@echo "  rev-down             — откатить последнюю миграцию"
	@echo ""
	@echo "  pre-commit           — запустить pre-commit проверки"
	@echo "  ci-checks            — полный набор проверок (как job lint в CI)"
	@echo "  env-check            — сверить .env.example с .env* и с CI"
	@echo "  pytests              — тесты кроме integration (как job test в CI)"
	@echo "  pytests-integration  — только integration (нужен живой BOT_TOKEN)"
	@echo "  coverage             — тесты + HTML-отчёт покрытия (htmlcov/index.html)"
	@echo ""
	@echo "────────────────────────────────────────────"
	@echo "  Stage: $(STAGE)"
	@echo "  Env file: $(ENV_FILE)"
	@echo "  Compose files: $(COMPOSE_FILES)"
	@echo ""


# ===================== Docker Compose =====================

compose-up:
	@echo "🚀 Поднимаем контейнеры..."
	$(DC) $(COMPOSE_FILES) --env-file $(ENV_FILE) $(PROFILE_FLAG) up -d --build

compose-down:
	@echo "🛑 Останавливаем контейнеры..."
	$(DC) $(COMPOSE_FILES) --env-file $(ENV_FILE) $(PROFILE_FLAG) down



# ===================== Alembic =====================

rev:
	@if [ -z "$(MSG)" ]; then echo "❌ Укажи сообщение: make rev MSG='init db'"; exit 1; fi
	$(ALEMBIC) revision -m "$(MSG)" --autogenerate

rev-up:
	@echo "📈 Применяем миграции..."
	$(ALEMBIC) upgrade head

rev-down:
	@echo "📉 Откатываем последнюю миграцию..."
	$(ALEMBIC) downgrade -1


# ===================== Tests & Code Quality =====================

pre-commit:
	@echo "🔧 Запускаем pre-commit hooks..."
	pre-commit run --all-files

# Набор и порядок шагов повторяют job `lint` в .github/workflows/ci.yml —
# при правке одного меняй и второе.
ci-checks: pre-commit
	@echo "🧪 Проверки кода (CI/CD)..."
	poetry run black --check .
	poetry run isort --check-only --profile black .
	poetry run ruff check .
	poetry run ruff format --check .
	poetry run pydocstyle .
	poetry run mypy .
	make env-check
	make pytests
	@echo "✅ Все проверки пройдены!"

# В CI локальных .env* нет, поэтому там скрипт зовётся без --local и сверяет
# шаблон только с переменными из самого workflow.
env-check:
	@echo "🔍 Сверяем .env.example с окружением..."
	poetry run python scripts/check_env_template.py --local



# ===================== Инициализация и запуск =====================
run-bot:
	@echo "🤖 Запускаем бота..."
	$(PYTHON) -m bot.main
run-api: rev-up
	@echo "🤖 Запускаем API сервис..."
	$(PYTHON) -m api.main

# Повторяет job `test` из CI. Раньше здесь шли два прогона по каталогам
# (bot/tests, api/tests) без фильтра по маркерам, то есть локально
# integration-тесты попадали в тот же прогон, а в CI — в отдельный.
pytests:
	@echo "🧪 Запускаем тесты..."
	pytest -vs -m "$(if $(m),$(m),not integration)" .

# Job `integration-test` из CI: ходит в настоящий Telegram API, нужен живой BOT_TOKEN.
pytests-integration:
	@echo "🧪 Интеграционные тесты (нужен настоящий BOT_TOKEN)..."
	pytest -vs -m integration .

coverage:
	@echo "📊 Тесты с отчётом покрытия..."
	poetry run pytest $(if $(m),-m $(m),) --cov=bot --cov=api --cov=shared \
		--cov-report=term-missing:skip-covered --cov-report=html
	@echo "✅ HTML-отчёт: htmlcov/index.html"
