"""线程安全的 QImage 缩略图内存 LRU 与磁盘缓存。"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

from goh_mm.core.constants import (
    THUMBNAIL_DEFAULT_HEIGHT,
    THUMBNAIL_DEFAULT_WIDTH,
    THUMBNAIL_MEMORY_LIMIT,
)
from goh_mm.core.exceptions import ThumbnailCancelledError, ThumbnailError

ThumbnailProgress = Callable[[int], None]
ThumbnailCancel = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class ThumbnailKey:
    """缩略图缓存身份，包含路径、纳秒修改时间和目标尺寸。"""

    path: Path
    mtime_ns: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class ThumbnailResult:
    """一次缩略图加载结果。"""

    key: ThumbnailKey
    image: QImage
    cache_path: Path | None
    from_memory: bool
    from_disk: bool
    placeholder: bool
    elapsed_ms: float


class ThumbnailService:
    """供后台 worker 解码图片并维护线程安全两级缓存。"""

    def __init__(
        self,
        cache_dir: Path,
        *,
        default_width: int = THUMBNAIL_DEFAULT_WIDTH,
        default_height: int = THUMBNAIL_DEFAULT_HEIGHT,
        memory_limit: int = THUMBNAIL_MEMORY_LIMIT,
    ) -> None:
        if default_width <= 0 or default_height <= 0 or memory_limit <= 0:
            raise ValueError("缩略图尺寸和内存缓存上限必须大于 0。")
        self.cache_dir = Path(cache_dir)
        self.default_width = default_width
        self.default_height = default_height
        self.memory_limit = memory_limit
        self._memory: OrderedDict[ThumbnailKey, QImage] = OrderedDict()
        self._memory_lock = threading.RLock()
        self._disk_lock = threading.RLock()

    def cache_key(
        self,
        source_path: Path,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> ThumbnailKey:
        """读取文件元数据并构造纯值缓存键。"""
        target_width = self.default_width if width is None else width
        target_height = self.default_height if height is None else height
        if target_width <= 0 or target_height <= 0:
            raise ValueError("缩略图宽高必须大于 0。")
        source = Path(source_path).resolve()
        try:
            stat_result = source.stat()
        except OSError as exc:
            raise ThumbnailError(f"无法读取图片元数据：{source}") from exc
        if not source.is_file():
            raise ThumbnailError(f"图片不存在：{source}")
        return ThumbnailKey(
            path=source,
            mtime_ns=stat_result.st_mtime_ns,
            width=target_width,
            height=target_height,
        )

    def cached(self, key: ThumbnailKey) -> QImage | None:
        """仅从内存 LRU 返回独立副本，不执行文件或磁盘缓存 IO。"""
        with self._memory_lock:
            image = self._memory.get(key)
            if image is None:
                return None
            self._memory.move_to_end(key)
            return image.copy()

    def load(
        self,
        source_path: Path,
        *,
        width: int | None = None,
        height: int | None = None,
        cancel: ThumbnailCancel | None = None,
        progress: ThumbnailProgress | None = None,
    ) -> ThumbnailResult:
        """在调用线程或 worker 线程解码并填充内存/磁盘缓存。"""
        started = time.perf_counter()
        self._check_cancel(cancel)
        self._progress(progress, 0)
        key = self.cache_key(source_path, width=width, height=height)
        self._check_cancel(cancel)

        memory_image = self.cached(key)
        if memory_image is not None:
            self._progress(progress, 100)
            return ThumbnailResult(
                key=key,
                image=memory_image,
                cache_path=self._existing_disk_path(key),
                from_memory=True,
                from_disk=False,
                placeholder=False,
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )

        self._progress(progress, 20)
        disk_path = self._load_from_disk(key)
        self._check_cancel(cancel)
        if disk_path is not None:
            disk_image = QImage(str(disk_path))
            if not disk_image.isNull():
                self._remember(key, disk_image)
                self._progress(progress, 100)
                return ThumbnailResult(
                    key=key,
                    image=disk_image.copy(),
                    cache_path=disk_path,
                    from_memory=False,
                    from_disk=True,
                    placeholder=False,
                    elapsed_ms=(time.perf_counter() - started) * 1000,
                )

        self._progress(progress, 45)
        decoded = QImage(str(key.path))
        self._check_cancel(cancel)
        if decoded.isNull():
            placeholder = self._placeholder(key.width, key.height)
            self._remember(key, placeholder)
            self._progress(progress, 100)
            return ThumbnailResult(
                key=key,
                image=placeholder.copy(),
                cache_path=None,
                from_memory=False,
                from_disk=False,
                placeholder=True,
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )

        thumbnail = self._render_thumbnail(decoded, key.width, key.height)
        self._progress(progress, 75)
        self._check_cancel(cancel)
        cache_path = self._save_to_disk(key, thumbnail)
        self._check_cancel(cancel)
        self._remember(key, thumbnail)
        self._progress(progress, 100)
        return ThumbnailResult(
            key=key,
            image=thumbnail.copy(),
            cache_path=cache_path,
            from_memory=False,
            from_disk=False,
            placeholder=False,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    def clear_memory_cache(self) -> None:
        """清空内存 LRU，磁盘缓存保持不变。"""
        with self._memory_lock:
            self._memory.clear()

    def _remember(self, key: ThumbnailKey, image: QImage) -> None:
        with self._memory_lock:
            self._memory[key] = image.copy()
            self._memory.move_to_end(key)
            while len(self._memory) > self.memory_limit:
                self._memory.popitem(last=False)

    def _cache_stem(self, key: ThumbnailKey) -> str:
        payload = f"{key.path}|{key.mtime_ns}|{key.width}x{key.height}".encode()
        return hashlib.sha256(payload).hexdigest()

    def _existing_disk_path(self, key: ThumbnailKey) -> Path | None:
        stem = self._cache_stem(key)
        for suffix in (".webp", ".png"):
            candidate = self.cache_dir / f"{stem}{suffix}"
            if candidate.is_file():
                return candidate
        return None

    def _load_from_disk(self, key: ThumbnailKey) -> Path | None:
        with self._disk_lock:
            return self._existing_disk_path(key)

    def _save_to_disk(self, key: ThumbnailKey, image: QImage) -> Path | None:
        with self._disk_lock:
            existing = self._existing_disk_path(key)
            if existing is not None:
                return existing
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ThumbnailError(f"无法创建缩略图缓存目录：{exc}") from exc

            stem = self._cache_stem(key)
            for suffix, quality in (
                (".webp", 82),
                (".png", -1),
            ):
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=f".{stem}.",
                    suffix=suffix,
                    dir=self.cache_dir,
                )
                os.close(descriptor)
                temporary = Path(temporary_name)
                try:
                    if not image.save(str(temporary), None, quality):
                        continue
                    with temporary.open("rb+") as stream:
                        os.fsync(stream.fileno())
                    target = self.cache_dir / f"{stem}{suffix}"
                    os.replace(temporary, target)
                    return target
                except OSError as exc:
                    raise ThumbnailError(f"无法写入缩略图缓存：{exc}") from exc
                finally:
                    temporary.unlink(missing_ok=True)
            raise ThumbnailError("QImage 无法写入 WebP 或 PNG 磁盘缓存。")

    @staticmethod
    def _render_thumbnail(source: QImage, width: int, height: int) -> QImage:
        scaled = source.scaled(
            width,
            height,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        canvas = QImage(width, height, QImage.Format.Format_ARGB32)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            left = (width - scaled.width()) // 2
            top = (height - scaled.height()) // 2
            painter.drawImage(
                QRect(left, top, scaled.width(), scaled.height()),
                scaled,
            )
        finally:
            painter.end()
        return canvas

    @staticmethod
    def _placeholder(width: int, height: int) -> QImage:
        image = QImage(width, height, QImage.Format.Format_ARGB32)
        image.fill(QColor("#4B5563"))
        painter = QPainter(image)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(QColor("#64748B"))
            painter.setPen(Qt.PenStyle.NoPen)
            inset = max(2, min(width, height) // 6)
            painter.drawRoundedRect(
                inset,
                inset,
                max(1, width - inset * 2),
                max(1, height - inset * 2),
                4,
                4,
            )
        finally:
            painter.end()
        return image

    @staticmethod
    def _check_cancel(cancel: ThumbnailCancel | None) -> None:
        if cancel is not None and cancel():
            raise ThumbnailCancelledError("缩略图加载已取消。")

    @staticmethod
    def _progress(progress: ThumbnailProgress | None, value: int) -> None:
        if progress is not None:
            progress(value)
