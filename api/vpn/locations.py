"""Резолв страны VPN-ноды для отображения в админке (#383).

Флаг и название страны берутся из настроек (`settings_api.vpn_node_display`),
то есть из секций `[vpn.nodes]` / `[vpn.legacy_nodes]` того же
`app_config*.toml`, который читает бот. Раньше карта флагов была продублирована
здесь руками — добавление ноды требовало правок в трёх местах и молча
расходилось с тем, что видит пользователь в боте (#441).
"""

from api.core.config import settings_api

UNKNOWN_NODE_COUNTRY = "—"


def resolve_country(node_name: str | None) -> str:
    """Определяет страну ноды (с флагом) по её имени для отображения в админке.

    Args:
        node_name (str | None): Имя ноды (ключ `[vpn.nodes]` либо
            `[vpn.legacy_nodes]`, например "de", "fr", "sof") либо None.

    Returns
        str: "{флаг} {страна}", либо `UNKNOWN_NODE_COUNTRY` для неизвестной
            или отсутствующей ноды, а также для ноды без заполненного
            отображения.

    """
    display = settings_api.vpn_node_display.get(node_name) if node_name else None
    if display is None:
        return UNKNOWN_NODE_COUNTRY
    return display.country_with_flag or UNKNOWN_NODE_COUNTRY
