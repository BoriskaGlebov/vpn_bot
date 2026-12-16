import pytest
from pydantic import ValidationError

from bot.core.config import AwgrSettings, VPNNode

pytestmark = pytest.mark.vpn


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
