"""Запись комплекта файлов конфига пользователю: `.conf`, `.vpn` и QR-код.

Модуль ничего не знает ни про SSH, ни про панель: на вход — готовый текст
конфига и ссылка `vpn://`, на выход — три файла. Так его используют оба пути
выдачи:

- прямой (`bot/vpn/utils/amnezia_wg.py`) — текст и ссылку собирает сам
  SSH-клиент по данным ноды;
- каскадный (панель AWG-Router) — и текст, и ссылку отдаёт сама панель
  (`GET /api/users/{pk}/config`), собирать нечего.

Имена файлов одинаковы у обоих путей: пользователь не должен замечать, каким
способом бот добыл его конфиг.
"""

import asyncio
from pathlib import Path

import aiofiles
import qrcode

from bot.core.config import settings_bot

# Временные пользовательские файлы — не внутрь пакета (`Path(__file__)`):
# в контейнере это слой образа, содержимое теряется при пересборке, а при
# read-only ФС запись упадёт. `bot/vpn/router.py` удаляет эти файлы сразу
# после отправки пользователю, постоянное хранилище не нужно.
USER_CFG_DIR = settings_bot.vpn.user_cfg_dir


def _target(filename: str) -> Path:
    """Готовит каталог для временных файлов и возвращает путь к файлу."""
    USER_CFG_DIR.mkdir(parents=True, exist_ok=True)
    return USER_CFG_DIR / filename


def _named(name: str, prefix: str, suffix: str, extension: str) -> str:
    """Собирает имя файла, если на вход пришло базовое имя, а не готовое.

    Готовым считается имя, уже оканчивающееся на `.conf` — так эту проверку
    делал прямой путь выдачи до выноса кода сюда, и у `.vpn` она тоже была по
    `.conf`, а не по `.vpn`. Поведение сохранено ради вызовов, которые
    передают полное имя файла.

    Args:
        name: Базовое имя либо готовое имя файла.
        prefix: Префикс локации ("DE", "SOF").
        suffix: Приставка типа файла ("WG", "VPN", "QR").
        extension: Расширение с точкой (".conf", ".vpn", ".png").

    Returns
        str: Имя файла.

    """
    if name.endswith(".conf"):
        return name
    return f"{suffix}{prefix}{name}{extension}"


async def write_conf(name: str, location_prefix: str, conf_text: str) -> Path:
    """Сохраняет текст `.conf` для импорта в клиент AmneziaWG.

    Args:
        name: Базовое имя файла (без расширения).
        location_prefix: Префикс локации для имени файла ("DE", "SOF").
        conf_text: Текст конфига (`[Interface]`/`[Peer]`).

    Returns
        Path: Путь к файлу — вызывающий удаляет его после отправки.

    """
    path = _target(_named(name, location_prefix, "WG", ".conf"))
    async with aiofiles.open(path, "w", encoding="utf-8") as f:
        await f.write(conf_text)
    return path


async def write_vpn_link(name: str, location_prefix: str, vpn_link: str) -> Path:
    """Сохраняет ссылку `vpn://…` файлом для импорта в AmneziaVPN.

    Args:
        name: Базовое имя файла (без расширения).
        location_prefix: Префикс локации для имени файла.
        vpn_link: Готовая ссылка вида `vpn://<base64>`.

    Returns
        Path: Путь к файлу.

    """
    path = _target(_named(name, location_prefix, "VPN", ".vpn"))
    async with aiofiles.open(path, "w") as f:
        await f.write(vpn_link)
    return path


async def write_qr_code(name: str, location_prefix: str, conf_text: str) -> Path:
    """Сохраняет QR-код с конфигом AmneziaWG как PNG.

    QR кодирует тот же самый текст `.conf`, что уже пишется в файл — без
    сжатия и без обёртки `vpn://`. Именно так генерирует QR для AmneziaWG сам
    клиент AmneziaVPN (см. `exportController.cpp::generateAwgConfig` в
    исходниках amnezia-client): там для QR тоже берётся сырой текст конфига,
    а не JSON/`vpn://` (последний используется только для QR полного доступа
    к серверу).

    Args:
        name: Базовое имя файла (без расширения).
        location_prefix: Префикс локации для имени файла.
        conf_text: Текст конфига, который кодируется в QR.

    Returns
        Path: Путь к PNG-файлу.

    """
    path = _target(name if name.endswith(".png") else f"QR{location_prefix}{name}.png")

    def _build_and_save() -> None:
        image = qrcode.make(
            conf_text, error_correction=qrcode.constants.ERROR_CORRECT_L
        )
        image.save(path)

    await asyncio.to_thread(_build_and_save)
    return path


async def write_bundle(
    *, name: str, location_prefix: str, conf_text: str, vpn_link: str
) -> tuple[Path, Path, Path]:
    """Пишет весь комплект файлов: `.conf`, `.vpn` и QR-код.

    Args:
        name: Базовое имя файлов (без расширения).
        location_prefix: Префикс локации для имён файлов.
        conf_text: Текст конфига.
        vpn_link: Готовая ссылка `vpn://…`.

    Returns
        tuple[Path, Path, Path]: Пути к `.conf`, `.vpn` и PNG — в том
            порядке, в котором их отправляет роутер.

    """
    return (
        await write_conf(name, location_prefix, conf_text),
        await write_vpn_link(name, location_prefix, vpn_link),
        await write_qr_code(name, location_prefix, conf_text),
    )
