"""QImage 缩略图内存 LRU、磁盘缓存与取消测试。"""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PySide6.QtGui import QColor, QImage

from goh_mm.core.exceptions import ThumbnailCancelledError, ThumbnailError
from goh_mm.services.thumbnail_service import ThumbnailService


def _write_image(path: Path, color: str, width: int = 120, height: int = 80) -> None:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(color))
    path.parent.mkdir(parents=True, exist_ok=True)
    assert image.save(str(path))


def test_thumbnail_load_populates_memory_and_disk_cache(tmp_path: Path) -> None:
    """首次解码写磁盘，随后命中内存；新实例只读磁盘缓存。"""
    source = tmp_path / "preview.png"
    _write_image(source, "#CC5500")
    service = ThumbnailService(tmp_path / "cache", default_width=64, default_height=48)
    progress: list[int] = []

    first = service.load(
        source,
        progress=progress.append,
    )
    second = service.load(source)
    restarted = ThumbnailService(
        tmp_path / "cache",
        default_width=64,
        default_height=48,
    ).load(source)

    assert isinstance(first.image, QImage)
    assert first.image.size().width() == 64
    assert first.image.size().height() == 48
    assert first.cache_path is not None
    assert first.cache_path.suffix in {".webp", ".png"}
    assert first.cache_path.is_file()
    assert not first.from_memory
    assert second.from_memory
    assert restarted.from_disk
    assert progress[0] == 0
    assert progress[-1] == 100


def test_cached_is_memory_only_and_returns_independent_copy(tmp_path: Path) -> None:
    """cached() 在源文件删除后仍可直接读取 LRU，外部修改副本不污染缓存。"""
    source = tmp_path / "preview.png"
    _write_image(source, "#2277DD")
    service = ThumbnailService(tmp_path / "cache", default_width=40, default_height=40)
    result = service.load(source)
    key = service.cache_key(source, width=40, height=40)
    source.unlink()

    cached = service.cached(key)
    assert cached is not None
    cached.fill(QColor("#FF0000"))
    cached_again = service.cached(key)
    assert cached_again is not None
    assert cached_again.pixelColor(0, 0) != QColor("#FF0000")
    assert result.key == key


def test_thumbnail_key_changes_with_mtime_and_memory_lru_evicts(tmp_path: Path) -> None:
    """mtime 变化生成新键，小容量 LRU 按最近使用顺序淘汰。"""
    first_path = tmp_path / "first.png"
    second_path = tmp_path / "second.png"
    _write_image(first_path, "#008800")
    _write_image(second_path, "#880000")
    service = ThumbnailService(
        tmp_path / "cache",
        default_width=32,
        default_height=32,
        memory_limit=1,
    )

    first = service.load(first_path)
    first_key = first.key
    _write_image(first_path, "#00AA00")
    os.utime(
        first_path,
        ns=(first_key.mtime_ns + 1_000_000, first_key.mtime_ns + 1_000_000),
    )
    changed_key = service.cache_key(first_path, width=32, height=32)
    service.load(second_path)

    assert changed_key != first_key
    assert service.cached(first_key) is None
    service.clear_memory_cache()
    assert service.cached(service.cache_key(second_path, width=32, height=32)) is None


def test_bad_image_returns_safe_placeholder_without_disk_cache(tmp_path: Path) -> None:
    """损坏图片返回指定尺寸占位图，不把坏内容解码成文本或写入磁盘。"""
    source = tmp_path / "broken.png"
    source.write_bytes(b"not an image")
    service = ThumbnailService(tmp_path / "cache", default_width=24, default_height=18)

    result = service.load(source)

    assert result.placeholder
    assert result.cache_path is None
    assert not result.image.isNull()
    assert result.image.size().width() == 24
    assert result.image.size().height() == 18


def test_thumbnail_cancel_and_missing_source_errors(tmp_path: Path) -> None:
    """取消与缺失源分别返回领域异常。"""
    source = tmp_path / "preview.png"
    _write_image(source, "#333333")
    service = ThumbnailService(tmp_path / "cache")

    with pytest.raises(ThumbnailCancelledError):
        service.load(source, cancel=lambda: True)
    with pytest.raises(ThumbnailError):
        service.load(tmp_path / "missing.png")


def test_concurrent_thumbnail_loads_are_thread_safe(tmp_path: Path) -> None:
    """多个 worker 同时加载同一键时均返回有效 QImage。"""
    source = tmp_path / "preview.png"
    _write_image(source, "#775500")
    service = ThumbnailService(tmp_path / "cache", default_width=48, default_height=48)

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = tuple(executor.map(lambda _: service.load(source), range(8)))

    assert all(not result.image.isNull() for result in results)
    assert len({result.cache_path for result in results if result.cache_path is not None}) == 1
