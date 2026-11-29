from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.app_error.api_error import APIClientError
from bot.app_error.base_error import (
    AppError,
    PanelError,
    SubscriptionNotFoundError,
    VPNConfigDeletionFailedError,
    VPNLimitError,
)
from bot.app_error.schema import ErrorDetail
from bot.core.config import settings_bot
from bot.users.schemas import SVPNConfigOut
from bot.vpn.schemas import (
    SVPNCheckLimitResponse,
)
from bot.vpn.services import VPNService
from bot.vpn.utils.amnezia_exceptions import AmneziaSSHError
from shared.enums.vpn_enum import VPNBackend, VPNProtocol

pytestmark = pytest.mark.vpn


@pytest.mark.asyncio
async def test_generate_user_config_success(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=True,
        limit=5,
        current=1,
    )

    user_adapter.register.return_value = (
        user_out,
        True,
    )

    ssh_instance = mocker.AsyncMock()

    ssh_instance.add_new_user_gen_config.return_value = (
        Path("/tmp/test.conf"),
        Path("/tmp/test.vpn"),
        Path("/tmp/test.png"),
        "pubkey123",
    )

    ssh_factory = mocker.Mock()

    ssh_factory.return_value.__aenter__ = mocker.AsyncMock(return_value=ssh_instance)
    ssh_factory.return_value.__aexit__ = mocker.AsyncMock(return_value=None)

    server_info = SimpleNamespace(
        host="localhost",
        username="root",
        container="vpn",
        use_local=True,
        location_prefix="ru_",
        protocol_version="v2",
    )

    service = VPNService(
        adapter=api_adapter,
        user_adapter=user_adapter,
        xray_registry=xray_registry,
    )

    file_path1, file_path2, file_path3, pub_key = await service.generate_user_config(
        tg_user=tg_user,
        ssh_client_factory=ssh_factory,
        server_info=server_info,
        node_name="ru",
    )

    assert file_path1.name == "test.conf"
    assert file_path2.name == "test.vpn"
    assert file_path3.name == "test.png"
    assert pub_key == "pubkey123"

    api_adapter.check_limit.assert_awaited_once_with(tg_id=123)

    user_adapter.register.assert_awaited_once()

    ssh_instance.add_new_user_gen_config.assert_awaited_once_with(file_name="test_user")

    api_adapter.add_config.assert_awaited_once_with(
        tg_id=123456,
        file_name="test.conf / test.vpn / test.png",
        pub_key="pubkey123",
        node_name="ru",
        backend="amnezia",
        protocol="wg_v2",
    )


@pytest.mark.asyncio
async def test_generate_user_config_limit_reached(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    ssh_factory = mocker.Mock()

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=False,
        limit=1,
        current=1,
    )

    user_adapter.register.return_value = (
        user_out,
        True,
    )

    server_info = SimpleNamespace(
        host="localhost",
        username="root",
        container="vpn",
        use_local=True,
        location_prefix="ru_",
    )

    service = VPNService(
        adapter=api_adapter,
        user_adapter=user_adapter,
        xray_registry=xray_registry,
    )

    with pytest.raises(VPNLimitError) as exc:
        await service.generate_user_config(
            tg_user=tg_user,
            ssh_client_factory=ssh_factory,
            server_info=server_info,
            node_name="ru",
        )

    err = exc.value

    assert err.tg_id == 123456
    assert err.limit == 1
    assert err.current == 1

    ssh_factory.assert_not_called()
    api_adapter.add_config.assert_not_called()


@pytest.mark.asyncio
async def test_generate_user_config_db_error_rollback(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=True,
        limit=5,
        current=1,
    )

    user_adapter.register.return_value = (
        user_out,
        True,
    )

    ssh_instance = mocker.AsyncMock()

    ssh_instance.add_new_user_gen_config.return_value = (
        Path("/tmp/test.conf"),
        Path("/tmp/test.vpn"),
        Path("/tmp/test.png"),
        "pubkey123",
    )

    ssh_factory = mocker.Mock()

    ssh_factory.return_value.__aenter__ = mocker.AsyncMock(return_value=ssh_instance)

    ssh_factory.return_value.__aexit__ = mocker.AsyncMock(return_value=None)

    api_adapter.add_config.side_effect = APIClientError(
        ErrorDetail(code="db_error", message="DB error")
    )

    service = VPNService(
        adapter=api_adapter,
        user_adapter=user_adapter,
        xray_registry=xray_registry,
    )

    server_info = SimpleNamespace(
        host="localhost",
        username="root",
        container="vpn",
        use_local=True,
        location_prefix="ru_",
        protocol_version="v2",
    )

    with pytest.raises(APIClientError):
        await service.generate_user_config(
            tg_user=tg_user,
            ssh_client_factory=ssh_factory,
            server_info=server_info,
            node_name="ru",
        )

    ssh_instance.full_delete_user.assert_awaited_once_with(public_key="pubkey123")


