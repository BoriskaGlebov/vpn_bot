"""Фильтры списка VPN-конфигов в админке: нода и протокол (#442)."""

import pytest
from sqlalchemy import Column, Integer, String, create_engine, select
from sqlalchemy.orm import Session, declarative_base

from api.core.config import settings_api
from api.vpn.filters import (
    ALL_LABEL,
    ALL_VALUE,
    NO_NODE_LABEL,
    NO_NODE_VALUE,
    NodeNameFilter,
    ProtocolFilter,
)
from api.vpn.models import VPNConfig
from shared.enums.vpn_enum import VPNProtocol
from shared.vpn.locations import RU_AUTO_LOCATION, RU_AUTO_NODE, NodeDisplay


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
        (RU_AUTO_NODE, RU_AUTO_LOCATION),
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
        (RU_AUTO_NODE, RU_AUTO_LOCATION),
        (NO_NODE_VALUE, NO_NODE_LABEL),
    ]


@pytest.mark.asyncio
async def test_lookups_ru_auto_is_a_labeled_choice_without_raw_duplicate(
    filt, monkeypatch
):
    """«RU авто» — отдельный пункт с подписью режима, сырого `ru_auto` в списке нет."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    lookups = await filt.lookups(None, VPNConfig, make_run_query([(RU_AUTO_NODE,)]))

    assert lookups == [
        (ALL_VALUE, ALL_LABEL),
        (RU_AUTO_NODE, RU_AUTO_LOCATION),
        (NO_NODE_VALUE, NO_NODE_LABEL),
    ]


@pytest.mark.asyncio
async def test_get_filtered_query_ru_auto_filters_by_service_key(filt):
    """Выбор «RU авто» отбирает по служебному ключу, а не по подписи режима."""
    query = await filt.get_filtered_query(select(VPNConfig), RU_AUTO_NODE, VPNConfig)

    assert f"node_name = '{RU_AUTO_NODE}'" in compiled_sql(query)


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


@pytest.fixture
def protocol_filt() -> ProtocolFilter:
    return ProtocolFilter()


@pytest.mark.asyncio
async def test_protocol_lookups_cover_all_known_protocols(protocol_filt):
    """Список протоколов строится из `VPNProtocol`, без запроса в БД."""
    lookups = await protocol_filt.lookups(None, VPNConfig, None)

    assert lookups[0] == (ALL_VALUE, ALL_LABEL)
    assert [value for value, _ in lookups[1:]] == [p.value for p in VPNProtocol]


@pytest.mark.asyncio
async def test_protocol_lookups_use_human_labels(protocol_filt):
    """Подписи берутся из `VPN_PROTOCOL_LABELS`, а не из сырых значений enum."""
    lookups = dict(await protocol_filt.lookups(None, VPNConfig, None))

    assert lookups["vless_reality_tcp"] == "VLESS Reality TCP"
    assert lookups["wg_v3"] == "WireGuard v3"


@pytest.mark.asyncio
async def test_protocol_filter_matches_token_inside_set(protocol_filt):
    """Протокол ищется как токен набора — запятые в условии обязательны."""
    query = await protocol_filt.get_filtered_query(
        select(VPNConfig), "vless_reality_tcp", VPNConfig
    )

    assert "',vless_reality_tcp,'" in compiled_sql(query)


@pytest.mark.asyncio
async def test_protocol_filter_all_value_returns_query_unchanged(protocol_filt):
    """`ALL_VALUE` не добавляет условий."""
    query = select(VPNConfig)
    result = await protocol_filt.get_filtered_query(query, ALL_VALUE, VPNConfig)

    assert compiled_sql(result) == compiled_sql(query)


@pytest.mark.asyncio
async def test_protocol_filter_selects_only_exact_tokens(protocol_filt):
    """Набор через запятую отбирается, а протокол с тем же префиксом — нет.

    Наивный `contains("vless_reality_tcp")` без запятых совпал бы и с
    "vless_reality_tcp_v9" — проверка идёт на реальных строках, а не на SQL.
    """
    base = declarative_base()

    class Cfg(base):
        __tablename__ = "cfg_protocol_filter"

        id = Column(Integer, primary_key=True)
        protocol = Column(String)

    engine = create_engine("sqlite://")
    base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Cfg(id=1, protocol="vless_reality_tcp,vless_reality_xhttp"),
                Cfg(id=2, protocol="wg_v3"),
                Cfg(id=3, protocol="vless_reality_xhttp"),
                Cfg(id=4, protocol=None),
                Cfg(id=5, protocol="vless_reality_tcp_v9"),
            ]
        )
        session.commit()

        query = await protocol_filt.get_filtered_query(
            select(Cfg.id), "vless_reality_tcp", Cfg
        )
        assert sorted(row[0] for row in session.execute(query)) == [1]

        query = await protocol_filt.get_filtered_query(
            select(Cfg.id), "vless_reality_xhttp", Cfg
        )
        assert sorted(row[0] for row in session.execute(query)) == [1, 3]
