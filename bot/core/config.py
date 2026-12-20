import tempfile
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Literal
from uuid import UUID

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.redis import RedisStorage
from box import Box
from loguru import logger
from pydantic import (
    Field,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import SettingsConfigDict

from bot.app_error.base_error import ProxyNotConfiguredError, VPNNodeNotFoundError
from shared.config.app_config import SettingsApp, SettingsCommon, load_toml_config
from shared.config.db_config import RedisSettings
from shared.config.logger_config import LoggerConfig
from shared.enums.vpn_enum import VPNProtocol
from shared.vpn.locations import NodeDisplay

__all__ = ["logger", "settings_bot", "bot", "dp"]

BASE_DIR = Path(__file__).resolve().parent.parent.parent


class BotSettings(SettingsCommon):
    """Настройки Telegram-бота.

    Attributes
        token (SecretStr): Токен Telegram Bot API.
        admin_ids (set[int] | str): Список ID администраторов.
            Может передаваться как:
            - строка: "1,2,3"
            - коллекция: list[int] | set[int] | tuple[int, ...]
        base_site (str): Базовый URL сайта (используется для webhook).
        use_polling (bool): Использовать polling вместо webhook.
        internal_api_key (SecretStr): Ключ внутреннего канала api → bot
            (заголовок X-API-Key, env `BOT_INTERNAL_API_KEY`). Обязательный —
            отсутствие или пустое значение приводит к ошибке при старте.
            Должен совпадать с `BOT_INTERNAL_API_KEY` на стороне api/.

    Properties
        webhook_url (str): Полный URL webhook.

    """

    token: SecretStr
    base_site: str
    use_polling: bool = False
    internal_api_key: SecretStr

    @field_validator("internal_api_key", mode="after")
    @classmethod
    def _require_non_empty(cls, v: SecretStr) -> SecretStr:
        """Запрещает пустое значение ключа."""
        if not v.get_secret_value():
            raise ValueError("BOT_INTERNAL_API_KEY не может быть пустым")
        return v

    @computed_field
    def webhook_url(self) -> str:
        """Формирует URL webhook.

        Returns
            str: URL вида "{base_site}/webhook".

        """
        return f"{self.base_site}/webhook"

    model_config = SettingsConfigDict(env_prefix="BOT_")


class SchedulerSettings(SettingsCommon):
    """Настройки расписания плановой проверки подписок.

    Позволяет переключать проверку между быстрым интервалом (для локальной
    отладки) и боевым cron-расписанием без ручной правки кода — выбор
    зависит только от того, что задано в `app_config.{toml,develop.toml}`
    для текущей `STAGE`.

    Attributes
        interval_seconds (int | None): Если задано — джоба запускается через
            фиксированный интервал в секундах (используется в dev/local).
            Если не задано (None) — используется cron-расписание
            (`cron_hour`:`cron_minute`), как в проде.
        cron_hour (int): Час запуска по cron-расписанию.
        cron_minute (int): Минута запуска по cron-расписанию.

    """

    interval_seconds: int | None = None
    cron_hour: int = 8
    cron_minute: int = 0

    model_config = SettingsConfigDict(env_prefix="SCHEDULER_")


class ApiSettings(SettingsCommon):
    """Настройки API-сервиса.

    Attributes
        url (str): Хост или путь API.
        port (int): Порт API.
        secret (SecretStr): Общий секрет для подписи запросов бота к api/
            (заголовок X-Internal-Secret). Должен совпадать со значением
            INTERNAL_API_SECRET на стороне api/.

    """

    url: str = "api"
    port: int = 8089
    secret: SecretStr = Field(
        default=SecretStr("secret"),
        validation_alias="INTERNAL_API_SECRET",
    )

    model_config = SettingsConfigDict(env_prefix="API_")


class ProxySettings(SettingsCommon):
    """Настройки прокси-контейнера.

    Attributes
        prefix (str): Префикс домена/URL.
        container (str): Имя Docker-контейнера.
        port (int): Порт прокси.

    """

    prefix: str
    container: str = "telemt"
    port: int = 443


class VPNNode(SettingsCommon):
    """Конфигурация VPN-ноды.

    Attributes
        enabled (bool): Нода включена. При `False` исключается из
            `standard_nodes()`/`premium_nodes()` — нода присутствует
            в `nodes`, доступна через `get()`/`get_optional()`,
            но не показывается пользователям. По умолчанию `True`.
        amnezia_enabled (bool): Протокол Amnezia доступен для этой ноды.
            При `False` кнопка Amnezia не добавляется в клавиатуру и хендлер
            не регистрируется. По умолчанию `True`.
        host (str): Хост ноды.
        username (str): Пользователь для подключения.
        container (str): Имя Docker-контейнера.
        container_old (str | None): Старое имя контейнера.
        protocol_version (Literal["v1", "v2", "v3"]): Версия протокола
            AmneziaWG, которую реально отдаёт этот сервер (набор параметров
            обфускации в awg0.conf) — определяет, каким SSH-клиентом
            (`AsyncSSHClientWG`/`WG2`/`WG3`) генерировать конфиги. НЕ выводится
            из имени контейнера — на одном и том же `amnezia-awg2` может быть
            развёрнут как v2, так и v3 (см. `bot/vpn/utils/amnezia_wg.py`).
        use_local (bool): Использовать локальную ноду.
        location_prefix (str): Префикс локации для отображения пользователю
            на кнопках (например, "FR", "SOF") — не ключ ноды в `nodes`.
        flag (str): Флаг страны для кнопок.
        country (str): Название страны ноды (при необходимости с городом) для
            текста сообщений и колонки «Страна» в админке. Раньше жило картой
            в коде (`shared/vpn/locations.py`), из-за чего добавление ноды
            требовало правок в трёх местах (#441).
        cascade_exit (str | None): Выход (exit) этой локации в панели
            AWG-Router — имя из панели ("GERMANY"), имя её интерфейса
            ("awgr5") либо внутренний id (`u<hex>`); адаптер приводит любую
            из форм к id (`AwgRouterAdapter.resolve_exit`). Задан — конфиг
            локации выдаётся
            каскадом: клиент заводится на РФ-входе панели, а трафик уходит
            в эту страну (`outbound = up:<cascade_exit>`). Не задан (поля нет
            либо пустая строка) — прежняя
            прямая выдача по SSH в контейнер самой ноды. Поле — переключатель
            на время перехода, после перевода всех локаций уйдёт вместе с
            прямым путём.
        premium (bool): Нода доступна только премиум-пользователям. Делит
            сконфигурированные ноды на стандартный и премиум наборы —
            добавление новой ноды в конфиг автоматически делает её доступной
            без правок кода (см. `VPNRegistry.standard_nodes`/`.premium_nodes`).
        proxy (ProxySettings | None): Настройки прокси.

    """

    enabled: bool = True
    amnezia_enabled: bool = True
    host: str
    username: str
    container: str
    container_old: str | None = None
    protocol_version: Literal["v1", "v2", "v3"] = "v2"
    use_local: bool = False
    location_prefix: str = "FR"
    flag: str = "🏴‍☠️"
    country: str = ""
    cascade_exit: str | None = None
    premium: bool = False
    proxy: ProxySettings | None = None

    @field_validator("cascade_exit", mode="before")
    @classmethod
    def _blank_cascade_exit_means_direct(cls, value: str | None) -> str | None:
        """Пустой `cascade_exit` — это «каскад не настроен», а не битая ссылка.

        `cascade_exit = ""` читается как «каскад у этой ноды выключен»: иначе
        `cascade_exit_for` возвращал бы пустую строку (она не `None`), выдача
        уходила бы каскадным путём и падала на `resolve_exit("")` — пустой
        ссылки среди выходов панели нет и быть не может. Пробелы по краям
        срезаются там же: имя выхода сверяется с панелью сравнением строк.
        """
        if isinstance(value, str):
            return value.strip() or None
        return value

    def require_proxy(self) -> ProxySettings:
        """Гарантирует наличие Proxy-конфигурации.

        Returns
            ProxySettings: Настройки Proxy.

        Raises
            ProxyNotConfiguredError: Если Proxy не настроен.

        """
        if self.proxy is None:
            raise ProxyNotConfiguredError(self.host)
        return self.proxy

    @property
    def display(self) -> NodeDisplay:
        """Отображение ноды (флаг, страна, префикс) — см. `format_vpn_location`."""
        return NodeDisplay(
            flag=self.flag,
            country=self.country,
            location_prefix=self.location_prefix,
        )

    @property
    def amnezia_available(self) -> bool:
        """Amnezia включена для этой ноды."""
        return self.amnezia_enabled


class VPNRegistry(SettingsCommon):
    """Реестр VPN-нод.

    Attributes
        nodes (dict[str, VPNNode]): Словарь нод по имени.
        user_cfg_dir (Path): Каталог для временных пользовательских файлов
            конфигов (.conf/.vpn/QR-код), генерируемых в `amnezia_wg.py`.
            По умолчанию — системный временный каталог; роутер удаляет эти
            файлы сразу после отправки пользователю, поэтому постоянное
            хранилище не требуется.

    """

    nodes: dict[str, VPNNode]
    user_cfg_dir: Path = Field(default_factory=lambda: Path(tempfile.gettempdir()))

    def get(self, name: str) -> VPNNode:
        """Возвращает ноду по имени.

        Args:
            name (str): Имя ноды.

        Returns
            VPNNode: Найденная нода.

        Raises
            VPNNodeNotFoundError: Если нода не найдена.

        """
        try:
            return self.nodes[name]
        except KeyError as exc:
            raise VPNNodeNotFoundError(name) from exc

    def get_optional(self, name: str) -> VPNNode | None:
        """Возвращает ноду по имени или None, если она не сконфигурирована.

        В отличие от `get`, не бросает исключение. Используется для нод,
        которые допустимо временно не поднимать (например, ещё не
        развёрнутая при масштабировании локация) — вызывающий код сам
        решает, как деградировать при отсутствии ноды.

        Args:
            name (str): Имя ноды.

        Returns
            VPNNode | None: Найденная нода либо None.

        """
        return self.nodes.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self.nodes

    def standard_nodes(self) -> dict[str, VPNNode]:
        """Ноды, доступные всем пользователям (`premium=False`).

        Набор определяется конфигом, а не списком имён в коде — новая нода
        в `app_config*.toml` попадает сюда автоматически, без правок кода
        (раньше `Location` был статическим enum с ключами нод, прописанными
        руками).

        Returns
            dict[str, VPNNode]: Ноды по ключу, без премиум-нод.

        """
        return {
            key: node
            for key, node in self.nodes.items()
            if not node.premium and node.enabled
        }

    def premium_nodes(self) -> dict[str, VPNNode]:
        """Ноды, доступные только премиум-пользователям (`premium=True`).

        Returns
            dict[str, VPNNode]: Премиум-ноды по ключу.

        """
        return {
            key: node
            for key, node in self.nodes.items()
            if node.premium and node.enabled
        }

    @model_validator(mode="after")
    def _ensure_standard_node_configured(self) -> "VPNRegistry":
        """Хотя бы одна нода без `premium` обязана быть сконфигурирована.

        Иначе у обычных (не премиум) пользователей не будет ни одной
        VPN-локации. Раньше эту гарантию давало наличие ноды с конкретным
        ключом "main" (`Location.MAIN`); теперь — любая нода с
        `premium=False`, независимо от её ключа.

        Raises
            ValueError: Если все сконфигурированные ноды премиум (или нод
                нет вовсе).

        """
        if not self.standard_nodes():
            raise ValueError(
                "Должна быть сконфигурирована хотя бы одна ВКЛЮЧЁННАЯ VPN-нода без "
                "premium=true — иначе у обычных пользователей не будет ни "
                "одной доступной локации. Проверьте, что хотя бы у одной ноды "
                "enabled=true и premium=false (или не заданы)."
            )
        return self

    @model_validator(mode="after")
    def _warn_enabled_node_without_protocol(self) -> "VPNRegistry":
        """Предупреждает, если нода включена, но её протокол выключен."""
        import warnings

        for name, node in self.nodes.items():
            if node.enabled and not node.amnezia_available:
                warnings.warn(
                    f"VPN-нода '{name}' включена (enabled=true), но протокол "
                    f"недоступен (amnezia_enabled=false) — нода будет видна "
                    f"в списке, но кнопки не появятся.",
                    stacklevel=2,
                )
        return self


class VPNSettingsMain(SettingsCommon):
    host: str
    username: str
    container: str = "amnezia-awg2"
    container_old: str = "amnezia-awg"
    use_local: bool = True

    model_config = SettingsConfigDict(env_prefix="MAIN_VPN_")


class PricingSettings(SettingsCommon):
    """Настройки тарифов.

    Attributes
        price_map (dict[int, int]): Базовые тарифы (месяцы → цена).
        price_map_premium (dict[int, int]): Премиум тарифы.
        price_map_founder (dict[int, int]): Founder тарифы.

    """

    price_map: dict[int, int] = Field(
        default_factory=lambda: {1: 100, 3: 280, 6: 520, 12: 1000, 7: 0},
        description="Карта цен подписок по месяцам",
    )
    price_map_premium: dict[int, int] = Field(
        default_factory=lambda: {1: 249, 3: 699, 6: 1290, 12: 2490, 7: 0},
        description="Карта цен подписок по месяцам",
    )
    price_map_founder: dict[int, int] = Field(
        default_factory=lambda: {1: 249, 3: 699, 6: 1290, 12: 2490, 7: 0},
        description="Карта цен подписок по месяцам",
    )


class BucketSettings(SettingsCommon):
    """Настройки подключения к S3-совместимому хранилищу (например, Яндекс Object Storage).

    Attributes
        bucket_name (str): Имя бакета в S3, из которого будут читаться файлы.
        prefix (str): Префикс (путь внутри бакета), например 'media/amnezia_pc/'.
        endpoint_url (str): URL S3-совместимого сервиса, например 'https://storage.yandexcloud.net'.
        access_key (SecretStr): Секретный ключ доступа к сервису S3 (Access Key).
        secret_key (SecretStr): Секретный ключ доступа к сервису S3 (Secret Key).
        backup_encryption_key (SecretStr | None): Fernet-ключ для шифрования бэкапов
            конфигураций VPN-контейнеров перед загрузкой в S3 (в них приватные ключи
            WireGuard). Генерируется один раз: `Fernet.generate_key()`.

    """

    bucket_name: str
    prefix: str
    endpoint_url: str
    access_key: SecretStr
    secret_key: SecretStr
    backup_encryption_key: SecretStr | None = None


class PaymentSettings(SettingsCommon):
    """Настройки интеграции с платёжным шлюзом.

    Attributes
        merchant_id (SecretStr): Идентификатор мерчанта,
            предоставленный платёжной системой.
        api_key (SecretStr): Секретный API-ключ для
            аутентификации запросов к платёжному API.
        gateway_commission_rates (list[Decimal]): Известные ставки комиссии
            эквайринга, которые платёжный шлюз (Platega) перекладывает на
            клиента сверх суммы транзакции — в вебхуке приходит сумма,
            реально списанная с клиента (с комиссией), а не та, что мы
            передали при создании платежа. Значение вынесено в конфиг
            (а не захардкожено), т.к. провайдер может изменить/добавить
            ставку в любой момент без изменений кода — обновляется здесь.

    """

    merchant_id: SecretStr
    api_key: SecretStr
    gateway_commission_rates: list[Decimal] = Field(
        default_factory=lambda: [Decimal("0.11"), Decimal("0.12")]
    )


# Значения `SubscriptionType` (`api.subscription.models.SubscriptionType`).
# Продублированы строками, а не импортом enum из `api/`, чтобы не тянуть в
# `bot/` зависимость на пакет с SQLAlchemy-моделями — bot никогда не
# импортирует `api/` (общаться с ним можно только через `APIClient`).
# Проверяются обе панели: Remnawave сверяет с ними `tier_map` своих squad'ов,
# AWG-Router — `tier_map` групп выходов RU auto.
SUBSCRIPTION_TIERS: tuple[str, ...] = (
    "trial",
    "standard",
    "premium",
    "founder",
    "ultimate",
)


class RemnawaveSettings(SettingsCommon):
    """Настройки интеграции с панелью Remnawave.

    Attributes
        api_url (str): Хост панели Remnawave.
        api_port (int): Порт панели.
        api_scheme (str): Схема запросов к панели ("http"/"https").
        api_prefix (str): Префикс пути API панели.
        token (SecretStr): Bearer-токен для аутентификации запросов к панели.
            По умолчанию пуст — обязателен только при `enabled=True`.
        extra_headers (dict[str, str]): Дополнительные заголовки к каждому
            запросу (помимо `Authorization`). Нужны, когда перед панелью
            стоит forward-auth reverse-proxy (например, TinyAuth) —
            байпас-заголовок (`X-Api-Key: Basic <base64>` и т.п.) кладётся
            сюда. Пусто, если панель не за таким проксированием.
        squads (dict[str, list[UUID]]): Наборы squad-идентификаторов панели
            по ключу уровня подписки (например, "standard"/"premium").
        tier_map (dict[str, str]): Соответствие значения `SubscriptionType`
            (см. `SUBSCRIPTION_TIERS`) ключу в `squads`.
        protocols (list[VPNProtocol]): Протоколы, которые раскатаны на
            серверах панели. Пишутся в `VPNConfig.protocol` при выдаче
            подписки — панель про них не спрашиваем: лишний запрос ради поля,
            нужного только для отображения в админке, добавил бы точку отказа
            в выдачу (#442). Один и тот же набор на всех серверах панели,
            поэтому это настройка панели, а не ноды.
        enabled (bool): Интеграция включена. При `False` (или отсутствии
            секции `[remnawave]` в конфиге — тогда `Settings.remnawave`
            равен `None`) бот стартует без Remnawave.

    """

    api_url: str
    api_port: int = 443
    api_scheme: str = "https"
    api_prefix: str = "/api"
    token: SecretStr = SecretStr("")
    extra_headers: dict[str, str] = {}
    squads: dict[str, list[UUID]]
    tier_map: dict[str, str]
    protocols: list[VPNProtocol] = [
        VPNProtocol.VLESS_REALITY_TCP,
        VPNProtocol.VLESS_REALITY_XHTTP,
    ]
    enabled: bool = False

    model_config = SettingsConfigDict(env_prefix="REMNAWAVE_")

    @model_validator(mode="after")
    def _validate_tier_map(self) -> "RemnawaveSettings":
        """Проверяет согласованность `tier_map`/`squads` и наличие токена.

        Returns
            RemnawaveSettings: Валидированный экземпляр.

        Raises
            ValueError: Если какой-либо тип подписки не замаплен в
                `tier_map`, значение `tier_map` указывает на отсутствующий
                в `squads` ключ, какой-либо список в `squads` пуст, либо
                интеграция включена (`enabled=True`), а `token` пуст.

        """
        missing_types = [t for t in SUBSCRIPTION_TIERS if t not in self.tier_map]
        if missing_types:
            raise ValueError(
                f"remnawave.tier_map не содержит типы подписок: {missing_types}"
            )

        unknown_keys = sorted(
            {v for v in self.tier_map.values() if v not in self.squads}
        )
        if unknown_keys:
            raise ValueError(
                f"remnawave.tier_map ссылается на отсутствующие в squads "
                f"ключи: {unknown_keys}"
            )

        empty_squads = [key for key, ids in self.squads.items() if not ids]
        if empty_squads:
            raise ValueError(f"remnawave.squads содержит пустые списки: {empty_squads}")

        if self.enabled and not self.token.get_secret_value():
            raise ValueError(
                "remnawave.token не может быть пустым при remnawave.enabled=true"
            )

        return self


class AwgrSettings(SettingsCommon):
    """Настройки интеграции с панелью AWG-Router (каскад).

    Панель стоит на РФ-входе и маршрутизирует трафик клиента на выход
    нужной страны. В отличие от Remnawave, постоянного токена у неё нет:
    авторизация — пароль (плюс код TOTP, если он включён на панели) в обмен
    на cookie-сессию со сроком жизни 4 часа, поэтому адаптер переавторизуется
    на лету.

    Attributes
        api_url (str): Хост панели.
        api_port (int): Порт панели.
        api_scheme (str): Схема запросов к панели ("http"/"https").
        base_path (str): Секретный префикс пути панели — значение
            `PANEL_BASE_PATH` в её собственном окружении. Пустой, если
            префикс не задан. Под ним живут ВСЕ адреса панели, включая
            `/api/login`.
        password (SecretStr): Пароль панели. По умолчанию пуст — обязателен
            только при `enabled=True`.
        totp_secret (SecretStr): base32-секрет TOTP панели. Пуст, если
            двухфакторная проверка на панели выключена; задан — адаптер
            присылает код вместе с паролем, и 2FA можно не отключать ради
            бота.
        client_host (str): Адрес, который панель подставит клиентам в
            `Endpoint` их конфигов — домен РФ-входа, а не IP: при смене IP
            сервера выданные конфиги продолжают работать. Пустой — панель
            ставит свой адрес (по умолчанию её внешний IP). Значение обязано
            быть среди адресов панели («Сервер» → адрес для клиентов либо
            дополнительные адреса), иначе она отклонит создание клиента —
            сверка идёт на старте бота.
        entry_node (str): Ключ ноды в `[vpn.nodes]`, на которой стоит панель
            (РФ-вход). Нужен, чтобы знать её `protocol_version` для
            `VPNConfig.protocol` и показывать локацию входа в сообщениях.
        tier_exits (dict[str, list[str]]): Наборы выходов панели по ключу
            уровня подписки — группа балансировки кнопки «RU авто». Выход
            указывается как `cascade_exit`: именем из панели, именем её
            интерфейса либо внутренним id. Пусто — кнопки «RU авто» нет.
        tier_map (dict[str, str]): Соответствие значения `SubscriptionType`
            (см. `SUBSCRIPTION_TIERS`) ключу в `tier_exits`.
        timeout (float): Таймаут чтения/записи запроса к панели. Заметно
            больше дефолта `APIClient` (5 с): на создании и удалении клиента
            панель переписывает конфиг сервера и синхронизирует интерфейс,
            а на чтение состояния собирает статистику по всем клиентам.
        connect_timeout (float): Таймаут установки соединения. Дефолтные 2 с
            рассчитаны на `api/` в той же docker-сети; до панели запрос идёт
            через интернет с TLS-рукопожатием, и 2 с там upstream-икота
            превращает в отказ.
        enabled (bool): Интеграция включена. При `False` (или отсутствии
            секции `[awgr]` в конфиге — тогда `Settings.awgr` равен `None`)
            бот стартует без каскада, кнопки локаций работают прямым путём.

    """

    api_url: str
    api_port: int = 443
    api_scheme: str = "https"
    base_path: str = ""
    client_host: str = ""
    password: SecretStr = SecretStr("")
    totp_secret: SecretStr = SecretStr("")
    entry_node: str = "ru"
    tier_exits: dict[str, list[str]] = {}
    tier_map: dict[str, str] = {}
    timeout: float = 20.0
    connect_timeout: float = 5.0
    enabled: bool = False

    model_config = SettingsConfigDict(env_prefix="AWGR_")

    @property
    def prefix(self) -> str:
        """Префикс пути панели без завершающего слеша ("" либо "/<path>")."""
        path = self.base_path.strip("/")
        return f"/{path}" if path else ""

    @property
    def ru_auto_enabled(self) -> bool:
        """Кнопка «RU авто» настроена: панель включена и группы выходов заданы."""
        return self.enabled and bool(self.tier_exits)

    def exits_for_tier(self, tier: str) -> list[str]:
        """Выходы группы балансировки для уровня подписки.

        Args:
            tier: Значение `SubscriptionType` либо "admin".

        Returns
            list[str]: Ссылки на выходы панели. Пустой список, если уровень
                не замаплен — вызывающий код обязан счесть это отказом, а не
                «балансировать по всем выходам»: пустая группа у панели
                означала бы правило без выходов.

        """
        return list(self.tier_exits.get(self.tier_map.get(tier, ""), ()))

    @field_validator("tier_exits", mode="before")
    @classmethod
    def _drop_blank_exit_refs(cls, value: object) -> object:
        """Убирает пустые ссылки на выходы из групп тарифов.

        Пустой строке среди выходов соответствовать нечему: `resolve_exit("")`
        отказал бы уже при выдаче. Группа, в которой не осталось ни одной
        ссылки, дальше попадает под проверку пустых групп в
        `_validate_credentials` — то есть отказ приходит на старте с понятным
        текстом, а не у первого нажавшего «RU авто».
        """
        if not isinstance(value, dict):
            return value
        return {
            tier: (
                [ref.strip() for ref in group if str(ref).strip()]
                if isinstance(group, list)
                else group
            )
            for tier, group in value.items()
        }

    @model_validator(mode="after")
    def _validate_credentials(self) -> "AwgrSettings":
        """Требует пароль при включённой интеграции и согласованность тиров.

        Returns
            AwgrSettings: Валидированный экземпляр.

        Raises
            ValueError: Если `enabled=True`, а `password` пуст — без него
                адаптер не получит сессию, и каждая выдача конфига падала бы
                ошибкой авторизации уже в рантайме. Либо если заданы
                `tier_exits`, но `tier_map` их не покрывает: тогда часть
                пользователей жала бы кнопку «RU авто» и получала отказ.

        """
        if self.enabled and not self.password.get_secret_value():
            raise ValueError("awgr.password не может быть пустым при awgr.enabled=true")

        if not self.tier_exits:
            # RU auto не настроен — кнопки нет, проверять нечего.
            return self

        missing_types = [t for t in SUBSCRIPTION_TIERS if t not in self.tier_map]
        if missing_types:
            raise ValueError(
                f"awgr.tier_map не содержит типы подписок: {missing_types}"
            )

        unknown_keys = sorted(
            {v for v in self.tier_map.values() if v not in self.tier_exits}
        )
        if unknown_keys:
            raise ValueError(
                f"awgr.tier_map ссылается на отсутствующие в tier_exits "
                f"ключи: {unknown_keys}"
            )

        empty_groups = [key for key, ids in self.tier_exits.items() if not ids]
        if empty_groups:
            raise ValueError(f"awgr.tier_exits содержит пустые списки: {empty_groups}")

        return self


class Settings(SettingsCommon):
    """Агрегированная конфигурация приложения.

    Объединяет все настройки бота, API, VPN, хранилищ и инфраструктуры
    в единую типизированную структуру.

    Attributes
        core (SettingsApp): Базовые настройки приложения
            (логирование, таймауты и пр.).

        bot (BotSettings): Настройки Telegram-бота
            (токен, администраторы, webhook/polling).

        scheduler (SchedulerSettings): Расписание плановой проверки подписок
            (интервал для dev или cron-время для прода).

        api (ApiSettings): Конфигурация API-сервиса
            (хост, порт).

        vpn (VPNRegistry): Реестр VPN-нод.
            Содержит именованные конфигурации серверов (main, sof, fi и др.).

        remnawave (RemnawaveSettings | None): Настройки интеграции с панелью
            Remnawave. `None`, если секции `[remnawave]` нет в конфиге —
            бот стартует без Remnawave.

        awgr (AwgrSettings | None): Настройки панели AWG-Router (каскад).
            `None`, если секции `[awgr]` нет в конфиге — бот стартует без
            каскада.

        pricing (PricingSettings): Настройки тарифов и цен.

        bucket (BucketSettings): Настройки S3-совместимого хранилища
            (например, Yandex Object Storage).

        redis (RedisSettings): Настройки Redis
            (подключение и TTL для FSM/кэша).

        payment (PaymentSettings): Настройки интеграции с сервисом оплаты

    Properties
        messages (Box): Тексты диалогов бота.
            Загружаются из `bot.dialogs.dialogs_text` и кэшируются
            после первого обращения.

    Notes
        - Конфигурация загружается из TOML + переменных окружения.
        - Все вложенные модели валидируются через Pydantic.
        - Используется строгая типизация для совместимости с mypy.

    """

    core: SettingsApp = Field(default_factory=SettingsApp)

    bot: BotSettings = Field(default_factory=BotSettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)
    api: ApiSettings = Field(default_factory=ApiSettings)

    vpn: VPNRegistry = Field(default_factory=VPNRegistry)

    remnawave: RemnawaveSettings | None = None

    awgr: AwgrSettings | None = None

    pricing: PricingSettings = Field(default_factory=PricingSettings)

    bucket: BucketSettings = Field(default_factory=BucketSettings)

    redis: RedisSettings = Field(default_factory=RedisSettings)

    payment: PaymentSettings = Field(default_factory=PaymentSettings)

    @model_validator(mode="after")
    def _validate_cascade_entry_node(self) -> "Settings":
        """Требует, чтобы `[awgr] entry_node` указывал на существующую ноду.

        Проверка живёт здесь, а не в `AwgrSettings`: секция про панель не
        видит реестр нод. Без неё опечатка в `entry_node` всплывала бы не
        ошибкой, а молча испорченным файлом `.vpn` — имя контейнера и версия
        протокола каскадного конфига берутся именно у ноды входа.

        Returns
            Settings: Валидированная конфигурация.

        Raises
            ValueError: Если каскад включён, а ноды входа нет в `[vpn.nodes]`.

        """
        if self.awgr is None or not self.awgr.enabled:
            return self

        if self.vpn.get_optional(self.awgr.entry_node) is None:
            raise ValueError(
                f"awgr.entry_node={self.awgr.entry_node!r} отсутствует в "
                f"[vpn.nodes] (есть: {sorted(self.vpn.nodes)})"
            )
        return self

    @cached_property
    def messages(self) -> Box:
        """Возвращает тексты диалогов бота.

        Кэшируется после первого вызова.

        Returns
            Box: Объект с текстами диалогов.

        """
        from bot.dialogs.dialogs_text import dialogs

        return dialogs


toml_loader = load_toml_config()
settings_bot = Settings(**toml_loader)  # type: ignore

LoggerConfig(
    log_dir=BASE_DIR / "bot" / "logs",
    logger_level_stdout=settings_bot.core.logger_level_stdout,
    logger_level_file=settings_bot.core.logger_level_file,
    logger_error_file=settings_bot.core.logger_error_file,
    diagnose_files=settings_bot.core.logger_diagnose_files,
)
bot: Bot = Bot(
    token=settings_bot.bot.token.get_secret_value(),
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
# # Хранилище FSM
storage = RedisStorage.from_url(
    str(settings_bot.redis.url),
    state_ttl=settings_bot.redis.default_expire,
    data_ttl=settings_bot.redis.default_expire,
)
dp = Dispatcher(storage=storage)
