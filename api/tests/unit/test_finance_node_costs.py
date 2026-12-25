"""Тесты разреза расходов по нодам (#472).

Главное, что здесь проверяется, — две ловушки, из-за которых разрез показывал
бы противоположное правде: конфиги каскада, физически живущие на входной ноде,
и нода с расходом при нуле абонентов.
"""

import uuid
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from api.expense.dao import ExpenseDAO
from api.expense.models import Expense
from api.finance.services import FinanceService
from api.users.models import Role, User
from api.vpn.dao import VPNConfigDAO
from api.vpn.models import VPNConfig, VPNConfigStatus
from shared.enums.admin_enum import RoleEnum
from shared.enums.expense_enum import ExpenseCategory
from shared.enums.vpn_enum import VPNBackend
from shared.vpn.locations import REMNAWAVE_LOCATION, REMNAWAVE_NODE, RU_AUTO_NODE


async def _role(session) -> Role:
    """Возвращает роль USER, создавая её при необходимости."""
    found = await session.execute(select(Role).where(Role.name == RoleEnum.USER))
    role = found.scalar_one_or_none()
    if role is None:
        role = Role(name=RoleEnum.USER)
        session.add(role)
        await session.flush()
    return role


@pytest.fixture
def service():
    """Экземпляр FinanceService."""
    return FinanceService()


def _patch_node_daos(costs, configs, *, entry_node="ru", display=None):
    """Патчит DAO и конфиг под разрез по нодам.

    Args:
        costs: Расходы опорного месяца по нодам.
        configs: Активные конфиги по нодам (ключи — node_name).
        entry_node: Входная нода каскада из `[awgr] entry_node`.
        display: Карта node_name → NodeDisplay.

    """
    exp = patch("api.finance.services.ExpenseDAO")
    vpn = patch("api.finance.services.VPNConfigDAO")
    cfg = patch("api.finance.services.settings_api")
    exp_dao, vpn_dao, settings = exp.start(), vpn.start(), cfg.start()
    exp_dao.get_monthly_category_totals = AsyncMock(
        return_value={"2026-12": {"server": sum(costs.values())}}
    )
    exp_dao.get_entered_category_months = AsyncMock(
        return_value={"2026-12": {"server"}}
    )
    exp_dao.get_monthly_node_totals = AsyncMock(return_value={"2026-12": costs})
    vpn_dao.count_active_by_node = AsyncMock(return_value=dict(configs))
    settings.cascade_entry_node = entry_node
    settings.vpn_node_display = display or {}
    settings.core.tzinfo = None
    return [exp, vpn, cfg]


async def _rows(service, costs, configs, **kw):
    patches = _patch_node_daos(costs, configs, **kw)
    try:
        return await service.get_node_costs(
            session=AsyncMock(),
            on_date=datetime(2026, 12, 24),
        )
    finally:
        for p in patches:
            p.stop()


# ---------------------------------------------------------------------------
# простаивающие ноды
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idle_node_goes_first_and_has_no_cost_per_config(service):
    """Нода с расходом и нулём конфигов возглавляет таблицу.

    Ровно этот случай — NYC и PRG за 1 062 ₽/мес без единого конфига —
    дашборд не показывал (#467, дефект 6).
    """
    rows = await _rows(
        service,
        costs={"de": 878, "nyc": 1062},
        configs={"de": 40},
    )

    assert rows[0].node_name == "nyc"
    assert rows[0].is_idle is True
    assert rows[0].active_configs == 0
    # Не ноль: «0 ₽ за абонента» соврал бы в самую опасную сторону.
    assert rows[0].cost_per_config is None
    assert rows[1].node_name == "de"
    assert rows[1].is_idle is False


@pytest.mark.asyncio
async def test_node_with_configs_but_no_cost_is_not_idle(service):
    """Нода без расхода, но с абонентами простаивающей не считается."""
    rows = await _rows(service, costs={}, configs={"de": 40})

    assert rows[0].node_name == "de"
    assert rows[0].is_idle is False
    assert rows[0].monthly_cost == 0


