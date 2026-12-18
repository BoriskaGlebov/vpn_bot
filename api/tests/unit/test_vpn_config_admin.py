"""Отзыв доступа VPN-конфига на ноде при удалении из админки (#290/#382)."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from api.app_error.base_error import BotChannelUnavailableError, VPNRevokeFailedError
from api.core.config import settings_api
from api.users.models import User
from api.vpn.admin import (
    VPNConfigAdmin,
    format_backend,
    format_node_name,
    format_protocol,
)
from api.vpn.locations import REMNAWAVE_LOCATION
from api.vpn.models import VPNConfig, VPNConfigStatus
from shared.enums.vpn_enum import VPNBackend, VPNRevokeStatus
from shared.vpn.locations import NodeDisplay


def make_config(**overrides: object) -> VPNConfig:
    defaults: dict = dict(
        id=1,
        user_id=10,
        file_name="cfg.conf",
        pub_key="pub",
        status=VPNConfigStatus.ACTIVE,
        node_name="fr",
        backend="amnezia",
        protocol="wg_v2",
        config_ids=None,
        created_at=datetime(2026, 1, 1),
    )
    defaults.update(overrides)
    config = VPNConfig(**defaults)
    config.user = User(id=10, telegram_id=999, username="test", has_used_trial=False)
    return config


@pytest.fixture
def admin() -> VPNConfigAdmin:
    return VPNConfigAdmin()


@pytest.mark.asyncio
async def test_on_model_delete_revokes_config_on_node(admin, monkeypatch):
    """OK/NOT_FOUND — исключение не поднимается, SQLAdmin удалит запись."""
    client = AsyncMock()
    client.revoke_config.return_value = VPNRevokeStatus.OK
    monkeypatch.setattr("api.vpn.admin.get_bot_channel_client", lambda: client)

    config = make_config()
    await admin.on_model_delete(config, request=None)

    client.revoke_config.assert_awaited_once()
    tg_id, config_out = client.revoke_config.await_args.args
    assert tg_id == 999
    assert config_out.file_name == "cfg.conf"
    assert config_out.node_name == "fr"


@pytest.mark.parametrize(
    "error",
    [
        BotChannelUnavailableError("бот недоступен"),
        VPNRevokeFailedError("cfg.conf", "нода недоступна"),
    ],
)
@pytest.mark.asyncio
async def test_on_model_delete_propagates_unconfirmed_revoke(admin, monkeypatch, error):
    """Неподтверждённый отзыв не глотается — запись не должна удаляться."""
    client = AsyncMock()
    client.revoke_config.side_effect = error
    monkeypatch.setattr("api.vpn.admin.get_bot_channel_client", lambda: client)

    config = make_config()
    with pytest.raises(type(error)):
        await admin.on_model_delete(config, request=None)


def test_location_property_resolves_from_node_name(monkeypatch):
    """#383: локация — вычисляемое свойство, а не колонка в БД.

    Карта нод подменяется: тест проверяет связку свойства с резолвом, а не
    то, какие ноды лежат в конфиге текущей стадии.
    """
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"fr": NodeDisplay(flag="🇫🇷", country="Франция (Париж)")},
    )

    assert make_config(node_name="fr").location == "🇫🇷 Франция (Париж)"


def test_location_property_unknown_node_is_safe_default():
    assert make_config(node_name="unknown").location == "—"


def test_location_property_remnawave_without_node_returns_all_locations():
    """#442: у Remnawave нет ноды — вместо прочерка «все локации», не заглушка."""
    config = make_config(backend=VPNBackend.REMNAWAVE, node_name=None)
    assert config.location == REMNAWAVE_LOCATION


def test_location_property_cascade_shows_country_of_exit(monkeypatch):
    """У каскадного конфига нода есть — показываем страну её выхода, не «все локации».

    Подписка Remnawave покрывает сразу несколько стран, а каскадный конфиг
    выдан на конкретную локацию (`node_name`), и в админке должна стоять она.
    """
    monkeypatch.setattr(
        settings_api,
        "vpn_node_display",
        {"de": NodeDisplay(flag="🇩🇪", country="Германия (Франкфурт)")},
    )
    config = make_config(backend=VPNBackend.AWGR, node_name="de")

    assert config.location == "🇩🇪 Германия (Франкфурт)"


def test_format_backend_cascade_has_its_own_badge():
    """Каскад отличим от прямой AmneziaWG в списке конфигов."""
    markup = str(format_backend(make_config(backend=VPNBackend.AWGR), "backend"))

    assert "каскад" in markup


def test_format_node_name_missing_value():
    assert format_node_name(make_config(node_name=None), "node_name") == "—"


def test_format_backend_known_value_renders_badge():
    markup = format_backend(make_config(backend="remnawave"), "backend")
    assert "Remnawave" in str(markup)


def test_format_backend_unknown_value_shown_as_is():
    """Бэкенд вне `VPN_BACKEND_LABELS` показывается как есть, а не падает."""
    markup = format_backend(make_config(backend="legacy-backend"), "backend")
    assert "legacy-backend" in str(markup)


def test_format_backend_missing_value():
    markup = format_backend(make_config(backend=None), "backend")
    assert "—" in str(markup)


def test_format_protocol_single_value_uses_human_label():
    assert format_protocol(make_config(protocol="wg_v2"), "protocol") == "WireGuard v2"


def test_format_protocol_multiple_values_are_comma_separated():
    """Подписка панели хранит несколько протоколов через запятую."""
    config = make_config(protocol="vless_reality_tcp,vless_reality_xhttp")
    assert (
        format_protocol(config, "protocol") == "VLESS Reality TCP, VLESS Reality XHTTP"
    )


def test_format_protocol_missing_value():
    assert format_protocol(make_config(protocol=None), "protocol") == "—"
