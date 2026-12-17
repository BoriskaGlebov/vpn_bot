from aiogram import Bot

from bot.admin.adapter import AdminAPIAdapter
from bot.admin.services import AdminService
from bot.core.config import logger, settings_bot
from bot.expense.adapter import ExpenseAPIAdapter
from bot.expense.services import ExpenseService
from bot.integrations.api_client import APIClient
from bot.integrations.redis_client import RedisClient
from bot.news.adapter import NewsAPIAdapter
from bot.news.services import BroadcastService, NewsService
from bot.notification.services import NotificationService
from bot.payment.adapter import PaymentAPIAdapter
from bot.payment.providers.payment_client import BasePaymentProvider
from bot.payment.providers.platega import PlategaProvider
from bot.payment.services import PaymentService, PaymentWebhookService
from bot.promo.adapter import PromoAPIAdapter
from bot.promo.services import PromoService
from bot.redis_service import (
    RedisAdminMessageStorage,
    RedisEmbeddingCache,
    RedisNewsBroadcastStorage,
    RedisPaymentMessageStorage,
)
from bot.referrals.adapter import ReferralAPIAdapter
from bot.referrals.services import ReferralService
from bot.scheduler.adapter import SchedulerAPIAdapter
from bot.scheduler.services import SchedulerBotService
from bot.subscription.adapter import SubscriptionAPIAdapter
from bot.subscription.services import SubscriptionService
from bot.users.adapter import UsersAPIAdapter
from bot.users.services import UserService
from bot.vpn.adapter import VPNAPIAdapter
from bot.vpn.services import VPNService
from bot.vpn.utils.awgr.adapter import AwgRouterAdapter
from bot.vpn.utils.awgr.exits import check_cascade_exits, check_client_host
from bot.vpn.utils.remnawave.adapter import RemnawaveAdapter


