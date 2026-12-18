import pytest

from bot.vpn.utils.awgr.exceptions import AwgrExitNotFoundError, AwgrRequestError
from bot.vpn.utils.awgr.exits import check_cascade_exits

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
