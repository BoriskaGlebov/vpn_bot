import pytest
from pydantic import ValidationError

from bot.core.config import SUBSCRIPTION_TIERS, AwgrSettings, VPNNode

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
