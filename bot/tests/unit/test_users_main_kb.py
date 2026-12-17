"""Клавиатура главного меню: показ панельных кнопок по настройкам."""

import pytest

from bot.core.config import SUBSCRIPTION_TIERS, AwgrSettings, settings_bot
from bot.users.enums import MainMenuText
from bot.users.keyboards.markup_kb import main_kb

pytestmark = pytest.mark.users


def _texts(kb) -> list[str]:
    """Плоский список подписей кнопок клавиатуры."""
    return [btn.text for row in kb.keyboard for btn in row]


def _texts_row(row) -> list[str]:
    """Подписи кнопок одной строки клавиатуры."""
    return [btn.text for btn in row]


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


def test_panel_buttons_stay_single_per_row(mocker):
    """Панельные кнопки идут по одной в строке, а локации — по две.

    Регрессия на `adjust`: он переразмечает ВСЕ ранее добавленные кнопки, и
    при добавлении «RU авто» фиксированный шаблон (1, 1, 2) склеил бы её в
    одну строку с кнопкой локации.
    """
    mocker.patch.object(settings_bot, "awgr", _awgr(tier_exits={"standard": ["DE"]}))

    rows = main_kb(active_subscription=True).keyboard
    ru_auto_rows = [
        row for row in rows if MainMenuText.RU_AUTO.value in _texts_row(row)
    ]

    assert [len(row) for row in ru_auto_rows] == [1]
