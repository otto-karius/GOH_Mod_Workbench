"""高性能虚拟模组列表、模型、Delegate 与安全上下文菜单。"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections import OrderedDict
from collections.abc import Sequence
from enum import IntEnum
from pathlib import Path
from typing import Literal

import qtawesome as qta
from PySide6.QtCore import (
    QAbstractListModel,
    QMimeData,
    QModelIndex,
    QPersistentModelIndex,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDropEvent,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QListView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from goh_mm.application.state import ActiveEntry, WorkbenchState
from goh_mm.core.models import ConflictSeverity, ModRecord, ModRef, ModSource
from goh_mm.services.thumbnail_service import ThumbnailResult
from goh_mm.ui.context import UiContext
from goh_mm.ui.desktop_opener import resolve_workshop_id
from goh_mm.ui.widgets.tactical_cover import render_tactical_cover
from goh_mm.ui.workers import JobContext

_MIME_TYPE = "application/x-gohmm-active-row"
_SEVERITY_RANK = {
    ConflictSeverity.LOW: 1,
    ConflictSeverity.MEDIUM: 2,
    ConflictSeverity.HIGH: 3,
    ConflictSeverity.CRITICAL: 4,
}
ModelIndex = QModelIndex | QPersistentModelIndex
_INVALID_INDEX = QModelIndex()
_MODEL_THUMBNAIL_LIMIT = 256


class ModListRole(IntEnum):
    """共享列表模型的自定义 Qt 数据角色。"""

    RECORD = int(Qt.ItemDataRole.UserRole) + 1
    ACTIVE_ENTRY = int(Qt.ItemDataRole.UserRole) + 2
    REF = int(Qt.ItemDataRole.UserRole) + 3
    TOKEN = int(Qt.ItemDataRole.UserRole) + 4
    SOURCE = int(Qt.ItemDataRole.UserRole) + 5
    VERSION_COMPAT = int(Qt.ItemDataRole.UserRole) + 6
    CONFLICT_SEVERITY = int(Qt.ItemDataRole.UserRole) + 7
    THUMBNAIL = int(Qt.ItemDataRole.UserRole) + 8
    MISSING = int(Qt.ItemDataRole.UserRole) + 9
    ROW_NUMBER = int(Qt.ItemDataRole.UserRole) + 10
    SHOW_THUMBNAILS = int(Qt.ItemDataRole.UserRole) + 11
    MOD_ID = int(Qt.ItemDataRole.UserRole) + 12
    SIZE_BYTES = int(Qt.ItemDataRole.UserRole) + 13
    WORKSHOP_UPDATE_PENDING = int(Qt.ItemDataRole.UserRole) + 14
    IS_ACTIVE = int(Qt.ItemDataRole.UserRole) + 15


class ModListModel(QAbstractListModel):
    """不创建行控件的虚拟列表模型。"""

    def __init__(self, *, active: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.active = active
        self._records: tuple[ModRecord, ...] = ()
        self._active_entries: tuple[ActiveEntry, ...] = ()
        self._active_refs: frozenset[ModRef] = frozenset()
        self._conflicts: dict[ModRef, ConflictSeverity] = {}
        self._thumbnails: OrderedDict[ModRef, QImage] = OrderedDict()
        self._sizes: dict[ModRef, int] = {}
        self._show_thumbnails = True

    def rowCount(self, parent: ModelIndex = _INVALID_INDEX) -> int:
        if parent.isValid():
            return 0
        return len(self._active_entries if self.active else self._records)

    def data(
        self,
        index: ModelIndex,
        role: int = int(Qt.ItemDataRole.DisplayRole),
    ) -> object:
        if not index.isValid() or not 0 <= index.row() < self.rowCount():
            return None
        record, entry, ref, token = self.item_at(index.row())
        if role == Qt.ItemDataRole.DisplayRole:
            if entry is not None and entry.missing:
                return entry.token
            return record.display_name if record is not None else token
        if role == Qt.ItemDataRole.ToolTipRole:
            if entry is not None and entry.missing_reason:
                return entry.missing_reason
            if (
                record is not None
                and ref is not None
                and ref.source is ModSource.WORKSHOP
                and record.workshop_meta is not None
                and record.workshop_meta.needs_update
            ):
                return (
                    f"{record.display_name}\n{record.raw_desc}"
                    if record.raw_desc.strip()
                    else record.display_name
                )
            return record.raw_desc if record is not None else None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        if role == ModListRole.RECORD:
            return record
        if role == ModListRole.ACTIVE_ENTRY:
            return entry
        if role == ModListRole.REF:
            return ref
        if role == ModListRole.TOKEN:
            return token
        if role == ModListRole.SOURCE:
            return ref.source.value if ref is not None else None
        if role == ModListRole.VERSION_COMPAT:
            return record.version_compat.value if record is not None else "unknown"
        if role == ModListRole.CONFLICT_SEVERITY:
            severity = self._conflicts.get(ref) if ref is not None else None
            return severity.value if severity is not None else None
        if role == ModListRole.THUMBNAIL:
            if ref is None or not self._show_thumbnails:
                return None
            image = self._thumbnails.get(ref)
            if image is not None:
                self._thumbnails.move_to_end(ref)
            return image
        if role == ModListRole.MISSING:
            return bool(entry.missing) if entry is not None else False
        if role == ModListRole.ROW_NUMBER:
            return index.row() + 1 if self.active else None
        if role == ModListRole.SHOW_THUMBNAILS:
            return self._show_thumbnails
        if role == ModListRole.MOD_ID:
            return ref.mod_id if ref is not None else None
        if role == ModListRole.SIZE_BYTES:
            if ref is None:
                return None
            known_size = self._sizes.get(ref)
            if known_size is not None:
                return known_size
            if (
                record is not None
                and record.workshop_meta is not None
                and record.workshop_meta.size_bytes > 0
            ):
                return record.workshop_meta.size_bytes
            return None
        if role == ModListRole.WORKSHOP_UPDATE_PENDING:
            return bool(
                record is not None
                and ref is not None
                and ref.source is ModSource.WORKSHOP
                and record.workshop_meta is not None
                and record.workshop_meta.needs_update
            )
        if role == ModListRole.IS_ACTIVE:
            if self.active:
                return True
            return ref in self._active_refs if ref is not None else False
        return None

    def flags(self, index: ModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.ItemIsEnabled
        flags = (
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        )
        if self.active:
            flags |= Qt.ItemFlag.ItemIsDropEnabled
        return flags

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.MoveAction if self.active else Qt.DropAction.IgnoreAction

    def mimeTypes(self) -> list[str]:
        return [_MIME_TYPE] if self.active else []

    def mimeData(self, indexes: Sequence[QModelIndex]) -> QMimeData:
        payload = QMimeData()
        if self.active and indexes:
            payload.setData(
                _MIME_TYPE,
                json.dumps({"row": indexes[0].row()}).encode("ascii"),
            )
        return payload

    def dropMimeData(
        self,
        data: QMimeData,
        action: Qt.DropAction,
        row: int,
        _column: int,
        parent: ModelIndex,
    ) -> bool:
        if (
            not self.active
            or action == Qt.DropAction.IgnoreAction
            or not data.hasFormat(_MIME_TYPE)
        ):
            return False
        try:
            source_row = int(json.loads(data.data(_MIME_TYPE).toStdString())["row"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return False
        target = row if row >= 0 else parent.row()
        if target < 0:
            target = self.rowCount() - 1
        return self.moveRows(
            QModelIndex(),
            source_row,
            1,
            QModelIndex(),
            target,
        )

    def moveRows(
        self,
        source_parent: ModelIndex,
        source_row: int,
        count: int,
        destination_parent: ModelIndex,
        destination_child: int,
    ) -> bool:
        if not self.active or source_parent.isValid() or destination_parent.isValid():
            return False
        row_count = len(self._active_entries)
        source_end = source_row + count - 1
        if source_row < 0 or count <= 0 or source_end >= row_count:
            return False
        if destination_child < 0 or destination_child > row_count:
            return False
        if source_row <= destination_child <= source_end + 1:
            return False
        begin_target = destination_child
        if not self.beginMoveRows(
            QModelIndex(),
            source_row,
            source_end,
            QModelIndex(),
            begin_target,
        ):
            return False
        entries = list(self._active_entries)
        moving = entries[source_row : source_end + 1]
        del entries[source_row : source_end + 1]
        insert_at = destination_child
        if insert_at > source_row:
            insert_at -= len(moving)
        entries[insert_at:insert_at] = moving
        self._active_entries = tuple(entries)
        self.endMoveRows()
        return True

    def set_records(self, records: tuple[ModRecord, ...]) -> None:
        """替换过滤后的可用模组记录。"""
        self.beginResetModel()
        self._records = records
        self.endResetModel()

    def set_state(self, state: WorkbenchState) -> None:
        """更新激活项、冲突等级和缩略图开关；数据未变时跳过模型重置以保护拖拽与滚动。"""
        conflicts: dict[ModRef, ConflictSeverity] = {}
        if state.conflicts.status == "ready" and not state.conflicts.stale:
            for conflict in state.conflicts.conflicts:
                for ref in (conflict.winner, *conflict.losers):
                    current = conflicts.get(ref)
                    if (
                        current is None
                        or _SEVERITY_RANK[conflict.severity] > _SEVERITY_RANK[current]
                    ):
                        conflicts[ref] = conflict.severity
        new_show = state.config.ui.show_thumbnails
        new_entries = state.active.draft_entries
        new_active_refs = frozenset(entry.ref for entry in new_entries if entry.ref is not None)
        if (
            self._show_thumbnails == new_show
            and self._conflicts == conflicts
            and self._active_refs == new_active_refs
            and (not self.active or self._active_entries == new_entries)
        ):
            return
        if (
            not self.active
            and self._show_thumbnails == new_show
            and self._conflicts == conflicts
            and self._active_refs != new_active_refs
        ):
            self._active_refs = new_active_refs
            if self.rowCount():
                self.dataChanged.emit(
                    self.index(0, 0),
                    self.index(self.rowCount() - 1, 0),
                    [int(ModListRole.IS_ACTIVE)],
                )
            return
        self.beginResetModel()
        self._active_entries = new_entries
        self._active_refs = new_active_refs
        self._show_thumbnails = new_show
        self._conflicts = conflicts
        self.endResetModel()

    def set_active_refs(self, active_refs: frozenset[ModRef]) -> None:
        """局部刷新模组库中的已激活开关状态，不重置列表视图。"""
        if self.active or self._active_refs == active_refs:
            return
        self._active_refs = active_refs
        if self.rowCount():
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(self.rowCount() - 1, 0),
                [int(ModListRole.IS_ACTIVE)],
            )

    def set_thumbnail(self, ref: ModRef, image: QImage) -> None:
        """接收 GUI 线程缩略图结果并刷新匹配行。"""
        self._thumbnails[ref] = image.copy()
        self._thumbnails.move_to_end(ref)
        while len(self._thumbnails) > _MODEL_THUMBNAIL_LIMIT:
            self._thumbnails.popitem(last=False)
        for row, _record, _entry, row_ref, _token in self._iter_rows():
            if row_ref == ref:
                index = self.index(row, 0)
                self.dataChanged.emit(
                    index,
                    index,
                    [int(ModListRole.THUMBNAIL)],
                )

    def clear_thumbnails(self) -> None:
        """目录 revision 变化后丢弃旧 QImage，让后台服务重新校验 mtime。"""
        if not self._thumbnails:
            return
        self._thumbnails.clear()
        if self.rowCount():
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(self.rowCount() - 1, 0),
                [int(ModListRole.THUMBNAIL)],
            )

    def set_size(self, ref: ModRef, size_bytes: int) -> None:
        """接收后台目录统计结果，不把未知值伪装为零。"""
        if size_bytes < 0:
            raise ValueError("模组大小不能为负数。")
        self._sizes[ref] = size_bytes
        self._emit_size_changed(ref)

    def clear_sizes(self) -> None:
        """目录 revision 变化后重新允许后台测量本地模组。"""
        if not self._sizes:
            return
        self._sizes.clear()
        if self.rowCount():
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(self.rowCount() - 1, 0),
                [int(ModListRole.SIZE_BYTES)],
            )

    def _emit_size_changed(self, ref: ModRef) -> None:
        for row, _record, _entry, row_ref, _token in self._iter_rows():
            if row_ref == ref:
                index = self.index(row, 0)
                self.dataChanged.emit(
                    index,
                    index,
                    [int(ModListRole.SIZE_BYTES)],
                )

    def row_for_ref(self, ref: ModRef) -> int:
        """返回完整引用对应行，未找到时为 -1。"""
        for row, _record, _entry, row_ref, _token in self._iter_rows():
            if row_ref == ref:
                return row
        return -1

    def item_at(self, row: int) -> tuple[ModRecord | None, ActiveEntry | None, ModRef | None, str]:
        """返回行的不可变业务对象、来源引用和完整 token。"""
        if not 0 <= row < self.rowCount():
            return None, None, None, ""
        if self.active:
            entry = self._active_entries[row]
            return entry.record, entry, entry.ref, entry.token
        record = self._records[row]
        return record, None, record.ref, record.ref.options_token(self._preferred_patch(record))

    def order_refs(self) -> tuple[ModRef, ...]:
        """返回激活列表当前完整引用顺序，缺失项保留期望来源。"""
        if not self.active:
            return ()
        refs: list[ModRef] = []
        for entry in self._active_entries:
            if entry.ref is None:
                raise ValueError(f"激活项 {entry.token!r} 缺少可恢复的模组来源。")
            refs.append(entry.ref)
        return tuple(refs)

    def preview_path(self, row: int) -> Path | None:
        """返回行对应预览图路径，不读取图片。"""
        record, _entry, _ref, _token = self.item_at(row)
        return record.preview_image if record is not None else None

    @staticmethod
    def _preferred_patch(record: ModRecord) -> int:
        return record.patch_ids[-1] if record.patch_ids else 0

    def _iter_rows(
        self,
    ) -> tuple[tuple[int, ModRecord | None, ActiveEntry | None, ModRef | None, str], ...]:
        return tuple((row, *self.item_at(row)) for row in range(self.rowCount()))


class ModListDelegate(QStyledItemDelegate):
    """只绘制内存角色的列表/卡片画廊 Delegate，带 Pixmap 缓存与统一命中布局。"""

    def __init__(self, context: UiContext, *, active: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.active = active
        self._view_mode: Literal["grid", "list"] = "list"
        self._card_size = QSize(268, 222)
        self._pixmap_cache: OrderedDict[tuple[int, int, int, float, int], QPixmap] = OrderedDict()
        self._arrow_cache: dict[tuple[str, str, int, float], QPixmap] = {}

    def set_view_mode(self, mode: Literal["grid", "list"]) -> None:
        """设置装备库呈现模式（卡片画廊或紧凑列表）。"""
        self._view_mode = "list" if self.active else mode

    def set_card_size(self, size: QSize) -> None:
        """更新卡片画廊模式下单张卡片的目标尺寸。"""
        self._card_size = QSize(max(220, size.width()), max(206, size.height()))

    def _is_grid(self) -> bool:
        return not self.active and self._view_mode == "grid"

    def sizeHint(self, option: QStyleOptionViewItem, index: ModelIndex) -> QSize:
        del option
        if self._is_grid():
            return QSize(self._card_size)
        show_thumbnails = index.data(ModListRole.SHOW_THUMBNAILS)
        return QSize(
            260,
            self.context.tokens.row_with_thumbnail_height
            if show_thumbnails is not False
            else self.context.tokens.row_compact_height,
        )

    def _scaled_thumbnail_pixmap(
        self,
        image: QImage,
        target_size: QSize,
        ratio: float,
        *,
        expand_crop: bool = False,
    ) -> QPixmap:
        key = (
            image.cacheKey(),
            target_size.width(),
            target_size.height(),
            round(ratio, 2),
            1 if expand_crop else 0,
        )
        cached = self._pixmap_cache.get(key)
        if cached is not None:
            self._pixmap_cache.move_to_end(key)
            return cached
        pixel_size = QSize(
            max(1, round(target_size.width() * ratio)),
            max(1, round(target_size.height() * ratio)),
        )
        mode = (
            Qt.AspectRatioMode.KeepAspectRatioByExpanding
            if expand_crop
            else Qt.AspectRatioMode.KeepAspectRatio
        )
        scaled_image = image.scaled(
            pixel_size,
            mode,
            Qt.TransformationMode.SmoothTransformation,
        )
        if expand_crop and (
            scaled_image.width() > pixel_size.width() or scaled_image.height() > pixel_size.height()
        ):
            sx = max(0, (scaled_image.width() - pixel_size.width()) // 2)
            sy = max(0, (scaled_image.height() - pixel_size.height()) // 2)
            scaled_image = scaled_image.copy(sx, sy, pixel_size.width(), pixel_size.height())
        pixmap = QPixmap.fromImage(scaled_image)
        pixmap.setDevicePixelRatio(ratio)
        self._pixmap_cache[key] = pixmap
        while len(self._pixmap_cache) > _MODEL_THUMBNAIL_LIMIT:
            self._pixmap_cache.popitem(last=False)
        return pixmap

    def _arrow_pixmap(self, icon_name: str, color: str, size: int, ratio: float) -> QPixmap:
        del ratio
        key = (icon_name, color, size, 1.0)
        cached = self._arrow_cache.get(key)
        if cached is not None:
            return cached
        icon = qta.icon(icon_name, color=color)
        pixmap = icon.pixmap(QSize(size, size))
        self._arrow_cache[key] = pixmap
        return pixmap

    def _list_trailing_reserved(self, rect: QRect) -> int:
        if self.active:
            return 64
        if rect.width() >= 320:
            return 104
        return 48 if rect.width() >= 120 else 6

    def remove_button_rect(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> QRect:
        """返回激活加载顺序卡片最右侧移除按钮 × 的点击区域。"""
        if not self.active:
            return QRect()
        del index
        rect = option.rect.adjusted(2, 1, -2, -1)
        btn = 20
        return QRect(rect.right() - btn - 4, rect.center().y() - btn // 2, btn, btn)

    def move_button_rects(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> tuple[QRect, QRect]:
        """返回激活列表右侧上移/下移按钮的精确绘制与点击矩形。"""
        if not self.active:
            return QRect(), QRect()
        rect = option.rect.adjusted(2, 1, -2, -1)
        compact = index.data(ModListRole.SHOW_THUMBNAILS) is False
        remove_left = rect.right() - 28
        if compact:
            btn_size = 18
            y = rect.center().y() - btn_size // 2
            down_rect = QRect(remove_left - btn_size - 2, y, btn_size, btn_size)
            up_rect = QRect(down_rect.left() - btn_size - 2, y, btn_size, btn_size)
            return up_rect, down_rect
        up_rect = QRect(remove_left - 22, rect.top() + 3, 20, 20)
        down_rect = QRect(remove_left - 22, rect.bottom() - 23, 20, 20)
        return up_rect, down_rect

    @staticmethod
    def _has_workshop(index: ModelIndex) -> bool:
        record = index.data(ModListRole.RECORD)
        return isinstance(record, ModRecord) and resolve_workshop_id(record) is not None

    def toggle_switch_rect(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> QRect:
        """返回非激活装备库项的启用滑动开关命中矩形。"""
        del index
        if self.active:
            return QRect()
        if self._is_grid():
            card = option.rect.adjusted(4, 4, -4, -4)
            return QRect(card.right() - 46, card.bottom() - 30, 36, 20)
        rect = option.rect.adjusted(2, 1, -2, -1)
        if rect.width() < 120:
            return QRect()
        return QRect(rect.right() - 44, rect.center().y() - 10, 36, 20)

    def open_dir_rect(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> QRect:
        """返回卡片/列表行打开目录快捷图标矩形。"""
        del index
        if self.active:
            return QRect()
        if self._is_grid():
            card = option.rect.adjusted(4, 4, -4, -4)
            return QRect(card.left() + 10, card.bottom() - 32, 24, 24)
        rect = option.rect.adjusted(2, 1, -2, -1)
        if rect.width() < 320:
            return QRect()
        return QRect(rect.right() - 100, rect.center().y() - 12, 24, 24)

    def open_workshop_rect(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> QRect:
        """若模组关联创意工坊 ID，返回快捷打开工坊图标矩形。"""
        if self.active or not self._has_workshop(index):
            return QRect()
        if self._is_grid():
            card = option.rect.adjusted(4, 4, -4, -4)
            return QRect(card.left() + 38, card.bottom() - 32, 24, 24)
        rect = option.rect.adjusted(2, 1, -2, -1)
        if rect.width() < 320:
            return QRect()
        return QRect(rect.right() - 72, rect.center().y() - 12, 24, 24)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> None:
        if self._is_grid():
            self._paint_grid_card(painter, option, index)
            return
        self._paint_list_row(painter, option, index)

    def _paint_toggle_switch(self, painter: QPainter, switch_rect: QRect, is_on: bool) -> None:
        tokens = self.context.tokens
        radius = switch_rect.height() / 2.0
        track_color = QColor(tokens.accent_primary if is_on else tokens.bg_elevated)
        border_color = QColor(tokens.accent_primary if is_on else tokens.border_strong)
        painter.setPen(QPen(border_color, 1.0))
        painter.setBrush(track_color)
        painter.drawRoundedRect(QRectF(switch_rect), radius, radius)
        knob_d = switch_rect.height() - 6
        knob_x = switch_rect.right() - knob_d - 3 if is_on else switch_rect.left() + 3
        knob_y = switch_rect.top() + 3
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FFFFFF" if is_on else tokens.text_secondary))
        painter.drawEllipse(QRectF(knob_x, knob_y, knob_d, knob_d))

    def _paint_quick_icon(
        self,
        painter: QPainter,
        box: QRect,
        icon_name: str,
        *,
        hovered: bool = False,
    ) -> None:
        tokens = self.context.tokens
        painter.setPen(QPen(QColor(tokens.border_subtle), 1.0))
        painter.setBrush(QColor(tokens.bg_elevated))
        painter.drawRoundedRect(box, 6, 6)
        pm = self._arrow_pixmap(
            icon_name,
            tokens.text_primary if hovered else tokens.text_secondary,
            12,
            1.0,
        )
        painter.drawPixmap(box.center().x() - 6, box.center().y() - 6, 12, 12, pm)

    def _paint_grid_card(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> None:
        tokens = self.context.tokens
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        card = option.rect.adjusted(4, 4, -4, -4)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        is_active = bool(index.data(ModListRole.IS_ACTIVE))

        bg = (
            QColor(tokens.bg_selected)
            if selected
            else (QColor(tokens.bg_hover) if hovered else QColor(tokens.bg_surface))
        )
        border_color = (
            QColor(tokens.border_focus)
            if (selected or is_active)
            else (QColor(tokens.border_strong) if hovered else QColor(tokens.border_subtle))
        )
        border_w = 1.8 if selected else (1.4 if is_active else 1.0)
        painter.setPen(QPen(border_color, border_w))
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(card), tokens.card_radius, tokens.card_radius)

        # 顶部 16:9 封面区
        cover_height = 114
        cover_rect = QRect(card.left() + 6, card.top() + 6, card.width() - 12, cover_height)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(cover_rect), tokens.control_radius, tokens.control_radius)
        painter.save()
        painter.setClipPath(clip)

        image = index.data(ModListRole.THUMBNAIL)
        show_thumb = index.data(ModListRole.SHOW_THUMBNAILS) is not False
        ratio = max(1.0, painter.device().devicePixelRatioF())
        if show_thumb and isinstance(image, QImage) and not image.isNull():
            pixmap = self._scaled_thumbnail_pixmap(
                image,
                cover_rect.size(),
                ratio,
                expand_crop=True,
            )
            painter.drawPixmap(cover_rect, pixmap)
        else:
            ref = index.data(ModListRole.REF)
            source_raw = str(index.data(ModListRole.SOURCE) or "")
            source_enum = (
                ModSource(source_raw)
                if source_raw in {ModSource.LOCAL.value, ModSource.WORKSHOP.value}
                else None
            )
            cover = render_tactical_cover(
                str(ref) if ref is not None else str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
                str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
                source_enum,
                cover_rect.size(),
                tokens,
                ratio=ratio,
            )
            painter.drawPixmap(cover_rect, cover)
        painter.restore()

        update_badge = self.workshop_update_badge_rect(option, index)
        if update_badge.isValid():
            self._draw_badge(
                painter,
                update_badge.left(),
                update_badge.top(),
                self.context.tr("mods.steam_pending_update"),
                tokens.status_high,
                base_font=option.font,
                height=update_badge.height(),
            )

        # 中部标题与状态徽章行
        content_left = card.left() + 10
        content_width = max(40, card.width() - 20)
        name = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        title_font = QFont(option.font)
        title_font.setPixelSize(round(tokens.body_px))
        title_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(
            QColor(
                tokens.status_critical
                if bool(index.data(ModListRole.MISSING))
                else tokens.text_primary
            )
        )
        title_rect = QRect(content_left, cover_rect.bottom() + 8, content_width, 20)
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            QFontMetrics(title_font).elidedText(name, Qt.TextElideMode.ElideRight, content_width),
        )

        meta_y = title_rect.bottom() + 4
        source = str(index.data(ModListRole.SOURCE) or "")
        source_text = self.context.tr(
            "ui.a.list.source_workshop"
            if source == ModSource.WORKSHOP.value
            else "ui.a.list.source_local"
        )
        version = str(index.data(ModListRole.VERSION_COMPAT) or "unknown")
        version_text = self.context.tr(f"ui.a.list.version_{version}")
        source_badge = self._draw_badge(
            painter,
            content_left,
            meta_y,
            source_text,
            tokens.text_secondary,
            base_font=option.font,
        )
        version_badge = self._draw_badge(
            painter,
            source_badge.right() + 4,
            meta_y,
            version_text,
            self._version_color(version),
            base_font=option.font,
        )
        conflict = str(index.data(ModListRole.CONFLICT_SEVERITY) or "")
        badge_right = version_badge.right()
        if conflict:
            severity = ConflictSeverity(conflict)
            c_badge = self._draw_badge(
                painter,
                version_badge.right() + 4,
                meta_y,
                self._conflict_text(severity),
                self._severity_color(severity),
                base_font=option.font,
            )
            badge_right = c_badge.right()

        size_left = badge_right + 6
        size_width = max(0, card.right() - 10 - size_left)
        if size_width >= 28:
            size_font = QFont(option.font)
            size_font.setFamily("Cascadia Mono")
            size_font.setPixelSize(round(tokens.secondary_px))
            painter.setFont(size_font)
            painter.setPen(QColor(tokens.text_muted))
            size_text = self._format_size(index.data(ModListRole.SIZE_BYTES))
            painter.drawText(
                QRect(size_left, meta_y, size_width, 18),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                QFontMetrics(size_font).elidedText(
                    size_text,
                    Qt.TextElideMode.ElideRight,
                    size_width,
                ),
            )

        # 底部操作行：目录 / 工坊 + 右下蓝色开关
        dir_box = self.open_dir_rect(option, index)
        if dir_box.isValid():
            self._paint_quick_icon(painter, dir_box, "fa5s.folder-open", hovered=hovered)
        ws_box = self.open_workshop_rect(option, index)
        if ws_box.isValid():
            self._paint_quick_icon(painter, ws_box, "fa5b.steam", hovered=hovered)
        switch_box = self.toggle_switch_rect(option, index)
        if switch_box.isValid():
            self._paint_toggle_switch(painter, switch_box, is_active)

        painter.restore()

    def _paint_list_row(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> None:
        tokens = self.context.tokens
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        is_active = bool(index.data(ModListRole.IS_ACTIVE))

        bg = (
            QColor(tokens.bg_selected)
            if selected
            else (QColor(tokens.bg_hover) if hovered else QColor(tokens.bg_surface))
        )
        border = (
            QColor(tokens.border_focus)
            if selected or (not self.active and is_active)
            else QColor(tokens.border_subtle)
        )
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(rect), tokens.control_radius, tokens.control_radius)

        x = rect.left() + 8
        if self.active:
            number = index.data(ModListRole.ROW_NUMBER)
            pill = QRect(x, rect.center().y() - 11, 28, 22)
            painter.setPen(QPen(QColor(tokens.border_focus), 1.0))
            painter.setBrush(QColor(tokens.accent_soft))
            painter.drawRoundedRect(QRectF(pill), 6, 6)
            painter.setPen(QColor(tokens.text_primary))
            number_font = QFont(option.font)
            number_font.setFamily("Cascadia Mono")
            number_font.setPixelSize(round(tokens.secondary_px))
            number_font.setWeight(QFont.Weight.Bold)
            painter.setFont(number_font)
            painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, f"{int(number):02d}")
            x += 34

        show_thumbnail = index.data(ModListRole.SHOW_THUMBNAILS) is not False
        if show_thumbnail:
            image = index.data(ModListRole.THUMBNAIL)
            image_rect = QRect(x, rect.center().y() - 18, 36, 36)
            painter.setPen(QPen(QColor(tokens.border_subtle), 1))
            painter.setBrush(QColor(tokens.bg_elevated))
            painter.drawRoundedRect(image_rect, 6, 6)
            if isinstance(image, QImage) and not image.isNull():
                ratio = max(1.0, painter.device().devicePixelRatioF())
                pixmap = self._scaled_thumbnail_pixmap(image, image_rect.size(), ratio)
                painter.drawPixmap(image_rect, pixmap)
            x += 44

        update_badge = self.workshop_update_badge_rect(option, index)
        right_reserved = self._list_trailing_reserved(rect)
        name_right = (
            update_badge.left() - 6 if update_badge.isValid() else rect.right() - right_reserved - 8
        )
        text_width = max(20, name_right - x)
        name = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
        font = QFont(option.font)
        font.setPixelSize(round(tokens.body_px))
        font.setWeight(QFont.Weight.Medium if self.active else QFont.Weight.Normal)
        painter.setFont(font)
        painter.setPen(
            QColor(
                tokens.status_critical
                if bool(index.data(ModListRole.MISSING))
                else tokens.text_primary
            )
        )
        source = str(index.data(ModListRole.SOURCE) or "")
        source_text = self.context.tr(
            "ui.a.list.source_workshop"
            if source == ModSource.WORKSHOP.value
            else "ui.a.list.source_local"
        )
        version = str(index.data(ModListRole.VERSION_COMPAT) or "unknown")
        version_text = self.context.tr(f"ui.a.list.version_{version}")
        conflict = str(index.data(ModListRole.CONFLICT_SEVERITY) or "")
        metrics = QFontMetrics(font)
        name_y = rect.top() + (1 if show_thumbnail else 0)
        name_height = 22 if show_thumbnail else 16
        if update_badge.isValid():
            self._draw_badge(
                painter,
                update_badge.left(),
                update_badge.top(),
                self.context.tr("mods.steam_pending_update"),
                tokens.status_high,
                base_font=option.font,
                height=update_badge.height(),
            )
            painter.setFont(font)
            painter.setPen(
                QColor(
                    tokens.status_critical
                    if bool(index.data(ModListRole.MISSING))
                    else tokens.text_primary
                )
            )
        painter.drawText(
            QRect(x, name_y, text_width, name_height),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            metrics.elidedText(name, Qt.TextElideMode.ElideRight, text_width),
        )
        detail_y = rect.top() + (26 if show_thumbnail else 16)
        source_badge = self._draw_badge(
            painter,
            x,
            detail_y,
            source_text,
            tokens.text_secondary,
            base_font=option.font,
        )
        version_badge = self._draw_badge(
            painter,
            source_badge.right() + 4,
            detail_y,
            version_text,
            self._version_color(version),
            base_font=option.font,
        )
        conflict_badge = QRect()
        if conflict:
            severity = ConflictSeverity(conflict)
            conflict_badge = self._draw_badge(
                painter,
                version_badge.right() + 4,
                detail_y,
                self._conflict_text(severity),
                self._severity_color(severity),
                base_font=option.font,
            )
        meta_x = (
            conflict_badge.right() + 4 if conflict_badge.isValid() else version_badge.right() + 4
        )
        meta_right = rect.right() - right_reserved
        meta_width = max(0, meta_right - meta_x)
        if meta_width:
            meta_font = QFont(option.font)
            meta_font.setPixelSize(round(tokens.secondary_px))
            meta_font.setWeight(QFont.Weight.Medium)
            painter.setFont(meta_font)
            painter.setPen(QColor(tokens.text_muted))
            mod_id = str(index.data(ModListRole.MOD_ID) or "")
            size_text = self._format_size(index.data(ModListRole.SIZE_BYTES))
            meta_text = f"{mod_id} · {size_text}" if mod_id else size_text
            painter.drawText(
                QRect(meta_x, detail_y, meta_width, 18),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                QFontMetrics(meta_font).elidedText(
                    meta_text,
                    Qt.TextElideMode.ElideRight,
                    meta_width,
                ),
            )
        if self.active:
            up_rect, down_rect = self.move_button_rects(option, index)
            rem_rect = self.remove_button_rect(option, index)
            ratio = max(1.0, painter.device().devicePixelRatioF())
            arrow_color = tokens.text_primary if hovered or selected else tokens.text_muted
            up_pm = self._arrow_pixmap("fa5s.chevron-up", arrow_color, 11, ratio)
            down_pm = self._arrow_pixmap("fa5s.chevron-down", arrow_color, 11, ratio)
            rem_pm = self._arrow_pixmap(
                "fa5s.times",
                tokens.status_critical if hovered else tokens.text_muted,
                11,
                ratio,
            )
            painter.drawPixmap(up_rect.center().x() - 5, up_rect.center().y() - 5, 11, 11, up_pm)
            painter.drawPixmap(
                down_rect.center().x() - 5, down_rect.center().y() - 5, 11, 11, down_pm
            )
            painter.drawPixmap(rem_rect.center().x() - 5, rem_rect.center().y() - 5, 11, 11, rem_pm)
        else:
            dir_box = self.open_dir_rect(option, index)
            if dir_box.isValid():
                self._paint_quick_icon(painter, dir_box, "fa5s.folder-open", hovered=hovered)
            ws_box = self.open_workshop_rect(option, index)
            if ws_box.isValid():
                self._paint_quick_icon(painter, ws_box, "fa5b.steam", hovered=hovered)
            switch_box = self.toggle_switch_rect(option, index)
            if switch_box.isValid():
                self._paint_toggle_switch(painter, switch_box, is_active)
        painter.restore()

    def _draw_badge(
        self,
        painter: QPainter,
        x: int,
        y: int,
        text: str | int,
        color: str,
        *,
        base_font: QFont | None = None,
        height: int = 18,
    ) -> QRect:
        tokens = self.context.tokens
        font = self._badge_font(base_font=base_font, max_height=height)
        painter.setFont(font)
        metrics = QFontMetrics(font)
        rendered = str(text)
        width = self._badge_width(metrics, text)
        rect = QRect(x, y, width, height)
        painter.setPen(QPen(QColor(tokens.border_subtle), 1))
        painter.setBrush(QColor(tokens.bg_elevated))
        painter.drawRoundedRect(rect, tokens.badge_radius, tokens.badge_radius)
        painter.setPen(QColor(color))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, rendered)
        return rect

    def workshop_update_badge_rect(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> QRect:
        """返回标题行右侧或封面右上角 Steam 待更新徽章的完整绘制矩形。"""
        if not bool(index.data(ModListRole.WORKSHOP_UPDATE_PENDING)):
            return QRect()
        if self._is_grid():
            card = option.rect.adjusted(4, 4, -4, -4)
            font = self._badge_font(base_font=option.font, max_height=18)
            text = self.context.tr("mods.steam_pending_update")
            width = self._badge_width(QFontMetrics(font), text)
            return QRect(
                max(card.left() + 10, card.right() - 12 - width), card.top() + 12, width, 18
            )
        rect = option.rect.adjusted(2, 1, -2, -1)
        compact = index.data(ModListRole.SHOW_THUMBNAILS) is False
        height = 16 if compact else 18
        font = self._badge_font(base_font=option.font, max_height=height)
        text = self.context.tr("mods.steam_pending_update")
        width = self._badge_width(QFontMetrics(font), text)
        right_padding = self._list_trailing_reserved(rect)
        left = max(rect.left() + 8, rect.right() - right_padding - width)
        top = rect.top() + (0 if compact else 1)
        return QRect(left, top, width, height)

    def conflict_badge_rect(
        self,
        option: QStyleOptionViewItem,
        index: ModelIndex,
    ) -> QRect:
        """与绘制共用完全一致的字体度量，确保冲突角标像素级精确命中。"""
        if not index.data(ModListRole.CONFLICT_SEVERITY):
            return QRect()
        font = self._badge_font(base_font=option.font, max_height=18)
        metrics = QFontMetrics(font)
        source = str(index.data(ModListRole.SOURCE) or "")
        source_text = self.context.tr(
            "ui.a.list.source_workshop"
            if source == ModSource.WORKSHOP.value
            else "ui.a.list.source_local"
        )
        version = str(index.data(ModListRole.VERSION_COMPAT) or "unknown")
        version_text = self.context.tr(f"ui.a.list.version_{version}")
        conflict = str(index.data(ModListRole.CONFLICT_SEVERITY) or "")
        conflict_text = self._conflict_text(ConflictSeverity(conflict))

        if self._is_grid():
            card = option.rect.adjusted(4, 4, -4, -4)
            content_left = card.left() + 10
            meta_y = card.top() + 6 + 114 + 8 + 20 + 4
            source_right = content_left + self._badge_width(metrics, source_text)
            version_right = source_right + 4 + self._badge_width(metrics, version_text)
            return QRect(
                version_right + 4,
                meta_y,
                self._badge_width(metrics, conflict_text),
                18,
            )

        rect = option.rect.adjusted(2, 1, -2, -1)
        x = rect.left() + 8
        if self.active:
            x += 34
        if index.data(ModListRole.SHOW_THUMBNAILS) is not False:
            x += 44
        source_right = x + self._badge_width(metrics, source_text)
        version_right = source_right + 4 + self._badge_width(metrics, version_text)
        detail_y = rect.top() + (16 if index.data(ModListRole.SHOW_THUMBNAILS) is False else 26)
        return QRect(
            version_right + 4,
            detail_y,
            self._badge_width(metrics, conflict_text),
            18,
        )

    @staticmethod
    def _badge_width(metrics: QFontMetrics, text: str | int) -> int:
        rendered = str(text)
        return metrics.horizontalAdvance(rendered) + 10 if len(rendered) > 1 else 18

    def _badge_font(
        self,
        *,
        base_font: QFont | None = None,
        max_height: int = 18,
    ) -> QFont:
        """基于应用字体派生能在给定 badge 高度内完整容纳的主题字体。"""
        font = QFont(base_font) if base_font is not None else QFont()
        pixel_size = max(6, round(self.context.tokens.secondary_px))
        font.setPixelSize(pixel_size)
        font.setWeight(QFont.Weight.DemiBold)
        while pixel_size > 6 and QFontMetrics(font).height() > max_height - 2:
            pixel_size -= 1
            font.setPixelSize(pixel_size)
        return font

    def _version_color(self, version: str) -> str:
        if version == "any":
            return self.context.tokens.text_secondary
        if version in {"outdated", "future"}:
            return self.context.tokens.status_high
        if version == "compatible":
            return self.context.tokens.status_ok
        return self.context.tokens.text_muted

    def _severity_color(self, severity: ConflictSeverity) -> str:
        return {
            ConflictSeverity.CRITICAL: self.context.tokens.status_critical,
            ConflictSeverity.HIGH: self.context.tokens.status_high,
            ConflictSeverity.MEDIUM: self.context.tokens.status_medium,
            ConflictSeverity.LOW: self.context.tokens.text_muted,
        }[severity]

    def _conflict_text(self, severity: ConflictSeverity) -> str:
        """返回已本地化的冲突最高等级，避免把角标误当成冲突计数。"""
        return self.context.tr(f"ui.c.severity.{severity.value}")

    def _format_size(self, value: object) -> str:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return self.context.tr("ui.a.list.version_unknown")
        size = float(value)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if size < 1024 or unit == "TiB":
                return f"{size:.1f} {unit}"
            size /= 1024
        return self.context.tr("ui.a.list.version_unknown")


class ModListView(QListView):
    """支持大封面卡片画廊与紧凑列表双视图的高性能虚拟列表。"""

    record_activated = Signal(object)
    selection_changed = Signal(object)
    remove_requested = Signal(object)
    move_requested = Signal(int, int)
    order_changed = Signal(object)
    conflicts_requested = Signal(object)
    toggle_requested = Signal(object)
    open_dir_requested = Signal(object)
    open_workshop_requested = Signal(object)

    def __init__(
        self,
        context: UiContext,
        *,
        active: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.active = active
        self._view_mode: Literal["grid", "list"] = "list"
        self._state: WorkbenchState | None = None
        self._records: tuple[ModRecord, ...] = ()
        self._catalogue_revision: int | None = None
        self._thumbnail_jobs: set[str] = set()
        self._size_jobs: set[str] = set()
        self._size_attempted: set[ModRef] = set()
        self._thumbnail_namespace = uuid.uuid4().hex
        self._metadata_scheduled = False
        self.model_impl = ModListModel(active=active, parent=self)
        self.setModel(self.model_impl)
        self.setItemDelegate(ModListDelegate(context, active=active, parent=self))
        self.setUniformItemSizes(True)
        self.setSelectionMode(QListView.SelectionMode.SingleSelection)
        self.setSelectionBehavior(QListView.SelectionBehavior.SelectRows)
        self.setMouseTracking(True)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        if self.active:
            self.setDragEnabled(True)
            self.setAcceptDrops(True)
            self.setDropIndicatorShown(True)
            self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
            self.setDefaultDropAction(Qt.DropAction.MoveAction)
            self.setSpacing(4)
        self.doubleClicked.connect(self._on_double_clicked)
        self.selectionModel().currentChanged.connect(self._on_current_changed)
        self.model_impl.rowsMoved.connect(
            lambda *_args: self.order_changed.emit(self.model_impl.order_refs())
        )
        self.verticalScrollBar().valueChanged.connect(self._schedule_visible_metadata)
        self.context.language_changed.connect(self.viewport().update)
        self.context.theme_changed.connect(self.viewport().update)
        self.context.job_finished.connect(self._on_context_job_finished)

    @property
    def view_mode(self) -> Literal["grid", "list"]:
        """返回当前装备库视图模式（卡片画廊或紧凑列表）。"""
        return "list" if self.active else self._view_mode

    def set_view_mode(self, mode: Literal["grid", "list"]) -> None:
        """在卡片画廊与紧凑列表之间无损切换视图布局。"""
        if self.active:
            return
        normalized: Literal["grid", "list"] = "grid" if mode == "grid" else "list"
        if normalized == self._view_mode:
            return
        self._view_mode = normalized
        delegate = self.itemDelegate()
        if isinstance(delegate, ModListDelegate):
            delegate.set_view_mode(normalized)
        if normalized == "grid":
            self.setViewMode(QListView.ViewMode.IconMode)
            self.setFlow(QListView.Flow.LeftToRight)
            self.setResizeMode(QListView.ResizeMode.Adjust)
            self.setMovement(QListView.Movement.Static)
            self.setWrapping(True)
            self.setSpacing(8)
            self.setUniformItemSizes(True)
            self.setSelectionBehavior(QListView.SelectionBehavior.SelectItems)
            self._sync_grid_card_size()
        else:
            self.setViewMode(QListView.ViewMode.ListMode)
            self.setFlow(QListView.Flow.TopToBottom)
            self.setWrapping(False)
            self.setSpacing(4)
            self.setUniformItemSizes(True)
            self.setSelectionBehavior(QListView.SelectionBehavior.SelectRows)
        self.doItemsLayout()
        self.viewport().update()
        self._schedule_visible_metadata()

    def _sync_grid_card_size(self) -> None:
        if self.active or self._view_mode != "grid":
            return
        delegate = self.itemDelegate()
        if not isinstance(delegate, ModListDelegate):
            return
        avail = max(250, self.viewport().width() - 16)
        spacing = max(0, self.spacing())
        columns = max(1, min(4, (avail + spacing) // (238 + spacing)))
        card_w = max(224, (avail - spacing * (columns + 1)) // columns)
        delegate.set_card_size(QSize(card_w, 222))

    def set_state(self, state: WorkbenchState) -> None:
        """更新冻结状态；保留当前引用选择。"""
        selected = self.selected_ref()
        self._state = state
        if (
            self._catalogue_revision is not None
            and self._catalogue_revision != state.catalogue.revision
        ):
            self.model_impl.clear_thumbnails()
            self.model_impl.clear_sizes()
            self._size_attempted.clear()
            for key in tuple(self._size_jobs):
                self.context.cancel_job(key)
            self._size_jobs.clear()
        self._catalogue_revision = state.catalogue.revision
        self.model_impl.set_state(state)
        if selected is not None:
            self.select_ref(selected)
        self._schedule_visible_metadata()

    def set_records(self, records: tuple[ModRecord, ...]) -> None:
        """更新已过滤的模组库记录。"""
        self._records = records
        if not self.active:
            selected = self.selected_ref()
            self.model_impl.set_records(records)
            if selected is not None:
                self.select_ref(selected)
            self._schedule_visible_metadata()

    def selected_ref(self) -> ModRef | None:
        """返回当前完整引用。"""
        index = self.currentIndex()
        return cast_ref if index.isValid() and (cast_ref := index.data(ModListRole.REF)) else None

    def selected_row(self) -> int:
        """返回当前行号，无选择时为 -1。"""
        return self.currentIndex().row() if self.currentIndex().isValid() else -1

    def select_ref(self, ref: ModRef) -> bool:
        """按完整来源引用恢复选择。"""
        row = self.model_impl.row_for_ref(ref)
        if row < 0:
            return False
        self.setCurrentIndex(self.model_impl.index(row, 0))
        return True

    def selected_item(self) -> ModRecord | ActiveEntry | None:
        """返回当前业务对象。"""
        row = self.selected_row()
        if row < 0:
            return None
        record, entry, _ref, _token = self.model_impl.item_at(row)
        return entry if self.active else record

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.active and self.selected_row() >= 0:
            row = self.selected_row()
            ref = self.selected_ref()
            if event.key() == Qt.Key.Key_Delete and ref is not None:
                self.remove_requested.emit(ref)
                event.accept()
                return
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier and event.key() in {
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
            }:
                target = row - 1 if event.key() == Qt.Key.Key_Up else row + 1
                if 0 <= target < self.model_impl.rowCount():
                    self.move_requested.emit(row, target)
                event.accept()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            index = self.indexAt(pos)
            if index.isValid():
                ref = index.data(ModListRole.REF)
                record = index.data(ModListRole.RECORD)
                delegate = self.itemDelegate()
                if isinstance(delegate, ModListDelegate):
                    option = self._delegate_option(delegate, index)
                    option.rect = self.visualRect(index)
                    badge_rect = delegate.conflict_badge_rect(option, index)
                    if isinstance(ref, ModRef) and badge_rect.contains(pos):
                        self.conflicts_requested.emit(ref)
                        event.accept()
                        return
                    if not self.active and isinstance(record, ModRecord):
                        if delegate.toggle_switch_rect(option, index).contains(pos):
                            self.setCurrentIndex(index)
                            self.toggle_requested.emit(record)
                            event.accept()
                            return
                        if delegate.open_dir_rect(option, index).contains(pos):
                            self.setCurrentIndex(index)
                            self.open_dir_requested.emit(record)
                            event.accept()
                            return
                        if delegate.open_workshop_rect(option, index).contains(pos):
                            self.setCurrentIndex(index)
                            self.open_workshop_requested.emit(record)
                            event.accept()
                            return
                    if self.active:
                        if isinstance(ref, ModRef) and delegate.remove_button_rect(
                            option, index
                        ).contains(pos):
                            self.remove_requested.emit(ref)
                            event.accept()
                            return
                        up_rect, down_rect = delegate.move_button_rects(option, index)
                        row = index.row()
                        if up_rect.contains(pos):
                            if row > 0:
                                self.move_requested.emit(row, row - 1)
                            event.accept()
                            return
                        if down_rect.contains(pos):
                            if row + 1 < self.model_impl.rowCount():
                                self.move_requested.emit(row, row + 1)
                            event.accept()
                            return
        super().mousePressEvent(event)

    @staticmethod
    def _delegate_option(
        delegate: ModListDelegate,
        index: QModelIndex,
    ) -> QStyleOptionViewItem:
        """初始化与当前行状态一致的 Delegate 绘制选项。"""
        option = QStyleOptionViewItem()
        delegate.initStyleOption(option, index)
        return option

    def dropEvent(self, event: QDropEvent) -> None:
        """在模型中原子移动当前行，避免默认 InternalMove 再删除源行。"""
        if not self.active or event.source() is not self:
            event.ignore()
            return
        source_row = self.currentIndex().row()
        position = event.position().toPoint()
        target_index = self.indexAt(position)
        if target_index.isValid():
            target_row = target_index.row()
            if position.y() >= self.visualRect(target_index).center().y():
                target_row += 1
        else:
            target_row = self.model_impl.rowCount()
        if self.model_impl.moveRows(
            QModelIndex(),
            source_row,
            1,
            QModelIndex(),
            target_row,
        ):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.ignore()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_grid_card_size()
        self._schedule_visible_metadata()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_grid_card_size()
        self._schedule_visible_metadata()

    def _on_double_clicked(self, index: QModelIndex) -> None:
        if self.active:
            return
        record = index.data(ModListRole.RECORD)
        if isinstance(record, ModRecord):
            self.record_activated.emit(record)

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if not current.isValid():
            self.selection_changed.emit(None)
            return
        record = current.data(ModListRole.RECORD)
        entry = current.data(ModListRole.ACTIVE_ENTRY)
        self.selection_changed.emit(entry if self.active and entry is not None else record)

    def _schedule_visible_metadata(self, _value: int | None = None) -> None:
        if self._metadata_scheduled or not self.isVisible() or self.model_impl.rowCount() == 0:
            return
        self._metadata_scheduled = True
        QTimer.singleShot(0, self._load_visible_metadata)

    def _load_visible_metadata(self) -> None:
        self._metadata_scheduled = False
        if not self.isVisible():
            return
        rect = self.viewport().rect()
        row_count = self.model_impl.rowCount()
        if row_count <= 0:
            return
        visible_rows: list[int] = []
        if not self.active and self._view_mode == "grid":
            for row in range(row_count):
                if rect.intersects(self.visualRect(self.model_impl.index(row, 0))):
                    visible_rows.append(row)
        else:
            first = self.indexAt(rect.topLeft()).row()
            last = self.indexAt(rect.bottomRight()).row()
            if first < 0:
                first = 0
            if last < 0:
                last = min(row_count - 1, 20)
            visible_rows = list(range(first, last + 1))

        dpr = max(1.0, self.devicePixelRatioF())
        if not self.active and self._view_mode == "grid":
            req_w = round(260 * dpr)
            req_h = round(130 * dpr)
        else:
            req_w = round(36 * dpr)
            req_h = round(36 * dpr)

        for row in visible_rows:
            record, _entry, ref, _token = self.model_impl.item_at(row)
            if record is None or ref is None:
                continue
            self._load_row_size(record, ref)
            if not (self._state or self.context.state).config.ui.show_thumbnails:
                continue
            if record.preview_image is None:
                continue
            thumbnail = self.model_impl.data(
                self.model_impl.index(row, 0),
                ModListRole.THUMBNAIL,
            )
            if isinstance(thumbnail, QImage):
                continue
            key = (
                f"ui.a.thumbnail.{self._thumbnail_namespace}."
                + hashlib.sha256(f"{ref}|{record.preview_image}".encode()).hexdigest()
            )
            if key in self._thumbnail_jobs:
                continue
            self._thumbnail_jobs.add(key)
            path = record.preview_image
            context_ref = ref

            def loaded(
                result: ThumbnailResult,
                expected_ref: ModRef = context_ref,
            ) -> None:
                if not result.image.isNull():
                    self.model_impl.set_thumbnail(expected_ref, result.image)

            def finished(_status: str, job_key: str = key) -> None:
                self._thumbnail_jobs.discard(job_key)

            submitted = self.context.load_thumbnail(
                key,
                path,
                width=req_w,
                height=req_h,
                on_success=loaded,
                on_finished=finished,
            )
            if not submitted:
                self._thumbnail_jobs.discard(key)

    def _load_row_size(self, record: ModRecord, ref: ModRef) -> None:
        """只对缺少可靠元数据的本地模组提交后台目录统计。"""
        if (
            record.ref.source is not ModSource.LOCAL
            or ref in self._size_attempted
            or self.model_impl.data(
                self.model_impl.index(self.model_impl.row_for_ref(ref), 0),
                ModListRole.SIZE_BYTES,
            )
            is not None
        ):
            return
        key = (
            f"ui.a.size.{self._thumbnail_namespace}."
            + hashlib.sha256(f"{ref}|{record.folder_path}".encode()).hexdigest()
        )
        if key in self._size_jobs:
            return
        self._size_attempted.add(ref)
        self._size_jobs.add(key)
        folder = record.folder_path

        def loaded(
            size_bytes: int | None,
            expected_ref: ModRef = ref,
        ) -> None:
            if size_bytes is not None:
                self.model_impl.set_size(expected_ref, size_bytes)

        def finished(_status: str, job_key: str = key) -> None:
            self._size_jobs.discard(job_key)

        submitted = self.context.run_job(
            key,
            lambda job: self._measure_folder_bytes(folder, job),
            on_success=loaded,
            on_finished=finished,
        )
        if not submitted:
            self._size_jobs.discard(key)
            self._size_attempted.discard(ref)

    @staticmethod
    def _measure_folder_bytes(folder: Path, job: JobContext) -> int | None:
        """在 worker 中统计普通文件字节数，失败或取消时明确返回未知。"""
        if not folder.is_dir():
            return None
        total = 0
        file_count = 0
        incomplete = False

        def on_error(_error: OSError) -> None:
            nonlocal incomplete
            incomplete = True

        for current_root, directory_names, file_names in os.walk(
            folder,
            followlinks=False,
            onerror=on_error,
        ):
            job.raise_if_cancelled()
            current = Path(current_root)
            directory_names[:] = [
                name for name in directory_names if not (current / name).is_symlink()
            ]
            for position, name in enumerate(file_names):
                if position % 128 == 0:
                    job.raise_if_cancelled()
                    job.progress(file_count, 0)
                path = current / name
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    total += path.stat().st_size
                except OSError:
                    incomplete = True
                    continue
                file_count += 1
        job.progress(file_count, 0)
        return None if incomplete else total

    def _on_context_job_finished(self, key: str, _status: str) -> None:
        if key in self._thumbnail_jobs:
            self._thumbnail_jobs.discard(key)
        if key in self._size_jobs:
            self._size_jobs.discard(key)
