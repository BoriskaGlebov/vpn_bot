from pathlib import Path

import pytest

from bot.vpn.utils import config_bundle

pytestmark = pytest.mark.vpn

CONF_TEXT = "[Interface]\nAddress = 10.8.0.2/32\n\n[Peer]\nAllowedIPs = 0.0.0.0/0"
VPN_LINK = "vpn://AAALUnjanVZbU-pIEH73V1B5XYFMLiBW"


@pytest.fixture
def cfg_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Пишет временные файлы в tmp_path, а не в общий каталог конфигов."""
    monkeypatch.setattr(config_bundle, "USER_CFG_DIR", tmp_path)
    return tmp_path


@pytest.mark.asyncio
async def test_bundle_writes_three_files(cfg_dir: Path):
    """Комплект — ровно те три файла и в том порядке, в котором их шлёт роутер."""
    conf, vpn, qr = await config_bundle.write_bundle(
        name="abc123",
        location_prefix="DE",
        conf_text=CONF_TEXT,
        vpn_link=VPN_LINK,
    )

    assert [p.name for p in (conf, vpn, qr)] == [
        "WGDEabc123.conf",
        "VPNDEabc123.vpn",
        "QRDEabc123.png",
    ]
    assert conf.read_text(encoding="utf-8") == CONF_TEXT
    assert vpn.read_text() == VPN_LINK
    # PNG, а не пустышка: проверяем сигнатуру файла.
    assert qr.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_qr_encodes_conf_text_not_vpn_link(cfg_dir: Path):
    """В QR уходит текст `.conf` — так его читает сам клиент AmneziaVPN."""
    qr_from_conf = await config_bundle.write_qr_code("a", "DE", CONF_TEXT)
    qr_from_link = await config_bundle.write_qr_code("b", "DE", VPN_LINK)

    assert qr_from_conf.read_bytes() != qr_from_link.read_bytes()


@pytest.mark.asyncio
async def test_location_prefix_distinguishes_files(cfg_dir: Path):
    """Файлы разных локаций не перетирают друг друга в общем каталоге."""
    de = await config_bundle.write_conf("abc123", "DE", CONF_TEXT)
    sof = await config_bundle.write_conf("abc123", "SOF", CONF_TEXT)

    assert de != sof


@pytest.mark.asyncio
async def test_ready_filename_is_kept_as_is(cfg_dir: Path):
    """Готовое имя файла не обрастает префиксом второй раз.

    Поведение прямого пути выдачи до выноса кода сюда — на него опираются
    вызовы, которые передают полное имя файла.
    """
    path = await config_bundle.write_conf("user.conf", "DE", CONF_TEXT)

    assert path.name == "user.conf"


@pytest.mark.asyncio
async def test_directory_is_created_on_demand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Каталог для временных файлов создаётся сам — в контейнере его может не быть."""
    target = tmp_path / "nested" / "cfg"
    monkeypatch.setattr(config_bundle, "USER_CFG_DIR", target)

    path = await config_bundle.write_conf("abc123", "DE", CONF_TEXT)

    assert path.parent == target
    assert path.exists()
