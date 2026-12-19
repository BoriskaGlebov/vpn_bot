import pytest

from bot.vpn.utils.awgr.exceptions import AwgrExitNotFoundError, AwgrRequestError
from bot.vpn.utils.awgr.exits import check_cascade_exits, check_client_host

pytestmark = pytest.mark.vpn


@pytest.mark.asyncio
async def test_all_refs_resolved(mocker):
    """Все `cascade_exit` разрешились — в результате их id и пустые ошибки."""
    adapter = mocker.AsyncMock()
    adapter.resolve_exit.side_effect = ["u1", "u2"]

    checks = await check_cascade_exits(
        adapter, {"нода de": "GERMANY", "тариф premium → SOFIA": "SOFIA"}
    )

    assert [(c.source, c.exit_id, c.ok) for c in checks] == [
        ("нода de", "u1", True),
        ("тариф premium → SOFIA", "u2", True),
    ]


@pytest.mark.asyncio
async def test_unknown_exit_is_reported_not_raised(mocker):
    """Опечатка в конфиге не роняет старт бота — отдаётся записью с ошибкой."""
    adapter = mocker.AsyncMock()
    adapter.resolve_exit.side_effect = AwgrExitNotFoundError(
        ref="GERMAN", available=["GERMANY"]
    )

    (check,) = await check_cascade_exits(adapter, {"de": "GERMAN"})

    assert not check.ok
    assert "GERMANY" in check.error


@pytest.mark.asyncio
async def test_panel_unavailable_is_reported_not_raised(mocker):
    """Панель недоступна — тоже не исключение: остальные сценарии бота живы."""
    adapter = mocker.AsyncMock()
    adapter.resolve_exit.side_effect = AwgrRequestError(action="GET /api/state")

    (check,) = await check_cascade_exits(adapter, {"de": "GERMANY"})

    assert not check.ok


@pytest.mark.asyncio
async def test_bad_ref_does_not_stop_the_rest(mocker):
    """Одна битая ссылка не отменяет сверку остальных нод."""
    adapter = mocker.AsyncMock()
    adapter.resolve_exit.side_effect = [
        AwgrExitNotFoundError(ref="GERMAN", available=["SOFIA"]),
        "u2",
    ]

    checks = await check_cascade_exits(adapter, {"de": "GERMAN", "sof": "SOFIA"})

    assert [c.ok for c in checks] == [False, True]


@pytest.mark.asyncio
async def test_no_refs_means_no_panel_calls(mocker):
    """Каскад нигде не настроен — панель не дёргается вовсе."""
    adapter = mocker.AsyncMock()

    assert await check_cascade_exits(adapter, {}) == []
    adapter.resolve_exit.assert_not_awaited()


# --- сверка адреса для клиентов --------------------------------------------


@pytest.mark.asyncio
async def test_client_host_present_on_panel(mocker):
    """Адрес есть среди адресов панели — проблем нет."""
    adapter = mocker.AsyncMock()
    adapter.fetch_state.return_value = {"hosts": {"choices": ["ru.example"]}}

    assert await check_client_host(adapter, "ru.example") == ""


@pytest.mark.asyncio
async def test_client_host_missing_on_panel(mocker):
    """Адреса на панели нет — текст с её адресами, чтобы было что чинить."""
    adapter = mocker.AsyncMock()
    adapter.fetch_state.return_value = {"hosts": {"choices": ["1.2.3.4"]}}

    problem = await check_client_host(adapter, "ru.example")

    assert "ru.example" in problem and "1.2.3.4" in problem


@pytest.mark.asyncio
async def test_client_host_unavailable_panel_does_not_raise(mocker):
    """Панель не ответила — старт бота не падает, в лог уходит текст.

    Регрессия: проверка адреса поднимала `AwgrError` наружу, и временно
    недоступная панель роняла весь контейнер бота вместе с подписками,
    оплатой и Remnawave, которые к каскаду отношения не имеют.
    """
    adapter = mocker.AsyncMock()
    adapter.fetch_state.side_effect = AwgrRequestError(action="GET /api/state")

    problem = await check_client_host(adapter, "ru.example")

    assert "панель не ответила" in problem


@pytest.mark.asyncio
async def test_empty_client_host_skips_panel(mocker):
    """Адрес не задан — проверять нечего, запроса к панели нет."""
    adapter = mocker.AsyncMock()

    assert await check_client_host(adapter, "") == ""
    adapter.fetch_state.assert_not_awaited()
