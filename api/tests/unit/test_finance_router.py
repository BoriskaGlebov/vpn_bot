"""Тесты для api/finance/router.py — 7 GET-эндпоинтов."""

from unittest.mock import AsyncMock

import pytest

from api.admin.dependencies import check_admin_role
from api.core.dependencies import get_session
from api.finance.dependencies import get_finance_service
from api.finance.schemas import (
    SBreakevenInfo,
    SMonthlyPnL,
    SMonthlyTrend,
    SNodeCost,
    SRunRate,
    SUnitEconomics,
    SYearlySummary,
)
from api.tests.conftest import fake_admin


@pytest.fixture
def mock_finance_service():
    """Мок FinanceService."""
    return AsyncMock()


@pytest.fixture
def client(make_client, mock_finance_service, mock_session):
    """TestClient с подменёнными зависимостями."""
    with make_client(
        {
            get_finance_service: lambda: mock_finance_service,
            get_session: lambda: mock_session,
            check_admin_role: lambda: fake_admin(),
        }
    ) as c:
        yield c


# ---------------------------------------------------------------------------
# GET /finance/pnl
# ---------------------------------------------------------------------------


def test_get_pnl_200(client, mock_finance_service):
    """GET /finance/pnl?year=2026 → 200, список P&L."""
    mock_finance_service.get_monthly_pnl.return_value = [
        SMonthlyPnL(
            month="2026-10",
            revenue=10000,
            expenses=3000,
            profit=7000,
            margin_pct=70.0,
            expenses_entered=True,
        )
    ]

    resp = client.get("/finance/pnl", params={"year": 2026})

    assert resp.status_code == 200
    assert len(resp.json()) == 1
    mock_finance_service.get_monthly_pnl.assert_awaited_once()


# ---------------------------------------------------------------------------
# GET /finance/summary
# ---------------------------------------------------------------------------


def test_get_summary_200(client, mock_finance_service):
    """GET /finance/summary?year=2026 → 200."""
    mock_finance_service.get_yearly_summary.return_value = SYearlySummary(
        year=2026,
        total_revenue=100000,
        total_expenses=50000,
        total_profit=50000,
        avg_check=500.0,
        mrr=6489,
        arpu=103.0,
        arppu_yearly=920.0,
        active_subscriptions=63,
        active_by_type={"standard": 63},
        sold_subscription_months=712,
        paying_users=100,
        total_users=200,
        conversion_pct=50.0,
    )

    resp = client.get("/finance/summary", params={"year": 2026})

    assert resp.status_code == 200
    assert resp.json()["year"] == 2026


# ---------------------------------------------------------------------------
# GET /finance/breakeven
# ---------------------------------------------------------------------------


def test_get_breakeven_200(client, mock_finance_service):
    """GET /finance/breakeven → 200."""
    mock_finance_service.get_breakeven.return_value = SBreakevenInfo(
        monthly_expenses=10000,
        monthly_avg_historical=6000,
        run_rate=SRunRate(
            monthly_expenses=10000,
            reference_month="2026-12",
            is_current_month=True,
            by_category={"server": 10000},
        ),
        avg_check=500.0,
        payments_needed=20,
        breakeven_subscriptions=79,
        current_monthly_payments=15,
        current_subscriptions=63,
        gap=5,
    )

    resp = client.get("/finance/breakeven")

    assert resp.status_code == 200
    assert resp.json()["payments_needed"] == 20


# ---------------------------------------------------------------------------
# GET /finance/unit-economics
# ---------------------------------------------------------------------------


def test_get_unit_economics_200(client, mock_finance_service):
    """GET /finance/unit-economics → 200 с отрицательной маржой."""
    mock_finance_service.get_unit_economics.return_value = SUnitEconomics(
        revenue_per_sub_month=103.36,
        cost_per_sub=128.63,
        margin_per_sub=-25.27,
        active_subscriptions=63,
        active_by_type={"standard": 63},
        sold_subscription_months=712,
        monthly_run_rate=8104,
        breakeven_subscriptions=79,
    )

    resp = client.get("/finance/unit-economics", params={"year": 2026})

    assert resp.status_code == 200
    body = resp.json()
    assert body["margin_per_sub"] == -25.27
    assert body["breakeven_subscriptions"] == 79
    mock_finance_service.get_unit_economics.assert_awaited_once()


# ---------------------------------------------------------------------------
# GET /finance/node-costs
# ---------------------------------------------------------------------------


def test_get_node_costs_200(client, mock_finance_service):
    """GET /finance/node-costs → 200, простаивающая нода первой."""
    mock_finance_service.get_node_costs.return_value = [
        SNodeCost(
            node_name="nyc",
            location="nyc",
            monthly_cost=1062,
            active_configs=0,
            cost_per_config=None,
            is_idle=True,
        ),
        SNodeCost(
            node_name="ru",
            location="\U0001f1f7\U0001f1fa Россия",
            monthly_cost=1764,
            active_configs=64,
            cost_per_config=27.56,
            is_idle=False,
        ),
    ]

    resp = client.get("/finance/node-costs")

    assert resp.status_code == 200
    body = resp.json()
    assert body[0]["is_idle"] is True
    assert body[0]["cost_per_config"] is None
    mock_finance_service.get_node_costs.assert_awaited_once()


# ---------------------------------------------------------------------------
# GET /finance/run-rate
# ---------------------------------------------------------------------------


def test_get_run_rate_200(client, mock_finance_service):
    """GET /finance/run-rate → 200 с опорным месяцем."""
    mock_finance_service.get_run_rate.return_value = SRunRate(
        monthly_expenses=8104,
        reference_month="2026-11",
        is_current_month=False,
        by_category={"server": 8000, "domain": 104},
    )

    resp = client.get("/finance/run-rate")

    assert resp.status_code == 200
    body = resp.json()
    assert body["monthly_expenses"] == 8104
    assert body["reference_month"] == "2026-11"
    assert body["is_current_month"] is False
    mock_finance_service.get_run_rate.assert_awaited_once()


# ---------------------------------------------------------------------------
# GET /finance/trend
# ---------------------------------------------------------------------------


def test_get_trend_200(client, mock_finance_service):
    """GET /finance/trend?months=6 → 200."""
    mock_finance_service.get_trend.return_value = [
        SMonthlyTrend(month="2026-10", revenue=10000, mom_pct=None),
        SMonthlyTrend(month="2026-11", revenue=12000, mom_pct=20.0),
    ]

    resp = client.get("/finance/trend", params={"months": 6})

    assert resp.status_code == 200
    assert len(resp.json()) == 2
