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
from bot.core.config import SUBSCRIPTION_TIERS, AwgrSettings, VPNNode, settings_bot
from bot.users.schemas import SVPNConfigOut
from bot.vpn.schemas import (
    SVPNCheckLimitResponse,
)
from bot.vpn.services import VPNService
from bot.vpn.utils.amnezia_exceptions import AmneziaSSHError
from bot.vpn.utils.awgr.adapter import AwgRouterAdapter
from bot.vpn.utils.awgr.exceptions import AwgrClientNotFoundError
from bot.vpn.utils.awgr.schemas import AwgrClientConfig
from shared.enums.vpn_enum import VPNBackend, VPNProtocol
from shared.vpn.locations import RU_AUTO_NODE

pytestmark = pytest.mark.vpn


@pytest.mark.asyncio
async def test_generate_user_config_success(mocker, user_out):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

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

    # Лимит спрашивается по telegram_id уже зарегистрированного пользователя
    # из api/, а не по сырому id из события Telegram (значения совпадают в
    # проде, в тесте фикстура user_out задаёт свой).
    api_adapter.check_limit.assert_awaited_once_with(tg_id=user_out.telegram_id)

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
    service = VPNService(api_adapter, user_adapter)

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
    service = VPNService(api_adapter, user_adapter)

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

    service = VPNService(api_adapter, user_adapter)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(True, False))

    config = SVPNConfigOut(
        id=1, file_name="conf1.conf", pub_key="PUBKEY", created_at=datetime(2026, 1, 1)
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is True
    api_adapter.delete_config.assert_awaited_once_with(
        file_name="conf1.conf", pub_key="PUBKEY", tg_id=123
    )


@pytest.mark.asyncio
async def test_delete_user_config_not_found_anywhere_still_cleans_db(mocker):
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(False, False))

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

    service = VPNService(api_adapter, user_adapter)
    mocker.patch.object(service, "_delete_from_ssh_nodes", return_value=(False, True))

    config = SVPNConfigOut(
        id=1, file_name="conf1.conf", pub_key="PUBKEY", created_at=datetime(2026, 1, 1)
    )

    with pytest.raises(VPNConfigDeletionFailedError):
        await service.delete_user_config(tg_id=123, config=config)

    api_adapter.delete_config.assert_not_called()


