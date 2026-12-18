from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError

from bot.app_error.api_error import APIClientError
from bot.app_error.base_error import PanelError
from bot.app_error.schema import ErrorDetail
from bot.core.config import settings_bot
from bot.integrations.api_client import APIClient
from bot.scheduler.adapter import SchedulerAPIAdapter
from bot.scheduler.enums import DeleteStatus, SubscriptionEventType
from bot.scheduler.schemas import (
    AdminNotifyEventSchema,
    CheckAllSubscriptionsResponse,
    DeletedVPNConfigSchema,
    DeleteProxyEventSchema,
    DeleteVPNConfigsEventSchema,
    SubscriptionStatsSchema,
    UserNotifyEventSchema,
)
from bot.scheduler.services import SchedulerBotService
from bot.vpn.services import ssh_lock
from bot.vpn.utils.amnezia_wg import AsyncSSHClientWG
from shared.enums.vpn_enum import VPNBackend


@pytest.fixture
def service():
    adapter = AsyncMock()
    vpn_adapter = AsyncMock()
    bot = AsyncMock(spec=Bot)

    return SchedulerBotService(
        adapter=adapter,
        bot=bot,
        vpn_adapter=vpn_adapter,
    )


@pytest.fixture
async def api_client():
    clients = []

    async def _create(handler):
        transport = httpx.MockTransport(handler)
        client = APIClient(base_url="test", port=8000)
        client._client = httpx.AsyncClient(
            transport=transport,
            base_url=client.base_url,
        )
        clients.append(client)
        return client

    yield _create

    for client in clients:
        await client._client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_data, expected_class",
    [
        (
            {
                "type": "user_notify",
                "user_id": 1,
                "message": "User message",
                "subscription_type": "premium",
                "remaining_days": 10,
                "active_sbs": True,
            },
            UserNotifyEventSchema,
        ),
        (
            {
                "type": "delete_vpn_configs",
                "user_id": 2,
                "configs": [
                    {"file_name": "vpn1.ovpn", "pub_key": "key1"},
                    {"file_name": "vpn2.ovpn", "pub_key": "key2"},
                ],
            },
            DeleteVPNConfigsEventSchema,
        ),
        (
            {"type": "delete_proxy", "user_id": 3},
            DeleteProxyEventSchema,
        ),
        (
            {"type": "admin_notify", "user_id": 4, "message": "Admin alert"},
            AdminNotifyEventSchema,
        ),
    ],
)
async def test_check_all_events(api_client, event_data, expected_class):
    """Тестирует SchedulerAPIAdapter.check_all с разными событиями."""

    async def handler(request: httpx.Request):
        return httpx.Response(
            status_code=200,
            json={
                "stats": {"checked": 100, "expired": 5, "configs_deleted": 2},
                "events": [event_data],
            },
        )

    client = await api_client(handler)
    adapter = SchedulerAPIAdapter(client)

    response: CheckAllSubscriptionsResponse = await adapter.check_all()

    # Проверка статистики
    assert response.stats.checked == 100
    assert response.stats.expired == 5
    assert response.stats.configs_deleted == 2

    # Проверка события
    assert len(response.events) == 1
    event = response.events[0]
    assert isinstance(event, expected_class)
    assert event.user_id == event_data["user_id"]
    if hasattr(event, "message"):
        assert event.message == event_data.get("message")
    if hasattr(event, "configs"):
        assert len(event.configs) == len(event_data.get("configs", []))


@pytest.mark.asyncio
async def test_run_check_all_success(service):
    expected = MagicMock()
    service.api_adapter.check_all.return_value = expected

    result = await service._run_check_all()

    assert result == expected
    service.api_adapter.check_all.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_check_all_error(service, monkeypatch):
    service.api_adapter.check_all.side_effect = APIClientError(
        ErrorDetail(code="boom", message="boom")
    )

    send_mock = AsyncMock()
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", send_mock)

    result = await service._run_check_all()

    assert result is None
    send_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_user_message_soon(service):
    event = UserNotifyEventSchema(
        type=SubscriptionEventType.USER_NOTIFY,
        user_id=1,
        message="msg",
        subscription_type="premium",
        remaining_days=5,
        active_sbs=True,
    )

    await service._send_user_message(1, "ignored", event)

    service.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_user_message_forbidden(service, monkeypatch):
    event = MagicMock()

    service.bot.send_message.side_effect = TelegramForbiddenError(
        method=None, message="blocked"
    )

    send_mock = AsyncMock()
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", send_mock)

    await service._send_user_message(1, "msg", event)

    send_mock.assert_awaited_once()