@pytest.mark.asyncio
async def test_generate_user_config_rollback_uses_live_ssh_connection(mocker, user_out):
    """Регрессия на #267: откат обязан идти по ещё открытому SSH-соединению.

    `test_generate_user_config_db_error_rollback` выше не ловит этот баг,
    потому что там `ssh_instance` — чистый `AsyncMock`, который не меняет
    поведение после `__aexit__`. Двойник ниже имитирует реальный
    `AsyncContainerShellClient`: после выхода из `async with` любая команда,
    включая `full_delete_user`, обязана падать с `AmneziaSSHError`. Если
    сохранение в БД и откат выполняются уже после выхода из `async with`
    (старое поведение), `full_delete_user` обращается к закрытому клиенту —
    откат не происходит, а наверх уходит `AmneziaSSHError` вместо
    `APIClientError`.
    """

    class FakeSSHClient:
        def __init__(self) -> None:
            self.closed = False
            self.full_delete_user_called_with: str | None = None

        async def __aenter__(self) -> "FakeSSHClient":
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
            self.closed = True
            return False

        async def add_new_user_gen_config(
            self, file_name: str
        ) -> tuple[Path, Path, Path, str]:
            return (
                Path("/tmp/test.conf"),
                Path("/tmp/test.vpn"),
                Path("/tmp/test.png"),
                "pubkey123",
            )

        async def full_delete_user(self, public_key: str) -> None:
            if self.closed:
                raise AmneziaSSHError(
                    "AsyncSSH: shell-сессия не запущена. Вызови connect()"
                )
            self.full_delete_user_called_with = public_key

    ssh_instance = FakeSSHClient()
    ssh_factory = mocker.Mock(return_value=ssh_instance)

    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=True,
        limit=5,
        current=1,
    )
    user_adapter.register.return_value = (user_out, True)
    api_adapter.add_config.side_effect = APIClientError(
        ErrorDetail(code="db_error", message="DB error")
    )

    service = VPNService(
        adapter=api_adapter,
        user_adapter=user_adapter,
        xray_registry=xray_registry,
    )

    server_info = SimpleNamespace(
        host="localhost",
        username="root",
        container="vpn",
        use_local=True,
        location_prefix="ru_",
        protocol_version="v2",
    )

    with pytest.raises(APIClientError):
        await service.generate_user_config(
            tg_user=tg_user,
            ssh_client_factory=ssh_factory,
            server_info=server_info,
            node_name="ru",
        )

    assert ssh_instance.full_delete_user_called_with == "pubkey123"


@pytest.mark.asyncio
async def test_generate_xray_subscription_success(mocker, tg_user):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    xray_registry.get.return_value = xray_adapter

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock()
    user.telegram_id = 123
    user.current_subscription = SimpleNamespace(is_active=True, end_date=None)

    mocker.patch.object(
        service,
        "_limit_and_user_inf",
        return_value=user,
    )

    xray_adapter.add_new_config.return_value = (
        {
            "sub_ids": ["sub123"],
            "config_ids": ["cfg1", "cfg2"],
            "protocols": ["vless_reality_tcp", "vless_reality_xhttp"],
        },
        "http://sub.url",
    )

    url = await service.generate_xray_subscription(
        tg_user=tg_user,
        location="ru",
    )

    assert url == "http://sub.url"

    xray_registry.get.assert_called_once_with(name="ru")

    api_adapter.add_config.assert_awaited_once_with(
        tg_id=123,
        file_name="sub123",
        pub_key='["cfg1", "cfg2"]',
        node_name="ru",
        backend="xray",
        protocol="vless_reality_tcp,vless_reality_xhttp",
        config_ids=["cfg1", "cfg2"],
    )


@pytest.mark.asyncio
async def test_generate_xray_subscription_no_active_subscription_rejected(
    mocker, tg_user
):
    """Без активной подписки XRay-конфиг не выдаётся.

    Регрессия на баг: 3x-ui трактует expiryTime=0 как "бессрочно", поэтому
    отсутствие активной подписки должно явно отклоняться, а не молча
    приводить к days_left=0 и бессрочному доступу.
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    xray_registry.get.return_value = xray_adapter

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock()
    user.telegram_id = 123
    user.current_subscription = None

    mocker.patch.object(service, "_limit_and_user_inf", return_value=user)

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_xray_subscription(tg_user=tg_user, location="ru")

    xray_adapter.add_new_config.assert_not_called()
    api_adapter.add_config.assert_not_called()


@pytest.mark.asyncio
async def test_generate_xray_subscription_empty_sub_ids(mocker):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    xray_registry.get.return_value = xray_adapter

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock()
    user.telegram_id = 123
    user.current_subscription = SimpleNamespace(is_active=True, end_date=None)

    mocker.patch.object(
        service,
        "_limit_and_user_inf",
        return_value=user,
    )

    xray_adapter.add_new_config.return_value = (
        {"sub_ids": [], "config_ids": []},
        "http://sub.url",
    )

    with pytest.raises(RuntimeError):
        await service.generate_xray_subscription(
            tg_user=tg_user,
            location="ru",
        )

    api_adapter.add_config.assert_not_called()


@pytest.mark.asyncio
async def test_generate_xray_subscription_db_error_rollback(mocker):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    xray_registry.get.return_value = xray_adapter

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock()
    user.telegram_id = 123
    user.current_subscription = SimpleNamespace(is_active=True, end_date=None)

    mocker.patch.object(
        service,
        "_limit_and_user_inf",
        return_value=user,
    )

    xray_adapter.add_new_config.return_value = (
        {"sub_ids": ["sub123"], "config_ids": ["cfg1", "cfg2"]},
        "http://sub.url",
    )

    api_adapter.add_config.side_effect = APIClientError(
        ErrorDetail(code="db_error", message="DB error")
    )

    with pytest.raises(APIClientError):
        await service.generate_xray_subscription(
            tg_user=tg_user,
            location="ru",
        )

    xray_adapter.delete_config.assert_any_await(
        config_id="cfg1",
    )

    xray_adapter.delete_config.assert_any_await(
        config_id="cfg2",
    )

    assert xray_adapter.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_generate_xray_subscription_passes_exact_end_date(mocker):
    """Срок конфига на панели — это `end_date` подписки, а не целые дни от выдачи.

    Регрессия на #266: раньше срок пересчитывался в целые дни
    (`timedelta.days`), из-за чего короткие остатки подписки округлялись до
    нуля — а ноль 3x-ui трактует как "бессрочно".
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    xray_registry.get.return_value = xray_adapter

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    service = VPNService(api_adapter, user_adapter, xray_registry)

    future_date = datetime.now().replace(year=datetime.now().year + 1)

    user = mocker.Mock()
    user.telegram_id = 123
    user.current_subscription = SimpleNamespace(is_active=True, end_date=future_date)

    mocker.patch.object(
        service,
        "_limit_and_user_inf",
        return_value=user,
    )

    xray_adapter.add_new_config.return_value = (
        {"sub_ids": ["sub123"], "config_ids": []},
        "url",
    )

    await service.generate_xray_subscription(
        tg_user=tg_user,
        location="ru",
    )

    args = xray_adapter.add_new_config.await_args.kwargs

    assert args["tg_id"] == 123
    assert args["expires_at"].replace(tzinfo=None) == future_date


