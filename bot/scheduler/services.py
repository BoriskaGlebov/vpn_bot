from dataclasses import dataclass

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from loguru import logger

from bot.app_error.api_error import APIClientError
from bot.app_error.base_error import PanelError, VPNConfigDeletionFailedError
from bot.core.config import settings_bot
from bot.scheduler.adapter import SchedulerAPIAdapter
from bot.scheduler.enums import DeleteStatus
from bot.scheduler.schemas import (
    AdminNotifyEventSchema,
    CheckAllSubscriptionsResponse,
    DeletedVPNConfigSchema,
    DeleteVPNConfigsEventSchema,
    EventBase,
    UserNotifyEventSchema,
)
from bot.utils.start_stop_bot import send_to_admins
from bot.vpn.adapter import VPNAPIAdapter
from bot.vpn.services import ssh_client_factory_for, ssh_lock
from bot.vpn.utils.amnezia_exceptions import AmneziaError
from bot.vpn.utils.amnezia_wg import AsyncSSHClientWG
from bot.vpn.utils.panel_protocol import PanelAdapter
from bot.vpn.utils.remnawave.adapter import RemnawaveAdapter
from bot.vpn.utils.x_ray_config import XRayRegistry
from shared.enums.vpn_enum import VPNBackend

m_subscription_local = settings_bot.messages.modes.subscription

# Запасной текст причины для конфигов, помеченных на удаление до того, как
# появилось персистентное поле `VPNConfig.status_reason` (у них `reason`
# в событии придёт `None`) — без него пользователь увидел бы "—" вместо
# осмысленного объяснения.
DEFAULT_DELETE_REASON = "истёк срок действия подписки"

# Ключи всех реально сконфигурированных нод (стандартных и премиум) —
# settings_bot.vpn.nodes содержит только то, что действительно поднято,
# в отличие от прежнего статического enum Location/PremiumLocation,
# который требовал ручной правки кода при добавлении новой локации.
ALL_LOCATIONS: tuple[str, ...] = tuple(settings_bot.vpn.nodes)


@dataclass
class SubscriptionBotStats:
    """Агрегатор статистики проверки подписок.

    Класс используется для накопления и агрегации статистики как на уровне
    одного пользователя, так и для итоговой статистики по всем пользователям.

    Attributes
        checked: Количество обработанных пользователей.
        expired: Количество подписок, переведённых в истёкшие.
        notified: Количество отправленных уведомлений (пользователям и администраторам).
        configs_deleted: Количество удалённых VPN-конфигов.

    """

    checked: int = 0
    expired: int = 0
    notified: int = 0
    configs_deleted: int = 0

    def add(self, other: "SubscriptionBotStats") -> None:
        """Добавляет значения счётчиков из другого объекта статистики.

        Метод выполняет покомпонентное суммирование счётчиков и используется
        для агрегации статистики от отдельных обработчиков или пользователей.

        Args:
            other: Экземпляр `SubscriptionBotStats`, значения которого будут
                добавлены к текущему объекту.

        Returns
            None

        """
        self.checked += other.checked
        self.expired += other.expired
        self.notified += other.notified
        self.configs_deleted += other.configs_deleted


