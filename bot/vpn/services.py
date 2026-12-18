import asyncio
import uuid
from collections.abc import Callable, Iterable
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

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
from bot.core.config import AwgrSettings, VPNNode, settings_bot
from bot.users.adapter import UsersAPIAdapter
from bot.users.schemas import SSubscriptionOut, SUser, SUserOut, SVPNConfigOut
from bot.vpn.adapter import VPNAPIAdapter
from bot.vpn.utils.amnezia_exceptions import AmneziaError
from bot.vpn.utils.amnezia_link import build_vpn_link, endpoint_port, parse_wg_conf
from bot.vpn.utils.amnezia_wg import (
    AsyncSSHClientWG,
    AsyncSSHClientWG2,
    AsyncSSHClientWG3,
)
from bot.vpn.utils.awgr.adapter import AwgRouterAdapter
from bot.vpn.utils.awgr.exceptions import AwgrClientNotFoundError
from bot.vpn.utils.config_bundle import write_bundle
from bot.vpn.utils.mtproto import HostDockerSSHClient, MTProtoProxy
from bot.vpn.utils.panel_protocol import PanelAdapter
from bot.vpn.utils.remnawave.adapter import RemnawaveAdapter
from shared.enums.vpn_enum import VPNBackend, VPNProtocol
from shared.vpn.locations import RU_AUTO_NODE

ssh_lock = asyncio.Lock()
remnawave_lock = asyncio.Lock()

# HWID-лимит на один Remnawave-конфиг. Именно 2, а не 1: пользователь
# получает конфиг на телефоне, а потом переносит ту же ссылку на компьютер —
# панель считает это двумя устройствами, и при лимите 1 перенос молча ломался
# бы (на телефоне проверил, на компьютере уже не работает). Запас на
# переустановку клиента здесь же: первый HWID держится до явного сброса на
# панели. Число конфигов при этом ограничено слотовым лимитом тарифа
# (`DEVICE_LIMITS`), один конфиг = один слот.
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


