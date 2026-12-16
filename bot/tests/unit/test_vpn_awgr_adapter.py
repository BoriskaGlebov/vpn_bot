import asyncio

import pyotp
import pytest

from bot.app_error.api_error import APIClientConnectionError, APIClientHTTPError
from bot.app_error.schema import ErrorDetail
from bot.integrations.api_client import APIClient
from bot.vpn.utils.awgr.adapter import AwgRouterAdapter
from bot.vpn.utils.awgr.exceptions import (
    AwgrAuthError,
    AwgrClientNotFoundError,
    AwgrExitNotFoundError,
    AwgrRequestError,
)

pytestmark = pytest.mark.vpn

# 32 символа base32 = 160 бит: pyotp ругается InsecureSecretWarning на всё,
# что короче 128 бит.
TOTP_SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"


def _http_error(status_code: int, message: str = "boom") -> APIClientHTTPError:
    """Ошибка клиента с нужным статусом — тем, что поднимает `APIClient`."""
    return APIClientHTTPError(
        status_code=status_code,
        error=ErrorDetail(code="http_error", message=message),
    )


def _adapter(mocker, totp_secret: str = "", prefix: str = "/secret"):
    """Адаптер поверх замоканного `APIClient` (spec — чтобы мок держал контракт)."""
    api_client = mocker.AsyncMock(spec=APIClient)
    api_client.base_url = "https://panel:443"
    adapter = AwgRouterAdapter(
        api_client,
        password="pw",
        totp_secret=totp_secret,
        prefix=prefix,
    )
    return adapter, api_client


# --- префикс и успешный запрос --------------------------------------------


@pytest.mark.asyncio
async def test_fetch_state_prepends_panel_prefix(mocker):
    """Запрос идёт по секретному префиксу панели, а не в корень."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = ({"upstreams": []}, 200)

    state = await adapter.fetch_state()

    assert state == {"upstreams": []}
    api_client.get.assert_awaited_once_with("/secret/api/state")


@pytest.mark.asyncio
async def test_empty_prefix_gives_plain_path(mocker):
    """Без `PANEL_BASE_PATH` путь остаётся обычным `/api/...`."""
    adapter, api_client = _adapter(mocker, prefix="")
    api_client.get.return_value = ({}, 200)

    await adapter.fetch_state()

    api_client.get.assert_awaited_once_with("/api/state")


# --- авторизация ------------------------------------------------------------


@pytest.mark.asyncio
async def test_401_triggers_login_and_retry(mocker):
    """Протухшая сессия: 401 → логин → повтор того же запроса."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = [_http_error(401), ({"ok": "state"}, 200)]
    api_client.post.return_value = ({"ok": True}, 200)

    state = await adapter.fetch_state()

    assert state == {"ok": "state"}
    api_client.post.assert_awaited_once_with(
        "/secret/api/login", json={"password": "pw"}
    )
    assert api_client.get.await_count == 2


@pytest.mark.asyncio
async def test_login_sends_totp_code_when_secret_configured(mocker):
    """С заданным секретом бот присылает код — 2FA на панели можно не выключать."""
    adapter, api_client = _adapter(mocker, totp_secret=TOTP_SECRET)
    api_client.get.side_effect = [_http_error(401), ({}, 200)]
    api_client.post.return_value = ({"ok": True}, 200)

    await adapter.fetch_state()

    payload = api_client.post.await_args.kwargs["json"]
    assert payload["password"] == "pw"
    assert payload["code"] == pyotp.TOTP(TOTP_SECRET).now()


@pytest.mark.asyncio
async def test_need_code_without_secret_raises_auth_error(mocker):
    """Панель просит второй фактор, а секрет не задан — это ошибка настройки."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = _http_error(401)
    api_client.post.return_value = ({"ok": False, "need_code": True}, 200)

    with pytest.raises(AwgrAuthError, match="totp_secret"):
        await adapter.fetch_state()


@pytest.mark.asyncio
async def test_wrong_password_raises_auth_error(mocker):
    """Неверный пароль панель отдаёт как 403 — поднимаем ошибку авторизации."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = _http_error(401)
    api_client.post.side_effect = _http_error(403, "err.wrong_password")

    with pytest.raises(AwgrAuthError, match="err.wrong_password"):
        await adapter.fetch_state()


