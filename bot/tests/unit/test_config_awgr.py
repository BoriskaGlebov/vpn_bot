import pytest
from pydantic import ValidationError

from bot.core.config import (
    SUBSCRIPTION_TIERS,
    AwgrSettings,
    Settings,
    VPNNode,
    toml_loader,
)

pytestmark = pytest.mark.vpn

TIER_EXITS = {"standard": ["GERMANY"], "premium": ["GERMANY", "SOFIA"]}
TIER_MAP = {t: "standard" for t in SUBSCRIPTION_TIERS}


@pytest.mark.asyncio
async def test_section_constructs_disabled_by_default():
    """Секция без `enabled` создаётся выключенной — каскад включают явно."""
    settings = AwgrSettings(api_url="panel.example")

    assert settings.enabled is False
    assert settings.prefix == ""


@pytest.mark.asyncio
async def test_enabled_without_password_raises():
    """`enabled=true` без пароля роняет старт, а не выдачу конфига в рантайме."""
    with pytest.raises(ValidationError):
        AwgrSettings(api_url="panel.example", enabled=True, password="")


@pytest.mark.parametrize(
    ("base_path", "expected"),
    [("secret", "/secret"), ("/secret", "/secret"), ("/secret/", "/secret"), ("", "")],
)
@pytest.mark.asyncio
async def test_prefix_normalizes_base_path(base_path: str, expected: str):
    """Префикс пути панели приводится к виду "/<path>" независимо от слешей в конфиге."""
    settings = AwgrSettings(api_url="panel.example", base_path=base_path)

    assert settings.prefix == expected


@pytest.mark.asyncio
async def test_node_cascade_exit_is_optional():
    """Нода без `cascade_exit` остаётся на прямом пути выдачи."""
    node = VPNNode(host="h", username="u", container="c")

    assert node.cascade_exit is None


@pytest.mark.parametrize("raw", ["", "   "])
@pytest.mark.asyncio
async def test_node_blank_cascade_exit_means_direct_path(raw: str):
    """Пустой `cascade_exit` — прямой путь, а не каскад с битой ссылкой.

    Пустая строка — не `None`, поэтому без нормализации роутер счёл бы каскад
    настроенным и выдача падала бы на `resolve_exit("")`.
    """
    node = VPNNode(host="h", username="u", container="c", cascade_exit=raw)

    assert node.cascade_exit is None


@pytest.mark.asyncio
async def test_node_cascade_exit_is_trimmed():
    """Пробелы по краям срезаются — ссылка сверяется с панелью как строка."""
    node = VPNNode(host="h", username="u", container="c", cascade_exit=" GERMANY ")

    assert node.cascade_exit == "GERMANY"


@pytest.mark.asyncio
async def test_tier_exits_drop_blank_refs():
    """Пустая ссылка в группе тарифа выбрасывается, остальные сохраняются."""
    settings = AwgrSettings(
        api_url="panel.example",
        enabled=True,
        password="p",
        tier_exits={"standard": [" GERMANY ", ""]},
        tier_map=TIER_MAP,
    )

    assert settings.tier_exits == {"standard": ["GERMANY"]}


@pytest.mark.asyncio
async def test_tier_exits_of_only_blank_refs_raises():
    """Группа из одних пустых ссылок — отказ на старте, а не у первого пользователя."""
    with pytest.raises(ValidationError):
        AwgrSettings(
            api_url="panel.example",
            enabled=True,
            password="p",
            tier_exits={"standard": [""]},
            tier_map=TIER_MAP,
        )


@pytest.mark.asyncio
async def test_ru_auto_disabled_without_tier_exits():
    """Без `tier_exits` кнопки «RU авто» нет, даже если панель включена."""
    settings = AwgrSettings(api_url="panel.example", enabled=True, password="p")

    assert settings.ru_auto_enabled is False
    assert settings.exits_for_tier("standard") == []


