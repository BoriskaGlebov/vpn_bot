from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from bot.vpn.utils.awgr.exceptions import AwgrError


class CascadePanel(Protocol):
    """То, что нужно сверке конфига от адаптера панели AWG-Router."""

    async def resolve_exit(self, ref: str) -> str:
        """Возвращает идентификатор выхода по ссылке из конфига."""
        ...

    async def fetch_state(self) -> dict[str, Any]:
        """Возвращает состояние панели."""
        ...


async def check_client_host(adapter: CascadePanel, client_host: str) -> str:
    """Проверяет, что панель примет заданный адрес сервера для клиентов.

    Адрес (`[awgr] client_host`) обязан быть среди адресов панели: её
    основного, выбранного «для всех» и дополнительных. Чужой адрес она
    отклоняет при создании клиента, то есть выдача падала бы у первого же
    пользователя. Проверка нужна и затем, что по умолчанию панель
    подставляет клиентам свой внешний IP — при смене IP сервера все
    выданные конфиги перестанут работать.

    Недоступность панели возвращается текстом, а не исключением, — как и
    расхождение в адресе. Вызывающий код здесь — старт бота, и упавшая
    панель не должна мешать ему подняться: подписки, оплата и Remnawave от
    каскада не зависят.

    Args:
        adapter: Адаптер панели.
        client_host: Значение `[awgr] client_host`; пустое — проверять нечего.

    Returns
        str: Пустая строка, если всё в порядке, иначе текст проблемы для лога.

    """
    if not client_host:
        return ""
    try:
        state = await adapter.fetch_state()
    except AwgrError as exc:
        return f"адрес {client_host!r} не сверен — панель не ответила: {exc}"
    choices = (state.get("hosts") or {}).get("choices") or []
    if client_host in choices:
        return ""
    return (
        f"адрес {client_host!r} не задан на панели (её адреса: {choices}) — "
        f"добавьте его в «Сервер → Дополнительные адреса» либо выберите "
        f"как адрес для клиентов, иначе панель отклонит создание клиента"
    )


@dataclass(frozen=True, slots=True)
class ExitCheck:
    """Результат сверки одной ссылки на выход панели.

    Attributes
        source (str): Кто ссылается на выход — для сообщения в логе (нода
            локации или группа тарифа «RU авто»).
        ref (str): Ссылка на выход из конфига.
        exit_id (str | None): Идентификатор выхода на панели; `None`, если
            ссылку не удалось разрешить.
        error (str): Текст ошибки. Пустой, если всё в порядке.

    """

    source: str
    ref: str
    exit_id: str | None
    error: str

    @property
    def ok(self) -> bool:
        """Ссылка разрешилась в существующий выход панели."""
        return self.exit_id is not None


async def check_cascade_exits(
    adapter: CascadePanel, refs: Mapping[str, str]
) -> list[ExitCheck]:
    """Сверяет ссылки на выходы из конфига с тем, что реально есть на панели.

    Проверяются обе настройки: `cascade_exit` нод (кнопки локаций) и группы
    `[awgr.tier_exits]` (кнопка «RU авто»). Опечатка в конфиге или удалённый
    на панели выход иначе всплывут только у первого пользователя, нажавшего
    кнопку. Ошибки не поднимаются: вызывающий код (старт бота) должен
    сообщить о проблеме, но не падать — панель бывает недоступна временно,
    а остальные сценарии бота от неё не зависят.

    Args:
        adapter: Адаптер панели (`AwgRouterAdapter`).
        refs: Ссылки на выходы по подписи источника (`ExitCheck.source`).

    Returns
        list[ExitCheck]: По записи на ссылку, в порядке переданного
            отображения.

    """
    results: list[ExitCheck] = []
    for source, ref in refs.items():
        try:
            exit_id = await adapter.resolve_exit(ref)
        except AwgrError as exc:
            results.append(
                ExitCheck(source=source, ref=ref, exit_id=None, error=str(exc))
            )
        else:
            results.append(ExitCheck(source=source, ref=ref, exit_id=exit_id, error=""))
    return results