class FakeSSH(AsyncSSHClientWG):
    def __init__(self, host=None, username=None, **kwargs):
        super().__init__(host, username)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def full_delete_user(self, public_key):
        return True


@pytest.mark.asyncio
async def test_delete_from_ssh_success(service, monkeypatch):
    cfg = MagicMock(pub_key="key", file_name="file")
    monkeypatch.setattr(
        "bot.scheduler.services.ssh_client_factory_for", lambda node: FakeSSH
    )

    result = await service._delete_from_ssh(cfg)

    assert result == DeleteStatus.DELETED


class FakeSSHFail(FakeSSH):
    def __init__(self, host=None, username=None, **kwargs):
        super().__init__(host, username, **kwargs)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def full_delete_user(self, public_key):
        return False


@pytest.mark.asyncio
async def test_delete_from_ssh_not_found(service, monkeypatch):
    cfg = MagicMock(pub_key="key", file_name="file")
    monkeypatch.setattr(
        "bot.scheduler.services.ssh_client_factory_for", lambda node: FakeSSHFail
    )

    result = await service._delete_from_ssh(cfg)

    assert result == DeleteStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_delete_from_ssh_known_node_name_used_directly(
    service, mocker, monkeypatch
):
    """node_name известен — обращаемся сразу к этой ноде, без перебора всех."""
    cfg = MagicMock(pub_key="key", file_name="file", backend=None, node_name="sof")
    monkeypatch.setattr(
        "bot.scheduler.services.ssh_client_factory_for", lambda node: FakeSSH
    )
    get_spy = mocker.spy(type(settings_bot.vpn), "get")

    result = await service._delete_from_ssh(cfg)

    assert result == DeleteStatus.DELETED
    called_locations = [c.args[-1] for c in get_spy.call_args_list]
    assert called_locations == ["sof"]


@pytest.mark.asyncio
async def test_trigger_config_deletion_ssh_error_notifies_admins(service, mocker):
    """SSH вернул ERROR — конфиг не удаляется из БД.

    Запись в БД намеренно не трогается (конфиг может реально существовать на
    одной из нод, следующий прогон планировщика попробует снова) — админы
    получают уведомление через _notify_deletion_failed.
    """
    cfg = DeletedVPNConfigSchema(file_name="conf1.conf", pub_key="key1")

    mocker.patch.object(
        service, "_delete_from_ssh", new=AsyncMock(return_value=DeleteStatus.ERROR)
    )
    mock_delete_db = mocker.patch.object(service, "_delete_from_db", new=AsyncMock())
    mock_notify = mocker.patch.object(
        service, "_notify_deletion_failed", new=AsyncMock()
    )

    count = await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert count == 0
    mock_delete_db.assert_not_called()
    mock_notify.assert_awaited_once_with(cfg)


@pytest.mark.asyncio
async def test_trigger_config_deletion_ssh_not_found_cleans_up_db(service, mocker):
    """SSH вернул NOT_FOUND — конфиг нигде не существует, чистим БД."""
    cfg = DeletedVPNConfigSchema(file_name="conf1.conf", pub_key="key1")

    mocker.patch.object(
        service,
        "_delete_from_ssh",
        new=AsyncMock(return_value=DeleteStatus.NOT_FOUND),
    )
    mock_delete_db = mocker.patch.object(service, "_delete_from_db", new=AsyncMock())
    mock_notify = mocker.patch.object(
        service, "_notify_deletion_failed", new=AsyncMock()
    )

    count = await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert count == 1
    mock_delete_db.assert_awaited_once_with(cfg)
    mock_notify.assert_not_called()


@pytest.mark.asyncio
async def test_delete_from_panel_disabled_integration_returns_error(service):
    """remnawave=None -> ERROR, подтвердить удаление на панели нечем."""
    service.remnawave = None
    cfg = MagicMock(
        config_ids=["42"], file_name="rw_user_123", backend=VPNBackend.REMNAWAVE
    )

    result = await service._delete_from_panel(cfg)

    assert result == DeleteStatus.ERROR


