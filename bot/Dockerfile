# --- Base image ---
FROM python:3.12-slim

# Настройки Poetry — .venv будет внутри проекта.
# Версия должна совпадать с дефолтом в .github/actions/setup-poetry (там её
# ставит CI) и с той, которой сгенерирован poetry.lock (lock-version 2.1):
# Poetry 1.8 читает такой lock лишь с предупреждением о несовместимости.
ENV POETRY_VERSION=2.5.3 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_CREATE=true \
    POETRY_VIRTUALENVS_IN_PROJECT=true \
    PATH="/vpn_bot/.venv/bin:/vpn_bot/.local/bin:$PATH"

WORKDIR /vpn_bot

# Устанавливаем системные зависимости + docker CLI
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gnupg \
        lsb-release \
    && curl -fsSL https://download.docker.com/linux/debian/gpg | gpg --dearmor -o /usr/share/keyrings/docker.gpg \
    && echo \
        "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker.gpg] \
        https://download.docker.com/linux/debian \
        $(lsb_release -cs) stable" \
        > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends docker-cli \
    && rm -rf /var/lib/apt/lists/*

# Устанавливаем Poetry
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir "poetry==$POETRY_VERSION"

# Копируем декларации зависимостей
COPY pyproject.toml poetry.lock ./

# Устанавливаем зависимости (без dev).
# --no-root: сам vpn-bot как пакет не ставим — на этом шаге в образе лежат
# только pyproject.toml и poetry.lock, а каталога с пакетом и README.md нет.
# Poetry 1.8 ограничивался предупреждением, 2.x на этом падает.
RUN poetry install --without dev --no-root --no-cache

# Копируем проект целиком
COPY bot/ bot/
COPY pyproject.toml poetry.lock app_config.toml app_config.develop.toml ./
COPY shared/ shared/

# Делаем entrypoint исполняемым
RUN chmod +x ./bot/entrypoint.sh

ENTRYPOINT ["./bot/entrypoint.sh"]
