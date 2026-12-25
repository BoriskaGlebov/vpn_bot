"""Тесты api/core/config.py — секреты без значений по умолчанию (#247)."""

import pytest
from pydantic import ValidationError

from api.core.config import SettingsAPI

_VALID_DB = {"user": "u", "password": "p", "database": "d"}


def test_missing_session_secret_fails_fast(monkeypatch):
    """Без SESSION_SECRET приложение не должно подниматься с дефолтом."""
    monkeypatch.delenv("SESSION_SECRET", raising=False)

    with pytest.raises(ValidationError, match="session_secret"):
        SettingsAPI(
            _env_file=None,
            db=_VALID_DB,
            internal_api_secret="x",
        )


def test_missing_internal_api_secret_fails_fast(monkeypatch):
    """Без INTERNAL_API_SECRET приложение не должно подниматься с дефолтом."""
    monkeypatch.delenv("INTERNAL_API_SECRET", raising=False)

    with pytest.raises(ValidationError, match="internal_api_secret"):
        SettingsAPI(
            _env_file=None,
            db=_VALID_DB,
            session_secret="x",
        )


def test_settings_api_loads_with_explicit_secrets():
    """С обоими секретами, переданными явно, настройки собираются без ошибок."""
    settings = SettingsAPI(
        _env_file=None,
        db=_VALID_DB,
        session_secret="explicit-session-secret",
        internal_api_secret="explicit-internal-secret",
    )

    assert settings.session_secret.get_secret_value() == "explicit-session-secret"
    assert settings.internal_api_secret.get_secret_value() == "explicit-internal-secret"


def test_cascade_entry_node_extracted_from_awgr_section():
    """`[awgr] entry_node` доезжает до настроек api до отбрасывания extra-ключей.

    Разрез расходов по нодам (#472) относит конфиги «RU авто» этой ноде:
    без значения каскадные абоненты повисли бы отдельной строкой, а вход
    каскада попал бы в простаивающие серверы.
    """
    settings = SettingsAPI(
        _env_file=None,
        db=_VALID_DB,
        session_secret="x",
        internal_api_secret="y",
        awgr={"entry_node": "ru", "enabled": True},
    )

    assert settings.cascade_entry_node == "ru"


def test_cascade_entry_node_absent_without_awgr_section():
    """Без секции `[awgr]` значение остаётся None, а настройки собираются."""
    settings = SettingsAPI(
        _env_file=None,
        db=_VALID_DB,
        session_secret="x",
        internal_api_secret="y",
    )

    assert settings.cascade_entry_node is None
