"""remnawave configs: protocol = real VLESS protocols instead of remnawave_sub

Выданным Remnawave-подпискам в `VPNConfig.protocol` писалось значение
`remnawave_sub` — оно дублировало колонку «Бэкенд» и не отвечало на вопрос
колонки «Протокол»: фактически на серверах панели раскатаны те же
`vless_reality_tcp`/`vless_reality_xhttp`, что были у 3x-ui. Из-за этого
фильтр «Протокол» (contains) по `vless_reality_tcp` не находил
Remnawave-записи, хотя они именно на этом протоколе (#442).

Миграция заменяет значение у существующих записей на реальный набор
протоколов — тот же формат, что у подписки раньше: несколько значений через
запятую (разворачивается в админке `format_protocol`). Новые записи получают
набор из `[remnawave] protocols` при выдаче.

Revision ID: b7c41e9f2a30
Revises: 3641ee604ec6
Create Date: 2026-12-10 13:05:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7c41e9f2a30"
down_revision: Union[str, Sequence[str], None] = "3641ee604ec6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "vpnconfigs"
_OLD_PROTOCOL = "remnawave_sub"
_NEW_PROTOCOL = "vless_reality_tcp,vless_reality_xhttp"


def upgrade() -> None:
    """Заменяет remnawave_sub на реальные протоколы серверов панели."""
    op.get_bind().execute(
        sa.text(
            f"UPDATE {_TABLE} SET protocol = :new "
            f"WHERE backend = 'remnawave' AND protocol = :old"
        ),
        {"new": _NEW_PROTOCOL, "old": _OLD_PROTOCOL},
    )


def downgrade() -> None:
    """Возвращает remnawave_sub записям Remnawave.

    Сравнение идёт по `backend`, а не по значению `protocol`: набор протоколов
    настраиваемый (`[remnawave] protocols`), поэтому у части записей он может
    отличаться от того, что проставил `upgrade`.
    """
    op.get_bind().execute(
        sa.text(f"UPDATE {_TABLE} SET protocol = :old WHERE backend = 'remnawave'"),
        {"old": _OLD_PROTOCOL},
    )