def subscription_end_aware(sub: SSubscriptionOut) -> datetime | None:
    """Возвращает дату окончания подписки в таймзоне приложения.

    `api/` отдаёт `end_date` без таймзоны, а сравнивать её приходится с
    `datetime.now(settings_bot.core.tzinfo)` — наивную дату такое сравнение
    роняет с `TypeError`.

    Args:
        sub (SSubscriptionOut): Подписка пользователя.

    Returns
        datetime | None: Дата окончания с таймзоной, либо `None` у
            бессрочной подписки.

    """
    end = sub.end_date
    if end is not None and end.tzinfo is None:
        return end.replace(tzinfo=settings_bot.core.tzinfo)
    return end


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
    """Сервис управления VPN-конфигурациями и подписками панели.

    Отвечает за:
        - проверку лимитов пользователей
        - генерацию VPN/WireGuard-конфигураций
        - создание MTProto proxy-ссылок
        - выдачу и продление подписок Remnawave
        - каскадную выдачу локаций через панель AWG-Router
        - сохранение конфигураций в БД

    Attributes
        api_adapter: Адаптер для работы с VPN API.
        user_adapter: Адаптер для работы с пользователями.
        remnawave: Адаптер панели Remnawave.
        awgr: Адаптер панели AWG-Router (каскадная выдача локаций). Несёт в
            себе и секцию `[awgr]` (`awgr.settings`), поэтому «каскад
            настроен» — это одна проверка `self.awgr is None`, а не две
            независимые.

    """

    def __init__(
        self,
        adapter: VPNAPIAdapter,
        user_adapter: UsersAPIAdapter,
        remnawave: RemnawaveAdapter | None = None,
        awgr: AwgRouterAdapter | None = None,
    ) -> None:
        """Инициализирует сервис управления VPN-конфигурациями.

        Args:
            adapter: Адаптер для взаимодействия с VPN API.
            user_adapter: Адаптер для работы с пользователями.
            remnawave: Адаптер панели Remnawave. `None`, если интеграция
                не включена — выдача Remnawave-подписки в этом случае
                недоступна (`generate_remnawave_subscription` поднимет
                `AppError`), а кнопка в клавиатуре не появляется.
            awgr: Адаптер панели AWG-Router (каскад). `None`, если секции
                `[awgr]` нет или она выключена — кнопки локаций в этом случае
                работают прежним прямым путём по SSH, даже если у ноды задан
                `cascade_exit`.

        """
        self.api_adapter = adapter
        self.user_adapter = user_adapter
        self.remnawave = remnawave
        self.awgr = awgr

    def cascade_exit_for(self, node: VPNNode) -> str | None:
        """Выход панели для локации, если её выдача идёт каскадом.

        Единая точка решения «каскад или прямой путь» для роутера и сервиса:
        каскад включается, только когда у ноды задан `cascade_exit` И
        интеграция с панелью включена. Иначе нода с `cascade_exit` при
        выключенной секции `[awgr]` давала бы отказ вместо прежней прямой
        выдачи.

        Args:
            node: Конфигурация ноды-локации.

        Returns
            str | None: Значение `cascade_exit` ноды либо `None`, если
                локация выдаётся прямым путём.

        """
        if self.awgr is None:
            return None
        return node.cascade_exit

    async def _register(self, tg_user: TGUser) -> SUserOut:
        """Регистрирует пользователя в `api/` и возвращает его запись."""
        user, _ = await self.user_adapter.register(
            SUser(
                telegram_id=tg_user.id,
                username=tg_user.username,
                first_name=tg_user.first_name,
                last_name=tg_user.last_name,
            )
        )
        return user

    async def _enforce_config_limit(self, user: SUserOut) -> None:
        """Требует свободный слот конфига по тарифу пользователя.

        Args:
            user: Пользователь из `api/`.

        Raises
            VPNLimitError: Если лимит конфигов тарифа уже исчерпан.

        """
        logger.debug("Проверка лимитов пользователя tg_id={}", user.telegram_id)

        limit = await self.api_adapter.check_limit(tg_id=user.telegram_id)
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

        logger.debug("Лимит ок tg_id={}", user.telegram_id)

    async def _limit_and_user_inf(self, tg_user: TGUser) -> SUserOut:
        """Проверяет лимит пользователя и возвращает пользователя из БД.

        Args:
            tg_user (TGUser): Telegram-пользователь.

        Raises
            VPNLimitError: Если пользователь достиг лимита конфигураций.

        Returns
            SUserOut: Объект пользователя из БД.

        """
        user = await self._register(tg_user)
        await self._enforce_config_limit(user)
        return user

    async def _require_slot_and_subscription(
        self, tg_user: TGUser
    ) -> tuple[SUserOut, SSubscriptionOut]:
        """Требует свободный слот конфига И действующую подписку.

        Слотовый лимит (`_limit_and_user_inf`) применяется к панельной выдаче
        так же, как к Amnezia: одна подписка Remnawave считается одним
        конфигом, несмотря на то что покрывает все локации сразу. На окно
        миграции лимит здесь обходился — пользователь с забитыми 3x-ui-слотами
        иначе не смог бы перевыпустить ссылку на ноде, которую гасили (#373).
        Конфигов `backend='xray'` в БД больше нет, обход снят (#426).

        Проверка подписки своя, а не из `check_limit`: нужен не только флаг
        `is_active` (его снимает планировщик, он может устареть), но и сверка
        `end_date` с текущим моментом — иначе истёкшая подписка успеет
        получить доступ до следующего прогона планировщика.

        Порядок гейтов — подписка, затем слот: `check_limit` на стороне `api/`
        сам падает `SubscriptionNotFoundError` у пользователя без активной
        подписки (см. `VPNConfigDAO.get_limit_status`), и без явной проверки
        причина отказа зависела бы от того, какой гейт сработал первым.

        Args:
            tg_user: Telegram-пользователь.

        Returns
            tuple[SUserOut, SSubscriptionOut]: Пользователь из БД и его
                действующая подписка.

        Raises
            VPNLimitError: Достигнут лимит конфигов тарифа.
            SubscriptionNotFoundError: Нет активной подписки либо её срок
                уже истёк.

        """
        user = await self._register(tg_user)

        sub = user.current_subscription
        if sub is None or not sub.is_active:
            raise SubscriptionNotFoundError(tg_id=tg_user.id)

        now = datetime.now(settings_bot.core.tzinfo)
        end = subscription_end_aware(sub)
        if end is not None and end <= now:
            raise SubscriptionNotFoundError(tg_id=tg_user.id)

        await self._enforce_config_limit(user)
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

    async def generate_cascade_config(
        self,
        tg_user: TGUser,
        server_info: VPNNode,
        node_name: str,
    ) -> tuple[Path, Path, Path, str]:
        """Выдаёт конфиг локации через каскад: РФ-вход плюс выход этой страны.

        Пользователь подключается к панели AWG-Router на РФ-входе, а она
        уводит его трафик на выход нужной страны (`cascade_exit` ноды).
        Файлы те же три, что у прямого пути, и с теми же именами — для
        пользователя кнопка не меняется.

        Алгоритм работы:
            1. Требует действующую подписку и свободный слот конфига
               (`_require_slot_and_subscription`) — те же гейты, что у
               панельной выдачи Remnawave.
            2. Приводит `cascade_exit` ноды к идентификатору выхода панели
               (принимается имя, интерфейс или id).
            3. Заводит клиента на панели: выход, срок из `end_date` подписки,
               заметка с `tg_id` для связи записи панели с пользователем.
            4. Забирает у панели текст `.conf` и готовую ссылку `vpn://`.
            5. Пишет файлы и сохраняет `VPNConfig` в БД.
            6. При ошибке записи в БД удаляет клиента на панели, чтобы не
               оставлять доступ, которого нет в учёте.

        Args:
            tg_user: Telegram-пользователь.
            server_info: Конфигурация ноды-локации (нужен `cascade_exit` и
                `location_prefix` для имён файлов).
            node_name: Ключ ноды в `settings_bot.vpn.nodes` — пишется в
                `VPNConfig.node_name`, по нему админка показывает страну.

        Returns
            tuple[Path, Path, Path, str]: Пути к `.conf`, `.vpn`, QR-коду и
                публичный ключ клиента панели.

        Raises
            AppError: Интеграция с панелью выключена либо у ноды не задан
                `cascade_exit`.
            VPNLimitError: Достигнут лимит конфигов тарифа.
            SubscriptionNotFoundError: Нет действующей подписки.
            AwgrError: Ошибка панели AWG-Router.
            APIClientError: Ошибка сохранения конфига в БД (после попытки
                отката на панели).

        """
        exit_ref = self.cascade_exit_for(server_info)
        if self.awgr is None or exit_ref is None:
            raise AppError(
                f"Каскад не настроен для локации {node_name}: "
                f"нет секции [awgr] либо не задан cascade_exit"
            )

        logger.info(
            "Генерация каскадного конфига tg_id={} loc={}", tg_user.id, node_name
        )

        user, sub = await self._require_slot_and_subscription(tg_user)
        end = subscription_end_aware(sub)

        exit_id = await self.awgr.resolve_exit(exit_ref)
        return await self._issue_awgr_config(
            awgr=self.awgr,
            user=user,
            end=end,
            node_name=node_name,
            location_prefix=server_info.location_prefix,
            exit_id=exit_id,
        )

    async def generate_ru_auto_config(
        self, tg_user: TGUser
    ) -> tuple[Path, Path, Path, str]:
        """Выдаёт конфиг «RU авто»: РФ-вход, страну выбирает панель.

        В отличие от кнопки локации, выход не фиксируется: клиенту пишется
        личное правило с группой выходов его тарифа
        (`[awgr.tier_exits]`/`[awgr.tier_map]`), и дальше панель сама
        распределяет его между ними по загрузке, а с упавшего выхода уводит.
        Стандартная подписка получает свою группу, премиум — расширенную.

        Названием подключения в приложении идёт префикс РФ-входа, а не страна
        выхода: страна у этого конфига не одна и со временем меняется.

        Args:
            tg_user: Telegram-пользователь.

        Returns
            tuple[Path, Path, Path, str]: Пути к `.conf`, `.vpn`, QR-коду и
                публичный ключ клиента панели.

        Raises
            AppError: Интеграция с панелью выключена либо `[awgr.tier_exits]`
                не задан (кнопки в этом случае нет — значит, устаревшее меню).
            VPNLimitError: Достигнут лимит конфигов тарифа.
            SubscriptionNotFoundError: Нет действующей подписки.
            AwgrError: Ошибка панели AWG-Router.
            APIClientError: Ошибка сохранения конфига в БД (после попытки
                отката на панели).

        """
        if self.awgr is None:
            raise AppError("RU авто недоступен: интеграция с панелью выключена")

        logger.info("Генерация конфига RU авто tg_id={}", tg_user.id)

        user, sub = await self._require_slot_and_subscription(tg_user)
        end = subscription_end_aware(sub)

        tier = self._remnawave_tier(user.telegram_id, sub)
        refs = self.awgr.settings.exits_for_tier(tier)
        if not refs:
            raise AppError(
                f"RU авто не настроен для тарифа {tier}: "
                f"нет выходов в [awgr.tier_exits]"
            )
        balance = [await self.awgr.resolve_exit(ref) for ref in refs]

        return await self._issue_awgr_config(
            awgr=self.awgr,
            user=user,
            end=end,
            node_name=RU_AUTO_NODE,
            location_prefix=self._entry_node(self.awgr.settings).location_prefix,
            balance=balance,
        )

    async def _issue_awgr_config(
        self,
        *,
        awgr: AwgRouterAdapter,
        user: SUserOut,
        end: datetime | None,
        node_name: str,
        location_prefix: str,
        exit_id: str | None = None,
        balance: list[str] | None = None,
    ) -> tuple[Path, Path, Path, str]:
        """Заводит клиента на панели, собирает файлы и пишет `VPNConfig`.

        Общая часть обеих кнопок каскада — локации (фиксированный `exit_id`)
        и «RU авто» (группа `balance`): различается только маршрут, который
        задаётся клиенту на панели.

        Args:
            awgr: Адаптер панели. Передаётся параметром, а не берётся из
                `self.awgr`: обе точки входа уже убедились, что каскад
                настроен, и повторная проверка была бы недостижимой веткой.
            user: Пользователь с уже проверенными подпиской и лимитом слотов.
            end: Момент окончания доступа; `None` — бессрочно.
            node_name: Значение `VPNConfig.node_name` — ключ ноды либо
                `RU_AUTO_NODE`.
            location_prefix: Префикс для имён файлов и названия подключения.
            exit_id: Фиксированный выход панели.
            balance: Группа выходов для балансировки (взаимоисключима с
                `exit_id`).

        Returns
            tuple[Path, Path, Path, str]: Пути к `.conf`, `.vpn`, QR-коду и
                публичный ключ клиента панели.

        Raises
            AwgrError: Ошибка панели AWG-Router.
            APIClientError: Ошибка сохранения конфига в БД (после попытки
                отката на панели).

        """
        entry = self._entry_node(awgr.settings)
        file_stem = uuid.uuid4().hex[:6]
        client_name = f"{user.username or user.telegram_id}_{file_stem}"

        public_key = await awgr.add_new_config(
            name=client_name,
            exit_id=exit_id,
            balance=balance,
            expires_at=end,
            note=f"tg_id={user.telegram_id}",
            host=awgr.settings.client_host,
        )

        try:
            config = await awgr.fetch_config(public_key)
            file_conf, file_vpn, file_qr = await write_bundle(
                name=file_stem,
                location_prefix=location_prefix,
                conf_text=config.conf,
                vpn_link=self._cascade_vpn_link(
                    conf_text=config.conf,
                    location_prefix=location_prefix,
                    container=entry.container,
                ),
            )
            await self.api_adapter.add_config(
                tg_id=user.telegram_id,
                file_name=(f"{file_conf.name} / {file_vpn.name} / {file_qr.name}"),
                pub_key=public_key,
                node_name=node_name,
                backend=VPNBackend.AWGR,
                protocol=VPNProtocol.for_wg(entry.protocol_version).value,
                config_ids=[public_key],
            )
        except (APIClientError, AppError):
            logger.error(
                "Каскадный конфиг не сохранён tg_id={} — откат клиента панели pk={}",
                user.telegram_id,
                public_key,
            )
            try:
                await awgr.delete_config(public_key)
            except PanelError as rollback_exc:
                # Откат не подменяет исходную ошибку — наверх уходит причина
                # отказа. Клиент остаётся на панели, нужна ручная очистка,
                # и это фиксируется только логом.
                logger.critical(
                    "Откат клиента панели не удался (остался на панели, "
                    "удалить вручную) tg_id={} pk={}: {}",
                    user.telegram_id,
                    public_key,
                    rollback_exc,
                )
            raise

        logger.info(
            "Каскадный конфиг выдан tg_id={} pk={} loc={}",
            user.telegram_id,
            public_key,
            node_name,
        )
        return file_conf, file_vpn, file_qr, public_key

    @staticmethod
    def _entry_node(settings: AwgrSettings) -> VPNNode:
        """Нода РФ-входа каскада (`[awgr] entry_node`).

        От неё каскадный конфиг берёт всё, что относится к точке
        подключения, а не к стране выхода: префикс локации (название
        подключения у «RU авто»), имя контейнера для ссылки `vpn://` и
        версию протокола обфускации — клиент подключается именно ко входу,
        набор параметров задаёт его `awg0.conf`.

        Существование ноды гарантирует `Settings._validate_cascade_entry_node`:
        при включённом каскаде конфиг без неё не проходит валидацию, поэтому
        подставлять умолчания здесь не нужно — молчаливый фолбэк давал бы
        пользователю рабочий с виду `.vpn` с чужим контейнером.

        Args:
            settings: Секция `[awgr]`.

        Returns
            VPNNode: Нода входа.

        """
        return settings_bot.vpn.get(settings.entry_node)

    @staticmethod
    def _cascade_vpn_link(
        *, conf_text: str, location_prefix: str, container: str
    ) -> str:
        """Собирает ссылку `vpn://…` каскадного конфига своими силами.

        Готовую ссылку панель тоже отдаёт, но названием подключения в ней
        идут восемь цифр от ключа клиента (`conf_label` в её `app/users.py`) —
        в приложении туннель назывался бы "14998723". Пользователю нужна
        локация, поэтому ссылка пересобирается из того же текста `.conf`
        с `description = location_prefix`, как у прямого пути.

        Адрес и порт берутся из `Endpoint` самого конфига, а не из настроек
        бота: источник адреса один — панель (ей он задаётся через
        `[awgr] client_host`), иначе `.conf` и `.vpn` могли бы разойтись.

        Args:
            conf_text: Текст `.conf`, который отдала панель.
            location_prefix: Название подключения — префикс страны выхода у
                кнопки локации либо префикс РФ-входа у «RU авто», где страна
                не одна.
            container: Имя контейнера ноды входа (см. `_entry_node`).

        Returns
            str: Ссылка вида `vpn://<base64>`.

        """
        fields = parse_wg_conf(conf_text)
        endpoint_host, _, _ = (fields.get("Endpoint") or "").rpartition(":")
        return build_vpn_link(
            conf_text=conf_text,
            fields=fields,
            host=endpoint_host.strip("[]"),
            port=endpoint_port(fields),
            container=container,
            description=location_prefix,
            dns_servers=fields.get("DNS", ""),
        )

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

    @staticmethod
    def _remnawave_protocols() -> str:
        """Протоколы подписки Remnawave строкой для `VPNConfig.protocol`.

        Формат тот же, что был у подписки 3x-ui: несколько значений через
        запятую (`format_protocol` в админке разворачивает их в отдельные
        метки). Набор берётся из `[remnawave] protocols` — панель про него не
        спрашиваем, см. `RemnawaveSettings.protocols` (#442).

        Returns
            str: Например "vless_reality_tcp,vless_reality_xhttp". Пустая
                строка, если секция `[remnawave]` не сконфигурирована.

        """
        remnawave = settings_bot.remnawave
        if remnawave is None:
            return ""
        return ",".join(p.value for p in remnawave.protocols)

    async def generate_remnawave_subscription(self, tg_user: TGUser) -> str:
        """Создаёт новый Remnawave-конфиг пользователя и сохраняет его в БД.

        Модель: один клик пользователя = один новый юзер на панели = одна
        строка `VPNConfig` в БД. Повторное нажатие кнопки даёт **новый**
        subscription URL под новое устройство — переиспользования URL между
        устройствами нет, лимит HWID на каждом конфиге —
        `REMNAWAVE_DEVICE_LIMIT`. Слотовый лимит тарифа применяется так же,
        как к Amnezia: одна подписка считается одним конфигом, несмотря на то
        что покрывает все локации сразу (#426).

        Алгоритм работы:
            1. Проверяет, что интеграция Remnawave включена.
            2. Через `_require_slot_and_subscription` регистрирует
               пользователя, проверяет лимит конфигов тарифа и требует
               действующую подписку.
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
            VPNLimitError: Если достигнут лимит конфигов тарифа.
            SubscriptionNotFoundError: Если у пользователя нет активной
                подписки или её срок уже истёк.
            APIClientError: При ошибке сохранения конфигурации в БД
                (после попытки отката на панели).
            RemnawaveError: При ошибке работы с панелью Remnawave.

        """
        if self.remnawave is None:
            raise AppError("Интеграция Remnawave не настроена")

        logger.info("Генерация Remnawave tg_id={}", tg_user.id)

        user, sub = await self._require_slot_and_subscription(tg_user)

        end = subscription_end_aware(sub)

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
                protocol=self._remnawave_protocols(),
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
                        logger.critical(
                            "Откат Remnawave-пользователя не удался (остался на "
                            "панели, удалить вручную) tg_id={} id={}: {}",
                            tg_user.id,
                            cid,
                            exc,
                        )
            raise

        return subscription_url

    def _adapter_for(self, cfg: SVPNConfigOut) -> PanelAdapter | None:
        """Возвращает адаптер панели для конкретной VPN-конфигурации.

        Панельных бэкенда два — Remnawave и каскад AWG-Router; оба отдаются
        как `PanelAdapter`, чтобы вызывающий код не ветвился по типу адаптера.
        Прямая AmneziaWG сюда не маршрутизируется (управляется по SSH, а не
        через панель), поэтому для неё возвращается `None`.

        Args:
            cfg: VPN-конфиг из БД.

        Returns
            PanelAdapter | None: Адаптер панели, либо `None`, если бэкенд не
                панельный или интеграция отключена — вызывающий код должен
                деградировать до "пропустить этот конфиг".

        """
        return self._panel_for(cfg.backend)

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

    async def sync_awgr_tier(self, user: SUserOut) -> None:
        """Пересобирает группы выходов «RU авто» под текущий тариф.

        Вызывается после оплаты/смены подписки: группа выходов записана в
        правило клиента на панели в момент выдачи, поэтому без пересборки
        апгрейд standard -> premium не открывал бы новые страны до
        перевыпуска конфига, а даунгрейд оставлял бы премиум-выходы.

        Трогаются только конфиги «RU авто» (`node_name == RU_AUTO_NODE`): у
        кнопок локаций выход фиксирован пользователем, и балансировка к ним
        отношения не имеет. Если интеграция выключена, групп нет в конфиге
        или у пользователя нет подписки — no-op.

        Args:
            user: Пользователь с уже применённой подпиской.

        Raises
            PanelError: При ошибке работы с панелью — вызывающий код логирует
                и не поднимает выше, чтобы не откатывать прошедшую оплату.

        """
        if self.awgr is None:
            return

        sub = user.current_subscription
        if sub is None:
            return

        refs = self.awgr.settings.exits_for_tier(
            self._remnawave_tier(user.telegram_id, sub)
        )
        if not refs:
            return

        exit_ids = [await self.awgr.resolve_exit(ref) for ref in refs]
        note = f"tg_id={user.telegram_id}"
        for cfg in user.vpn_configs:
            if cfg.backend != VPNBackend.AWGR or cfg.node_name != RU_AUTO_NODE:
                continue
            for config_id in cfg.config_ids or []:
                try:
                    await self.awgr.set_balance_group(config_id, exit_ids, note=note)
                except AwgrClientNotFoundError:
                    # Клиента на панели уже нет (удалён вручную) — запись в БД
                    # переживёт это сама, а валить за собой остальные конфиги
                    # и оплату такой «призрак» не должен.
                    logger.warning(
                        "RU авто: клиента панели нет, пропускаю pk={}", config_id
                    )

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

    async def revoke_config_access(self, config: SVPNConfigOut) -> bool:
        """Отзывает доступ конфига на нодах/панелях, не трогая запись в БД.

        Remnawave-конфиг (`backend=remnawave`) удаляется на единственной
        панели по `config_ids` через `_adapter_for`, без SSH. Остальные —
        WireGuard (Amnezia) по SSH: `config.node_name`, если известен,
        используется для прямого обращения к нужной ноде вместо перебора
        всех сконфигурированных.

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
        if config.backend in (VPNBackend.REMNAWAVE, VPNBackend.AWGR):
            return await self._delete_from_panel(config)

        async with ssh_lock:
            deleted, had_error = await self._delete_from_ssh_nodes(
                config.pub_key, config.file_name, node_name=config.node_name
            )

        if not deleted and had_error:
            raise VPNConfigDeletionFailedError(file_name=config.file_name)

        logger.info(
            "Итог отзыва доступа конфига {}: {}",
            config.file_name,
            "найден и удалён на ноде" if deleted else "не найден ни на одной ноде",
        )
        return deleted

    async def _delete_from_panel(self, config: SVPNConfigOut) -> bool:
        """Удаляет панельный конфиг (Remnawave или каскад) по его `config_ids`.

        Панель одна, а не перебор нод: адаптер берётся через `_adapter_for`.
        Если нужная интеграция отключена — подтвердить удаление нечем,
        поэтому поднимается `VPNConfigDeletionFailedError`, чтобы не потерять
        запись в БД при живом доступе на панели.

        Args:
            config: Панельный конфиг (`backend` — `remnawave` либо `awgr`).

        Returns
            bool: True, если клиент был найден и удалён на панели;
            False, если его там уже не было (а ошибок связи не случилось).

        Raises
            VPNConfigDeletionFailedError: Интеграция отключена либо удаление
                завершилось ошибкой панели — отзыв не подтверждён, запись в
                БД трогать небезопасно.

        """
        adapter = self._adapter_for(config)
        if adapter is None:
            logger.warning(
                "Конфиг {} бэкенда {}, но интеграция отключена — "
                "удаление не подтверждено",
                config.file_name,
                config.backend,
            )
            raise VPNConfigDeletionFailedError(file_name=config.file_name)

        # Лок только для Remnawave: её адаптер исторически сериализует свои
        # записи здесь. Панель AWG-Router сериализует изменения сама
        # (`engine.lock` на её стороне), и свой лок тут ничего не защищал бы.
        guard: AbstractAsyncContextManager[Any] = (
            remnawave_lock if config.backend == VPNBackend.REMNAWAVE else nullcontext()
        )

        deleted = False
        had_error = False
        async with guard:
            for config_id in config.config_ids or []:
                try:
                    if await adapter.delete_config(config_id=config_id):
                        deleted = True
                except PanelError as exc:
                    logger.warning(
                        "Ошибка удаления config_id={} на панели {}: {}",
                        config_id,
                        config.backend,
                        exc,
                    )
                    had_error = True

        if not deleted and had_error:
            raise VPNConfigDeletionFailedError(file_name=config.file_name)
        return deleted

    def _panel_for(self, backend: str | None) -> PanelAdapter | None:
        """Адаптер панели по значению `VPNConfig.backend`.

        Args:
            backend: Значение `VPNBackend` из записи конфига.

        Returns
            PanelAdapter | None: Адаптер либо `None`, если бэкенд не
                панельный или его интеграция выключена.

        """
        if backend == VPNBackend.REMNAWAVE:
            return self.remnawave
        if backend == VPNBackend.AWGR:
            return self.awgr
        return None

    async def extend_user_panel_subscriptions(self, user: SUserOut) -> list[str]:
        """Продлевает срок панельных конфигов пользователя после оплаты.

        Сроки на панелях не продлеваются вместе с подпиской в БД сами по
        себе: у Remnawave это `expireAt` пользователя, у каскада AWG-Router —
        срок клиента (`PUT /api/limits`, по нему панель сама его отключает).
        Бессрочной подписке (`end=None`) срок снимается целиком
        (`set_unlimited_config`), иначе проставляется абсолютный момент `end`.
        no-op при выключенных интеграциях, отсутствии активной подписки или
        панельных конфигов — это не ошибка.

        Args:
            user: Пользователь с уже применённой (продлённой) подпиской —
                `current_subscription.end_date` задаёт новый срок.

        Returns
            list[str]: `config_id`, которые реально были найдены и обновлены
                (по всем панелям сразу).

        Raises
            PanelError: При ошибке работы с панелью.

        """
        sub = user.current_subscription
        if sub is None or not sub.is_active:
            return []

        now = datetime.now(settings_bot.core.tzinfo)
        end = subscription_end_aware(sub)

        if end is not None and end <= now:
            return []

        by_backend: dict[str, list[str]] = {}
        for cfg in user.vpn_configs:
            if self._panel_for(cfg.backend) is None or not cfg.config_ids:
                continue
            by_backend.setdefault(str(cfg.backend), []).extend(cfg.config_ids)

        # Без блокировок: они сериализовали продления РАЗНЫХ пользователей
        # между собой, хотя общего ресурса у них нет — каждый запрос трогает
        # своего клиента панели и идемпотентен. Продление идёт из обработчика
        # платёжного вебхука, и очередь из чужих оплат там только копила
        # задержку (#431). Параллелизм внутри одного пользователя ограничен
        # в адаптере.
        updated: list[str] = []
        for backend, config_ids in by_backend.items():
            adapter = self._panel_for(backend)
            if adapter is None:  # pragma: no cover — отфильтровано выше
                continue
            if end is None:
                updated += await adapter.set_unlimited_config(config_ids)
            else:
                updated += await adapter.extend_config(config_ids, end)
        return updated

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
                "Конфиг {} не найден ни в Amnezia, ни в Remnawave — удаляю только из БД",
                config.file_name,
            )

        await self.api_adapter.delete_config(
            file_name=config.file_name,
            pub_key=config.pub_key,
            tg_id=tg_id,
        )
        return deleted