class SchedulerBotService:
    """Сервис бота для обработки событий планировщика подписок."""

    def __init__(
        self,
        adapter: SchedulerAPIAdapter,
        bot: Bot,
        vpn_adapter: VPNAPIAdapter,
        xray_registry: XRayRegistry,
        remnawave: RemnawaveAdapter | None = None,
    ) -> None:
        """Инициализация класса планировщика.

        Args:
            adapter: Клиент для обращения к API планировщика.
            bot: Telegram bot instance для отправки сообщений.
            vpn_adapter: Клиента для обращения к API VPN
            xray_registry: Адаптеры для работы с 3xui панелью.
            remnawave: Адаптер панели Remnawave. `None`, если интеграция
                не настроена — удаление Remnawave-конфигов в этом случае
                пропускается (обрабатывается в отдельной задаче).

        """
        self.api_adapter = adapter
        self.vpn_adapter = vpn_adapter
        self.xray_registry = xray_registry
        self.remnawave = remnawave
        self.bot = bot

    async def _run_check_all(self) -> CheckAllSubscriptionsResponse | None:
        """Выполняет запрос к API планировщика и возвращает ответ.

        При ошибке API уведомляет админов и возвращает None — вызывающий код
        (`check_all_subscriptions`) не должен уведомлять их повторно.

        Returns
            CheckAllSubscriptionsResponse | None: Ответ API, либо None,
                если запрос завершился `APIClientError`.

        """
        try:
            return await self.api_adapter.check_all()
        except APIClientError as exs:
            logger.error("️⚠️️  ️⚠️️  Произошла ошибка при плановой проверке подписок.")
            message_text = (
                f"️⚠️ ️⚠️ Произошла ошибка при плановой проверке подписок Планировщиком.\n\n"
                f"📌 {exs}"
            )
            await send_to_admins(bot=self.bot, message_text=message_text)
            return None

    async def _send_user_message(
        self, tg_id: int, message: str, event: EventBase
    ) -> None:
        """Отправляет сообщение пользователю через бота.

        Для `UserNotifyEventSchema` текст формируется из шаблонов
        уведомления об истечении подписки (`message` игнорируется); для
        остальных типов событий отправляется `message` как есть. Если
        пользователь заблокировал бота — уведомляет админов вместо падения.

        Args:
            tg_id: Telegram ID получателя.
            message: Текст сообщения (используется, если событие — не
                `UserNotifyEventSchema`).
            event: Исходное событие, определяющее формат текста.

        """
        try:
            if isinstance(event, UserNotifyEventSchema):
                if event.remaining_days >= 0 and event.active_sbs:
                    user_text = m_subscription_local.expire_subscription.soon.format(
                        type_subscription=event.subscription_type,
                        remaining=event.remaining_days,
                    )
                else:
                    user_text = m_subscription_local.expire_subscription.now.format(
                        type_subscription=event.subscription_type
                    )
                await self.bot.send_message(chat_id=tg_id, text=user_text)
            else:
                await self.bot.send_message(chat_id=tg_id, text=message)
        except TelegramForbiddenError:
            # Штатная, регулярно встречающаяся ситуация (пользователь
            # заблокировал бота), а не сбой планировщика — поэтому warning,
            # а не error.
            logger.warning(
                "Невозможно отправить уведомление tg_id={} (пользователь заблокировал бота)",
                tg_id,
            )
            await send_to_admins(
                bot=self.bot,
                message_text=f"Невозможно отправить уведомление пользователю {tg_id} который заблокировал бота",
            )

    async def _handle_broken_pipe(
        self,
        client_cls: AsyncSSHClientWG | type[AsyncSSHClientWG],
        file_name: str,
        error: Exception,
    ) -> None:
        """Логирует обрыв SSH-соединения при удалении конфига.

        Args:
            client_cls: SSH-клиент, на котором произошёл обрыв — инстанс,
                если соединение успело открыться, либо класс клиента, если
                обрыв случился ещё на этапе подключения.
            file_name: Имя файла конфига, который пытались удалить.
            error: Исходное исключение `BrokenPipeError`.

        """
        logger.error(
            "SSH соединение разорвано при удалении {} ({}): {}",
            file_name,
            str(client_cls),
            error,
        )

    async def _handle_panel_error(
        self,
        client_cls: PanelAdapter,
        error: Exception,
        config_id: str,
        serv_loc: str,
    ) -> None:
        """Логирует и уведомляет админов об ошибке запроса к панели управления.

        Args:
            client_cls: Адаптер панели (`PanelAdapter`), на котором произошла ошибка.
            error: Исходное исключение (`APIClientError`).
            config_id: Идентификатор конфига, который пытались удалить.
            serv_loc: Локация/сервер, на котором произошла ошибка.

        """
        logger.error(
            "Ошибка при осуществлении запроса к панели управления: ({}): {}",
            str(client_cls),
            error,
        )

        await send_to_admins(
            bot=self.bot,
            message_text=(
                f"⚠️ Ошибка удаления config_id={config_id} в {serv_loc}: {error}\n\n"
                f"PanelAdapter - {client_cls}"
            ),
        )

    async def _notify_deletion_failed(self, cfg: DeletedVPNConfigSchema) -> None:
        """Уведомляет админов, что конфиг не удалось удалить ни на Amnezia, ни на 3x-ui.

        Запись в БД в этом случае намеренно не трогается (см.
        `VPNConfigDeletionFailedError`) — конфиг может реально существовать
        на одном из серверов, и попытка удаления повторится в следующем
        прогоне планировщика.

        Args:
            cfg: Данные конфига, который не удалось удалить.

        """
        error = VPNConfigDeletionFailedError(cfg.file_name)
        envelope = error.to_envelope()
        logger.error(
            "[{}] {} | details={}",
            envelope.error.code,
            envelope.error.message,
            envelope.error.details,
        )
        await send_to_admins(bot=self.bot, message_text=f"⚠️ {envelope.error.message}")

    async def _delete_from_db(self, cfg: DeletedVPNConfigSchema) -> None:
        """Удаляет запись о конфиге из БД через `api/`.

        Вызывается только после того, как конфиг подтверждённо удалён (или
        точно не найден) на внешнем сервисе (Amnezia/3x-ui) — см.
        `_trigger_config_deletion`.

        Args:
            cfg: Данные конфига, чью запись нужно удалить из БД.

        """
        logger.debug("Удаление из БД {}", cfg.file_name)

        try:
            res = await self.vpn_adapter.delete_config(
                file_name=cfg.file_name,
                pub_key=cfg.pub_key,
            )

            if res:
                logger.info("Удален из БД {}", cfg.file_name)

        except APIClientError as e:
            logger.error("Ошибка удаления из БД: {}", e)

    async def _fallback_delete_3xui(
        self,
        cfg: DeletedVPNConfigSchema,
    ) -> DeleteStatus:
        """Удаляет конфиг через панели 3x-ui, если не найден/не удалён по SSH.

        Если `cfg.node_name` известен и такая нода реально зарегистрирована —
        удаляет только там, без перебора остальных локаций. Иначе (старая
        запись без `node_name`, либо нода с тех пор пропала из реестра) —
        перебирает все локации (`ALL_LOCATIONS`), как раньше.

        `cfg.config_ids` — единственный источник списка config_id. Раньше при
        его отсутствии (старые записи) он парсился из `cfg.pub_key` —
        перегрузка одного поля под два бэкенда (см. `DeletedVPNConfigSchema`);
        миграция `1a242e081dff` заполнила `config_ids` для всех XRay-записей,
        поэтому разбор `pub_key` больше не нужен.

        Args:
            cfg: Данные удаляемого конфига.

        Returns
            DeleteStatus: `DELETED`, если все config_id успешно удалены в
                какой-то одной локации; `NOT_FOUND`, если ошибок не было, но
                удалить нечего (включая случай, когда `config_ids` не
                заполнен — значит это не XRay-конфиг); `ERROR`, если удаление
                хотя бы одного config_id завершилось ошибкой.

        """
        logger.info("Fallback: проверка 3x-ui")
        deletion_statistic = []

        if cfg.config_ids is None:
            # Нет config_ids — значит это не XRay-конфиг (WG-ключ в pub_key).
            # Детерминированный "не найдено", а не ошибка.
            logger.debug("У конфига {} нет config_ids — не XRay-конфиг", cfg.file_name)
            return DeleteStatus.NOT_FOUND
        all_configs = cfg.config_ids

        node = (
            settings_bot.vpn.get_optional(cfg.node_name)
            if cfg.node_name is not None
            else None
        )
        if node is not None and node.xray is not None:
            if node.xray.decommissioned:
                # Нода выведена из эксплуатации: панель погашена, клиентов на
                # ней уже нет — конфиг чистим только из БД (подстраховка, если
                # забыли удалить вручную), без обращения к панели и без ошибки.
                logger.info(
                    "Нода {} decommissioned — конфиг {} чистим только из БД",
                    cfg.node_name,
                    cfg.file_name,
                )
                return DeleteStatus.NOT_FOUND
            if not node.xray.enabled:
                # Нода намеренно выключена в конфиге, но НЕ помечена
                # decommissioned: панель могла остаться живой, удалять запись
                # вслепую нельзя. ERROR: вызывающий код сохранит запись и
                # уведомит админа, пока ноду не вернут в строй или не пометят
                # decommissioned.
                logger.error(
                    "Нода {} выключена (не decommissioned) — конфиг {} не "
                    "трогаю, зову админа",
                    cfg.node_name,
                    cfg.file_name,
                )
                return DeleteStatus.ERROR

        known_adapter = self.xray_registry.get_optional(cfg.node_name)
        if known_adapter is not None and cfg.node_name is not None:
            locations: list[str] = [cfg.node_name]
        else:
            # node_name не задан (легаси), нода удалена из конфига, либо адаптер
            # отсутствует по иной причине — перебор по нодам с живым адаптером:
            # не нашли нигде → NOT_FOUND → запись чистится (поведение до #374).
            # `get()` не упадёт KeyError, т.к. список отфильтрован по наличию.
            locations = [
                loc
                for loc in ALL_LOCATIONS
                if self.xray_registry.get_optional(loc) is not None
            ]

        for serv_loc in locations:
            adapter = self.xray_registry.get(serv_loc)
            results = []
            for config_id in all_configs:
                try:
                    is_deleted = await adapter.delete_config(config_id=config_id)
                    results.append(is_deleted)

                except APIClientError as e:
                    logger.warning(
                        "Ошибка удаления config_id={} в {}: {}",
                        config_id,
                        serv_loc,
                        e,
                    )
                    results.append(False)
                    deletion_statistic.append(DeleteStatus.ERROR)
                    await self._handle_panel_error(
                        client_cls=adapter,
                        error=e,
                        config_id=config_id,
                        serv_loc=serv_loc,
                    )

            if all(results):
                return DeleteStatus.DELETED

        return (
            DeleteStatus.NOT_FOUND
            if DeleteStatus.ERROR not in deletion_statistic
            else DeleteStatus.ERROR
        )

    async def _delete_from_ssh(
        self,
        cfg: DeletedVPNConfigSchema,
    ) -> DeleteStatus:
        """Пытается удалить конфиг через SSH на Amnezia-клиентах.

        Если `cfg.backend` уже известен и это точно не Amnezia (`"xray"`) —
        SSH вообще не пробуем, сразу `NOT_FOUND` (см. `_trigger_config_deletion`,
        который в этом случае перейдёт к `_fallback_delete_3xui`).

        Если `cfg.node_name` известен и такая нода реально сконфигурирована —
        пробует удалить только на ней. Иначе (старая запись без `node_name`,
        либо нода с тех пор пропала из конфигурации) — перебирает все
        локации (`ALL_LOCATIONS`), как раньше. Для каждой локации берётся
        ровно тот SSH-клиент, который соответствует протоколу именно этой
        ноды (`ssh_client_factory_for`, та же маршрутизация, что при создании
        конфига в `bot.vpn.services`) — конфиг физически лежит на одной
        конкретной ноде, перебирать там протоколы других нод бессмысленно и
        только маскирует NOT_FOUND.

        Args:
            cfg: Данные удаляемого VPN-конфига (имя файла и публичный ключ).

        Returns
            DeleteStatus: `DELETED`, если конфиг удалён хотя бы на одной ноде;
                `NOT_FOUND`, если ни на одной ноде не было ошибок, но конфиг
                нигде не найден (либо `cfg.backend` заведомо не "amnezia");
                `ERROR`, если хотя бы одна попытка завершилась ошибкой
                подключения.

        """
        if cfg.backend == VPNBackend.XRAY:
            return DeleteStatus.NOT_FOUND

        if cfg.node_name and cfg.node_name in settings_bot.vpn.nodes:
            locations: list[str] = [cfg.node_name]
        else:
            locations = list(ALL_LOCATIONS)

        deletion_statistic = []
        for loc in locations:
            server_info = settings_bot.vpn.get(loc)
            client_cls = ssh_client_factory_for(server_info)
            ssh_client: AsyncSSHClientWG | None = None
            try:
                async with client_cls(
                    host=server_info.host,
                    username=server_info.username,
                    use_local=server_info.use_local,
                    location_prefix=server_info.location_prefix,
                ) as ssh_client:
                    result = await ssh_client.full_delete_user(public_key=cfg.pub_key)
                    if result:
                        logger.info(
                            "Конфиг удален {} через {}",
                            cfg.file_name,
                            client_cls.__name__,
                        )
                        return DeleteStatus.DELETED

            except AmneziaError as e:
                logger.error("SSH deletion error ({}): {}", client_cls.__name__, e)
                deletion_statistic.append(DeleteStatus.ERROR)

            except BrokenPipeError as e:
                # ssh_client может быть не присвоен, если BrokenPipeError
                # произошёл на этапе подключения (до входа в `async with`).
                await self._handle_broken_pipe(
                    ssh_client or client_cls, cfg.file_name, e
                )
                deletion_statistic.append(DeleteStatus.ERROR)

        return (
            DeleteStatus.NOT_FOUND
            if DeleteStatus.ERROR not in deletion_statistic
            else DeleteStatus.ERROR
        )

    async def _delete_from_remnawave(self, cfg: DeletedVPNConfigSchema) -> DeleteStatus:
        """Удаляет Remnawave-конфиг на единственной панели по `config_ids`.

        В отличие от 3x-ui, перебора нод нет — панель одна. Если интеграция
        выключена (`remnawave=None`) — подтвердить удаление нечем, возвращаем
        `ERROR` (запись в БД не трогаем).

        Args:
            cfg: Данные remnawave-конфига на удаление.

        Returns
            DeleteStatus: `DELETED` — хотя бы один `config_id` удалён;
                `NOT_FOUND` — удалять нечего (нет `config_ids`) либо
                пользователь уже отсутствует на панели; `ERROR` — ошибка
                панели или интеграция выключена.

        """
        if self.remnawave is None:
            logger.error(
                "Remnawave-конфиг {}, но интеграция выключена — удаление невозможно",
                cfg.file_name,
            )
            return DeleteStatus.ERROR
        if not cfg.config_ids:
            return DeleteStatus.NOT_FOUND

        statuses: list[DeleteStatus] = []
        for config_id in cfg.config_ids:
            try:
                found = await self.remnawave.delete_config(config_id=config_id)
                statuses.append(
                    DeleteStatus.DELETED if found else DeleteStatus.NOT_FOUND
                )
            except PanelError as exc:
                logger.warning(
                    "Ошибка удаления Remnawave config_id={}: {}", config_id, exc
                )
                statuses.append(DeleteStatus.ERROR)

        if DeleteStatus.ERROR in statuses:
            return DeleteStatus.ERROR
        if DeleteStatus.DELETED in statuses:
            return DeleteStatus.DELETED
        return DeleteStatus.NOT_FOUND

    async def _trigger_config_deletion(
        self,
        tg_id: int,
        configs: list[DeletedVPNConfigSchema],
    ) -> int:
        """Оркестрирует последовательное удаление VPN-конфигов пользователя.

        Remnawave-конфиг (`backend=remnawave`) удаляется на единственной
        панели по `config_ids` (`_delete_from_remnawave`), без SSH/3x-ui.
        Для прочих — сначала SSH (Amnezia), затем, если там не нашлось или
        произошла ошибка — панель 3x-ui. Из БД конфиг удаляется только если
        он реально удалён (или точно не найден) на нужном бэкенде; если
        бэкенд вернул ошибку — запись в БД намеренно не трогается, а админы
        получают уведомление (см. `_notify_deletion_failed`).

        Args:
            tg_id: Telegram ID пользователя, которому принадлежат конфиги.
            configs: Список конфигов на удаление.

        Returns
            int: Количество фактически удалённых конфигов.

        """
        if not configs:
            return 0
        count_deleted = 0
        async with ssh_lock:
            for cfg in configs:
                if cfg.backend == VPNBackend.REMNAWAVE:
                    rw_status = await self._delete_from_remnawave(cfg)
                    if rw_status in (DeleteStatus.DELETED, DeleteStatus.NOT_FOUND):
                        await self._delete_from_db(cfg)
                        count_deleted += 1
                    else:
                        logger.error(
                            "Remnawave ошибка → НЕ удаляю из БД {}", cfg.file_name
                        )
                        await self._notify_deletion_failed(cfg)
                    continue

                ssh_status = await self._delete_from_ssh(cfg)

                if ssh_status == DeleteStatus.DELETED:
                    await self._delete_from_db(cfg)
                    count_deleted += 1
                    continue
                if ssh_status == DeleteStatus.ERROR:
                    logger.error("SSH ошибка → НЕ удаляю из БД {}", cfg.file_name)

                if ssh_status in (DeleteStatus.NOT_FOUND, DeleteStatus.ERROR):
                    logger.info(f"Файл не найден в Amnezia {cfg.file_name} ищу в 3x-ui")
                    xray_status = await self._fallback_delete_3xui(cfg)

                    if xray_status == DeleteStatus.DELETED:
                        logger.success(f"Удалил файл в панели 3x-ui {cfg.file_name}")
                        await self._delete_from_db(cfg)
                        count_deleted += 1
                        continue
                    elif (
                        xray_status == DeleteStatus.NOT_FOUND
                        and ssh_status == DeleteStatus.NOT_FOUND
                    ):
                        logger.warning(f"Не нашел файл в панели 3x-ui {cfg.file_name}")
                        await self._delete_from_db(cfg)
                        count_deleted += 1
                        continue
                    else:
                        await self._notify_deletion_failed(cfg)
            return count_deleted

    async def check_all_subscriptions(
        self,
    ) -> SubscriptionBotStats:
        """Проверяет все подписки пользователей и собирает статистику.

        Дёргает `/scheduler/check-all` (через `_run_check_all`), который на
        стороне `api/` деактивирует истёкшие подписки и формирует список
        событий. Затем разбирает события на два потока: удаление VPN-конфигов
        (`DeleteVPNConfigsEventSchema` → `_trigger_config_deletion`) и
        уведомления (`UserNotifyEventSchema`/`AdminNotifyEventSchema` →
        `_send_user_message`/`send_to_admins`). В конце шлёт админам сводную
        статистику прогона.

        Returns
            SubscriptionStats: Статистика по всем пользователям. Ключи включают:
                - "checked": количество обработанных пользователей
                - "expired": количество истёкших подписок
                - "notified": количество отправленных уведомлений
                - "configs_deleted": количество удалённых VPN-конфигов

        """
        result: CheckAllSubscriptionsResponse | None = await self._run_check_all()

        stats = SubscriptionBotStats(
            checked=result.stats.checked if result else 0,
            expired=result.stats.expired if result else 0,
            notified=0,
            configs_deleted=0,
        )

        if not result:
            # Об ошибке уже сообщили админам внутри `_run_check_all` — здесь
            # не дублируем уведомление сводкой из нулей, которая выглядела бы
            # как «нормальный» день с checked=0, а не как сбой проверки.
            logger.debug(
                "check_all вернул None — пропускаю обработку событий и повторное уведомление"
            )
            return stats

        delete_events: list[DeleteVPNConfigsEventSchema] = [
            e for e in result.events if isinstance(e, DeleteVPNConfigsEventSchema)
        ]

        notify_events: list[EventBase] = [
            e
            for e in result.events
            if isinstance(e, (UserNotifyEventSchema | AdminNotifyEventSchema))
        ]

        for event in delete_events:
            count_deleted = await self._trigger_config_deletion(
                event.user_id, event.configs
            )
            stats.configs_deleted += count_deleted
            if count_deleted > 0:
                # Причина — за каждым конфигом своя (`DeletedVPNConfigSchema.
                # reason`, пробрасывается из `VPNConfig.status_reason`), а не
                # один статичный текст про истечение подписки для всех
                # случаев: конфиг мог уйти на удаление и за превышение
                # лимита устройств, и по решению администратора (сменился
                # протокол, нода выведена из эксплуатации и т.п.).
                item_template = (
                    m_subscription_local.expire_subscription.delete_configs_user_item
                )
                items = "\n".join(
                    item_template.format(
                        file_name=cfg.file_name,
                        reason=cfg.reason or DEFAULT_DELETE_REASON,
                    )
                    for cfg in event.configs
                )
                user_text = (
                    f"{m_subscription_local.expire_subscription.delete_configs_user}"
                    f"\n\n{items}"
                )
                await self._send_user_message(
                    tg_id=event.user_id, message=user_text, event=event
                )

                admin_text = (
                    m_subscription_local.expire_subscription.admin_stats.format(
                        tg_id=event.user_id,
                        username=f"@{event.username}" if event.username else "-",
                        first_name=event.first_name,
                        last_name=event.last_name,
                        file_name="\n".join(cfg.file_name for cfg in event.configs),
                    )
                )
                await send_to_admins(bot=self.bot, message_text=admin_text)

        for n_event in notify_events:
            if isinstance(n_event, UserNotifyEventSchema):
                await self._send_user_message(
                    tg_id=n_event.user_id, message=n_event.message, event=n_event
                )
                stats.notified += 1
            elif isinstance(n_event, AdminNotifyEventSchema):
                await send_to_admins(bot=self.bot, message_text=n_event.message)
                stats.notified += 1

        await send_to_admins(
            bot=self.bot,
            message_text=m_subscription_local.daily_check.format(
                checked=stats.checked,
                expired=stats.expired,
                notified=stats.notified,
                configs_deleted=stats.configs_deleted,
            ),
        )
        return stats
