from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field

from shared.enums.expense_enum import ExpenseCategory


class SYearlySummary(BaseModel):
    """Годовой финансовый итог (зеркало api/finance/schemas.py)."""

    year: int
    total_revenue: int
    total_expenses: int
    total_profit: int
    avg_check: float
    mrr: int
    # arpu — рубли с абонента в месяц; годовой ARPPU лежит отдельно (#470).
    arpu: float
    arppu_yearly: float
    active_subscriptions: int
    active_by_type: dict[str, int]
    sold_subscription_months: int
    paying_users: int
    total_users: int
    conversion_pct: float


class SExpenseCreate(BaseModel):
    """Данные для создания расхода (зеркало api/expense/schemas.py)."""

    amount: int = Field(..., gt=0)
    category: ExpenseCategory
    description: str | None = None
    period_start: date
    period_end: date | None = None
    node_name: str | None = Field(None, max_length=64)
    recurrence_months: int = Field(1, ge=1)


class SExpenseRead(BaseModel):
    """Созданный расход (ответ API)."""

    id: int
    amount: int
    category: ExpenseCategory
    description: str | None
    period_start: date
    period_end: date | None
    node_name: str | None
    recurrence_months: int
    created_at: datetime
    updated_at: datetime
