"""Формат ссылки AmneziaVPN (`vpn://…`) — разбор `.conf` и сборка ссылки.

Ссылку собирает и прямой путь выдачи (`amnezia_wg.py`, из данных ноды), и
каскадный (из текста `.conf`, который отдала панель AWG-Router). Панель умеет
отдавать свою готовую ссылку, но в ней `description` — восемь цифр от ключа
клиента (`conf_label` в её `app/users.py`), и в приложении подключение
называется "14998723" вместо локации. Название локации пользователю нужнее,
поэтому ссылку для каскада бот собирает сам, из того же текста конфига.
"""

import base64
import json
import struct
import zlib
from collections.abc import Mapping
from typing import Any

# Поля `.conf`, у которых в payload AmneziaVPN есть своё место; всё остальное
# (параметры обфускации Jc/S1/H1/I1…) кладётся в `last_config` как есть.
KNOWN_CONF_FIELDS = frozenset(
    {
        "Address",
        "DNS",
        "PrivateKey",
        "PublicKey",
        "PresharedKey",
        "PreSharedKey",
        "AllowedIPs",
        "Endpoint",
        "PersistentKeepalive",
    }
)


def parse_wg_conf(conf_text: str) -> dict[str, str]:
    """Разбирает текст `.conf` в плоский словарь полей.

    Секции `[Interface]` и `[Peer]` сливаются в один словарь — ровно в том
    виде, в каком их отдаёт `AsyncSSHClientWG._build_wg_config` прямому пути,
    чтобы сборка ссылки была общей. Закомментированные строки (`# I1 = …` у
    протокола v2) тоже попадают в словарь: для AmneziaVPN это параметры
    обфускации, а не выключенные настройки.

    Args:
        conf_text: Текст конфига WireGuard/AmneziaWG.

    Returns
        dict[str, str]: Поля конфига, ключ — имя параметра.

    """
    fields: dict[str, str] = {}
    for raw in conf_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("[") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("# ").strip()
        if key:
            fields[key] = value.strip()
    return fields


def endpoint_port(fields: Mapping[str, str], default: int = 0) -> int:
    """Достаёт порт сервера из `Endpoint` (`host:port`).

    Args:
        fields: Поля конфига (см. `parse_wg_conf`).
        default: Что вернуть, если порт не разобрался.

    Returns
        int: Порт сервера либо `default`.

    """
    _, _, port = (fields.get("Endpoint") or "").rpartition(":")
    try:
        return int(port)
    except ValueError:
        return default


def encode_vpn_uri(payload: dict[str, Any]) -> str:
    """Кодирует JSON-конфиг в формат ссылки/файла AmneziaVPN (``vpn://...``).

    Повторяет формат официального клиента: JSON сериализуется, сжимается
    через zlib с 4-байтовым big-endian префиксом длины несжатых данных
    (формат Qt ``qCompress``, который использует сам клиент) и кодируется
    в URL-safe base64.

    Args:
        payload (dict[str, Any]): Структура конфигурации AmneziaVPN.

    Returns
        str: Строка вида ``vpn://<base64>``.

    """
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    compressed = struct.pack(">I", len(raw)) + zlib.compress(raw)
    encoded = base64.urlsafe_b64encode(compressed).decode().rstrip("=")
    return f"vpn://{encoded}"


def build_vpn_link(
    *,
    conf_text: str,
    fields: Mapping[str, str],
    host: str,
    port: int,
    container: str,
    description: str,
    dns_servers: str,
) -> str:
    """Собирает ссылку `vpn://…` для импорта конфига в AmneziaVPN.

    Args:
        conf_text: Текст `.conf` целиком — клиент хранит его внутри payload.
        fields: Поля этого же конфига (`parse_wg_conf` либо готовый словарь
            прямого пути).
        host: Адрес сервера для подключения. Домен, а не IP: при смене IP
            сервера выданные конфиги продолжают работать.
        port: Порт сервера.
        container: Имя контейнера на сервере (`defaultContainer`).
        description: Название подключения в приложении — префикс локации
            ("DE", "SOF"), чтобы пользователь различал свои туннели.
        dns_servers: DNS-серверы строкой "первый, второй" (как в `.conf`).

    Returns
        str: Ссылка вида `vpn://<base64>`.

    """
    dns1, _, dns2 = dns_servers.partition(", ")

    last_config: dict[str, Any] = {
        "config": conf_text,
        "hostName": host,
        "port": port,
        "client_priv_key": fields.get("PrivateKey", ""),
        "client_ip": fields.get("Address", ""),
        "server_pub_key": fields.get("PublicKey", ""),
        "allowed_ips": [
            ip.strip() for ip in fields.get("AllowedIPs", "").split(",") if ip.strip()
        ],
    }
    psk = fields.get("PresharedKey") or fields.get("PreSharedKey")
    if psk:
        last_config["psk_key"] = psk
    if "PersistentKeepalive" in fields:
        last_config["persistent_keep_alive"] = fields["PersistentKeepalive"]

    for key, value in fields.items():
        if key not in KNOWN_CONF_FIELDS:
            last_config[key] = value

    payload = {
        "defaultContainer": container,
        "description": description,
        "dns1": dns1 or "1.1.1.1",
        "dns2": dns2 or "1.0.0.1",
        "hostName": host,
        "containers": [
            {
                "container": container,
                "awg": {
                    "last_config": json.dumps(last_config, ensure_ascii=False),
                    "isThirdPartyConfig": True,
                    "port": str(port),
                    "transport_proto": "udp",
                },
            }
        ],
    }
    return encode_vpn_uri(payload)