@pytest.mark.asyncio
async def test_generate_xray_subscription_rejects_already_expired(mocker):
    """`end_date` в прошлом не должен давать бессрочный доступ.

    Регрессия на #266: `is_active` обновляется только планировщиком (#275),
    поэтому между истечением подписки и следующим прогоном планировщика флаг
    может ещё стоять `True`, хотя `end_date` уже в прошлом. Раньше такой
    остаток округлялся до `days_left=0`, то есть выдавался бессрочный
    конфиг — худший возможный исход именно для просроченной подписки.
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    xray_registry.get.return_value = xray_adapter

    tg_user = SimpleNamespace(
        id=123, username="tester", first_name="Test", last_name="User"
    )

    service = VPNService(api_adapter, user_adapter, xray_registry)

    past_date = datetime.now().replace(year=datetime.now().year - 1)

    user = mocker.Mock()
    user.telegram_id = 123
    user.current_subscription = SimpleNamespace(is_active=True, end_date=past_date)

    mocker.patch.object(
        service,
        "_limit_and_user_inf",
        return_value=user,
    )

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_xray_subscription(tg_user=tg_user, location="ru")

    xray_adapter.add_new_config.assert_not_called()


@pytest.mark.asyncio
async def test_delete_from_ssh_nodes_broken_pipe_is_recoverable(mocker):
    """BrokenPipeError не должен прерывать перебор нод/версий контейнера.

    Регрессия: на проде `docker exec` в контейнер несуществующей версии
    (нода реально запускает только одну из старой/новой версии) рвёт
    shell-сессию раньше, чем команда успевает уйти — `full_delete_user`
    падает с `BrokenPipeError`, а не доменной `AmneziaError`. До фикса это
    исключение не ловилось и улетало пользователю как "unexpected_error".
    """
    from bot.core.config import settings_bot

    fake_node = SimpleNamespace(
        host="example.com",
        username="root",
        use_local=True,
        location_prefix="ru_",
        container="amnezia-awg2",
        container_old="amnezia-awg",
    )
    mocker.patch.object(settings_bot.vpn, "nodes", {"main": fake_node})

    ssh_instance = mocker.AsyncMock()
    ssh_instance.full_delete_user = mocker.AsyncMock(
        side_effect=BrokenPipeError("Channel not open for sending")
    )
    ssh_client_cls_mock = mocker.Mock(__name__="AsyncSSHClientWG")
    ssh_client_cls_mock.return_value.__aenter__ = mocker.AsyncMock(
        return_value=ssh_instance
    )
    ssh_client_cls_mock.return_value.__aexit__ = mocker.AsyncMock(return_value=False)

    mocker.patch("bot.vpn.services.AsyncSSHClientWG", ssh_client_cls_mock)
    mocker.patch("bot.vpn.services.AsyncSSHClientWG2", ssh_client_cls_mock)

    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    service = VPNService(api_adapter, user_adapter, xray_registry)

    deleted, had_error = await service._delete_from_ssh_nodes("PUBKEY", "conf1.conf")

    assert deleted is False
    assert had_error is True
    # Обе версии клиента должны быть опробованы, а не только первая.
    assert ssh_instance.full_delete_user.await_count == 2


@pytest.mark.asyncio
async def test_delete_from_ssh_nodes_skips_old_container_when_not_configured(mocker):
    """Нода без `container_old` не должна давать гарантированный "промах".

    Регрессия: конфиг был реально удалён на внешних сервисах, но метод
    всё равно возвращал `had_error=True` и блокировал очистку записи в БД
    — код вслепую пробовал старую версию контейнера (`AsyncSSHClientWG`)
    даже на нодах, где `container_old` не задан и такого контейнера
    никогда не было. Теперь такая нода пробуется только один раз — только
    новым клиентом с реально настроенным именем контейнера.
    """
    from bot.core.config import settings_bot

    fake_node = SimpleNamespace(
        host="example.com",
        username="root",
        use_local=True,
        location_prefix="fi_",
        container="amnezia-awg2",
        container_old=None,
    )
    mocker.patch.object(settings_bot.vpn, "nodes", {"fi": fake_node})

    ssh_instance = mocker.AsyncMock()
    ssh_instance.full_delete_user = mocker.AsyncMock(return_value=False)
    ssh_client_cls_mock = mocker.Mock(__name__="AsyncSSHClientWG2")
    ssh_client_cls_mock.return_value.__aenter__ = mocker.AsyncMock(
        return_value=ssh_instance
    )
    ssh_client_cls_mock.return_value.__aexit__ = mocker.AsyncMock(return_value=False)

    mocker.patch("bot.vpn.services.AsyncSSHClientWG2", ssh_client_cls_mock)

    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    service = VPNService(api_adapter, user_adapter, xray_registry)

    deleted, had_error = await service._delete_from_ssh_nodes("PUBKEY", "conf1.conf")

    assert deleted is False
    assert had_error is False
    ssh_client_cls_mock.assert_called_once_with(
        host="example.com",
        username="root",
        container="amnezia-awg2",
        use_local=True,
        location_prefix="fi_",
    )


@pytest.mark.asyncio
async def test_delete_user_config_found_via_ssh(mocker):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(True, False))
    delete_xray_mock = mocker.patch.object(service, "_delete_from_xray")

    config = SVPNConfigOut(
        id=1, file_name="conf1.conf", pub_key="PUBKEY", created_at=datetime(2026, 1, 1)
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is True
    delete_xray_mock.assert_not_called()
    api_adapter.delete_config.assert_awaited_once_with(
        file_name="conf1.conf", pub_key="PUBKEY", tg_id=123
    )


@pytest.mark.asyncio
async def test_delete_user_config_found_via_xray_fallback(mocker):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(False, False))
    mocker.patch.object(service, "_delete_from_xray", return_value=(True, False))

    config = SVPNConfigOut(
        id=1,
        file_name="conf1.conf",
        pub_key='["cfg1"]',
        created_at=datetime(2026, 1, 1),
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is True
    api_adapter.delete_config.assert_awaited_once_with(
        file_name="conf1.conf", pub_key='["cfg1"]', tg_id=123
    )


@pytest.mark.asyncio
async def test_delete_user_config_not_found_anywhere_still_cleans_db(mocker):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(False, False))
    mocker.patch.object(service, "_delete_from_xray", return_value=(False, False))

    config = SVPNConfigOut(
        id=1, file_name="conf1.conf", pub_key="PUBKEY", created_at=datetime(2026, 1, 1)
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is False
    api_adapter.delete_config.assert_awaited_once_with(
        file_name="conf1.conf", pub_key="PUBKEY", tg_id=123
    )


@pytest.mark.asyncio
async def test_delete_user_config_raises_on_connection_error(mocker):
    """Если было реальное сетевое/API-соединение — не трогаем БД, поднимаем ошибку."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(False, True))
    mocker.patch.object(service, "_delete_from_xray", return_value=(False, False))

    config = SVPNConfigOut(
        id=1, file_name="conf1.conf", pub_key="PUBKEY", created_at=datetime(2026, 1, 1)
    )

    with pytest.raises(VPNConfigDeletionFailedError):
        await service.delete_user_config(tg_id=123, config=config)

    api_adapter.delete_config.assert_not_called()


