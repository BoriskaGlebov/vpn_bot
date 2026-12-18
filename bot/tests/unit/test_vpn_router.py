from pathlib import Path

import pytest

from bot.core.config import settings_bot
from bot.subscription.router import SubscriptionStates
from bot.users.utils.text_generator import vpn_button_text
from bot.vpn.router import VPNRouter
from bot.vpn.services import VPNService
from shared.enums.vpn_enum import VPNBackend

# Ключ ноды не фиксирован ("main"/"de"/...) — берём любую реально
# сконфигурированную стандартную ноду, а не угадываем имя (см. #268: смена
# ключа ноды в конфиге уже один раз сломала тест, завязанный на "main").
STANDARD_LOCATION = next(iter(settings_bot.vpn.standard_nodes()))


@pytest.fixture
def message(make_fake_message):
    msg = make_fake_message()

    # msg.chat.id = 123
    # msg.answer = mocker.AsyncMock()
    # msg.answer_document = mocker.AsyncMock()

    return msg


@pytest.fixture
def state(fake_state):
    # state = mocker.MagicMock()
    # state.clear = mocker.AsyncMock()
    state = fake_state
    return state


@pytest.fixture
def user(tg_user):
    return tg_user


@pytest.fixture
def router(fake_bot, fake_logger, mocker, fake_redis):
    # bot = mocker.AsyncMock()
    # logger = mocker.MagicMock()
    vpn_service = mocker.AsyncMock(spec=VPNService)
    # Метод синхронный, а AsyncMock по умолчанию делает корутиной каждый
    # атрибут: без spec+явного значения роутер считал бы каскад включённым у
    # любой ноды (корутина — не None).
    vpn_service.cascade_exit_for = mocker.Mock(return_value=None)
    subscription_service = mocker.AsyncMock()
    user_adapter = mocker.AsyncMock()
    # redis = mocker.AsyncMock()

    return VPNRouter(
        fake_bot,
        fake_logger,
        vpn_service,
        fake_redis,
        subscription_service,
        user_adapter,
    )


@pytest.mark.asyncio
async def test_check_acquired_success(router, message):
    router.redis.set.return_value = True

    result = await router._check_acquired("key", message)

    assert result is True
    message.answer.assert_not_called()


@pytest.mark.asyncio
async def test_check_acquired_already_running(router, message):
    router.redis.set.return_value = False

    result = await router._check_acquired("key", message)

    assert result is False
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_config_amnezia_wg_success(
    mocker,
    router,
    message,
    state,
):
    router.redis.set.return_value = True

    message.answer_media_group = mocker.AsyncMock()
    message.answer_photo = mocker.AsyncMock()

    router.vpn_service.generate_user_config.return_value = (
        Path("/tmp/test_wg.conf"),
        Path("/tmp/test_wg.vpn"),
        Path("/tmp/test_wg.png"),
        "pubkey",
    )

    mocker.patch("pathlib.Path.unlink")

    await router.get_config_amnezia_wg(
        message=message,
        state=state,
        location=STANDARD_LOCATION,
    )

    router.vpn_service.generate_user_config.assert_awaited_once()

    message.answer_media_group.assert_awaited_once()
    message.answer_photo.assert_awaited_once()

    state.clear.assert_awaited_once()

    router.redis.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_config_cascade_when_node_has_exit(mocker, router, message, state):
    """У ноды задан `cascade_exit` — конфиг берётся у панели, SSH не трогаем."""
    router.redis.set.return_value = True
    router.vpn_service.cascade_exit_for.return_value = "GERMANY"
    router.vpn_service.generate_cascade_config.return_value = (
        Path("/tmp/WGDEabc.conf"),
        Path("/tmp/VPNDEabc.vpn"),
        Path("/tmp/QRDEabc.png"),
        "PUBKEY",
    )
    message.answer_media_group = mocker.AsyncMock()
    message.answer_photo = mocker.AsyncMock()
    mocker.patch("pathlib.Path.unlink")

    await router.get_config_amnezia_wg(
        message=message, state=state, location=STANDARD_LOCATION
    )

    router.vpn_service.generate_cascade_config.assert_awaited_once()
    router.vpn_service.generate_user_config.assert_not_awaited()
    assert (
        router.vpn_service.generate_cascade_config.await_args.kwargs["node_name"]
        == STANDARD_LOCATION
    )
    message.answer_media_group.assert_awaited_once()
    message.answer_photo.assert_awaited_once()


@pytest.mark.asyncio
async def test_cascade_lock_key_is_per_location(mocker, router, message, state):
    """Ключ лока у каскада свой на локацию: вторая страна не ждёт первую."""
    router.redis.set.return_value = True
    router.vpn_service.cascade_exit_for.return_value = "GERMANY"
    router.vpn_service.generate_cascade_config.return_value = (
        Path("/tmp/WGDEabc.conf"),
        Path("/tmp/VPNDEabc.vpn"),
        Path("/tmp/QRDEabc.png"),
        "PUBKEY",
    )
    message.answer_media_group = mocker.AsyncMock()
    message.answer_photo = mocker.AsyncMock()
    mocker.patch("pathlib.Path.unlink")

    await router.get_config_amnezia_wg(
        message=message, state=state, location=STANDARD_LOCATION
    )

    assert (
        router.redis.set.await_args.kwargs["key"]
        == f"vpn:config:{message.from_user.id}:awgr:{STANDARD_LOCATION}"
    )


