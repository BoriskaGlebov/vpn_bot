"""expenses: recurrence_months вместо is_recurring

`is_recurring: bool` хранил только «периодический / разовый» и ни на что не
влиял: `ExpenseDAO.get_monthly_totals` агрегировал расходы по `period_start`,
поэтому годовой платёж за сервер падал целиком в один месяц и ломал P&L,
безубыточность и тренд на всех остальных (#412, #467).

`recurrence_months` отвечает на вопрос «сколько месяцев покрывает платёж»:
1 — разовый или ежемесячный, 3 — квартал, 12 — год. Сумма делится на это
число и амортизируется по месяцам начиная с `period_start`.

Перенос данных: `is_recurring` не различал период, поэтому и true, и false
дают `recurrence_months = 1` — прежнее поведение сохраняется байт в байт, а
реальные периоды проставляются руками в админке.

`downgrade` необратим по данным: обе прежние группы схлопнуты в единицу, и
восстановить, какая запись была разовой, уже нечем. Все записи получают
`is_recurring = true` (прежний `server_default`) — выводить признак из
`recurrence_months` нельзя, там обратная логика: годовой платёж (12) как раз
самый периодический из всех, а не разовый.

Revision ID: a3f91c7e5b28
Revises: b7c41e9f2a30
Create Date: 2026-12-24 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a3f91c7e5b28"
down_revision: Union[str, Sequence[str], None] = "b7c41e9f2a30"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHECK_NAME = "ck_expenses_recurrence_months_positive"


def upgrade() -> None:
    """Добавляет recurrence_months, переносит данные и удаляет is_recurring."""
    op.add_column(
        "expenses",
        sa.Column(
            "recurrence_months",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    op.create_check_constraint(
        CHECK_NAME,
        "expenses",
        "recurrence_months >= 1",
    )
    op.drop_column("expenses", "is_recurring")


def downgrade() -> None:
    """Возвращает is_recurring; период платежа при этом теряется."""
    op.add_column(
        "expenses",
        sa.Column(
            "is_recurring",
            sa.Boolean(),
            nullable=False,
            server_default="true",
        ),
    )
    op.drop_constraint(CHECK_NAME, "expenses", type_="check")
    op.drop_column("expenses", "recurrence_months")
