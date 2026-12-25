from collections import defaultdict
from datetime import date

from dateutil.relativedelta import relativedelta
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.core.dao.base import BaseDAO
from api.expense.models import Expense


def month_key(value: date) -> str:
    """Возвращает месяц даты в виде 'YYYY-MM'.

    Формат сортируемый лексикографически — на этом держится сравнение
    месяцев строками в аналитике (`month <= current_month`).

    Args:
        value: Любая дата.

    Returns
        str: Месяц в формате 'YYYY-MM'.

    """
    return f"{value.year:04d}-{value.month:02d}"


def amortize(
    amount: int,
    period_start: date,
    recurrence_months: int,
) -> list[tuple[str, int]]:
    """Раскладывает платёж на месячные доли по месяцам, которые он покрывает.

    Остаток от деления раздаётся первым месяцам по рублю, поэтому сумма долей
    равна `amount` точно: иначе годовой платёж 1 000 ₽ при делении на 12 терял
    бы 4 ₽ в год, и годовой итог расходов не сходился бы со счётом хостера.

    Args:
        amount: Сумма платежа в рублях.
        period_start: Первый месяц, который покрывает платёж.
        recurrence_months: Сколько месяцев покрывает платёж (>= 1).

    Returns
        list[tuple[str, int]]: Пары (месяц 'YYYY-MM', доля в рублях)
        в хронологическом порядке.

    """
    base, extra = divmod(amount, recurrence_months)
    parts: list[tuple[str, int]] = []
    for offset in range(recurrence_months):
        month = period_start + relativedelta(months=offset)
        share = base + 1 if offset < extra else base
        parts.append((month_key(month), share))
    return parts