@pytest.mark.asyncio
async def test_delete_from_panel_empty_config_ids_returns_not_found(service):
    """config_ids пуст/None -> NOT_FOUND, удалять нечего."""
    service.remnawave = AsyncMock()
    cfg = MagicMock(
        config_ids=[], file_name="rw_user_123", backend=VPNBackend.REMNAWAVE
    )

    result = await service._delete_from_panel(cfg)

    assert result == DeleteStatus.NOT_FOUND
    service.remnawave.delete_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_from_panel_all_deleted_returns_deleted(service):
    """Все delete_config вернули True -> DELETED."""
    service.remnawave = AsyncMock()
    service.remnawave.delete_config.return_value = True
    cfg = MagicMock(
        config_ids=["42", "43"], file_name="rw_user_123", backend=VPNBackend.REMNAWAVE
    )

    result = await service._delete_from_panel(cfg)

    assert result == DeleteStatus.DELETED
    assert service.remnawave.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_delete_from_panel_none_found_returns_not_found(service):
    """Все delete_config вернули False -> NOT_FOUND."""
    service.remnawave = AsyncMock()
    service.remnawave.delete_config.return_value = False
    cfg = MagicMock(
        config_ids=["42", "43"], file_name="rw_user_123", backend=VPNBackend.REMNAWAVE
    )

    result = await service._delete_from_panel(cfg)

    assert result == DeleteStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_delete_from_panel_panel_error_returns_error(service):
    """delete_config кинул PanelError -> ERROR."""
    service.remnawave = AsyncMock()
    service.remnawave.delete_config.side_effect = PanelError("boom")
    cfg = MagicMock(
        config_ids=["42"], file_name="rw_user_123", backend=VPNBackend.REMNAWAVE
    )

    result = await service._delete_from_panel(cfg)

    assert result == DeleteStatus.ERROR


@pytest.mark.asyncio
async def test_trigger_config_deletion_remnawave_deleted_cleans_db_skips_ssh(
    service, mocker
):
    """Remnawave-конфиг, статус DELETED -> _delete_from_db вызван, SSH не задействован."""
    cfg = MagicMock(
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42"],
        file_name="rw_user_123",
    )
    mocker.patch.object(
        service,
        "_delete_from_panel",
        new=AsyncMock(return_value=DeleteStatus.DELETED),
    )
    mock_delete_db = mocker.patch.object(service, "_delete_from_db", new=AsyncMock())
    mock_delete_ssh = mocker.patch.object(service, "_delete_from_ssh", new=AsyncMock())
    mock_notify = mocker.patch.object(
        service, "_notify_deletion_failed", new=AsyncMock()
    )

    count = await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert count == 1
    mock_delete_db.assert_awaited_once_with(cfg)
    mock_delete_ssh.assert_not_called()
    mock_notify.assert_not_called()


@pytest.mark.asyncio
async def test_trigger_config_deletion_remnawave_error_notifies_skips_db(
    service, mocker
):
    """Remnawave-конфиг, статус ERROR -> уведомление админов, _delete_from_db не вызван."""
    cfg = MagicMock(
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42"],
        file_name="rw_user_123",
    )
    mocker.patch.object(
        service,
        "_delete_from_panel",
        new=AsyncMock(return_value=DeleteStatus.ERROR),
    )
    mock_delete_db = mocker.patch.object(service, "_delete_from_db", new=AsyncMock())
    mock_notify = mocker.patch.object(
        service, "_notify_deletion_failed", new=AsyncMock()
    )

    count = await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert count == 0
    mock_delete_db.assert_not_called()
    mock_notify.assert_awaited_once_with(cfg)


@pytest.mark.asyncio
async def test_check_all_subscriptions_basic(service, monkeypatch):
    response = CheckAllSubscriptionsResponse(
        stats=SubscriptionStatsSchema(
            checked=10,
            expired=2,
            configs_deleted=0,
        ),
        events=[],
    )

    service.api_adapter.check_all.return_value = response

    send_mock = AsyncMock()
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", send_mock)

    stats = await service.check_all_subscriptions()

    assert stats.checked == 10
    assert stats.expired == 2
    send_mock.assert_awaited()


