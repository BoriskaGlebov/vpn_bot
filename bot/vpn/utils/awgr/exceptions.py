from bot.app_error.base_error import PanelError


class AwgrError(PanelError):
    """Базовая ошибка при работе с панелью AWG-Router.

    Наследуется от `PanelError` (а тот — от `AppError`), чтобы попадать в
    общий `ErrorHandlerMiddleware` и превращаться в понятный пользователю
    `ErrorEnvelope`, а не в generic "unexpected_error".

    Args:
        message (str): Описание ошибки.
        details (dict | None): Дополнительные диагностические данные.
        cause (Optional[Exception]): Исходное исключение, если это обёртка.

    """

    code: str = "awgr_error"
    status_code: int = 502


class AwgrAuthError(AwgrError):
    """Не удалось авторизоваться в панели AWG-Router.

    Поднимается, когда панель отвергла пароль/код либо потребовала код, а
    `totp_secret` в настройках не задан. В отличие от истёкшей сессии
    (её адаптер молча продлевает повторным логином), это ошибка настройки —
    сама себя она не починит.

    Args:
        reason (str): Причина отказа, присланная панелью.

    """

    code = "awgr_auth_error"
    status_code = 401

    def __init__(self, reason: str = "") -> None:
        super().__init__(
            message=f"Не удалось авторизоваться в панели AWG-Router: {reason}",
            details={"reason": reason},
        )
        self.reason = reason


class AwgrClientNotFoundError(AwgrError):
    """Клиент не найден на панели AWG-Router (404).

    Args:
        public_key (str): Публичный ключ клиента, по которому шёл запрос.

    """

    code = "awgr_client_not_found"
    status_code = 404

    def __init__(self, public_key: str) -> None:
        super().__init__(
            message=f"Клиент '{public_key}' не найден на панели AWG-Router",
            details={"public_key": public_key},
        )
        self.public_key = public_key


class AwgrExitNotFoundError(AwgrError):
    """В панели нет выхода, указанного в `cascade_exit` ноды.

    Ошибка конфигурации, а не сбой: выход удалили либо переименовали, а в
    `app_config*.toml` осталась старая ссылка. В сообщение попадают имена
    существующих выходов — иначе непонятно, на что чинить конфиг.

    Args:
        ref (str): Значение `cascade_exit` из конфига.
        available (list[str]): Имена выходов, которые на панели есть.

    """

    code = "awgr_exit_not_found"
    status_code = 404

    def __init__(self, ref: str, available: list[str]) -> None:
        known = ", ".join(available) or "ни одного"
        super().__init__(
            message=(f"Выход '{ref}' не найден на панели AWG-Router. Есть: {known}"),
            details={"ref": ref, "available": available},
        )
        self.ref = ref
        self.available = available


class AwgrRequestError(AwgrError):
    """Панель AWG-Router ответила ошибкой на запрос (4xx/5xx).

    Args:
        action (str): Операция, в рамках которой произошла ошибка
            (например, "POST /api/users").
        reason (str): Причина отказа, присланная панелью.
        status_code (int): HTTP-статус ответа панели.

    """

    code = "awgr_request_error"

    def __init__(self, action: str, reason: str = "", status_code: int = 502) -> None:
        super().__init__(
            message=f"Панель AWG-Router вернула ошибку при '{action}': {reason}",
            details={"action": action, "reason": reason},
        )
        self.status_code = status_code
        self.action = action
        self.reason = reason