@pytest.mark.asyncio
async def test_delete_user_config_amnezia_backend_goes_via_ssh(mocker):
    """`backend="amnezia"` -> удаление идёт по SSH, а не через панель Remnawave."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)
    ssh_mock = mocker.patch.object(
        service, "_delete_from_ssh_nodes", return_value=(True, False)
    )

    config = SVPNConfigOut(
        id=1,
        file_name="conf1.conf",
        pub_key="PUBKEY",
        backend="amnezia",
        node_name="main",
        created_at=datetime(2026, 1, 1),
    )

    result = await service.delete_user_config(tg_id=123, config=config)

    assert result is True
    ssh_mock.assert_awaited_once_with("PUBKEY", "conf1.conf", node_name="main")


@pytest.mark.asyncio
async def test_delete_user_config_passes_node_name_through(mocker):
    """Известный node_name пробрасывается в хелпер удаления по SSH."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)
    ssh_mock = mocker.patch.object(
        service, "_delete_from_ssh_nodes", return_value=(True, False)
    )

    config = SVPNConfigOut(
        id=1,
        file_name="conf1.conf",
        pub_key="PUBKEY",
        node_name="sof",
        created_at=datetime(2026, 1, 1),
    )

    await service.delete_user_config(tg_id=123, config=config)

    ssh_mock.assert_awaited_once_with("PUBKEY", "conf1.conf", node_name="sof")


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_success(mocker, tg_user):
    """Активная подписка и успешный ответ панели -> возвращается subscription_url, конфиг сохранён в БД."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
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
        protocol="vless_reality_tcp,vless_reality_xhttp",
        config_ids=["42"],
    )


def test_remnawave_protocols_joins_configured_set():
    """Протокол пишется набором из `[remnawave] protocols` через запятую (#442)."""
    from bot.core.config import settings_bot
    from bot.vpn.services import VPNService

    expected = ",".join(p.value for p in settings_bot.remnawave.protocols)

    assert VPNService._remnawave_protocols() == expected
    assert "vless_reality_tcp" in expected


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_not_configured_raises(mocker, tg_user):
    """remnawave=None у сервиса -> AppError, лимиты/регистрация пользователя не проверяются."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

    spy = mocker.patch.object(service, "_limit_and_user_inf", mocker.AsyncMock())

    with pytest.raises(AppError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_no_subscription_raises(mocker, tg_user):
    """_require_slot_and_subscription поднял SubscriptionNotFoundError -> generate пробрасывает его, add_new_config не вызывается.

    Сама логика "нет подписки / неактивна / истекла" теперь живёт в
    `_require_slot_and_subscription` и покрыта отдельными тестами на этот
    метод — здесь проверяем только то, что `generate_remnawave_subscription`
    корректно делегирует валидацию и ничего не глушит.
    """
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
        side_effect=SubscriptionNotFoundError(tg_id=tg_user.id),
    )

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    remnawave.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_inactive_subscription_raises(
    mocker, tg_user
):
    """_require_slot_and_subscription поднял SubscriptionNotFoundError (неактивная подписка) -> generate пробрасывает его."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
        side_effect=SubscriptionNotFoundError(tg_id=tg_user.id),
    )

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_remnawave_subscription(tg_user=tg_user)

    remnawave.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_remnawave_subscription_expired_end_date_raises(mocker, tg_user):
    """_require_slot_and_subscription поднял SubscriptionNotFoundError (истёкшая подписка) -> generate пробрасывает его."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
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
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type=None,
    )
    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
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
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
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
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="standard",
    )
    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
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
async def test_require_slot_and_subscription_active_returns_user_and_sub(
    mocker, tg_user
):
    """Активная не истёкшая подписка и свободный слот -> (user, sub)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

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

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=True, limit=10, current=1
    )

    result_user, result_sub = await service._require_slot_and_subscription(tg_user)

    assert result_user is user
    assert result_sub is sub
    api_adapter.check_limit.assert_awaited_once()


@pytest.mark.asyncio
async def test_require_slot_and_subscription_limit_reached_blocks(mocker, tg_user):
    """Забитый лимит слотов блокирует и панельную выдачу — обход снят (#426)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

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

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=False,
        limit=1,
        current=1,
    )

    with pytest.raises(VPNLimitError):
        await service._require_slot_and_subscription(tg_user)

    api_adapter.check_limit.assert_awaited_once()


@pytest.mark.asyncio
async def test_require_slot_and_subscription_no_subscription_raises(mocker, tg_user):
    """current_subscription is None -> SubscriptionNotFoundError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

    user = mocker.Mock(telegram_id=tg_user.id)
    user.username = tg_user.username
    user.first_name = tg_user.first_name
    user.last_name = tg_user.last_name
    user.current_subscription = None
    user_adapter.register.return_value = (user, False)

    with pytest.raises(SubscriptionNotFoundError):
        await service._require_slot_and_subscription(tg_user)

    # Подписка проверяется раньше слота: причина отказа не должна зависеть
    # от того, какой гейт сработал первым (#426).
    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_require_slot_and_subscription_inactive_raises(mocker, tg_user):
    """current_subscription.is_active=False -> SubscriptionNotFoundError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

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
        await service._require_slot_and_subscription(tg_user)

    # Подписка проверяется раньше слота: причина отказа не должна зависеть
    # от того, какой гейт сработал первым (#426).
    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_require_slot_and_subscription_expired_end_date_raises(mocker, tg_user):
    """is_active=True, но end_date в прошлом (tz-aware) -> SubscriptionNotFoundError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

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
        await service._require_slot_and_subscription(tg_user)

    # Подписка проверяется раньше слота: причина отказа не должна зависеть
    # от того, какой гейт сработал первым (#426).
    api_adapter.check_limit.assert_not_called()


