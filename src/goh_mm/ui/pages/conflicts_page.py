"""冲突与 VFS 审计页面。"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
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
from goh_mm.services.conflict_service import explain_conflict
from goh_mm.services.static_audit_service import (
    StaticAuditDepth,
    StaticAuditFinding,
    StaticAuditReport,
)
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.diff_dialog import DiffDialog
from goh_mm.ui.file_actions import tutorial

_JOB_ANALYZE = "ui.c.conflicts.analyze"
_JOB_STATIC_AUDIT = "ui.c.conflicts.static_audit"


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
        self._audit_running = False
        self._audit_generation = 0
        self._audit_report: StaticAuditReport | None = None
        self._delete_expanded = False

        self.title = _named(QLabel(), "PageTitle")
        self.status = _named(QLabel(), "Muted")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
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
        self.patch_button = QPushButton()
        self.patch_button.clicked.connect(self._open_patch)
        self.patch_help = QPushButton()
        self.patch_help.clicked.connect(lambda: tutorial(self, self.context, "patch"))
        header.addWidget(self.patch_help)
        header.addWidget(self.patch_button)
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
        file_layout.setSpacing(8)

        self.delete_banner = _named(QFrame(file_pane), "ConflictDeleteBanner")
        delete_banner_layout = QVBoxLayout(self.delete_banner)
        delete_banner_layout.setContentsMargins(10, 6, 10, 6)
        delete_banner_layout.setSpacing(6)
        self.delete_toggle_button = _named(QPushButton(self.delete_banner), "ConflictDeleteToggle")
        self.delete_toggle_button.setFlat(True)
        self.delete_toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.delete_toggle_button.clicked.connect(self._toggle_delete_panel)
        delete_banner_layout.addWidget(self.delete_toggle_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.delete_list = _named(QListWidget(self.delete_banner), "ConflictDeleteList")
        self.delete_list.setMaximumHeight(130)
        self.delete_list.hide()
        delete_banner_layout.addWidget(self.delete_list)
        self.delete_banner.hide()
        file_layout.addWidget(self.delete_banner)

        file_layout.addWidget(self.file_table, 1)

        self.insight_card = _named(QFrame(file_pane), "ConflictInsightCard")
        insight_layout = QVBoxLayout(self.insight_card)
        insight_layout.setContentsMargins(12, 8, 12, 8)
        insight_layout.setSpacing(4)
        self.insight_title_label = _named(QLabel(self.insight_card), "SectionTitle")
        self.insight_subsystem_label = _named(QLabel(self.insight_card), "Secondary")
        self.insight_subsystem_label.setWordWrap(True)
        self.insight_detail_label = _named(QLabel(self.insight_card), "ConflictInsightDetail")
        self.insight_detail_label.setWordWrap(True)
        self.insight_advice_label = _named(QLabel(self.insight_card), "Muted")
        self.insight_advice_label.setWordWrap(True)
        insight_layout.addWidget(self.insight_title_label)
        insight_layout.addWidget(self.insight_subsystem_label)
        insight_layout.addWidget(self.insight_detail_label)
        insight_layout.addWidget(self.insight_advice_label)
        file_layout.addWidget(self.insight_card)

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

        # ── Tab 3：Mod 静态检查 ───────────────────────────────────────────────
        audit_pane = _named(QWidget(), "StaticAuditTab")
        audit_layout = QVBoxLayout(audit_pane)
        audit_layout.setContentsMargins(0, 6, 0, 0)
        audit_layout.setSpacing(8)

        audit_toolbar = QHBoxLayout()
        audit_toolbar.setSpacing(8)
        self.audit_scope_label = _named(QLabel(audit_pane), "Secondary")
        self.audit_scope_combo = _named(QComboBox(audit_pane), "StaticAuditScopeCombo")
        self.audit_scope_combo.setMinimumWidth(200)
        self.audit_deep_check = _named(QCheckBox(audit_pane), "StaticAuditDeepCheck")
        self.audit_run_button = _named(QPushButton(audit_pane), "StaticAuditRunButton")
        self.audit_run_button.setProperty("primary", True)
        self.audit_cancel_button = _named(QPushButton(audit_pane), "StaticAuditCancelButton")
        self.audit_cancel_button.setEnabled(False)
        audit_toolbar.addWidget(self.audit_scope_label)
        audit_toolbar.addWidget(self.audit_scope_combo)
        audit_toolbar.addWidget(self.audit_deep_check)
        audit_toolbar.addWidget(self.audit_run_button)
        audit_toolbar.addWidget(self.audit_cancel_button)
        audit_toolbar.addStretch(1)
        audit_layout.addLayout(audit_toolbar)

        audit_filter_row = QHBoxLayout()
        audit_filter_row.setSpacing(8)
        self.audit_level_combo = _named(QComboBox(audit_pane), "StaticAuditLevelCombo")
        self.audit_level_combo.addItem("", None)
        self.audit_level_combo.addItem("", "critical")
        self.audit_level_combo.addItem("", "warning")
        self.audit_level_combo.addItem("", "info")
        self.audit_search_edit = _named(QLineEdit(audit_pane), "StaticAuditSearchEdit")
        self.audit_summary_label = _named(QLabel(audit_pane), "Muted")
        self.audit_summary_label.setWordWrap(True)
        audit_filter_row.addWidget(self.audit_level_combo)
        audit_filter_row.addWidget(self.audit_search_edit, 1)
        audit_filter_row.addWidget(self.audit_summary_label, 1)
        audit_layout.addLayout(audit_filter_row)

        self.audit_progress = _named(QProgressBar(audit_pane), "StaticAuditProgress")
        self.audit_progress.setTextVisible(False)
        self.audit_progress.hide()
        audit_layout.addWidget(self.audit_progress)

        audit_splitter = _named(
            QSplitter(Qt.Orientation.Vertical, audit_pane), "StaticAuditSplitter"
        )
        self.audit_table = _named(QTableWidget(0, 6), "StaticAuditTable")
        self.audit_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.audit_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.audit_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.audit_table.setAlternatingRowColors(True)
        self.audit_table.verticalHeader().setVisible(False)
        audit_header = self.audit_table.horizontalHeader()
        audit_header.setStretchLastSection(False)
        for col in (0, 1, 5):
            audit_header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        for col in (2, 3, 4):
            audit_header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        audit_splitter.addWidget(self.audit_table)

        self.audit_detail_card = _named(QFrame(audit_splitter), "StaticAuditDetailCard")
        audit_detail_layout = QVBoxLayout(self.audit_detail_card)
        audit_detail_layout.setContentsMargins(12, 8, 12, 8)
        audit_detail_layout.setSpacing(6)
        audit_detail_header = QHBoxLayout()
        self.audit_detail_title = _named(QLabel(self.audit_detail_card), "SectionTitle")
        self.audit_open_dir_button = _named(
            QPushButton(self.audit_detail_card), "StaticAuditOpenDirButton"
        )
        self.audit_open_dir_button.setEnabled(False)
        audit_detail_header.addWidget(self.audit_detail_title, 1)
        audit_detail_header.addWidget(self.audit_open_dir_button)
        audit_detail_layout.addLayout(audit_detail_header)
        self.audit_detail_text = _named(
            QPlainTextEdit(self.audit_detail_card), "StaticAuditDetailText"
        )
        self.audit_detail_text.setReadOnly(True)
        self.audit_detail_text.setMaximumHeight(110)
        audit_detail_layout.addWidget(self.audit_detail_text)
        audit_splitter.addWidget(self.audit_detail_card)
        audit_splitter.setSizes([380, 140])
        audit_layout.addWidget(audit_splitter, 1)
        self.tabs.addTab(audit_pane, "")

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
        self.audit_run_button.clicked.connect(self._start_static_audit)
        self.audit_cancel_button.clicked.connect(self._cancel_static_audit)
        self.audit_level_combo.currentIndexChanged.connect(self._refresh_audit_table)
        self.audit_search_edit.textChanged.connect(self._refresh_audit_table)
        self.audit_table.itemSelectionChanged.connect(self._refresh_audit_detail)
        self.audit_open_dir_button.clicked.connect(self._open_selected_audit_dir)
        self.context.state_changed.connect(self.set_state)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._apply_theme)
        self.context.job_progress.connect(self._on_progress)

    def set_state(self, state: WorkbenchState) -> None:
        new_profile = state.active.profile_id
        profile_changed = self._profile_id is not None and new_profile != self._profile_id
        catalogue_changed = state.catalogue.revision != self._state.catalogue.revision
        if profile_changed:
            self.context.cancel_job(_JOB_ANALYZE)
            self._filter_ref = None
        if profile_changed or catalogue_changed:
            self._audit_generation += 1
            if self._audit_running:
                self.context.cancel_job(_JOB_STATIC_AUDIT)
                self._audit_running = False
            self._audit_report = None
        self._state = state
        self._profile_id = new_profile
        self._revision = state.revision
        self._refresh_summary()
        self._refresh_delete_banner()
        self._refresh_table()
        self._refresh_mod_combo()
        self._refresh_audit_scope_combo()
        if profile_changed or catalogue_changed:
            self._refresh_audit_summary()
            self._refresh_audit_table()
        self._refresh_baseline()
        self._update_controls()

    def on_activated(self) -> None:
        conflicts = self._state.conflicts
        if self._profile_id is None or self._loading:
            return
        if conflicts.status == "not_analyzed" or conflicts.stale:
            self._start_analysis()

    def handle_navigation(self, payload: object | None) -> None:
        if isinstance(payload, dict):
            tab = payload.get("tab")
            target_ref = payload.get("ref")
            if tab == "static_audit":
                self.open_static_audit_for(
                    target_ref if isinstance(target_ref, ModRef) else None,
                    auto_run=bool(payload.get("auto_run", True)),
                )
                return
            payload = target_ref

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

    def open_static_audit_for(
        self,
        ref: ModRef | None = None,
        *,
        auto_run: bool = True,
    ) -> None:
        """切换到静态检查子页，可选定位特定模组并自动启动检查。"""
        self.tabs.setCurrentIndex(2)
        self._refresh_audit_scope_combo()
        if ref is None:
            self.audit_scope_combo.setCurrentIndex(0)
        else:
            index = next(
                (
                    idx
                    for idx in range(self.audit_scope_combo.count())
                    if self.audit_scope_combo.itemData(idx) == ref
                ),
                0,
            )
            self.audit_scope_combo.setCurrentIndex(index)
        if auto_run:
            if self._audit_running:
                self._audit_generation += 1
                self.context.cancel_job(_JOB_STATIC_AUDIT)
                self._audit_running = False
            self._start_static_audit()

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
        if key == _JOB_ANALYZE:
            if total <= 0:
                self.progress.setRange(0, 0)
            else:
                self.progress.setRange(0, total)
                self.progress.setValue(current)
        elif key == _JOB_STATIC_AUDIT:
            if total <= 0:
                self.audit_progress.setRange(0, 0)
            else:
                self.audit_progress.setRange(0, total)
                self.audit_progress.setValue(current)

    def _toggle_delete_panel(self) -> None:
        self._delete_expanded = not self._delete_expanded
        self.delete_list.setVisible(self._delete_expanded)
        self._refresh_delete_banner()

    def _refresh_delete_banner(self) -> None:
        conflict_state = self._state.conflicts
        if conflict_state.status != "ready" or conflict_state.stale:
            self.delete_banner.hide()
            self.delete_list.clear()
            return
        deletes = conflict_state.delete_conflicts
        if not deletes:
            self.delete_banner.hide()
            self.delete_list.clear()
            return
        mod_hits = [item for item in deletes if item.affected_mod is not None]
        arrow = "▼" if self._delete_expanded else "▶"
        title = self.context.tr(
            "ui.c.conflicts.delete_banner",
            total=len(deletes),
            mod_hits=len(mod_hits),
        )
        if title == "ui.c.conflicts.delete_banner":
            title = (
                f"检测到 {len(deletes)} 条 {{delete}} 抹除规则"
                f"（其中 {len(mod_hits)} 条命中前置模组）"
            )
        self.delete_toggle_button.setText(f"{arrow} {title}")
        self.delete_banner.show()
        self.delete_list.setVisible(self._delete_expanded)
        self.delete_list.clear()
        if not self._delete_expanded:
            return
        for item in deletes:
            deleter_label = self._ref_label(item.deleter)
            if item.affected_mod is not None:
                target_label = self._ref_label(item.affected_mod)
                sample = f"（如 {', '.join(item.sample_paths[:2])}）" if item.sample_paths else ""
                text = (
                    f'[前置冲突] {deleter_label} {{delete "{item.delete_rule}"}}'
                    f" → 将抹除 {target_label} 的 {item.affected_count} 个文件{sample}"
                )
            else:
                text = (
                    f'[原版屏蔽] {deleter_label} {{delete "{item.delete_rule}"}}'
                    f" → 清空 {item.affected_count} 个原版条目"
                )
            self.delete_list.addItem(text)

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
        elif conflict_state.po_conflicts or conflict_state.po_issues:
            text = self.context.tr(
                "ui.c.conflicts.po_count",
                count=len(conflict_state.po_conflicts),
                errors=len(conflict_state.po_issues),
            )
            details = [
                f"{hit.msgid!r} "
                + " → ".join(
                    f"{self._ref_label(loc.ref)} {loc.path}:{loc.line}" for loc in hit.locations
                )
                for hit in conflict_state.po_conflicts
            ]
            self.status.setText("\n".join([text, *details[:3], *conflict_state.po_issues[:1]]))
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
        critical_counts: dict[ModRef, int] = {}
        for conflict in self._visible_conflicts():
            conflict_counts[conflict.winner] = conflict_counts.get(conflict.winner, 0) + 1
            if conflict.severity is ConflictSeverity.CRITICAL:
                critical_counts[conflict.winner] = critical_counts.get(conflict.winner, 0) + 1
            for loser in conflict.losers:
                conflict_counts[loser] = conflict_counts.get(loser, 0) + 1
                if conflict.severity is ConflictSeverity.CRITICAL:
                    critical_counts[loser] = critical_counts.get(loser, 0) + 1
        delete_mods = {
            item.deleter
            for item in self._state.conflicts.delete_conflicts
            if item.affected_mod is not None
        }
        overlap_mods = {
            ref
            for pair in self._state.conflicts.overlap_pairs
            if pair.critical
            for ref in (pair.first, pair.second)
        }

        self.mod_combo.blockSignals(True)
        self.matrix_mod_list.blockSignals(True)
        self.mod_combo.clear()
        self.matrix_mod_list.clear()
        for entry in self._state.active.draft_entries:
            if entry.ref is not None:
                label = self._ref_label(entry.ref)
                count = conflict_counts.get(entry.ref, 0)
                tags: list[str] = []
                if count:
                    crit = critical_counts.get(entry.ref, 0)
                    tags.append(f"{count}冲突/{crit}致命" if crit else f"{count}")
                if entry.ref in delete_mods:
                    tags.append("{delete}")
                if entry.ref in overlap_mods:
                    tags.append("高重叠")
                list_label = f"{label} ({', '.join(tags)})" if tags else label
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

    def _open_patch(self) -> None:
        from goh_mm.ui.dialogs.patch_dialog import PatchDialog

        finding = self._selected_audit_finding() if self.tabs.currentIndex() == 2 else None
        dialog = PatchDialog(self.context, self, finding=finding)
        dialog.exec()
        dialog.deleteLater()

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
        try:
            refs = list(self._state.active.all_draft_refs)
            if loser not in refs or conflict.winner not in refs:
                return
            refs.remove(loser)
            winner_index = refs.index(conflict.winner)
            refs.insert(winner_index + 1, loser)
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
        self._refresh_insight_card(selected_conflict)
        self.compare_button.setEnabled(selected)
        self.reverse_button.setEnabled(selected and ready)
        self.analyze_button.setEnabled(not self._loading and self._profile_id is not None)
        self.clear_filter_button.setVisible(self._filter_ref is not None)

    def _refresh_insight_card(self, conflict: VfsConflict | None) -> None:
        if conflict is None:
            self.insight_subsystem_label.setText(
                self.context.tr("ui.c.conflicts.insight_empty")
                if self.context.translator.has_key("ui.c.conflicts.insight_empty")
                else "点击上方任意冲突路径，可在此查看受影响的游戏子系统与调整建议。"
            )
            self.insight_detail_label.clear()
            self.insight_advice_label.clear()
            return
        explained = explain_conflict(conflict)
        self.insight_subsystem_label.setText(f"[{explained.subsystem}] {explained.impact_summary}")
        self.insight_detail_label.setText(f"{explained.winner_effect} {explained.vanilla_impact}")
        self.insight_advice_label.setText(explained.reorder_advice)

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
        self.patch_help.setText(self.context.tr("ui.c.patch.guide"))
        self.patch_button.setText(self.context.tr("ui.c.patch.title"))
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
        static_tab_label = self.context.tr("ui.c.conflicts.static_audit_tab")
        if static_tab_label == "ui.c.conflicts.static_audit_tab":
            static_tab_label = "静态检查"
        self.tabs.setTabText(2, static_tab_label)
        self.insight_title_label.setText(
            self.context.tr("ui.c.conflicts.insight_title")
            if self.context.translator.has_key("ui.c.conflicts.insight_title")
            else "冲突解读与决策参考"
        )
        self._retranslate_static_audit_tab()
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
        self.audit_table.setStyleSheet(
            f"font-family: {tokens.mono_font_stack}; font-size: {tokens.mono_px:g}px;"
        )
        self.delete_banner.setStyleSheet(
            "QFrame#ConflictDeleteBanner {"
            f"background: {tokens.high_soft};"
            f"border-left: 3px solid {tokens.status_high};"
            "border-radius: 6px;"
            "}"
        )
        self.delete_toggle_button.setStyleSheet(
            "QPushButton#ConflictDeleteToggle {"
            f"color: {tokens.status_high}; font-weight: 600;"
            "text-align: left; border: none; background: transparent;"
            "}"
        )
        self.insight_card.setStyleSheet(
            "QFrame#ConflictInsightCard {"
            f"background: {tokens.bg_surface};"
            f"border: 1px solid {tokens.border_subtle};"
            "border-radius: 6px;"
            "}"
        )
        self._refresh_delete_banner()
        self._refresh_table()
        self._refresh_audit_table()

    def _refresh_audit_scope_combo(self) -> None:
        current = self.audit_scope_combo.currentData()
        self.audit_scope_combo.blockSignals(True)
        self.audit_scope_combo.clear()
        active_label = self.context.tr("ui.c.audit.scope_active")
        if active_label == "ui.c.audit.scope_active":
            active_label = "当前激活列表"
        self.audit_scope_combo.addItem(active_label, None)
        for record in self._state.catalogue.records:
            self.audit_scope_combo.addItem(f"{record.display_name} ({record.ref})", record.ref)
        if isinstance(current, ModRef):
            idx = next(
                (
                    i
                    for i in range(self.audit_scope_combo.count())
                    if self.audit_scope_combo.itemData(i) == current
                ),
                0,
            )
            self.audit_scope_combo.setCurrentIndex(idx)
        else:
            self.audit_scope_combo.setCurrentIndex(0)
        self.audit_scope_combo.blockSignals(False)

    def _start_static_audit(self) -> None:
        if self._audit_running:
            return
        selected_ref = self.audit_scope_combo.currentData()
        refs = (selected_ref,) if isinstance(selected_ref, ModRef) else None
        depth: StaticAuditDepth = "deep" if self.audit_deep_check.isChecked() else "quick"
        facade = self.context.facade
        self._audit_generation += 1
        generation = self._audit_generation
        profile_id = self._profile_id
        self._audit_running = True
        self.audit_run_button.setEnabled(False)
        self.audit_cancel_button.setEnabled(True)
        self.audit_progress.setRange(0, 0)
        self.audit_progress.show()
        self.audit_summary_label.setText(
            self.context.tr("ui.c.audit.running")
            if self.context.translator.has_key("ui.c.audit.running")
            else "正在执行静态检查…"
        )

        def work(job: Any) -> StaticAuditReport:
            return facade.run_static_audit(
                refs=refs,
                depth=depth,
                progress_cb=job.progress,
                cancel_check=job.cancelled,
            )

        def success(result: object) -> None:
            if (
                generation == self._audit_generation
                and profile_id == self._profile_id
                and isinstance(result, StaticAuditReport)
            ):
                self._audit_report = result
                self._refresh_audit_summary()
                self._refresh_audit_table()

        def failure(message: str) -> None:
            if generation == self._audit_generation and profile_id == self._profile_id:
                self.audit_summary_label.setText(message)

        submitted = self.context.run_job(
            _JOB_STATIC_AUDIT,
            work,
            on_success=success,
            on_error=failure,
            on_finished=lambda status: self._static_audit_finished(status, generation=generation),
        )
        if not submitted:
            self._static_audit_finished("rejected", generation=generation)

    def _cancel_static_audit(self) -> None:
        self.context.cancel_job(_JOB_STATIC_AUDIT)

    def _static_audit_finished(self, status: str, *, generation: int | None = None) -> None:
        if generation is not None and generation != self._audit_generation:
            return
        self._audit_running = False
        self.audit_run_button.setEnabled(True)
        self.audit_cancel_button.setEnabled(False)
        self.audit_progress.hide()
        if status == "cancelled":
            if self._audit_report is None:
                self.audit_summary_label.setText(
                    self.context.tr("ui.c.audit.cancelled")
                    if self.context.translator.has_key("ui.c.audit.cancelled")
                    else "静态检查已取消。"
                )
            else:
                self._refresh_audit_summary()
        elif status == "rejected" and self._audit_report is None:
            self._refresh_audit_summary()

    def _refresh_audit_summary(self) -> None:
        report = self._audit_report
        if report is None:
            self.audit_summary_label.setText(
                self.context.tr("ui.c.audit.idle")
                if self.context.translator.has_key("ui.c.audit.idle")
                else "选择范围后点击“开始静态检查”；默认 L1+L2 快速模式，L3 深度校验可按需勾选。"
            )
            return
        crit = sum(1 for item in report.findings if item.level == "critical")
        warn = sum(1 for item in report.findings if item.level == "warning")
        info = sum(1 for item in report.findings if item.level == "info")
        notes: list[str] = [
            f"致命 {crit} / 警告 {warn} / 提示 {info}",
            f"已扫脚本 {report.scanned_files} 个",
            f"{report.elapsed_ms:.0f} ms",
        ]
        if report.skipped_large_files:
            notes.append(f"跳过超大文件 {report.skipped_large_files}")
        if report.budget_reached:
            notes.append("已达读取预算上限（可切单模组或深度模式）")
        if report.cancelled:
            notes.append("已取消")
        self.audit_summary_label.setText(" · ".join(notes))

    def _refresh_audit_table(self, *_args: object) -> None:
        report = self._audit_report
        self.audit_table.setRowCount(0)
        if report is None:
            self._refresh_audit_detail()
            return
        level_filter = self.audit_level_combo.currentData()
        query = self.audit_search_edit.text().strip().casefold()
        tokens = self.context.tokens
        color_map = {
            "critical": tokens.status_critical,
            "warning": tokens.status_high,
            "info": tokens.text_secondary,
        }
        for finding in report.findings:
            if isinstance(level_filter, str) and finding.level != level_filter:
                continue
            if query:
                hay = " ".join(
                    (
                        finding.rule_id,
                        finding.title,
                        finding.vfs_path,
                        finding.detail,
                        self._ref_label(finding.mod_ref),
                    )
                ).casefold()
                if query not in hay:
                    continue
            row = self.audit_table.rowCount()
            self.audit_table.insertRow(row)
            lvl_item = QTableWidgetItem(finding.level.upper())
            lvl_item.setForeground(QColor(color_map[finding.level]))
            lvl_item.setData(Qt.ItemDataRole.UserRole, finding)
            values = (
                lvl_item,
                QTableWidgetItem(finding.layer),
                QTableWidgetItem(self._ref_label(finding.mod_ref)),
                QTableWidgetItem(finding.title),
                QTableWidgetItem(finding.vfs_path),
                QTableWidgetItem(str(finding.line_number) if finding.line_number else "—"),
            )
            for col, item in enumerate(values):
                item.setToolTip(finding.detail if col == 3 else item.text())
                self.audit_table.setItem(row, col, item)
        if self.audit_table.rowCount() > 0:
            self.audit_table.selectRow(0)
        self._refresh_audit_detail()

    def _selected_audit_finding(self) -> StaticAuditFinding | None:
        row = self.audit_table.currentRow()
        if row < 0:
            return None
        item = self.audit_table.item(row, 0)
        finding = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return finding if isinstance(finding, StaticAuditFinding) else None

    def _refresh_audit_detail(self) -> None:
        finding = self._selected_audit_finding()
        if finding is None:
            self.audit_detail_text.setPlainText("")
            self.audit_open_dir_button.setEnabled(False)
            return
        line_str = f"第 {finding.line_number} 行" if finding.line_number else "整文件/元数据"
        self.audit_detail_text.setPlainText(
            f"[{finding.layer} / {finding.rule_id}] {finding.title}\n"
            f"模组：{self._ref_label(finding.mod_ref)} | 路径：{finding.vfs_path} ({line_str})\n"
            f"详情：{finding.detail}\n"
            f"建议：{finding.suggestion}"
        )
        self.audit_open_dir_button.setEnabled(True)

    def _open_selected_audit_dir(self) -> None:
        finding = self._selected_audit_finding()
        if finding is None:
            return
        record = next(
            (item for item in self._state.catalogue.records if item.ref == finding.mod_ref),
            None,
        )
        if record is not None:
            self.context.open_directory(record.folder_path)

    def _retranslate_static_audit_tab(self) -> None:
        tr = self.context.tr

        def _t(key: str, fb: str) -> str:
            val = tr(key)
            return fb if val == key else val

        self.audit_scope_label.setText(_t("ui.c.audit.scope", "检查范围"))
        self.audit_deep_check.setText(_t("ui.c.audit.deep_mode", "启用 L3 深度资产校验"))
        self.audit_run_button.setText(_t("ui.c.audit.run", "开始静态检查"))
        self.audit_cancel_button.setText(_t("ui.c.common.cancel", "取消"))
        self.audit_search_edit.setPlaceholderText(
            _t("ui.c.audit.search_hint", "筛选规则、路径或模组…")
        )
        self.audit_level_combo.setItemText(0, _t("ui.c.audit.level_all", "全部级别"))
        self.audit_level_combo.setItemText(1, "CRITICAL")
        self.audit_level_combo.setItemText(2, "WARNING")
        self.audit_level_combo.setItemText(3, "INFO")
        self.audit_detail_title.setText(_t("ui.c.audit.detail_title", "检查详情与修复建议"))
        self.audit_open_dir_button.setText(_t("ui.c.audit.open_mod_dir", "打开模组目录"))
        self.audit_table.setHorizontalHeaderLabels(
            [
                _t("ui.c.audit.col_level", "级别"),
                _t("ui.c.audit.col_layer", "层级"),
                _t("ui.c.audit.col_mod", "模组"),
                _t("ui.c.audit.col_title", "检查项"),
                _t("ui.c.audit.col_path", "路径"),
                _t("ui.c.audit.col_line", "行号"),
            ]
        )
        self._refresh_audit_scope_combo()
        if not self._audit_running:
            self._refresh_audit_summary()


__all__ = ["ConflictsPage"]
