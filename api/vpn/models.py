from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import JSON
from sqlalchemy import Enum as SQLEnum
from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from api.core.database import Base, int_pk
from api.vpn.locations import resolve_location

if TYPE_CHECKING:
    from api.users.models import User


class VPNConfigStatus(str, Enum):
    """Статус жизненного цикла конфигурации VPN."""

    ACTIVE = "active"
    PENDING_DELETE = "pending_delete"
    DELETED = "deleted"


# node_name и protocol — не SQLEnum (postgres native enum), а обычные строки.
# node_name валидируется на уровне кода по settings_bot.vpn.nodes, чтобы не
# дублировать список серверов в БД. protocol хранит конкретный протокол/версию
# (значения `VPNProtocol`: wg_v2, wg_v3, vless_reality_tcp, ...) — список будет
# расти, а native enum потребовал бы ALTER TYPE на каждое новое значение.
class VPNConfig(Base):
    """Модель VPN-конфигурации (WireGuard/AmneziaWG, подписка Remnawave).

    Attributes
        id (int): Уникальный идентификатор записи.
        user_id (int): Внешний ключ на пользователя.
        file_name (str): Название файла конфига (например, `amnezia_wg_abc123.conf`).
        pub_key (str): Публичный ключ WireGuard пользователя.
        node_name (str | None): Имя ноды/локации (ключ в settings_bot.vpn.nodes,
            например "main", "sof", "fi", "waw"). Позволяет обращаться сразу
            к нужному серверу вместо перебора всех локаций.
        backend (str | None): Каким адаптером обслуживается конфиг, значения
            из `VPNBackend`.
        protocol (str | None): Конкретный протокол/версия внутри бэкенда,
            значения из `VPNProtocol`. Для подписки панели — несколько
            значений через запятую в одной строке (по одному на inbound).
            Назначение — отображение человеком (в админке); обратный разбор
            этой строки в проекте не нужен и не реализован — туда не стоит
            добавлять логику, которая бы её парсила.
        config_ids (list | None): Для панельных бэкендов — идентификаторы на панели
            (по одному на каждый inbound этой подписки), нужен для точечного
            удаления/продления без перебора.
        status_reason (str | None): Причина перевода в `PENDING_DELETE` —
            либо выбранная администратором при массовом действии в админке
            (протокол сменился, нода выведена из эксплуатации и т.п.), либо
            проставленная планировщиком автоматически (истекла подписка,
            превышен лимит устройств). Показывается в админке, в уведомлении
            администраторам и в уведомлении САМОМУ пользователю об удалении
            его конфига (см. `api/scheduler/services.py:_handle_pending_delete_configs`) —
            текст, выбранный/введённый администратором, должен быть написан
            понятно для пользователя, а не только для внутреннего учёта.
        created_at (datetime): Дата и время создания конфига.
        user (User): Пользователь, которому принадлежит конфиг.
        location (str): Локация конфига для админки — страна ноды либо
            «все локации» у подписки Remnawave, у которой ноды нет
            (см. `api/vpn/locations.py`). Не хранится отдельным полем в БД.

    """

    id: Mapped[int_pk]
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    pub_key: Mapped[str] = mapped_column(String(255), unique=False, nullable=False)
    status: Mapped[VPNConfigStatus] = mapped_column(
        SQLEnum(VPNConfigStatus, name="vpn_config_status"),
        default=VPNConfigStatus.ACTIVE,
        nullable=False,
    )
    node_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    backend: Mapped[str | None] = mapped_column(String(20), nullable=True)
    protocol: Mapped[str | None] = mapped_column(String(50), nullable=True)
    config_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    user: Mapped["User"] = relationship(
        "User", back_populates="vpn_configs", lazy="selectin"
    )

    def __str__(self) -> str:
        """Строковое представление для отладки и логов."""
        return f"VPNConfig({self.file_name}, user_id={self.user_id})"

    @property
    def location(self) -> str:
        """Локация конфига, резолвится из `backend`/`node_name` (#442)."""
        return resolve_location(self.backend, self.node_name)
