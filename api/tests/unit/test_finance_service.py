"""Тесты для api/finance/services.py — FinanceService."""

import math
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.finance.services import FinanceService


@pytest.fixture
def service():
    """Экземпляр FinanceService."""
    return FinanceService()


# ---------------------------------------------------------------------------
# get_monthly_pnl
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_monthly_pnl_merges_revenue_and_expenses(service, mock_session):
    """P&L за октябрь: revenue=10000, expenses=3000 → profit=7000."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
    ):
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[("2026-10", 10000)])
        exp_dao.get_monthly_totals = AsyncMock(return_value=[("2026-10", 3000)])
        exp_dao.get_entered_category_months = AsyncMock(
            return_value={"2026-10": {"server"}}
        )

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    assert len(result) == 1
    assert result[0].month == "2026-10"
    assert result[0].revenue == 10000
    assert result[0].expenses == 3000
    assert result[0].profit == 7000
    assert result[0].expenses_entered is True


@pytest.mark.asyncio
async def test_get_monthly_pnl_different_months(service, mock_session):
    """Revenue за октябрь и expenses за ноябрь — два отдельных P&L."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
    ):
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[("2026-10", 10000)])
        exp_dao.get_monthly_totals = AsyncMock(return_value=[("2026-11", 3000)])
        exp_dao.get_entered_category_months = AsyncMock(
            return_value={"2026-11": {"server"}}
        )

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    months = {r.month for r in result}
    assert "2026-10" in months
    assert "2026-11" in months
    assert len(result) == 2


@pytest.mark.asyncio
async def test_get_monthly_pnl_marks_month_without_server_expenses(
    service, mock_session
):
    """Месяц с выручкой и без записей SERVER помечен как «расходы не внесены».

    Именно этот случай давал на дашборде «Текущий месяц: 0 ₽» и фиктивную
    прибыль (#467).
    """
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
    ):
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[("2026-12", 5000)])
        exp_dao.get_monthly_totals = AsyncMock(return_value=[])
        exp_dao.get_entered_category_months = AsyncMock(return_value={})

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    assert result[0].expenses == 0
    assert result[0].expenses_entered is False


@pytest.mark.asyncio
async def test_get_monthly_pnl_domain_only_month_is_not_entered(service, mock_session):
    """Месяц, где есть только домен, полным не считается.

    Домен или реклама могут честно отсутствовать в конкретном месяце, а вот
    серверы оплачиваются всегда — полнота проверяется только по SERVER.
    """
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
    ):
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[("2026-12", 5000)])
        exp_dao.get_monthly_totals = AsyncMock(return_value=[("2026-12", 200)])
        exp_dao.get_entered_category_months = AsyncMock(
            return_value={"2026-12": {"domain"}}
        )

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    assert result[0].expenses_entered is False


@pytest.mark.asyncio
async def test_get_monthly_pnl_margin_minus_100_without_revenue(service, mock_session):
    """Месяц с расходами и без выручки убыточен на 100%, а не нейтрален."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
    ):
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[])
        exp_dao.get_monthly_totals = AsyncMock(return_value=[("2026-02", 8104)])
        exp_dao.get_entered_category_months = AsyncMock(
            return_value={"2026-02": {"server"}}
        )

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    assert result[0].profit == -8104
    assert result[0].margin_pct == -100.0


@pytest.mark.asyncio
async def test_get_monthly_pnl_margin_zero_when_nothing_happened(service, mock_session):
    """Месяц без выручки и без расходов — 0%, считать там нечего."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
    ):
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[("2026-02", 0)])
        exp_dao.get_monthly_totals = AsyncMock(return_value=[])
        exp_dao.get_entered_category_months = AsyncMock(return_value={})

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    assert result[0].margin_pct == 0.0


