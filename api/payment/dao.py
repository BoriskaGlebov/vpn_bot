from datetime import datetime

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.core.config import settings_api
from api.core.dao.base import BaseDAO
from api.payment.model import PaymentTransaction
from shared.enums.payment_enum import PaymentStatus


def _is_newer(candidate: datetime | None, current: datetime | None) -> bool:
    """Сравнивает метки оплаты, считая отсутствующую самой старой.

    Args:
        candidate: Метка проверяемого платежа.
        current: Метка уже выбранного платежа.

    Returns
        bool: True, если candidate свежее current.

    """
    if candidate is None:
        return False
    if current is None:
        return True
    return candidate > current


class PaymentTransactionDAO(BaseDAO[PaymentTransaction]):
    """DAO для работы с платежными транзакциями.

    Предоставляет методы для получения и агрегации
    информации о платежах пользователей.
    """

    model = PaymentTransaction

    @classmethod
    async def get_year_income(
        cls,
        session: AsyncSession,
        year: int | None = None,
    ) -> int:
        """Возвращает суммарный доход за указанный год.

        Учитываются только успешно оплаченные транзакции
        со статусом ``PAID``.

        Args:
            session:
                Асинхронная SQLAlchemy-сессия.

            year:
                Год для расчета дохода.
                Если не указан — используется текущий год в таймзоне
                проекта (`settings_api.core.timezone`).

        Returns
            Суммарный доход за год в минимальных единицах валюты.

        """
        tz = settings_api.core.tzinfo
        if year is None:
            year = datetime.now(tz=tz).year
        logger.info(
            f"[DAO] Расчет годового дохода для {cls.model.__name__}. Год: {year}"
        )
        # Границы года в таймзоне проекта, а не наивные — paid_at хранится
        # как timestamptz, и наивная граница сравнивалась бы по TimeZone
        # сессии Postgres, а не по явной зоне проекта.
        start = datetime(year, 1, 1, tzinfo=tz)
        end = datetime(year + 1, 1, 1, tzinfo=tz)

        stmt = select(func.coalesce(func.sum(cls.model.amount), 0)).where(
            cls.model.status == PaymentStatus.PAID,
            cls.model.paid_at >= start,
            cls.model.paid_at < end,
        )

        result = await session.execute(stmt)

        income: int = result.scalar_one()

        logger.info(
            f"[DAO] Годовой доход для {cls.model.__name__} за {year} год: {income}"
        )

        return income

    @classmethod
    async def get_monthly_revenue(
        cls,
        session: AsyncSession,
        year: int,
    ) -> list[tuple[str, int]]:
        """Возвращает суммарную выручку по месяцам за указанный год.

        Учитываются только транзакции со статусом PAID.
        Месяц определяется по полю `paid_at` в таймзоне проекта.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год агрегации.

        Returns
            list[tuple[str, int]]: Список пар (месяц 'YYYY-MM', выручка в руб),
            отсортированных по месяцу.

        """
        tz = settings_api.core.tzinfo
        start = datetime(year, 1, 1, tzinfo=tz)
        end = datetime(year + 1, 1, 1, tzinfo=tz)

        month_expr = func.to_char(
            func.timezone(settings_api.core.timezone, cls.model.paid_at),
            "YYYY-MM",
        )
        stmt = (
            select(
                month_expr.label("month"),
                func.sum(cls.model.amount).label("total"),
            )
            .where(
                cls.model.status == PaymentStatus.PAID,
                cls.model.paid_at >= start,
                cls.model.paid_at < end,
            )
            .group_by(month_expr)
            .order_by(month_expr)
        )
        result = await session.execute(stmt)
        return [(row.month, int(row.total)) for row in result.all()]

    @classmethod
    async def count_paying_users(
        cls,
        session: AsyncSession,
        year: int,
    ) -> int:
        """Возвращает количество уникальных плательщиков за год.

        Считает DISTINCT user_id из PAID-транзакций.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.

        Returns
            int: Кол-во уникальных user_id.

        """
        tz = settings_api.core.tzinfo
        start = datetime(year, 1, 1, tzinfo=tz)
        end = datetime(year + 1, 1, 1, tzinfo=tz)

        stmt = select(
            func.coalesce(func.count(func.distinct(cls.model.user_id)), 0)
        ).where(
            cls.model.status == PaymentStatus.PAID,
            cls.model.paid_at >= start,
            cls.model.paid_at < end,
        )
        result = await session.execute(stmt)
        return int(result.scalar_one())

    @classmethod
    async def count_paid_transactions(
        cls,
        session: AsyncSession,
        year: int,
    ) -> int:
        """Возвращает общее количество PAID-транзакций за год.

        В отличие от `count_paying_users`, считает все платежи, включая повторные
        от одного пользователя — знаменатель для среднего чека (avg_check).

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.

        Returns
            int: Кол-во платежей.

        """
        tz = settings_api.core.tzinfo
        start = datetime(year, 1, 1, tzinfo=tz)
        end = datetime(year + 1, 1, 1, tzinfo=tz)

        stmt = select(func.coalesce(func.count(), 0)).where(
            cls.model.status == PaymentStatus.PAID,
            cls.model.paid_at >= start,
            cls.model.paid_at < end,
        )
        result = await session.execute(stmt)
        return int(result.scalar_one())

    @classmethod
    async def get_sold_subscription_months(
        cls,
        session: AsyncSession,
        year: int,
    ) -> int:
        """Возвращает сумму проданных абонент-месяцев за год.

        Знаменатель для выручки на абонент-месяц: платёж за 12 месяцев даёт
        12, а не 1. Без этого годовая подписка выглядела бы как разовая
        продажа, и выручка на абонента завышалась бы в 12 раз (#467).

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.

        Returns
            int: Сумма `subscription_months` по PAID-платежам года.

        """
        tz = settings_api.core.tzinfo
        start = datetime(year, 1, 1, tzinfo=tz)
        end = datetime(year + 1, 1, 1, tzinfo=tz)

        stmt = select(func.coalesce(func.sum(cls.model.subscription_months), 0)).where(
            cls.model.status == PaymentStatus.PAID,
            cls.model.paid_at >= start,
            cls.model.paid_at < end,
        )
        result = await session.execute(stmt)
        return int(result.scalar_one())

    @classmethod
    async def get_mrr(cls, session: AsyncSession) -> int:
        """Возвращает месячную регулярную выручку (MRR) в рублях.

        Каждый абонент с действующей подпиской вносит в MRR свой последний
        платёж, приведённый к месяцу (`amount / subscription_months`).
        Касса на этот вопрос не отвечает: платёж за 12 месяцев падает в неё
        целиком одним месяцем, отчего на графике возникают пики (2026-06:
        9 954 ₽) и провалы (2026-10: 3 638 ₽), не отражающие ни притока, ни
        оттока абонентов (#467).

        Выбор последнего платежа и суммирование идут в Python: активных
        подписок десятки, а оконная функция по платежам осталась бы
        непроверяемой — тесты api идут на SQLite.

        Args:
            session: Асинхронная SQLAlchemy-сессия.

        Returns
            int: MRR в рублях, округлённый до целого.

        """
        # Импорт здесь, а не наверху: api.subscription.dao импортирует
        # api.users.dao, который тянет платежи — на уровне модуля это
        # замкнуло бы цикл импортов.
        from api.subscription.dao import SubscriptionDAO

        active_users = select(SubscriptionDAO.model.user_id).where(
            SubscriptionDAO.active_condition()
        )
        stmt = select(
            cls.model.user_id,
            cls.model.amount,
            cls.model.subscription_months,
            cls.model.paid_at,
        ).where(
            cls.model.status == PaymentStatus.PAID,
            cls.model.user_id.in_(active_users),
            cls.model.subscription_months > 0,
        )
        result = await session.execute(stmt)

        latest: dict[int, tuple[datetime | None, float]] = {}
        for user_id, amount, months, paid_at in result.all():
            # user_id обнуляется при удалении пользователя (ON DELETE SET
            # NULL). Подзапрос активных подписок такие строки и так не
            # пропустит, но без явной проверки они сложились бы в один
            # «абонент None» и исказили MRR, если фильтр однажды ослабят.
            if user_id is None:
                continue
            monthly = amount / months
            seen = latest.get(user_id)
            # paid_at допускает NULL (платёж подтверждён админом без метки
            # времени) — такие проигрывают любому датированному платежу, но
            # сохраняются, если других у абонента нет.
            if seen is None or _is_newer(paid_at, seen[0]):
                latest[user_id] = (paid_at, monthly)

        mrr = round(sum(monthly for _, monthly in latest.values()))
        logger.info("[DAO] MRR {} ₽ по {} активным абонентам", mrr, len(latest))
        return mrr

    @classmethod
    async def count_monthly_payments(
        cls,
        session: AsyncSession,
        year: int,
        month: int,
    ) -> int:
        """Возвращает количество PAID-транзакций за конкретный месяц.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.
            month: Номер месяца (1-12).

        Returns
            int: Количество платежей.

        """
        tz = settings_api.core.tzinfo
        start = datetime(year, month, 1, tzinfo=tz)
        if month == 12:
            end = datetime(year + 1, 1, 1, tzinfo=tz)
        else:
            end = datetime(year, month + 1, 1, tzinfo=tz)

        stmt = select(func.count()).where(
            cls.model.status == PaymentStatus.PAID,
            cls.model.paid_at >= start,
            cls.model.paid_at < end,
        )
        result = await session.execute(stmt)
        return int(result.scalar_one())
