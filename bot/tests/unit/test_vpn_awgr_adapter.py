import asyncio
import inspect
from datetime import UTC, datetime

import pyotp
import pytest

from bot.app_error.api_error import APIClientConnectionError, APIClientHTTPError
from bot.app_error.schema import ErrorDetail
from bot.core.config import AwgrSettings
from bot.integrations.api_client import APIClient
from bot.vpn.utils.awgr.adapter import AwgRouterAdapter
from bot.vpn.utils.awgr.exceptions import (
    AwgrAuthError,
    AwgrClientNotFoundError,
    AwgrExitNotFoundError,
    AwgrRequestError,
)
from bot.vpn.utils.panel_protocol import PanelAdapter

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


def _not_found_error() -> APIClientHTTPError:
    """Ответ панели на обращение к удалённому клиенту.

    Статус именно 400: ошибки движка панель отдаёт с текстом сообщения, а не
    кодом 404 (`user_errors` в её `app/panel.py`), и `APIClient` кладёт в
    `message` строковое представление тела.
    """
    return _http_error(400, "{'detail': {'$t': 'err.not_found', 'p': {}}}")


def _settings(totp_secret: str = "", base_path: str = "secret") -> AwgrSettings:
    """Секция `[awgr]` для адаптера — настоящая, а не мок: её читает он сам."""
    return AwgrSettings(
        api_url="panel",
        enabled=True,
        password="pw",
        totp_secret=totp_secret,
        base_path=base_path,
    )


