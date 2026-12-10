"""Миграция b7c41e9f2a30: протокол Remnawave-записей (#442).

Прогон идёт на одноразовой SQLite с минимальной таблицей `vpnconfigs` —
миграция написана на сыром SQL, одинаково валидном для обоих движков, а
проверять её на рабочей БД нельзя: `downgrade` трогает все записи
`backend='remnawave'`.
"""

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "b7c41e9f2a30_remnawave_protocol_real_values.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("_mig_b7c41e9f2a30", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE vpnconfigs ("
                "id INTEGER PRIMARY KEY, backend TEXT, protocol TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO vpnconfigs (id, backend, protocol) VALUES "
                "(1, 'remnawave', 'remnawave_sub'),"
                "(2, 'remnawave', 'remnawave_sub'),"
                "(3, 'amnezia', 'wg_v3'),"
                "(4, NULL, NULL)"
            )
        )
        yield conn


def _protocols(conn):
    return dict(conn.execute(text("SELECT id, protocol FROM vpnconfigs")).all())


def _run(conn, direction: str):
    migration = _load_migration()
    with Operations.context(MigrationContext.configure(conn)):
        getattr(migration, direction)()


def test_upgrade_replaces_remnawave_sub_with_real_protocols(connection):
    """Remnawave-записи получают набор VLESS-протоколов вместо remnawave_sub."""
    _run(connection, "upgrade")

    protocols = _protocols(connection)
    assert protocols[1] == "vless_reality_tcp,vless_reality_xhttp"
    assert protocols[2] == "vless_reality_tcp,vless_reality_xhttp"


def test_upgrade_does_not_touch_other_backends(connection):
    """Amnezia-конфиги и записи без бэкенда миграция не трогает."""
    _run(connection, "upgrade")

    protocols = _protocols(connection)
    assert protocols[3] == "wg_v3"
    assert protocols[4] is None


def test_downgrade_returns_remnawave_sub(connection):
    """Откат возвращает remnawave_sub всем Remnawave-записям."""
    _run(connection, "upgrade")
    _run(connection, "downgrade")

    protocols = _protocols(connection)
    assert protocols[1] == "remnawave_sub"
    assert protocols[2] == "remnawave_sub"
    assert protocols[3] == "wg_v3"


def test_upgrade_is_idempotent(connection):
    """Повторный прогон upgrade не ломает уже обновлённые записи."""
    _run(connection, "upgrade")
    _run(connection, "upgrade")

    assert _protocols(connection)[1] == "vless_reality_tcp,vless_reality_xhttp"
