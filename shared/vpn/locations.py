"""Отображение VPN-локации: данные приходят из конфига, здесь только формат.

Раньше здесь лежала карта `node_name → страна`, а флаг той же ноды
дублировался в `api/vpn/locations.py` — добавление одной ноды означало правку
трёх мест, два из которых код (#441). Теперь флаг, страна и короткий префикс
живут рядом с остальными параметрами ноды в `app_config*.toml`, а оба сервиса
читают их через `extract_node_display`:

- `bot/` — через `VPNNode.display` (`bot/core/config.py`);
- `api/` — через `SettingsAPI.vpn_node_display` (`api/core/config.py`), который
  разбирает тот же toml-словарь, что и бот.

Секция `[vpn.legacy_nodes]` описывает ноды, выведенные из эксплуатации: их
секции `[vpn.nodes]` удалены (доступов больше нет), но в БД остались
`VPNConfig` с их `node_name`, и админке по-прежнему нужно показать страну.
"""

from typing import Any

from pydantic import BaseModel

NODES_SECTION = "nodes"
LEGACY_NODES_SECTION = "legacy_nodes"

# `VPNConfig.node_name` конфигов кнопки «RU авто»: ноды у них нет — клиент
# подключается к РФ-входу, а страну выхода выбирает балансировщик панели и
# со временем меняет. Секции в `[vpn.nodes]` для него намеренно нет: там
# описаны серверы, на которые ходит бот, а это режим выдачи.
RU_AUTO_NODE = "ru_auto"

# Как такой конфиг подписан пользователю и в админке. Одной страны у него нет,
# поэтому показывается режим, а не флаг выхода. Текст совпадает с кнопкой меню
# (`MainMenuText.RU_AUTO`): пользователь ищет в списке конфигов ту же подпись,
# по которой нажимал, а админ — то, что назвал пользователь.
RU_AUTO_LOCATION = "🇷🇺 AmneziaRU авто"

# Ключ, под которым панель Remnawave участвует в разрезе расходов по нодам.
# В `[vpn.nodes]` её нет и быть не может: это одна панель на все локации, а не
# сервер, на который ходит бот, и `VPNConfig.node_name` у её подписок пустой
# (см. `VPNBackend.REMNAWAVE` в `bot/vpn/services.py`). Но абоненты панели —
# такая же нагрузка на железо, как конфиги Amnezia, поэтому в разрезе они
# считаются отдельной строкой, а платежи за серверы панели размечаются этим
# именем (`Expense.node_name`). Без него подписчики панели попадали в строку
# «без привязки к ноде» вместе с доменом и рекламой, и цена за абонента там
# получалась из несвязанных чисел.
REMNAWAVE_NODE = "remnawave"

# Подпись строки панели в разрезе расходов.
REMNAWAVE_LOCATION = "🛰 Remnawave (панель)"


class NodeDisplay(BaseModel):
    """Как VPN-нода показывается пользователю.

    Attributes
        flag (str): Флаг страны.
        country (str): Название страны (при необходимости с городом).
        location_prefix (str): Короткий префикс локации для кнопок, где место
            ограничено лимитом Telegram (например, "FR", "SOF") — не ключ ноды
            в `[vpn.nodes]`.

    """

    flag: str = ""
    country: str = ""
    location_prefix: str = ""

    @property
    def name(self) -> str:
        """Название страны, с откатом на префикс локации, если оно не задано."""
        return self.country or self.location_prefix

    @property
    def full(self) -> str:
        """Полный вид "{флаг} {страна} ({префикс})" — для текста сообщений."""
        return f"{self.flag} {self.name} ({self.location_prefix})"

    @property
    def short(self) -> str:
        """Компактный вид "{флаг} {префикс}" — для кнопок."""
        return f"{self.flag} {self.location_prefix}"

    @property
    def country_with_flag(self) -> str:
        """Вид "{флаг} {страна}" — для колонки «Страна» в админке."""
        return f"{self.flag} {self.name}" if self.flag else self.name


def extract_node_display(raw_config: dict[str, Any]) -> dict[str, NodeDisplay]:
    """Собирает карту `node_name → отображение` из сырого toml-словаря.

    Читаются обе секции: `[vpn.nodes]` (живые ноды) и `[vpn.legacy_nodes]`
    (выведенные из эксплуатации — только отображение, без доступов). Живая
    нода приоритетнее: пересечение секций запрещено тестом конфига, но если
    оно всё же появилось, источником истины остаётся действующая нода.

    Args:
        raw_config (dict[str, Any]): Конфиг в том виде, в каком его отдаёт
            `shared.config.app_config.load_toml_config`.

    Returns
        dict[str, NodeDisplay]: Отображение по ключу ноды. Пустое, если секции
            `vpn` в конфиге нет (минимальный конфиг тестов).

    """
    vpn: dict[str, Any] = raw_config.get("vpn") or {}
    result: dict[str, NodeDisplay] = {}
    for section in (LEGACY_NODES_SECTION, NODES_SECTION):
        nodes: dict[str, Any] = vpn.get(section) or {}
        for name, params in nodes.items():
            result[name] = NodeDisplay.model_validate(params)
    return result