@pytest.mark.asyncio
async def test_get_config_ru_auto_uses_own_lock_and_service_path(
    mocker, router, message, state
):
    """«RU авто» идёт своим путём и своим локом — не мешает кнопкам локаций."""
    router.redis.set.return_value = True
    router.vpn_service.generate_ru_auto_config.return_value = (
        Path("/tmp/WGRUabc.conf"),
        Path("/tmp/VPNRUabc.vpn"),
        Path("/tmp/QRRUabc.png"),
        "PUBKEY",
    )
    message.answer_media_group = mocker.AsyncMock()
    message.answer_photo = mocker.AsyncMock()
    mocker.patch("pathlib.Path.unlink")

    await router.get_config_ru_auto(message=message, state=state)

    router.vpn_service.generate_ru_auto_config.assert_awaited_once()
    router.vpn_service.generate_cascade_config.assert_not_awaited()
    assert (
        router.redis.set.await_args.kwargs["key"]
        == f"vpn:config:{message.from_user.id}:awgr:ru_auto"
    )
    message.answer_media_group.assert_awaited_once()


@pytest.mark.asyncio
async def test_location_flag_reaches_handler_via_real_dispatch(
    mocker, router, make_fake_message, state
):
    """Регрессия на #268: локация доходит до хендлера через flags, не через текст.

    Раньше локация выводилась повторным разбором текста кнопки
    (`_get_location_server`) — подстрочным совпадением, срабатывавшим
    "случайно" (например, `'sof' in 'Sofia'`). Здесь сообщение с текстом
    кнопки MAIN прогоняется через настоящий `router.router.message.trigger`
    (не через прямой вызов хендлера) — так проверяется именно связка
    `flags={"location": ...}` + `LocationFlagMiddleware`, а не её отдельные
    части.
    """
    message = make_fake_message(
        text=vpn_button_text(VPNBackend.AMNEZIA, STANDARD_LOCATION)
    )

    message.answer_media_group = mocker.AsyncMock()
    message.answer_photo = mocker.AsyncMock()

    router.redis.set.return_value = True
    router.vpn_service.generate_user_config.return_value = (
        Path("/tmp/test_wg.conf"),
        Path("/tmp/test_wg.vpn"),
        Path("/tmp/test_wg.png"),
        "pubkey",
    )
    mocker.patch("pathlib.Path.unlink")

    await router.router.message.trigger(message, state=state)

    router.vpn_service.generate_user_config.assert_awaited_once()
    kwargs = router.vpn_service.generate_user_config.await_args.kwargs
    assert kwargs["node_name"] == STANDARD_LOCATION


@pytest.mark.asyncio
async def test_premium_locations_sends_locations(mocker, router, message):
    message.answer = mocker.AsyncMock()

    await router.premium_locations(message=message)

    message.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_upgrade_subscription_success(
    mocker,
    router,
    message,
    state,
):
    message.answer = mocker.AsyncMock()

    await router.upgrade_subscription(
        message=message,
        state=state,
    )

    state.set_state.assert_awaited_once_with(
        SubscriptionStates.subscription_start,
    )

    state.update_data.assert_awaited_once_with(
        premium=True,
    )

    message.answer.assert_awaited_once()

    kwargs = message.answer.await_args.kwargs

    assert "text" in kwargs
    assert kwargs["text"]

    assert kwargs["reply_markup"] is not None


def _has_vpn_pro_handler(vpn_router: VPNRouter) -> bool:
    """Проверяет, зарегистрирован ли хендлер generate_remnawave_subscription."""
    return any(
        handler_object.callback.__name__ == "generate_remnawave_subscription"
        for handler_object in vpn_router.router.message.handlers
    )


@pytest.mark.asyncio
async def test_remnawave_handler_registered_when_enabled(
    monkeypatch, fake_bot, fake_logger, fake_redis, mocker
):
    """settings_bot.remnawave.enabled=True -> среди message-хендлеров есть обработчик VPN_PRO."""
    monkeypatch.setattr(
        settings_bot.remnawave,
        "enabled",
        True,
    )

    vpn_router = VPNRouter(
        fake_bot,
        fake_logger,
        mocker.AsyncMock(),
        fake_redis,
        mocker.AsyncMock(),
        mocker.AsyncMock(),
    )

    assert _has_vpn_pro_handler(vpn_router) is True


@pytest.mark.asyncio
async def test_remnawave_handler_not_registered_when_disabled(
    monkeypatch, fake_bot, fake_logger, fake_redis, mocker
):
    """settings_bot.remnawave.enabled=False -> обработчика VPN_PRO нет среди message-хендлеров."""
    monkeypatch.setattr(
        settings_bot.remnawave,
        "enabled",
        False,
    )

    vpn_router = VPNRouter(
        fake_bot,
        fake_logger,
        mocker.AsyncMock(),
        fake_redis,
        mocker.AsyncMock(),
        mocker.AsyncMock(),
    )

    assert _has_vpn_pro_handler(vpn_router) is False


@pytest.mark.asyncio
async def test_remnawave_handler_not_registered_when_remnawave_none(
    monkeypatch, fake_bot, fake_logger, fake_redis, mocker
):
    """settings_bot.remnawave=None -> обработчика VPN_PRO нет среди message-хендлеров."""
    monkeypatch.setattr(settings_bot, "remnawave", None)

    vpn_router = VPNRouter(
        fake_bot,
        fake_logger,
        mocker.AsyncMock(),
        fake_redis,
        mocker.AsyncMock(),
        mocker.AsyncMock(),
    )

    assert _has_vpn_pro_handler(vpn_router) is False
