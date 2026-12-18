"""Клавиатура главного меню: показ панельных кнопок по настройкам."""

from uuid import uuid4

import pytest

from bot.core.config import (
    SUBSCRIPTION_TIERS,
    AwgrSettings,
    RemnawaveSettings,
    settings_bot,
)
from bot.users.enums import MainMenuText
from bot.users.keyboards.markup_kb import main_kb

pytestmark = pytest.mark.users


def _texts(kb) -> list[str]:
    """Плоский список подписей кнопок клавиатуры."""
    return [btn.text for row in kb.keyboard for btn in row]


def _texts_row(row) -> list[str]:
    """Подписи кнопок одной строки клавиатуры."""
    return [btn.text for btn in row]


def _remnawave() -> RemnawaveSettings:
    """Включённая секция Remnawave — от неё зависит кнопка «VPN Pro»."""
    return RemnawaveSettings(
        api_url="panel.example",
        enabled=True,
        token="secret",
        squads={"standard": [uuid4()]},
        tier_map={t: "standard" for t in SUBSCRIPTION_TIERS},
    )


def _awgr(*, tier_exits: dict[str, list[str]]) -> AwgrSettings:
    """Настройки панели каскада с заданными группами выходов."""
    return AwgrSettings(
        api_url="panel.example",
        enabled=True,
        password="pw",
        tier_exits=tier_exits,
        tier_map={t: "standard" for t in SUBSCRIPTION_TIERS} if tier_exits else {},
    )


def test_ru_auto_button_shown_when_tier_exits_configured(mocker):
    """Группы выходов заданы — кнопка «RU авто» есть у пользователя с подпиской."""
    mocker.patch.object(settings_bot, "awgr", _awgr(tier_exits={"standard": ["DE"]}))

    assert MainMenuText.RU_AUTO.value in _texts(main_kb(active_subscription=True))


def test_ru_auto_button_hidden_without_tier_exits(mocker):
    """Панель включена, но групп нет — кнопки нет: нажатие дало бы отказ."""
    mocker.patch.object(settings_bot, "awgr", _awgr(tier_exits={}))

    assert MainMenuText.RU_AUTO.value not in _texts(main_kb(active_subscription=True))


def test_ru_auto_button_hidden_without_subscription(mocker):
    """Без подписки панельных кнопок нет вовсе — выдача всё равно откажет."""
    mocker.patch.object(settings_bot, "awgr", _awgr(tier_exits={"standard": ["DE"]}))

    assert MainMenuText.RU_AUTO.value not in _texts(main_kb(active_subscription=False))


def test_panel_buttons_share_one_row(mocker):
    """«VPN Pro» и «RU авто» стоят в одной строке, а локации — по две.

    Регрессия на `adjust`: он переразмечает ВСЕ ранее добавленные кнопки, и
    фиксированный шаблон склеивал панельную кнопку в одну строку с кнопкой
    локации либо растягивал меню вниз по строке на кнопку.
    """
    mocker.patch.object(settings_bot, "awgr", _awgr(tier_exits={"standard": ["DE"]}))
    mocker.patch.object(settings_bot, "remnawave", _remnawave())

    rows = main_kb(active_subscription=True).keyboard
    ru_auto_rows = [
        _texts_row(row) for row in rows if MainMenuText.RU_AUTO.value in _texts_row(row)
    ]

    assert ru_auto_rows == [[MainMenuText.VPN_PRO.value, MainMenuText.RU_AUTO.value]]


def test_ru_auto_alone_keeps_own_row(mocker):
    """Remnawave выключен — «RU авто» остаётся одна в своей строке."""
    mocker.patch.object(settings_bot, "awgr", _awgr(tier_exits={"standard": ["DE"]}))
    mocker.patch.object(settings_bot, "remnawave", None)

    rows = main_kb(active_subscription=True).keyboard
    ru_auto_rows = [
        _texts_row(row) for row in rows if MainMenuText.RU_AUTO.value in _texts_row(row)
    ]

    assert ru_auto_rows == [[MainMenuText.RU_AUTO.value]]
