from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from bot.vpn.utils.awgr.exceptions import AwgrError


class ExitResolver(Protocol):
    """То, что нужно сверке от адаптера панели: превратить ссылку в id выхода."""

    async def resolve_exit(self, ref: str) -> str:
        """Возвращает идентификатор выхода по ссылке из конфига."""
        ...


@dataclass(frozen=True, slots=True)
class ExitCheck:
    """Результат сверки `cascade_exit` одной ноды с выходами панели.

    Attributes
        node (str): Ключ ноды в `[vpn.nodes]`.
        ref (str): Значение `cascade_exit` из конфига.
        exit_id (str | None): Идентификатор выхода на панели; `None`, если
            ссылку не удалось разрешить.
        error (str): Текст ошибки. Пустой, если всё в порядке.

    """

    node: str
    ref: str
    exit_id: str | None
    error: str

    @property
    def ok(self) -> bool:
        """Ссылка разрешилась в существующий выход панели."""
        return self.exit_id is not None


async def check_cascade_exits(
    adapter: ExitResolver, refs: Mapping[str, str]
) -> list[ExitCheck]:
    """Сверяет `cascade_exit` нод с выходами, которые реально есть на панели.

    Опечатка в конфиге или удалённый на панели выход иначе всплывут только у
    первого пользователя, нажавшего кнопку локации. Ошибки не поднимаются:
    вызывающий код (старт бота) должен сообщить о проблеме, но не падать —
    панель бывает недоступна временно, а остальные сценарии бота от неё
    не зависят.

    Args:
        adapter: Адаптер панели (`AwgRouterAdapter`).
        refs: Ссылки на выходы по ключу ноды — `cascade_exit` тех нод, у
            которых он задан.

    Returns
        list[ExitCheck]: По записи на ноду, в порядке переданного отображения.

    """
    results: list[ExitCheck] = []
    for node, ref in refs.items():
        try:
            exit_id = await adapter.resolve_exit(ref)
        except AwgrError as exc:
            results.append(ExitCheck(node=node, ref=ref, exit_id=None, error=str(exc)))
        else:
            results.append(ExitCheck(node=node, ref=ref, exit_id=exit_id, error=""))
    return results
