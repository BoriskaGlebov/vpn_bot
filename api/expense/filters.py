"""Фильтры списка расходов в админке (#467).

`StaticValuesFilter` из sqladmin подставляет значение в запрос как есть
(`query.filter(column_obj == value)`), а приходит оно из query-строки всегда
строкой. Для `category` это безразлично — колонка строковая, — но
`recurrence_months` объявлена `Integer`, и SQLAlchemy не приводит тип за
драйвер: в запрос уходит bind-параметр `'12'`, который asyncpg отвергает как
невалидный аргумент для `int4`. Поэтому значение приводится к int до
сравнения.
"""

from typing import Any

from sqladmin.filters import StaticValuesFilter
from sqlalchemy.sql.expression import Select

from api.expense.models import Expense

# Ключ — число месяцев, которые покрывает платёж; подписи используются и
# фильтром, и форматером колонки в admin.py.
RECURRENCE_LABELS: dict[int, str] = {
    1: "разовый / ежемес.",
    3: "ежекварт.",
    6: "полугодовой",
    12: "годовой",
}


class RecurrenceMonthsFilter(StaticValuesFilter):
    """Фильтр расходов по периоду платежа с приведением значения к int."""

    def __init__(self) -> None:
        """Собирает варианты из RECURRENCE_LABELS."""
        super().__init__(
            Expense.recurrence_months,
            values=[
                (str(months), label) for months, label in RECURRENCE_LABELS.items()
            ],
            title="Период платежа",
        )

    async def get_filtered_query(
        self,
        query: Select[Any],
        value: Any,
        model: Any,
    ) -> Select[Any]:
        """Фильтрует по числу месяцев, отбрасывая нечисловые значения.

        Args:
            query: Исходный запрос списка.
            value: Значение из query-строки ('' — фильтр не выбран).
            model: Модель представления.

        Returns
            Select: Запрос с наложенным условием либо исходный, если фильтр
            не выбран или значение не число (подделанная query-строка).

        """
        if value == "":
            return query
        try:
            months = int(value)
        except (TypeError, ValueError):
            return query
        return query.filter(Expense.recurrence_months == months)
