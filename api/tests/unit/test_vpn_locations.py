"""Резолв страны VPN-ноды по имени (#383, #441) и локации конфига (#442)."""

from api.core.config import settings_api
from api.vpn.locations import (
    REMNAWAVE_LOCATION,
    UNKNOWN_NODE_COUNTRY,
    resolve_country,
    resolve_location,
)
from shared.enums.vpn_enum import VPNBackend
from shared.vpn.locations import RU_AUTO_LOCATION, RU_AUTO_NODE, NodeDisplay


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


def test_resolve_location_remnawave_ignores_node_name(monkeypatch):
    """Remnawave-подписка покрывает все локации тира, нода на записи не хранится."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    assert resolve_location(VPNBackend.REMNAWAVE, None) == REMNAWAVE_LOCATION


def test_resolve_location_remnawave_ignores_node_name_even_if_set(monkeypatch):
    """Даже если `node_name` почему-то заполнен, Remnawave всё равно «все локации»."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"fr": NodeDisplay(flag="🇫🇷", country="Франция (Париж)")},
    )

    assert resolve_location(VPNBackend.REMNAWAVE, "fr") == REMNAWAVE_LOCATION


def test_resolve_location_amnezia_known_node_returns_country_with_flag(monkeypatch):
    """Amnezia-конфиг с известной нодой — страна с флагом, как и `resolve_country`."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"fr": NodeDisplay(flag="🇫🇷", country="Франция (Париж)")},
    )

    assert resolve_location(VPNBackend.AMNEZIA, "fr") == "🇫🇷 Франция (Париж)"


def test_resolve_location_ru_auto_shows_mode(monkeypatch):
    """У «RU авто» ноды нет: страну выбирает балансировщик панели — показываем режим."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    assert resolve_location(VPNBackend.AWGR, RU_AUTO_NODE) == RU_AUTO_LOCATION


def test_resolve_location_cascade_node_returns_country(monkeypatch):
    """Каскадный конфиг кнопки локации — обычная страна ноды, а не режим."""
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"de": NodeDisplay(flag="🇩🇪", country="Германия (Франкфурт)")},
    )

    assert resolve_location(VPNBackend.AWGR, "de") == "🇩🇪 Германия (Франкфурт)"


def test_resolve_location_unknown_backend_and_node_returns_safe_default(monkeypatch):
    """Бэкенд не Remnawave и нода неизвестна — безопасная заглушка, а не исключение."""
    monkeypatch.setattr(settings_api, "vpn_node_display", {})

    assert resolve_location(None, "unknown-node") == UNKNOWN_NODE_COUNTRY
