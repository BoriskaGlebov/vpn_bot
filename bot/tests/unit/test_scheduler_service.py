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
from bot.vpn.utils.amnezia_wg import AsyncSSHClientWG
from bot.vpn.utils.x_ray_config import XRayRegistry
from shared.enums.vpn_enum import VPNBackend


@pytest.fixture
def service():
    adapter = AsyncMock()
    vpn_adapter = AsyncMock()
    xray_adapter = AsyncMock()
    xray_adapter.delete_config = AsyncMock(return_value=True)

    xray_registry = MagicMock()
    xray_registry.get.return_value = xray_adapter
    # По умолчанию нода "неизвестна" — тесты без явного node_name должны
    # попадать в старую ветку с перебором ALL_LOCATIONS, как раньше.
    xray_registry.get_optional.return_value = None
    bot = AsyncMock(spec=Bot)

    return SchedulerBotService(
        adapter=adapter,
        bot=bot,
        vpn_adapter=vpn_adapter,
        xray_registry=xray_registry,
    )


@pytest.fixture
def live_node(monkeypatch):
    """Справочник нод отдаёт живую ноду — тест не зависит от app_config*.toml.

    Без подмены `settings_bot.vpn.get_optional` тесты удаления читают
    реальный конфиг стадии и падают, как только у ноды с тем же именем
    выставят `decommissioned`/`enabled=false` (#374).
    """
    node = MagicMock()
    node.xray.decommissioned = False
    node.xray.enabled = True
    monkeypatch.setattr(type(settings_bot.vpn), "get_optional", lambda self, name: node)
    return node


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
async def test_fallback_delete_3xui(service):
    cfg = MagicMock()
    cfg.config_ids = ["id1", "id2"]
    adapter = AsyncMock()
    adapter.delete_config = AsyncMock(return_value=True)
    service.xray_registry.get_optional.return_value = adapter
    service.xray_registry.get.return_value = adapter

    await service._fallback_delete_3xui(cfg)

    assert adapter.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_delete_from_ssh_known_xray_backend_skips_ssh(service):
    """backend="xray" известен заранее — SSH вообще не пробуем."""
    cfg = MagicMock(pub_key="key", file_name="file", backend="xray", node_name="sof")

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
async def test_fallback_delete_3xui_known_node_name_used_directly(service, live_node):
    """node_name известен и адаптер для него найден — обращаемся только к нему."""
    cfg = MagicMock()
    cfg.node_name = "node-a"
    cfg.config_ids = ["id1", "id2"]

    known_adapter = AsyncMock()
    known_adapter.delete_config = AsyncMock(return_value=True)
    service.xray_registry.get_optional.return_value = known_adapter
    service.xray_registry.get.return_value = known_adapter

    result = await service._fallback_delete_3xui(cfg)

    assert result == DeleteStatus.DELETED
    service.xray_registry.get_optional.assert_any_call("node-a")
    assert known_adapter.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_fallback_delete_3xui_decommissioned_returns_not_found(
    service, monkeypatch
):
    """Нода decommissioned -> NOT_FOUND, к адаптерам не обращаемся (панель мертва, чистим БД).

    #374: подстраховка на случай, если клиентов на погашенной панели забыли
    удалить вручную — запись спокойно уходит из БД, без обращения к панели.
    """
    cfg = MagicMock()
    cfg.node_name = "de"
    cfg.config_ids = ["id1"]
    node = MagicMock()
    node.xray.decommissioned = True
    monkeypatch.setattr(type(settings_bot.vpn), "get_optional", lambda self, name: node)

    result = await service._fallback_delete_3xui(cfg)

    assert result == DeleteStatus.NOT_FOUND
    service.xray_registry.get_optional.assert_not_called()


@pytest.mark.asyncio
async def test_fallback_delete_3xui_disabled_not_decommissioned_returns_error(
    service, monkeypatch
):
    """Нода без адаптера, но НЕ decommissioned -> ERROR (запись держим, панель могла остаться живой).

    #374: удалять вслепую нельзя — конфиг может быть ещё жив на выключенной,
    но не выведенной из эксплуатации панели. ERROR заставит вызывающий код
    сохранить запись и уведомить админа.
    """
    cfg = MagicMock()
    cfg.node_name = "de"
    cfg.config_ids = ["id1"]
    node = MagicMock()
    node.xray.decommissioned = False
    node.xray.enabled = False
    monkeypatch.setattr(type(settings_bot.vpn), "get_optional", lambda self, name: node)
    service.xray_registry.get_optional.return_value = None

    result = await service._fallback_delete_3xui(cfg)

    assert result == DeleteStatus.ERROR


