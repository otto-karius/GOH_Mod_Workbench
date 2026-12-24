from types import SimpleNamespace

import pytest

from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services import archive_support
from goh_mm.services.thumbnail_service import ThumbnailService


def test_backup_same_timestamp(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_support, "timestamp_token", lambda: "same")
    src = tmp_path / "src"
    src.mkdir()
    for index in range(2):
        (src / "file").write_bytes(bytes([index]))
        dest = archive_support.create_directory_backup(
            src, tmp_path / "copies", category="mod", label="demo"
        )
        assert (dest / "file").read_bytes() == bytes([index])
    assert dest.name == "demo-same_001"
    assert (dest.parent / "demo-same/file").read_bytes() == bytes([0])


def test_thumbnail_edges(tmp_path):
    with pytest.raises(ValueError, match="缩略图"):
        ThumbnailService(tmp_path, memory_limit=0)
    with pytest.raises(ValueError, match="缩略图"):
        ThumbnailService(tmp_path).cache_key(tmp_path, width=0)


def test_no_profiles_fallback(tmp_path, monkeypatch):
    d = SteamDiscovery(home=tmp_path, environ={})
    monkeypatch.setattr(d, "discover_steam_root", lambda: tmp_path)
    monkeypatch.setattr(d, "find_library_for_app", lambda _: (tmp_path, tmp_path))
    monkeypatch.setattr(
        d, "parse_app_manifest", lambda _: SimpleNamespace(install_dir=tmp_path, language="english")
    )
    monkeypatch.setattr(d, "discover_goh_documents", lambda: tmp_path)
    monkeypatch.setattr(d, "discover_game_version", lambda *_: "1.100")
    assert d.discover().game_version == "1.100"


def test_already_published_thumbnail(tmp_path):
    from PySide6.QtGui import QImage

    from goh_mm.services.thumbnail_service import ThumbnailError

    src = tmp_path / "original.png"
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(0)
    assert image.save(str(src))
    cache = ThumbnailService(tmp_path / "cache")
    key = cache.cache_key(src)
    first = cache._save_to_disk(key, image)
    assert first is not None
    initial = first.stat().st_mtime_ns
    assert cache._save_to_disk(key, image) == first
    assert first.stat().st_mtime_ns == initial
    with pytest.raises(ThumbnailError, match="图片不存在"):
        cache.cache_key(tmp_path)
    with pytest.raises(ThumbnailError, match="无法创建"):
        ThumbnailService(src)._save_to_disk(key, image)