@pytest.mark.asyncio
async def test_get_monthly_pnl_drops_future_months(service, mock_session):
    """Доли, которыми платёж покрывает будущие месяцы, в P&L не попадают.

    Годовой платёж раскладывается на двенадцать месяцев вперёд, и без
    обрезки P&L дорисовывал бы месяцы, которых ещё не было, с расходом,
    нулевой выручкой и маржой -100%.
    """
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
        patch("api.finance.services.datetime") as dt,
    ):
        dt.now.return_value = datetime(2026, 3, 15)
        pay_dao.get_monthly_revenue = AsyncMock(return_value=[("2026-01", 5000)])
        exp_dao.get_monthly_totals = AsyncMock(
            return_value=[
                ("2026-01", 1000),
                ("2026-02", 1000),
                ("2026-03", 1000),
                ("2026-04", 1000),
                ("2026-12", 1000),
            ]
        )
        exp_dao.get_entered_category_months = AsyncMock(
            return_value={"2026-01": {"server"}}
        )

        result = await service.get_monthly_pnl(session=mock_session, year=2026)

    assert [row.month for row in result] == ["2026-01", "2026-02", "2026-03"]


# ---------------------------------------------------------------------------
# get_yearly_summary
# ---------------------------------------------------------------------------


def _patch_summary_daos(
    *,
    year_income=100000,
    paying_users=50,
    paid_transactions=200,
    total_users=200,
    mrr=6489,
    active_subs=63,
    sold_months=712,
):
    """Собирает патчи DAO для get_yearly_summary с разумными дефолтами."""
    pay = patch("api.finance.services.PaymentTransactionDAO")
    exp = patch("api.finance.services.ExpenseDAO")
    usr = patch("api.finance.services.UserDAO")
    sub = patch("api.finance.services.SubscriptionDAO")
    pay_dao, exp_dao, user_dao, sub_dao = (
        pay.start(),
        exp.start(),
        usr.start(),
        sub.start(),
    )
    pay_dao.get_year_income = AsyncMock(return_value=year_income)
    pay_dao.count_paying_users = AsyncMock(return_value=paying_users)
    pay_dao.count_paid_transactions = AsyncMock(return_value=paid_transactions)
    pay_dao.get_mrr = AsyncMock(return_value=mrr)
    pay_dao.get_sold_subscription_months = AsyncMock(return_value=sold_months)
    exp_dao.get_monthly_totals = AsyncMock(return_value=[("2026-10", 30000)])
    user_dao.count_all = AsyncMock(return_value=total_users)
    sub_dao.count_active = AsyncMock(return_value=active_subs)
    sub_dao.count_active_by_type = AsyncMock(return_value={"standard": active_subs})
    return [pay, exp, usr, sub]


@pytest.mark.asyncio
async def test_get_yearly_summary_arpu_is_monthly_per_subscriber(service, mock_session):
    """ARPU — это MRR на действующую подписку, а не годовой ARPPU.

    На проде 2026-12 карточка показывала 920 ₽ (годовой ARPPU) рядом с
    месячными расходами 8 104 ₽ — сравнение напрашивалось и давало неверный
    вывод о запасе прочности (#467, дефект 3).
    """
    patches = _patch_summary_daos(mrr=6489, active_subs=63)
    try:
        result = await service.get_yearly_summary(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    assert result.mrr == 6489
    assert result.active_subscriptions == 63
    assert result.arpu == round(6489 / 63, 2)
    # Годовая величина никуда не делась, но теперь зовётся своим именем.
    assert result.arppu_yearly == round(100000 / 50, 2)
    assert result.arpu != result.arppu_yearly
    assert result.sold_subscription_months == 712
    assert result.conversion_pct == round(50 / 200 * 100, 2)
    assert result.avg_check == round(100000 / 200, 2)


@pytest.mark.asyncio
async def test_get_yearly_summary_zero_division(service, mock_session):
    """Нулевые активные подписки и плательщики не вызывают ZeroDivisionError."""
    patches = _patch_summary_daos(
        year_income=0,
        paying_users=0,
        paid_transactions=0,
        total_users=0,
        mrr=0,
        active_subs=0,
        sold_months=0,
    )
    try:
        result = await service.get_yearly_summary(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    assert result.avg_check == 0.0
    assert result.arpu == 0.0
    assert result.arppu_yearly == 0.0
    assert result.conversion_pct == 0.0


# ---------------------------------------------------------------------------
# get_run_rate
# ---------------------------------------------------------------------------


def _patch_run_rate_dao(totals, entered=None):
    """Патчит ExpenseDAO для get_run_rate.

    `totals` — амортизированные итоги месяцев (из них берётся сумма),
    `entered` — категории, реально внесённые в месяц (по ним выбирается
    опорный месяц). По умолчанию считается, что всё внесено руками в свой же
    месяц — это обычный случай помесячной оплаты.
    """
    patcher = patch("api.finance.services.ExpenseDAO")
    exp_dao = patcher.start()
    exp_dao.get_monthly_category_totals = AsyncMock(return_value=totals)
    exp_dao.get_entered_category_months = AsyncMock(
        return_value=(
            entered
            if entered is not None
            else {month: set(cats) for month, cats in totals.items()}
        )
    )
    return patcher


@pytest.mark.asyncio
async def test_get_run_rate_uses_current_month_when_entered(service, mock_session):
    """Если расходы за текущий месяц внесены, run-rate берётся из него."""
    patcher = _patch_run_rate_dao(
        {
            "2026-11": {"server": 7000},
            "2026-12": {"server": 8000, "domain": 104},
        }
    )
    try:
        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 24),
        )
    finally:
        patcher.stop()

    assert result.monthly_expenses == 8104
    assert result.reference_month == "2026-12"
    assert result.is_current_month is True