@pytest.mark.asyncio
async def test_delete_user_config_known_xray_backend_skips_ssh(mocker):
    """`backend="xray"` известен заранее — SSH (Amnezia) вообще не пробуем."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    ssh_mock = mocker.patch.object(service, "_delete_from_ssh_nodes")
    mocker.patch.object(service, "_delete_from_xray", return_value=(True, False))

    config = SVPNConfigOut(
        id=1,
        file_name="loc_user_123",
        pub_key='["cfg1"]',
        backend="xray",
        node_name="sof",
        created_at=datetime(2026, 1, 1),
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is True
    ssh_mock.assert_not_called()


@pytest.mark.asyncio
async def test_delete_user_config_known_amnezia_backend_skips_xray(mocker):
    """`backend="amnezia"` известен заранее — 3x-ui вообще не пробуем."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(False, False))
    xray_mock = mocker.patch.object(service, "_delete_from_xray")

    config = SVPNConfigOut(
        id=1,
        file_name="conf1.conf",
        pub_key="PUBKEY",
        backend="amnezia",
        node_name="main",
        created_at=datetime(2026, 1, 1),
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is False
    xray_mock.assert_not_called()


@pytest.mark.asyncio
async def test_delete_user_config_passes_node_name_through(mocker):
    """Известный node_name пробрасывается в оба хелпера удаления."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)
    ssh_mock = mocker.patch.object(
        service, "_delete_from_ssh_nodes", return_value=(True, False)
    )
    mocker.patch.object(service, "_delete_from_xray")

    config = SVPNConfigOut(
        id=1,
        file_name="conf1.conf",
        pub_key="PUBKEY",
        node_name="sof",
        created_at=datetime(2026, 1, 1),
    )

    await service.delete_user_config(tg_id=123, config=config)

    ssh_mock.assert_awaited_once_with("PUBKEY", "conf1.conf", node_name="sof")


def test_group_xray_config_ids_backfilled_legacy_record():
    """Регрессия на #270: запись без `config_ids` после backfill — пропускается.

    Раньше для старых записей без `config_ids` бэкенд угадывался разбором
    `pub_key` как JSON. Миграция `1a242e081dff` заполнила `config_ids` для
    всех реальных XRay-записей, поэтому после неё запись без `config_ids`
    однозначно не XRay (WG-ключ в `pub_key`) — её нельзя спутать и не нужно
    разбирать. Этот тест проверяет оба случая одним списком конфигов: WG
    (без config_ids) пропускается, XRay (c config_ids) группируется.
    """
    configs = [
        SVPNConfigOut(
            id=1,
            file_name="wg.conf",
            pub_key="raw-wg-pubkey",
            backend="amnezia",
            created_at=datetime(2026, 1, 1),
        ),
        SVPNConfigOut(
            id=2,
            file_name="xray.conf",
            pub_key='["cfg1", "cfg2"]',
            backend="xray",
            node_name="sof",
            config_ids=["cfg1", "cfg2"],
            created_at=datetime(2026, 1, 1),
        ),
    ]

    by_node, legacy = VPNService._group_xray_config_ids(configs)

    assert by_node == {"sof": {"cfg1", "cfg2"}}
    assert legacy == set()


@pytest.mark.asyncio
async def test_delete_from_xray_no_config_ids_returns_not_found(mocker):
    """`config_ids=None` — не XRay-конфиг, ничего не удаляем и не ошибаемся.

    Регрессия на #270: раньше в этом случае код пытался разобрать `pub_key`
    как JSON. После backfill (миграция `1a242e081dff`) `config_ids=None`
    однозначно значит "не XRay" — разбирать нечего.
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    service = VPNService(api_adapter, user_adapter, xray_registry)

    deleted, had_error = await service._delete_from_xray(
        "file.conf", node_name=None, config_ids=None
    )

    assert (deleted, had_error) == (False, False)
    xray_registry.all.assert_not_called()


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_no_active_subscription(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = user_out.model_copy(update={"current_subscription": None})

    result = await service.extend_user_xray_subscription(user=user)

    assert result == []
    xray_registry.all.assert_not_called()


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_no_xray_configs(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = user_out.model_copy(
        update={
            "current_subscription": SimpleNamespace(
                is_active=True, end_date=datetime(2999, 1, 1)
            ),
            "vpn_configs": [
                SVPNConfigOut(
                    id=1,
                    file_name="conf1.conf",
                    pub_key="raw-wg-pubkey",
                    created_at=datetime(2026, 1, 1),
                )
            ],
        }
    )

    result = await service.extend_user_xray_subscription(user=user)

    assert result == []
    xray_registry.all.assert_not_called()


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_success(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_adapter.extend_config.return_value = ["cfg1", "cfg2"]
    xray_registry = mocker.Mock()
    xray_registry.all.return_value = [xray_adapter]

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = user_out.model_copy(
        update={
            "telegram_id": 123,
            "current_subscription": SimpleNamespace(
                is_active=True, end_date=datetime(2999, 1, 1)
            ),
            "vpn_configs": [
                SVPNConfigOut(
                    id=1,
                    file_name="loc_user_123",
                    pub_key='["cfg1", "cfg2"]',
                    backend="xray",
                    config_ids=["cfg1", "cfg2"],
                    created_at=datetime(2026, 1, 1),
                )
            ],
        }
    )

    result = await service.extend_user_xray_subscription(user=user)

    assert set(result) == {"cfg1", "cfg2"}
    xray_adapter.extend_config.assert_awaited_once()
    called_kwargs = xray_adapter.extend_config.await_args.kwargs
    assert set(called_kwargs["config_ids"]) == {"cfg1", "cfg2"}
    # #317: передаётся тот же абсолютный момент, что в подписке, без
    # округления до целых суток.
    assert called_kwargs["expires_at"].replace(tzinfo=None) == datetime(2999, 1, 1)


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_less_than_a_day_left_still_extends(
    mocker, user_out
):
    """#317: остаток меньше суток больше не схлопывается в "нечего продлевать".

    Раньше `days_left = (end - now).days` давало 0 при остатке 5 часов, и
    весь вызов пропускался — панель получала срок короче оплаченного на
    сутки. Теперь передаётся точный момент `end`, и продление происходит.
    """
    from bot.core.config import settings_bot

    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_adapter.extend_config.return_value = ["cfg1"]
    xray_registry = mocker.Mock()
    xray_registry.all.return_value = [xray_adapter]

    service = VPNService(api_adapter, user_adapter, xray_registry)

    end_date = datetime.now(settings_bot.core.tzinfo).replace(tzinfo=None) + timedelta(
        hours=5
    )
    user = user_out.model_copy(
        update={
            "telegram_id": 123,
            "current_subscription": SimpleNamespace(is_active=True, end_date=end_date),
            "vpn_configs": [
                SVPNConfigOut(
                    id=1,
                    file_name="loc_user_123",
                    pub_key='["cfg1"]',
                    backend="xray",
                    config_ids=["cfg1"],
                    created_at=datetime(2026, 1, 1),
                )
            ],
        }
    )

    result = await service.extend_user_xray_subscription(user=user)

    assert result == ["cfg1"]
    xray_adapter.extend_config.assert_awaited_once()
    called_kwargs = xray_adapter.extend_config.await_args.kwargs
    assert called_kwargs["expires_at"].replace(tzinfo=None) == end_date


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_unlimited_snaps_expiry(mocker, user_out):
    """#296: бессрочная подписка (end_date=None) снимает срок у конфигов
    через set_unlimited_config, а не пропускается как "нечего продлевать".
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_adapter.set_unlimited_config.return_value = ["cfg1", "cfg2"]
    xray_registry = mocker.Mock()
    xray_registry.all.return_value = [xray_adapter]

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = user_out.model_copy(
        update={
            "telegram_id": 123,
            "current_subscription": SimpleNamespace(is_active=True, end_date=None),
            "vpn_configs": [
                SVPNConfigOut(
                    id=1,
                    file_name="loc_user_123",
                    pub_key='["cfg1", "cfg2"]',
                    backend="xray",
                    config_ids=["cfg1", "cfg2"],
                    created_at=datetime(2026, 1, 1),
                )
            ],
        }
    )

    result = await service.extend_user_xray_subscription(user=user)

    assert set(result) == {"cfg1", "cfg2"}
    xray_adapter.set_unlimited_config.assert_awaited_once()
    xray_adapter.extend_config.assert_not_called()
    called_kwargs = xray_adapter.set_unlimited_config.await_args.kwargs
    assert set(called_kwargs["config_ids"]) == {"cfg1", "cfg2"}


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_direct_node_lookup(mocker, user_out):
    """node_name известен — идём сразу на нужную ноду, без перебора всех."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_adapter.extend_config.return_value = ["cfg1", "cfg2"]
    xray_registry = mocker.Mock()
    xray_registry.get_optional.return_value = xray_adapter

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = user_out.model_copy(
        update={
            "telegram_id": 123,
            "current_subscription": SimpleNamespace(
                is_active=True, end_date=datetime(2999, 1, 1)
            ),
            "vpn_configs": [
                SVPNConfigOut(
                    id=1,
                    file_name="loc_user_123",
                    pub_key='["cfg1", "cfg2"]',
                    backend="xray",
                    node_name="sof",
                    config_ids=["cfg1", "cfg2"],
                    created_at=datetime(2026, 1, 1),
                )
            ],
        }
    )

    result = await service.extend_user_xray_subscription(user=user)

    assert set(result) == {"cfg1", "cfg2"}
    xray_registry.get_optional.assert_called_once_with("sof")
    xray_registry.all.assert_not_called()


@pytest.mark.asyncio
async def test_extend_user_xray_subscription_not_found_anywhere_raises(
    mocker, user_out
):
    from bot.vpn.utils.x_ray_exceptions import ThreeXUIConfigNotFoundError

    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    xray_adapter = mocker.AsyncMock()
    xray_adapter.extend_config.side_effect = ThreeXUIConfigNotFoundError(
        config_ids=["cfg1"]
    )
    xray_registry = mocker.Mock()
    xray_registry.all.return_value = [xray_adapter]

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = user_out.model_copy(
        update={
            "current_subscription": SimpleNamespace(
                is_active=True, end_date=datetime(2999, 1, 1)
            ),
            "vpn_configs": [
                SVPNConfigOut(
                    id=1,
                    file_name="loc_user_123",
                    pub_key='["cfg1"]',
                    backend="xray",
                    config_ids=["cfg1"],
                    created_at=datetime(2026, 1, 1),
                )
            ],
        }
    )

    with pytest.raises(ThreeXUIConfigNotFoundError):
        await service.extend_user_xray_subscription(user=user)


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_success(mocker, tg_user):
    """Активная подписка и успешный ответ панели -> возвращается subscription_url, конфиг сохранён в БД."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    mocker.patch.object(
        service,
        "_require_active_subscription",
        return_value=(user, user.current_subscription),
    )

    remnawave.add_new_config.return_value = ({"remnawave": ["42"]}, "https://sub/x")

    url = await service.generate_remnawave_subscription(tg_user=tg_user)

    assert url == "https://sub/x"
    api_adapter.add_config.assert_awaited_once_with(
        tg_id=123,
        file_name="42",
        pub_key="https://sub/x",
        node_name=None,
        backend=VPNBackend.REMNAWAVE,
        protocol=VPNProtocol.REMNAWAVE_SUB,
        config_ids=["42"],
    )


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_not_configured_raises(mocker, tg_user):
    """remnawave=None у сервиса -> AppError, лимиты/регистрация пользователя не проверяются."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    spy = mocker.patch.object(service, "_limit_and_user_inf", mocker.AsyncMock())

    with pytest.raises(AppError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_no_subscription_raises(mocker, tg_user):
    """_require_active_subscription поднял SubscriptionNotFoundError -> generate пробрасывает его, add_new_config не вызывается.

    Сама логика "нет подписки / неактивна / истекла" теперь живёт в
    `_require_active_subscription` и покрыта отдельными тестами на этот
    метод — здесь проверяем только то, что `generate_remnawave_subscription`
    корректно делегирует валидацию и ничего не глушит.
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    mocker.patch.object(
        service,
        "_require_active_subscription",
        side_effect=SubscriptionNotFoundError(tg_id=tg_user.id),
    )

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    remnawave.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_inactive_subscription_raises(
    mocker, tg_user
):
    """_require_active_subscription поднял SubscriptionNotFoundError (неактивная подписка) -> generate пробрасывает его."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    mocker.patch.object(
        service,
        "_require_active_subscription",
        side_effect=SubscriptionNotFoundError(tg_id=tg_user.id),
    )

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    remnawave.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_expired_end_date_raises(mocker, tg_user):
    """_require_active_subscription поднял SubscriptionNotFoundError (истёкшая подписка) -> generate пробрасывает его."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    mocker.patch.object(
        service,
        "_require_active_subscription",
        side_effect=SubscriptionNotFoundError(tg_id=tg_user.id),
    )

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    remnawave.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_defaults_sub_type_to_standard(
    mocker, tg_user
):
    """sub.type is None -> в add_new_config уходит sub_type='standard'."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type=None,
    )
    mocker.patch.object(
        service,
        "_require_active_subscription",
        return_value=(user, user.current_subscription),
    )

    remnawave.add_new_config.return_value = ({"remnawave": ["42"]}, "https://sub/x")

    await service.generate_remnawave_subscription(tg_user=tg_user)

    assert remnawave.add_new_config.call_args.kwargs["sub_type"] == "standard"


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_empty_config_ids_raises(mocker, tg_user):
    """add_new_config вернул пустой список id -> RuntimeError, add_config не вызывается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    mocker.patch.object(
        service,
        "_require_active_subscription",
        return_value=(user, user.current_subscription),
    )

    remnawave.add_new_config.return_value = ({"remnawave": []}, "https://sub/x")

    with pytest.raises(RuntimeError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    api_adapter.add_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_db_error_rolls_back_panel_user(
    mocker, tg_user
):
    """Ошибка сохранения конфига в БД -> исключение пробрасывается, панельный юзер удаляется по каждому config_id."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    mocker.patch.object(
        service,
        "_require_active_subscription",
        return_value=(user, user.current_subscription),
    )

    remnawave.add_new_config.return_value = (
        {"remnawave": ["42", "43"]},
        "https://sub/x",
    )
    api_adapter.add_config.side_effect = APIClientError(
        ErrorDetail(code="db_error", message="DB error")
    )

    with pytest.raises(APIClientError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    remnawave.delete_config.assert_any_await(config_id="42")
    remnawave.delete_config.assert_any_await(config_id="43")
    assert remnawave.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_require_active_subscription_active_returns_user_and_sub_without_limit_check(
    mocker, tg_user
):
    """Активная не истёкшая подписка -> (user, sub), check_limit вообще не вызывается (суть #373)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=tg_user.id)
    user.username = tg_user.username
    user.first_name = tg_user.first_name
    user.last_name = tg_user.last_name
    sub = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    user.current_subscription = sub
    user_adapter.register.return_value = (user, False)

    result_user, result_sub = await service._require_active_subscription(tg_user)

    assert result_user is user
    assert result_sub is sub
    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_require_active_subscription_can_add_false_does_not_block(
    mocker, tg_user
):
    """can_add=False в check_limit никак не влияет: метод всё равно отдаёт подписку, check_limit не вызван."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=tg_user.id)
    user.username = tg_user.username
    user.first_name = tg_user.first_name
    user.last_name = tg_user.last_name
    sub = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    user.current_subscription = sub
    user_adapter.register.return_value = (user, False)

    # Даже если лимит слотов забит до отказа, он не должен иметь значения —
    # панельная выдача не завязана на check_limit.
    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=False,
        limit=1,
        current=1,
    )

    result_user, result_sub = await service._require_active_subscription(tg_user)

    assert result_user is user
    assert result_sub is sub
    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_require_active_subscription_no_subscription_raises(mocker, tg_user):
    """current_subscription is None -> SubscriptionNotFoundError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=tg_user.id)
    user.username = tg_user.username
    user.first_name = tg_user.first_name
    user.last_name = tg_user.last_name
    user.current_subscription = None
    user_adapter.register.return_value = (user, False)

    with pytest.raises(SubscriptionNotFoundError):
        await service._require_active_subscription(tg_user)

    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_require_active_subscription_inactive_raises(mocker, tg_user):
    """current_subscription.is_active=False -> SubscriptionNotFoundError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=tg_user.id)
    user.username = tg_user.username
    user.first_name = tg_user.first_name
    user.last_name = tg_user.last_name
    user.current_subscription = SimpleNamespace(
        is_active=False,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    user_adapter.register.return_value = (user, False)

    with pytest.raises(SubscriptionNotFoundError):
        await service._require_active_subscription(tg_user)

    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_require_active_subscription_expired_end_date_raises(mocker, tg_user):
    """is_active=True, но end_date в прошлом (tz-aware) -> SubscriptionNotFoundError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=tg_user.id)
    user.username = tg_user.username
    user.first_name = tg_user.first_name
    user.last_name = tg_user.last_name
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) - timedelta(days=1),
        type="standard",
    )
    user_adapter.register.return_value = (user, False)

    with pytest.raises(SubscriptionNotFoundError):
        await service._require_active_subscription(tg_user)

    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_sync_remnawave_tier_single_config(mocker):
    """Один remnawave-конфиг с одним config_id -> set_tier вызван один раз с его тарифом."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type="premium")
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "premium")


@pytest.mark.asyncio
async def test_sync_remnawave_tier_multiple_config_ids(mocker):
    """Несколько config_ids в одном конфиге -> set_tier вызван по разу на каждый id."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type="premium")
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42", "43"]),
    ]

    await service.sync_remnawave_tier(user=user)

    assert remnawave.set_tier.await_count == 2
    remnawave.set_tier.assert_any_await("42", "premium")
    remnawave.set_tier.assert_any_await("43", "premium")


@pytest.mark.asyncio
async def test_sync_remnawave_tier_skips_non_remnawave_configs(mocker):
    """Смешанные конфиги -> set_tier только для remnawave, xray-конфиг пропускается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type="premium")
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
        mocker.Mock(backend=VPNBackend.XRAY, config_ids=["99"]),
    ]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "premium")