@pytest.mark.asyncio
async def test_sync_remnawave_tier_single_config(mocker):
    """Один remnawave-конфиг с одним config_id -> set_tier вызван один раз с его тарифом."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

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
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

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
    """Смешанные конфиги -> set_tier только для remnawave, amnezia-конфиг пропускается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type="premium")
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
        mocker.Mock(backend=VPNBackend.AMNEZIA, config_ids=["99"]),
    ]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "premium")


@pytest.mark.asyncio
async def test_sync_remnawave_tier_disabled_integration_is_noop(mocker):
    """remnawave=None у сервиса -> ничего не падает, set_tier не вызывается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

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
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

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
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(type=None)
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "standard")


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_dated_end_extends_config(mocker):
    """Активная подписка с датой окончания в будущем -> extend_config вызван с этим end."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.extend_config.return_value = ["42"]

    service = VPNService(api_adapter, user_adapter, remnawave)

    end = datetime(2999, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_panel_subscriptions(user=user)

    assert result == ["42"]
    remnawave.extend_config.assert_awaited_once_with(["42"], end)
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_unlimited_sets_unlimited(mocker):
    """Бессрочная подписка (end_date=None) -> set_unlimited_config, extend_config не вызывается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.set_unlimited_config.return_value = ["42"]

    service = VPNService(api_adapter, user_adapter, remnawave)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=None, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_panel_subscriptions(user=user)

    assert result == ["42"]
    remnawave.set_unlimited_config.assert_awaited_once_with(["42"])
    remnawave.extend_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_disabled_integration_is_noop(mocker):
    """remnawave=None у сервиса -> [], без обращений к панели."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=None, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_panel_subscriptions(user=user)

    assert result == []


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_no_active_subscription_is_noop(
    mocker,
):
    """current_subscription=None или is_active=False -> [], без вызовов панели."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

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

    assert await service.extend_user_panel_subscriptions(user=user_no_sub) == []
    assert await service.extend_user_panel_subscriptions(user=user_inactive) == []
    remnawave.extend_config.assert_not_awaited()
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_expired_end_date_is_noop(mocker):
    """end_date уже в прошлом -> [], без вызовов панели (подписка фактически истекла)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    end = datetime(2000, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"]),
    ]

    result = await service.extend_user_panel_subscriptions(user=user)

    assert result == []
    remnawave.extend_config.assert_not_awaited()
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_only_non_remnawave_configs_is_noop(
    mocker,
):
    """Только amnezia-конфиги -> [], без вызовов панели Remnawave."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter, remnawave)

    end = datetime(2999, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.AMNEZIA, config_ids=["99"]),
        mocker.Mock(backend=VPNBackend.AMNEZIA, config_ids=None),
    ]

    result = await service.extend_user_panel_subscriptions(user=user)

    assert result == []
    remnawave.extend_config.assert_not_awaited()
    remnawave.set_unlimited_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_extend_user_panel_subscriptions_multiple_configs_merge_ids(mocker):
    """Несколько remnawave-конфигов -> их config_ids склеены в один список на вызов."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.extend_config.return_value = ["42", "43", "44"]

    service = VPNService(api_adapter, user_adapter, remnawave)

    end = datetime(2999, 1, 1, tzinfo=settings_bot.core.tzinfo)
    user = mocker.Mock(telegram_id=123)
    user.current_subscription = SimpleNamespace(
        is_active=True, end_date=end, type="premium"
    )
    user.vpn_configs = [
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42", "43"]),
        mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["44"]),
    ]

    result = await service.extend_user_panel_subscriptions(user=user)

    assert result == ["42", "43", "44"]
    remnawave.extend_config.assert_awaited_once_with(["42", "43", "44"], end)