@pytest.mark.asyncio
async def test_exits_for_tier_resolves_through_tier_map():
    """Тип подписки отображается в группу выходов через `tier_map`."""
    settings = AwgrSettings(
        api_url="panel.example",
        enabled=True,
        password="p",
        tier_exits=TIER_EXITS,
        tier_map={**TIER_MAP, "premium": "premium"},
    )

    assert settings.ru_auto_enabled is True
    assert settings.exits_for_tier("standard") == ["GERMANY"]
    assert settings.exits_for_tier("premium") == ["GERMANY", "SOFIA"]
    # Незамапленный уровень — пустая группа: вызывающий код обязан отказать,
    # а не выдать доступ «по всем выходам».
    assert settings.exits_for_tier("admin") == []


@pytest.mark.asyncio
async def test_tier_map_must_cover_all_subscription_types():
    """Незамапленный тип подписки роняет старт, а не кнопку у пользователя."""
    with pytest.raises(ValidationError, match="tier_map не содержит"):
        AwgrSettings(
            api_url="panel.example",
            tier_exits=TIER_EXITS,
            tier_map={t: "standard" for t in SUBSCRIPTION_TIERS if t != "premium"},
        )


@pytest.mark.asyncio
async def test_tier_map_cannot_point_to_missing_group():
    """Опечатка в имени группы видна на старте, а не при нажатии кнопки."""
    with pytest.raises(ValidationError, match="отсутствующие в tier_exits"):
        AwgrSettings(
            api_url="panel.example",
            tier_exits=TIER_EXITS,
            tier_map={t: "ghost" for t in SUBSCRIPTION_TIERS},
        )


@pytest.mark.asyncio
async def test_empty_tier_group_rejected():
    """Пустая группа выходов — отказ: правило без выходов панель не примет."""
    with pytest.raises(ValidationError, match="пустые списки"):
        AwgrSettings(
            api_url="panel.example",
            tier_exits={"standard": []},
            tier_map=TIER_MAP,
        )


# --- нода входа каскада -----------------------------------------------------


ENTRY_NODE = "cascade_entry"


def _root_config(entry_node: str, *, enabled: bool = True) -> dict:
    """Конфиг стадии с дописанной нодой входа и своей секцией `[awgr]`.

    Базой берётся `toml_loader`, а не минимальный словарь: `Settings`
    требует все секции целиком, и ручная заглушка проверяла бы заглушку.
    А вот сами `[awgr]` и нода входа задаются здесь, а не берутся из стадии:
    в `app_config.toml` секции `[awgr]` нет вовсе (на проде каскад выключен),
    и тест, опирающийся на её наличие, зеленел бы только на develop-конфиге.
    """
    vpn = toml_loader["vpn"]
    return {
        **toml_loader,
        "vpn": {
            **vpn,
            "nodes": {
                **vpn["nodes"],
                ENTRY_NODE: {"host": "h", "username": "u", "container": "c"},
            },
        },
        "awgr": {
            "api_url": "panel.example",
            "enabled": enabled,
            "password": "pw",
            "entry_node": entry_node,
        },
    }


@pytest.mark.asyncio
async def test_entry_node_must_exist_in_vpn_nodes():
    """Опечатка в `entry_node` роняет старт, а не портит выданный `.vpn`.

    Нода входа — источник имени контейнера и версии протокола каскадного
    конфига. Без проверки её отсутствие давало молчаливый фолбэк на литерал
    в коде, то есть пользователь получал рабочий с виду файл с чужим
    контейнером.
    """
    with pytest.raises(ValidationError, match="entry_node"):
        Settings(**_root_config("ghost"))


@pytest.mark.asyncio
async def test_existing_entry_node_passes():
    """Нода входа на месте — конфигурация валидна."""
    settings = Settings(**_root_config(ENTRY_NODE))

    assert settings.awgr is not None
    assert settings.vpn.get(settings.awgr.entry_node).container == "c"


@pytest.mark.asyncio
async def test_entry_node_not_checked_when_cascade_disabled():
    """Каскад выключен — нода входа не нужна и не проверяется."""
    config = _root_config("ghost", enabled=False)

    assert Settings(**config).awgr is not None