def _adapter(mocker, totp_secret: str = "", base_path: str = "secret"):
    """Адаптер поверх замоканного `APIClient` (spec — чтобы мок держал контракт)."""
    api_client = mocker.AsyncMock(spec=APIClient)
    api_client.base_url = "https://panel:443"
    adapter = AwgRouterAdapter(
        api_client, settings=_settings(totp_secret=totp_secret, base_path=base_path)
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
    adapter, api_client = _adapter(mocker, base_path="")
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
async def test_code_locked_is_not_retried(mocker):
    """Вход по коду закрыт панелью — повтор не делается, в тексте причина.

    `err.code_locked` — это не «неверный код», а защита панели от подбора:
    после 10 неудачных кодов за 10 минут вход закрыт ДЛЯ ВСЕХ до конца окна.
    Повтор только продлевал бы окно, а по умолчанию ошибка выглядела бы как
    «неверный пароль» и увела бы диагностику не туда.
    """
    adapter, api_client = _adapter(mocker, totp_secret=TOTP_SECRET)
    api_client.get.side_effect = _http_error(401)
    api_client.post.side_effect = _http_error(
        429, "{'detail': {'$t': 'err.code_locked', 'p': {}}}"
    )
    sleep = mocker.patch("bot.vpn.utils.awgr.adapter.asyncio.sleep")

    with pytest.raises(AwgrAuthError, match="10 минут"):
        await adapter.fetch_state()

    assert api_client.post.await_count == 1
    sleep.assert_not_awaited()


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


# --- жизненный цикл клиента -------------------------------------------------


@pytest.mark.asyncio
async def test_add_new_config_creates_routes_and_dates_client(mocker):
    """Выдача — три запроса: создать клиента, задать выход, проставить срок."""
    adapter, api_client = _adapter(mocker)
    api_client.post.return_value = ({"public_key": "PUBKEY"}, 200)
    api_client.get.return_value = ({}, 200)
    api_client.put.return_value = ({"ok": True}, 200)
    expires = datetime(2027, 1, 1, tzinfo=UTC)

    public_key = await adapter.add_new_config(
        name="tg123-de", exit_id="u1a2b3c", expires_at=expires, note="tg_id=123"
    )

    assert public_key == "PUBKEY"
    api_client.post.assert_awaited_once_with(
        "/secret/api/users", json={"name": "tg123-de"}
    )

    policy_url, policy_body = api_client.put.await_args_list[0]
    assert policy_url[0] == "/secret/api/clients/PUBKEY"
    assert policy_body["json"] == {
        "outbound": "up:u1a2b3c",
        "rules_mode": "custom",
        "rules": [],
        "note": "tg_id=123",
    }

    limits_url, limits_body = api_client.put.await_args_list[1]
    assert limits_url[0] == "/secret/api/limits/PUBKEY"
    assert limits_body["json"]["expires"] == int(expires.timestamp())


@pytest.mark.asyncio
async def test_add_new_config_without_exit_goes_inherit(mocker):
    """Без выхода и без группы клиент идёт «как у всех» — по общим правилам.

    Именно `rules_mode: inherit`, а не пустой список своих правил: только он
    означает «клиент живёт по общим правилам панели», как заведённый в ней
    руками.
    """
    adapter, api_client = _adapter(mocker)
    api_client.post.return_value = ({"public_key": "PUBKEY"}, 200)
    api_client.get.return_value = ({}, 200)
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.add_new_config(name="tg123-ru", exit_id=None)

    policy = api_client.put.await_args_list[0][1]["json"]
    assert policy["outbound"] == "inherit"
    assert policy["rules_mode"] == "inherit"
    assert policy["rules"] == []


# --- локация: страну выбрал пользователь ------------------------------------


@pytest.mark.asyncio
async def test_location_keeps_direct_rules_and_drops_country_rules(mocker):
    """Локация наследует «Напрямую»/«блок», но не правила с чужой страной.

    Пользователь кнопкой выбрал страну, и весь зарубежный трафик обязан идти
    через неё: взявший Польшу не должен получать часть трафика через Болгарию
    только потому, что у администратора есть такое общее правило. А
    «российское остаётся в России» работать обязано и здесь.
    """
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        {
            "routing": {
                "rules": [
                    {"id": "r_ru", "lists": ["ru"], "outbound": "direct"},
                    {
                        "id": "r_zones",
                        "lists": ["l_zones"],
                        "outbound": "direct@198.51.100.7",
                        "dns": ["77.88.8.8"],
                    },
                    {"id": "r_ban", "lists": ["l_bad"], "outbound": "block"},
                    {"id": "r_bg", "lists": ["l_claude"], "outbound": "up:u_sofia"},
                    {
                        "id": "r_bal",
                        "lists": ["l_media"],
                        "outbound": "up:u_poland",
                        "balance": ["u_poland", "u_sofia"],
                    },
                ]
            }
        },
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_outbound("PUBKEY", "u_poland", note="tg_id=123")

    policy = api_client.put.await_args[1]["json"]

    assert policy["rules_mode"] == "custom"
    # Всё, что не попало в правила, уходит на выбранную страну.
    assert policy["outbound"] == "up:u_poland"
    assert [r["lists"] for r in policy["rules"]] == [["ru"], ["l_zones"], ["l_bad"]]


@pytest.mark.asyncio
async def test_location_without_general_rules_still_custom(mocker):
    """Общих правил нет — клиент всё равно `custom`, а не `inherit`.

    Регрессия: `rules_mode` выводился из того, пуст ли список правил, и
    конфиг локации в панели без общих правил молча возвращался к `inherit`.
    Стоило администратору завести правило «эти домены через Болгарию», и
    выбравший Польшу начинал ходить через Болгарию.
    """
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = ({"routing": {"rules": []}}, 200)
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_outbound("PUBKEY", "u_poland")

    policy = api_client.put.await_args[1]["json"]

    assert policy["rules_mode"] == "custom"
    assert policy["rules"] == []


# --- RU авто: группа выходов тарифа -----------------------------------------


@pytest.mark.asyncio
async def test_all_traffic_list_found_by_address_count(mocker):
    """Список «весь интернет» опознаётся по числу адресов, а не по имени."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        {
            "lists": [
                {"id": "l_ru", "addresses": 1024},
                {"id": "l_all", "addresses": 2**32, "name": "как угодно"},
            ]
        },
        200,
    )

    assert await adapter.ensure_all_traffic_list() == "l_all"
    api_client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_all_traffic_list_created_when_missing(mocker):
    """Панель удаляет список без правил — при выдаче он создаётся заново."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = ({"lists": []}, 200)
    api_client.post.return_value = ({"id": "l_new"}, 200)

    assert await adapter.ensure_all_traffic_list() == "l_new"
    api_client.post.assert_awaited_once_with(
        "/secret/api/lists",
        json={
            "kind": "manual",
            "source": "0.0.0.0/0",
            "name": "RU авто — весь трафик",
        },
    )


@pytest.mark.asyncio
async def test_set_balance_group_writes_client_rule(mocker):
    """Группа тарифа пишется личным правилом клиента «весь интернет → выходы»."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        {"lists": [{"id": "l_all", "addresses": 2**32}]},
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_balance_group("PUBKEY", ["u1", "u2"], note="tg_id=123")

    url, body = api_client.put.await_args
    assert url[0] == "/secret/api/clients/PUBKEY"
    assert body["json"] == {
        # Весь трафик разбирает правило, поэтому сам выход — «как у всех».
        "outbound": "inherit",
        "rules_mode": "custom",
        "rules": [
            {
                "lists": ["l_all"],
                "outbound": "up:u1",
                "balance": ["u1", "u2"],
                "balance_fb": "block",
                "comment": "tg_id=123",
            }
        ],
        "note": "tg_id=123",
    }


@pytest.mark.asyncio
async def test_set_balance_group_rejects_empty_group(mocker):
    """Пустая группа — отказ: иначе клиент молча остался бы «как у всех»."""
    adapter, api_client = _adapter(mocker)

    with pytest.raises(AwgrRequestError):
        await adapter.set_balance_group("PUBKEY", [])

    api_client.put.assert_not_awaited()


# --- общие правила панели в политике клиента --------------------------------


def _state_with_general_rules(rules: list[dict]) -> dict:
    """Состояние панели со списком «весь интернет» и общими правилами."""
    return {
        "lists": [{"id": "l_all", "addresses": 2**32}],
        "routing": {"rules": rules},
    }


@pytest.mark.asyncio
async def test_balance_group_keeps_general_rules_above_all_traffic(mocker):
    """Общие правила панели копируются клиенту и стоят ВЫШЕ «всего трафика».

    Свои правила клиента вытесняют общие целиком, поэтому без копии «RU авто»
    терял бы и «российское — напрямую», и точечные правила администратора:
    весь трафик, включая российский, уезжал бы за границу.
    """
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        _state_with_general_rules(
            [
                {"id": "r_ru", "lists": ["ru"], "outbound": "direct"},
                {
                    "id": "r_dom",
                    "lists": ["l_zones"],
                    "outbound": "direct",
                    "dns": ["77.88.8.8"],
                    "comment": "домены РФ",
                },
                {"id": "r_bg", "lists": ["l_claude"], "outbound": "up:u_sofia"},
            ]
        ),
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_balance_group("PUBKEY", ["u1", "u2"], note="tg_id=123")

    rules = api_client.put.await_args[1]["json"]["rules"]

    assert [r["lists"] for r in rules] == [
        ["ru"],
        ["l_zones"],
        ["l_claude"],
        ["l_all"],
    ]
    assert rules[0] == {"lists": ["ru"], "outbound": "direct"}
    assert rules[1]["dns"] == ["77.88.8.8"]
    assert rules[-1]["balance"] == ["u1", "u2"]


@pytest.mark.asyncio
async def test_general_rules_copied_without_limits_and_ids(mocker):
    """Копируется маршрут, но не лимиты правила и не его id.

    `quota`/`rate_*` — это лимиты НА ПРАВИЛО: копия у каждого клиента
    размножила бы их по числу клиентов. Чужой `id` панель всё равно заменит
    своим, а совпадающие id у разных клиентов только путают.
    """
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        _state_with_general_rules(
            [
                {
                    "id": "r_ru",
                    "lists": ["ru"],
                    "outbound": "direct",
                    "quota": 100,
                    "quota_action": "block",
                    "rate_down": 50,
                    "rate_up": 10,
                    "quota_hit": "2026-12",
                }
            ]
        ),
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_balance_group("PUBKEY", ["u1"])

    assert api_client.put.await_args[1]["json"]["rules"][0] == {
        "lists": ["ru"],
        "outbound": "direct",
    }


@pytest.mark.asyncio
async def test_disabled_general_rules_are_skipped(mocker):
    """Выключенное правило не копируется — место в пределе правил не тратится."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        _state_with_general_rules(
            [
                {
                    "id": "r_off",
                    "lists": ["ru"],
                    "outbound": "direct",
                    "enabled": False,
                },
                {"id": "r_on", "lists": ["l_claude"], "outbound": "up:u_sofia"},
            ]
        ),
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_balance_group("PUBKEY", ["u1"])

    rules = api_client.put.await_args[1]["json"]["rules"]

    assert [r["lists"] for r in rules] == [["l_claude"], ["l_all"]]


