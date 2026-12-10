from dataclasses import asdict
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from loguru import logger

from bot.core.config import settings_bot
from bot.notification.services import NotificationService
from bot.payment.adapter import PaymentAPIAdapter
from bot.payment.dto import CreatedPaymentDTO, CreatePaymentDTO, PaymentWebhookDTO
from bot.payment.exceptions import PaymentAmountMismatchError, PaymentUnknownStatusError
from bot.payment.providers.payment_client import BasePaymentProvider
from bot.payment.schemas import (
    SConfirmPaymentResponse,
    SCreatePayment,
    SPaymentTransactionResponse,
)
from shared.enums.payment_enum import PaymentStatus
from shared.enums.subscription_enum import ToggleSubscriptionMode

if TYPE_CHECKING:
    from subscription.services import SubscriptionService

# Допуск на округление копеек при вычислении суммы с комиссией.
AMOUNT_ROUNDING_TOLERANCE = Decimal("0.01")


def _amount_matches_expected(received: Decimal, expected: int) -> bool:
    """Проверяет, что сумма вебхука — это транзакция без/с известной комиссией шлюза.

    Platega перекладывает на клиента свою комиссию эквайринга и в вебхуке
    присылает сумму, реально списанную с клиента — она больше суммы
    транзакции в БД на процент комиссии, который зависит от способа оплаты/
    банка клиента на стороне Platega (наблюдались надбавки 11% и 12%:
    149 -> 165.39 / 166.88). Известные ставки заданы в конфиге
    (`settings_bot.payment.gateway_commission_rates`), а не захардкожены —
    при появлении новой ставки у провайдера её достаточно дописать туда,
    без изменений кода.

    Args:
        received: Сумма, присланная провайдером в вебхуке.
        expected: Сумма транзакции, ожидаемая по данным БД (без комиссии).

    Returns
        bool: True, если `received` совпадает с `expected` либо с `expected`,
        увеличенным на одну из `settings_bot.payment.gateway_commission_rates`
        (с округлением до копеек и допуском `AMOUNT_ROUNDING_TOLERANCE`).

    """
    expected_decimal = Decimal(expected)
    candidates = [expected_decimal] + [
        (expected_decimal * (1 + rate)).quantize(AMOUNT_ROUNDING_TOLERANCE)
        for rate in settings_bot.payment.gateway_commission_rates
    ]
    return any(
        abs(received - candidate) <= AMOUNT_ROUNDING_TOLERANCE
        for candidate in candidates
    )


