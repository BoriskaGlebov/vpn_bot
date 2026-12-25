"""Тесты для api/expense/dao.py: get_by_period, get_monthly_totals, get_yearly_by_category.

Агрегации прогоняются на реальной (SQLite) сессии, а не на моках: смысл
`get_monthly_totals` после #467 — в раскладке платежа по месяцам, и мок
`session.execute` проверял бы только то, что DAO отдаёт обратно
подсунутые ему строки.
"""

from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from api.expense.dao import ExpenseDAO, amortize
from api.expense.models import Expense
from shared.enums.expense_enum import ExpenseCategory


async def _add(session, **kwargs) -> Expense:
    """Создаёт расход с минимумом обязательных полей."""
    defaults = {
        "amount": 1200,
        "category": ExpenseCategory.SERVER,
        "period_start": date(2026, 1, 1),
        "recurrence_months": 1,
    }
    defaults.update(kwargs)
    expense = Expense(**defaults)
    session.add(expense)
    await session.flush()
    return expense


# ---------------------------------------------------------------------------
# инвариант recurrence_months
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recurrence_months_defaults_to_one(session):
    """Без явного значения платёж считается покрывающим один месяц."""
    expense = Expense(
        amount=100,
        category=ExpenseCategory.SERVER,
        period_start=date(2026, 1, 1),
    )
    session.add(expense)
    await session.flush()

    assert expense.recurrence_months == 1


@pytest.mark.asyncio
async def test_recurrence_months_zero_rejected_by_constraint(session):
    """Ноль не доходит до базы: иначе amortize делил бы на ноль."""
    session.add(
        Expense(
            amount=100,
            category=ExpenseCategory.SERVER,
            period_start=date(2026, 1, 1),
            recurrence_months=0,
        )
    )

    with pytest.raises(IntegrityError):
        await session.flush()


# ---------------------------------------------------------------------------
# amortize
# ---------------------------------------------------------------------------


def test_amortize_single_month_keeps_amount():
    """Разовый платёж целиком остаётся в своём месяце."""
    assert amortize(5000, date(2026, 10, 1), 1) == [("2026-10", 5000)]


def test_amortize_year_spreads_across_year_boundary():
    """Годовой платёж из ноября доходит до октября следующего года."""
    parts = amortize(1200, date(2026, 11, 1), 12)

    assert len(parts) == 12
    assert parts[0] == ("2026-11", 100)
    assert parts[1] == ("2026-12", 100)
    assert parts[2] == ("2027-01", 100)
    assert parts[-1] == ("2027-10", 100)


def test_amortize_distributes_remainder_without_losing_rubles():
    """Остаток от деления раздаётся первым месяцам, сумма долей равна платежу."""
    parts = amortize(1000, date(2026, 1, 1), 12)

    assert sum(share for _, share in parts) == 1000
    # 1000 // 12 == 83, остаток 4 — по рублю первым четырём месяцам.
    assert [share for _, share in parts[:5]] == [84, 84, 84, 84, 83]


def test_amortize_quarter_counts_calendar_months():
    """Квартальный платёж занимает три календарных месяца подряд."""
    parts = amortize(900, date(2026, 12, 15), 3)

    assert [month for month, _ in parts] == ["2026-12", "2027-01", "2027-02"]


# ---------------------------------------------------------------------------
# get_by_period
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_by_period_returns_list(mock_session):
    """get_by_period возвращает список расходов из session.execute."""
    fake_expense = MagicMock()
    result_mock = MagicMock()
    result_mock.scalars.return_value.all.return_value = [fake_expense]
    mock_session.execute = AsyncMock(return_value=result_mock)

    result = await ExpenseDAO.get_by_period(
        session=mock_session,
        start=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )

    assert result == [fake_expense]
    mock_session.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# get_monthly_totals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_monthly_totals_one_off_stays_in_its_month(session):
    """Разовый платёж попадает только в месяц period_start."""
    await _add(session, amount=5000, period_start=date(2026, 10, 1))

    totals = await ExpenseDAO.get_monthly_totals(session=session, year=2026)

    assert totals == [("2026-10", 5000)]


@pytest.mark.asyncio
async def test_get_monthly_totals_amortizes_yearly_payment(session):
    """Годовой платёж из ноября даёт доли в ноябре-декабре, а не пик в ноябре.

    Это и есть дефект #412: 14 772 ₽ одной записью превращали ноябрь в
    аномалию, а остальные месяцы — в ноль.
    """
    await _add(
        session,
        amount=12000,
        period_start=date(2026, 11, 1),
        recurrence_months=12,
    )

    totals = await ExpenseDAO.get_monthly_totals(session=session, year=2026)

    assert totals == [("2026-11", 1000), ("2026-12", 1000)]


@pytest.mark.asyncio
async def test_get_monthly_totals_includes_tail_of_previous_year(session):
    """Хвост прошлогоднего платежа виден в следующем году."""
    await _add(
        session,
        amount=12000,
        period_start=date(2026, 11, 1),
        recurrence_months=12,
    )

    totals = await ExpenseDAO.get_monthly_totals(session=session, year=2027)

    assert len(totals) == 10
    assert totals[0] == ("2027-01", 1000)
    assert totals[-1] == ("2027-10", 1000)


@pytest.mark.asyncio
async def test_get_monthly_totals_sums_overlapping_payments(session):
    """Доли разных платежей в одном месяце складываются."""
    await _add(session, amount=900, period_start=date(2026, 3, 1), recurrence_months=3)
    await _add(session, amount=500, period_start=date(2026, 4, 10))

    totals = await ExpenseDAO.get_monthly_totals(session=session, year=2026)

    assert totals == [("2026-03", 300), ("2026-04", 800), ("2026-05", 300)]


