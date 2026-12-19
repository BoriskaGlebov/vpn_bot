"""Резолв локации VPN-конфига для отображения в админке (#383).

Флаг и название страны берутся из настроек (`settings_api.vpn_node_display`),
то есть из секций `[vpn.nodes]` / `[vpn.legacy_nodes]` того же
`app_config*.toml`, который читает бот. Раньше карта флагов была продублирована
здесь руками — добавление ноды требовало правок в трёх местах и молча
расходилось с тем, что видит пользователь в боте (#441).
"""

from api.core.config import settings_api
from shared.enums.vpn_enum import VPNBackend
from shared.vpn.locations import RU_AUTO_LOCATION, RU_AUTO_NODE

UNKNOWN_NODE_COUNTRY = "—"
REMNAWAVE_LOCATION = "🌐 Все локации"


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


def resolve_location(backend: str | None, node_name: str | None) -> str:
    """Определяет локацию конфига для колонки «Локация» в админке.

    У Remnawave ноды нет по устройству бэкенда: подписка покрывает сразу все
    squad'ы своего тира, то есть несколько стран. Одну страну туда подставить
    нельзя — тир на самой записи не хранится, а восстанавливать его по
    текущей подписке пользователя значило бы врать в исторических записях.
    Поэтому для Remnawave показывается `REMNAWAVE_LOCATION`, а не прочерк,
    который выглядел как недозаполненные данные (#442).

    У каскадного «RU авто» (`node_name == RU_AUTO_NODE`) ноды нет по той же
    причине: клиент подключается к РФ-входу, а страну выхода выбирает
    балансировщик панели и со временем меняет. Каскадные конфиги кнопок
    локаций сюда не попадают — у них `node_name` обычный.

    Args:
        backend (str | None): Бэкенд конфига (значения `VPNBackend`).
        node_name (str | None): Имя ноды конфига.

    Returns
        str: "🌐 Все локации" для Remnawave, режим для «RU авто», иначе
            страна ноды либо `UNKNOWN_NODE_COUNTRY`.

    """
    if backend == VPNBackend.REMNAWAVE:
        return REMNAWAVE_LOCATION
    if node_name == RU_AUTO_NODE:
        return RU_AUTO_LOCATION
    return resolve_country(node_name)