@pytest.mark.asyncio
async def test_get_run_rate_falls_back_to_last_entered_month(service, mock_session):
    """Пустой текущий месяц не обнуляет run-rate, а берётся прошлый.

    Расходы вносятся вручную, поэтому 24-го числа текущий месяц обычно ещё
    пуст — показывать 0 ₽ значит врать (#467, дефект 2).
    """
    patcher = _patch_run_rate_dao({"2026-11": {"server": 8104}})
    try:
        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 24),
        )
    finally:
        patcher.stop()

    assert result.monthly_expenses == 8104
    assert result.reference_month == "2026-11"
    assert result.is_current_month is False


@pytest.mark.asyncio
async def test_get_run_rate_ignores_months_covered_only_by_amortization(
    service, mock_session
):
    """Месяц, покрытый только долей прежнего платежа, опорным не становится.

    Серверы оплачиваются помесячно (7 000 ₽), и в ноябре разом прошёл годовой
    платёж. Декабрьскую долю этого платежа амортизация ставит в декабрь, и
    если судить о полноте по ней, run-rate упадёт с 7 100 ₽ до 100 ₽ — ровно
    то занижение вдвое, против которого заведён #467, только молча и без
    плашки.
    """
    patcher = _patch_run_rate_dao(
        totals={
            "2026-11": {"server": 7100},
            "2026-12": {"server": 100},
        },
        entered={"2026-11": {"server"}},
    )
    try:
        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 15),
        )
    finally:
        patcher.stop()

    assert result.reference_month == "2026-11"
    assert result.monthly_expenses == 7100
    assert result.is_current_month is False


@pytest.mark.asyncio
async def test_get_run_rate_counts_amortized_share_of_entered_month(
    service, mock_session
):
    """Сумма опорного месяца включает доли прежних многомесячных платежей.

    Обратная сторона предыдущего теста: как только декабрьские серверы
    внесены, декабрь становится опорным — и его стоимость складывается из
    внесённых 7 000 ₽ и доли годового платежа, которую декабрь тоже
    оплачивает.
    """
    patcher = _patch_run_rate_dao(
        totals={"2026-12": {"server": 7100}},
        entered={"2026-12": {"server"}},
    )
    try:
        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 15),
        )
    finally:
        patcher.stop()

    assert result.reference_month == "2026-12"
    assert result.monthly_expenses == 7100


@pytest.mark.asyncio
async def test_get_run_rate_ignores_future_months(service, mock_session):
    """Месяцы позже текущего опорными не становятся."""
    patcher = _patch_run_rate_dao(
        {
            "2026-11": {"server": 8104},
            "2027-03": {"server": 99999},
        }
    )
    try:
        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 24),
        )
    finally:
        patcher.stop()

    assert result.reference_month == "2026-11"
    assert result.monthly_expenses == 8104


@pytest.mark.asyncio
async def test_get_run_rate_skips_months_without_server_category(service, mock_session):
    """Месяц с одним доменом опорным не считается — это неполные данные."""
    patcher = _patch_run_rate_dao(
        {
            "2026-10": {"server": 8104},
            "2026-11": {"domain": 200},
        }
    )
    try:
        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 24),
        )
    finally:
        patcher.stop()

    assert result.reference_month == "2026-10"


