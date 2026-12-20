"""Фильтры списка VPN-конфигов в админке (#442).

Готовые фильтры sqladmin для этих двух колонок не подошли:

- `AllUniqueStringValuesFilter` для `node_name` строит варианты запросом
  `SELECT DISTINCT node_name` и отдаёт их парами `(value, value)`, поэтому
  `NULL` попадал в список пунктом «None», а фильтрация по нему делала
  `node_name = 'None'` — сравнение со строкой, не совпадающее ни с одной
  записью. Remnawave-конфиги (`node_name IS NULL`, одна панель на все
  локации) из-за этого нельзя было отобрать вообще никак;
- `OperationColumnFilter` для `protocol` заставлял печатать значение руками.
  Выпадающего списка там не было с обоснованием «подписка хранит несколько
  значений через запятую» — но запятая мешает только сравнению на равенство,
  а не списку: достаточно искать по токену внутри набора.
"""

from typing import Any

from sqlalchemy import literal, select
from sqlalchemy.sql.expression import Select
from starlette.requests import Request

from api.admin.badges import VPN_PROTOCOL_LABELS
from api.core.config import settings_api
from shared.enums.vpn_enum import VPNProtocol
from shared.vpn.locations import RU_AUTO_LOCATION, RU_AUTO_NODE

NO_NODE_VALUE = "__no_node__"
NO_NODE_LABEL = "🌐 Без ноды (подписка Remnawave)"
ALL_VALUE = ""
ALL_LABEL = "Все"


class NodeNameFilter:
    """Фильтр конфигов по ноде с явным пунктом «без ноды».

    Варианты собираются из двух источников:
        - `settings_api.vpn_node_display` — подписи с флагом и страной вместо
          сырых ключей (`de` → «🇩🇪 Германия (Франкфурт)»), порядок
          предсказуемый, а не «как вернул DISTINCT»;
        - `SELECT DISTINCT node_name` — чтобы нода, которая встречается в БД,
          но отсутствует в конфиге стадии, всё равно осталась фильтруемой
          (такую показываем сырым ключом).

    Отдельный пункт `NO_NODE_VALUE` фильтрует по `node_name IS NULL` — это
    конфиги Remnawave, у которых ноды нет по устройству бэкенда. Рядом с ним
    идёт «RU авто»: у него `node_name` заполнен служебным ключом
    `RU_AUTO_NODE`, которого нет в `[vpn.nodes]`, поэтому без явного пункта он
    попадал в список сырым `ru_auto` — подпись берётся из `RU_AUTO_LOCATION`,
    как и в колонках списка.
    """

    title = "Нода"
    parameter_name = "node_name"
    has_operator = False

    async def lookups(
        self,
        request: Request,
        model: Any,
        run_query: Any,
    ) -> list[tuple[str, str]]:
        """Возвращает варианты фильтра: ноды с подписями + «без ноды»."""
        display = settings_api.vpn_node_display
        known = sorted(display, key=lambda name: display[name].name)

        rows = await run_query(select(model.node_name).distinct())
        unknown = sorted(
            {
                value[0]
                for value in rows
                if value[0] and value[0] not in display and value[0] != RU_AUTO_NODE
            }
        )

        return [
            (ALL_VALUE, ALL_LABEL),
            *((name, display[name].country_with_flag) for name in known),
            *((name, name) for name in unknown),
            (RU_AUTO_NODE, RU_AUTO_LOCATION),
            (NO_NODE_VALUE, NO_NODE_LABEL),
        ]

    async def get_filtered_query(
        self, query: Select[Any], value: Any, model: Any
    ) -> Select[Any]:
        """Фильтрует по выбранной ноде либо по её отсутствию."""
        if value == ALL_VALUE:
            return query
        if value == NO_NODE_VALUE:
            return query.where(model.node_name.is_(None))
        return query.where(model.node_name == value)


class ProtocolFilter:
    """Фильтр конфигов по протоколу — выпадающий список вместо ручного ввода.

    Варианты берутся из `VPNProtocol` с подписями из `VPN_PROTOCOL_LABELS`:
    набор протоколов фиксирован в коде (в отличие от нод, которые приходят из
    конфига), поэтому запрос в БД за вариантами не нужен.

    `VPNConfig.protocol` хранит НАБОР значений через запятую (у подписки
    панели — несколько протоколов сразу), поэтому сравнение идёт по токену:
    `",{набор}," LIKE "%,{значение},%"`. Подстрочный `contains` без запятых
    совпал бы и с протоколом, чьё имя начинается с искомого, — а равенство не
    нашло бы ни одной записи подписки.
    """

    title = "Протокол"
    parameter_name = "protocol"
    has_operator = False

    async def lookups(
        self,
        request: Request,
        model: Any,
        run_query: Any,
    ) -> list[tuple[str, str]]:
        """Возвращает варианты фильтра: все известные протоколы с подписями."""
        return [
            (ALL_VALUE, ALL_LABEL),
            *(
                (
                    protocol.value,
                    VPN_PROTOCOL_LABELS.get(protocol.value, protocol.value),
                )
                for protocol in VPNProtocol
            ),
        ]

    async def get_filtered_query(
        self, query: Select[Any], value: Any, model: Any
    ) -> Select[Any]:
        """Отбирает конфиги, в наборе протоколов которых есть выбранный."""
        if value == ALL_VALUE:
            return query
        tokens = literal(",") + model.protocol + literal(",")
        return query.where(tokens.contains(f",{value},"))
