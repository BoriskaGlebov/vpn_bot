"""Проверка связи с панелью AWG-Router и сверка `cascade_exit` всех нод.

Логинится в панель теми же учётными данными, что и бот (`[awgr]` +
`AWGR_PASSWORD`/`AWGR_TOTP_SECRET`), печатает её выходы и проверяет, что
`cascade_exit` каждой ноды в них разрешается. Нужен при настройке каскада:
внутренний id выхода панель в интерфейсе не показывает.

Запуск из корня репозитория (именно модулем — иначе `bot.` не импортируется):
    python -m scripts.awgr_exits
"""

from __future__ import annotations

import asyncio
import sys

from bot.core.config import settings_bot
from bot.integrations.api_client import APIClient
from bot.vpn.utils.awgr.adapter import AwgRouterAdapter
from bot.vpn.utils.awgr.exceptions import AwgrError
from bot.vpn.utils.awgr.exits import check_cascade_exits


async def report() -> int:
    """Печатает выходы панели и результат сверки `cascade_exit` нод.

    Returns
        int: 0 — панель отвечает и все `cascade_exit` разрешились,
            1 — панель недоступна, не настроена либо ссылка на выход битая.

    """
    awgr = settings_bot.awgr
    if awgr is None or not awgr.enabled:
        print("❌ Секция [awgr] отсутствует или enabled=false")
        return 1

    client = APIClient(
        base_url=awgr.api_url, port=awgr.api_port, scheme=awgr.api_scheme
    )
    adapter = AwgRouterAdapter(
        api_client=client,
        password=awgr.password.get_secret_value(),
        totp_secret=awgr.totp_secret.get_secret_value(),
        prefix=awgr.prefix,
    )

    print(f"Панель: {client.base_url}{awgr.prefix}")
    try:
        exits = await adapter.fetch_exits()
        print(f"\nВыходы панели ({len(exits)}):")
        for exit_ in exits:
            state = exit_.health.state
            flag = "✅" if exit_.enabled and state == "up" else "⚠️"
            print(f"  {flag} {exit_.name or '—':<20} {exit_.iface:<8} id={exit_.id}")

        print("\nСверка cascade_exit нод:")
        for name, node in settings_bot.vpn.nodes.items():
            if node.cascade_exit is None:
                print(f"  ·  {name:<6} каскад не настроен (прямой путь)")

        refs = {
            f"нода {name}": node.cascade_exit
            for name, node in settings_bot.vpn.nodes.items()
            if node.cascade_exit is not None
        }
        awgr_settings = settings_bot.awgr
        if awgr_settings is not None:
            refs.update(
                {
                    f"тариф {tier} → {ref}": ref
                    for tier, group in awgr_settings.tier_exits.items()
                    for ref in group
                }
            )
        checks = await check_cascade_exits(adapter, refs)
        for check in checks:
            if check.ok:
                print(f"  ✅ {check.source:<28} {check.ref!r} -> {check.exit_id}")
            else:
                print(f"  ❌ {check.source:<28} {check.ref!r}: {check.error}")
        return 0 if all(check.ok for check in checks) else 1
    except AwgrError as exc:
        print(f"❌ {exc}")
        return 1
    finally:
        await client.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(report()))