@pytest.mark.asyncio
async def test_all_traffic_rule_survives_rule_limit(mocker):
    """Правил больше предела панели — лишние общие отсекаются, своё остаётся.

    Без правила «весь трафик» клиент ушёл бы по `outbound = inherit`, то есть
    мимо группы выходов своего тарифа.
    """
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        _state_with_general_rules(
            [
                {"id": f"r{i}", "lists": [f"l{i}"], "outbound": "direct"}
                for i in range(60)
            ]
        ),
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_balance_group("PUBKEY", ["u1"])

    rules = api_client.put.await_args[1]["json"]["rules"]

    assert len(rules) == 50
    assert rules[-1]["balance"] == ["u1"]


@pytest.mark.asyncio
async def test_balance_group_reads_state_once(mocker):
    """Состояние панели читается одним запросом на выдачу, а не двумя.

    `/api/state` собирает статистику по всем клиентам — лишний поход за ним
    на каждую выдачу конфига не бесплатен.
    """
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (_state_with_general_rules([]), 200)
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.set_balance_group("PUBKEY", ["u1"])

    api_client.get.assert_awaited_once_with("/secret/api/state")


@pytest.mark.asyncio
async def test_add_new_config_with_balance_applies_group(mocker):
    """Выдача «RU авто»: вместо фиксированного выхода — правило с группой."""
    adapter, api_client = _adapter(mocker)
    api_client.post.return_value = ({"public_key": "PUBKEY"}, 200)
    api_client.get.return_value = (
        {"lists": [{"id": "l_all", "addresses": 2**32}]},
        200,
    )
    api_client.put.return_value = ({"ok": True}, 200)

    await adapter.add_new_config(name="tg123-ru-auto", balance=["u1", "u2"])

    policy = api_client.put.await_args_list[0][1]["json"]
    assert policy["rules_mode"] == "custom"
    assert policy["rules"][0]["balance"] == ["u1", "u2"]


