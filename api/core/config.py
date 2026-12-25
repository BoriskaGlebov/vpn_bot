import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pydantic import Field, SecretStr, field_validator, model_validator

from shared.config.app_config import (
    SettingsApp,
    SettingsCommon,
    load_toml_config,
)
from shared.config.db_config import PostgresSettings
from shared.config.logger_config import LoggerConfig
from shared.vpn.locations import REMNAWAVE_NODE, NodeDisplay, extract_node_display

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class BotChannelSettings(SettingsCommon):
    """Настройки внутреннего канала api → bot.

    api/ не ходит к VPN-панелям/нодам сам — команды для них он отправляет
    боту (см. `api/bot_channel/client.py`).

    Attributes
        url (str): Хост бота во внутренней сети.
        port (int): Порт FastAPI-приложения бота.
        api_key (SecretStr): Ключ в заголовке X-API-Key (env
            `BOT_INTERNAL_API_KEY`, должен совпадать со значением бота).
            Обязательный — отсутствие или пустое значение приводит к ошибке
            при старте приложения.
        timeout (float): Таймаут ответа бота, сек. Отзыв доступа ходит на
            ноды по SSH/HTTPS, поэтому заметно больше обычного.
        connect_timeout (float): Таймаут установки соединения, сек.

    """

    url: str = "vpn_bot"
    port: int = 8088
    api_key: SecretStr = Field(
        validation_alias="BOT_INTERNAL_API_KEY",
    )
    timeout: float = 60.0
    connect_timeout: float = 3.0

    @field_validator("api_key", mode="after")
    @classmethod
    def _require_non_empty(cls, v: SecretStr) -> SecretStr:
        """Запрещает пустое значение ключа."""
        if not v.get_secret_value():
            raise ValueError("BOT_INTERNAL_API_KEY не может быть пустым")
        return v