@pytest.mark.asyncio
async def test_get_run_rate_without_any_data(service, mock_session):
    """Без единой записи SERVER run-rate нулевой и честно это сообщает."""
    with patch("api.finance.services.ExpenseDAO") as exp_dao:
        exp_dao.get_monthly_category_totals = AsyncMock(return_value={})
        exp_dao.get_entered_category_months = AsyncMock(return_value={})

        result = await service.get_run_rate(
            session=mock_session,
            on_date=datetime(2026, 12, 24),
        )

    assert result.monthly_expenses == 0
    assert result.reference_month is None
    assert result.is_current_month is False


# ---------------------------------------------------------------------------
# get_unit_economics
# ---------------------------------------------------------------------------


def _patch_unit_daos(
    *,
    year_income=73594,
    sold_months=712,
    active_subs=63,
    run_rate_month="2026-11",
    run_rate_amount=8104,
):
    """Патчит DAO для get_unit_economics боевыми цифрами с прода 2026-12."""
    pay = patch("api.finance.services.PaymentTransactionDAO")
    exp = patch("api.finance.services.ExpenseDAO")
    sub = patch("api.finance.services.SubscriptionDAO")
    pay_dao, exp_dao, sub_dao = pay.start(), exp.start(), sub.start()
    pay_dao.get_year_income = AsyncMock(return_value=year_income)
    pay_dao.get_sold_subscription_months = AsyncMock(return_value=sold_months)
    sub_dao.count_active = AsyncMock(return_value=active_subs)
    totals = {run_rate_month: {"server": run_rate_amount}} if run_rate_month else {}
    exp_dao.get_monthly_category_totals = AsyncMock(return_value=totals)
    exp_dao.get_entered_category_months = AsyncMock(
        return_value={month: set(cats) for month, cats in totals.items()}
    )
    return [pay, exp, sub]