@pytest.mark.asyncio
async def test_check_all_with_delete_event(service, monkeypatch):
    cfg = DeletedVPNConfigSchema(file_name="f", pub_key="k")

    event = DeleteVPNConfigsEventSchema(
        type=SubscriptionEventType.DELETE_VPN_CONFIGS,
        user_id=1,
        configs=[cfg],
    )

    response = CheckAllSubscriptionsResponse(
        stats=SubscriptionStatsSchema(checked=1, expired=1, configs_deleted=1),
        events=[event],
    )

    service.api_adapter.check_all.return_value = response
    service._trigger_config_deletion = AsyncMock(return_value=1)

    send_mock = AsyncMock()
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", send_mock)

    stats = await service.check_all_subscriptions()

    service._trigger_config_deletion.assert_awaited_once()
    assert stats.configs_deleted == 1


@pytest.mark.asyncio
async def test_check_all_with_delete_event_shows_reason_to_user(service, monkeypatch):
    """Пользователь видит СВОЮ причину удаления (например, выбранную
    администратором вручную в админке), а не всегда "подписка истекла".

    Регрессия: раньше пользователь получал один статичный текст про
    истечение подписки независимо от реальной причины — например, если
    админ пометил конфиг на удаление из-за смены протокола, пользователь
    получил бы ложную информацию про истёкшую подписку.
    """
    cfg = DeletedVPNConfigSchema(
        file_name="vpn1.conf", pub_key="k", reason="Сменился протокол подключения"
    )
    event = DeleteVPNConfigsEventSchema(
        type=SubscriptionEventType.DELETE_VPN_CONFIGS,
        user_id=1,
        configs=[cfg],
    )
    response = CheckAllSubscriptionsResponse(
        stats=SubscriptionStatsSchema(checked=1, expired=0, configs_deleted=1),
        events=[event],
    )

    service.api_adapter.check_all.return_value = response
    service._trigger_config_deletion = AsyncMock(return_value=1)
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", AsyncMock())

    await service.check_all_subscriptions()

    sent_texts = [
        call.kwargs.get("text", call.args[-1] if call.args else "")
        for call in service.bot.send_message.await_args_list
    ]
    assert any(
        "vpn1.conf" in text and "Сменился протокол подключения" in text
        for text in sent_texts
    )


@pytest.mark.asyncio
async def test_check_all_with_delete_event_falls_back_to_default_reason(
    service, monkeypatch
):
    """Без указанной причины (например, старые записи до появления этого
    поля) пользователь видит осмысленный дефолт, а не пустоту/None.
    """
    cfg = DeletedVPNConfigSchema(file_name="vpn1.conf", pub_key="k", reason=None)
    event = DeleteVPNConfigsEventSchema(
        type=SubscriptionEventType.DELETE_VPN_CONFIGS,
        user_id=1,
        configs=[cfg],
    )
    response = CheckAllSubscriptionsResponse(
        stats=SubscriptionStatsSchema(checked=1, expired=0, configs_deleted=1),
        events=[event],
    )

    service.api_adapter.check_all.return_value = response
    service._trigger_config_deletion = AsyncMock(return_value=1)
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", AsyncMock())

    await service.check_all_subscriptions()

    sent_texts = [
        call.kwargs.get("text", call.args[-1] if call.args else "")
        for call in service.bot.send_message.await_args_list
    ]
    assert any("истёк срок действия подписки" in text for text in sent_texts)


@pytest.mark.asyncio
async def test_check_all_with_delete_event_multiple_configs_keep_own_reason(
    service, monkeypatch
):
    """Несколько удалённых конфигов с разными причинами -> каждая строка
    сообщения называет СВОЮ причину, а не одну общую для всех файлов.
    """
    configs = [
        DeletedVPNConfigSchema(
            file_name="vpn1.conf", pub_key="k1", reason="Истекла подписка"
        ),
        DeletedVPNConfigSchema(
            file_name="vpn2.conf",
            pub_key="k2",
            reason="Нода/сервер выведен из эксплуатации",
        ),
    ]
    event = DeleteVPNConfigsEventSchema(
        type=SubscriptionEventType.DELETE_VPN_CONFIGS,
        user_id=1,
        configs=configs,
    )
    response = CheckAllSubscriptionsResponse(
        stats=SubscriptionStatsSchema(checked=1, expired=0, configs_deleted=2),
        events=[event],
    )

    service.api_adapter.check_all.return_value = response
    service._trigger_config_deletion = AsyncMock(return_value=2)
    monkeypatch.setattr("bot.scheduler.services.send_to_admins", AsyncMock())

    await service.check_all_subscriptions()

    sent_texts = [
        call.kwargs.get("text", call.args[-1] if call.args else "")
        for call in service.bot.send_message.await_args_list
    ]
    assert any(
        "vpn1.conf" in text
        and "Истекла подписка" in text
        and "vpn2.conf" in text
        and "Нода/сервер выведен из эксплуатации" in text
        for text in sent_texts
    )


