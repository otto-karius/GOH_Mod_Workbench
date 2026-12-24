"""存档模组反查与 options.set 快照历史页面。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import SnapshotPreview, WorkbenchState
from goh_mm.core.constants import DLC_BY_PACK
from goh_mm.core.models import ModSource, OptionsRestoreResult, OptionsSnapshot, SaveModReport
from goh_mm.services.diagnostics_models import SaveScanResult
from goh_mm.services.workshop_history import screenshot
from goh_mm.ui.context import UiContext
from goh_mm.ui.file_actions import cleanup

_JOB_SAVES = "ui.c.saves.scan"
_JOB_SNAPSHOTS = "ui.c.saves.snapshots"
_JOB_PREVIEW = "ui.c.saves.preview"
_JOB_RESTORE = "ui.c.saves.restore"
_JOB_APPLY = "ui.c.saves.apply-options"
_JOB_PRESET = "ui.c.saves.save-preset"
_STATUS_ICON_SPECS = {
    "ready": ("fa5s.check-circle", "ok"),
    "order_diff": ("fa5s.exchange-alt", "high"),
    "inactive": ("fa5s.pause-circle", "accent"),
    "missing_or_mismatch": ("fa5s.exclamation-circle", "critical"),
}
_SNAPSHOT_REASONS = {
    "手动快照": "manual",
    "manual": "manual",
    "应用 options.set 前自动备份": "automatic_apply",
    "恢复 options.set 前保护备份": "restore_protection",
}


def _named[T: QWidget](widget: T, object_name: str) -> T:
    """设置控件 objectName 并返回同一对象。"""
    widget.setObjectName(object_name)
    return widget


class _PresetNameDialog(QDialog):
    """请求用户显式输入预设名称。"""

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.setObjectName("PresetNameDialog")
        self.name_edit = _named(QLineEdit(), "PresetNameEdit")
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            context.tr("ui.c.common.save")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            context.tr("ui.c.common.cancel")
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.context.language_changed.connect(self.retranslate_ui)
        self.label = _named(QLabel(), "Secondary")
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)
        layout.addWidget(self.name_edit)
        layout.addWidget(self.buttons)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        self.setWindowTitle(self.context.tr("ui.c.saves.preset_name_title"))
        self.label.setText(self.context.tr("ui.c.saves.preset_name_label"))
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            self.context.tr("ui.c.common.save")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            self.context.tr("ui.c.common.cancel")
        )

    def preset_name(self) -> str:
        return self.name_edit.text().strip()


class SavesPage(QWidget):
    """展示当前 Profile 的存档绑定与 options 快照。"""

    save_order_applied = Signal(object)

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.setObjectName("SavesPage")
        self._state = context.state
        self._profile_id = self._state.active.profile_id
        self._revision = self._state.revision
        self._scan: SaveScanResult | None = None
        self._scan_profile: str | None = None
        self._scan_revision: int | None = None
        self._snapshots: tuple[OptionsSnapshot, ...] = ()
        self._last_snapshot_preview: SnapshotPreview | None = None
        self._loading_keys: set[str] = set()
        self._pending_save_path: Path | None = None

        self.title = _named(QLabel(), "PageTitle")
        self.status = _named(QLabel(), "Muted")
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.refresh_button = _named(QPushButton(), "RefreshSavesButton")
        self.refresh_button.setProperty("primary", True)
        top = QHBoxLayout()
        top.addWidget(self.title)
        top.addStretch(1)
        top.addWidget(self.refresh_button)

        self.tabs = _named(QTabWidget(), "SavesTabs")
        self.tabs.addTab(self._build_saves_tab(), "")
        self.tabs.addTab(self._build_snapshots_tab(), "")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
        )
        layout.setSpacing(context.tokens.panel_spacing)
        layout.addLayout(top)
        layout.addWidget(self.progress)
        layout.addWidget(self.status)
        layout.addWidget(self.tabs, 1)

        self._connect()
        self.set_state(context.state)
        self.retranslate_ui()
        self._apply_theme()

    def _build_saves_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.save_table = _named(QTableWidget(0, 7), "SaveReportTable")
        self.save_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.save_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.save_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.save_table.setAlternatingRowColors(True)
        self.save_table.verticalHeader().setVisible(False)
        self.save_table.itemSelectionChanged.connect(self._save_selection_changed)
        save_header = self.save_table.horizontalHeader()
        save_header.setStretchLastSection(False)
        for column in (1, 3, 4, 5):
            save_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in (0, 2, 6):
            save_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)

        detail_split = QSplitter(Qt.Orientation.Vertical)
        detail_split.addWidget(self.save_table)
        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        self.warning_card = _named(QFrame(), "WarningCard")
        warning_layout = QVBoxLayout(self.warning_card)
        self.warning_label = _named(QLabel(), "WarningText")
        self.warning_label.setWordWrap(True)
        warning_layout.addWidget(self.warning_label)
        self.warning_card.hide()
        detail_layout.addWidget(self.warning_card)
        self.thumbnail = QLabel()
        self.thumbnail.setMaximumHeight(128)
        self.thumbnail.hide()
        self.save_evidence = QLabel()
        self.save_evidence.setTextFormat(Qt.TextFormat.PlainText)
        self.save_evidence.setWordWrap(True)
        self.save_evidence.hide()
        detail_layout.addWidget(self.thumbnail)
        detail_layout.addWidget(self.save_evidence)
        self.token_table = _named(QTableWidget(0, 5), "SaveTokenTable")
        self.token_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.token_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.token_table.setAlternatingRowColors(True)
        self.token_table.verticalHeader().setVisible(False)
        token_header = self.token_table.horizontalHeader()
        token_header.setStretchLastSection(False)
        for column in (2, 3):
            token_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in (0, 1, 4):
            token_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        detail_layout.addWidget(self.token_table, 1)
        actions = QHBoxLayout()
        self.apply_save_button = _named(QPushButton(), "ApplySaveOrderButton")
        self.apply_save_button.setProperty("primary", True)
        actions.addStretch(1)
        self.delete_save_button = QPushButton()
        self.delete_save_button.clicked.connect(self._delete_save)
        actions.addWidget(self.delete_save_button)
        actions.addWidget(self.apply_save_button)
        detail_layout.addLayout(actions)
        detail_split.addWidget(detail)
        detail_split.setSizes([330, 300])
        layout.addWidget(detail_split, 1)

        self.issue_label = _named(QLabel(), "Muted")
        self.issue_label.setWordWrap(True)
        layout.addWidget(self.issue_label)
        return page

    def _build_snapshots_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.snapshot_table = _named(QTableWidget(0, 5), "SnapshotTable")
        self.snapshot_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.snapshot_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.snapshot_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.snapshot_table.setAlternatingRowColors(True)
        self.snapshot_table.verticalHeader().setVisible(False)
        self.snapshot_table.itemSelectionChanged.connect(self._preview_selected_snapshot)
        snapshot_header = self.snapshot_table.horizontalHeader()
        snapshot_header.setStretchLastSection(False)
        snapshot_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        snapshot_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        for column in (1, 2, 4):
            snapshot_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        splitter.addWidget(self.snapshot_table)
        preview = QWidget()
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        self.snapshot_preview_title = _named(QLabel(), "SectionTitle")
        self.snapshot_preview = _named(QTreeWidget(), "SnapshotPreviewTree")
        self.snapshot_preview.setRootIsDecorated(False)
        self.snapshot_preview.setColumnCount(3)
        self.snapshot_preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        snapshot_header = self.snapshot_preview.header()
        snapshot_header.setStretchLastSection(False)
        snapshot_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        for column in (1, 2):
            snapshot_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.snapshot_preview_hint = _named(QLabel(), "Muted")
        self.snapshot_preview_hint.setWordWrap(True)
        preview_layout.addWidget(self.snapshot_preview_title)
        preview_layout.addWidget(self.snapshot_preview_hint)
        preview_layout.addWidget(self.snapshot_preview, 1)
        self.restore_button = _named(QPushButton(), "RestoreSnapshotButton")
        preview_actions = QHBoxLayout()
        preview_actions.addStretch(1)
        self.export_button = _named(QPushButton(), "ExportSnapshotButton")
        preview_actions.addWidget(self.export_button)
        preview_actions.addWidget(self.restore_button)
        preview_layout.addLayout(preview_actions)
        splitter.addWidget(preview)
        splitter.setSizes([280, 300])
        layout.addWidget(splitter, 1)
        return page

    def _connect(self) -> None:
        self.refresh_button.clicked.connect(self._reload)
        self.apply_save_button.clicked.connect(self._apply_selected_save)
        self.export_button.clicked.connect(self._export_selected_snapshot)
        self.restore_button.clicked.connect(self._restore_selected_snapshot)
        self.context.state_changed.connect(self.set_state)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._apply_theme)
        self.context.job_progress.connect(self._on_progress)

    def set_state(self, state: WorkbenchState) -> None:
        changed_profile = state.active.profile_id != self._profile_id
        changed_revision = state.revision != self._revision
        self._state = state
        self._profile_id = state.active.profile_id
        self._revision = state.revision
        if changed_profile:
            for key in (_JOB_SAVES, _JOB_SNAPSHOTS, _JOB_PREVIEW):
                self.context.cancel_job(key)
            self._scan = None
            self._snapshots = ()
            self.save_table.blockSignals(True)
            self.save_table.setRowCount(0)
            self.save_table.blockSignals(False)
            self._clear_save_details()
            self.snapshot_table.setRowCount(0)
            self.snapshot_preview.clear()
            self._last_snapshot_preview = None
            self.issue_label.clear()
            self.status.clear()
        elif changed_revision and self._scan is not None and self._scan_revision != state.revision:
            self._scan = None
            self.save_table.blockSignals(True)
            self.save_table.setRowCount(0)
            self.save_table.blockSignals(False)
            self._clear_save_details()
            self.snapshot_preview.clear()
            self._last_snapshot_preview = None
            self.issue_label.clear()
            self.status.setText(self.context.tr("ui.c.saves.stale"))
        self._update_controls()

    def on_activated(self) -> None:
        if self._profile_id is None:
            return
        if self._scan is None and _JOB_SAVES not in self._loading_keys:
            self._start_save_scan()
        if not self._snapshots and _JOB_SNAPSHOTS not in self._loading_keys:
            self._start_snapshot_list()

    def handle_navigation(self, payload: object | None) -> None:
        pending: Path | None = None
        if isinstance(payload, SaveModReport):
            pending = payload.save_path
        elif isinstance(payload, Path):
            pending = payload
        if pending is None or self._select_save_path(pending):
            self._pending_save_path = None
        else:
            self.save_table.blockSignals(True)
            try:
                self.save_table.clearSelection()
                self.save_table.setCurrentCell(-1, -1)
            finally:
                self.save_table.blockSignals(False)
            self._clear_save_details()
            self._pending_save_path = pending
        self.tabs.setCurrentIndex(0)

    def _delete_save(self) -> None:
        report = self.selected_report()
        if report is not None:
            cleanup(self, self.context, self._start_save_scan, report.save_path)

    def _reload(self) -> None:
        self._start_save_scan()
        self._start_snapshot_list()

    def _start_save_scan(self) -> None:
        if self._profile_id is None:
            return
        facade = self.context.facade
        profile_id = self._profile_id
        revision = self._revision
        self._scan = None
        self._scan_profile = None
        self._scan_revision = None
        self.save_table.blockSignals(True)
        self.save_table.setRowCount(0)
        self.save_table.blockSignals(False)
        self._clear_save_details()
        self.issue_label.clear()
        self.status.setText(self.context.tr("ui.c.saves.scanning"))
        self._set_job_loading(_JOB_SAVES, True)

        def work(job: Any) -> object:
            return facade.scan_saves(
                profile_id=profile_id,
                expected_revision=revision,
            )

        def success(result: object) -> None:
            if (
                isinstance(result, SaveScanResult)
                and self._profile_id == profile_id
                and self.context.state.revision == revision
            ):
                self._scan = result
                self._scan_profile = profile_id
                self._scan_revision = revision
                self._render_saves(result)
                if self._pending_save_path is None:
                    self.status.setText(
                        self.context.tr(
                            "ui.c.saves.scan_complete",
                            count=len(result.reports),
                            issues=len(result.issues),
                        )
                    )
            elif self._profile_id == profile_id:
                self.status.setText(self.context.tr("ui.c.saves.stale"))

        def failure(message: str) -> None:
            if self._profile_id == profile_id and self._revision == revision:
                self.status.setText(message)

        submitted = self.context.run_job(
            _JOB_SAVES,
            work,
            on_success=success,
            on_error=failure,
            on_finished=lambda status: self._on_finished(_JOB_SAVES, status),
        )
        if not submitted:
            self._set_job_loading(_JOB_SAVES, False)
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def _start_snapshot_list(self) -> None:
        if self._profile_id is None:
            return
        facade = self.context.facade
        profile_id = self._profile_id
        self._set_job_loading(_JOB_SNAPSHOTS, True)

        def work(job: Any) -> object:
            return facade.list_snapshots(profile_id)

        def success(result: object) -> None:
            if not isinstance(result, tuple) or self._profile_id != profile_id:
                return
            self._snapshots = tuple(
                sorted(
                    (item for item in result if isinstance(item, OptionsSnapshot)),
                    key=lambda item: (item.created_at, item.snapshot_id),
                    reverse=True,
                )
            )
            self._render_snapshots()

        def failure(message: str) -> None:
            if self._profile_id == profile_id:
                self.status.setText(message)

        submitted = self.context.run_job(
            _JOB_SNAPSHOTS,
            work,
            on_success=success,
            on_error=failure,
            on_finished=lambda status: self._on_finished(_JOB_SNAPSHOTS, status),
        )
        if not submitted:
            self._set_job_loading(_JOB_SNAPSHOTS, False)
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def _render_saves(self, result: SaveScanResult) -> None:
        selected = self.selected_report()
        self.save_table.blockSignals(True)
        self.save_table.setRowCount(0)
        self.save_table.blockSignals(False)
        tokens = self.context.tokens
        for report in result.reports:
            row = self.save_table.rowCount()
            self.save_table.insertRow(row)
            status_color = {
                "ready": tokens.status_ok,
                "order_diff": tokens.status_high,
                "inactive": tokens.accent_primary,
                "missing_or_mismatch": tokens.status_critical,
            }[report.overall_status]
            status_text = self.context.tr(f"ui.c.saves.status.{report.overall_status}")
            status_item = QTableWidgetItem(status_text)
            icon_name, icon_role = _STATUS_ICON_SPECS[report.overall_status]
            icon_fn = getattr(self.context, "icon", None)
            if callable(icon_fn):
                status_item.setIcon(icon_fn(icon_name, color_role=icon_role))
            values = (
                QTableWidgetItem(report.save_name),
                QTableWidgetItem(self.context.tr(f"ui.c.saves.kind.{report.save_kind}")),
                QTableWidgetItem(f"{report.army} vs {report.enemy_army} · {report.region}"),
                QTableWidgetItem(report.game_version or self.context.tr("ui.c.common.unknown")),
                QTableWidgetItem(self._format_timestamp(report.timestamp)),
                QTableWidgetItem(str(len(report.required_tokens))),
                status_item,
            )
            values[0].setData(Qt.ItemDataRole.UserRole, report)
            values[-1].setForeground(QColor(status_color))
            values[5].setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            for column, item in enumerate(values):
                item.setToolTip(item.text())
                self.save_table.setItem(row, column, item)
        self.issue_label.setText(
            "; ".join(
                self._issue_text(item.code, item.save_path, item.message) for item in result.issues
            )
        )
        self.issue_label.setVisible(bool(result.issues))
        if selected is not None:
            self._select_save_path(selected.save_path)
        elif self._pending_save_path is not None:
            pending = self._pending_save_path
            if self._select_save_path(pending):
                self._pending_save_path = None
            else:
                self.status.setText(
                    self.context.tr(
                        "ui.c.saves.navigation_missing",
                        file=pending.name,
                    )
                )
        self._update_controls()

    def _issue_text(self, code: str, path: Path, message: str) -> str:
        key = f"ui.c.saves.issue_code.{code}"
        if self.context.translator.has_key(key):
            return self.context.tr(key, file=path.name)
        return self.context.tr(
            "ui.c.saves.issue_line",
            file=path.name,
            message=message,
        )

    def _render_snapshots(self) -> None:
        selected_id = self.selected_snapshot_id()
        self.snapshot_table.blockSignals(True)
        try:
            self.snapshot_table.setRowCount(0)
            for snapshot in self._snapshots:
                row = self.snapshot_table.rowCount()
                self.snapshot_table.insertRow(row)
                values = (
                    snapshot.created_at,
                    self._snapshot_reason(snapshot.reason),
                    snapshot.notes or self.context.tr("ui.c.common.none"),
                    str(snapshot.mod_count),
                    snapshot.snapshot_id,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, snapshot)
                    elif column == 3:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                        )
                    self.snapshot_table.setItem(row, column, item)
            if selected_id is not None:
                for row in range(self.snapshot_table.rowCount()):
                    item = self.snapshot_table.item(row, 0)
                    data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
                    if isinstance(data, OptionsSnapshot) and data.snapshot_id == selected_id:
                        self.snapshot_table.selectRow(row)
                        break
        finally:
            self.snapshot_table.blockSignals(False)
        self._update_controls()

    def _save_selection_changed(self) -> None:
        self._pending_save_path = None
        report = self.selected_report()
        self._render_save_details(report)
        self._update_controls()

    def _show_evidence(self, report: SaveModReport | None) -> None:
        self.thumbnail.clear()
        self.thumbnail.hide()
        self.save_evidence.hide()
        if report is None:
            return
        data = screenshot(report.save_path)
        if data:
            buffer = QBuffer()
            buffer.setData(data)
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buffer, b"jpeg")
            size = reader.size()
            if size.isValid() and 0 < size.width() * size.height() <= 16_777_216:
                reader.setScaledSize(
                    size.scaled(QSize(228, 128), Qt.AspectRatioMode.KeepAspectRatio)
                )
                image = reader.read()
                if not image.isNull():
                    self.thumbnail.setPixmap(QPixmap.fromImage(image))
                    self.thumbnail.show()
        rows = []
        dlc = dict(self._state.catalogue.dlc)
        for token in report.required_tokens:
            name = token.split(":")[0].casefold()
            app = DLC_BY_PACK.get(name) or DLC_BY_PACK.get(name + ".pak") or name
            if dlc.get(app) is False:
                rows.append(self.context.tr("ui.c.saves.missing_dlc", item=app))
            for item in self._state.catalogue.workshop_items:
                if (
                    name == "mod_" + item.workshop_id
                    and report.timestamp > 0
                    and item.time_updated > report.timestamp
                ):
                    rows.append(
                        self.context.tr(
                            "ui.c.saves.newer_mod",
                            item=item.workshop_id,
                            seconds=item.time_updated - report.timestamp,
                        )
                    )
        self.save_evidence.setText("\n".join(rows))
        self.save_evidence.setVisible(bool(rows))

    def _clear_save_details(self) -> None:
        self._show_evidence(None)
        self.token_table.setRowCount(0)
        self.warning_card.hide()

    def _render_save_details(self, report: SaveModReport | None) -> None:
        self._show_evidence(report)
        self.token_table.setRowCount(0)
        self.warning_card.hide()
        if report is None:
            return
        for status in report.item_statuses:
            row = self.token_table.rowCount()
            self.token_table.insertRow(row)
            values = (
                status.token,
                self._ref_label(status.resolved_ref),
                "" if status.expected_position is None else str(status.expected_position + 1),
                "" if status.current_position is None else str(status.current_position + 1),
                self.context.tr(f"ui.c.saves.status.{status.status}"),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if column in {2, 3}:
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.token_table.setItem(row, column, item)
        cross_source_tokens = self._find_cross_source_mismatches(report)
        if cross_source_tokens:
            base_warning = self.context.tr("ui.c.saves.local_workshop_warning")
            self.warning_label.setText(f"{base_warning}（{', '.join(cross_source_tokens)}）")
            self.warning_card.setVisible(True)
        else:
            self.warning_card.setVisible(False)

    def _find_cross_source_mismatches(self, report: SaveModReport) -> list[str]:
        """泛化检测所有缺失 token 是否在另一来源（本地↔工坊）存在对应 Mod。"""
        records = self._state.catalogue.records
        local_names = {
            self._normalize_mod_key(record.ref.mod_id): record
            for record in records
            if record.ref.source is ModSource.LOCAL
        }
        for record in records:
            if record.ref.source is ModSource.LOCAL:
                local_names.setdefault(self._normalize_mod_key(record.display_name), record)
        workshop_names = {
            self._normalize_mod_key(record.display_name): record
            for record in records
            if record.ref.source is ModSource.WORKSHOP
        }
        hits: list[str] = []
        for item in report.item_statuses:
            if item.status != "missing_or_mismatch":
                continue
            token_lower = item.token.casefold()
            raw_id = item.token.partition(":")[0]
            if token_lower.startswith("mod_") and raw_id[4:].isdigit():
                # 缺失工坊版，查本地是否有同名或匹配 Mod
                if self._normalize_mod_key(raw_id[4:]) in local_names or any(
                    rec.file_id == raw_id[4:]
                    for rec in records
                    if rec.ref.source is ModSource.LOCAL
                ):
                    hits.append(item.token)
            else:
                # 缺失本地版，查工坊库是否有同名、高相似 Mod 或历史别名
                norm = self._normalize_mod_key(raw_id)
                has_workshop_match = bool(
                    norm and any(norm in w_name or w_name in norm for w_name in workshop_names)
                )
                if has_workshop_match or item.token.casefold() == "super_menu:0":
                    hits.append(item.token)
        return hits

    @staticmethod
    def _normalize_mod_key(text: str) -> str:
        return "".join(ch for ch in text.casefold() if ch.isalnum())

    def _apply_selected_save(self) -> None:
        report = self.selected_report()
        if report is None:
            return
        facade = self.context.facade
        try:
            result = facade.apply_save_order(
                report,
                expected_revision=self._state.revision,
            )
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()
        self.save_order_applied.emit(result)
        if result.missing_tokens:
            self._show_missing_dialog(result.missing_tokens)
            self.context.notice.emit(
                self.context.tr(
                    "ui.c.saves.missing_notice",
                    count=len(result.missing_tokens),
                )
            )
            return
        self._ask_after_save_order()

    def _ask_after_save_order(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle(self.context.tr("ui.c.saves.apply_title"))
        box.setText(self.context.tr("ui.c.saves.apply_prompt"))
        apply_button = box.addButton(
            self.context.tr("ui.c.saves.apply_options"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        running = bool(self._state.process_status and self._state.process_status.blocks_writes)
        apply_button.setEnabled(not running)
        save_button = box.addButton(
            self.context.tr("ui.c.saves.save_preset"),
            QMessageBox.ButtonRole.ActionRole,
        )
        later_button = box.addButton(
            self.context.tr("ui.c.saves.apply_later"),
            QMessageBox.ButtonRole.RejectRole,
        )
        box.exec()
        clicked = box.clickedButton()
        if clicked is apply_button:
            self._apply_options()
        elif clicked is save_button:
            self._save_order_as_preset()
        elif clicked is later_button:
            self.context.notice.emit(self.context.tr("ui.c.saves.draft_only"))

    def _apply_options(self) -> None:
        if self._state.process_status is not None and self._state.process_status.blocks_writes:
            self.context.error.emit(self.context.tr("ui.c.saves.apply_locked"))
            return
        facade = self.context.facade
        revision = self.context.state.revision

        def work(_job: Any) -> object:
            return facade.apply_active(expected_revision=revision)

        submitted = self.context.run_job(
            _JOB_APPLY,
            work,
            on_success=lambda _result: self.context.notice.emit(
                self.context.tr("ui.c.saves.options_applied")
            ),
            on_error=self.status.setText,
            mutating=True,
        )
        if not submitted:
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def _save_order_as_preset(self) -> None:
        dialog = _PresetNameDialog(self.context, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        name = dialog.preset_name()
        dialog.deleteLater()
        if not accepted:
            return
        if not name:
            self.context.error.emit(self.context.tr("ui.c.saves.preset_name_required"))
            return
        facade = self.context.facade
        revision = self.context.state.revision

        def work(_job: Any) -> object:
            return facade.save_current_preset(
                name,
                expected_revision=revision,
            )

        submitted = self.context.run_job(
            _JOB_PRESET,
            work,
            on_success=lambda _result: self.context.notice.emit(
                self.context.tr("ui.c.saves.preset_saved", name=name)
            ),
            on_error=self.status.setText,
            mutating=True,
        )
        if not submitted:
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def _show_missing_dialog(self, missing: tuple[str, ...]) -> None:
        from goh_mm.ui.dialogs.missing_mods_dialog import MissingModsDialog

        dialog = MissingModsDialog(self.context, missing, self)
        dialog.exec()
        dialog.deleteLater()

    def _preview_selected_snapshot(self) -> None:
        snapshot = self.selected_snapshot()
        if snapshot is None or self._profile_id is None:
            self.snapshot_preview.clear()
            self._last_snapshot_preview = None
            self._update_controls()
            return
        facade = self.context.facade
        profile_id = self._profile_id
        snapshot_id = snapshot.snapshot_id
        self.snapshot_preview.clear()
        self._last_snapshot_preview = None

        def work(job: Any) -> SnapshotPreview:
            job.raise_if_cancelled()
            return facade.preview_snapshot(
                snapshot.snapshot_id,
                profile_id=profile_id,
            )

        def success(result: object) -> None:
            if (
                not isinstance(result, SnapshotPreview)
                or self._profile_id != profile_id
                or self.selected_snapshot_id() != snapshot_id
            ):
                return
            self._render_snapshot_preview(result)

        def failure(message: str) -> None:
            if self._profile_id == profile_id and self.selected_snapshot_id() == snapshot_id:
                self.status.setText(message)

        self._set_job_loading(_JOB_PREVIEW, True)
        submitted = self.context.run_job(
            _JOB_PREVIEW,
            work,
            on_success=success,
            on_error=failure,
            on_finished=lambda status: self._on_finished(_JOB_PREVIEW, status),
        )
        if not submitted:
            self._set_job_loading(_JOB_PREVIEW, False)
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def _render_snapshot_preview(self, result: SnapshotPreview) -> None:
        self._last_snapshot_preview = result
        self.snapshot_preview.clear()
        snapshot_tokens = tuple(result.snapshot_tokens)
        current_tokens = tuple(result.current_tokens)
        added = set(result.added_tokens)
        removed = set(result.removed_tokens)
        snapshot_set = set(snapshot_tokens)
        current_set = set(current_tokens)
        tokens = self.context.tokens
        for index in range(max(len(snapshot_tokens), len(current_tokens))):
            snapshot_token = snapshot_tokens[index] if index < len(snapshot_tokens) else ""
            current_token = current_tokens[index] if index < len(current_tokens) else ""
            item = QTreeWidgetItem(
                [
                    f"{index + 1:02d}",
                    snapshot_token or self.context.tr("ui.c.common.none"),
                    current_token or self.context.tr("ui.c.common.none"),
                ]
            )
            item.setTextAlignment(
                0,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            if snapshot_token:
                item.setToolTip(1, snapshot_token)
            if current_token:
                item.setToolTip(2, current_token)
            if snapshot_token in removed:
                item.setForeground(1, QBrush(QColor(tokens.status_critical)))
            if current_token in added:
                item.setForeground(2, QBrush(QColor(tokens.status_ok)))
            order_differs_at_position = (
                result.order_changed
                and snapshot_token != current_token
                and current_token in snapshot_set
                and snapshot_token in current_set
            )
            if order_differs_at_position:
                item.setForeground(1, QBrush(QColor(tokens.status_high)))
                item.setForeground(2, QBrush(QColor(tokens.status_high)))
            self.snapshot_preview.addTopLevelItem(item)
        summary = self.context.tr("ui.c.saves.snapshot_direction")
        if not added and not removed and not result.order_changed:
            summary += " " + self.context.tr("ui.c.saves.snapshot_identical")
        elif result.order_changed:
            summary += " " + self.context.tr("ui.c.saves.snapshot_order_changed")
        self.snapshot_preview_hint.setText(summary)

    def _export_selected_snapshot(self) -> None:
        snapshot = self.selected_snapshot()
        if snapshot is None or not self.export_button.isEnabled():
            return
        profile_id = self._profile_id
        facade = self.context.facade
        if not self.context.run_job(
            "ui.c.saves.export",
            lambda _job: facade.export_snapshot(snapshot.snapshot_id, profile_id=profile_id),
            on_success=lambda path: self.status.setText(
                self.context.tr("ui.c.saves.exported", path=str(path))
            ),
            on_error=self.status.setText,
            mutating=True,
        ):
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def _restore_selected_snapshot(self) -> None:
        snapshot = self.selected_snapshot()
        if snapshot is None:
            return
        if self._state.process_status is not None and self._state.process_status.blocks_writes:
            self.context.error.emit(self.context.tr("ui.c.saves.restore_locked"))
            return
        box = QMessageBox(self)
        box.setWindowTitle(self.context.tr("ui.c.saves.restore_title"))
        box.setText(self.context.tr("ui.c.saves.restore_confirm", snapshot=snapshot.snapshot_id))
        restore = box.addButton(
            self.context.tr("ui.c.common.restore"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        box.addButton(
            self.context.tr("ui.c.common.cancel"),
            QMessageBox.ButtonRole.RejectRole,
        )
        box.exec()
        if box.clickedButton() is not restore:
            return
        facade = self.context.facade
        profile_id = self._profile_id
        revision = self._state.revision

        def work(_job: Any) -> object:
            return facade.restore_snapshot(
                snapshot.snapshot_id,
                profile_id=profile_id,
                expected_revision=revision,
            )

        def success(result: object) -> None:
            if isinstance(result, OptionsRestoreResult):
                self.context.notice.emit(
                    self.context.tr(
                        "ui.c.saves.restore_success",
                        path=str(result.restored_from),
                    )
                )
            self._reload()

        submitted = self.context.run_job(
            _JOB_RESTORE,
            work,
            on_success=success,
            on_error=self.status.setText,
            on_finished=lambda status: self._on_finished(_JOB_RESTORE, status),
            mutating=True,
        )
        if not submitted:
            self._set_job_loading(_JOB_RESTORE, False)
            self.status.setText(self.context.tr("ui.c.saves.task_unavailable"))

    def selected_report(self) -> SaveModReport | None:
        row = self.save_table.currentRow()
        if row < 0:
            return None
        item = self.save_table.item(row, 0)
        value = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return value if isinstance(value, SaveModReport) else None

    def selected_snapshot(self) -> OptionsSnapshot | None:
        row = self.snapshot_table.currentRow()
        if row < 0:
            return None
        item = self.snapshot_table.item(row, 0)
        value = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return value if isinstance(value, OptionsSnapshot) else None

    def selected_snapshot_id(self) -> str | None:
        snapshot = self.selected_snapshot()
        return snapshot.snapshot_id if snapshot is not None else None

    def _select_save_path(self, path: Path) -> bool:
        for row in range(self.save_table.rowCount()):
            item = self.save_table.item(row, 0)
            report = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
            if isinstance(report, SaveModReport) and report.save_path == path:
                self.save_table.selectRow(row)
                return True
        return False

    def _ref_label(self, ref: object) -> str:
        if ref is None:
            return self.context.tr("ui.c.common.unknown")
        record = next(
            (item for item in self._state.catalogue.records if item.ref == ref),
            None,
        )
        return record.display_name if record is not None else str(ref)

    def _format_timestamp(self, value: int) -> str:
        if value <= 0:
            return self.context.tr("ui.c.common.unknown")
        return datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    def _snapshot_reason(self, reason: str) -> str:
        """把已知快照触发原因本地化，未知数据保留原文。"""
        category = _SNAPSHOT_REASONS.get(reason)
        if category is None:
            return self.context.tr("ui.c.saves.snapshot_reason", reason=reason)
        return self.context.tr(f"ui.c.saves.snapshot_reason.{category}")

    def _set_job_loading(self, key: str, loading: bool) -> None:
        if loading:
            self._loading_keys.add(key)
        else:
            self._loading_keys.discard(key)
        visible = bool(self._loading_keys)
        self.progress.setVisible(visible)
        self.progress.setRange(0, 0 if visible else 1)
        self._update_controls()

    def _on_progress(self, key: str, current: int, total: int) -> None:
        if key not in {_JOB_SAVES, _JOB_SNAPSHOTS, _JOB_PREVIEW, _JOB_RESTORE}:
            return
        self.progress.show()
        if total <= 0:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, total)
            self.progress.setValue(current)

    def _on_finished(self, key: str, _status: str) -> None:
        if key in {_JOB_SAVES, _JOB_SNAPSHOTS, _JOB_PREVIEW, _JOB_RESTORE}:
            self._set_job_loading(key, False)

    def _update_controls(self) -> None:
        running = bool(self._state.process_status and self._state.process_status.blocks_writes)
        report_ready = self.selected_report() is not None
        snapshot_ready = self.selected_snapshot() is not None
        self.refresh_button.setEnabled(self._profile_id is not None and not self._loading_keys)
        self.delete_save_button.setEnabled(report_ready and not running and not self._loading_keys)
        self.apply_save_button.setEnabled(report_ready)
        self.export_button.setEnabled(snapshot_ready and not running and not self._loading_keys)
        self.restore_button.setEnabled(snapshot_ready and not running and not self._loading_keys)

    def retranslate_ui(self) -> None:
        self.title.setText(self.context.tr("ui.c.saves.title"))
        self.refresh_button.setText(self.context.tr("ui.c.saves.refresh"))
        self.tabs.setTabText(0, self.context.tr("ui.c.saves.tab_saves"))
        self.tabs.setTabText(1, self.context.tr("ui.c.saves.tab_snapshots"))
        self.save_table.setHorizontalHeaderLabels(
            [
                self.context.tr("ui.c.saves.column_name"),
                self.context.tr("ui.c.saves.column_kind"),
                self.context.tr("ui.c.saves.column_army_region"),
                self.context.tr("ui.c.saves.column_version"),
                self.context.tr("ui.c.saves.column_saved_at"),
                self.context.tr("ui.c.saves.column_bound_mods"),
                self.context.tr("ui.c.saves.column_status"),
            ]
        )
        self.token_table.setHorizontalHeaderLabels(
            [
                self.context.tr("ui.c.saves.column_token"),
                self.context.tr("ui.c.saves.column_resolved"),
                self.context.tr("ui.c.saves.column_expected"),
                self.context.tr("ui.c.saves.column_current"),
                self.context.tr("ui.c.saves.column_status"),
            ]
        )
        self.snapshot_table.setHorizontalHeaderLabels(
            [
                self.context.tr("ui.c.saves.column_created"),
                self.context.tr("ui.c.saves.column_reason"),
                self.context.tr("ui.c.saves.column_snapshot_notes"),
                self.context.tr("ui.c.saves.column_snapshot_mods"),
                self.context.tr("ui.c.saves.column_snapshot_id"),
            ]
        )
        self.warning_label.setText(self.context.tr("ui.c.saves.local_workshop_warning"))
        self.delete_save_button.setText(self.context.tr("ui.c.saves.delete"))
        self.apply_save_button.setText(self.context.tr("ui.c.saves.apply_order"))
        self.snapshot_preview_title.setText(self.context.tr("ui.c.saves.snapshot_preview"))
        self.snapshot_preview_hint.setText(self.context.tr("ui.c.saves.snapshot_direction"))
        self.snapshot_preview.setHeaderLabels(
            [
                self.context.tr("ui.c.saves.snapshot_column_position"),
                self.context.tr("ui.c.saves.snapshot_column_snapshot"),
                self.context.tr("ui.c.saves.snapshot_column_current"),
            ]
        )
        if self._last_snapshot_preview is not None:
            self._render_snapshot_preview(self._last_snapshot_preview)
        self.export_button.setText(self.context.tr("ui.c.saves.export"))
        self.restore_button.setText(self.context.tr("ui.c.saves.restore"))
        if self._scan is not None:
            self._render_saves(self._scan)
        if self._snapshots:
            self._render_snapshots()
        self._render_save_details(self.selected_report())
        if self._scan is not None and not self._loading_keys:
            self.status.setText(
                self.context.tr(
                    "ui.c.saves.scan_complete",
                    count=len(self._scan.reports),
                    issues=len(self._scan.issues),
                )
            )
        elif _JOB_SAVES in self._loading_keys:
            self.status.setText(self.context.tr("ui.c.saves.scanning"))

    def _apply_theme(self) -> None:
        tokens = self.context.tokens
        if self._scan is not None:
            self._render_saves(self._scan)
        if self._last_snapshot_preview is not None:
            self._render_snapshot_preview(self._last_snapshot_preview)
        self.warning_card.setStyleSheet(
            f"QFrame#WarningCard {{border: 1px solid {tokens.status_critical};border-radius: 6px;}}"
        )
        self.warning_label.setStyleSheet(f"color: {tokens.status_critical}; font-weight: 600;")
        self.issue_label.setStyleSheet(f"color: {tokens.status_high};")
        self.token_table.setStyleSheet(
            f"font-family: {tokens.mono_font_stack}; font-size: {tokens.mono_px:g}px;"
        )


__all__ = ["SavesPage"]
