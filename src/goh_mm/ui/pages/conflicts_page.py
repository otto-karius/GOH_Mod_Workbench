"""冲突与 VFS 审计页面。"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import WorkbenchState
from goh_mm.core.models import ConflictSeverity, ModRef, VfsConflict
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.diff_dialog import DiffDialog

_JOB_ANALYZE = "ui.c.conflicts.analyze"


def _named[T: QWidget](widget: T, object_name: str) -> T:
    """设置控件 objectName 并返回同一对象。"""
    widget.setObjectName(object_name)
    return widget


class _SummaryCard(QFrame):
    """可点击筛选的冲突四级指标卡。"""

    clicked = Signal(object)

    def __init__(self, severity: ConflictSeverity, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MetricCard")
        self.setProperty("active", False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.severity_enum = severity
        self.severity = severity.value
        self.title = _named(QLabel(), "Secondary")
        self.value = _named(QLabel("—"), "PageTitle")
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(4)
        layout.addWidget(self.title)
        layout.addWidget(self.value)

    def set_count(self, count: int | None) -> None:
        self.value.setText("—" if count is None else str(count))

    def set_active(self, active: bool) -> None:
        if bool(self.property("active")) == active:
            return
        self.setProperty("active", active)
        style = self.style()
        style.unpolish(self)
        style.polish(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.severity_enum)
            event.accept()
            return
        super().mousePressEvent(event)


class ConflictsPage(QWidget):
    """展示四级摘要、文件覆盖链与模组矩阵，并触发三方 Diff。"""

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.setObjectName("ConflictsPage")
        self._state = context.state
        self._profile_id = self._state.active.profile_id
        self._revision = self._state.revision
        self._filter_ref: ModRef | None = None
        self.last_diff_dialog: DiffDialog | None = None
        self._loading = False

        self.title = _named(QLabel(), "PageTitle")
        self.status = _named(QLabel(), "Muted")
        self.status.setWordWrap(True)
        self.analyze_button = _named(QPushButton(), "AnalyzeConflictsButton")
        self.analyze_button.setProperty("primary", True)
        self.progress = _named(QProgressBar(), "ConflictsProgress")
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.baseline = _named(QLabel(), "Secondary")

        header = QHBoxLayout()
        header.addWidget(self.title)
        header.addStretch(1)
        header.addWidget(self.baseline)
        header.addWidget(self.analyze_button)

        self.cards = {
            ConflictSeverity.CRITICAL: _SummaryCard(ConflictSeverity.CRITICAL),
            ConflictSeverity.HIGH: _SummaryCard(ConflictSeverity.HIGH),
            ConflictSeverity.MEDIUM: _SummaryCard(ConflictSeverity.MEDIUM),
            ConflictSeverity.LOW: _SummaryCard(ConflictSeverity.LOW),
        }
        card_row = QHBoxLayout()
        card_row.setSpacing(10)
        for card in self.cards.values():
            card.clicked.connect(self._toggle_card_filter)
            card_row.addWidget(card, 1)

        self.severity_filter = _named(QComboBox(), "ConflictSeverityFilter")
        self.severity_filter.addItem("", None)
        for severity in (
            ConflictSeverity.CRITICAL,
            ConflictSeverity.HIGH,
            ConflictSeverity.MEDIUM,
            ConflictSeverity.LOW,
        ):
            self.severity_filter.addItem("", severity)

        self.tabs = _named(QTabWidget(), "ConflictViews")
        self.file_table = _named(QTableWidget(0, 5), "ConflictFileTable")
        self.file_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.file_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.file_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.file_table.setAlternatingRowColors(True)
        self.file_table.verticalHeader().setVisible(False)
        self.file_table.setSortingEnabled(False)
        file_header = self.file_table.horizontalHeader()
        file_header.setStretchLastSection(False)
        for column in (0, 2, 4):
            file_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in (1, 3):
            file_header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        file_pane = QWidget()
        file_layout = QVBoxLayout(file_pane)
        file_layout.setContentsMargins(0, 0, 0, 0)
        file_layout.addWidget(self.file_table, 1)
        file_actions = QHBoxLayout()
        self.compare_button = _named(QPushButton(), "ConflictCompareButton")
        self.reverse_loser_label = _named(QLabel(), "Secondary")
        self.reverse_loser_combo = _named(QComboBox(), "ConflictLoserCombo")
        self.reverse_button = _named(QPushButton(), "ConflictReverseButton")
        file_actions.addWidget(self.compare_button)
        file_actions.addWidget(self.reverse_loser_label)
        file_actions.addWidget(self.reverse_loser_combo)
        file_actions.addWidget(self.reverse_button)
        file_actions.addStretch(1)
        file_layout.addLayout(file_actions)
        self.tabs.addTab(file_pane, "")

        matrix = _named(QSplitter(Qt.Orientation.Horizontal), "ConflictMatrix")
        matrix_left = QWidget()
        matrix_left_layout = QVBoxLayout(matrix_left)
        matrix_left_layout.setContentsMargins(0, 0, 0, 0)
        matrix_left_layout.setSpacing(8)
        self.mod_combo = _named(QComboBox(), "ConflictModCombo")
        self.matrix_mod_list = _named(QListWidget(), "ConflictMatrixModList")
        matrix_left_layout.addWidget(self.mod_combo)
        matrix_left_layout.addWidget(self.matrix_mod_list, 1)
        matrix.addWidget(matrix_left)
        matrix_right = QWidget()
        matrix_right_layout = QVBoxLayout(matrix_right)
        matrix_right_layout.setContentsMargins(0, 0, 0, 0)
        matrix_right_layout.setSpacing(6)
        self.covers_title = _named(QLabel(), "SectionTitle")
        self.covered_by_title = _named(QLabel(), "SectionTitle")
        self.covers_list = _named(QListWidget(), "ConflictCoversList")
        self.covered_by_list = _named(QListWidget(), "ConflictCoveredByList")
        self.covers_list.itemDoubleClicked.connect(
            lambda item: self._open_matrix_item_diff(item, is_cover=True)
        )
        self.covered_by_list.itemDoubleClicked.connect(
            lambda item: self._open_matrix_item_diff(item, is_cover=False)
        )
        matrix_right_layout.addWidget(self.covers_title)
        matrix_right_layout.addWidget(self.covers_list, 1)
        matrix_right_layout.addWidget(self.covered_by_title)
        matrix_right_layout.addWidget(self.covered_by_list, 1)
        matrix.addWidget(matrix_right)
        matrix.setSizes([280, 700])
        self.tabs.addTab(matrix, "")

        filter_row = QHBoxLayout()
        self.filter_label = _named(QLabel(), "Secondary")
        filter_row.addWidget(self.filter_label)
        filter_row.addWidget(self.severity_filter)
        self.clear_filter_button = _named(QPushButton(), "ClearConflictFilter")
        filter_row.addWidget(self.clear_filter_button)
        filter_row.addStretch(1)
        filter_row.addWidget(self.status, 2)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
        )
        layout.setSpacing(context.tokens.panel_spacing)
        layout.addLayout(header)
        layout.addLayout(card_row)
        layout.addLayout(filter_row)
        layout.addWidget(self.progress)
        layout.addWidget(self.tabs, 1)

        self._connect()
        self.set_state(context.state)
        self.retranslate_ui()
        self._apply_theme()

    def _connect(self) -> None:
        self.analyze_button.clicked.connect(self._start_analysis)
        self.severity_filter.currentIndexChanged.connect(self._refresh_table)
        self.clear_filter_button.clicked.connect(self.clear_mod_filter)
        self.compare_button.clicked.connect(self._open_selected_diff)
        self.reverse_loser_combo.currentIndexChanged.connect(self._update_controls)
        self.reverse_button.clicked.connect(self._reverse_selected)
        self.file_table.itemSelectionChanged.connect(self._update_controls)
        self.file_table.cellDoubleClicked.connect(lambda _row, _column: self._open_selected_diff())
        self.mod_combo.currentIndexChanged.connect(self._sync_matrix_list_from_combo)
        self.matrix_mod_list.currentRowChanged.connect(self._sync_combo_from_matrix_list)
        self.context.state_changed.connect(self.set_state)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._apply_theme)
        self.context.job_progress.connect(self._on_progress)

    def set_state(self, state: WorkbenchState) -> None:
        new_profile = state.active.profile_id
        if self._profile_id is not None and new_profile != self._profile_id:
            self.context.cancel_job(_JOB_ANALYZE)
            self._filter_ref = None
        self._state = state
        self._profile_id = new_profile
        self._revision = state.revision
        self._refresh_summary()
        self._refresh_table()
        self._refresh_mod_combo()
        self._refresh_baseline()
        self._update_controls()

    def on_activated(self) -> None:
        conflicts = self._state.conflicts
        if self._profile_id is None or self._loading:
            return
        if conflicts.status == "not_analyzed" or conflicts.stale:
            self._start_analysis()

    def handle_navigation(self, payload: object | None) -> None:
        ref: ModRef | None = None
        if isinstance(payload, ModRef):
            ref = payload
        elif isinstance(payload, str):
            ref = next(
                (
                    record.ref
                    for record in self._state.catalogue.records
                    if payload.casefold()
                    in {record.ref.mod_id.casefold(), record.display_name.casefold()}
                ),
                None,
            )
        self._filter_ref = ref
        if ref is not None:
            self.tabs.setCurrentIndex(1)
            index = next(
                (
                    index
                    for index in range(self.mod_combo.count())
                    if self.mod_combo.itemData(index) == ref
                ),
                -1,
            )
            if index >= 0:
                self.mod_combo.setCurrentIndex(index)
        self._refresh_table()
        self.clear_filter_button.setVisible(ref is not None)

    def clear_mod_filter(self) -> None:
        self._filter_ref = None
        self._refresh_table()
        self._update_controls()

    def _selected_severity(self) -> ConflictSeverity | None:
        """兼容 Qt 将 StrEnum 数据还原为普通字符串的行为。"""
        selected = self.severity_filter.currentData()
        if isinstance(selected, ConflictSeverity):
            return selected
        if isinstance(selected, str):
            try:
                return ConflictSeverity(selected)
            except ValueError:
                return None
        return None

    def _capture_job(self) -> tuple[str | None, int]:
        return self._profile_id, self._revision

    def _start_analysis(self) -> None:
        if self._loading or self._profile_id is None:
            return
        facade = self.context.facade
        profile_id, revision = self._capture_job()
        self._set_loading(True)
        self.status.setText(self.context.tr("ui.c.conflicts.analyzing"))

        def work(job: Any) -> object:
            return facade.analyze_conflicts(
                profile_id=profile_id,
                expected_revision=revision,
                severity=None,
                progress=job.progress,
                cancel=job.cancelled,
            )

        def success(_result: object) -> None:
            self.context.sync_state()

        def failure(message: str) -> None:
            if self._profile_id == profile_id and self._revision == revision:
                self.status.setText(message)

        submitted = self.context.run_job(
            _JOB_ANALYZE,
            work,
            on_success=success,
            on_error=failure,
            on_finished=self._analysis_finished,
        )
        if not submitted:
            self._set_loading(False)
            self.status.setText(self.context.tr("ui.c.conflicts.analysis_unavailable"))

    def _analysis_finished(self, status: str) -> None:
        self._set_loading(False)
        if status == "stale":
            self.status.setText(self.context.tr("ui.c.conflicts.stale"))

    def _set_loading(self, loading: bool) -> None:
        self._loading = loading
        self.progress.setVisible(loading)
        self.progress.setRange(0, 0 if loading else 1)
        self.analyze_button.setEnabled(not loading)
        self._update_controls()

    def _on_progress(self, key: str, current: int, total: int) -> None:
        if key != _JOB_ANALYZE:
            return
        if total <= 0:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, total)
            self.progress.setValue(current)

    def _refresh_summary(self) -> None:
        conflict_state = self._state.conflicts
        summary = (
            conflict_state.summary
            if conflict_state.status == "ready" and not conflict_state.stale
            else None
        )
        self.cards[ConflictSeverity.CRITICAL].set_count(summary.critical if summary else None)
        self.cards[ConflictSeverity.HIGH].set_count(summary.high if summary else None)
        self.cards[ConflictSeverity.MEDIUM].set_count(summary.medium if summary else None)
        self.cards[ConflictSeverity.LOW].set_count(summary.low if summary else None)
        if conflict_state.stale:
            self.status.setText(self.context.tr("ui.c.conflicts.stale"))
        elif conflict_state.status == "not_analyzed":
            self.status.setText(self.context.tr("ui.c.conflicts.not_analyzed"))
        elif conflict_state.status == "failed":
            self.status.setText(conflict_state.error or self.context.tr("ui.c.conflicts.failed"))
        else:
            self.status.clear()

    def _refresh_baseline(self) -> None:
        vanilla = next((item for item in self._state.index.results if item.vanilla), None)
        if vanilla is None:
            if self._state.index.status == "failed":
                self.baseline.setText(
                    self.context.tr(
                        "ui.c.conflicts.baseline_failed",
                        error=self._state.index.error or self.context.tr("ui.c.common.unavailable"),
                    )
                )
            elif self._state.index.stale:
                self.baseline.setText(self.context.tr("ui.c.conflicts.baseline_stale"))
            else:
                self.baseline.setText(self.context.tr("ui.c.conflicts.baseline_missing"))
            return
        if self._state.index.stale:
            cache_key = "ui.c.conflicts.cache_stale"
        elif self._state.index.status == "failed":
            cache_key = "ui.c.conflicts.cache_failed"
        elif vanilla.removed or self._state.index.status == "partial":
            cache_key = "ui.c.conflicts.cache_partial"
        elif vanilla.changed:
            cache_key = "ui.c.conflicts.cache_rebuilt"
        else:
            cache_key = "ui.c.conflicts.cache_hit"
        self.baseline.setText(
            self.context.tr(
                "ui.c.conflicts.baseline_format",
                packages=vanilla.archive_count,
                entries=f"{vanilla.raw_entry_count:,}",
                cache=self.context.tr(cache_key),
            )
        )

    def _visible_conflicts(self) -> list[VfsConflict]:
        conflict_state = self._state.conflicts
        if conflict_state.status != "ready" or conflict_state.stale:
            return []
        severity = self._selected_severity()
        conflicts = list(conflict_state.conflicts)
        if severity is not None:
            conflicts = [item for item in conflicts if item.severity is severity]
        if self._filter_ref is not None:
            conflicts = [
                item
                for item in conflicts
                if item.winner == self._filter_ref or self._filter_ref in item.losers
            ]
        return conflicts

    def _toggle_card_filter(self, severity: ConflictSeverity) -> None:
        current = self._selected_severity()
        if current is severity:
            self.severity_filter.setCurrentIndex(0)
            return
        index = self.severity_filter.findData(severity)
        if index >= 0:
            self.severity_filter.setCurrentIndex(index)

    def _refresh_table(self, *_args: object) -> None:
        selected = self._selected_conflict()
        selected_path = selected.vfs_path if selected is not None else None
        active_severity = self._selected_severity()
        for severity, card in self.cards.items():
            card.set_active(active_severity is severity)
        conflicts = self._visible_conflicts()
        self.file_table.setRowCount(0)
        tokens = self.context.tokens
        for conflict in conflicts:
            row = self.file_table.rowCount()
            self.file_table.insertRow(row)
            severity_item = QTableWidgetItem(
                self.context.tr(f"ui.c.severity.{conflict.severity.value}")
            )
            severity_item.setForeground(
                QColor(
                    {
                        ConflictSeverity.CRITICAL: tokens.status_critical,
                        ConflictSeverity.HIGH: tokens.status_high,
                        ConflictSeverity.MEDIUM: tokens.status_medium,
                        ConflictSeverity.LOW: tokens.text_muted,
                    }[conflict.severity]
                )
            )
            severity_item.setData(Qt.ItemDataRole.UserRole, conflict)
            values = (
                severity_item,
                QTableWidgetItem(conflict.vfs_path),
                QTableWidgetItem(self._ref_label(conflict.winner)),
                QTableWidgetItem(", ".join(self._ref_label(ref) for ref in conflict.losers)),
                QTableWidgetItem(
                    self.context.tr(
                        "ui.c.common.yes" if conflict.overrides_vanilla else "ui.c.common.no"
                    )
                ),
            )
            for column, item in enumerate(values):
                item.setToolTip(self._conflict_reason(conflict) if column == 0 else item.text())
                self.file_table.setItem(row, column, item)
            if conflict.vfs_path == selected_path:
                self.file_table.selectRow(row)
        self._update_controls()

    def _refresh_mod_combo(self) -> None:
        current = self.mod_combo.currentData()
        selected = (
            current
            if isinstance(current, ModRef)
            else self._filter_ref
            if self._filter_ref is not None
            else None
        )
        conflict_counts: dict[ModRef, int] = {}
        for conflict in self._visible_conflicts():
            conflict_counts[conflict.winner] = conflict_counts.get(conflict.winner, 0) + 1
            for loser in conflict.losers:
                conflict_counts[loser] = conflict_counts.get(loser, 0) + 1

        self.mod_combo.blockSignals(True)
        self.matrix_mod_list.blockSignals(True)
        self.mod_combo.clear()
        self.matrix_mod_list.clear()
        for entry in self._state.active.draft_entries:
            if entry.ref is not None:
                label = self._ref_label(entry.ref)
                count = conflict_counts.get(entry.ref, 0)
                list_label = f"{label} ({count})" if count else label
                self.mod_combo.addItem(label, entry.ref)
                item = QListWidgetItem(list_label)
                item.setData(Qt.ItemDataRole.UserRole, entry.ref)
                self.matrix_mod_list.addItem(item)
        if selected is not None:
            index = next(
                (
                    index
                    for index in range(self.mod_combo.count())
                    if self.mod_combo.itemData(index) == selected
                ),
                -1,
            )
            self.mod_combo.setCurrentIndex(index)
            self.matrix_mod_list.setCurrentRow(index)
        elif self.mod_combo.count() > 0:
            self.mod_combo.setCurrentIndex(0)
            self.matrix_mod_list.setCurrentRow(0)
        self.mod_combo.blockSignals(False)
        self.matrix_mod_list.blockSignals(False)
        self._refresh_matrix()

    def _sync_matrix_list_from_combo(self, index: int) -> None:
        self.matrix_mod_list.blockSignals(True)
        self.matrix_mod_list.setCurrentRow(index)
        self.matrix_mod_list.blockSignals(False)
        self._refresh_matrix()

    def _sync_combo_from_matrix_list(self, row: int) -> None:
        if row >= 0:
            self.mod_combo.blockSignals(True)
            self.mod_combo.setCurrentIndex(row)
            self.mod_combo.blockSignals(False)
        self._refresh_matrix()

    def _refresh_matrix(self, *_args: object) -> None:
        ref = self.mod_combo.currentData()
        self.covers_list.clear()
        self.covered_by_list.clear()
        if not isinstance(ref, ModRef):
            return
        conflicts = self._visible_conflicts()
        covers: dict[ModRef, VfsConflict] = {}
        covered_by: dict[ModRef, VfsConflict] = {}
        for conflict in conflicts:
            if conflict.winner == ref:
                for loser in conflict.losers:
                    covers.setdefault(loser, conflict)
            if ref in conflict.losers:
                covered_by.setdefault(conflict.winner, conflict)
        for peer, conflict in sorted(covers.items(), key=lambda pair: self._ref_label(pair[0])):
            item = QListWidgetItem(self._ref_label(peer))
            item.setData(Qt.ItemDataRole.UserRole, conflict)
            self.covers_list.addItem(item)
        for peer, conflict in sorted(
            covered_by.items(),
            key=lambda pair: self._ref_label(pair[0]),
        ):
            item = QListWidgetItem(self._ref_label(peer))
            item.setData(Qt.ItemDataRole.UserRole, conflict)
            self.covered_by_list.addItem(item)

    def _open_matrix_item_diff(self, item: QListWidgetItem, *, is_cover: bool) -> None:
        del is_cover
        conflict = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(conflict, VfsConflict):
            return
        if self.last_diff_dialog is not None:
            self.last_diff_dialog.close()
            self.last_diff_dialog.deleteLater()
        self.last_diff_dialog = DiffDialog(self.context, conflict, self)
        self.last_diff_dialog.show()

    def _selected_conflict(self) -> VfsConflict | None:
        row = self.file_table.currentRow()
        if row < 0:
            return None
        item = self.file_table.item(row, 0)
        conflict = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return conflict if isinstance(conflict, VfsConflict) else None

    def _open_selected_diff(self) -> None:
        conflict = self._selected_conflict()
        if conflict is None:
            return
        if self.last_diff_dialog is not None:
            self.last_diff_dialog.close()
            self.last_diff_dialog.deleteLater()
        self.last_diff_dialog = DiffDialog(self.context, conflict, self)
        self.last_diff_dialog.show()

    def _reverse_selected(self) -> None:
        conflict = self._selected_conflict()
        if conflict is None or not conflict.losers:
            return
        selected_loser = self.reverse_loser_combo.currentData()
        loser = (
            selected_loser
            if isinstance(selected_loser, ModRef) and selected_loser in conflict.losers
            else conflict.losers[-1]
        )
        facade = self.context.facade
        revision = self._state.revision
        refs = list(self._state.active.all_draft_refs)
        if loser not in refs or conflict.winner not in refs:
            return
        refs.remove(loser)
        winner_index = refs.index(conflict.winner)
        refs.insert(winner_index + 1, loser)
        try:
            facade.reorder_draft(refs, expected_revision=revision)
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()
        self._start_analysis()

    def _ref_label(self, ref: ModRef) -> str:
        record = next(
            (item for item in self._state.catalogue.records if item.ref == ref),
            None,
        )
        return record.display_name if record is not None else str(ref)

    def _conflict_reason(self, conflict: VfsConflict) -> str:
        """按服务稳定 category 本地化冲突解释，未知类别保留原文。"""
        reason_key = f"ui.c.conflicts.reason.{conflict.category}"
        if not self.context.translator.has_key(reason_key):
            return conflict.reason
        return self.context.tr(
            "ui.c.conflicts.reason_format",
            reason=self.context.tr(reason_key),
            winner=self._ref_label(conflict.winner),
            losers=", ".join(self._ref_label(ref) for ref in conflict.losers),
        )

    def _update_controls(self) -> None:
        conflict = self._state.conflicts
        ready = conflict.status == "ready" and not conflict.stale and not self._loading
        selected_conflict = self._selected_conflict()
        selected = selected_conflict is not None
        self._sync_reverse_controls(selected_conflict)
        self.compare_button.setEnabled(selected)
        self.reverse_button.setEnabled(selected and ready)
        self.analyze_button.setEnabled(not self._loading and self._profile_id is not None)
        self.clear_filter_button.setVisible(self._filter_ref is not None)

    def _sync_reverse_controls(self, conflict: VfsConflict | None) -> None:
        """同步被覆盖项选择器和带名称的反转动作。"""
        selected_loser = self.reverse_loser_combo.currentData()
        self.reverse_loser_combo.blockSignals(True)
        self.reverse_loser_combo.clear()
        if conflict is not None:
            for loser in conflict.losers:
                self.reverse_loser_combo.addItem(self._ref_label(loser), loser)
            index = next(
                (
                    index
                    for index in range(self.reverse_loser_combo.count())
                    if self.reverse_loser_combo.itemData(index) == selected_loser
                ),
                self.reverse_loser_combo.count() - 1,
            )
            self.reverse_loser_combo.setCurrentIndex(index)
        self.reverse_loser_combo.blockSignals(False)
        visible = bool(conflict and conflict.losers)
        self.reverse_loser_label.setVisible(visible)
        self.reverse_loser_combo.setVisible(visible)
        if conflict is None or not conflict.losers:
            self.reverse_button.setText(self.context.tr("ui.c.conflicts.reverse"))
            return
        loser = self.reverse_loser_combo.currentData()
        loser_ref = loser if isinstance(loser, ModRef) else conflict.losers[-1]
        self.reverse_button.setText(
            self.context.tr(
                "ui.c.conflicts.reverse_action",
                loser=self._ref_label(loser_ref),
                winner=self._ref_label(conflict.winner),
            )
        )

    def retranslate_ui(self) -> None:
        self.title.setText(self.context.tr("ui.c.conflicts.title"))
        self.analyze_button.setText(self.context.tr("ui.c.conflicts.rebuild"))
        self.cards[ConflictSeverity.CRITICAL].title.setText(
            self.context.tr("ui.c.conflicts.summary_critical")
        )
        self.cards[ConflictSeverity.HIGH].title.setText(
            self.context.tr("ui.c.conflicts.summary_high")
        )
        self.cards[ConflictSeverity.MEDIUM].title.setText(
            self.context.tr("ui.c.conflicts.summary_medium")
        )
        self.cards[ConflictSeverity.LOW].title.setText(
            self.context.tr("ui.c.conflicts.summary_low")
        )
        self.filter_label.setText(self.context.tr("ui.c.conflicts.filter"))
        self.severity_filter.setItemText(0, self.context.tr("ui.c.conflicts.filter_all"))
        for index, severity in enumerate(
            (
                ConflictSeverity.CRITICAL,
                ConflictSeverity.HIGH,
                ConflictSeverity.MEDIUM,
                ConflictSeverity.LOW,
            ),
            start=1,
        ):
            self.severity_filter.setItemText(
                index, self.context.tr(f"ui.c.severity.{severity.value}")
            )
        self.clear_filter_button.setText(self.context.tr("ui.c.conflicts.clear_filter"))
        self.tabs.setTabText(0, self.context.tr("ui.c.conflicts.by_file"))
        self.tabs.setTabText(1, self.context.tr("ui.c.conflicts.by_mod"))
        self.file_table.setHorizontalHeaderLabels(
            [
                self.context.tr("ui.c.conflicts.column_severity"),
                self.context.tr("ui.c.conflicts.column_path"),
                self.context.tr("ui.c.conflicts.column_winner"),
                self.context.tr("ui.c.conflicts.column_losers"),
                self.context.tr("ui.c.conflicts.column_vanilla"),
            ]
        )
        self.compare_button.setText(self.context.tr("ui.c.conflicts.open_diff"))
        self.reverse_loser_label.setText(self.context.tr("ui.c.conflicts.loser_choice"))
        self.covers_title.setText(self.context.tr("ui.c.conflicts.covers"))
        self.covered_by_title.setText(self.context.tr("ui.c.conflicts.covered_by"))
        if self._loading:
            self.status.setText(self.context.tr("ui.c.conflicts.analyzing"))
        else:
            self._refresh_summary()
        self._refresh_baseline()
        self._refresh_table()
        self._refresh_matrix()

    def _apply_theme(self) -> None:
        tokens = self.context.tokens
        for severity, card in self.cards.items():
            color = {
                ConflictSeverity.CRITICAL: tokens.status_critical,
                ConflictSeverity.HIGH: tokens.status_high,
                ConflictSeverity.MEDIUM: tokens.status_medium,
                ConflictSeverity.LOW: tokens.text_muted,
            }[severity]
            card.value.setStyleSheet(
                f"font-family: {tokens.mono_font_stack}; font-size: 22px;"
                f" color: {color}; font-weight: 700;"
            )
        self.status.setStyleSheet(f"color: {tokens.text_muted};")
        self.baseline.setStyleSheet(f"color: {tokens.text_secondary};")
        self.file_table.setStyleSheet(
            f"font-family: {tokens.mono_font_stack}; font-size: {tokens.mono_px:g}px;"
        )
        self._refresh_table()


__all__ = ["ConflictsPage"]