@pytest.mark.asyncio
async def test_rows_sorted_by_cost_per_config_desc(service):
    """Непростаивающие ноды идут по убыванию цены за абонента."""
    rows = await _rows(
        service,
        costs={"de": 878, "sof": 1140, "sto": 1336},
        configs={"de": 40, "sof": 6, "sto": 16},
    )

    assert [row.node_name for row in rows] == ["sof", "sto", "de"]
    assert rows[0].cost_per_config == 190.0


# ---------------------------------------------------------------------------
# каскад
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cascade_configs_counted_towards_entry_node(service):
    """Конфиги «RU авто» засчитываются входной ноде каскада.

    Они хранятся с node_name = ru_auto, но подключаются к РФ-входу и
    нагружают именно его. Без этого вход каскада показывал бы полную
    стоимость при нуле абонентов и попал бы в простаивающие.
    """
    rows = await _rows(
        service,
        costs={"ru": 1764},
        configs={RU_AUTO_NODE: 60, "ru": 4},
        entry_node="ru",
    )

    assert len(rows) == 1
    assert rows[0].node_name == "ru"
    assert rows[0].active_configs == 64
    assert rows[0].is_idle is False
    assert rows[0].cost_per_config == round(1764 / 64, 2)


@pytest.mark.asyncio
async def test_cascade_configs_kept_separate_without_entry_node(service):
    """Без [awgr] entry_node каскадные абоненты не теряются из разреза."""
    rows = await _rows(
        service,
        costs={"ru": 1764},
        configs={RU_AUTO_NODE: 60},
        entry_node=None,
    )

    by_node = {row.node_name: row for row in rows}
    assert by_node[RU_AUTO_NODE].active_configs == 60
    assert by_node["ru"].is_idle is True


# ---------------------------------------------------------------------------
# подписи и расходы без ноды
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expenses_without_node_get_their_own_row(service):
    """Домен и AI не сваливаются на ноду и не теряются."""
    rows = await _rows(service, costs={"ru": 1764, None: 245}, configs={"ru": 64})

    no_node = next(row for row in rows if row.node_name is None)
    assert no_node.monthly_cost == 245
    assert no_node.location == "Без привязки к ноде"
    # Домен и AI конфигов не имеют по своей природе — это не простаивающий
    # сервер, и тревога на этой строке приучила бы её игнорировать.
    assert no_node.is_idle is False


@pytest.mark.asyncio
async def test_remnawave_is_its_own_row_with_its_own_cost(service):
    """Абоненты панели — отдельная строка со своей ценой за абонента.

    Подписки Remnawave хранятся без ноды, и пока они попадали в строку «без
    привязки», её ₽/абонента складывались из расхода на домен и числа
    абонентов панели — из несвязанных чисел.
    """
    rows = await _rows(
        service,
        costs={"ru": 1764, REMNAWAVE_NODE: 2000, None: 245},
        configs={"ru": 64, REMNAWAVE_NODE: 40},
    )

    panel = next(row for row in rows if row.node_name == REMNAWAVE_NODE)
    assert panel.location == REMNAWAVE_LOCATION
    assert panel.monthly_cost == 2000
    assert panel.active_configs == 40
    assert panel.cost_per_config == 50.0
    assert panel.is_idle is False

    no_node = next(row for row in rows if row.node_name is None)
    assert no_node.active_configs == 0
    assert no_node.cost_per_config is None


@pytest.mark.asyncio
async def test_remnawave_without_expenses_is_not_idle(service):
    """Панель без размеченного расхода в простаивающие не попадает.

    Платежи за её серверы могут быть ещё не размечены именем `remnawave`, и
    тревога на строке с 40 абонентами приучила бы игнорировать бейдж.
    """
    rows = await _rows(
        service,
        costs={"ru": 1764},
        configs={"ru": 64, REMNAWAVE_NODE: 40},
    )

    panel = next(row for row in rows if row.node_name == REMNAWAVE_NODE)
    assert panel.monthly_cost == 0
    assert panel.is_idle is False


@pytest.mark.asyncio
async def test_unknown_node_is_shown_not_hidden(service):
    """Нода, которой нет в конфиге, показывается сырым ключом.

    Выведенный из обращения сервер обязан остаться видимым, иначе он снова
    исчезнет из виду — ради этого разрез и делался.
    """
    rows = await _rows(service, costs={"prg": 531}, configs={})

    assert rows[0].node_name == "prg"
    assert rows[0].location == "prg"
    assert rows[0].is_idle is True


