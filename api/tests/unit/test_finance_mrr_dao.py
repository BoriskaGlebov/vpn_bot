"""Тесты MRR и действующих подписок на реальной (SQLite) сессии (#470).

Это денежная логика, по которой назначается цена, поэтому проверяется на
числах, а не на моках `session.execute`: мок подтвердил бы только то, что DAO
возвращает подсунутые ему строки.
"""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from api.core.config import settings_api
from api.payment.dao import PaymentTransactionDAO
from api.payment.model import PaymentTransaction
from api.subscription.dao import SubscriptionDAO
from api.subscription.models import Subscription, SubscriptionType
from api.users.models import Role, User
from shared.enums.admin_enum import RoleEnum
from shared.enums.payment_enum import PaymentStatus

TZ = settings_api.core.tzinfo


def _now() -> datetime:
    return datetime.now(tz=TZ)


async def _role(session) -> Role:
    found = await session.execute(select(Role).where(Role.name == RoleEnum.USER))
    role = found.scalar_one_or_none()
    if role is None:
        role = Role(name=RoleEnum.USER)
        session.add(role)
        await session.flush()
    return role


async def _subscriber(
    session,
    telegram_id: int,
    *,
    is_active: bool = True,
    expires_in_days: int | None = 30,
    sub_type: SubscriptionType = SubscriptionType.STANDARD,
) -> User:
    """Создаёт пользователя с одной подпиской."""
    user = User(
        telegram_id=telegram_id,
        username=f"u{telegram_id}",
        first_name="T",
        last_name="U",
        role=await _role(session),
    )
    session.add(user)
    await session.flush()

    end_date = _now() + timedelta(days=expires_in_days) if expires_in_days else None
    session.add(
        Subscription(
            user_id=user.id,
            is_active=is_active,
            type=sub_type,
            end_date=end_date,
        )
    )
    await session.flush()
    return user


async def _pay(
    session,
    user: User,
    *,
    amount: int,
    months: int,
    paid_days_ago: int = 1,
    status: PaymentStatus = PaymentStatus.PAID,
) -> None:
    session.add(
        PaymentTransaction(
            id=uuid.uuid4(),
            user_id=user.id,
            amount=amount,
            subscription_months=months,
            status=status,
            paid_at=_now() - timedelta(days=paid_days_ago),
        )
    )
    await session.flush()


# ---------------------------------------------------------------------------
# SubscriptionDAO.count_active
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_count_active_ignores_expired_and_inactive(session):
    """Истёкшие и выключенные подписки в знаменатель не идут."""
    await _subscriber(session, 1001)
    await _subscriber(session, 1002, expires_in_days=-1)
    await _subscriber(session, 1003, is_active=False)

    assert await SubscriptionDAO.count_active(session) == 1


@pytest.mark.asyncio
async def test_count_active_includes_open_ended(session):
    """Бессрочная подписка (end_date IS NULL) считается действующей."""
    await _subscriber(session, 1004, expires_in_days=None)

    assert await SubscriptionDAO.count_active(session) == 1


@pytest.mark.asyncio
async def test_count_active_by_type_groups(session):
    """Разрез по типу подписки складывается по ключам."""
    await _subscriber(session, 1005, sub_type=SubscriptionType.STANDARD)
    await _subscriber(session, 1006, sub_type=SubscriptionType.STANDARD)
    await _subscriber(session, 1007, sub_type=SubscriptionType.PREMIUM)

    assert await SubscriptionDAO.count_active_by_type(session) == {
        "standard": 2,
        "premium": 1,
    }


# ---------------------------------------------------------------------------
# PaymentTransactionDAO.get_mrr
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mrr_normalizes_yearly_payment_to_month(session):
    """Платёж за 12 месяцев даёт в MRR одну двенадцатую, а не всю сумму.

    Касса же засчитывает его целиком в один месяц — отсюда пики на графике,
    не отражающие притока абонентов (#467, дефект 4).
    """
    user = await _subscriber(session, 2001)
    await _pay(session, user, amount=12000, months=12)

    assert await PaymentTransactionDAO.get_mrr(session) == 1000


@pytest.mark.asyncio
async def test_mrr_sums_across_subscribers(session):
    """MRR складывается по абонентам."""
    first = await _subscriber(session, 2002)
    second = await _subscriber(session, 2003)
    await _pay(session, first, amount=12000, months=12)
    await _pay(session, second, amount=300, months=1)

    assert await PaymentTransactionDAO.get_mrr(session) == 1300


@pytest.mark.asyncio
async def test_mrr_uses_latest_payment_per_subscriber(session):
    """Учитывается последний платёж абонента, а не сумма всех его платежей."""
    user = await _subscriber(session, 2004)
    await _pay(session, user, amount=300, months=1, paid_days_ago=60)
    await _pay(session, user, amount=1200, months=12, paid_days_ago=2)

    assert await PaymentTransactionDAO.get_mrr(session) == 100


@pytest.mark.asyncio
async def test_mrr_excludes_inactive_subscribers(session):
    """Абонент с истёкшей подпиской в MRR не входит — это отток."""
    churned = await _subscriber(session, 2005, expires_in_days=-5)
    await _pay(session, churned, amount=1200, months=1)

    assert await PaymentTransactionDAO.get_mrr(session) == 0


@pytest.mark.asyncio
async def test_mrr_ignores_unpaid_transactions(session):
    """Непогашенный платёж в MRR не попадает."""
    user = await _subscriber(session, 2006)
    await _pay(session, user, amount=600, months=1, status=PaymentStatus.PENDING)

    assert await PaymentTransactionDAO.get_mrr(session) == 0


@pytest.mark.asyncio
async def test_mrr_survives_zero_subscription_months(session):
    """subscription_months = 0 не роняет расчёт делением на ноль."""
    user = await _subscriber(session, 2007)
    await _pay(session, user, amount=500, months=0)

    assert await PaymentTransactionDAO.get_mrr(session) == 0


@pytest.mark.asyncio
async def test_mrr_keeps_payment_without_paid_at(session):
    """Платёж без paid_at учитывается, если других у абонента нет.

    Админ может подтвердить платёж вручную, не проставив метку времени, —
    терять такого абонента из MRR нельзя.
    """
    user = await _subscriber(session, 2008)
    session.add(
        PaymentTransaction(
            id=uuid.uuid4(),
            user_id=user.id,
            amount=600,
            subscription_months=6,
            status=PaymentStatus.PAID,
            paid_at=None,
        )
    )
    await session.flush()

    assert await PaymentTransactionDAO.get_mrr(session) == 100


# ---------------------------------------------------------------------------
# PaymentTransactionDAO.get_sold_subscription_months
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sold_subscription_months_counts_months_not_payments(session):
    """Годовой платёж даёт 12 абонент-месяцев, а не один."""
    user = await _subscriber(session, 3001)
    await _pay(session, user, amount=12000, months=12)
    await _pay(session, user, amount=300, months=1)

    year = _now().year
    sold = await PaymentTransactionDAO.get_sold_subscription_months(
        session=session,
        year=year,
    )

    assert sold == 13


@pytest.mark.asyncio
async def test_sold_subscription_months_empty_year(session):
    """Год без платежей даёт ноль, а не None."""
    sold = await PaymentTransactionDAO.get_sold_subscription_months(
        session=session,
        year=2000,
    )

    assert sold == 0