class PaymentService:
    """Сервис платежей — оркестрирует создание/подтверждение/отмену транзакций.

    Связывает внутренний Payment API (через `PaymentAPIAdapter`) с внешним
    платёжным шлюзом (через `BasePaymentProvider`).
    """

    def __init__(
        self, adapter: PaymentAPIAdapter, provider: BasePaymentProvider
    ) -> None:
        self.adapter = adapter
        self.provider = provider

    async def create_transaction(
        self,
        amount: int,
        subscription_months: int,
        is_premium: bool,
        is_founder: bool,
        promo_code: str | None = None,
    ) -> SCreatePayment:
        """Создаёт транзакцию во внутреннем API и платёж у провайдера.

        Args:
            amount: Сумма платежа в минимальных единицах. Если передан
                `promo_code`, это базовая цена до скидки — api/ сам
                пересчитывает итоговую сумму и возвращает её в ответе.
            subscription_months: Количество месяцев подписки.
            is_premium: Флаг премиум-подписки.
            is_founder: Флаг пользователя-основателя.
            promo_code: Код промокода, если пользователь его применил.

        Returns
            SCreatePayment: Ссылка на оплату и данные созданной транзакции
            (с итоговой, уже дисконтированной суммой в `amount`).

        """
        logger.info(
            "Создание транзакции: amount={} months={} premium={} founder={} promo={}",
            amount,
            subscription_months,
            is_premium,
            is_founder,
            promo_code,
        )
        api_res = await self.adapter.create_transaction(
            amount=amount,
            subscription_months=subscription_months,
            is_premium=is_premium,
            is_founder=is_founder,
            promo_code=promo_code,
        )
        if is_premium:
            sub_type = ToggleSubscriptionMode.PREMIUM
        elif is_founder:
            sub_type = ToggleSubscriptionMode.FOUNDER
        else:
            sub_type = ToggleSubscriptionMode.STANDARD
        # api_res.amount — итоговая сумма из api/ (при промокоде это уже
        # сумма со скидкой), а не исходный `amount`: провайдер должен
        # запросить у клиента ровно то, что записано в транзакции, иначе
        # сверка суммы вебхука (`_amount_matches_expected`) не совпадёт.
        payment_data = CreatePaymentDTO(
            amount=api_res.amount,
            currency="RUB",
            order_id=str(api_res.id),
            description=f"Оплата {sub_type.value} подписки на {subscription_months}мес.",
        )

        prov_res: CreatedPaymentDTO = await self.provider.create_payment(
            data=payment_data
        )
        tx_final = await self.adapter.attach_provider_payment(
            transaction_id=api_res.id,
            gateway_transaction_id=prov_res.provider_payment_id,
            gateway_payload=asdict(prov_res),
        )
        logger.info(
            "Транзакция создана: id={} gateway_payment_id={}",
            tx_final.id,
            prov_res.provider_payment_id,
        )

        return SCreatePayment(
            payment_url=prov_res.payment_url,
            **tx_final.model_dump(),
        )

    async def cancel_transaction(
        self, transaction_id: UUID
    ) -> SPaymentTransactionResponse:
        """Отменяет платёжную транзакцию (по действию пользователя/админа).

        Args:
            transaction_id: UUID транзакции.

        Returns
            SPaymentTransactionResponse: Данные отменённой транзакции.

        """
        logger.info("Отмена транзакции: {}", transaction_id)
        tx_res = await self.adapter.cancel_transaction(transaction_id=transaction_id)
        return tx_res

    async def webhook_cancel_transaction(
        self, transaction_id: UUID
    ) -> SPaymentTransactionResponse:
        """Отменяет платёжную транзакцию по вебхуку платёжного провайдера.

        Args:
            transaction_id: UUID транзакции.

        Returns
            SPaymentTransactionResponse: Данные отменённой транзакции.

        """
        logger.info("Отмена транзакции по вебхуку: {}", transaction_id)
        tx_res = await self.adapter.webhook_cancel_transaction(
            transaction_id=transaction_id
        )
        return tx_res

    async def confirm_transaction(
        self, transaction_id: UUID
    ) -> SConfirmPaymentResponse:
        """Подтверждает платёжную транзакцию (администратором).

        Args:
            transaction_id: UUID транзакции.

        Returns
            SConfirmPaymentResponse: Результат подтверждения.

        """
        tx_res = await self.adapter.confirm_transaction(transaction_id=transaction_id)
        logger.info(
            "Транзакция {} подтверждена администратором, tg_id={}",
            transaction_id,
            tx_res.subscription_res.telegram_id,
        )
        return tx_res

    async def webhook_confirm_transaction(
        self, transaction_id: UUID
    ) -> SConfirmPaymentResponse:
        """Подтверждает платёжную транзакцию по вебхуку платёжного провайдера.

        Args:
            transaction_id: UUID транзакции.

        Returns
            SConfirmPaymentResponse: Результат подтверждения.

        """
        tx_res = await self.adapter.webhook_confirm_transaction(
            transaction_id=transaction_id
        )
        logger.info(
            "Транзакция {} подтверждена по вебхуку, tg_id={}",
            transaction_id,
            tx_res.subscription_res.telegram_id,
        )
        return tx_res

    async def mark_payment_started(
        self, transaction_id: UUID
    ) -> SPaymentTransactionResponse:
        """Помечает транзакцию как оплаченную пользователем (ожидает подтверждения).

        Args:
            transaction_id: UUID транзакции.

        Returns
            SPaymentTransactionResponse: Обновлённая транзакция.

        """
        tx_res = await self.adapter.mark_payment_started(transaction_id=transaction_id)

        return tx_res

    async def get_by_gateway_id(
        self, gateway_transaction_id: str
    ) -> SPaymentTransactionResponse:
        """Находит транзакцию по ID платежа во внешнем шлюзе.

        Args:
            gateway_transaction_id: ID транзакции внешнего платёжного шлюза.

        Returns
            SPaymentTransactionResponse: Найденная транзакция.

        """
        tx_res = await self.adapter.get_by_gateway_id(
            gateway_transaction_id=gateway_transaction_id
        )
        return tx_res


