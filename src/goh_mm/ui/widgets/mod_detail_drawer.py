"""可折叠 Mod 详情抽屉及后台只读元数据加载。"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal, Slot
from PySide6.QtGui import QAction, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import WorkbenchState
from goh_mm.core.gem_markup import gem_markup_to_html
from goh_mm.core.models import ModRecord, ModSource
from goh_mm.services.thumbnail_service import ThumbnailResult
from goh_mm.ui.context import UiContext
from goh_mm.ui.desktop_opener import resolve_workshop_id
from goh_mm.ui.widgets.badge import Badge
from goh_mm.ui.widgets.tactical_cover import render_tactical_cover
from goh_mm.ui.workers import JobContext


class ModDetailDrawer(QFrame):
    """右侧按需滑出详情检查器；磁盘统计、封面和打开目录操作全部异步。"""

    conflicts_requested = Signal(object)
    collapse_changed = Signal(bool)

    def __init__(
        self,
        context: UiContext,
        parent: QWidget | None = None,
        *,
        opener: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self._opener = opener
        self._record: ModRecord | None = None
        self._state: WorkbenchState | None = None
        self._conflict_count = 0
        self._generation = 0
        self._expanded = context.state.config.ui.detail_drawer_expanded
        self._last_state_expanded = self._expanded
        self._size_bytes: int | None = None
        self._file_count = 0
        self.setObjectName("InspectorPanel")
        self.setMinimumWidth(336)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        header = QWidget(self)
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)
        self.title_label = QLabel(self)
        self.title_label.setObjectName("SectionTitle")
        self.title_label.setWordWrap(True)
        header_layout.addWidget(self.title_label, 1)
        self.source_badge = Badge(parent=self)
        header_layout.addWidget(self.source_badge)
        self.toggle_button = QToolButton(self)
        self.toggle_button.setCheckable(True)
        self.toggle_button.setChecked(self._expanded)
        self.toggle_button.setArrowType(
            Qt.ArrowType.RightArrow if self._expanded else Qt.ArrowType.LeftArrow
        )
        self.toggle_button.toggled.connect(self._set_expanded)
        header_layout.addWidget(self.toggle_button)
        root.addWidget(header)

        header_divider = QFrame(self)
        header_divider.setObjectName("SidebarDivider")
        header_divider.setFrameShape(QFrame.Shape.HLine)
        root.addWidget(header_divider)

        self.body = QWidget(self)
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(10)
        self.cover_label = QLabel(self.body)
        self.cover_label.setFixedHeight(168)
        self.cover_label.setMinimumWidth(260)
        self.cover_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cover_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cover_label.setObjectName("Elevated")
        body_layout.addWidget(self.cover_label)

        info = QWidget(self.body)
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(8)
        self.meta_grid = QGridLayout()
        self.meta_grid.setContentsMargins(0, 0, 0, 0)
        self.meta_grid.setHorizontalSpacing(12)
        self.meta_grid.setVerticalSpacing(6)
        self.id_value = QLabel(info)
        self.id_value.setObjectName("MonoValue")
        self.id_value.setWordWrap(True)
        self.id_value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.version_value = QLabel(info)
        self.version_value.setObjectName("MonoValue")
        self.version_value.setWordWrap(True)
        self.size_value = QLabel(info)
        self.size_value.setObjectName("MonoValue")
        self.size_value.setWordWrap(True)
        self.updated_value = QLabel(info)
        self.updated_value.setObjectName("MonoValue")
        self.updated_value.setWordWrap(True)
        self.tags_value = QLabel(info)
        self.tags_value.setWordWrap(True)
        self.tags_value.setMaximumHeight(36)
        self.dependencies_value = QLabel(info)
        self.dependencies_value.setWordWrap(True)
        self.dependencies_value.setMaximumHeight(36)
        self.path_value = QLabel(info)
        self.path_value.setObjectName("DetailValue")
        self.path_value.setWordWrap(True)
        self.path_value.setMaximumHeight(36)
        self._field_labels = tuple(self._new_secondary_label() for _ in range(7))
        for field_label in self._field_labels:
            field_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        id_label, version_label, size_label, updated_label, tags_label, deps_label, folder_label = (
            self._field_labels
        )
        self.meta_grid.addWidget(id_label, 0, 0)
        self.meta_grid.addWidget(self.id_value, 0, 1)
        self.meta_grid.addWidget(version_label, 1, 0)
        self.meta_grid.addWidget(self.version_value, 1, 1)
        self.meta_grid.addWidget(size_label, 2, 0)
        self.meta_grid.addWidget(self.size_value, 2, 1)
        self.meta_grid.addWidget(updated_label, 3, 0)
        self.meta_grid.addWidget(self.updated_value, 3, 1)
        self.meta_grid.addWidget(folder_label, 4, 0)
        self.meta_grid.addWidget(self.path_value, 4, 1)
        self.meta_grid.addWidget(tags_label, 5, 0)
        self.meta_grid.addWidget(self.tags_value, 5, 1)
        self.meta_grid.addWidget(deps_label, 6, 0)
        self.meta_grid.addWidget(self.dependencies_value, 6, 1)
        self.meta_grid.setColumnStretch(1, 1)
        info_layout.addLayout(self.meta_grid)

        self.description = QTextBrowser(info)
        self.description.setOpenExternalLinks(False)
        self.description.setOpenLinks(False)
        self.description.setMinimumHeight(48)
        self.description.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.description.hide()
        info_layout.addWidget(self.description, 1)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.open_folder_button = QPushButton(info)
        self.open_folder_button.setStyleSheet("padding: 4px 8px;")
        self.open_folder_button.clicked.connect(self._open_folder)
        self.open_workshop_button = QPushButton(info)
        self.open_workshop_button.setStyleSheet("padding: 4px 8px;")
        self.open_workshop_button.clicked.connect(self._open_workshop)
        self.open_workshop_button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.open_workshop_button.customContextMenuRequested.connect(self._show_workshop_menu)
        self.conflicts_button = QPushButton(info)
        self.conflicts_button.setStyleSheet("padding: 4px 8px;")
        self.conflicts_button.clicked.connect(self._request_conflicts)
        actions.addWidget(self.open_folder_button)
        actions.addWidget(self.open_workshop_button)
        actions.addWidget(self.conflicts_button)
        info_layout.addLayout(actions)
        body_layout.addWidget(info, 1)
        root.addWidget(self.body, 1)
        self._set_expanded(self._expanded, emit_signal=False)

        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._on_theme_changed)
        self.context.busy_changed.connect(self._on_busy_changed)
        self.context.state_changed.connect(self.set_state)
        self.collapse_changed.connect(self._persist_expansion)
        self._refresh_action_icons()
        self.retranslate_ui()
        self.set_record(None)

    def _on_theme_changed(self) -> None:
        self._refresh_action_icons()
        if bool(self.cover_label.property("placeholder")):
            self._set_cover_placeholder()

    def _refresh_action_icons(self) -> None:
        icon_fn = getattr(self.context, "icon", None)
        if not callable(icon_fn):
            return
        self.open_folder_button.setIcon(icon_fn("fa5s.folder-open"))
        self.open_workshop_button.setIcon(icon_fn("fa5b.steam"))
        self.conflicts_button.setIcon(icon_fn("fa5s.exclamation-triangle"))

    def set_record(self, record: ModRecord | None) -> None:
        """切换详情对象；旧异步结果通过 key 代次自动淘汰。"""
        self._generation += 1
        self._record = record
        if record is None:
            self.title_label.setText(self.context.tr("ui.a.detail.no_selection"))
            self.source_badge.hide()
            self._clear_values()
            self._set_cover_placeholder()
            self._set_actions_enabled(False)
            self.context.cancel_job("ui.a.detail.size")
            self.context.cancel_job("ui.a.detail.thumbnail")
            self._recalculate_conflict_count()
            self._update_conflict_button()
            return

        self._size_bytes = None
        self._file_count = 0
        self.size_value.clear()
        self.updated_value.clear()
        self._refresh_record_text()
        self._update_action_state()
        self._load_folder_stats(record)
        self._load_thumbnail(record)
        self._recalculate_conflict_count()
        self._update_conflict_button()

    def set_state(self, state: WorkbenchState) -> None:
        """用当前冻结状态更新冲突计数、折叠状态与操作权限。"""
        requested_expanded = state.config.ui.detail_drawer_expanded
        if requested_expanded != self._last_state_expanded:
            self._last_state_expanded = requested_expanded
            self._set_expanded(requested_expanded, emit_signal=False)
        self._state = state
        self._recalculate_conflict_count()
        self._update_conflict_button()
        self._update_action_state()

    def retranslate_ui(self) -> None:
        """刷新详情文案，不重新读取记录或扫描目录。"""
        self.toggle_button.setToolTip(self.context.tr("ui.a.detail.toggle"))
        self.open_folder_button.setText(self.context.tr("ui.a.detail.open_folder"))
        self.open_workshop_button.setText(self.context.tr("ui.a.detail.open_workshop"))
        self._update_conflict_button()
        labels = (
            "ui.a.detail.id",
            "ui.a.detail.version",
            "ui.a.detail.size",
            "ui.a.detail.updated",
            "ui.a.detail.tags",
            "ui.a.detail.dependencies",
            "ui.a.detail.folder",
        )
        for label, key in zip(self._field_labels, labels, strict=True):
            label.setText(self.context.tr(key))
        if self._record is None:
            self.title_label.setText(self.context.tr("ui.a.detail.no_selection"))
            self._set_cover_placeholder()
        else:
            self._refresh_record_text()
            if bool(self.cover_label.property("placeholder")):
                self._set_cover_placeholder()
        self._update_conflict_button()
        self._update_action_state()

    def _new_secondary_label(self) -> QLabel:
        label = QLabel(parent=self)
        label.setObjectName("Secondary")
        return label

    def _set_expanded(self, expanded: bool, *, emit_signal: bool = True) -> None:
        self._expanded = bool(expanded)
        self.setMinimumHeight(0)
        self.setMaximumHeight(16_777_215)
        self.body.setVisible(expanded)
        self.toggle_button.setArrowType(
            Qt.ArrowType.RightArrow if expanded else Qt.ArrowType.LeftArrow
        )
        if self.toggle_button.isChecked() != expanded:
            self.toggle_button.blockSignals(True)
            self.toggle_button.setChecked(expanded)
            self.toggle_button.blockSignals(False)
        if emit_signal:
            self.collapse_changed.emit(expanded)

    @Slot(bool)
    def _persist_expansion(self, expanded: bool) -> None:
        """通过后台配置任务保存抽屉偏好，失败时恢复已保存状态。"""
        state = self._state or self.context.state
        previous = state.config.ui.detail_drawer_expanded
        if expanded == previous:
            return
        updated_ui = replace(state.config.ui, detail_drawer_expanded=expanded)
        facade = self.context.facade

        submitted = self.context.run_job(
            "ui.a.detail.expansion",
            lambda _job: facade.update_settings(
                ui=updated_ui,
                expected_revision=state.revision,
            ),
            mutating=True,
        )
        if not submitted:
            self._set_expanded(previous, emit_signal=False)

    def _clear_values(self) -> None:
        self._size_bytes = None
        self._file_count = 0
        for widget in (
            self.id_value,
            self.version_value,
            self.size_value,
            self.updated_value,
            self.tags_value,
            self.dependencies_value,
            self.path_value,
        ):
            widget.clear()
        self.description.clear()
        self.description.hide()

    def _refresh_record_text(self) -> None:
        """从内存记录重建语言相关字段，不执行任何文件访问。"""
        record = self._record
        if record is None:
            return
        workshop = record.ref.source is ModSource.WORKSHOP
        self.source_badge.show()
        self.source_badge.setText(
            self.context.tr("ui.a.list.source_workshop" if workshop else "ui.a.list.source_local")
        )
        self.source_badge.set_severity("info" if workshop else "neutral")
        self.title_label.setText(record.display_name)
        self.id_value.setText(str(record.ref))
        self.version_value.setText(self._version_text(record))
        tags_text = ", ".join(record.tags) or self.context.tr("ui.a.common.none")
        dependencies_text = ", ".join(record.requires) or self.context.tr("ui.a.common.none")
        self.tags_value.setText(tags_text)
        self.tags_value.setToolTip(tags_text)
        self.dependencies_value.setText(dependencies_text)
        self.dependencies_value.setToolTip(dependencies_text)
        path_text = self.context.tr(
            "ui.a.detail.folder_valid" if record.folder_name_valid else "ui.a.detail.folder_invalid"
        )
        if not record.folder_name_valid and record.folder_name_issue:
            path_text = f"{path_text}\n{record.folder_name_issue}"
        self.path_value.setText(path_text)
        self.path_value.setProperty("invalid", not record.folder_name_valid)
        self.path_value.style().unpolish(self.path_value)
        self.path_value.style().polish(self.path_value)
        self.path_value.setToolTip(record.folder_name_issue or str(record.folder_path))
        if record.workshop_meta is not None and record.workshop_meta.time_updated > 0:
            self.updated_value.setText(self._format_timestamp(record.workshop_meta.time_updated))
            self.updated_value.setToolTip(
                self._format_iso_timestamp(record.workshop_meta.time_updated)
            )
        has_description = bool(record.raw_desc.strip())
        self.description.setHtml(
            gem_markup_to_html(record.raw_desc).replace("\r\n", "<br>").replace("\n", "<br>")
            if has_description
            else ""
        )
        self.description.setVisible(has_description)
        if self._size_bytes is not None:
            self.size_value.setText(self._format_size(self._size_bytes, self._file_count))

    def _update_action_state(self) -> None:
        """统一计算操作按钮可用性，支持含 fileId 的本地 Mod 跳转工坊。"""
        record = self._record
        enabled = record is not None and not self.context.busy
        self.open_folder_button.setEnabled(enabled)
        self.open_workshop_button.setEnabled(enabled and resolve_workshop_id(record) is not None)
        self.conflicts_button.setEnabled(record is not None)

    @Slot(bool)
    def _on_busy_changed(self, _busy: bool) -> None:
        self._update_action_state()

    def _set_actions_enabled(self, enabled: bool) -> None:
        self.open_folder_button.setEnabled(enabled)
        self.open_workshop_button.setEnabled(enabled)
        self.conflicts_button.setEnabled(enabled)

    def _version_text(self, record: ModRecord) -> str:
        if record.min_game_version is None and record.max_game_version is None:
            return self.context.tr("ui.a.list.version_any")
        minimum = record.min_game_version or "*"
        maximum = record.max_game_version or "*"
        compatibility = self.context.tr(f"ui.a.list.version_{record.version_compat.value}")
        return f"{minimum} – {maximum} · {compatibility}"

    def _load_folder_stats(self, record: ModRecord) -> None:
        folder = record.folder_path
        generation = self._generation

        def size_work(job: JobContext) -> tuple[int, int, int]:
            total = 0
            count = 0
            newest = 0
            for current_root, directory_names, file_names in os.walk(folder, followlinks=False):
                job.raise_if_cancelled()
                current = Path(current_root)
                directory_names[:] = [
                    name for name in directory_names if not (current / name).is_symlink()
                ]
                for position, name in enumerate(file_names):
                    if position % 128 == 0:
                        job.raise_if_cancelled()
                        job.progress(count, 0)
                    path = current / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    try:
                        stat_result = path.stat()
                    except OSError:
                        continue
                    total += stat_result.st_size
                    count += 1
                    newest = max(newest, stat_result.st_mtime_ns)
            job.progress(count, 0)
            return total, count, newest

        def loaded(result: tuple[int, int, int]) -> None:
            if generation != self._generation:
                return
            total, count, newest = (int(item) for item in result)
            self._size_bytes = total
            self._file_count = count
            self.size_value.setText(self._format_size(total, count))
            if newest and (record.workshop_meta is None or record.workshop_meta.time_updated <= 0):
                ts = newest / 1_000_000_000
                self.updated_value.setText(self._format_timestamp(ts))
                self.updated_value.setToolTip(self._format_iso_timestamp(ts))

        self.context.run_job(
            "ui.a.detail.size",
            size_work,
            on_success=loaded,
        )

    def _load_thumbnail(self, record: ModRecord) -> None:
        self._set_cover_placeholder()
        if record.preview_image is None:
            self.context.cancel_job("ui.a.detail.thumbnail")
            return
        generation = self._generation
        expected_path = record.preview_image
        ratio = max(1.0, self.devicePixelRatioF())

        def loaded(result: ThumbnailResult) -> None:
            if generation != self._generation or result.image.isNull():
                return
            current_ratio = max(ratio, self.cover_label.devicePixelRatioF())
            target_w = max(296, self.cover_label.width() or 296)
            target_h = max(160, self.cover_label.height() or 168)
            pixel_w = round(target_w * current_ratio)
            pixel_h = round(target_h * current_ratio)
            scaled = result.image.scaled(
                QSize(pixel_w, pixel_h),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            if scaled.width() > pixel_w or scaled.height() > pixel_h:
                sx = max(0, (scaled.width() - pixel_w) // 2)
                sy = max(0, (scaled.height() - pixel_h) // 2)
                scaled = scaled.copy(sx, sy, pixel_w, pixel_h)
            pixmap = QPixmap.fromImage(scaled)
            pixmap.setDevicePixelRatio(current_ratio)
            self.cover_label.setPixmap(pixmap)
            self.cover_label.setProperty("placeholder", False)
            self.cover_label.setAccessibleName(record.display_name)

        self.context.load_thumbnail(
            "ui.a.detail.thumbnail",
            expected_path,
            width=round(self.cover_label.width() * ratio),
            height=round(self.cover_label.height() * ratio),
            on_success=loaded,
        )

    def _set_cover_placeholder(self) -> None:
        placeholder = self.context.tr("ui.a.detail.no_cover")
        width = max(296, self.cover_label.width() or 296)
        height = max(160, self.cover_label.height() or 168)
        ratio = max(1.0, self.cover_label.devicePixelRatioF())
        ref_key = str(self._record.ref) if self._record is not None else "empty-inspector"
        title = self._record.display_name if self._record is not None else "GOH Mod Workbench"
        source = self._record.ref.source if self._record is not None else None
        pixmap = render_tactical_cover(
            ref_key,
            title,
            source,
            QSize(width, height),
            self.context.tokens,
            ratio=ratio,
        )
        self.cover_label.setPixmap(pixmap)
        self.cover_label.setAccessibleName(placeholder)
        self.cover_label.setProperty("placeholder", True)

    def _update_conflict_button(self) -> None:
        self.conflicts_button.setText(
            self.context.tr("ui.a.detail.conflicts", count=self._conflict_count)
        )
        self.conflicts_button.setEnabled(self._record is not None)

    def _recalculate_conflict_count(self) -> None:
        state = self._state
        if (
            state is None
            or state.conflicts.status != "ready"
            or state.conflicts.stale
            or self._record is None
        ):
            self._conflict_count = 0
            return
        self._conflict_count = sum(
            1
            for conflict in state.conflicts.conflicts
            if conflict.winner == self._record.ref or self._record.ref in conflict.losers
        )

    def _open_folder(self) -> None:
        if self._record is None:
            return
        if self._opener is not None:
            ok = bool(self._opener(str(self._record.folder_path.resolve())))
            if not ok:
                self.context.error.emit(f"打开文件夹失败：{self._record.folder_path}")
            return
        self.context.open_directory(self._record.folder_path)

    def _open_workshop(self, *, prefer_steam: bool = True) -> None:
        workshop_id = resolve_workshop_id(self._record)
        if workshop_id is None:
            return
        if self._opener is not None:
            target = (
                f"steam://url/CommunityFilePage/{workshop_id}"
                if prefer_steam
                else f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
            )
            ok = bool(self._opener(target))
            if not ok:
                self.context.error.emit(f"打开 Steam 创意工坊失败：{target}")
            return
        self.context.open_workshop(workshop_id, prefer_steam=prefer_steam)

    def _show_workshop_menu(self, position) -> None:
        if resolve_workshop_id(self._record) is None:
            return
        menu = QMenu(self)
        steam_action = QAction(self.context.tr("ui.b.mods.open_steam"), menu)
        browser_action = QAction(self.context.tr("ui.b.mods.open_browser"), menu)
        steam_action.triggered.connect(lambda: self._open_workshop(prefer_steam=True))
        browser_action.triggered.connect(lambda: self._open_workshop(prefer_steam=False))
        menu.addAction(steam_action)
        menu.addAction(browser_action)
        menu.exec(self.open_workshop_button.mapToGlobal(position))

    def _request_conflicts(self) -> None:
        if self._record is not None:
            self.conflicts_requested.emit(self._record.ref)

    def _format_size(self, size: int, count: int) -> str:
        value = float(size)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if value < 1024 or unit == "TiB":
                return self.context.tr(
                    "ui.a.detail.size_files",
                    size=f"{value:.1f} {unit}",
                    count=count,
                )
            value /= 1024
        return self.context.tr(
            "ui.a.detail.size_files",
            size=f"{size} B",
            count=count,
        )

    @staticmethod
    def _format_timestamp(timestamp: float) -> str:
        """把 Unix 秒数格式化为紧凑易读的本地年月日时分。"""
        return datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _format_iso_timestamp(timestamp: float) -> str:
        """保留带时区的完整 ISO 8601 时间供悬停 Tooltip 展示。"""
        return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")
