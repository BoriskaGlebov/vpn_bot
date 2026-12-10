"""Фильтры списка VPN-конфигов в админке (#442).

`AllUniqueStringValuesFilter` из sqladmin для `node_name` не подходил: он строит
варианты запросом `SELECT DISTINCT node_name` и отдаёт их парами `(value, value)`,
поэтому `NULL` попадал в список пунктом «None», а фильтрация по нему делала
`node_name = 'None'` — сравнение со строкой, не совпадающее ни с одной записью.
Remnawave-конфиги (`node_name IS NULL`, одна панель на все локации) из-за этого
нельзя было отобрать вообще никак.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.sql.expression import Select
from starlette.requests import Request

from api.core.config import settings_api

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
    конфиги Remnawave, у которых ноды нет по устройству бэкенда.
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
            {value[0] for value in rows if value[0] and value[0] not in display}
        )

        return [
            (ALL_VALUE, ALL_LABEL),
            *((name, display[name].country_with_flag) for name in known),
            *((name, name) for name in unknown),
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
