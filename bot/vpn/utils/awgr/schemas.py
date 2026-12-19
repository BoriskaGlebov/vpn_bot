from pydantic import BaseModel, ConfigDict


class AwgrBaseModel(BaseModel):
    """Базовая модель ответов панели AWG-Router.

    `extra="ignore"`: `GET /api/state` отдаёт десятки полей на каждый объект
    (трафик, лимиты, счётчики балансировки), а боту нужны единицы — перечислять
    остальные значило бы ломаться на каждом обновлении панели.
    """

    model_config = ConfigDict(extra="ignore")


class AwgrClientConfig(AwgrBaseModel):
    """Конфиг клиента, каким его отдаёт `GET /api/users/{pk}/config`.

    Attributes
        conf (str): Текст `.conf` (`[Interface]`/`[Peer]`) — он же кодируется
            в QR-код.
        link (str): Готовая ссылка `vpn://…` для импорта в AmneziaVPN. Панель
            собирает её сама (`app/awgserver.py::vpn_link`) ровно тем же
            форматом, которым бот собирает `.vpn` для прямого пути, поэтому
            каскаду достаточно записать её в файл.
        filename (str): Имя файла, предложенное панелью. Боту не нужно — он
            именует файлы по своей схеме (`WG<PREFIX><имя>.conf`), поле здесь
            ради полноты ответа.
        name (str): Имя клиента на панели.

    """

    conf: str
    link: str = ""
    filename: str = ""
    name: str = ""


class AwgrExitHealth(AwgrBaseModel):
    """Состояние выхода по данным проверок панели.

    Attributes
        state (str): "up" — выход отвечает, "down" — нет. Панель может
            прислать и другое значение, поэтому поле строковое.

    """

    state: str = "unknown"


class AwgrExit(AwgrBaseModel):
    """Выход (exit) панели — туннель в страну назначения.

    Attributes
        id (str): Внутренний идентификатор (`u<hex>`), с которым панель
            принимает `outbound = up:<id>`. В интерфейсе не показывается.
        name (str): Имя, которое выходу дал администратор ("GERMANY").
        num (int | None): Порядковый номер выхода.
        iface (str): Имя сетевого интерфейса выхода ("awgr5") — именно его
            панель показывает рядом с именем.
        enabled (bool): Выход включён.
        health (AwgrExitHealth): Состояние по проверкам панели.

    """

    id: str
    name: str = ""
    num: int | None = None
    iface: str = ""
    enabled: bool = True
    health: AwgrExitHealth = AwgrExitHealth()
