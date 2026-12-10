"""Фильтр списка VPN-конфигов по ноде с явным пунктом «без ноды» (#442)."""

import pytest
from sqlalchemy import select

from api.core.config import settings_api
from api.vpn.filters import (
    ALL_LABEL,
    ALL_VALUE,
    NO_NODE_LABEL,
    NO_NODE_VALUE,
    NodeNameFilter,
)
from api.vpn.models import VPNConfig
from shared.vpn.locations import NodeDisplay


def make_run_query(rows):
    """Заглушка `run_query`: игнорирует запрос, отдаёт заранее заданные строки."""

    async def _run_query(query):
        return rows

    return _run_query


@pytest.fixture
def filt() -> NodeNameFilter:
    return NodeNameFilter()


@pytest.mark.asyncio
async def test_lookups_first_item_is_all(filt, monkeypatch):
    """Первый пункт списка — «Все» с пустым значением."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    lookups = await filt.lookups(None, VPNConfig, make_run_query([]))

    assert lookups[0] == (ALL_VALUE, ALL_LABEL)


@pytest.mark.asyncio
async def test_lookups_last_item_is_no_node(filt, monkeypatch):
    """Последний пункт списка — «без ноды» (конфиги Remnawave)."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    lookups = await filt.lookups(None, VPNConfig, make_run_query([]))

    assert lookups[-1] == (NO_NODE_VALUE, NO_NODE_LABEL)


@pytest.mark.asyncio
async def test_lookups_known_nodes_use_display_label_sorted_by_country(
    filt, monkeypatch
):
    """Ноды из конфига идут с подписью «флаг страна», по алфавиту страны."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {
            "fr": NodeDisplay(flag="🇫🇷", country="Франция (Париж)"),
            "de": NodeDisplay(flag="🇩🇪", country="Германия (Франкфурт)"),
        },
    )

    lookups = await filt.lookups(None, VPNConfig, make_run_query([]))

    assert lookups[1:3] == [
        ("de", "🇩🇪 Германия (Франкфурт)"),
        ("fr", "🇫🇷 Франция (Париж)"),
    ]


@pytest.mark.asyncio
async def test_lookups_db_only_node_is_shown_as_raw_key(filt, monkeypatch):
    """Нода из БД, отсутствующая в конфиге стадии, попадает в список сырым ключом."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    lookups = await filt.lookups(None, VPNConfig, make_run_query([("ghost-node",)]))

    assert ("ghost-node", "ghost-node") in lookups


@pytest.mark.asyncio
async def test_lookups_none_row_is_not_turned_into_a_choice(filt, monkeypatch):
    """`None` из `run_query` — запись Remnawave, отдельного пункта «None» быть не должно."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    lookups = await filt.lookups(
        None, VPNConfig, make_run_query([("de",), (None,), ("ghost-node",)])
    )

    values = [value for value, _ in lookups]
    assert None not in values
    assert "None" not in values
    assert lookups == [
        (ALL_VALUE, ALL_LABEL),
        ("de", "de"),
        ("ghost-node", "ghost-node"),
        (NO_NODE_VALUE, NO_NODE_LABEL),
    ]


@pytest.mark.asyncio
async def test_lookups_known_node_not_duplicated_as_unknown(filt, monkeypatch):
    """Нода, уже известная из конфига, не попадает в список повторно сырым ключом."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"de": NodeDisplay(flag="🇩🇪", country="Германия (Франкфурт)")},
    )

    lookups = await filt.lookups(None, VPNConfig, make_run_query([("de",)]))

    assert lookups == [
        (ALL_VALUE, ALL_LABEL),
        ("de", "🇩🇪 Германия (Франкфурт)"),
        (NO_NODE_VALUE, NO_NODE_LABEL),
    ]


def compiled_sql(query):
    return str(query.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.asyncio
async def test_get_filtered_query_no_node_adds_is_null(filt):
    """Значение `NO_NODE_VALUE` компилируется в условие `node_name IS NULL`."""
    query = await filt.get_filtered_query(select(VPNConfig), NO_NODE_VALUE, VPNConfig)

    sql = compiled_sql(query)
    assert "node_name IS NULL" in sql


@pytest.mark.asyncio
async def test_get_filtered_query_node_name_adds_equality(filt):
    """Имя ноды компилируется в сравнение `node_name = '<значение>'`."""
    query = await filt.get_filtered_query(select(VPNConfig), "de", VPNConfig)

    sql = compiled_sql(query)
    assert "node_name = 'de'" in sql


@pytest.mark.asyncio
async def test_get_filtered_query_all_value_returns_query_unchanged(filt):
    """`ALL_VALUE` не добавляет условий — запрос возвращается как есть."""
    query = select(VPNConfig)
    result = await filt.get_filtered_query(query, ALL_VALUE, VPNConfig)

    assert compiled_sql(result) == compiled_sql(query)
    assert "WHERE" not in compiled_sql(result)
