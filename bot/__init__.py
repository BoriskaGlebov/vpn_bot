"""Пакет Telegram-бота.

Здесь же гасится предупреждение asyncssh про DSA: `cryptography` 51 пометила
алгоритм устаревшим, а `asyncssh` 2.24.2 (последняя версия) всё ещё держит типы
DSA в аннотациях на уровне модуля, поэтому предупреждение печатается при каждом
старте и на каждой перезагрузке uvicorn. Сам проект DSA не использует — к нодам
бот ходит по ed25519/rsa, так что гасится только шум.

Фильтр стоит именно здесь: `bot/__init__.py` выполняется раньше любого `bot.*`,
то есть раньше, чем `bot/vpn/utils/ssh_transport.py` импортирует asyncssh.
Категория указана явным классом — `CryptographyDeprecationWarning` наследуется
от `UserWarning`, а не от `DeprecationWarning`, поэтому отфильтровать его
по `DeprecationWarning` нельзя.
"""

import warnings

from cryptography.utils import CryptographyDeprecationWarning

warnings.filterwarnings(
    "ignore",
    message="DSA is deprecated",
    category=CryptographyDeprecationWarning,
    module=r"asyncssh\.crypto\..*",
)