@pytest.mark.asyncio
async def test_add_new_config_without_public_key_raises(mocker):
    """Панель ответила 200, но без ключа — дальше идти не с чем."""
    adapter, api_client = _adapter(mocker)
    api_client.post.return_value = ({}, 200)

    with pytest.raises(AwgrRequestError):
        await adapter.add_new_config(name="tg123-de", exit_id="u1a2b3c")

    api_client.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_new_config_rolls_back_on_setup_failure(mocker):
    """Выход не назначился — клиент удаляется, иначе остался бы бессрочный доступ."""
    adapter, api_client = _adapter(mocker)
    api_client.post.return_value = ({"public_key": "PUBKEY"}, 200)
    api_client.get.return_value = ({}, 200)
    api_client.put.side_effect = _http_error(500, "panic")
    api_client.delete.return_value = ({"ok": True}, 200)

    with pytest.raises(AwgrRequestError, match="panic"):
        await adapter.add_new_config(name="tg123-de", exit_id="u1a2b3c")

    api_client.delete.assert_awaited_once_with("/secret/api/users/PUBKEY")


@pytest.mark.asyncio
async def test_add_new_config_keeps_original_error_when_rollback_fails(mocker):
    """Сбой уборки не подменяет причину отказа — наверх уходит исходная ошибка."""
    adapter, api_client = _adapter(mocker)
    api_client.post.return_value = ({"public_key": "PUBKEY"}, 200)
    api_client.get.return_value = ({}, 200)
    api_client.put.side_effect = _http_error(500, "panic")
    api_client.delete.side_effect = APIClientConnectionError()

    with pytest.raises(AwgrRequestError, match="panic"):
        await adapter.add_new_config(name="tg123-de", exit_id="u1a2b3c")


@pytest.mark.asyncio
async def test_fetch_config_returns_conf_and_link(mocker):
    """Панель отдаёт и текст .conf, и готовую vpn://-ссылку — собирать нечего."""
    adapter, api_client = _adapter(mocker)
    api_client.get.return_value = (
        {
            "name": "tg123-de",
            "conf": "[Interface]\nAddress = 10.8.1.5/32",
            "filename": "awg-tg123.conf",
            "link": "vpn://abc",
            "warn_host": False,
        },
        200,
    )

    config = await adapter.fetch_config("PUBKEY")

    assert config.conf.startswith("[Interface]")
    assert config.link == "vpn://abc"
    # `identifier` остаётся в адаптере (нужен для ошибки «клиента нет») и в
    # запрос не уходит.
    api_client.get.assert_awaited_once_with("/secret/api/users/PUBKEY/config")


@pytest.mark.asyncio
async def test_fetch_config_of_deleted_client_raises_not_found(mocker):
    """Удалённый клиент: панель отвечает 400 с err.not_found, а не 404."""
    adapter, api_client = _adapter(mocker)
    api_client.get.side_effect = _not_found_error()

    with pytest.raises(AwgrClientNotFoundError):
        await adapter.fetch_config("PUBKEY")


@pytest.mark.asyncio
async def test_set_unlimited_config_clears_expiry(mocker):
    """Бессрочная подписка — срок снимается (expires=null)."""
    adapter, api_client = _adapter(mocker)
    api_client.put.return_value = ({"ok": True}, 200)

    updated = await adapter.set_unlimited_config(["PUBKEY"])

    assert updated == ["PUBKEY"]
    assert api_client.put.await_args.kwargs["json"]["expires"] is None


