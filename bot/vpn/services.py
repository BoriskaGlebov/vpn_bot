import asyncio
import json
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import cast

from aiogram.types import User as TGUser
from loguru import logger

from bot.app_error.api_error import APIClientError
from bot.app_error.base_error import (
    AppError,
    PanelError,
    SubscriptionNotFoundError,
    VPNConfigDeletionFailedError,
    VPNLimitError,
)
from bot.core.config import VPNNode, settings_bot
from bot.users.adapter import UsersAPIAdapter
from bot.users.schemas import SSubscriptionOut, SUser, SUserOut, SVPNConfigOut
from bot.vpn.adapter import VPNAPIAdapter
from bot.vpn.utils.amnezia_exceptions import AmneziaError
from bot.vpn.utils.amnezia_wg import (
    AsyncSSHClientWG,
    AsyncSSHClientWG2,
    AsyncSSHClientWG3,
)
from bot.vpn.utils.mtproto import HostDockerSSHClient, MTProtoProxy
from bot.vpn.utils.remnawave.adapter import RemnawaveAdapter
from bot.vpn.utils.x_ray_config import ThreeXUIAdapter, XRayRegistry
from bot.vpn.utils.x_ray_exceptions import ThreeXUIConfigNotFoundError
from shared.enums.vpn_enum import VPNBackend, VPNProtocol

ssh_lock = asyncio.Lock()
xray_lock = asyncio.Lock()
remnawave_lock = asyncio.Lock()

# Лимит устройств (HWID) на один Remnawave-конфиг. Модель здесь —
# "один клик пользователя = один новый юзер на панели = одна строка VPNConfig
# в БД", поэтому лимит не зависит от типа подписки. Количество самих конфигов
# у пользователя слотовым лимитом не ограничивается — устройства капит панель
# через hwidDeviceLimit. Значение 2 даёт запас на переустановку клиента без
# замены конфига (первый HWID закрепляется до явного сброса на панели).
REMNAWAVE_DEVICE_LIMIT = 2

SSHClientFactory = Callable[
    ...,
    AsyncSSHClientWG2 | AsyncSSHClientWG3 | AsyncSSHClientWG,
]

_WG_CLIENT_BY_PROTOCOL_VERSION: dict[str, type[AsyncSSHClientWG]] = {
    "v1": AsyncSSHClientWG,
    "v2": AsyncSSHClientWG2,
    "v3": AsyncSSHClientWG3,
}


def ssh_client_factory_for(node: VPNNode) -> type[AsyncSSHClientWG]:
    """Выбирает класс SSH-клиента для генерации AmneziaWG-конфига под ноду.

    Args:
        node (VPNNode): Конфигурация ноды с полем `protocol_version`.

    Returns
        type[AsyncSSHClientWG]: `AsyncSSHClientWG`/`WG2`/`WG3` — тот, что
            умеет генерировать конфиг для протокола этой ноды.

    """
    return _WG_CLIENT_BY_PROTOCOL_VERSION[node.protocol_version]


