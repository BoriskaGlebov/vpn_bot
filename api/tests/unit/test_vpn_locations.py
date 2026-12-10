"""Резолв страны VPN-ноды по имени (#383, #441)."""

from api.core.config import settings_api
from api.vpn.locations import UNKNOWN_NODE_COUNTRY, resolve_country
from shared.vpn.locations import NodeDisplay


def test_resolve_country_known_node_includes_flag(monkeypatch):
    """Известная нода резолвится в "флаг страна" из `settings_api.vpn_node_display`."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"fr": NodeDisplay(flag="🇫🇷", country="Франция (Париж)", location_prefix="FR")},
    )

    assert resolve_country("fr") == "🇫🇷 Франция (Париж)"


def test_resolve_country_unknown_node_returns_safe_default(monkeypatch):
    """Нода, отсутствующая в карте отображения, не ломает вызов, а даёт заглушку."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    assert resolve_country("unknown-node") == UNKNOWN_NODE_COUNTRY


def test_resolve_country_none_returns_safe_default(monkeypatch):
    """`None` — тоже безопасный случай, а не ошибка."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"fr": NodeDisplay(flag="🇫🇷", country="Франция (Париж)", location_prefix="FR")},
    )

    assert resolve_country(None) == UNKNOWN_NODE_COUNTRY


def test_resolve_country_empty_display_returns_safe_default(monkeypatch):
    """Нода есть в карте, но без заполненных полей — тоже заглушка, а не "" или " "."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {"empty": NodeDisplay()})

    assert resolve_country("empty") == UNKNOWN_NODE_COUNTRY