@pytest.mark.asyncio
async def test_extend_config_skips_clients_gone_from_panel(mocker):
    """Продление не падает из-за клиента, которого на панели уже нет."""
    adapter, api_client = _adapter(mocker)
    api_client.put.side_effect = [_not_found_error(), ({"ok": True}, 200)]

    updated = await adapter.extend_config(
        ["GONE", "ALIVE"], datetime(2027, 1, 1, tzinfo=UTC)
    )

    assert updated == ["ALIVE"]


@pytest.mark.asyncio
async def test_extend_config_raises_on_panel_failure(mocker):
    """Отказ панели при продлении — ошибка, а не «молча продлили не всех»."""
    adapter, api_client = _adapter(mocker)
    api_client.put.side_effect = _http_error(500, "panic")

    with pytest.raises(AwgrRequestError):
        await adapter.extend_config(["PUBKEY"], datetime(2027, 1, 1, tzinfo=UTC))


@pytest.mark.asyncio
async def test_delete_config_returns_true_when_removed(mocker):
    """Клиент был и удалён — отзыв доступа подтверждён."""
    adapter, api_client = _adapter(mocker)
    api_client.delete.return_value = ({"ok": True}, 200)

    assert await adapter.delete_config("PUBKEY") is True


@pytest.mark.asyncio
async def test_delete_config_returns_false_when_already_gone(mocker):
    """Клиента уже не было — доступа тоже нет, запись в БД чистить можно."""
    adapter, api_client = _adapter(mocker)
    api_client.delete.side_effect = _not_found_error()

    assert await adapter.delete_config("PUBKEY") is False


@pytest.mark.asyncio
async def test_delete_config_raises_when_panel_unavailable(mocker):
    """Панель недоступна — удаление НЕ подтверждено, ошибка наверх."""
    adapter, api_client = _adapter(mocker)
    api_client.delete.side_effect = APIClientConnectionError()

    with pytest.raises(AwgrRequestError):
        await adapter.delete_config("PUBKEY")


def test_awgr_adapter_satisfies_panel_protocol():
    """AwgRouterAdapter реализует методы PanelAdapter теми же сигнатурами."""
    panel_methods = {
        name
        for name in dir(PanelAdapter)
        if not name.startswith("_") and inspect.isfunction(getattr(PanelAdapter, name))
    }
    # PanelAdapter — обычный Protocol (не runtime_checkable), isinstance по нему
    # невозможен; сверяем структурно, как в тестах адаптера Remnawave.
    assert panel_methods == {"extend_config", "set_unlimited_config", "delete_config"}

    for name in panel_methods:
        impl = getattr(AwgRouterAdapter, name, None)
        assert impl is not None, f"AwgRouterAdapter не реализует {name}"
        assert inspect.iscoroutinefunction(impl), f"{name} должен быть async"
        proto_params = list(inspect.signature(getattr(PanelAdapter, name)).parameters)
        assert list(inspect.signature(impl).parameters) == proto_params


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


@pytest.mark.asyncio
async def test_used_totp_code_is_retried_with_next_code(mocker):
    """Код TOTP одноразовый: панель отвергла использованный — ждём следующий.

    `totp.check_and_use` на панели запоминает последний использованный
    30-секундный интервал, поэтому два входа подряд (например, перезапуск
    бота при деплое) натыкались бы на «неверный код» при верном секрете.
    """
    adapter, api_client = _adapter(mocker, totp_secret=TOTP_SECRET)
    api_client.get.side_effect = [_http_error(401), ({}, 200)]
    api_client.post.side_effect = [
        _http_error(403, "{'detail': {'$t': 'err.wrong_code', 'p': {}}}"),
        ({"ok": True}, 200),
    ]
    sleep = mocker.patch(
        "bot.vpn.utils.awgr.adapter.asyncio.sleep", new=mocker.AsyncMock()
    )

    await adapter.fetch_state()

    assert api_client.post.await_count == 2
    # Ждём именно до следующего интервала, а не фиксированную паузу.
    assert 0 < sleep.await_args.args[0] <= 31


@pytest.mark.asyncio
async def test_wrong_password_is_not_retried(mocker):
    """Неверный пароль не «дожидается следующего кода» — это не коллизия кода."""
    adapter, api_client = _adapter(mocker, totp_secret=TOTP_SECRET)
    api_client.get.side_effect = _http_error(401)
    api_client.post.side_effect = _http_error(
        403, "{'detail': {'$t': 'err.wrong_password', 'p': {}}}"
    )

    with pytest.raises(AwgrAuthError, match="err.wrong_password"):
        await adapter.fetch_state()

    assert api_client.post.await_count == 1