class VPNService:
    """Сервис управления VPN-конфигурациями и XRay-подписками.

    Отвечает за:
        - проверку лимитов пользователей
        - генерацию VPN/WireGuard-конфигураций
        - создание MTProto proxy-ссылок
        - управление XRay-подписками
        - сохранение конфигураций в БД

    Attributes
        api_adapter: Адаптер для работы с VPN API.
        user_adapter: Адаптер для работы с пользователями.
        xray_registry: Реестр XRay-адаптеров по локациям.

    """

    def __init__(
        self,
        adapter: VPNAPIAdapter,
        user_adapter: UsersAPIAdapter,
        xray_registry: XRayRegistry,
        remnawave: RemnawaveAdapter | None = None,
    ) -> None:
        """Инициализирует сервис управления VPN-конфигурациями.

        Args:
            adapter: Адаптер для взаимодействия с VPN API.
            user_adapter: Адаптер для работы с пользователями.
            xray_registry: Реестр XRay-адаптеров.
            remnawave: Адаптер панели Remnawave. `None`, если интеграция
                не включена — выдача Remnawave-подписки в этом случае
                недоступна (`generate_remnawave_subscription` поднимет
                `AppError`), а кнопка в клавиатуре не появляется.

        """
        self.api_adapter = adapter
        self.user_adapter = user_adapter
        self.xray_registry = xray_registry
        self.remnawave = remnawave

    async def _limit_and_user_inf(self, tg_user: TGUser) -> SUserOut:
        """Проверяет лимит пользователя и возвращает пользователя из БД.

        Args:
            tg_user (TGUser): Telegram-пользователь.

        Raises
            VPNLimitError: Если пользователь достиг лимита конфигураций.

        Returns
            SUserOut: Объект пользователя из БД.

        """
        logger.debug("Проверка лимитов пользователя tg_id={}", tg_user.id)

        limit = await self.api_adapter.check_limit(tg_id=tg_user.id)
        user, _ = await self.user_adapter.register(
            SUser(
                telegram_id=tg_user.id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                last_name=tg_user.last_name,
            )
        )

        if not limit.can_add:
            logger.warning(
                "Превышен лимит конфигов tg_id={} limit={}",
                user.telegram_id,
                limit.limit,
            )
            raise VPNLimitError(
                tg_id=user.telegram_id,
                limit=limit.limit,
                current=limit.current,
                username=user.username or "",
            )

        logger.debug("Лимит ок tg_id={}", tg_user.id)
        return user

    # TODO(#426): временный метод на период переезда — убрать/переосмыслить
    # после вывода 3x-ui/Amnezia-нод.
    async def _require_active_subscription(
        self, tg_user: TGUser
    ) -> tuple[SUserOut, SSubscriptionOut]:
        """Регистрирует пользователя и требует действующую подписку — БЕЗ лимита слотов.

        Панельная (Remnawave) выдача, в отличие от `_limit_and_user_inf`,
        НАМЕРЕННО не вызывает `check_limit`: девайс-лимит обеспечивает сама
        панель через `hwidDeviceLimit` (по HWID), а слотовый учёт в окне
        миграции только мешал бы — пользователь с уже забитыми 3x-ui/Amnezia-
        слотами иначе не смог бы перевыпустить Remnawave-ссылку и остался бы
        на ноде, которую гасим (#373). Поэтому единственный гейт здесь —
        наличие действующей (активной и не истёкшей) подписки: доступ
        неоплатившему всё равно не выдаём.

        Args:
            tg_user: Telegram-пользователь.

        Returns
            tuple[SUserOut, SSubscriptionOut]: Пользователь из БД и его
                действующая подписка.

        Raises
            SubscriptionNotFoundError: Нет активной подписки либо её срок
                уже истёк.

        """
        user, _ = await self.user_adapter.register(
            SUser(
                telegram_id=tg_user.id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                last_name=tg_user.last_name,
            )
        )

        sub = user.current_subscription
        if sub is None or not sub.is_active:
            raise SubscriptionNotFoundError(tg_id=tg_user.id)

        now = datetime.now(settings_bot.core.tzinfo)
        end = sub.end_date
        if end and end.tzinfo is None:
            end = end.replace(tzinfo=settings_bot.core.tzinfo)
        if end is not None and end <= now:
            # is_active мог устареть (обновляется только планировщиком) —
            # если срок уже прошёл, бессрочный доступ выдавать нельзя.
            raise SubscriptionNotFoundError(tg_id=tg_user.id)

        return user, sub

    async def generate_user_config(
        self,
        tg_user: TGUser,
        ssh_client_factory: SSHClientFactory,
        server_info: VPNNode,
        node_name: str,
    ) -> tuple[Path, Path, Path, str]:
        """Генерирует VPN-конфигурацию пользователя через SSH и сохраняет её в БД.

        Алгоритм работы:
            1. Проверяет лимит конфигураций пользователя.
            2. Регистрирует пользователя в системе при необходимости.
            3. Подключается к VPN-серверу через SSH.
            4. Генерирует пользовательскую конфигурацию.
            5. Сохраняет метаданные конфигурации в БД.
            6. Выполняет rollback на стороне SSH при ошибке БД.

        Args:
            tg_user: Telegram-пользователь.
            ssh_client_factory:
                Фабрика SSH-клиентов для подключения к VPN-серверу.
            server_info:
                Конфигурация VPN-сервера.
            node_name:
                Имя ноды (ключ в settings_bot.vpn.nodes) — сохраняется в
                VPNConfig.node_name, чтобы scheduler мог обращаться сразу
                к нужному серверу без перебора всех локаций.

        Returns
            tuple[Path, Path, Path, str]:
                Кортеж:
                    - путь к конфигурационным файлам .conf, .vpn, QR-код
                    - публичный ключ или идентификатор конфигурации

        Raises
            VPNLimitError: Если пользователь превысил лимит конфигураций.
            APIClientError: При ошибке сохранения конфигурации в БД.
            AppError: При критической ошибке генерации конфигурации.

        """
        logger.info("Генерация VPN конфига tg_id={}", tg_user.id)

        user = await self._limit_and_user_inf(tg_user)

        async with ssh_lock:
            async with ssh_client_factory(
                host=server_info.host,
                username=server_info.username,
                known_hosts=None,
                container=server_info.container,
                use_local=server_info.use_local,
                location_prefix=server_info.location_prefix,
            ) as ssh:
                (
                    file_path1,
                    file_path2,
                    file_path3,
                    pub_key,
                ) = await ssh.add_new_user_gen_config(
                    file_name=user.username or str(user.telegram_id)
                )
                for file_path in (file_path1, file_path2, file_path3):
                    logger.info(
                        "Создал VPN конфиг file_name={} через {}",
                        file_path.name,
                        ssh.__class__.__name__,
                    )

                # Сохранение в БД и откат идут здесь, внутри `async with` —
                # `ssh.full_delete_user` в except-ветке должен обращаться к
                # ещё живому соединению. Снаружи этого блока `__aexit__` уже
                # вызвал `close()`, после чего любая команда по SSH падает,
                # а исходная `APIClientError` подменяется ошибкой SSH.
                try:
                    await self.api_adapter.add_config(
                        tg_id=user.telegram_id,
                        file_name=(
                            f"{file_path1.name} / {file_path2.name} / {file_path3.name}"
                        ),
                        pub_key=pub_key,
                        node_name=node_name,
                        backend=VPNBackend.AMNEZIA,
                        protocol=VPNProtocol.for_wg(server_info.protocol_version),
                    )
                    logger.info("Конфиг сохранён в БД tg_id={}", tg_user.id)

                except APIClientError as exc:
                    logger.error(
                        "Ошибка сохранения в БД, откат SSH tg_id={} error={}",
                        tg_user.id,
                        exc,
                    )
                    try:
                        await ssh.full_delete_user(public_key=pub_key)
                    except AmneziaError as rollback_exc:
                        # Откат не заменяет собой исходную ошибку — иначе
                        # наверх уходит сообщение не о той проблеме, которая
                        # произошла. Пир остаётся на ноде, нужна
                        # ручная очистка — это фиксируется только логом.
                        logger.critical(
                            "Откат SSH-пира не удался tg_id={} pub_key={} — "
                            "требуется ручная очистка на ноде: {}",
                            tg_user.id,
                            pub_key,
                            rollback_exc,
                        )
                    raise

        return file_path1, file_path2, file_path3, pub_key

    async def get_mtproto_url(
        self, ssh_client_factory: type[HostDockerSSHClient], server_info: VPNNode
    ) -> str:
        """Генерирует MTProto proxy-ссылку.

        Args:
            ssh_client_factory:
                SSH-клиент для подключения к docker-хосту.
            server_info:
                Конфигурация VPN-сервера.

        Returns
            str: MTProto proxy-ссылка.

        Raises
            AppError: Если MTProto proxy не настроен.

        """
        proxy_info = server_info.proxy
        if proxy_info is None:
            raise AppError(
                f"Прокси не настроен: {server_info.host} {server_info.location_prefix}"
            )
        async with ssh_lock:
            async with ssh_client_factory(
                host=f"{proxy_info.prefix}.{server_info.host}",
                username=server_info.username,
                use_local=server_info.use_local,
            ) as client:
                mtproto = MTProtoProxy(client=client, port=proxy_info.port)
                url_proxy = await mtproto.get_proxy_link()
                return url_proxy

    async def generate_xray_subscription(self, tg_user: TGUser, location: str) -> str:
        """Создаёт XRay-подписку и сохраняет её в БД.

        Алгоритм работы:
            1. Проверяет лимит пользователя.
            2. Определяет оставшееся время действия подписки.
            3. Создаёт XRay-конфигурации через адаптер локации.
            4. Сохраняет subscription-данные в БД.
            5. Выполняет rollback конфигураций при ошибке БД.

        Args:
            tg_user: Telegram-пользователь.
            location: Префикс локации для создания подключения.

        Returns
            str: URL XRay-подписки.

        Raises
            VPNLimitError: Если превышен лимит конфигураций.
            SubscriptionNotFoundError: Если у пользователя нет активной подписки.
            APIClientError: При ошибке сохранения конфигурации в БД.
            RuntimeError: Если адаптер не вернул subscription ID.

        """
        logger.info("Генерация XRay tg_id={}", tg_user.id)

        user: SUserOut = await self._limit_and_user_inf(tg_user)

        sub = user.current_subscription
        if sub is None or not sub.is_active:
            # 0 дней 3x-ui трактует как "бессрочно" — нельзя допустить, чтобы
            # пользователь без активной подписки получил такой конфиг.
            raise SubscriptionNotFoundError(tg_id=tg_user.id)

        now = datetime.now(settings_bot.core.tzinfo)
        end = sub.end_date
        if end and end.tzinfo is None:
            end = end.replace(tzinfo=settings_bot.core.tzinfo)

        if end is not None and end <= now:
            # is_active мог устареть (обновляется только планировщиком) —
            # если по факту срок уже прошёл, выдавать бессрочный
            # доступ нельзя, даже если флаг ещё не снят.
            raise SubscriptionNotFoundError(tg_id=tg_user.id)

        logger.debug("Подписка tg_id={} действует до {}", tg_user.id, end)
        adapter = self.xray_registry.get(name=location)
        async with xray_lock:
            sub_info, sub_url = await adapter.add_new_config(
                tg_id=tg_user.id,
                expires_at=end,
            )

        sub_ids = sub_info.get("sub_ids", [])
        config_ids = sub_info.get("config_ids", [])
        protocols = sub_info.get("protocols", [])

        if not sub_ids:
            raise RuntimeError("sub_ids пуст")

        file_name = sub_ids[0]
        pub_key = json.dumps(config_ids)

        try:
            await self.api_adapter.add_config(
                tg_id=user.telegram_id,
                file_name=file_name,
                pub_key=pub_key,
                node_name=location,
                backend=VPNBackend.XRAY,
                protocol=",".join(protocols),
                config_ids=config_ids,
            )
        except APIClientError:
            logger.error("Ошибка XRay tg_id={} rollback", tg_user.id)

            async with xray_lock:
                for cid in config_ids:
                    await adapter.delete_config(config_id=cid)

            raise

        return sub_url

    def _remnawave_tier(self, tg_id: int, sub: SSubscriptionOut) -> str:
        """Ключ `tier_map` для выдачи Remnawave с учётом роли пользователя.

        Админы (`settings_bot.core.admin_ids`) получают squad тира `admin`
        независимо от своей подписки — канареечное тестирование идёт на
        отдельном наборе squad, а не на боевом тарифе. Для остальных —
        уровень из подписки (`sub.type`, по умолчанию `standard`).

        Args:
            tg_id: Telegram ID пользователя (проверяется против `admin_ids`).
            sub: Действующая подписка пользователя.

        Returns
            str: Ключ в `[remnawave.tier_map]` — `admin` для админов, иначе
                значение `sub.type`.

        """
        if tg_id in settings_bot.core.admin_ids:
            return "admin"
        return sub.type or "standard"

    async def generate_remnawave_subscription(self, tg_user: TGUser) -> str:
        """Создаёт новый Remnawave-конфиг пользователя и сохраняет его в БД.

        Модель: один клик пользователя = один новый юзер на панели = одна
        строка `VPNConfig` в БД. Повторное нажатие кнопки даёт **новый**
        subscription URL под новое устройство — переиспользования URL между
        устройствами нет, лимит HWID на каждом конфиге — `REMNAWAVE_DEVICE_LIMIT`.
        Слотовый `check_limit` здесь НЕ применяется (в отличие от XRay):
        девайс-лимит обеспечивает сама панель по HWID, а слотовый учёт в окне
        миграции мешал бы перевыпуску ссылки — см. `_require_active_subscription`
        и #373.

        Алгоритм работы:
            1. Проверяет, что интеграция Remnawave включена.
            2. Через `_require_active_subscription` регистрирует пользователя и
               требует действующую подписку (БЕЗ проверки лимита слотов).
            3. Определяет `sub_type` (`_remnawave_tier`: для `admin_ids` —
               `admin`, иначе `current_subscription.type`), `expires_at`
               из `end_date` (`None` → бессрочная).
            4. Создаёт нового юзера на панели (`add_new_config` → POST).
            5. Сохраняет VPN-конфиг в БД (backend=remnawave,
               protocol=remnawave_sub).
            6. При ошибке записи в БД откатывает юзера на панели
               (`delete_config`), чтобы не плодить "осиротевших" юзеров
               Remnawave.

        Args:
            tg_user: Telegram-пользователь.

        Returns
            str: Ссылка на Remnawave-подписку (`subscription_url`).

        Raises
            AppError: Если Remnawave не настроен (`remnawave=None`).
            SubscriptionNotFoundError: Если у пользователя нет активной
                подписки или её срок уже истёк.
            APIClientError: При ошибке сохранения конфигурации в БД
                (после попытки отката на панели).
            RemnawaveError: При ошибке работы с панелью Remnawave.

        """
        if self.remnawave is None:
            raise AppError("Интеграция Remnawave не настроена")

        logger.info("Генерация Remnawave tg_id={}", tg_user.id)

        user, sub = await self._require_active_subscription(tg_user)

        end = sub.end_date
        if end and end.tzinfo is None:
            end = end.replace(tzinfo=settings_bot.core.tzinfo)

        sub_type = self._remnawave_tier(tg_user.id, sub)

        logger.debug(
            "Remnawave tg_id={} sub_type={} device_limit={} до {}",
            tg_user.id,
            sub_type,
            REMNAWAVE_DEVICE_LIMIT,
            end,
        )

        async with remnawave_lock:
            ids, subscription_url = await self.remnawave.add_new_config(
                tg_id=tg_user.id,
                expires_at=end,
                sub_type=sub_type,
                device_limit=REMNAWAVE_DEVICE_LIMIT,
            )

        config_ids = ids.get("remnawave", [])
        if not config_ids:
            raise RuntimeError("RemnawaveAdapter не вернул идентификатор пользователя")

        file_name = config_ids[0]

        try:
            await self.api_adapter.add_config(
                tg_id=user.telegram_id,
                file_name=file_name,
                pub_key=subscription_url,
                node_name=None,
                backend=VPNBackend.REMNAWAVE,
                protocol=VPNProtocol.REMNAWAVE_SUB,
                config_ids=config_ids,
            )
        except APIClientError:
            logger.error(
                "Ошибка сохранения Remnawave-конфига в БД tg_id={} — откат на панели",
                tg_user.id,
            )
            async with remnawave_lock:
                for cid in config_ids:
                    try:
                        await self.remnawave.delete_config(config_id=cid)
                    except PanelError as exc:
                        # Запись в БД не сохранилась, но пользователь на
                        # панели остался — админ должен удалить вручную.
                        logger.critical(
                            "Откат Remnawave-пользователя не удался tg_id={} id={}: {}",
                            tg_user.id,
                            cid,
                            exc,
                        )
            raise

        return subscription_url

    def _adapter_for(
        self, cfg: SVPNConfigOut
    ) -> ThreeXUIAdapter | RemnawaveAdapter | None:
        """Возвращает адаптер панели для конкретной VPN-конфигурации.

        Выбор идёт по `cfg.backend`:
            - `REMNAWAVE` → `self.remnawave` (может быть `None`, если
              интеграция отключена/удалена — вызывающий код должен
              деградировать до "пропустить этот конфиг");
            - прочие бэкенды с `node_name` → XRay-адаптер соответствующей
              ноды (через `xray_registry.get_optional`).

        AmneziaWG сюда не маршрутизируется (управляется по SSH, не
        через панель) — для него возвращается `None`.

        Args:
            cfg: VPN-конфиг из БД.

        Returns
            ThreeXUIAdapter | RemnawaveAdapter | None: Адаптер панели,
                либо `None`, если бэкенд не управляется через панель или
                соответствующая нода/интеграция недоступна.

        """
        if cfg.backend == VPNBackend.REMNAWAVE:
            return self.remnawave
        if cfg.node_name is None:
            return None
        return self.xray_registry.get_optional(cfg.node_name)

    @staticmethod
    def _group_xray_config_ids(
        configs: list[SVPNConfigOut],
    ) -> tuple[dict[str, set[str]], set[str]]:
        """Группирует `config_id` XRay-конфигов пользователя по ноде.

        Конфиги, у которых `node_name` уже известен (заполняется при создании,
        см. `generate_xray_subscription`), группируются по ноде — можно
        обратиться сразу к нужному адаптеру вместо перебора всех
        зарегистрированных нод. Конфиги старого формата (созданы до появления
        `node_name`/`config_ids`) возвращаются отдельным множеством — по ним
        по-прежнему приходится перебирать все ноды (см. `xray_registry.all()`
        в вызывающем коде).

        Берутся только конфиги с `backend=XRAY` и заполненным `config_ids`.
        Раньше для записей без `config_ids` (старые, до появления этого поля)
        он парсился из `pub_key` — перегрузка одного поля под два бэкенда;
        миграция `1a242e081dff` заполнила `config_ids` для всех
        таких записей, поэтому парсинг не нужен — WireGuard-конфиги просто
        пропускаются по `backend` (они не хранят срок действия на сервере —
        продлевать там нечего).

        Args:
            configs: Список VPN-конфигов пользователя.

        Returns
            tuple[dict[str, set[str]], set[str]]:
                (config_id по нодам, config_id без известной ноды).

        """
        by_node: dict[str, set[str]] = {}
        legacy: set[str] = set()
        for config in configs:
            if config.backend != VPNBackend.XRAY or config.config_ids is None:
                continue
            if config.node_name:
                by_node.setdefault(config.node_name, set()).update(config.config_ids)
            else:
                legacy.update(config.config_ids)
        return by_node, legacy

    async def extend_user_xray_subscription(self, user: SUserOut) -> list[str]:
        """Продлевает существующие XRay-конфигурации пользователя на всех нодах.

        Вызывается при продлении/активации платной подписки: сама подписка
        живёт в БД `api/`, но выданные ранее XRay-конфиги на панелях 3x-ui
        хранят свой собственный `expiryTime` и не продлеваются вместе с ней
        автоматически — без этого метода пользователь после оплаты продления
        всё равно терял бы доступ по старому сроку.

        Не создаёт новых конфигов (в отличие от `generate_xray_subscription`) —
        только обновляет `expiryTime` уже существующих, поэтому у
        пользователя без активной подписки или без XRay-конфигов — это no-op.

        Args:
            user: Пользователь с уже применённой (продлённой) подпиской —
                `current_subscription.end_date` используется как новая точка
                отсчёта оставшихся дней.

        Returns
            list[str]: `config_id` продлённых XRay-конфигураций. Пустой
                список, если у пользователя нет активной подписки или
                XRay-конфигов — это не ошибка.

        Raises
            PanelError: Если у пользователя есть XRay-конфиги, но продлить
                их не удалось ни на одной из зарегистрированных нод.

        """
        sub = user.current_subscription
        if sub is None or not sub.is_active:
            logger.debug(
                "Нет активной подписки — пропуск продления XRay tg_id={}",
                user.telegram_id,
            )
            return []

        now = datetime.now(settings_bot.core.tzinfo)
        end = sub.end_date
        if end and end.tzinfo is None:
            end = end.replace(tzinfo=settings_bot.core.tzinfo)

        # `end=None` (бессрочная подписка) и «end уже в прошлом» (срок истёк/
        # истекает сегодня) — разные ситуации, раньше схлопнутые в одну
        # ветку «пропустить». Бессрочной подписке продление НУЖНО:
        # выданный ранее конфиг хранит свой собственный expiryTime и не
        # станет бессрочным сам. Истинно истёкшей — действительно no-op.
        is_unlimited = end is None

        if end is not None and end <= now:
            logger.debug(
                "Подписка истекла — пропуск продления XRay tg_id={}",
                user.telegram_id,
            )
            return []

        by_node, legacy = self._group_xray_config_ids(user.vpn_configs)
        if not by_node and not legacy:
            logger.debug(
                "У пользователя tg_id={} нет XRay-конфигов для продления",
                user.telegram_id,
            )
            return []

        logger.info(
            "Продление XRay-конфигов tg_id={} by_node={} legacy={} unlimited={} end={}",
            user.telegram_id,
            by_node,
            legacy,
            is_unlimited,
            end,
        )

        # Бессрочной подписке конфиги не продлеваются до момента — им снимают
        # срок действия целиком. См. предупреждение о непроверенном
        # поведении панели в докстринге set_unlimited_config. Иначе —
        # абсолютный момент `end`, тот же, что получает `add_new_config` при
        # выдаче (раньше здесь считались days через timedelta.days,
        # что теряло до суток оплаченного срока на каждом продлении). `cast`
        # здесь безопасен: ветка `extend_config` берётся только когда
        # `is_unlimited` ложно, то есть `end is not None`.
        extend_fn: Callable[[ThreeXUIAdapter, Iterable[str]], Awaitable[list[str]]] = (
            (lambda adapter, ids: adapter.set_unlimited_config(config_ids=list(ids)))
            if is_unlimited
            else (
                lambda adapter, ids: adapter.extend_config(
                    config_ids=list(ids), expires_at=cast(datetime, end)
                )
            )
        )

        extended: list[str] = []
        pending: set[str] = set()
        last_error: PanelError | None = None

        async with xray_lock:
            for node_name, ids in by_node.items():
                adapter = self.xray_registry.get_optional(node_name)
                if adapter is None:
                    # Нода была удалена из конфигурации после создания
                    # конфига — деградируем до перебора наравне с legacy.
                    legacy.update(ids)
                    continue
                try:
                    done = await extend_fn(adapter, ids)
                except ThreeXUIConfigNotFoundError:
                    pending.update(ids)
                    continue
                except PanelError as exc:
                    logger.warning(
                        "Ошибка продления XRay-конфигов tg_id={} на {}: {}",
                        user.telegram_id,
                        adapter,
                        exc,
                    )
                    last_error = exc
                    pending.update(set(ids) - set(done))
                    continue
                extended.extend(done)
                pending.update(set(ids) - set(done))

            for adapter in self.xray_registry.all() if legacy else []:
                if not legacy:
                    break
                try:
                    done = await extend_fn(adapter, legacy)
                except ThreeXUIConfigNotFoundError:
                    continue
                except PanelError as exc:
                    logger.warning(
                        "Ошибка продления XRay-конфигов tg_id={} на {}: {}",
                        user.telegram_id,
                        adapter,
                        exc,
                    )
                    last_error = exc
                    continue
                extended.extend(done)
                legacy.difference_update(done)
            pending.update(legacy)

        if pending:
            logger.error(
                "Не удалось продлить часть XRay-конфигов tg_id={} config_ids={}",
                user.telegram_id,
                pending,
            )
            raise last_error or ThreeXUIConfigNotFoundError(config_ids=list(pending))

        logger.info(
            "XRay-конфиги продлены tg_id={} config_ids={}",
            user.telegram_id,
            extended,
        )
        return extended

    async def sync_remnawave_tier(self, user: SUserOut) -> None:
        """Синхронизирует squad'ы Remnawave-конфигов пользователя с его тарифом.

        Вызывается после оплаты/смены подписки: тариф в БД `api/` уже
        обновлён, но выданные ранее Remnawave-пользователи на панели
        остаются в squad'ах того уровня, с которым были созданы — без
        синхронизации смена тарифа (например, standard -> premium) не
        открывала бы доступ к новым squad'ам. Если интеграция Remnawave
        отключена (`self.remnawave is None`) или у пользователя нет
        подписки — no-op.

        Args:
            user: Пользователь с уже применённой (продлённой/изменённой)
                подпиской.

        Raises
            RemnawaveError: Если `sub.type` не замаплен в `tier_map` на
                панели — вызывающий код логирует и не поднимает выше, чтобы
                не откатывать уже прошедшую оплату.
            PanelError: При ошибке работы с панелью Remnawave — тот же
                принцип, пробрасывается вызывающему коду для логирования.

        """
        if self.remnawave is None:
            return

        sub = user.current_subscription
        if sub is None:
            return

        sub_type = self._remnawave_tier(user.telegram_id, sub)

        for cfg in user.vpn_configs:
            if cfg.backend != VPNBackend.REMNAWAVE:
                continue
            for config_id in cfg.config_ids or []:
                await self.remnawave.set_tier(config_id, sub_type)

    async def _delete_from_ssh_nodes(
        self, pub_key: str, file_name: str, node_name: str | None = None
    ) -> tuple[bool, bool]:
        """Пытается удалить конфиг WireGuard на Amnezia-нодах.

        Если `node_name` известен (заполняется при создании конфига, см.
        `generate_user_config`) и такая нода реально сконфигурирована —
        пробует удалить только на ней, без обращения к остальным. Если
        `node_name` не передан или ноды с таким именем больше нет — старое
        поведение: перебор всех нод (нужно для записей, созданных до
        появления `node_name`, либо если нода была переименована/удалена).

        Для каждой ноды пробует только те версии контейнера, которые для
        неё реально настроены в `settings_bot.vpn.nodes` (`container` —
        всегда, `container_old` — только если задан), а не обе версии
        вслепую по умолчанию классов. Раньше код всегда пробовал оба
        клиента (`AsyncSSHClientWG`/`AsyncSSHClientWG2`) с их именами
        контейнеров "по умолчанию" — из-за этого на нодах без старого
        контейнера (например, там, где `container_old` не задан) попытка
        гарантированно проваливалась ошибкой подключения к
        несуществующему контейнеру, и это ошибочно считалось реальным
        сбоем, блокируя сценарий "конфига уже нигде нет — можно чистить БД".

        Args:
            pub_key: Публичный ключ WireGuard-клиента.
            file_name: Имя файла — только для логирования.
            node_name: Имя ноды, на которой создан конфиг, если известно.

        Returns
            tuple[bool, bool]: (найден_и_удалён, была_ошибка_соединения).

        """
        nodes: Iterable[VPNNode] = settings_bot.vpn.nodes.values()
        if node_name is not None:
            known_node = settings_bot.vpn.nodes.get(node_name)
            if known_node is not None:
                nodes = [known_node]

        had_error = False
        for server_info in nodes:
            attempts: list[tuple[type[AsyncSSHClientWG], str]] = [
                (AsyncSSHClientWG2, server_info.container)
            ]
            if server_info.container_old:
                attempts.append((AsyncSSHClientWG, server_info.container_old))

            for client_cls, container in attempts:
                try:
                    async with client_cls(
                        host=server_info.host,
                        username=server_info.username,
                        container=container,
                        use_local=server_info.use_local,
                        location_prefix=server_info.location_prefix,
                    ) as ssh_client:
                        if await ssh_client.full_delete_user(public_key=pub_key):
                            logger.info(
                                "Конфиг {} удалён через {} ({}) на {}",
                                file_name,
                                client_cls.__name__,
                                container,
                                server_info.host,
                            )
                            return True, False
                except (AmneziaError, BrokenPipeError) as e:
                    logger.warning(
                        "Не удалось удалить {} через {} ({}) на {}: {}",
                        file_name,
                        client_cls.__name__,
                        container,
                        server_info.host,
                        e,
                    )
                    had_error = True
        return False, had_error

    async def _delete_from_xray(
        self,
        file_name: str,
        node_name: str | None = None,
        config_ids: list[str] | None = None,
    ) -> tuple[bool, bool]:
        """Пытается удалить конфиг XRay на панелях 3x-ui.

        Если `node_name` известен и адаптер для такой ноды зарегистрирован —
        удаляет только на ней. Иначе (старая запись без `node_name`, либо
        нода с тех пор пропала из реестра) — перебирает все зарегистрированные
        ноды, как раньше.

        `config_ids=None` означает, что конфига в 3x-ui нет (вызывающий код
        передаёт `config.config_ids` из БД — для XRay-конфигов он всегда
        заполнен после миграции `1a242e081dff`).

        Args:
            file_name: Имя файла — только для логирования.
            node_name: Имя ноды, на которой создан конфиг, если известно.
            config_ids: Список config_id.

        Returns
            tuple[bool, bool]: (найден_и_удалён, была_ошибка_запроса).

        """
        if config_ids is None:
            return False, False

        adapters = self.xray_registry.all()
        known_adapter = self.xray_registry.get_optional(node_name)
        if known_adapter is not None:
            adapters = [known_adapter]

        deleted_any = False
        had_error = False
        for adapter in adapters:
            for config_id in config_ids:
                try:
                    if await adapter.delete_config(config_id=config_id):
                        deleted_any = True
                except (APIClientError, PanelError) as e:
                    logger.warning(
                        "Ошибка удаления config_id={} в {}: {}",
                        config_id,
                        adapter,
                        e,
                    )
                    had_error = True
        if deleted_any:
            logger.info("Конфиг {} удалён через 3x-ui", file_name)
        return deleted_any, had_error

    async def revoke_config_access(self, config: SVPNConfigOut) -> bool:
        """Отзывает доступ конфига на нодах/панелях, не трогая запись в БД.

        Если `config.backend` известен (заполняется при создании, см.
        `generate_user_config`/`generate_xray_subscription`) — пробует
        удалить только на соответствующем бэкенде, без обращения ко второму.
        Для старых записей без `backend` — как раньше: сначала WireGuard
        (Amnezia, по SSH), затем, если не найден — XRay (3x-ui). В обоих
        случаях `config.node_name` (если известен) используется для прямого
        обращения к нужной ноде вместо перебора всех зарегистрированных.
        Remnawave-конфиг (`backend=remnawave`) удаляется на единственной
        панели по `config_ids` через `_adapter_for`, без SSH/3x-ui.

        Отдельный от `delete_user_config` метод нужен каналу api → bot
        (`bot/internal`): там запись в БД удаляет сам `api/` и только после
        положительного ответа, поэтому бот не должен удалять её сам.

        Args:
            config: Конфиг, доступ которого нужно отозвать.

        Returns
            bool: True, если конфиг был реально найден и удалён на внешнем
            сервисе; False, если он нигде не найден (и ошибок связи не было).

        Raises
            VPNConfigDeletionFailedError: Если при удалении произошла ошибка
                соединения — отзыв не подтверждён, запись в БД трогать
                небезопасно.

        """
        if config.backend == VPNBackend.REMNAWAVE:
            return await self._delete_from_remnawave(config)

        deleted = False
        had_error = False

        if config.backend != VPNBackend.XRAY:
            async with ssh_lock:
                deleted, had_error = await self._delete_from_ssh_nodes(
                    config.pub_key, config.file_name, node_name=config.node_name
                )

        if not deleted and config.backend != VPNBackend.AMNEZIA:
            async with xray_lock:
                deleted, xray_error = await self._delete_from_xray(
                    config.file_name,
                    node_name=config.node_name,
                    config_ids=config.config_ids,
                )
                had_error = had_error or xray_error

        if not deleted and had_error:
            raise VPNConfigDeletionFailedError(file_name=config.file_name)

        logger.info(
            "Итог отзыва доступа конфига {}: {}",
            config.file_name,
            "найден и удалён на ноде" if deleted else "не найден ни на одной ноде",
        )
        return deleted

    async def _delete_from_remnawave(self, config: SVPNConfigOut) -> bool:
        """Удаляет Remnawave-конфиг на панели по его `config_ids`.

        Remnawave — одна панель, а не перебор нод: адаптер берётся через
        `_adapter_for`. Если интеграция отключена (`remnawave=None`) —
        подтвердить удаление на панели нечем, поэтому поднимается
        `VPNConfigDeletionFailedError`, чтобы не потерять запись в БД.

        Args:
            config: Remnawave-конфиг (`backend=remnawave`) для удаления.

        Returns
            bool: True, если пользователь был найден и удалён на панели;
            False, если его там уже не было (а ошибок связи не случилось).

        Raises
            VPNConfigDeletionFailedError: Интеграция отключена либо удаление
                завершилось ошибкой панели — отзыв не подтверждён, запись в
                БД трогать небезопасно.

        """
        adapter = self._adapter_for(config)
        if adapter is None:
            logger.warning(
                "Remnawave-конфиг {}, но интеграция отключена — удаление не подтверждено",
                config.file_name,
            )
            raise VPNConfigDeletionFailedError(file_name=config.file_name)

        deleted = False
        had_error = False
        async with remnawave_lock:
            for config_id in config.config_ids or []:
                try:
                    if await adapter.delete_config(config_id=config_id):
                        deleted = True
                except PanelError as exc:
                    logger.warning(
                        "Ошибка удаления Remnawave config_id={}: {}", config_id, exc
                    )
                    had_error = True

        if not deleted and had_error:
            raise VPNConfigDeletionFailedError(file_name=config.file_name)
        return deleted

    async def extend_user_remnawave_subscription(self, user: SUserOut) -> list[str]:
        """Продлевает срок действия Remnawave-конфигов пользователя после оплаты.

        Аналог `extend_user_xray_subscription`, но для единственной панели:
        `expireAt` выданных ранее remnawave-пользователей не продлевается
        вместе с подпиской в БД сам по себе. Бессрочной подписке (`end=None`)
        срок снимается целиком (`set_unlimited_config`), иначе проставляется
        абсолютный момент `end`. no-op при выключенной интеграции, отсутствии
        активной подписки или remnawave-конфигов — это не ошибка.

        Args:
            user: Пользователь с уже применённой (продлённой) подпиской —
                `current_subscription.end_date` задаёт новый `expireAt`.

        Returns
            list[str]: `config_id`, которые реально были найдены и обновлены.

        Raises
            PanelError: При ошибке работы с панелью Remnawave.

        """
        if self.remnawave is None:
            return []

        sub = user.current_subscription
        if sub is None or not sub.is_active:
            return []

        now = datetime.now(settings_bot.core.tzinfo)
        end = sub.end_date
        if end and end.tzinfo is None:
            end = end.replace(tzinfo=settings_bot.core.tzinfo)

        if end is not None and end <= now:
            return []

        config_ids = [
            config_id
            for cfg in user.vpn_configs
            if cfg.backend == VPNBackend.REMNAWAVE and cfg.config_ids
            for config_id in cfg.config_ids
        ]
        if not config_ids:
            return []

        async with remnawave_lock:
            if end is None:
                return await self.remnawave.set_unlimited_config(config_ids)
            return await self.remnawave.extend_config(config_ids, end)

    async def delete_user_config(self, tg_id: int, config: SVPNConfigOut) -> bool:
        """Удаляет конфиг пользователя из внешнего сервиса и из БД.

        Отзыв доступа на нодах — `revoke_config_access`. Если конфиг не
        найден нигде, но и ошибок соединения не было — считаем его уже
        отсутствующим и всё равно удаляем запись из БД. Если были реальные
        ошибки — запись в БД не трогаем, чтобы не потерять её без
        фактического удаления.

        Args:
            tg_id: Telegram ID владельца конфига (для атрибуции в API).
            config: Конфиг для удаления.

        Returns
            bool: True, если конфиг был реально найден и удалён на внешнем
            сервисе; False, если он нигде не был найден (но запись в БД
            всё равно удалена).

        Raises
            VPNConfigDeletionFailedError: Если при удалении произошла ошибка
                соединения и небезопасно удалять запись из БД.

        """
        deleted = await self.revoke_config_access(config)

        if not deleted:
            logger.warning(
                "Конфиг {} не найден ни в Amnezia, ни в 3x-ui — удаляю только из БД",
                config.file_name,
            )

        await self.api_adapter.delete_config(
            file_name=config.file_name,
            pub_key=config.pub_key,
            tg_id=tg_id,
        )
        return deleted