@pytest.mark.asyncio
async def test_unit_economics_exposes_structural_loss(service, mock_session):
    """Выручка 103 ₽ против себестоимости 129 ₽ — убыток ~25 ₽ на абонента.

    Ровно эти числа пришлось считать SQL-запросами руками, потому что на
    дашборде их не было вообще (#467, дефект 5). В самой задаче убыток указан
    как 26 ₽ — он посчитан от уже округлённых 103 и 129; от точных 103.36 и
    128.63 выходит 25.27, и верна именно вторая цифра.
    """
    patches = _patch_unit_daos()
    try:
        result = await service.get_unit_economics(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    assert result.revenue_per_sub_month == round(73594 / 712, 2)
    assert result.cost_per_sub == round(8104 / 63, 2)
    assert result.margin_per_sub < 0
    assert result.margin_per_sub == round(73594 / 712 - 8104 / 63, 2)
    assert result.monthly_run_rate == 8104
    assert result.active_subscriptions == 63
    assert result.sold_subscription_months == 712


@pytest.mark.asyncio
async def test_unit_economics_breakeven_in_subscribers(service, mock_session):
    """Безубыточность в абонентах = run-rate / выручку на абонент-месяц."""
    patches = _patch_unit_daos()
    try:
        result = await service.get_unit_economics(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    expected = math.ceil(8104 / round(73594 / 712, 2))
    assert result.breakeven_subscriptions == expected
    # При убыточном юните порог выше текущего числа абонентов.
    assert result.breakeven_subscriptions > result.active_subscriptions


@pytest.mark.asyncio
async def test_unit_economics_positive_margin(service, mock_session):
    """При выручке выше себестоимости маржа положительна, порог ниже факта."""
    patches = _patch_unit_daos(year_income=200000, sold_months=712, active_subs=63)
    try:
        result = await service.get_unit_economics(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    assert result.margin_per_sub > 0
    assert result.breakeven_subscriptions < result.active_subscriptions


@pytest.mark.asyncio
async def test_unit_economics_without_subscribers(service, mock_session):
    """Ноль активных подписок не роняет деление."""
    patches = _patch_unit_daos(active_subs=0)
    try:
        result = await service.get_unit_economics(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    assert result.cost_per_sub == 0.0
    assert result.active_subscriptions == 0


@pytest.mark.asyncio
async def test_unit_economics_without_sales(service, mock_session):
    """Без проданных абонент-месяцев выручка и порог нулевые, без деления."""
    patches = _patch_unit_daos(year_income=0, sold_months=0)
    try:
        result = await service.get_unit_economics(session=mock_session, year=2026)
    finally:
        for p in patches:
            p.stop()

    assert result.revenue_per_sub_month == 0.0
    assert result.breakeven_subscriptions == 0


# ---------------------------------------------------------------------------
# get_breakeven
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_breakeven_uses_run_rate_not_yearly_average(service, mock_session):
    """Безубыточность считается от run-rate, а не от среднего по году.

    Это и есть дефект #467: годовая сумма 30 000 ₽ за 10 прошедших месяцев
    давала 3 000 ₽/мес, тогда как сервис стоит 8 104 ₽/мес.
    """
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
        patch("api.finance.services.SubscriptionDAO") as sub_dao,
        patch("api.finance.services.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = datetime(2026, 10, 15)
        exp_dao.get_monthly_totals = AsyncMock(return_value=[("2026-10", 30000)])
        exp_dao.get_monthly_category_totals = AsyncMock(
            return_value={"2026-10": {"server": 8104}}
        )
        exp_dao.get_entered_category_months = AsyncMock(
            return_value={"2026-10": {"server"}}
        )
        pay_dao.get_year_income = AsyncMock(return_value=100000)
        pay_dao.count_paid_transactions = AsyncMock(return_value=200)
        pay_dao.count_monthly_payments = AsyncMock(return_value=15)
        pay_dao.get_sold_subscription_months = AsyncMock(return_value=712)
        sub_dao.count_active = AsyncMock(return_value=63)

        result = await service.get_breakeven(session=mock_session)

    avg_check = round(100000 / 200, 2)
    assert result.monthly_expenses == 8104
    assert result.payments_needed == math.ceil(8104 / avg_check)
    # Среднее по году сохранено справочно, но в расчёт не входит.
    assert result.monthly_avg_historical == 30000 // 10
    assert result.payments_needed != math.ceil(3000 / avg_check)
    assert result.current_monthly_payments == 15


@pytest.mark.asyncio
async def test_get_breakeven_zero_avg_check(service, mock_session):
    """При avg_check=0 payments_needed=0, без деления на ноль."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.ExpenseDAO") as exp_dao,
        patch("api.finance.services.SubscriptionDAO") as sub_dao,
        patch("api.finance.services.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = datetime(2026, 10, 15)
        exp_dao.get_monthly_totals = AsyncMock(return_value=[])
        exp_dao.get_monthly_category_totals = AsyncMock(return_value={})
        exp_dao.get_entered_category_months = AsyncMock(return_value={})
        pay_dao.get_year_income = AsyncMock(return_value=0)
        pay_dao.count_paid_transactions = AsyncMock(return_value=0)
        pay_dao.count_monthly_payments = AsyncMock(return_value=0)
        pay_dao.get_sold_subscription_months = AsyncMock(return_value=0)
        sub_dao.count_active = AsyncMock(return_value=0)

        result = await service.get_breakeven(session=mock_session)

    assert result.payments_needed == 0
    assert result.breakeven_subscriptions == 0


# ---------------------------------------------------------------------------
# get_trend
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_trend_mom_calculation(service, mock_session):
    """MoM за два месяца: 100 → 120 → mom_pct = 20.0."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = MagicMock(year=2026, month=11)
        pay_dao.get_monthly_revenue = AsyncMock(
            return_value=[("2026-10", 100), ("2026-11", 120)]
        )

        result = await service.get_trend(session=mock_session, months=2)

    nov = next((r for r in result if r.month == "2026-11"), None)
    assert nov is not None
    assert nov.mom_pct == 20.0


@pytest.mark.asyncio
async def test_get_trend_first_month_none(service, mock_session):
    """Первый месяц тренда имеет mom_pct=None."""
    with (
        patch("api.finance.services.PaymentTransactionDAO") as pay_dao,
        patch("api.finance.services.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = MagicMock(year=2026, month=11)
        pay_dao.get_monthly_revenue = AsyncMock(
            return_value=[("2026-10", 100), ("2026-11", 120)]
        )

        result = await service.get_trend(session=mock_session, months=2)

    # Первый из возвращённых элементов — октябрь (самый ранний из N)
    # У первого элемента mom_pct=None, так как нет предыдущего месяца в выборке
    first = result[0]
    assert first.mom_pct is None