@pytest.mark.asyncio
async def test_fallback_delete_3xui_unknown_node_cleaned_not_errored(
    service, monkeypatch
):
    """node_name не в конфиге (нода удалена) -> перебор живых адаптеров -> NOT_FOUND, запись чистится.

    Регрессия a0399e1: раньше «node_name задан, адаптера нет» давало ERROR и
    запись не удалялась ни у кого, чья нода выпала из реестра. Теперь ERROR —
    только для нод, явно выключенных в конфиге (xray.enabled=false).
    """
    cfg = MagicMock()
    cfg.node_name = "gone"
    cfg.config_ids = ["id1"]
    # Ноды нет в конфиге вообще → settings_bot.vpn.get_optional вернёт None.
    monkeypatch.setattr(type(settings_bot.vpn), "get_optional", lambda self, name: None)
    service.xray_registry.get_optional.return_value = None  # и адаптеров нет

    result = await service._fallback_delete_3xui(cfg)

    assert result == DeleteStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_trigger_config_deletion_both_backends_error_notifies_admins(
    service, mocker
):
    """SSH и fallback-3x-ui оба вернули ERROR — конфиг не удаляется из БД.

    Запись в БД намеренно не трогается (конфиг может реально существовать на
    одном из серверов, следующий прогон планировщика попробует снова) —
    админы получают уведомление через _notify_deletion_failed.
    """
    cfg = DeletedVPNConfigSchema(file_name="conf1.conf", pub_key="key1")

    mocker.patch.object(
        service, "_delete_from_ssh", new=AsyncMock(return_value=DeleteStatus.ERROR)
    )
    mocker.patch.object(
        service,
        "_fallback_delete_3xui",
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
async def test_trigger_config_deletion_ssh_error_xray_not_found_still_notifies(
    service, mocker
):
    """SSH ERROR + fallback NOT_FOUND — не тот же случай, что "оба NOT_FOUND".

    Штатное "нигде не найдено, значит нечего удалять" срабатывает только
    если ОБА бэкенда согласны (NOT_FOUND, NOT_FOUND) — см. соседний тест
    test_check_all_with_delete_event для успешного сценария. Если SSH
    реально упал с ошибкой, а не просто "не нашёл", это не тот случай —
    считается отказом и уходит на уведомление админов, а не тихую очистку БД.
    """
    cfg = DeletedVPNConfigSchema(file_name="conf1.conf", pub_key="key1")

    mocker.patch.object(
        service, "_delete_from_ssh", new=AsyncMock(return_value=DeleteStatus.ERROR)
    )
    mocker.patch.object(
        service,
        "_fallback_delete_3xui",
        new=AsyncMock(return_value=DeleteStatus.NOT_FOUND),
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
async def test_trigger_config_deletion_both_not_found_cleans_up_db(service, mocker):
    """SSH и fallback оба NOT_FOUND — конфиг нигде не существует, чистим БД.

    В отличие от двух тестов выше (реальная ошибка на одном из бэкендов) —
    здесь оба backend'а согласны, что удалять нечего, поэтому запись в БД
    удаляется, а не остаётся висеть до следующего прогона.
    """
    cfg = DeletedVPNConfigSchema(file_name="conf1.conf", pub_key="key1")

    mocker.patch.object(
        service,
        "_delete_from_ssh",
        new=AsyncMock(return_value=DeleteStatus.NOT_FOUND),
    )
    mocker.patch.object(
        service,
        "_fallback_delete_3xui",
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
async def test_fallback_delete_3xui_no_config_ids(service):
    """`config_ids=None` — это не XRay-конфиг (WG-ключ в pub_key), не 3x-ui.

    После миграции `1a242e081dff` (backfill #270) `config_ids` заполнен для
    всех реальных XRay-записей — `None` однозначно значит "не XRay", без
    обращения к `xray_registry`/`adapter.delete_config`. Результат —
    детерминированный NOT_FOUND (а не ERROR), чтобы `_trigger_config_deletion`
    корректно удалил запись из БД, а не слал ложное уведомление об ошибке.
    """
    cfg = MagicMock(node_name=None, config_ids=None)

    result = await service._fallback_delete_3xui(cfg)

    assert result == DeleteStatus.NOT_FOUND
    service.xray_registry.get.assert_not_called()


@pytest.mark.asyncio
async def test_delete_from_remnawave_disabled_integration_returns_error(service):
    """remnawave=None -> ERROR, подтвердить удаление на панели нечем."""
    service.remnawave = None
    cfg = MagicMock(config_ids=["42"], file_name="rw_user_123")

    result = await service._delete_from_remnawave(cfg)

    assert result == DeleteStatus.ERROR


@pytest.mark.asyncio
async def test_delete_from_remnawave_empty_config_ids_returns_not_found(service):
    """config_ids пуст/None -> NOT_FOUND, удалять нечего."""
    service.remnawave = AsyncMock()
    cfg = MagicMock(config_ids=[], file_name="rw_user_123")

    result = await service._delete_from_remnawave(cfg)

    assert result == DeleteStatus.NOT_FOUND
    service.remnawave.delete_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_from_remnawave_all_deleted_returns_deleted(service):
    """Все delete_config вернули True -> DELETED."""
    service.remnawave = AsyncMock()
    service.remnawave.delete_config.return_value = True
    cfg = MagicMock(config_ids=["42", "43"], file_name="rw_user_123")

    result = await service._delete_from_remnawave(cfg)

    assert result == DeleteStatus.DELETED
    assert service.remnawave.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_delete_from_remnawave_none_found_returns_not_found(service):
    """Все delete_config вернули False -> NOT_FOUND."""
    service.remnawave = AsyncMock()
    service.remnawave.delete_config.return_value = False
    cfg = MagicMock(config_ids=["42", "43"], file_name="rw_user_123")

    result = await service._delete_from_remnawave(cfg)

    assert result == DeleteStatus.NOT_FOUND


@pytest.mark.asyncio
async def test_delete_from_remnawave_panel_error_returns_error(service):
    """delete_config кинул PanelError -> ERROR."""
    service.remnawave = AsyncMock()
    service.remnawave.delete_config.side_effect = PanelError("boom")
    cfg = MagicMock(config_ids=["42"], file_name="rw_user_123")

    result = await service._delete_from_remnawave(cfg)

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
        "_delete_from_remnawave",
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
        "_delete_from_remnawave",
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