@pytest.mark.asyncio
async def test_second_401_after_login_is_not_retried_again(mocker):
    """Если и после логина 401 — повторять бессмысленно, поднимаем ошибку."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = [_http_error(401), _http_error(401)]
    api_client.post.return_value = ({"ok": True}, 200)

    with pytest.raises(AwgrAuthError):
        await adapter.fetch_state()

    assert api_client.get.await_count == 2
    assert api_client.post.await_count == 1


@pytest.mark.asyncio
async def test_parallel_401_login_once(mocker):
    """Параллельные запросы по одной протухшей сессии логинятся один раз."""
    adapter, api_client = _adapter(mocker)
    calls = {"n": 0}

    async def get(_url, **_kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:  # оба первых запроса попали в протухшую сессию
            raise _http_error(401)
        return {}, 200

    async def login(_url, **_kwargs):
        await asyncio.sleep(0)  # уступаем управление второму запросу
        return {"ok": True}, 200

    api_client.get.side_effect = get
    api_client.post.side_effect = login

    await asyncio.gather(adapter.fetch_state(), adapter.fetch_state())

    assert api_client.post.await_count == 1


# --- выходы панели ----------------------------------------------------------


def _state_with_exits() -> dict:
    """Состояние панели с одним выходом — только поля, которые читает бот."""
    return {
        "upstreams": [
            {
                "id": "u1a2b3c",
                "name": "GERMANY",
                "num": 5,
                "iface": "awgr5",
                "enabled": True,
                "health": {"state": "up"},
                "traffic": {"month": [1, 2]},  # лишнее поле панели игнорируется
            }
        ]
    }


@pytest.mark.parametrize("ref", ["GERMANY", "germany", " GERMANY ", "awgr5", "u1a2b3c"])
@pytest.mark.asyncio
async def test_resolve_exit_accepts_name_iface_and_id(mocker, ref: str):
    """`cascade_exit` можно задать именем, интерфейсом или id — результат один."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (_state_with_exits(), 200)

    assert await adapter.resolve_exit(ref) == "u1a2b3c"


@pytest.mark.asyncio
async def test_resolve_exit_caches_map(mocker):
    """Повторный резолв не дёргает панель — соответствие уже в кэше."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (_state_with_exits(), 200)

    await adapter.resolve_exit("GERMANY")
    await adapter.resolve_exit("awgr5")

    api_client.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_exit_rereads_panel_on_miss(mocker):
    """Выход создали после старта бота — промах кэша перечитывает состояние."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = [({"upstreams": []}, 200), (_state_with_exits(), 200)]

    with pytest.raises(AwgrExitNotFoundError):
        await adapter.resolve_exit("GERMANY")

    assert await adapter.resolve_exit("GERMANY") == "u1a2b3c"


@pytest.mark.asyncio
async def test_resolve_exit_unknown_lists_available(mocker):
    """Опечатка в конфиге: ошибка называет выходы, которые на панели есть."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (_state_with_exits(), 200)

    with pytest.raises(AwgrExitNotFoundError) as exc_info:
        await adapter.resolve_exit("GERMAN")

    assert exc_info.value.available == ["GERMANY"]


@pytest.mark.asyncio
async def test_fetch_exits_on_panel_without_exits(mocker):
    """Панель без выходов — пустой список, а не ошибка."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = ({}, 200)

    assert await adapter.fetch_exits() == []


# --- перевод ошибок панели --------------------------------------------------


@pytest.mark.asyncio
async def test_404_maps_to_client_not_found(mocker):
    """404 по запросу к конкретному клиенту — ошибка с его публичным ключом."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = _http_error(404)

    with pytest.raises(AwgrClientNotFoundError) as exc_info:
        await adapter._request("GET", "/api/users/PUBKEY/config", identifier="PUBKEY")

    assert exc_info.value.public_key == "PUBKEY"


@pytest.mark.asyncio
async def test_404_without_identifier_stays_request_error(mocker):
    """404 на адресе без клиента — не «клиент не найден», а ошибка запроса."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = _http_error(404)

    with pytest.raises(AwgrRequestError):
        await adapter.fetch_state()


@pytest.mark.asyncio
async def test_server_error_maps_to_request_error(mocker):
    """5xx превращается в `AwgrRequestError` с сохранением статуса."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = _http_error(500, "panic")

    with pytest.raises(AwgrRequestError) as exc_info:
        await adapter.fetch_state()

    assert exc_info.value.status_code == 500
    assert "panic" in exc_info.value.reason


@pytest.mark.asyncio
async def test_connection_error_maps_to_request_error(mocker):
    """Недоступная панель — тоже `PanelError`, а не голая ошибка клиента."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = APIClientConnectionError()

    with pytest.raises(AwgrRequestError) as exc_info:
        await adapter.fetch_state()

    assert exc_info.value.status_code == 502