class PaymentWebhookService:
    """Обрабатывает входящие события вебхука платёжного провайдера."""

    def __init__(
        self,
        payment_service: PaymentService,
        subscription_service: "SubscriptionService",
        notification_service: NotificationService,
    ) -> None:
        self.payment_service = payment_service
        self.subscription_service = subscription_service
        self.notification_service = notification_service

    async def handle_event(self, event: PaymentWebhookDTO) -> None:
        """Обрабатывает событие вебхука и уведомляет пользователя о результате.

        Args:
            event: Данные события вебхука (статус платежа и ID транзакции).

        """
        tx = await self.payment_service.get_by_gateway_id(
            gateway_transaction_id=event.provider_payment_id
        )
        logger.debug(
            "Обработка вебхука: gateway_payment_id={} transaction_id={} status={}",
            event.provider_payment_id,
            tx.id,
            event.status,
        )
        if event.status == PaymentStatus.PAID:
            # Сверка суммы: без неё решение "платёж прошёл"
            # принимается по одной строке статуса из вебхука, без проверки
            # содержимого (подпись Platega привязана к нашим же заголовкам,
            # а не к телу, см. docstring `verify_webhook`).
            if event.amount is None or not _amount_matches_expected(
                event.amount, tx.amount
            ):
                logger.error(
                    "Сумма вебхука не совпадает с суммой транзакции: "
                    "transaction_id={} tx_amount={} webhook_amount={}",
                    tx.id,
                    tx.amount,
                    event.amount,
                )
                raise PaymentAmountMismatchError(
                    transaction_id=tx.id,
                    expected_amount=tx.amount,
                    received_amount=event.amount,
                )
            # Через subscription_service, а не payment_service напрямую: она
            # после подтверждения транзакции и продления подписки в БД ещё
            # приводит Remnawave-конфиги пользователя к оплаченному
            # состоянию (см. `SubscriptionService._apply_remnawave_after_payment`).
            confirm = await self.subscription_service.webhook_confirm_transaction(tx.id)
            logger.info(
                "Платёж подтверждён: transaction_id={} tg_id={} amount={}",
                tx.id,
                tx.tg_id,
                tx.amount,
            )

            await self.notification_service.notify_payment_confirmed(
                confirm, provider_name=self.payment_service.provider.provider_name
            )

        elif event.status == PaymentStatus.FAILED:
            await self.payment_service.webhook_cancel_transaction(tx.id)
            logger.warning(
                "Платёж не прошёл: transaction_id={} tg_id={} chargeback={}",
                tx.id,
                tx.tg_id,
                event.is_chargeback,
            )

            await self.notification_service.notify_payment_failed(
                transaction_id=tx.id,
                tg_id=tx.tg_id,
                is_chargeback=event.is_chargeback,
            )

        elif event.is_unknown_status:
            # Статус не входит в известный набор (CONFIRMED/CANCELED/
            # CHARGEBACKED). Транзакция остаётся в PENDING, но в
            # отличие от штатного "платёж пока не завершён" требует внимания
            # администратора: иначе зависнет в PENDING навсегда без единого
            # уведомления, если это новый терминальный статус провайдера.
            logger.error(
                "Платёжный провайдер прислал неизвестный статус: "
                "transaction_id={} tg_id={} provider_status={}",
                tx.id,
                tx.tg_id,
                event.raw_data.get("status"),
            )
            raise PaymentUnknownStatusError(
                transaction_id=tx.id,
                provider_status=event.raw_data.get("status"),
            )