@pytest.mark.asyncio
async def test_no_rows_without_any_expenses(service):
    """Без внесённых расходов разрез пуст, а не падает."""
    exp = patch("api.finance.services.ExpenseDAO")
    vpn = patch("api.finance.services.VPNConfigDAO")
    exp_dao, vpn_dao = exp.start(), vpn.start()
    exp_dao.get_monthly_category_totals = AsyncMock(return_value={})
    exp_dao.get_entered_category_months = AsyncMock(return_value={})
    vpn_dao.count_active_by_node = AsyncMock(return_value={})
    try:
        rows = await service.get_node_costs(
            session=AsyncMock(),
            on_date=datetime(2026, 12, 24),
        )
    finally:
        exp.stop()
        vpn.stop()

    assert rows == []


# ---------------------------------------------------------------------------
# согласованность с run-rate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_count_active_by_node_ignores_deleted(session):
    """В знаменатель идут только ACTIVE-конфиги.

    Помеченные на удаление и удалённые нагрузку на сервер не создают, но
    завысили бы число абонентов и занизили цену за абонента.
    """
    role = await _role(session)
    user = User(
        telegram_id=777001,
        username="node_counter",
        first_name="N",
        last_name="C",
        role=role,
    )
    session.add(user)
    await session.flush()

    for node_name, config_status in [
        ("ru", VPNConfigStatus.ACTIVE),
        ("ru", VPNConfigStatus.ACTIVE),
        ("ru", VPNConfigStatus.PENDING_DELETE),
        ("de", VPNConfigStatus.DELETED),
        (None, VPNConfigStatus.ACTIVE),
    ]:
        session.add(
            VPNConfig(
                user_id=user.id,
                file_name=f"{node_name}-{config_status.value}-{uuid.uuid4().hex[:6]}",
                pub_key=uuid.uuid4().hex,
                status=config_status,
                node_name=node_name,
                backend=VPNBackend.AMNEZIA,
            )
        )
    await session.flush()

    counts = await VPNConfigDAO.count_active_by_node(session=session)

    assert counts == {"ru": 2, None: 1}


@pytest.mark.asyncio
async def test_count_active_by_node_buckets_remnawave_separately(session):
    """Подписки панели считаются под своим ключом, а не теряются в `None`.

    У них нет `node_name` (одна панель на все локации), но нагрузка на железо
    от них такая же: в строке «без привязки к ноде» они смешивались с
    доменом и рекламой.
    """
    role = await _role(session)
    user = User(
        telegram_id=777002,
        username="panel_counter",
        first_name="P",
        last_name="C",
        role=role,
    )
    session.add(user)
    await session.flush()

    for backend in (
        VPNBackend.REMNAWAVE,
        VPNBackend.REMNAWAVE,
        VPNBackend.AMNEZIA,
    ):
        session.add(
            VPNConfig(
                user_id=user.id,
                file_name=f"{backend.value}-{uuid.uuid4().hex[:6]}",
                pub_key=uuid.uuid4().hex,
                status=VPNConfigStatus.ACTIVE,
                node_name=None,
                backend=backend,
            )
        )
    await session.flush()

    counts = await VPNConfigDAO.count_active_by_node(session=session)

    assert counts == {REMNAWAVE_NODE: 2, None: 1}


@pytest.mark.asyncio
async def test_node_totals_match_monthly_totals(session):
    """Сумма расходов по нодам сходится с итогом месяца.

    Таблица нод и карточка «Расходы в месяц» считаются разными методами на
    одной странице — разойдясь, они снова сделали бы дашборд
    противоречивым.
    """
    for node_name, amount, months in [
        ("ru", 1764, 1),
        ("de", 878, 1),
        (None, 1248, 12),
    ]:
        session.add(
            Expense(
                amount=amount,
                category=ExpenseCategory.SERVER,
                period_start=date(2026, 12, 1),
                recurrence_months=months,
                node_name=node_name,
            )
        )
    await session.flush()

    monthly = await ExpenseDAO.get_monthly_totals(session=session, year=2026)
    by_node = await ExpenseDAO.get_monthly_node_totals(session=session, year=2026)

    assert sum(total for _, total in monthly) == sum(by_node["2026-12"].values())