class SettingsAPI(SettingsCommon):
    """Конфигурация API-сервиса.

    Расширяет базовые настройки приложения (`SettingsCommon`) параметрами,
    специфичными для FastAPI-сервиса, и агрегирует конфигурации
    других подсистем (ядро приложения и база данных).

    Attributes
        core (SettingsApp):
            Основные настройки приложения (бизнес-логика, бот, прокси и т.д.).

        db (PostgresSettings):
            Конфигурация подключения к PostgreSQL базе данных.
            Включает параметры подключения и формирование URL.



        session_secret (SecretStr):
            Секретный ключ для подписи сессий (например, cookies или JWT).
            Обязателен — без значения по умолчанию: это единственная защита
            сессий SQLAdmin, отсутствие переменной должно останавливать
            запуск, а не подменяться константой.

        internal_api_secret (SecretStr):
            Общий секрет, которым бот подписывает запросы к api/
            (заголовок X-Internal-Secret). Без него X-Telegram-Id
            не принимается во внимание — см. AuthMiddleware. Обязателен —
            без значения по умолчанию по той же причине, что и выше: это
            единственная проверка доступа к api/.

        bot_channel (BotChannelSettings):
            Внутренний канал api → bot (адрес бота и ключ X-API-Key).

        admin_panel_user (str):
            Логин админ-панели SQLAdmin — отдельный от учётных данных БД.

        admin_panel_password_hash (SecretStr):
            Хеш пароля админ-панели (формат `pbkdf2_sha256.<iterations>.<salt>.<hash>`,
            см. `api.users.auth_admin.hash_password`). Разделитель — "." а не "$":
            значение проходит через GitHub Secret -> bash heredoc в деплое ->
            Docker Compose env_file, а Compose интерполирует "$VAR" внутри
            env_file-значений, из-за чего "$"-разделитель молча обрезал хеш в
            продакшене. Пустое значение по умолчанию —
            вход в панель отключён, пока хеш не задан явно.

        vpn_node_names (frozenset[str]):
            Имена всех VPN-нод из секции `[vpn.nodes]` конфига. Заполняется
            автоматически через `model_validator` из raw toml-словаря до того,
            как `extra="ignore"` отбрасывает ключ `vpn`. Используется для
            валидации `node_name` в `ExpenseService` (через
            `expense_node_names`). Пустое значение означает, что секция
            `[vpn.nodes]` не задана (тесты, локальный минимальный конфиг) — в
            таком случае валидация пропускается.

        vpn_node_display (dict[str, NodeDisplay]):
            Отображение нод (флаг, страна, префикс) из секций `[vpn.nodes]` и
            `[vpn.legacy_nodes]` того же конфига. Заполняется тем же
            `model_validator`, что и `vpn_node_names`. Используется для
            колонки «Страна» в админке (`api/vpn/locations.py`) — раньше флаг
            и страна были продублированы картами в коде (#441).

        cascade_entry_node (str | None):
            Имя входной ноды каскада из `[awgr] entry_node` того же конфига.
            Конфиги режима «RU авто» хранятся с `node_name = RU_AUTO_NODE`, но
            физически живут на этой ноде, поэтому в разрезе расходов по нодам
            (#472) они засчитываются ей. Без этого вход каскада показывал бы
            ноль абонентов при полной стоимости и попадал в список
            простаивающих серверов. `None` — каскад в конфиге не описан.

    """

    core: SettingsApp = Field(default_factory=SettingsApp)
    db: PostgresSettings = Field(default_factory=PostgresSettings)

    session_secret: SecretStr
    internal_api_secret: SecretStr
    bot_channel: BotChannelSettings = Field(default_factory=BotChannelSettings)

    admin_panel_user: str = "admin"
    admin_panel_password_hash: SecretStr = SecretStr("")
    vpn_node_names: frozenset[str] = frozenset()
    vpn_node_display: dict[str, NodeDisplay] = {}
    cascade_entry_node: str | None = None

    @property
    def expense_node_names(self) -> frozenset[str]:
        """Имена, которыми можно разметить `Expense.node_name`.

        Это ноды из `[vpn.nodes]` плюс `REMNAWAVE_NODE`: панель в секции нод
        не описана (одна панель на все локации), но платежи за её серверы
        нужно относить именно к ней, иначе они сваливаются в строку «без
        привязки к ноде» вместе с доменом, и цена за абонента в разрезе
        считается из несвязанных чисел (#472).

        Returns
            frozenset[str]: Допустимые имена либо пустое множество, если
            `[vpn.nodes]` не задана — тогда валидация пропускается целиком.

        """
        if not self.vpn_node_names:
            return frozenset()
        return self.vpn_node_names | {REMNAWAVE_NODE}

    @model_validator(mode="before")
    @classmethod
    def _extract_vpn_node_metadata(cls, values: Any) -> Any:
        """Извлекает имена и отображение нод из секций vpn.* до отбрасывания extra-ключей."""
        if isinstance(values, dict):
            nodes: dict[str, Any] = values.get("vpn", {}).get("nodes", {})
            if nodes:
                values.setdefault("vpn_node_names", frozenset(nodes.keys()))
            display = extract_node_display(values)
            if display:
                values.setdefault("vpn_node_display", display)
            entry_node = values.get("awgr", {}).get("entry_node")
            if entry_node:
                values.setdefault("cascade_entry_node", entry_node)
        return values


load_dotenv(BASE_DIR / ".env.local")
env_conf = {
    "db": {
        "user": os.getenv("DB_USER"),
        "database": os.getenv("DB_NAME"),
    },
    "redis": {},
}
toml_loader = load_toml_config()
settings_api = SettingsAPI(**toml_loader)  # type: ignore

LoggerConfig(
    log_dir=BASE_DIR / "api" / "logs",
    logger_level_stdout=settings_api.core.logger_level_stdout,
    logger_level_file=settings_api.core.logger_level_file,
    logger_error_file=settings_api.core.logger_error_file,
    diagnose_files=settings_api.core.logger_diagnose_files,
)