@pytest.mark.asyncio
async def test_sync_remnawave_tier_disabled_integration_is_noop(mocker):
    """remnawave=None у сервиса -> ничего не падает, set_tier не вызывается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type="premium")
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    await service.sync_remnawave_tier(user=user)


@pytest.mark.asyncio
async def test_sync_remnawave_tier_no_subscription_is_noop(mocker):
    """current_subscription=None -> no-op, set_tier не вызывается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = None
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_remnawave_tier_defaults_type_to_standard(mocker):
    """sub.type=None -> set_tier вызван с sub_type='standard'."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type=None)
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "standard")


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_dated_end_extends_config(mocker):
    """Активная подписка с датой окончания в будущем -> extend_config вызван с этим end."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.extend_config.return_value = ["42"]

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    end = datetime(2999, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_remnawave_subscription(user=user)

    assert result == ["42"]
    remnawave.extend_config.assert_awaited_once_with(["42"], end)
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_unlimited_sets_unlimited(mocker):
    """Бессрочная подписка (end_date=None) -> set_unlimited_config, extend_config не вызывается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.set_unlimited_config.return_value = ["42"]

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=None, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_remnawave_subscription(user=user)

    assert result == ["42"]
    remnawave.set_unlimited_config.assert_awaited_once_with(["42"])
    remnawave.extend_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_disabled_integration_is_noop(mocker):
    """remnawave=None у сервиса -> [], без обращений к панели."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=None, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_remnawave_subscription(user=user)

    assert result == []


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_no_active_subscription_is_noop(
    mocker,
):
    """current_subscription=None или is_active=False -> [], без вызовов панели."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    user_no_sub = mocker.Mock(telegram_id=123)
    user_no_sub.current_subscription = None
    user_no_sub.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    user_inactive = mocker.Mock(telegram_id=123)
    user_inactive.current_subscription = SimpleNamespace(
        is_active=False, end_date=None, type="premium"
    )
    user_inactive.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    assert await service.extend_user_remnawave_subscription(user=user_no_sub) == []
    assert await service.extend_user_remnawave_subscription(user=user_inactive) == []
    remnawave.extend_config.assert_not_awaited()
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_expired_end_date_is_noop(mocker):
    """end_date уже в прошлом -> [], без вызовов панели (подписка фактически истекла)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    end = datetime(2000, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_remnawave_subscription(user=user)

    assert result == []
    remnawave.extend_config.assert_not_awaited()
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_only_non_remnawave_configs_is_noop(
    mocker,
):
    """Только xray/amnezia-конфиги -> [], без вызовов панели Remnawave."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    end = datetime(2999, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.XRAY, config_ids=["99"]),
        mocker.Mock(backend=VPNBackend.AMNEZIA, config_ids=None),
    ]

    result = await service.extend_user_remnawave_subscription(user=user)

    assert result == []
    remnawave.extend_config.assert_not_awaited()
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_remnawave_subscription_multiple_configs_merge_ids(mocker):
    """Несколько remnawave-конфигов -> их config_ids склеены в один список на вызов."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.extend_config.return_value = ["42", "43", "44"]

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    end = datetime(2999, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42", "43"]),
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["44"]),
    ]

    result = await service.extend_user_remnawave_subscription(user=user)

    assert result == ["42", "43", "44"]
    remnawave.extend_config.assert_awaited_once_with(["42", "43", "44"], end)


@pytest.mark.asyncio
async def test_delete_from_remnawave_all_deleted_returns_true(mocker):
    """Все config_ids удалены на панели -> True, delete_config вызван на каждый id."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.return_value = True

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service._delete_from_remnawave(config)

    assert result is True
    remnawave.delete_config.assert_any_await(config_id="42")
    remnawave.delete_config.assert_any_await(config_id="43")
    assert remnawave.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_delete_from_remnawave_none_found_returns_false(mocker):
    """Все config_ids вернули False (уже нет на панели) -> False."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.return_value = False

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service._delete_from_remnawave(config)

    assert result is False


@pytest.mark.asyncio
async def test_delete_from_remnawave_disabled_integration_raises(mocker):
    """remnawave=None -> VPNConfigDeletionFailedError (удаление не подтверждено)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()

    service = VPNService(api_adapter, user_adapter, xray_registry)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42"],
        created_at=datetime(2026, 1, 1),
    )

    with pytest.raises(VPNConfigDeletionFailedError):
        await service._delete_from_remnawave(config)


@pytest.mark.asyncio
async def test_delete_from_remnawave_one_panel_error_rest_not_deleted_raises(mocker):
    """Один delete_config кинул PanelError, остальные не удалили -> VPNConfigDeletionFailedError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.side_effect = [PanelError("boom"), False]

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    with pytest.raises(VPNConfigDeletionFailedError):
        await service._delete_from_remnawave(config)


@pytest.mark.asyncio
async def test_delete_from_remnawave_one_deleted_other_panel_error_returns_true(
    mocker,
):
    """Один удалён (True), другой кинул PanelError -> True, ошибка не поднимается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.side_effect = [True, PanelError("boom")]

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service._delete_from_remnawave(config)

    assert result is True


@pytest.mark.asyncio
async def test_revoke_config_access_remnawave_routes_to_remnawave_only(mocker):
    """backend=REMNAWAVE -> удаление через remnawave.delete_config, 3x-ui не трогаем."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.return_value = True

    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service.revoke_config_access(config)

    assert result is True
    remnawave.delete_config.assert_awaited_once_with(config_id="42")
    xray_registry.get_optional.assert_not_called()
    xray_registry.all.assert_not_called()


def _service_for_tier(mocker):
    """Собирает VPNService с моками — для тестов выбора тира Remnawave."""
    return VPNService(
        mocker.AsyncMock(), mocker.AsyncMock(), mocker.Mock(), mocker.AsyncMock()
    )


def test_remnawave_tier_admin_returns_admin(mocker, monkeypatch):
    """tg_id в admin_ids -> тир 'admin' независимо от типа подписки."""
    service = _service_for_tier(mocker)
    monkeypatch.setattr(settings_bot.core, "admin_ids", {999})

    assert service._remnawave_tier(999, SimpleNamespace(type="premium")) == "admin"


def test_remnawave_tier_non_admin_uses_subscription_type(mocker, monkeypatch):
    """tg_id не админ -> тир из подписки."""
    service = _service_for_tier(mocker)
    monkeypatch.setattr(settings_bot.core, "admin_ids", {999})

    assert service._remnawave_tier(123, SimpleNamespace(type="premium")) == "premium"


def test_remnawave_tier_non_admin_none_type_defaults_standard(mocker, monkeypatch):
    """Не админ, type=None -> 'standard'."""
    service = _service_for_tier(mocker)
    monkeypatch.setattr(settings_bot.core, "admin_ids", {999})

    assert service._remnawave_tier(123, SimpleNamespace(type=None)) == "standard"


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_admin_uses_admin_tier(
    mocker, tg_user, monkeypatch
):
    """Админ -> add_new_config получает sub_type='admin' (admin-squad), не тариф подписки."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    xray_registry = mocker.Mock()
    remnawave = mocker.AsyncMock()
    service = VPNService(api_adapter, user_adapter, xray_registry, remnawave)

    monkeypatch.setattr(settings_bot.core, "admin_ids", {tg_user.id})
    user = mocker.Mock(telegram_id=tg_user.id)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="premium",
    )
    mocker.patch.object(
        service,
        "_require_active_subscription",
        return_value=(user, user.current_subscription),
    )
    remnawave.add_new_config.return_value = ({"remnawave": ["42"]}, "https://sub/x")

    await service.generate_remnawave_subscription(tg_user=tg_user)

    assert remnawave.add_new_config.await_args.kwargs["sub_type"] == "admin"


@pytest.mark.asyncio
async def test_sync_remnawave_tier_admin_uses_admin_tier(mocker, monkeypatch):
    """Админ -> set_tier получает 'admin', а не тариф подписки."""
    remnawave = mocker.AsyncMock()
    service = VPNService(
        mocker.AsyncMock(), mocker.AsyncMock(), mocker.Mock(), remnawave
    )
    monkeypatch.setattr(settings_bot.core, "admin_ids", {777})

    user = mocker.Mock(telegram_id=777)
    user.current_subscription = SimpleNamespace(
        type="premium", is_active=True, end_date=None
    )
    user.vpn_configs = [mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"])]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "admin")
