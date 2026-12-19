from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import ReplyKeyboardBuilder

from bot.core.config import settings_bot
from bot.users.enums import MainMenuText
from bot.users.utils.text_generator import vpn_button_text
from shared.enums.vpn_enum import VPNBackend


def main_kb(
    active_subscription: bool = False,
    user_telegram_id: int | None = None,
    premium_access: bool = False,
) -> ReplyKeyboardMarkup:
    """Формирует клавиатуру главного меню бота.

    Args:
        premium_access: проверка, премиум пользователя
        active_subscription (bool): Подписка активна или нет
        user_telegram_id (Optional[int]): Telegram ID пользователя, который вызывает клавиатуру.
            Если None, отображаются только обычные пользовательские кнопки.

    Returns
        ReplyKeyboardMarkup: Клавиатура для пользователя.

    """
    builder = ReplyKeyboardBuilder()
    if active_subscription:
        builder.row(
            KeyboardButton(text=MainMenuText.PREMIUM.value),
        )
        # Remnawave-подписка показывается перед кнопками по странам — это новый
        # "флагманский" сценарий, который пользователь выбирает по умолчанию,
        # а кнопки отдельных локаций (AmneziaWG) остаются как запасной путь.
        remnawave_enabled = (
            settings_bot.remnawave is not None and settings_bot.remnawave.enabled
        )
        if remnawave_enabled:
            builder.row(KeyboardButton(text=MainMenuText.VPN_PRO.value))
        ru_auto_enabled = (
            settings_bot.awgr is not None and settings_bot.awgr.ru_auto_enabled
        )
        if ru_auto_enabled:
            builder.row(KeyboardButton(text=MainMenuText.RU_AUTO.value))
        for location in settings_bot.vpn.standard_nodes():
            node = settings_bot.vpn.get(location)
            if node.amnezia_available:
                builder.add(
                    KeyboardButton(text=vpn_button_text(VPNBackend.AMNEZIA, location)),
                )
        # `adjust` переразмечает ВСЕ ранее добавленные кнопки, поэтому разметка
        # считается, а не задаётся шаблоном: `PREMIUM` всегда своей строкой,
        # панельные кнопки (`VPN Pro`, «RU авто») — одной общей, чтобы меню не
        # росло вниз, дальше локации по две. Последнее число `adjust`
        # повторяется на все оставшиеся кнопки.
        panel_buttons = int(remnawave_enabled) + int(ru_auto_enabled)
        builder.adjust(1, *([panel_buttons] if panel_buttons else []), 2)
    subscription_button_text = (
        MainMenuText.MY_SUBSCRIPTION.value
        if active_subscription
        else MainMenuText.GET_SUBSCRIPTION.value
    )
    builder.row(KeyboardButton(text=subscription_button_text))
    if user_telegram_id in settings_bot.core.admin_ids:
        builder.row(KeyboardButton(text=MainMenuText.ADMIN_PANEL.value))
    return builder.as_markup(
        resize_keyboard=True,
        one_time_keyboard=True,
    )