class Container:
    """DI-контейнер приложения.

    Отвечает за создание и связывание зависимостей:
    API-клиентов, адаптеров, сервисов и инфраструктуры (Redis, панели VPN).

    Архитектура
        APIClient:
            HTTP-клиент для backend API и панелей (Remnawave, AWG-Router).

        Adapters:
            Обёртки над APIClient, инкапсулирующие HTTP-запросы.

        Services:
            Бизнес-логика, использующая адаптеры.

        Redis:
            Общий RedisClient для кеша и временных данных.

    Attributes
        redis_manager (RedisClient): подключение к Redis.
        api_client (APIClient): клиент backend API.

        user_adapter (UsersAPIAdapter)
        admin_adapter (AdminAPIAdapter)
        expense_adapter (ExpenseAPIAdapter)
        subscription_adapter (SubscriptionAPIAdapter)
        payment_provider: (BasePaymentProvider)
        payment_adapter (PaymentApiAdapter)
        referral_adapter (ReferralAPIAdapter)
        vpn_adapter (VPNAPIAdapter)
        news_adapter (NewsAPIAdapter)
        scheduler_adapter (SchedulerAPIAdapter)

        remnawave (RemnawaveAdapter | None): адаптер панели Remnawave.
            `None`, если секция `[remnawave]` отсутствует в конфиге либо
            `settings_bot.remnawave.enabled=False`.
        _remnawave_client (APIClient | None): HTTP-клиент панели Remnawave
            (для shutdown). `None` синхронно с `remnawave`.

        awgr (AwgRouterAdapter | None): адаптер панели AWG-Router (каскад).
            `None`, если секция `[awgr]` отсутствует в конфиге либо
            `settings_bot.awgr.enabled=False`.
        _awgr_client (APIClient | None): HTTP-клиент панели AWG-Router
            (для shutdown). `None` синхронно с `awgr`.

        user_service (UserService)
        admin_service (AdminService)
        expense_service (ExpenseService)
        subscription_service (SubscriptionService)
        referral_service (ReferralService)
        vpn_service (VPNService)
        news_service (NewsService)
        scheduler_bot_service (SchedulerBotService)
        payment_service (PaymentService)
        notification_service (NotificationService)
        payment_webhook_service (PaymentWebhookService)
        news_broadcast_service (BroadcastService): рассылка новостей (`/news`).
        admin_broadcast_service (BroadcastService): рассылка по выбранным
            пользователям из админки — отдельный от новостей прогресс
            в Redis, свой заголовок итогового отчёта.

        redis_admin_mess_storage (RedisAdminMessageStorage)
        redis_payment_mess_storage (RedisPaymentMessageStorage)
        redis_embedding_cache (RedisEmbeddingCache)
        redis_news_broadcast_storage (RedisNewsBroadcastStorage)
        redis_admin_broadcast_storage (RedisNewsBroadcastStorage)

        bot (Bot): экземпляр aiogram Bot (используется в scheduler).

    Notes
        - Конфигурация берётся из settings_bot (api, redis, vpn).
        - Redis подключается в init().

        Контейнер не содержит бизнес-логики и не выбирает VPN-ноды —
        он только создаёт их из конфигурации.

    """

    redis_manager: RedisClient
    api_client: APIClient

    user_adapter: UsersAPIAdapter
    admin_adapter: AdminAPIAdapter
    expense_adapter: ExpenseAPIAdapter
    subscription_adapter: SubscriptionAPIAdapter
    payment_provider: BasePaymentProvider
    payment_adapter: PaymentAPIAdapter
    promo_adapter: PromoAPIAdapter
    referral_adapter: ReferralAPIAdapter
    vpn_adapter: VPNAPIAdapter
    news_adapter: NewsAPIAdapter
    scheduler_adapter: SchedulerAPIAdapter
    remnawave: RemnawaveAdapter | None
    _remnawave_client: APIClient | None
    awgr: AwgRouterAdapter | None
    _awgr_client: APIClient | None

    user_service: UserService
    admin_service: AdminService
    expense_service: ExpenseService
    subscription_service: SubscriptionService
    referral_service: ReferralService
    vpn_service: VPNService
    news_service: NewsService
    scheduler_bot_service: SchedulerBotService
    promo_service: PromoService
    payment_service: PaymentService
    notification_service: NotificationService
    payment_webhook_service: PaymentWebhookService
    news_broadcast_service: BroadcastService
    admin_broadcast_service: BroadcastService

    redis_admin_mess_storage: RedisAdminMessageStorage
    redis_payment_mess_storage: RedisPaymentMessageStorage
    redis_embedding_cache: RedisEmbeddingCache
    redis_news_broadcast_storage: RedisNewsBroadcastStorage
    redis_admin_broadcast_storage: RedisNewsBroadcastStorage

    def __init__(self, bot: Bot) -> None:
        """Инициализирует сервисы без асинхронных операций."""
        self.redis_manager = RedisClient(
            str(settings_bot.redis.url),
            default_expire=settings_bot.redis.default_expire,
        )
        self.redis_admin_mess_storage = RedisAdminMessageStorage(self.redis_manager)
        self.redis_payment_mess_storage = RedisPaymentMessageStorage(self.redis_manager)
        self.redis_embedding_cache = RedisEmbeddingCache(self.redis_manager)
        self.redis_news_broadcast_storage = RedisNewsBroadcastStorage(
            self.redis_manager
        )
        self.redis_admin_broadcast_storage = RedisNewsBroadcastStorage(
            self.redis_manager, key="admin_broadcast:pending"
        )
        self.api_client = APIClient(
            base_url=settings_bot.api.url,
            port=settings_bot.api.port,
            internal_secret=settings_bot.api.secret.get_secret_value(),
        )
        self.user_adapter = UsersAPIAdapter(client=self.api_client)
        self.admin_adapter = AdminAPIAdapter(client=self.api_client)
        self.expense_adapter = ExpenseAPIAdapter(client=self.api_client)
        self.subscription_adapter = SubscriptionAPIAdapter(client=self.api_client)
        self.payment_provider = PlategaProvider(
            merchant_id=settings_bot.payment.merchant_id.get_secret_value(),
            secret_key=settings_bot.payment.api_key.get_secret_value(),
        )
        self.payment_adapter = PaymentAPIAdapter(
            client=self.api_client, provider=self.payment_provider
        )
        self.promo_adapter = PromoAPIAdapter(client=self.api_client)
        self.referral_adapter = ReferralAPIAdapter(client=self.api_client)
        self.vpn_adapter = VPNAPIAdapter(client=self.api_client)
        self.news_adapter = NewsAPIAdapter(client=self.api_client)
        self.scheduler_adapter = SchedulerAPIAdapter(client=self.api_client)
        # 3. REMNAWAVE
        # Секция `[remnawave]` опциональна. Если её нет или `enabled=false` —
        # адаптер не создаётся, зависимые сервисы получают `None` и просто
        # не предлагают пользователю соответствующий сценарий.
        remnawave_settings = settings_bot.remnawave
        if remnawave_settings is not None and remnawave_settings.enabled:
            self._remnawave_client = APIClient(
                base_url=remnawave_settings.api_url,
                port=remnawave_settings.api_port,
                scheme=remnawave_settings.api_scheme,
            )
            self.remnawave = RemnawaveAdapter(
                api_client=self._remnawave_client,
                token=remnawave_settings.token.get_secret_value(),
                squads=remnawave_settings.squads,
                tier_map=remnawave_settings.tier_map,
                prefix=remnawave_settings.api_prefix,
                extra_headers=remnawave_settings.extra_headers,
            )
        else:
            self._remnawave_client = None
            self.remnawave = None

        # 4. AWG-ROUTER (каскад)
        # Секция `[awgr]` опциональна, как и `[remnawave]`. Клиент панели
        # выделенный, а не общий: в его cookie-jar живёт сессия панели.
        awgr_settings = settings_bot.awgr
        if awgr_settings is not None and awgr_settings.enabled:
            self._awgr_client = APIClient(
                base_url=awgr_settings.api_url,
                port=awgr_settings.api_port,
                scheme=awgr_settings.api_scheme,
                timeout=awgr_settings.timeout,
                connect_timeout=awgr_settings.connect_timeout,
            )
            self.awgr = AwgRouterAdapter(
                api_client=self._awgr_client,
                password=awgr_settings.password.get_secret_value(),
                totp_secret=awgr_settings.totp_secret.get_secret_value(),
                prefix=awgr_settings.prefix,
            )
        else:
            self._awgr_client = None
            self.awgr = None

        self.user_service = UserService(adapter=self.user_adapter)
        self.admin_service = AdminService(adapter=self.admin_adapter)
        self.expense_service = ExpenseService(adapter=self.expense_adapter)
        self.referral_service = ReferralService(adapter=self.referral_adapter)
        self.promo_service = PromoService(adapter=self.promo_adapter)
        self.payment_service = PaymentService(
            adapter=self.payment_adapter, provider=self.payment_provider
        )
        self.vpn_service = VPNService(
            adapter=self.vpn_adapter,
            user_adapter=self.user_adapter,
            remnawave=self.remnawave,
            awgr=self.awgr,
        )
        self.subscription_service = SubscriptionService(
            adapter=self.subscription_adapter,
            user_adapter=self.user_adapter,
            payment_service=self.payment_service,
            vpn_service=self.vpn_service,
        )
        self.notification_service = NotificationService(
            bot=bot, payment_mess_storage=self.redis_payment_mess_storage
        )

        self.payment_webhook_service = PaymentWebhookService(
            payment_service=self.payment_service,
            subscription_service=self.subscription_service,
            notification_service=self.notification_service,
        )
        self.news_service = NewsService(adapter=self.news_adapter)
        self.news_broadcast_service = BroadcastService(
            bot=bot,
            logger=logger,  # type: ignore[arg-type]
            broadcast_storage=self.redis_news_broadcast_storage,
            summary_title="📰 Рассылка новостей",
        )
        self.admin_broadcast_service = BroadcastService(
            bot=bot,
            logger=logger,  # type: ignore[arg-type]
            broadcast_storage=self.redis_admin_broadcast_storage,
            summary_title="📢 Рассылка по выбранным пользователям",
        )
        self.scheduler_bot_service = SchedulerBotService(
            bot=bot,
            adapter=self.scheduler_adapter,
            vpn_adapter=self.vpn_adapter,
            remnawave=self.remnawave,
            awgr=self.awgr,
        )

    async def init(self) -> None:
        """Асинхронно инициализирует сервисы, требующие await."""
        await self.redis_manager.connect()
        await self._check_cascade_exits()

    async def _check_cascade_exits(self) -> None:
        """Сверяет выходы из конфига с теми, что есть на панели AWG-Router.

        Проверяются `cascade_exit` нод (кнопки локаций) и группы
        `[awgr.tier_exits]` (кнопка «RU авто»). Опечатка в конфиге или
        удалённый на панели выход иначе всплыли бы только у первого
        пользователя, нажавшего кнопку. Старт при этом не прерывается: панель
        бывает недоступна временно, а остальные сценарии бота (подписки,
        оплата, Remnawave) от неё не зависят.
        """
        awgr_settings = settings_bot.awgr
        if self.awgr is None or awgr_settings is None:
            return

        problem = await check_client_host(self.awgr, awgr_settings.client_host)
        if problem:
            logger.error("Каскад: {}", problem)

        refs = {
            f"нода {name}": node.cascade_exit
            for name, node in settings_bot.vpn.nodes.items()
            if node.cascade_exit is not None
        }
        refs.update(
            {
                f"тариф {tier} → {ref}": ref
                for tier, group in awgr_settings.tier_exits.items()
                for ref in group
            }
        )
        if not refs:
            return

        for check in await check_cascade_exits(self.awgr, refs):
            if check.ok:
                logger.info(
                    "Каскад: {} -> выход панели {!r} ({})",
                    check.source,
                    check.ref,
                    check.exit_id,
                )
            else:
                logger.error(
                    "Каскад: выход {!r} ({}) не подтверждён панелью — "
                    "выдача таких конфигов упадёт: {}",
                    check.ref,
                    check.source,
                    check.error,
                )

    async def shutdown(self) -> None:
        """Асинхронно завершает работу сервисов."""
        await self.redis_manager.disconnect()
        await self.api_client.close()
        if self._remnawave_client is not None:
            await self._remnawave_client.close()
        if self._awgr_client is not None:
            await self._awgr_client.close()
