import datetime

from loguru import logger
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from api.app_error.base_error import AppError, TrialAlreadyUsedError, UserNotFoundError
from api.core.config import settings_api
from api.core.dao.base import BaseDAO
from api.subscription.models import Subscription, SubscriptionType
from api.users.dao import UserDAO
from api.users.schemas import SSubscription, SUserTelegramID


class SubscriptionDAO(BaseDAO[Subscription]):
    """DAO для работы с подписками пользователей."""

    model = Subscription

    @classmethod
    def active_condition(cls) -> ColumnElement[bool]:
        """Возвращает условие «подписка действует прямо сейчас».

        Вынесено отдельно, потому что знаменатель себестоимости абонента и
        фильтр платежей для MRR обязаны считать один и тот же набор
        подписок: разъехавшись, они дали бы выручку на абонента и расход на
        абонента по разным множествам людей.

        Returns
            object: Условие для `where` — активная и ещё не истёкшая
            (бессрочная `end_date IS NULL` тоже считается действующей).

        """
        now = datetime.datetime.now(tz=settings_api.core.tzinfo)
        return and_(
            cls.model.is_active.is_(True),
            or_(cls.model.end_date.is_(None), cls.model.end_date > now),
        )

    @classmethod
    async def count_active(cls, session: AsyncSession) -> int:
        """Возвращает количество действующих подписок.

        Args:
            session: Асинхронная SQLAlchemy-сессия.

        Returns
            int: Кол-во активных неистёкших подписок.

        """
        stmt = select(func.coalesce(func.count(), 0)).where(cls.active_condition())
        result = await session.execute(stmt)
        return int(result.scalar_one())

    @classmethod
    async def count_active_by_type(cls, session: AsyncSession) -> dict[str, int]:
        """Возвращает количество действующих подписок в разрезе типа.

        Args:
            session: Асинхронная SQLAlchemy-сессия.

        Returns
            dict[str, int]: `{'standard': 40, 'premium': 10}`. Подписки без
            типа (создана, но не активирована) идут под ключом 'unknown'.

        """
        stmt = (
            select(cls.model.type, func.count())
            .where(cls.active_condition())
            .group_by(cls.model.type)
        )
        result = await session.execute(stmt)
        return {
            (sub_type.value if sub_type else "unknown"): int(count)
            for sub_type, count in result.all()
        }

    @classmethod
    async def activate_subscription(
        cls,
        session: AsyncSession,
        stelegram_id: SUserTelegramID,
        days: int | None = None,
        month: int | None = None,
        sub_type: SubscriptionType = SubscriptionType.STANDARD,
    ) -> Subscription:
        """Активирует подписку пользователя на указанное количество дней или месяцев.

        Аргументы
            session (AsyncSession): Асинхронная сессия SQLAlchemy для работы с базой данных.
            stelegram_id (SUserTelegramID): Идентификатор Telegram пользователя.
            days (Optional[int], optional): Количество дней для активации подписки. Defaults to None.
            month (Optional[int], optional): Количество месяцев для активации подписки. Defaults to None.
            sub_type (SubscriptionType): Тип подписки пользователя

        Raises
            UserNotFoundError: Если пользователь с указанным Telegram ID не найден.
            SQLAlchemyError: Если произошла ошибка при сохранении изменений в базе данных.

        Returns
            Subscription: Активированная подписка пользователя.

        """
        user = await UserDAO.find_one_or_none(
            session=session, filters=stelegram_id, options=UserDAO.base_options
        )
        if not user:
            logger.warning(
                f"[DAO] Не удалось найти пользователя с {stelegram_id.telegram_id}"
            )
            raise UserNotFoundError(tg_id=stelegram_id.telegram_id)
        schema_subscription = SSubscription(user_id=user.id)

        try:
            subscription = await SubscriptionDAO.add(
                session=session, values=schema_subscription
            )
            await session.flush()
            subscription.activate(days=days, month_num=month, sub_type=sub_type)
            logger.debug(
                f"[DAO] Активирую подписку user_id={user.id}: "
                f"days={days}, month={month}, type={sub_type}"
            )
            return subscription
        except (TrialAlreadyUsedError, AppError):
            raise
        except SQLAlchemyError:
            logger.exception("[DAO] Ошибка при активации подписки")
            raise
