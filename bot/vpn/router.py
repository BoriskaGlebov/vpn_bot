from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

from aiogram import BaseMiddleware, Bot, F
from aiogram.dispatcher.flags import get_flag
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    FSInputFile,
    InputMediaDocument,
    Message,
    ReplyKeyboardRemove,
    TelegramObject,
)
from aiogram.types import User as TgUser
from aiogram.utils.chat_action import ChatActionSender
from loguru._logger import Logger

from bot.core.config import settings_bot
from bot.core.filters import IsPremium
from bot.integrations.redis_client import RedisClient
from bot.subscription.keyboards.inline_kb import subscription_options_kb
from bot.subscription.router import SubscriptionStates
from bot.subscription.services import SubscriptionService
from bot.users.adapter import UsersAPIAdapter
from bot.users.enums import MainMenuText
from bot.users.utils.text_generator import vpn_button_text
from bot.utils.base_router import BaseRouter
from bot.vpn.keyboards.inline_kb import subscription_url_kb
from bot.vpn.keyboards.markup_kb import premium_locations_kb
from bot.vpn.services import VPNService, ssh_client_factory_for
from shared.enums.vpn_enum import VPNBackend

m_vpn = settings_bot.messages.modes.vpn
m_subscription = settings_bot.messages.modes.subscription
m_panel_sub = settings_bot.messages.modes.vpn.subscription


