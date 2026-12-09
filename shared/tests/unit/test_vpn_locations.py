"""Отображение VPN-локации: формат `NodeDisplay` и сборка из конфига (#441)."""

from shared.vpn.locations import NodeDisplay, extract_node_display


def test_full_combines_flag_country_and_prefix():
    """`full` склеивает флаг, страну и префикс в формате "флаг страна (префикс)"."""
    display = NodeDisplay(flag="🇫🇷", country="Франция (Париж)", location_prefix="FR")
    assert display.full == "🇫🇷 Франция (Париж) (FR)"


def test_short_combines_flag_and_prefix():
    """`short` — компактный вид для кнопок, без названия страны."""
    display = NodeDisplay(flag="🇫🇷", country="Франция (Париж)", location_prefix="FR")
    assert display.short == "🇫🇷 FR"


def test_country_with_flag_combines_flag_and_country():
    """`country_with_flag` — вид для колонки «Страна» в админке, без префикса."""
    display = NodeDisplay(flag="🇫🇷", country="Франция (Париж)", location_prefix="FR")
    assert display.country_with_flag == "🇫🇷 Франция (Париж)"


def test_name_falls_back_to_location_prefix_when_country_empty():
    """Без заполненной `country` имя берётся из `location_prefix`."""
    display = NodeDisplay(flag="🇸🇪", country="", location_prefix="STO")
    assert display.name == "STO"


def test_full_uses_location_prefix_fallback_when_country_empty():
    """Откат на `location_prefix` в `name` должен отражаться и в `full`."""
    display = NodeDisplay(flag="🇸🇪", country="", location_prefix="STO")
    assert display.full == "🇸🇪 STO (STO)"


def test_country_with_flag_uses_location_prefix_fallback_when_country_empty():
    """Откат на `location_prefix` в `name` должен отражаться и в `country_with_flag`."""
    display = NodeDisplay(flag="🇸🇪", country="", location_prefix="STO")
    assert display.country_with_flag == "🇸🇪 STO"


def test_country_with_flag_without_flag_has_no_leading_space():
    """Пустой `flag` не должен оставлять лишний пробел перед названием страны."""
    display = NodeDisplay(flag="", country="Франция (Париж)", location_prefix="FR")
    assert display.country_with_flag == "Франция (Париж)"


def test_extract_node_display_reads_both_sections():
    """`extract_node_display` собирает карту из `vpn.nodes` и `vpn.legacy_nodes`."""
    raw_config = {
        "vpn": {
            "nodes": {
                "fr": {
                    "flag": "🇫🇷",
                    "country": "Франция (Париж)",
                    "location_prefix": "FR",
                },
            },
            "legacy_nodes": {
                "dk": {
                    "flag": "🇩🇰",
                    "country": "Дания (Копенгаген)",
                    "location_prefix": "DK",
                },
            },
        }
    }

    result = extract_node_display(raw_config)

    assert set(result) == {"fr", "dk"}
    assert result["fr"].full == "🇫🇷 Франция (Париж) (FR)"
    assert result["dk"].full == "🇩🇰 Дания (Копенгаген) (DK)"


def test_extract_node_display_live_node_wins_over_legacy():
    """При пересечении ключей секций приоритет у действующей ноды из `vpn.nodes`."""
    raw_config = {
        "vpn": {
            "nodes": {
                "fr": {
                    "flag": "🇫🇷",
                    "country": "Франция (Лион)",
                    "location_prefix": "FR",
                },
            },
            "legacy_nodes": {
                "fr": {
                    "flag": "🏳",
                    "country": "Франция (Париж)",
                    "location_prefix": "FR-OLD",
                },
            },
        }
    }

    result = extract_node_display(raw_config)

    assert result["fr"].country == "Франция (Лион)"


def test_extract_node_display_ignores_unrelated_node_keys():
    """Служебные поля ноды (`host`, `username`, `xray` и т.п.) не ломают сборку."""
    raw_config = {
        "vpn": {
            "nodes": {
                "fr": {
                    "flag": "🇫🇷",
                    "country": "Франция (Париж)",
                    "location_prefix": "FR",
                    "host": "vps02-awg.example.com",
                    "username": "boris02",
                    "xray": {"host": "vps02-sub.example.com"},
                },
            },
        }
    }

    result = extract_node_display(raw_config)

    assert result["fr"].full == "🇫🇷 Франция (Париж) (FR)"


def test_extract_node_display_empty_config_returns_empty_dict():
    """Пустой словарь конфига не должен приводить к ошибке, только к пустой карте."""
    assert extract_node_display({}) == {}


def test_extract_node_display_missing_vpn_section_returns_empty_dict():
    """Отсутствие секции `vpn` в конфиге (минимальный конфиг тестов) даёт `{}`."""
    assert extract_node_display({"db": {}}) == {}