@pytest.mark.asyncio
async def test_delete_from_panel_all_deleted_returns_true(mocker):
    """Все config_ids удалены на панели -> True, delete_config вызван на каждый id."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.return_value = True

    service = VPNService(api_adapter, user_adapter, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service._delete_from_panel(config)

    assert result is True
    remnawave.delete_config.assert_any_await(config_id="42")
    remnawave.delete_config.assert_any_await(config_id="43")
    assert remnawave.delete_config.await_count == 2


@pytest.mark.asyncio
async def test_delete_from_panel_none_found_returns_false(mocker):
    """Все config_ids вернули False (уже нет на панели) -> False."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.return_value = False

    service = VPNService(api_adapter, user_adapter, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service._delete_from_panel(config)

    assert result is False


@pytest.mark.asyncio
async def test_delete_from_panel_disabled_integration_raises(mocker):
    """remnawave=None -> VPNConfigDeletionFailedError (удаление не подтверждено)."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()

    service = VPNService(api_adapter, user_adapter)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42"],
        created_at=datetime(2026, 1, 1),
    )

    with pytest.raises(VPNConfigDeletionFailedError):
        await service._delete_from_panel(config)


@pytest.mark.asyncio
async def test_delete_from_panel_one_panel_error_rest_not_deleted_raises(mocker):
    """Один delete_config кинул PanelError, остальные не удалили -> VPNConfigDeletionFailedError."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.side_effect = [PanelError("boom"), False]

    service = VPNService(api_adapter, user_adapter, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    with pytest.raises(VPNConfigDeletionFailedError):
        await service._delete_from_panel(config)


@pytest.mark.asyncio
async def test_delete_from_panel_one_deleted_other_panel_error_returns_true(
    mocker,
):
    """Один удалён (True), другой кинул PanelError -> True, ошибка не поднимается."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.side_effect = [True, PanelError("boom")]

    service = VPNService(api_adapter, user_adapter, remnawave)

    config = SVPNConfigOut(
        id=1,
        file_name="rw_user_123",
        pub_key="https://sub/x",
        backend=VPNBackend.REMNAWAVE,
        config_ids=["42", "43"],
        created_at=datetime(2026, 1, 1),
    )

    result = await service._delete_from_panel(config)

    assert result is True


@pytest.mark.asyncio
async def test_revoke_config_access_remnawave_routes_to_remnawave_only(mocker):
    """backend=REMNAWAVE -> удаление через remnawave.delete_config, SSH не трогаем."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    remnawave = mocker.AsyncMock()
    remnawave.delete_config.return_value = True

    service = VPNService(api_adapter, user_adapter, remnawave)
    ssh_mock = mocker.patch.object(service, "_delete_from_ssh_nodes")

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
    ssh_mock.assert_not_called()


def _service_for_tier(mocker):
    """Собирает VPNService с моками — для тестов выбора тира Remnawave."""
    return VPNService(mocker.AsyncMock(), mocker.AsyncMock(), mocker.AsyncMock())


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
    remnawave = mocker.AsyncMock()
    service = VPNService(api_adapter, user_adapter, remnawave)

    monkeypatch.setattr(settings_bot.core, "admin_ids", {tg_user.id})
    user = mocker.Mock(telegram_id=tg_user.id)
    user.current_subscription = SimpleNamespace(
        is_active=True,
        end_date=datetime.now(settings_bot.core.tzinfo) + timedelta(days=5),
        type="premium",
    )
    mocker.patch.object(
        service,
        "_require_slot_and_subscription",
        return_value=(user, user.current_subscription),
    )
    remnawave.add_new_config.return_value = ({"remnawave": ["42"]}, "https://sub/x")

    await service.generate_remnawave_subscription(tg_user=tg_user)

    assert remnawave.add_new_config.await_args.kwargs["sub_type"] == "admin"


@pytest.mark.asyncio
async def test_sync_remnawave_tier_admin_uses_admin_tier(mocker, monkeypatch):
    """Админ -> set_tier получает 'admin', а не тариф подписки."""
    remnawave = mocker.AsyncMock()
    service = VPNService(mocker.AsyncMock(), mocker.AsyncMock(), remnawave)
    monkeypatch.setattr(settings_bot.core, "admin_ids", {777})

    user = mocker.Mock(telegram_id=777)
    user.current_subscription = SimpleNamespace(
        type="premium", is_active=True, end_date=None
    )
    user.vpn_configs = [mocker.Mock(backend=VPNBackend.REMNAWAVE, config_ids=["42"])]

    await service.sync_remnawave_tier(user=user)

    remnawave.set_tier.assert_awaited_once_with("42", "admin")


# --- каскадная выдача локации через панель AWG-Router ----------------------


def _cascade_node() -> SimpleNamespace:
    """Нода-локация, выдача которой идёт каскадом."""
    return SimpleNamespace(
        host="vps01.example",
        username="boris01",
        container="amnezia-awg2",
        use_local=False,
        location_prefix="DE",
        protocol_version="v3",
        cascade_exit="GERMANY",
    )


CASCADE_ENTRY_NODE = "cascade_entry"


def _awgr_settings() -> AwgrSettings:
    """Настройки панели с группами выходов по тарифам (как в develop-конфиге)."""
    return AwgrSettings(
        api_url="panel.example",
        enabled=True,
        password="pw",
        client_host="ru.example",
        entry_node=CASCADE_ENTRY_NODE,
        tier_exits={"standard": ["GERMANY"], "premium": ["GERMANY", "SOFIA"]},
        tier_map={t: "standard" for t in SUBSCRIPTION_TIERS} | {"premium": "premium"},
    )


def _cascade_service(mocker, user_out, *, can_add: bool = True):
    """VPNService с замоканной панелью каскада и подписанным пользователем."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    awgr = mocker.AsyncMock(spec=AwgRouterAdapter)

    api_adapter.check_limit.return_value = SVPNCheckLimitResponse(
        can_add=can_add, limit=5, current=1
    )
    user_adapter.register.return_value = (user_out, True)
    awgr.resolve_exit.return_value = "u874162"
    awgr.add_new_config.return_value = "PUBKEY"
    awgr.fetch_config.return_value = AwgrClientConfig(
        conf="[Interface]\nAddress = 10.8.0.2/32", link="vpn://abc", name="x"
    )

    # `spec=` поднимает только атрибуты класса, а `settings` адаптер заводит
    # в `__init__` — без явной привязки сервис читал бы мок без настроек.
    awgr.settings = _awgr_settings()

    # Нода входа дописывается в реестр, а не берётся из стадии: в prod-конфиге
    # (на нём гоняется CI) каскада нет вовсе, и тест, рассчитывающий на ноду
    # "ru" из develop-конфига, зеленел бы только локально.
    mocker.patch.dict(
        settings_bot.vpn.nodes,
        {
            CASCADE_ENTRY_NODE: VPNNode(
                host="ru.example",
                username="boris",
                container="amnezia-awg2",
                location_prefix="RU",
                protocol_version="v3",
            )
        },
    )

    service = VPNService(adapter=api_adapter, user_adapter=user_adapter, awgr=awgr)
    return service, api_adapter, awgr


@pytest.mark.asyncio
async def test_generate_cascade_config_success(mocker, user_out, tmp_path):
    """Выдача: клиент на панели с нужным выходом и сроком, конфиг в БД."""
    service, api_adapter, awgr = _cascade_service(mocker, user_out)
    mocker.patch(
        "bot.vpn.services.write_bundle",
        new=mocker.AsyncMock(
            return_value=(
                tmp_path / "WGDEabc.conf",
                tmp_path / "VPNDEabc.vpn",
                tmp_path / "QRDEabc.png",
            )
        ),
    )
    tg_user = SimpleNamespace(
        id=123456, username="test_user", first_name="J", last_name="D"
    )

    conf, vpn, qr, pub_key = await service.generate_cascade_config(
        tg_user=tg_user, server_info=_cascade_node(), node_name="de"
    )

    assert (conf.name, vpn.name, qr.name) == (
        "WGDEabc.conf",
        "VPNDEabc.vpn",
        "QRDEabc.png",
    )
    assert pub_key == "PUBKEY"
    awgr.resolve_exit.assert_awaited_once_with("GERMANY")
    assert awgr.add_new_config.await_args.kwargs["exit_id"] == "u874162"
    # Адрес РФ-входа берётся у самого адаптера, а не из глобального конфига.
    assert awgr.add_new_config.await_args.kwargs["host"] == "ru.example"

    saved = api_adapter.add_config.await_args.kwargs
    assert saved["backend"] == VPNBackend.AWGR
    assert saved["node_name"] == "de"
    assert saved["pub_key"] == "PUBKEY"
    assert saved["config_ids"] == ["PUBKEY"]
    # Протокол — версия ноды входа (`[awgr] entry_node`), а не страны выхода.
    entry = settings_bot.vpn.get(_awgr_settings().entry_node)
    assert saved["protocol"] == VPNProtocol.for_wg(entry.protocol_version).value


@pytest.mark.asyncio
async def test_generate_cascade_config_requires_subscription(mocker, user_out):
    """Без действующей подписки каскад не выдаётся — клиент на панели не заводится."""
    service, _, awgr = _cascade_service(mocker, user_out)
    user_out.current_subscription.is_active = False

    with pytest.raises(SubscriptionNotFoundError):
        await service.generate_cascade_config(
            tg_user=SimpleNamespace(
                id=123456, username="u", first_name="J", last_name="D"
            ),
            server_info=_cascade_node(),
            node_name="de",
        )

    awgr.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_cascade_config_enforces_slot_limit(mocker, user_out):
    """Лимит слотов тарифа действует и на каскад."""
    service, _, awgr = _cascade_service(mocker, user_out, can_add=False)

    with pytest.raises(VPNLimitError):
        await service.generate_cascade_config(
            tg_user=SimpleNamespace(
                id=123456, username="u", first_name="J", last_name="D"
            ),
            server_info=_cascade_node(),
            node_name="de",
        )

    awgr.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_cascade_config_rolls_back_on_db_error(
    mocker, user_out, tmp_path
):
    """Конфиг не записался в БД — клиент на панели удаляется, доступ не повисает."""
    service, api_adapter, awgr = _cascade_service(mocker, user_out)
    mocker.patch(
        "bot.vpn.services.write_bundle",
        new=mocker.AsyncMock(
            return_value=(tmp_path / "a.conf", tmp_path / "a.vpn", tmp_path / "a.png")
        ),
    )
    api_adapter.add_config.side_effect = APIClientError(
        ErrorDetail(code="db", message="нет связи")
    )

    with pytest.raises(APIClientError):
        await service.generate_cascade_config(
            tg_user=SimpleNamespace(
                id=123456, username="u", first_name="J", last_name="D"
            ),
            server_info=_cascade_node(),
            node_name="de",
        )

    awgr.delete_config.assert_awaited_once_with("PUBKEY")


@pytest.mark.asyncio
async def test_generate_cascade_config_without_integration_raises(mocker, user_out):
    """Панель выключена — честный отказ, а не падение где-то внутри."""
    api_adapter = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    service = VPNService(adapter=api_adapter, user_adapter=user_adapter, awgr=None)

    with pytest.raises(AppError):
        await service.generate_cascade_config(
            tg_user=SimpleNamespace(id=1, username="u", first_name="J", last_name="D"),
            server_info=_cascade_node(),
            node_name="de",
        )


# --- RU авто: группа выходов по тарифу --------------------------------------


@pytest.mark.asyncio
async def test_generate_ru_auto_config_uses_tier_group(mocker, user_out, tmp_path):
    """Выдача «RU авто»: группа выходов тарифа, `node_name` без страны."""
    service, api_adapter, awgr = _cascade_service(mocker, user_out)
    awgr.resolve_exit.side_effect = ["u_de", "u_sof"]
    mocker.patch(
        "bot.vpn.services.write_bundle",
        new=mocker.AsyncMock(
            return_value=(tmp_path / "a.conf", tmp_path / "a.vpn", tmp_path / "a.png")
        ),
    )
    user_out.current_subscription.type = "premium"

    _, _, _, pub_key = await service.generate_ru_auto_config(
        tg_user=SimpleNamespace(id=1, username="u", first_name="J", last_name="D")
    )

    assert pub_key == "PUBKEY"
    assert awgr.add_new_config.await_args.kwargs["balance"] == ["u_de", "u_sof"]
    assert awgr.add_new_config.await_args.kwargs["exit_id"] is None
    assert api_adapter.add_config.await_args.kwargs["node_name"] == RU_AUTO_NODE


@pytest.mark.asyncio
async def test_generate_ru_auto_config_without_tier_group_raises(mocker, user_out):
    """Тариф без группы выходов — отказ, а не клиент «как у всех» мимо тарифа."""
    service, _, awgr = _cascade_service(mocker, user_out)
    # Уровень `admin` в `tier_map` этой панели не замаплен: валидатор требует
    # только типы подписок, а админам `_remnawave_tier` отдаёт именно его.
    mocker.patch.object(settings_bot.core, "admin_ids", {user_out.telegram_id})

    with pytest.raises(AppError):
        await service.generate_ru_auto_config(
            tg_user=SimpleNamespace(id=1, username="u", first_name="J", last_name="D")
        )

    awgr.add_new_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_awgr_tier_rewrites_only_ru_auto_configs(mocker, user_out):
    """Смена тарифа переписывает группу у «RU авто», не трогая кнопки локаций."""
    service, _, awgr = _cascade_service(mocker, user_out)
    awgr.resolve_exit.side_effect = ["u_de", "u_sof"]
    user_out.current_subscription.type = "premium"
    user_out.vpn_configs = [
        SVPNConfigOut(
            id=1,
            file_name="ru",
            pub_key="RU_AUTO_KEY",
            node_name=RU_AUTO_NODE,
            backend=VPNBackend.AWGR,
            config_ids=["RU_AUTO_KEY"],
            created_at=datetime.now(),
        ),
        SVPNConfigOut(
            id=2,
            file_name="de",
            pub_key="DE_KEY",
            node_name="de",
            backend=VPNBackend.AWGR,
            config_ids=["DE_KEY"],
            created_at=datetime.now(),
        ),
    ]

    await service.sync_awgr_tier(user=user_out)

    awgr.set_balance_group.assert_awaited_once_with(
        "RU_AUTO_KEY", ["u_de", "u_sof"], note=f"tg_id={user_out.telegram_id}"
    )


@pytest.mark.asyncio
async def test_sync_awgr_tier_skips_missing_panel_client(mocker, user_out):
    """Клиента на панели уже нет — оплата не падает из-за «призрака» в БД."""
    service, _, awgr = _cascade_service(mocker, user_out)
    awgr.resolve_exit.return_value = "u_de"
    awgr.set_balance_group.side_effect = AwgrClientNotFoundError(public_key="GHOST")
    user_out.vpn_configs = [
        SVPNConfigOut(
            id=1,
            file_name="ru",
            pub_key="GHOST",
            node_name=RU_AUTO_NODE,
            backend=VPNBackend.AWGR,
            config_ids=["GHOST"],
            created_at=datetime.now(),
        )
    ]

    await service.sync_awgr_tier(user=user_out)


@pytest.mark.asyncio
async def test_sync_awgr_tier_noop_without_integration(mocker, user_out):
    """Панель выключена — синхронизация молча пропускается."""
    service = VPNService(
        adapter=mocker.AsyncMock(), user_adapter=mocker.AsyncMock(), awgr=None
    )

    await service.sync_awgr_tier(user=user_out)


@pytest.mark.asyncio
async def test_cascade_exit_for_returns_none_without_integration(mocker, user_out):
    """Без включённой панели локация с `cascade_exit` идёт прямым путём."""
    service = VPNService(
        adapter=mocker.AsyncMock(), user_adapter=mocker.AsyncMock(), awgr=None
    )

    assert service.cascade_exit_for(_cascade_node()) is None


@pytest.mark.asyncio
async def test_revoke_cascade_config_deletes_panel_client(mocker, user_out):
    """Отзыв доступа каскадного конфига идёт на панель, а не по SSH на ноды."""
    service, _, awgr = _cascade_service(mocker, user_out)
    awgr.delete_config.return_value = True
    config = SVPNConfigOut(
        id=1,
        file_name="WGDEabc.conf / VPNDEabc.vpn / QRDEabc.png",
        pub_key="PUBKEY",
        node_name="de",
        backend=VPNBackend.AWGR,
        config_ids=["PUBKEY"],
        created_at=datetime.now(),
    )
    ssh_delete = mocker.patch.object(service, "_delete_from_ssh_nodes")

    assert await service.revoke_config_access(config) is True
    awgr.delete_config.assert_awaited_once_with(config_id="PUBKEY")
    ssh_delete.assert_not_called()


@pytest.mark.asyncio
async def test_extend_panel_subscriptions_covers_both_panels(mocker, user_out):
    """Оплата продлевает сроки и на Remnawave, и на каскаде — каждому своё."""
    remnawave = mocker.AsyncMock()
    remnawave.extend_config.return_value = ["42"]
    awgr = mocker.AsyncMock(spec=AwgRouterAdapter)
    awgr.extend_config.return_value = ["PUBKEY"]
    service = VPNService(
        adapter=mocker.AsyncMock(),
        user_adapter=mocker.AsyncMock(),
        remnawave=remnawave,
        awgr=awgr,
    )
    user_out.current_subscription.end_date = datetime.now() + timedelta(days=30)
    user_out.vpn_configs = [
        SVPNConfigOut(
            id=1,
            file_name="rw",
            pub_key="url",
            backend=VPNBackend.REMNAWAVE,
            config_ids=["42"],
            created_at=datetime.now(),
        ),
        SVPNConfigOut(
            id=2,
            file_name="WGDEabc.conf",
            pub_key="PUBKEY",
            node_name="de",
            backend=VPNBackend.AWGR,
            config_ids=["PUBKEY"],
            created_at=datetime.now(),
        ),
    ]

    updated = await service.extend_user_panel_subscriptions(user_out)

    assert sorted(updated) == ["42", "PUBKEY"]
    remnawave.extend_config.assert_awaited_once()
    awgr.extend_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_extend_panel_subscriptions_unlimited_clears_dates(mocker, user_out):
    """Бессрочная подписка — срок снимается, а не продлевается."""
    awgr = mocker.AsyncMock(spec=AwgRouterAdapter)
    awgr.set_unlimited_config.return_value = ["PUBKEY"]
    service = VPNService(
        adapter=mocker.AsyncMock(), user_adapter=mocker.AsyncMock(), awgr=awgr
    )
    user_out.current_subscription.end_date = None
    user_out.vpn_configs = [
        SVPNConfigOut(
            id=1,
            file_name="WGDEabc.conf",
            pub_key="PUBKEY",
            node_name="de",
            backend=VPNBackend.AWGR,
            config_ids=["PUBKEY"],
            created_at=datetime.now(),
        )
    ]

    assert await service.extend_user_panel_subscriptions(user_out) == ["PUBKEY"]
    awgr.set_unlimited_config.assert_awaited_once_with(["PUBKEY"])
    awgr.extend_config.assert_not_awaited()
