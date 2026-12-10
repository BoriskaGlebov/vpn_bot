"""Страж актуальности отображения VPN-нод в реальных конфигах (#441).

Проверяет напрямую `app_config.toml` / `app_config.develop.toml`, минуя
`load_toml_config()` — чтение через `tomllib` не зависит от переменной
`STAGE` и не подхватывает личный `app_config.local.toml`, поэтому тест
детерминирован в CI и на любой локальной машине.
"""

import tomllib
from pathlib import Path
from typing import Any

import pytest

from shared.vpn.locations import extract_node_display

BASE_DIR = Path(__file__).resolve().parents[3]
CONFIG_FILES = ["app_config.toml", "app_config.develop.toml"]


def _load_config(file_name: str) -> dict[str, Any]:
    with open(BASE_DIR / file_name, "rb") as config_file:
        return tomllib.load(config_file)


@pytest.mark.parametrize("config_file", CONFIG_FILES)
def test_live_nodes_have_non_empty_display_fields(config_file):
    """Каждая живая нода из `[vpn.nodes]` обязана иметь флаг, страну и префикс."""
    nodes = _load_config(config_file).get("vpn", {}).get("nodes", {})

    for node_name, params in nodes.items():
        assert params.get("flag"), f"{config_file}: [vpn.nodes.{node_name}] без flag"
        assert params.get(
            "country"
        ), f"{config_file}: [vpn.nodes.{node_name}] без country"
        assert params.get(
            "location_prefix"
        ), f"{config_file}: [vpn.nodes.{node_name}] без location_prefix"


@pytest.mark.parametrize("config_file", CONFIG_FILES)
def test_legacy_nodes_have_non_empty_display_fields(config_file):
    """Если `[vpn.legacy_nodes]` заполняют — поля отображения обязательны.

    Секция опциональна и сейчас пуста в обоих конфигах: ноды выводятся вместе
    с удалением их конфигов, поэтому `node_name` вне `[vpn.nodes]` в БД не
    остаётся. Проверка условная — она держит формат на случай, когда секция
    всё-таки понадобится.
    """
    legacy_nodes = _load_config(config_file).get("vpn", {}).get("legacy_nodes", {})

    for node_name, params in legacy_nodes.items():
        assert params.get(
            "flag"
        ), f"{config_file}: [vpn.legacy_nodes.{node_name}] без flag"
        assert params.get(
            "country"
        ), f"{config_file}: [vpn.legacy_nodes.{node_name}] без country"
        assert params.get(
            "location_prefix"
        ), f"{config_file}: [vpn.legacy_nodes.{node_name}] без location_prefix"


@pytest.mark.parametrize("config_file", CONFIG_FILES)
def test_live_and_legacy_node_keys_do_not_overlap(config_file):
    """Пересечение ключей `[vpn.nodes]` и `[vpn.legacy_nodes]` задаёт страну дважды."""
    vpn = _load_config(config_file).get("vpn", {})
    live_keys = set(vpn.get("nodes", {}))
    legacy_keys = set(vpn.get("legacy_nodes", {}))

    assert not (live_keys & legacy_keys)


@pytest.mark.parametrize("config_file", CONFIG_FILES)
def test_extract_node_display_covers_every_configured_node(config_file):
    """`extract_node_display` должна вернуть непустое отображение для каждого ключа."""
    raw_config = _load_config(config_file)
    vpn = raw_config.get("vpn", {})
    expected_keys = set(vpn.get("nodes", {})) | set(vpn.get("legacy_nodes", {}))

    display = extract_node_display(raw_config)

    assert set(display) == expected_keys
    for node_name in expected_keys:
        assert display[node_name].country_with_flag