@pytest.mark.asyncio
async def test_trigger_config_deletion_remnawave_does_not_hold_ssh_lock(
    service, mocker
):
    """Удаление на панели Remnawave идёт по HTTP и ssh_lock не держит (#430)."""
    lock_states = []

    async def remember_lock_state(cfg):
        lock_states.append(ssh_lock.locked())
        return DeleteStatus.DELETED

    cfg = MagicMock(
        backend=VPNBackend.REMNAWAVE, config_ids=["42"], file_name="rw_user_123"
    )
    mocker.patch.object(
        service,
        "_delete_from_panel",
        new=AsyncMock(side_effect=remember_lock_state),
    )
    mocker.patch.object(service, "_delete_from_db", new=AsyncMock())

    await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert lock_states == [False]
    assert not ssh_lock.locked()


@pytest.mark.asyncio
async def test_trigger_config_deletion_ssh_branch_still_holds_ssh_lock(service, mocker):
    """SSH-ветка по-прежнему под ssh_lock — лок охраняет именно доступ к нодам."""
    lock_states = []

    async def remember_lock_state(cfg):
        lock_states.append(ssh_lock.locked())
        return DeleteStatus.DELETED

    cfg = MagicMock(backend=VPNBackend.AMNEZIA, config_ids=None, file_name="wg.conf")
    mocker.patch.object(
        service, "_delete_from_ssh", new=AsyncMock(side_effect=remember_lock_state)
    )
    mocker.patch.object(service, "_delete_from_db", new=AsyncMock())

    await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert lock_states == [True]
    assert not ssh_lock.locked()


# --- каскад AWG-Router -----------------------------------------------------


@pytest.mark.asyncio
async def test_delete_from_panel_routes_cascade_to_awgr(service):
    """Каскадный конфиг удаляется на панели AWG-Router, Remnawave не трогаем."""
    service.remnawave = AsyncMock()
    service.awgr = AsyncMock()
    service.awgr.delete_config.return_value = True
    cfg = MagicMock(
        config_ids=["PUBKEY"], file_name="WGDEabc.conf", backend=VPNBackend.AWGR
    )

    result = await service._delete_from_panel(cfg)

    assert result == DeleteStatus.DELETED
    service.awgr.delete_config.assert_awaited_once_with(config_id="PUBKEY")
    service.remnawave.delete_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_from_panel_cascade_disabled_returns_error(service):
    """Каскад выключен — удаление не подтверждено, запись в БД не трогаем."""
    service.awgr = None
    cfg = MagicMock(
        config_ids=["PUBKEY"], file_name="WGDEabc.conf", backend=VPNBackend.AWGR
    )

    assert await service._delete_from_panel(cfg) == DeleteStatus.ERROR


@pytest.mark.asyncio
async def test_trigger_config_deletion_cascade_skips_ssh(service, mocker):
    """Истёкшая подписка: каскадный конфиг чистится через панель, без SSH."""
    service.awgr = AsyncMock()
    service.awgr.delete_config.return_value = True
    mock_delete_db = mocker.patch.object(service, "_delete_from_db", new=AsyncMock())
    mock_ssh = mocker.patch.object(service, "_delete_from_ssh", new=AsyncMock())
    cfg = MagicMock(
        config_ids=["PUBKEY"], file_name="WGDEabc.conf", backend=VPNBackend.AWGR
    )

    count = await service._trigger_config_deletion(tg_id=123, configs=[cfg])

    assert count == 1
    mock_delete_db.assert_awaited_once_with(cfg)
    mock_ssh.assert_not_called()