class LocationFlagMiddleware(BaseMiddleware):
    """Прокидывает флаг `location` хендлера в data по имени параметра.

    Хендлеры регистрируются в цикле по локациям с `flags={"location": loc}`
    (см. `VPNRouter._register_handlers`) — aiogram сохраняет флаг на
    `HandlerObject`, но не инжектирует его в вызов хендлера автоматически.
    Раньше локация повторно выводилась из текста кнопки, который видит
    пользователь (`_get_location_server`), подстрочным поиском — совпадение
    было случайным (например, `'sof' in 'Sofia'`), и переименование ноды
    или локации с похожим названием ломало маршрутизацию молча.
    Эта middleware делает уже переданный при регистрации флаг видимым
    хендлеру через параметр `location` — без повторного разбора текста.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        """Добавляет флаг `location` сработавшего хендлера в `data`, если он есть."""
        location = get_flag(data, "location")
        if location is not None:
            data["location"] = location
        return await handler(event, data)


class VPNRouter(BaseRouter):
    """Роутер для обработки команд VPN."""

    # TTL страховочной Redis-блокировки от повторного нажатия кнопки
    # выдачи конфига — см. docstring `_check_acquired`.
    GENERATION_LOCK_TTL_SECONDS = 300

    def __init__(
        self,
        bot: Bot,
        logger: Logger,
        vpn_service: VPNService,
        redis: RedisClient,
        subscription_service: SubscriptionService,
        user_adapter: UsersAPIAdapter,
    ) -> None:
        self.vpn_service = vpn_service
        self.redis = redis
        self.subscription_service = subscription_service
        self.user_adapter = user_adapter
        super().__init__(bot, logger)

    def _register_handlers(self) -> None:
        """Регистрация хендлеров."""
        is_premium = IsPremium(user_adapter=self.user_adapter)
        self.router.message.middleware(LocationFlagMiddleware())

        if settings_bot.remnawave is not None and settings_bot.remnawave.enabled:
            self.router.message.register(
                self.generate_remnawave_subscription,
                F.text == MainMenuText.VPN_PRO,
            )

        if settings_bot.awgr is not None and settings_bot.awgr.ru_auto_enabled:
            self.router.message.register(
                self.get_config_ru_auto,
                F.text == MainMenuText.RU_AUTO,
            )

        for location in settings_bot.vpn.standard_nodes():
            node = settings_bot.vpn.get(location)
            if node.amnezia_available:
                self.router.message.register(
                    self.get_config_amnezia_wg,
                    F.text == vpn_button_text(VPNBackend.AMNEZIA, location),
                    flags={"location": location},
                )
        self.router.message.register(
            self.premium_locations, F.text == MainMenuText.PREMIUM, is_premium
        )
        self.router.message.register(
            self.upgrade_subscription,
            F.text == MainMenuText.PREMIUM,
        )

        for prem_location in settings_bot.vpn.premium_nodes():
            node = settings_bot.vpn.get(prem_location)
            if node.amnezia_available:
                self.router.message.register(
                    self.get_config_amnezia_wg,
                    F.text == vpn_button_text(VPNBackend.AMNEZIA, prem_location),
                    is_premium,
                    flags={"location": prem_location},
                )

    async def _check_acquired(self, redis_key: str, message: Message) -> bool:
        """Проверка от повторного создания конфиг файла.

        `GENERATION_LOCK_TTL_SECONDS` — страховка на случай падения
        процесса, а не рабочий механизм освобождения: ключ снимается в
        `finally` по завершении генерации. Генерация AmneziaWG идёт по SSH
        несколькими командами в контейнере, и вся выдача сериализована
        глобальным `ssh_lock` — при очереди время ожидания одного
        пользователя складывается с генерацией всех, кто встал в очередь
        раньше. Значение — консервативный запас, а не измеренный на стенде
        худший случай: время в очереди в принципе растёт с её
        глубиной, поэтому любое фиксированное число остаётся эвристикой,
        а не гарантией.
        """
        acquired = await self.redis.set(
            key=redis_key,
            value="1",
            expire=self.GENERATION_LOCK_TTL_SECONDS,
            nx=True,
        )
        if not acquired:
            await message.answer(
                "⏳ Генерация вашего конфига уже в процессе, подождите немного."
            )
            return False
        return True

    async def _handle_vpn_config(
        self,
        *,
        message: Message,
        state: FSMContext,
        generate: Callable[[], Awaitable[tuple[Path, Path, Path, str]]],
        redis_key: str,
        start_text: str,
    ) -> None:
        """Получает конфиг у сервиса и отправляет файлы пользователю.

        Сама генерация передаётся вызывающим (`generate`): путей два —
        прямой по SSH в контейнер ноды и каскадный через панель AWG-Router —
        а отправка трёх файлов, очистка FSM и снятие Redis-лока у них общие.

        Args:
            message (Message): входящее сообщение Telegram.
            state (FSMContext): FSM состояние.
            generate: Корутина выдачи конфига — возвращает пути к `.conf`,
                `.vpn`, QR-коду и идентификатор конфига.
            redis_key (str): ключ блокировки генерации.
            start_text (str): текст начала процесса.

        Side Effects
            - создаёт VPN конфиг
            - отправляет файл пользователю
            - очищает FSM и Redis lock

        """
        async with ChatActionSender.typing(bot=self.bot, chat_id=message.chat.id):
            # Отправлено с ReplyKeyboardRemove — Telegram не позволяет
            # редактировать сообщения с обычной (не inline) клавиатурой
            # (`editMessageText` даёт "message can't be edited"), поэтому
            # готовность сообщается новым сообщением, а не правкой этого.
            await message.answer(
                text=start_text,
                reply_markup=ReplyKeyboardRemove(),
            )

            try:
                file_path1, file_path2, file_path3, _ = await generate()

                try:
                    await message.answer(text=m_vpn.config_ready)

                    await message.answer_media_group(
                        media=[
                            InputMediaDocument(media=FSInputFile(file_path1)),
                            InputMediaDocument(media=FSInputFile(file_path2)),
                        ]
                    )
                    # QR — отдельным сообщением: Telegram не даёт мешать
                    # документы и фото в одной media group.
                    await message.answer_photo(
                        photo=FSInputFile(file_path3),
                        caption=m_vpn.qr_caption,
                    )
                finally:
                    # Файлы с приватными ключами не должны оставаться на диске,
                    # даже если отправка пользователю не удалась.
                    file_path1.unlink(missing_ok=True)
                    file_path2.unlink(missing_ok=True)
                    file_path3.unlink(missing_ok=True)

            finally:
                await state.clear()
                await self.redis.delete(redis_key)

    @BaseRouter.log_method
    @BaseRouter.require_user
    async def get_config_amnezia_wg(
        self,
        message: Message,
        user: TgUser,
        state: FSMContext,
        location: str,
    ) -> None:
        """Выдаёт конфиг AmneziaWG для локации — каскадом либо напрямую.

        Путь выбирается по `cascade_exit` ноды (см.
        `VPNService.cascade_exit_for`): задан и панель включена — клиент
        заводится на РФ-входе AWG-Router, а трафик уходит на выход этой
        страны; не задан — прежняя прямая генерация по SSH в контейнер самой
        ноды. Файлы и сообщения у обоих путей одинаковые: для пользователя
        кнопка не меняется.

        Steps:
            1. Определение сервера и пути выдачи
            2. Проверка Redis lock
            3. Генерация конфигурации
            4. Отправка файла пользователю

        Args:
            message (Message): входящее сообщение.
            user (TgUser): пользователь.
            state (FSMContext): FSM контекст.
            location: Ключ ноды, под который зарегистрирован сработавший
                хендлер (см. `_register_handlers` и `LocationFlagMiddleware`) —
                берётся из флага регистрации напрямую, без разбора текста кнопки.

        Returns
            None

        """
        server_info = settings_bot.vpn.get(name=location)
        cascade = self.vpn_service.cascade_exit_for(server_info) is not None

        # Ключ лока включает путь и локацию: у каскада конфиг свой на каждую
        # страну, и общий ключ `amnezia_wg` не давал бы выпустить вторую
        # локацию, пока идёт выдача первой.
        redis_key = (
            f"vpn:config:{user.id}:awgr:{location}"
            if cascade
            else f"vpn:config:{user.id}:amnezia_wg"
        )
        acquired_check = await self._check_acquired(redis_key, message)
        if not acquired_check:
            return

        if cascade:
            generate = partial(
                self.vpn_service.generate_cascade_config,
                tg_user=user,
                server_info=server_info,
                node_name=location,
            )
        else:
            generate = partial(
                self.vpn_service.generate_user_config,
                tg_user=user,
                ssh_client_factory=ssh_client_factory_for(server_info),
                server_info=server_info,
                node_name=location,
            )

        await self._handle_vpn_config(
            message=message,
            state=state,
            generate=generate,
            redis_key=redis_key,
            start_text=m_vpn.amnezia_wg,
        )

    @BaseRouter.log_method
    @BaseRouter.require_user
    async def get_config_ru_auto(
        self,
        message: Message,
        user: TgUser,
        state: FSMContext,
    ) -> None:
        """Выдаёт каскадный конфиг «RU авто» — страну выбирает панель.

        От кнопок локаций отличается только тем, что выход не фиксируется:
        клиенту прописывается группа выходов его тарифа, и дальше трафик
        распределяет балансировщик панели. Файлы и сообщения те же три.

        Args:
            message: Входящее сообщение.
            user: Telegram-пользователь.
            state: FSM-контекст.

        Returns
            None

        """
        redis_key = f"vpn:config:{user.id}:awgr:ru_auto"
        if not await self._check_acquired(redis_key, message):
            return

        await self._handle_vpn_config(
            message=message,
            state=state,
            generate=partial(self.vpn_service.generate_ru_auto_config, tg_user=user),
            redis_key=redis_key,
            start_text=m_vpn.ru_auto,
        )

    @BaseRouter.log_method
    @BaseRouter.require_user
    async def premium_locations(self, message: Message, user: TgUser) -> None:
        """Отправляет список доступных премиум-локаций.

        Args:
            message (Message): входящее сообщение.
            user (TgUser): пользователь.

        Returns
            None

        """
        async with ChatActionSender.typing(bot=self.bot, chat_id=message.chat.id):
            await message.answer(
                text=m_panel_sub.intro, reply_markup=premium_locations_kb()
            )

    @BaseRouter.log_method
    @BaseRouter.require_user
    async def generate_remnawave_subscription(
        self,
        message: Message,
        user: TgUser,
        state: FSMContext,
    ) -> None:
        """Выдаёт пользователю новый Remnawave-конфиг (один клик = один URL).

        Flow:
            1. Очистка FSM-состояния.
            2. Redis-лок от повторного нажатия кнопки
               (ключ `vpn:config:<id>:remnawave`).
            3. Вызов `vpn_service.generate_remnawave_subscription` —
               внутри регистрация пользователя, проверка лимита конфигов
               тарифа, требование действующей подписки, создание нового юзера
               на панели и запись VPNConfig.
            4. Отправка `subscription_url` с инструкцией.

        Args:
            message: Входящее сообщение.
            user: Telegram-пользователь.
            state: FSM-контекст.

        Returns
            None

        """
        async with ChatActionSender.typing(bot=self.bot, chat_id=message.chat.id):
            await state.clear()

            redis_key = f"vpn:config:{user.id}:remnawave"
            if not await self._check_acquired(redis_key, message):
                return

            try:
                await message.answer(
                    m_panel_sub.start_generate, reply_markup=ReplyKeyboardRemove()
                )
                url = await self.vpn_service.generate_remnawave_subscription(
                    tg_user=user
                )
                await message.answer(
                    text=m_panel_sub.ready_config,
                    reply_markup=subscription_url_kb(url=url),
                )
            finally:
                await self.redis.delete(redis_key)

    @BaseRouter.log_method
    @BaseRouter.require_user
    async def upgrade_subscription(
        self, message: Message, user: TgUser, state: FSMContext
    ) -> None:
        """Отправляет пользователю сообщение с предложением перейти на премиум-подписку.

        Формирует текст с тарифами и преимуществами премиум-плана, после чего
        отправляет его пользователю вместе с клавиатурой выбора тарифа.

        Перед отправкой переводит FSM в состояние начала оформления подписки.

        Args:
            message (Message): Объект входящего сообщения от пользователя.
            user (TgUser): Объект пользователя Telegram (используется для контекста и логики доступа).
            state (FSMContext): Контекст конечного автомата состояний (FSM) для управления шагами подписки.

        Returns
            None

        Side effects
            - Устанавливает состояние FSM `SubscriptionStates.subscription_start`
            - Отправляет сообщение пользователю с описанием премиум-тарифа
            - Показывает клавиатуру выбора подписки

        """
        async with ChatActionSender.typing(bot=self.bot, chat_id=message.chat.id):
            await state.set_state(SubscriptionStates.subscription_start)
            price_map = settings_bot.pricing.price_map_premium
            text = m_subscription.upgrade_subscription.format(
                device_limit=settings_bot.core.max_configs_per_user * 2,
                month=price_map.get(1, 0),
                quarter=price_map.get(3, 0),
                half_year=price_map.get(6, 0),
                year=price_map.get(12, 0),
            )
            await state.update_data(premium=True)
            await message.answer(
                text=text,
                reply_markup=subscription_options_kb(premium=True, trial=False),
            )