@pytest.mark.asyncio
async def test_get_monthly_totals_ignores_future_payments(session):
    """Платёж, начинающийся после конца года, в этот год не попадает."""
    await _add(session, amount=5000, period_start=date(2027, 1, 1))

    totals = await ExpenseDAO.get_monthly_totals(session=session, year=2026)

    assert totals == []


@pytest.mark.asyncio
async def test_get_monthly_totals_sorted_by_month(session):
    """Месяцы отсортированы по возрастанию независимо от порядка вставки."""
    await _add(session, amount=100, period_start=date(2026, 12, 1))
    await _add(session, amount=100, period_start=date(2026, 2, 1))
    await _add(session, amount=100, period_start=date(2026, 7, 1))

    totals = await ExpenseDAO.get_monthly_totals(session=session, year=2026)

    assert [month for month, _ in totals] == ["2026-02", "2026-07", "2026-12"]


# ---------------------------------------------------------------------------
# get_monthly_category_totals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_monthly_category_totals_splits_by_category(session):
    """Месяц разложен по категориям, доли внутри категории сложены."""
    await _add(
        session,
        amount=8000,
        category=ExpenseCategory.SERVER,
        period_start=date(2026, 12, 1),
    )
    await _add(
        session,
        amount=1248,
        category=ExpenseCategory.DOMAIN,
        period_start=date(2026, 12, 1),
        recurrence_months=12,
    )

    totals = await ExpenseDAO.get_monthly_category_totals(session=session, year=2026)

    assert totals == {"2026-12": {"server": 8000, "domain": 104}}


@pytest.mark.asyncio
async def test_get_monthly_category_totals_omits_empty_months(session):
    """Месяцы без единой доли в выдачу не попадают.

    На этом строится признак «расходы за месяц не внесены»: отсутствие ключа
    и ноль — разные вещи.
    """
    await _add(session, amount=500, period_start=date(2026, 6, 1))

    totals = await ExpenseDAO.get_monthly_category_totals(session=session, year=2026)

    assert list(totals) == ["2026-06"]


# ---------------------------------------------------------------------------
# get_entered_category_months
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_entered_months_count_rows_not_amortized_shares(session):
    """Полнота месяца меряется внесёнными строками, а не долями платежа.

    Годовой платёж покрывает двенадцать месяцев, и амортизация ставит долю в
    каждый. Если считать такой месяц заполненным, run-rate упадёт до одной
    доли, а плашка «расходы не внесены» не покажется — то самое занижение
    вдвое, против которого заведён #467.
    """
    await _add(
        session,
        amount=1200,
        period_start=date(2026, 1, 1),
        recurrence_months=12,
    )

    totals = await ExpenseDAO.get_monthly_category_totals(session=session, year=2026)
    entered = await ExpenseDAO.get_entered_category_months(session=session, year=2026)

    assert len(totals) == 12
    assert list(entered) == ["2026-01"]
    assert entered["2026-01"] == {ExpenseCategory.SERVER.value}


@pytest.mark.asyncio
async def test_entered_months_keep_categories_apart(session):
    """Месяц с одним доменом не выглядит месяцем с внесёнными серверами."""
    await _add(
        session,
        amount=200,
        category=ExpenseCategory.DOMAIN,
        period_start=date(2026, 7, 1),
    )
    await _add(session, amount=7000, period_start=date(2026, 8, 1))

    entered = await ExpenseDAO.get_entered_category_months(session=session, year=2026)

    assert entered == {
        "2026-07": {ExpenseCategory.DOMAIN.value},
        "2026-08": {ExpenseCategory.SERVER.value},
    }


@pytest.mark.asyncio
async def test_entered_months_ignore_other_years(session):
    """Платёж прошлого года не делает заполненным месяц запрошенного."""
    await _add(session, amount=7000, period_start=date(2025, 12, 1))

    entered = await ExpenseDAO.get_entered_category_months(session=session, year=2026)

    assert entered == {}


# ---------------------------------------------------------------------------
# get_yearly_by_category
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_yearly_by_category_amortizes_and_sorts(session):
    """Категории амортизируются так же, как месяцы, и сортируются по убыванию."""
    await _add(
        session,
        amount=12000,
        category=ExpenseCategory.SERVER,
        period_start=date(2026, 11, 1),
        recurrence_months=12,
    )
    await _add(
        session,
        amount=3000,
        category=ExpenseCategory.DOMAIN,
        period_start=date(2026, 5, 1),
    )

    by_category = await ExpenseDAO.get_yearly_by_category(session=session, year=2026)

    # SERVER: только две доли по 1000 попадают в 2026 год, DOMAIN — все 3000.
    assert by_category == [("domain", 3000), ("server", 2000)]


@pytest.mark.asyncio
async def test_get_yearly_by_category_matches_monthly_totals(session):
    """Сумма по категориям сходится с суммой по месяцам за тот же год.

    Круговая диаграмма и P&L на дашборде считаются разными методами — они
    обязаны давать одно число, иначе дашборд снова противоречит сам себе.
    """
    await _add(
        session, amount=1000, period_start=date(2026, 1, 1), recurrence_months=12
    )
    await _add(
        session,
        amount=4500,
        category=ExpenseCategory.AI_LLM,
        period_start=date(2026, 6, 1),
        recurrence_months=6,
    )
    await _add(
        session,
        amount=777,
        category=ExpenseCategory.OTHER,
        period_start=date(2026, 9, 3),
    )

    monthly = await ExpenseDAO.get_monthly_totals(session=session, year=2026)
    by_category = await ExpenseDAO.get_yearly_by_category(session=session, year=2026)

    assert sum(total for _, total in monthly) == sum(total for _, total in by_category)
