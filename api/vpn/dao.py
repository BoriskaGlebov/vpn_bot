from collections import defaultdict
from dataclasses import dataclass

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy import update as sqlalchemy_update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.app_error.base_error import (
    SubscriptionNotFoundError,
    VPNLimitError,
)
from api.core.dao.base import BaseDAO
from api.subscription.models import DEVICE_LIMITS
from api.users.models import User
from api.vpn.models import VPNConfig, VPNConfigStatus
from api.vpn.schemas import SVPNUserConfigsFilter
from shared.enums.vpn_enum import VPNBackend
from shared.vpn.locations import REMNAWAVE_NODE


@dataclass(frozen=True)
class VPNLimitStatus:
    """Результат проверки лимита VPN-конфигов пользователя."""

    can_add: bool
    limit: int
    current: int


class VPNConfigDAO(BaseDAO[VPNConfig]):
    """DAO для работы с VPN-конфигами пользователей."""

    model = VPNConfig

    @classmethod
    async def count_active_by_node(cls, session: AsyncSession) -> dict[str | None, int]:
        """Возвращает количество активных конфигов в разрезе ноды.

        Знаменатель для «расход на ноду ÷ абонентов на ноде» (#472).
        Учитываются только конфиги в статусе ACTIVE: помеченные на удаление и
        удалённые нагрузку на сервер больше не создают.

        Подписки Remnawave хранятся без ноды (одна панель на все локации),
        но нагрузку на железо создают такую же, поэтому считаются под ключом
        `REMNAWAVE_NODE`, а не теряются в `None`. Ключ `None` остаётся за
        конфигами, у которых ноды нет и бэкенд не панельный.

        Args:
            session: Асинхронная SQLAlchemy-сессия.

        Returns
            dict[str | None, int]: `{'ru': 64, 'remnawave': 12}`.

        """
        query = (
            select(cls.model.node_name, cls.model.backend, func.count())
            .where(cls.model.status == VPNConfigStatus.ACTIVE)
            .group_by(cls.model.node_name, cls.model.backend)
        )
        result = await session.execute(query)

        counts: dict[str | None, int] = defaultdict(int)
        for node_name, backend, count in result.all():
            key = REMNAWAVE_NODE if backend == VPNBackend.REMNAWAVE else node_name
            counts[key] += int(count)
        return dict(counts)

    @classmethod
    async def get_limit_status(
        cls, session: AsyncSession, user: User
    ) -> VPNLimitStatus:
        """Считает лимит устройств пользователя — единая точка для всех вызывающих.

        Пользователь передаётся уже загруженным (с подпиской) — метод не
        перечитывает его из БД и поэтому не может столкнуться с
        "пользователь не найден"; эта проверка — забота вызывающего. Это
        единственное место, которое считает `current`/`limit`/`can_add`,
        поэтому `check_limit` и `add_config` не могут разойтись в счёте.
        Считаются только конфиги со статусом `ACTIVE` —
        `PENDING_DELETE`/`DELETED` не занимают слот.

        Args:
            session (AsyncSession): Асинхронная сессия SQLAlchemy.
            user (User): Уже загруженный пользователь (с `current_subscription`).

        Raises
            SubscriptionNotFoundError: Если у пользователя нет активной подписки.

        Returns
            VPNLimitStatus: Текущее количество, лимит и возможность добавить конфиг.

        """
        if not user.current_subscription or not user.current_subscription.is_active:
            logger.warning("Нет активной подписки: user_id={}", user.id)
            raise SubscriptionNotFoundError(user_id=user.id, username=user.username)

        current = await cls.count(
            session=session,
            filters=SVPNUserConfigsFilter(
                user_id=user.id, status=VPNConfigStatus.ACTIVE
            ),
        )
        sub_type = user.current_subscription.type
        limit = DEVICE_LIMITS.get(sub_type, 0) if sub_type else 0
        logger.debug(
            f"[DAO] Лимит конфигов для пользователя {user.id} "
            f"({user.current_subscription.type}): {current}/{limit}",
        )
        return VPNLimitStatus(can_add=current < limit, limit=limit, current=current)

    @classmethod
    async def add_config(
        cls,
        session: AsyncSession,
        user: User,
        file_name: str,
        pub_key: str,
        node_name: str | None = None,
        backend: str | None = None,
        protocol: str | None = None,
        config_ids: list[str] | None = None,
    ) -> VPNConfig:
        """Создаёт новый VPN конфиг для пользователя.

        Проверяет лимит конфигов, добавляет запись в базу и возвращает объект.

        Args:
            session (AsyncSession): Асинхронная сессия SQLAlchemy.
            user (User): Уже загруженный пользователь (с `current_subscription`).
            file_name (str): Название файла конфигурации.
            pub_key (str): Публичный ключ пользователя.
            node_name (str | None): Имя ноды/локации.
            backend (str | None): Бэкенд конфига ("amnezia" | "remnawave").
            protocol (str | None): Конкретный протокол/версия внутри бэкенда.
            config_ids (list[str] | None): Идентификаторы на панели.

        Raises
            SubscriptionNotFoundError: Если у пользователя нет активной подписки.
            VPNLimitError: Если пользователь достиг лимита конфигов.

        Returns
            VPNConfig: Созданный объект VPN-конфига.

        """
        logger.info(
            f"[DAO] Попытка создать новый VPN конфиг для пользователя {user.id}: файл='{file_name}'",
        )
        try:
            status = await cls.get_limit_status(session=session, user=user)
            if not status.can_add:
                # Ожидаемое бизнес-ограничение (превышен лимит устройств),
                # а не системная ошибка. limit — именно тот, что применялся
                # в сравнении выше, а не настройка по умолчанию.
                logger.warning(
                    f"[DAO] Создание конфига отклонено — пользователь {user.id} "
                    f"достиг лимита {status.limit}",
                )
                raise VPNLimitError(
                    user_id=user.id,
                    limit=status.limit,
                    current=status.current,
                    username=user.username or "",
                )

            config = VPNConfig(
                user_id=user.id,
                file_name=file_name,
                pub_key=pub_key,
                node_name=node_name,
                backend=backend,
                protocol=protocol,
                config_ids=config_ids,
            )
            session.add(config)
            # flush до лога успеха — иначе config.id ещё None.
            await session.flush()
            logger.success(
                f"[DAO] Создан новый VPNConfig id={config.id} для пользователя {user.id} (файл='{file_name}')",
            )
            return config
        except SQLAlchemyError:
            logger.exception("[DAO] Ошибка при добавлении конфиг файла")
            raise

    @classmethod
    async def mark_pending_delete(
        cls,
        session: AsyncSession,
        config_ids: list[int],
        reason: str,
    ) -> int:
        """Массово переводит конфиги в `PENDING_DELETE` с указанной причиной.

        Запрос по списку id — `BaseDAO._build_filters` строит только
        `AND(col == value, ...)` и не выразит `id IN (...)`, поэтому здесь
        отдельный `UPDATE` одним запросом, а не вызов `BaseDAO.update` в
        цикле по одному id. Переводятся только конфиги, сейчас реально
        `ACTIVE` — уже помеченные или удалённые остаются как есть, чтобы
        повторный вызов на той же выборке не затирал причину, зафиксированную
        первым переводом.

        Планировщик (`api/scheduler/services.py`) подхватывает
        `PENDING_DELETE`-записи на следующем прогоне и отзывает доступ на
        нодах — эта функция только помечает запись в БД.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            config_ids: ID конфигов, отмеченных администратором в списке.
            reason: Причина перевода в `PENDING_DELETE` (выбор из пресетов
                либо свой текст — см. `VPNConfigAdmin`).

        Returns
            int: Количество реально обновлённых строк (конфигов, которые
            были `ACTIVE` среди переданных `config_ids`).

        """
        if not config_ids:
            return 0

        stmt = (
            sqlalchemy_update(cls.model)
            .where(
                cls.model.id.in_(config_ids),
                cls.model.status == VPNConfigStatus.ACTIVE,
            )
            .values(status=VPNConfigStatus.PENDING_DELETE, status_reason=reason)
            .execution_options(synchronize_session="fetch")
        )
        result = await session.execute(stmt)
        rowcount: int = getattr(result, "rowcount", 0) or 0
        logger.info(
            "[DAO] Помечено на удаление {} из {} отмеченных конфигов, причина: {}",
            rowcount,
            len(config_ids),
            reason,
        )
        return rowcount