class ExpenseDAO(BaseDAO[Expense]):
    """DAO для работы с расходами."""

    model = Expense

    @classmethod
    async def get_by_period(
        cls,
        session: AsyncSession,
        start: date,
        end: date,
    ) -> list[Expense]:
        """Возвращает расходы, чей период начала попадает в указанный диапазон.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            start: Начало диапазона (включительно).
            end: Конец диапазона (включительно).

        Returns
            list[Expense]: Список расходов, отсортированных по убыванию
            даты начала периода.

        """
        query = (
            select(cls.model)
            .where(
                cls.model.period_start >= start,
                cls.model.period_start <= end,
            )
            .order_by(cls.model.period_start.desc())
        )
        result = await session.execute(query)
        return list(result.scalars().all())

    @classmethod
    async def get_monthly_totals(
        cls,
        session: AsyncSession,
        year: int,
    ) -> list[tuple[str, int]]:
        """Возвращает расходы по месяцам за год с учётом амортизации.

        Платёж, покрывающий несколько месяцев (`recurrence_months > 1`),
        попадает в каждый из них долей `amount / recurrence_months`, а не
        целиком в месяц `period_start`. Поэтому годовой платёж за сервер,
        внесённый в ноябре, даёт равные доли в ноябре-декабре этого года и
        в январе-октябре следующего.

        Раскладка считается в Python, а не в SQL: `generate_series` есть
        только в PostgreSQL, а тесты api идут на SQLite — агрегация в запросе
        осталась бы без единой проверки на числах. Таблица расходов
        заполняется руками (десятки строк в год), так что выборка строк
        вместо `GROUP BY` ничего не стоит.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год, за который нужна агрегация.

        Returns
            list[tuple[str, int]]: Список пар (месяц в формате 'YYYY-MM',
            суммарный расход в рублях), отсортированных по месяцу по возрастанию.

        """
        # Платёж не может дотянуться до года, начавшись после его конца;
        # нижней границы нет — её не выразить портируемо, а отсекать в Python
        # на таблице ручного ввода дешевле, чем городить интервальную
        # арифметику под два диалекта.
        query = select(
            cls.model.amount,
            cls.model.period_start,
            cls.model.recurrence_months,
        ).where(cls.model.period_start <= date(year, 12, 31))
        result = await session.execute(query)

        prefix = f"{year:04d}-"
        totals: dict[str, int] = defaultdict(int)
        for amount, period_start, recurrence_months in result.all():
            for month, share in amortize(amount, period_start, recurrence_months):
                if month.startswith(prefix):
                    totals[month] += share
        return sorted(totals.items())

    @classmethod
    async def get_monthly_category_totals(
        cls,
        session: AsyncSession,
        year: int,
    ) -> dict[str, dict[str, int]]:
        """Возвращает амортизированные расходы в разрезе месяц × категория.

        Нужен run-rate'у (#469): по нему видно и сколько сервис стоит в
        месяце, и внесены ли вообще записи нужной категории — ноль и
        «не внесли» различимы только на этом уровне, суммарный итог месяца их
        путает.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год агрегации.

        Returns
            dict[str, dict[str, int]]: `{'2026-12': {'server': 8104}}` —
            только месяцы, в которых есть хоть одна доля.

        """
        query = select(
            cls.model.category,
            cls.model.amount,
            cls.model.period_start,
            cls.model.recurrence_months,
        ).where(cls.model.period_start <= date(year, 12, 31))
        result = await session.execute(query)

        prefix = f"{year:04d}-"
        totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for category, amount, period_start, recurrence_months in result.all():
            for month, share in amortize(amount, period_start, recurrence_months):
                if month.startswith(prefix):
                    totals[month][category.value] += share
        return {month: dict(by_cat) for month, by_cat in totals.items()}

    @classmethod
    async def get_entered_category_months(
        cls,
        session: AsyncSession,
        year: int,
    ) -> dict[str, set[str]]:
        """Возвращает категории, записи которых реально внесены в каждый месяц.

        Отвечает на вопрос «расходы за месяц уже внесли?» — и отвечает по
        факту ввода, то есть по `period_start` самих строк, **без**
        амортизации. Производный от `amortize` признак здесь не годится
        принципиально: годовой платёж раскладывает доли на двенадцать месяцев
        вперёд, и все они выглядели бы заполненными, хотя руками в них не
        внесено ничего — именно так дашборд и занижал расходы (#467).

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год.

        Returns
            dict[str, set[str]]: `{'2026-12': {'server', 'domain'}}` — только
            месяцы, в которые внесён хотя бы один платёж.

        """
        query = select(cls.model.category, cls.model.period_start).where(
            cls.model.period_start >= date(year, 1, 1),
            cls.model.period_start <= date(year, 12, 31),
        )
        result = await session.execute(query)

        entered: dict[str, set[str]] = defaultdict(set)
        for category, period_start in result.all():
            entered[month_key(period_start)].add(category.value)
        return dict(entered)

    @classmethod
    async def get_monthly_node_totals(
        cls,
        session: AsyncSession,
        year: int,
    ) -> dict[str, dict[str | None, int]]:
        """Возвращает амортизированные расходы в разрезе месяц × нода.

        Нужен разрезу «расход на ноду ÷ активные конфиги на ноде» (#472) —
        именно он находит простаивающие серверы. Расходы без привязки к ноде
        (домен, AI, реклама) приходят под ключом `None`: сваливать их на
        какую-то ноду нельзя, а терять — значит разойтись с run-rate.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год агрегации.

        Returns
            dict[str, dict[str | None, int]]: `{'2026-12': {'ru': 1764,
            None: 245}}` — только месяцы, в которых есть хоть одна доля.

        """
        query = select(
            cls.model.node_name,
            cls.model.amount,
            cls.model.period_start,
            cls.model.recurrence_months,
        ).where(cls.model.period_start <= date(year, 12, 31))
        result = await session.execute(query)

        prefix = f"{year:04d}-"
        totals: dict[str, dict[str | None, int]] = defaultdict(lambda: defaultdict(int))
        for node_name, amount, period_start, recurrence_months in result.all():
            for month, share in amortize(amount, period_start, recurrence_months):
                if month.startswith(prefix):
                    totals[month][node_name] += share
        return {month: dict(by_node) for month, by_node in totals.items()}

    @classmethod
    async def get_yearly_by_category(
        cls,
        session: AsyncSession,
        year: int,
    ) -> list[tuple[str, int]]:
        """Возвращает суммарные расходы по категориям за год.

        Амортизирует периодические платежи так же, как `get_monthly_totals`:
        иначе круговая диаграмма категорий на дашборде не сходилась бы с
        суммой P&L по тому же году.

        Args:
            session: Асинхронная SQLAlchemy-сессия.
            year: Год агрегации.

        Returns
            list[tuple[str, int]]: Список пар (значение категории, сумма в рублях),
            отсортированных по убыванию суммы.

        """
        query = select(
            cls.model.category,
            cls.model.amount,
            cls.model.period_start,
            cls.model.recurrence_months,
        ).where(cls.model.period_start <= date(year, 12, 31))
        result = await session.execute(query)

        prefix = f"{year:04d}-"
        totals: dict[str, int] = defaultdict(int)
        for category, amount, period_start, recurrence_months in result.all():
            for month, share in amortize(amount, period_start, recurrence_months):
                if month.startswith(prefix):
                    totals[category.value] += share
        return sorted(totals.items(), key=lambda item: item[1], reverse=True)
