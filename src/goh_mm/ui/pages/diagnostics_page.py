"""日志、崩溃诊断与环境体检页面（Master-Detail 高信噪比布局）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import WorkbenchState
from goh_mm.core.models import LogFinding, ModRef
from goh_mm.services.diagnostics_models import (
    CacheClearResult,
    CrashEvidence,
    CrashSaveAssociation,
    DependencyDiagnosticEvidence,
    DiagnosticFinding,
    DiagnosticsReport,
    ThirdPartyFile,
)
from goh_mm.ui.context import UiContext
from goh_mm.ui.file_actions import cleanup
from goh_mm.ui.widgets.badge import Badge

_JOB_SCAN = "ui.c.diagnostics.scan"
_JOB_EXPORT = "ui.c.diagnostics.export"
_JOB_CLEAR = "ui.c.diagnostics.clear-cache"
_TIME_PREFIX = re.compile(r"^\s*\[(?P<time>\d{2}:\d{2}:\d{2})\]")
_THIRD_PARTY_REASON_KEYS = {
    "常见代理/注入器文件名，仅作第三方文件线索。": "injector_name",
    "binaries/x64 内配置文件或 ASI 插件，仅作排查线索。": "config_or_asi",
}


def _named[T: QWidget](widget: T, object_name: str) -> T:
    """设置控件 objectName 并返回同一对象。"""
    widget.setObjectName(object_name)
    return widget


@dataclass(frozen=True, slots=True)
class _DiagnosticEntry:
    """Master 列表项的统一承载结构，绑定选中后的详情检查器展示。"""

    entry_key: object
    level: str
    rule_id: str
    title: str
    time_text: str
    source_file: str
    line_text: str
    mods_text: str
    explanation: str
    excerpt: str
    suggestion: str
    finding: DiagnosticFinding | None = None


class _EnvironmentStrip(QFrame):
    """渲染设置与缓存环境摘要。"""

    FIELDS = ("adapter", "resolution", "antialiasing", "window_mode", "cache")

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.setObjectName("Elevated")
        self.labels: dict[str, QLabel] = {}
        self._cache_size_warning = False
        self._cache_age_warning = False
        self._last_report: DiagnosticsReport | None = None
        layout = QGridLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setHorizontalSpacing(context.tokens.panel_spacing)
        layout.setVerticalSpacing(context.tokens.grid_step * 2)
        positions = {
            "adapter": (0, 0, 1, 2),
            "resolution": (0, 2, 1, 1),
            "antialiasing": (0, 3, 1, 1),
            "window_mode": (1, 0, 1, 1),
            "cache": (1, 1, 1, 2),
        }
        for field in self.FIELDS:
            box = QVBoxLayout()
            title = _named(QLabel(), "Secondary")
            value = _named(QLabel("—"), "MonoValue")
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            value.setWordWrap(True)
            value.setMinimumWidth(0)
            box.addWidget(title)
            box.addWidget(value)
            row, column, row_span, column_span = positions[field]
            layout.addLayout(box, row, column, row_span, column_span)
            self.labels[f"{field}.title"] = title
            self.labels[f"{field}.value"] = value
        self.risk = _named(QLabel(), "Badge")
        self.risk.setProperty("severity", "high")
        self.cache_risk = _named(QLabel(), "Badge")
        self.cache_risk.setProperty("severity", "high")
        self.cache_risk.setWordWrap(True)
        risk_box = QVBoxLayout()
        risk_box.addWidget(self.risk)
        risk_box.addWidget(self.cache_risk)
        layout.addLayout(risk_box, 1, 3)

        self.runtime_mount_label = _named(QLabel(), "Secondary")
        self.runtime_mount_label.setWordWrap(True)
        self.steam_cache_label = _named(QLabel(), "Secondary")
        self.steam_cache_label.setWordWrap(True)
        layout.addWidget(self.runtime_mount_label, 2, 0, 1, 2)
        layout.addWidget(self.steam_cache_label, 2, 2, 1, 2)

        layout.setColumnStretch(0, 2)
        layout.setColumnStretch(1, 2)
        layout.setColumnStretch(2, 1)
        layout.setColumnStretch(3, 2)

    def set_report(self, report: DiagnosticsReport | None) -> None:
        self._last_report = report
        settings = report.render_settings if report is not None else None
        values = {
            "adapter": settings.adapter if settings else None,
            "resolution": settings.resolution if settings else None,
            "antialiasing": settings.antialiasing if settings else None,
            "window_mode": settings.window_mode if settings else None,
        }
        for field, value in values.items():
            display = value or self.context.tr("ui.c.common.unavailable")
            label = self.labels[f"{field}.value"]
            label.setText(display)
            label.setToolTip(display)
        cache = report.cache_info if report is not None else None
        self._cache_size_warning = bool(cache and cache.size_warning)
        self._cache_age_warning = bool(cache and cache.age_warning)
        if cache is None or not cache.exists:
            cache_text = self.context.tr("ui.c.diagnostics.cache_missing")
        else:
            modified = (
                datetime.fromtimestamp(cache.last_modified)
                .astimezone()
                .strftime("%Y-%m-%d %H:%M:%S")
                if cache.last_modified is not None
                else self.context.tr("ui.c.common.unavailable")
            )
            cache_text = self.context.tr(
                "ui.c.diagnostics.cache_value",
                size=self._size(cache.total_bytes),
                files=cache.file_count,
                modified=modified,
            )
        self.labels["cache.value"].setText(cache_text)
        self.labels["cache.value"].setToolTip(cache_text)
        risk = bool(settings and (settings.antialiasing or "").casefold() == "8x")
        self.risk.setVisible(risk)
        if risk:
            self.risk.setText(self.context.tr("ui.c.diagnostics.msaa_risk"))
        cache_risks = []
        if self._cache_size_warning:
            cache_risks.append(self.context.tr("ui.c.diagnostics.cache_size_risk"))
        if self._cache_age_warning:
            cache_risks.append(self.context.tr("ui.c.diagnostics.cache_age_risk"))
        self.cache_risk.setText(" · ".join(cache_risks))
        self.cache_risk.setToolTip(self.cache_risk.text())
        self.cache_risk.setVisible(bool(cache_risks))
        self._refresh_runtime_labels(report)

    def _refresh_runtime_labels(self, report: DiagnosticsReport | None) -> None:
        mounted = report.mounted_comparison if report is not None else None
        if mounted is None:
            self.runtime_mount_label.setText(
                self._tr_fb(
                    "ui.c.diagnostics.mounted_unavailable",
                    "日志挂载对比：game.log 未包含完整 Mod 挂载列表",
                )
            )
        elif mounted.matches_current_options:
            msg = self.context.tr("ui.c.diagnostics.mounted_match", count=len(mounted.log_tokens))
            if msg == "ui.c.diagnostics.mounted_match":
                msg = f"日志挂载对比：与当前配置一致（共 {len(mounted.log_tokens)} 个 Mod）"
            self.runtime_mount_label.setText(msg)
        else:
            diff_parts = []
            if mounted.only_in_log:
                diff_parts.append(f"log:{len(mounted.only_in_log)}")
            if mounted.only_in_options:
                diff_parts.append(f"options:{len(mounted.only_in_options)}")
            if not diff_parts:
                diff_parts.append("order")
            msg = self.context.tr("ui.c.diagnostics.mounted_mismatch", detail=", ".join(diff_parts))
            if msg == "ui.c.diagnostics.mounted_mismatch":
                msg = f"日志挂载对比：与当前配置不同（{', '.join(diff_parts)}）"
            self.runtime_mount_label.setText(msg)

        steam_cache = report.steam_shader_cache if report is not None else None
        if steam_cache is None or not steam_cache.exists:
            self.steam_cache_label.setText(
                self._tr_fb(
                    "ui.c.diagnostics.steam_cache_missing",
                    "Steam 着色器缓存：未检测到或未启用",
                )
            )
        else:
            msg = self.context.tr(
                "ui.c.diagnostics.steam_cache_value",
                size=self._size(steam_cache.total_bytes),
                files=steam_cache.file_count,
            )
            if msg == "ui.c.diagnostics.steam_cache_value":
                msg = (
                    f"Steam 着色器缓存：{self._size(steam_cache.total_bytes)}"
                    f"（{steam_cache.file_count} 文件）"
                )
            self.steam_cache_label.setText(msg)

    def _tr_fb(self, key: str, fallback: str) -> str:
        val = self.context.tr(key)
        return fallback if val == key else val

    def _size(self, value: int) -> str:
        if value < 1024:
            return self.context.tr("ui.c.unit.bytes", value=value)
        if value < 1024**2:
            return self.context.tr("ui.c.unit.kib", value=value / 1024)
        if value < 1024**3:
            return self.context.tr("ui.c.unit.mib", value=value / 1024**2)
        return self.context.tr("ui.c.unit.gib", value=value / 1024**3)

    def retranslate_ui(self) -> None:
        for field in self.FIELDS[:-1]:
            self.labels[f"{field}.title"].setText(
                self.context.tr(f"ui.c.diagnostics.environment.{field}")
            )
        self.labels["cache.title"].setText(self.context.tr("ui.c.diagnostics.environment.cache"))
        self.risk.setText(self.context.tr("ui.c.diagnostics.msaa_risk"))
        cache_risks = []
        if self._cache_size_warning:
            cache_risks.append(self.context.tr("ui.c.diagnostics.cache_size_risk"))
        if self._cache_age_warning:
            cache_risks.append(self.context.tr("ui.c.diagnostics.cache_age_risk"))
        self.cache_risk.setText(" · ".join(cache_risks))
        self.cache_risk.setToolTip(self.cache_risk.text())
        self.cache_risk.setVisible(bool(cache_risks))
        self._refresh_runtime_labels(self._last_report)


class DiagnosticsPage(QWidget):
    """Master-Detail 日志诊断工作台：左侧精简发现表 + 右侧完整详情检查器。"""

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.setObjectName("DiagnosticsPage")
        self._state = context.state
        self._profile_id = self._state.active.profile_id
        self._revision = self._state.revision
        self._report: DiagnosticsReport | None = None
        self._report_profile: str | None = None
        self._report_revision: int | None = None
        self._rule_filter: str | None = None
        self._level_filter: str = "actionable"
        self._loading = False
        self._active_jobs: set[str] = set()
        self._current_entry: _DiagnosticEntry | None = None

        self.title = _named(QLabel(), "PageTitle")
        self.status = _named(QLabel(), "Muted")
        self.status.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.scan_button = _named(QPushButton(), "ScanDiagnosticsButton")
        self.scan_button.setProperty("primary", True)
        self.open_log_button = _named(QPushButton(), "OpenLogDirectoryButton")
        self.export_button = _named(QPushButton(), "ExportDiagnosticsButton")
        self.clear_cache_button = _named(QPushButton(), "ClearShaderCacheButton")

        top = QHBoxLayout()
        top.addWidget(self.title)
        top.addStretch(1)
        top.addWidget(self.scan_button)
        self.clean_logs_button = QPushButton()
        self.clean_logs_button.clicked.connect(
            lambda: cleanup(self, self.context, self._start_scan)
        )
        top.addWidget(self.open_log_button)
        top.addWidget(self.clean_logs_button)
        top.addWidget(self.export_button)
        top.addWidget(self.clear_cache_button)

        self.environment = _EnvironmentStrip(context)

        # 分级过滤条 + 关键字搜索
        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(8)
        self.level_group = QButtonGroup(self)
        self.level_group.setExclusive(True)
        self.filter_buttons: dict[str, QPushButton] = {}
        for mode in ("actionable", "critical", "warning", "noise"):
            button = _named(QPushButton(), f"DiagFilter_{mode}")
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, m=mode: self._set_level_filter(m))
            self.level_group.addButton(button)
            self.filter_buttons[mode] = button
            filter_bar.addWidget(button)
        self.filter_buttons["actionable"].setChecked(True)
        filter_bar.addStretch(1)
        self.search_edit = _named(QLineEdit(), "DiagnosticsSearchEdit")
        self.search_edit.setMaximumWidth(260)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _text: self._render_report())
        filter_bar.addWidget(self.search_edit)

        # Master-Detail 主区（横向零溢出）
        self.master_detail_splitter = _named(
            QSplitter(Qt.Orientation.Horizontal),
            "DiagnosticsMasterDetail",
        )
        self.findings_tree = _named(QTreeWidget(), "DiagnosticsFindingsTree")
        self.findings_tree.setColumnCount(4)
        self.findings_tree.setRootIsDecorated(False)
        self.findings_tree.setAlternatingRowColors(True)
        self.findings_tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.findings_tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.findings_tree.setWordWrap(False)
        self.findings_tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        header = self.findings_tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.findings_tree.currentItemChanged.connect(self._on_entry_selected)
        self.master_detail_splitter.addWidget(self.findings_tree)

        self.detail_panel = _named(QFrame(), "Surface")
        detail_layout = QVBoxLayout(self.detail_panel)
        detail_layout.setContentsMargins(14, 12, 14, 12)
        detail_layout.setSpacing(10)

        detail_header = QHBoxLayout()
        self.detail_title = _named(QLabel(), "SectionTitle")
        self.detail_title.setWordWrap(True)
        self.detail_badge = Badge(parent=self.detail_panel)
        detail_header.addWidget(self.detail_title, 1)
        detail_header.addWidget(self.detail_badge)
        detail_layout.addLayout(detail_header)

        self.detail_meta = _named(QLabel(), "MonoValue")
        self.detail_meta.setWordWrap(True)
        self.detail_meta.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        detail_layout.addWidget(self.detail_meta)

        self.detail_explanation_title = _named(QLabel(), "Secondary")
        self.detail_explanation = QLabel()
        self.detail_explanation.setWordWrap(True)
        self.detail_explanation.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        detail_layout.addWidget(self.detail_explanation_title)
        detail_layout.addWidget(self.detail_explanation)

        self.detail_excerpt_title = _named(QLabel(), "Secondary")
        self.detail_excerpt = _named(QPlainTextEdit(), "Code")
        self.detail_excerpt.setReadOnly(True)
        self.detail_excerpt.setMinimumHeight(110)
        detail_layout.addWidget(self.detail_excerpt_title)
        detail_layout.addWidget(self.detail_excerpt, 1)

        self.detail_suggestion_title = _named(QLabel(), "Secondary")
        self.detail_suggestion = QLabel()
        self.detail_suggestion.setWordWrap(True)
        self.detail_suggestion.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        detail_layout.addWidget(self.detail_suggestion_title)
        detail_layout.addWidget(self.detail_suggestion)

        detail_actions = QHBoxLayout()
        self.detail_action_button = _named(QPushButton(), "FindingActionButton")
        self.detail_action_button.setProperty("primary", True)
        self.detail_action_button.clicked.connect(self._trigger_detail_action)
        self.static_audit_action_button = _named(QPushButton(), "FindingStaticAuditButton")
        self.static_audit_action_button.clicked.connect(self._trigger_static_audit_action)
        self.static_audit_action_button.hide()
        self.copy_excerpt_button = _named(QPushButton(), "CopyDiagnosticExcerptButton")
        self.copy_excerpt_button.clicked.connect(self._copy_excerpt)
        detail_actions.addWidget(self.detail_action_button)
        detail_actions.addWidget(self.static_audit_action_button)
        detail_actions.addWidget(self.copy_excerpt_button)
        detail_actions.addStretch(1)
        detail_layout.addLayout(detail_actions)

        self.master_detail_splitter.addWidget(self.detail_panel)
        self.master_detail_splitter.setStretchFactor(0, 6)
        self.master_detail_splitter.setStretchFactor(1, 5)
        self.master_detail_splitter.setSizes([600, 460])

        self.issues_title = _named(QLabel(), "SectionTitle")
        self.issues_list = _named(QTreeWidget(), "DiagnosticsIssues")
        self.issues_list.setHeaderHidden(True)
        self.issues_list.setMaximumHeight(110)
        self.issues_list.setRootIsDecorated(False)
        self.issues_title.hide()
        self.issues_list.hide()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
        )
        layout.setSpacing(context.tokens.panel_spacing)
        layout.addLayout(top)
        layout.addWidget(self.environment)
        layout.addWidget(self.progress)
        layout.addLayout(filter_bar)
        layout.addWidget(self.status)
        layout.addWidget(self.master_detail_splitter, 1)
        layout.addWidget(self.issues_title)
        layout.addWidget(self.issues_list)

        self._connect()
        self.set_state(context.state)
        self.retranslate_ui()
        self._apply_theme()

    def _connect(self) -> None:
        self.scan_button.clicked.connect(self._start_scan)
        self.open_log_button.clicked.connect(self._open_log_directory)
        self.export_button.clicked.connect(self._export_report)
        self.clear_cache_button.clicked.connect(self._confirm_clear_cache)
        self.context.state_changed.connect(self.set_state)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._apply_theme)
        self.context.job_progress.connect(self._on_progress)

    def focus_search(self) -> None:
        """响应 Ctrl+F 聚焦诊断筛选输入框。"""
        self.search_edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.search_edit.selectAll()

    def set_state(self, state: WorkbenchState) -> None:
        changed_profile = state.active.profile_id != self._profile_id
        changed_revision = state.revision != self._revision
        if self._report is not None and (
            state.active.profile_id != self._report_profile
            or state.revision != self._report_revision
        ):
            self._report = None
            self._render_report()
            self.status.setText(self.context.tr("ui.c.diagnostics.stale"))
        if changed_profile or changed_revision:
            self.context.cancel_job(_JOB_SCAN)
            if self._loading:
                self.status.setText(self.context.tr("ui.c.diagnostics.stale"))
        self._state = state
        self._profile_id = state.active.profile_id
        self._revision = state.revision
        self._update_controls()

    def on_activated(self) -> None:
        if self._report is None and self._profile_id is not None and not self._loading:
            self._start_scan()

    def handle_navigation(self, payload: object | None) -> None:
        if isinstance(payload, str):
            self._rule_filter = payload
            self._render_report()
            return
        if isinstance(payload, ModRef):
            self._navigate_for_ref(payload)

    def _set_level_filter(self, mode: str) -> None:
        self._level_filter = mode
        self._render_report()

    def _start_scan(self) -> None:
        if self._loading or self._profile_id is None:
            return
        facade = self.context.facade
        profile_id = self._profile_id
        revision = self._revision
        self._report = None
        self._report_profile = None
        self._report_revision = None
        self._render_report()
        self._set_loading(True)
        self.status.setText(self.context.tr("ui.c.diagnostics.scanning"))

        def work(_job: Any) -> object:
            return facade.diagnose_log(
                profile_id=profile_id,
                expected_revision=revision,
            )

        def success(result: object) -> None:
            if not isinstance(result, DiagnosticsReport):
                return
            if self._profile_id != profile_id or self.context.state.revision != revision:
                if self._profile_id == profile_id:
                    self.status.setText(self.context.tr("ui.c.diagnostics.stale"))
                return
            self._report = result
            self._report_profile = profile_id
            self._report_revision = revision
            self._render_report()
            self.status.setText(
                self.context.tr(
                    "ui.c.diagnostics.scan_complete",
                    files=len(result.scanned_files),
                    findings=len(result.findings),
                )
            )

        def failure(message: str) -> None:
            if self._profile_id == profile_id and self._revision == revision:
                self.status.setText(message)

        submitted = self.context.run_job(
            _JOB_SCAN,
            work,
            on_success=success,
            on_error=failure,
            on_finished=self._scan_finished,
        )
        if not submitted:
            self._set_loading(False)
            self.status.setText(self.context.tr("ui.c.diagnostics.scan_unavailable"))

    def _scan_finished(self, status: str) -> None:
        self._set_loading(False)
        if status == "stale":
            self.status.setText(self.context.tr("ui.c.diagnostics.stale"))

    def _set_loading(self, loading: bool) -> None:
        self._loading = loading
        self._set_job_loading(_JOB_SCAN, loading)

    def _set_job_loading(self, key: str, loading: bool) -> None:
        """登记单个任务，保证长任务期间相关按钮不可重复触发。"""
        if loading:
            self._active_jobs.add(key)
        else:
            self._active_jobs.discard(key)
        visible = bool(self._active_jobs)
        self.progress.setVisible(visible)
        self.progress.setRange(0, 0 if visible else 1)
        self._update_controls()

    def _collect_entries(
        self,
        report: DiagnosticsReport,
    ) -> tuple[list[_DiagnosticEntry], dict[str, int]]:
        entries: list[_DiagnosticEntry] = []
        counts = {"critical": 0, "warning": 0, "noise": 0}
        if self._rule_filter in {None, "crash-evidence"}:
            for evidence in report.crash_evidence:
                entry = self._entry_from_crash(evidence)
                counts["critical"] += 1
                entries.append(entry)
        for item in report.findings:
            if item.finding.rule_id == "third-party-binary" and report.third_party_files:
                continue
            if self._rule_filter is not None and item.finding.rule_id != self._rule_filter:
                continue
            counts[item.finding.level] += 1
            entries.append(self._entry_from_finding(item))
        if self._rule_filter in {None, "third-party-binary"}:
            for third_party in report.third_party_files:
                counts["warning"] += 1
                entries.append(self._entry_from_third_party(third_party))
        return entries, counts

    def _render_report(self) -> None:
        report = self._report
        selected_key = self._current_entry.entry_key if self._current_entry is not None else None
        scroll_val = self.findings_tree.verticalScrollBar().value()
        self.environment.set_report(report)
        self.findings_tree.clear()
        self.issues_list.clear()

        if report is None:
            self.issues_title.hide()
            self.issues_list.hide()
            self._update_filter_labels(None)
            self._show_entry_detail(None)
            self._update_controls()
            return

        entries, counts = self._collect_entries(report)
        self._update_filter_labels(counts)

        query = self.search_edit.text().strip().casefold()
        tokens = self.context.tokens
        icon_fn = getattr(self.context, "icon", None)
        level_specs = {
            "critical": ("fa5s.times-circle", "critical", tokens.status_critical),
            "warning": ("fa5s.exclamation-triangle", "high", tokens.status_high),
            "noise": ("fa5s.info-circle", "muted", tokens.text_muted),
        }

        restored_item: QTreeWidgetItem | None = None
        for entry in entries:
            if self._level_filter == "actionable" and entry.level == "noise":
                continue
            if (
                self._level_filter in {"critical", "warning", "noise"}
                and entry.level != self._level_filter
            ):
                continue
            if query:
                haystack = (
                    f"{entry.title} {entry.mods_text} {entry.source_file} "
                    f"{entry.explanation} {entry.excerpt}"
                ).casefold()
                if query not in haystack:
                    continue

            level_text = self.context.tr(f"ui.c.severity.{entry.level}")
            row = QTreeWidgetItem(
                [
                    level_text,
                    entry.title,
                    entry.mods_text or self.context.tr("ui.c.common.unavailable"),
                    entry.time_text,
                ]
            )
            icon_name, icon_role, color_hex = level_specs[entry.level]
            if callable(icon_fn):
                row.setIcon(0, icon_fn(icon_name, color_role=icon_role))
            row.setForeground(0, QColor(color_hex))
            row.setData(0, Qt.ItemDataRole.UserRole, entry)
            row.setToolTip(1, f"{entry.title}\n{entry.source_file}:{entry.line_text}")
            row.setToolTip(2, entry.mods_text)
            row.setSizeHint(0, QSize(0, 28))
            self.findings_tree.addTopLevelItem(row)
            if selected_key is not None and entry.entry_key == selected_key:
                restored_item = row

        for issue in report.issues:
            issue_row = QTreeWidgetItem(
                [
                    self.context.tr("ui.c.diagnostics.issue"),
                    issue.code,
                    str(issue.path or ""),
                    self._issue_text(issue.code),
                ]
            )
            issue_row.setToolTip(3, issue.message)
            self.issues_list.addTopLevelItem(issue_row)
        self.issues_title.setVisible(bool(report.issues))
        self.issues_list.setVisible(bool(report.issues))

        if restored_item is not None:
            self.findings_tree.setCurrentItem(restored_item)
        else:
            first_item = self.findings_tree.topLevelItem(0)
            if first_item is not None:
                self.findings_tree.setCurrentItem(first_item)
            else:
                self._show_entry_detail(None)
        self.findings_tree.verticalScrollBar().setValue(scroll_val)
        self._update_controls()

    def _update_filter_labels(self, counts: dict[str, int] | None) -> None:
        if counts is None:
            self.filter_buttons["actionable"].setText(
                self.context.tr("ui.c.diagnostics.filter_actionable", count="—")
            )
            self.filter_buttons["critical"].setText(
                self.context.tr(
                    "ui.c.diagnostics.group_unavailable",
                    label=self.context.tr("ui.c.diagnostics.group.critical_label"),
                )
            )
            self.filter_buttons["warning"].setText(
                self.context.tr(
                    "ui.c.diagnostics.group_unavailable",
                    label=self.context.tr("ui.c.diagnostics.group.warning_label"),
                )
            )
            self.filter_buttons["noise"].setText(
                self.context.tr(
                    "ui.c.diagnostics.group_unavailable",
                    label=self.context.tr("ui.c.diagnostics.group.noise_label"),
                )
            )
            return
        actionable_count = counts["critical"] + counts["warning"]
        self.filter_buttons["actionable"].setText(
            self.context.tr("ui.c.diagnostics.filter_actionable", count=actionable_count)
        )
        for level in ("critical", "warning", "noise"):
            self.filter_buttons[level].setText(
                self.context.tr(
                    "ui.c.diagnostics.group_count",
                    label=self.context.tr(f"ui.c.diagnostics.group.{level}_label"),
                    count=counts[level],
                )
            )

    def _on_entry_selected(
        self,
        current: QTreeWidgetItem | None,
        _previous: QTreeWidgetItem | None,
    ) -> None:
        entry = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None
        self._show_entry_detail(entry if isinstance(entry, _DiagnosticEntry) else None)

    def _show_entry_detail(self, entry: _DiagnosticEntry | None) -> None:
        self._current_entry = entry
        if entry is None:
            self.detail_title.setText(self.context.tr("ui.c.diagnostics.detail_empty"))
            self.detail_badge.hide()
            self.detail_meta.clear()
            self.detail_explanation.clear()
            self.detail_excerpt.clear()
            self.detail_suggestion.clear()
            self.detail_action_button.hide()
            self.static_audit_action_button.hide()
            self.copy_excerpt_button.setEnabled(False)
            return
        self.detail_title.setText(entry.title)
        self.detail_badge.show()
        self.detail_badge.setText(self.context.tr(f"ui.c.severity.{entry.level}"))
        severity_map = {"critical": "critical", "warning": "warning", "noise": "neutral"}
        self.detail_badge.set_severity(severity_map.get(entry.level, "neutral"))
        meta_parts = [f"{entry.source_file}:{entry.line_text}", entry.time_text]
        if entry.mods_text:
            meta_parts.append(entry.mods_text)
        self.detail_meta.setText(" · ".join(part for part in meta_parts if part))
        self.detail_explanation.setText(entry.explanation)
        self.detail_excerpt.setPlainText(entry.excerpt)
        self.detail_suggestion.setText(entry.suggestion)
        self.copy_excerpt_button.setEnabled(bool(entry.excerpt.strip()))
        action_key = self._action_text(entry.finding) if entry.finding is not None else None
        if action_key is not None:
            self.detail_action_button.setText(self.context.tr(action_key))
            self.detail_action_button.show()
        else:
            self.detail_action_button.hide()
        has_suspect = bool(entry.finding is not None and entry.finding.finding.suspected_mods)
        audit_btn_text = self.context.tr("ui.c.diagnostics.run_static_audit")
        if audit_btn_text == "ui.c.diagnostics.run_static_audit":
            audit_btn_text = "对嫌疑 Mod 运行静态检查"
        self.static_audit_action_button.setText(audit_btn_text)
        self.static_audit_action_button.setVisible(has_suspect)

    def _trigger_detail_action(self) -> None:
        if self._current_entry is not None and self._current_entry.finding is not None:
            self._navigate_finding(self._current_entry.finding)

    def _trigger_static_audit_action(self) -> None:
        if self._current_entry is None or self._current_entry.finding is None:
            return
        suspects = self._current_entry.finding.finding.suspected_mods
        if not suspects:
            return
        self.context.request_navigation(
            "conflicts",
            {"tab": "static_audit", "ref": suspects[0], "auto_run": True},
        )

    def _copy_excerpt(self) -> None:
        if self._current_entry is None or not self._current_entry.excerpt:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._current_entry.excerpt)
        self.context.notice.emit(self.context.tr("ui.c.diagnostics.copied"))

    def _entry_from_crash(self, evidence: CrashEvidence) -> _DiagnosticEntry:
        kinds = ", ".join(
            self.context.tr(f"ui.c.diagnostics.crash_kind.{line.kind}") for line in evidence.lines
        ) or self.context.tr("ui.c.common.unavailable")
        first_raw = evidence.lines[0].raw_text if evidence.lines else ""
        return _DiagnosticEntry(
            entry_key=("crash", evidence.source_file, evidence.start_line),
            level="critical",
            rule_id="crash-evidence",
            title=self.context.tr("ui.c.diagnostics.crash_summary", kinds=kinds),
            time_text=self._observed_time(first_raw),
            source_file=Path(evidence.source_file).name,
            line_text=f"{evidence.start_line}-{evidence.end_line}",
            mods_text="",
            explanation=kinds,
            excerpt=evidence.raw_excerpt,
            suggestion=self.context.tr("ui.c.diagnostics.evidence_insufficient"),
            finding=None,
        )

    def _entry_from_finding(self, item: DiagnosticFinding) -> _DiagnosticEntry:
        finding = item.finding
        suspected_mods = ", ".join(self._ref_label(ref) for ref in finding.suspected_mods)
        if not suspected_mods and finding.level == "critical":
            suspected_mods = self.context.tr(
                f"ui.c.diagnostics.mod_lookup.{item.vfs_lookup_status}"
            )
        if item.save_association is not None:
            association_text = self._save_association_text(item.save_association)
            suspected_mods = f"{suspected_mods} {association_text}".strip()
        if item.dependency_evidence:
            evidence_text = self._dependency_text(item.dependency_evidence)
            suspected_mods = f"{suspected_mods} {evidence_text}".strip()
        return _DiagnosticEntry(
            entry_key=(
                "finding",
                finding.rule_id,
                finding.source_file,
                finding.line_number,
            ),
            level=finding.level,
            rule_id=finding.rule_id,
            title=self._rule_text(finding, "title"),
            time_text=self._observed_time(item.raw_excerpt),
            source_file=Path(finding.source_file).name,
            line_text=str(finding.line_number),
            mods_text=suspected_mods,
            explanation=self._rule_text(finding, "detail"),
            excerpt=item.raw_excerpt,
            suggestion=self._rule_text(finding, "suggestion"),
            finding=item,
        )

    def _entry_from_third_party(self, item: ThirdPartyFile) -> _DiagnosticEntry:
        detail_text = self.context.tr(
            "ui.c.diagnostics.third_party_evidence",
            path=item.relative_path,
            reason=self._third_party_reason(item.reason),
        )
        return _DiagnosticEntry(
            entry_key=("third-party", item.relative_path, item.reason),
            level="warning",
            rule_id="third-party-binary",
            title=self.context.tr("ui.c.rule.third_party_binary.title"),
            time_text=self.context.tr("ui.c.diagnostics.time_unavailable"),
            source_file=Path(item.relative_path).name,
            line_text="—",
            mods_text=item.relative_path,
            explanation=detail_text,
            excerpt=str(item.path),
            suggestion=self.context.tr("ui.c.rule.third_party_binary.suggestion"),
            finding=None,
        )

    def _action_text(self, item: DiagnosticFinding) -> str | None:
        """根据结构化证据选择存档页或冲突页修复入口。"""
        association = item.save_association
        if (
            association is not None
            and association.specific_save_identified
            and len(association.candidates) == 1
        ):
            return "ui.c.diagnostics.fix_save"
        if association is not None and association.candidates:
            return "ui.c.diagnostics.fix_saves"
        if item.finding.suspected_mods:
            return "ui.c.diagnostics.fix_conflicts"
        return None

    def _third_party_reason(self, reason: str) -> str:
        """翻译服务内稳定第三方文件线索，未知值完整保留。"""
        category = _THIRD_PARTY_REASON_KEYS.get(reason)
        if category is None:
            return reason
        return self.context.tr(f"ui.c.diagnostics.third_party_reason.{category}")

    def _rule_text(self, finding: LogFinding, field: str) -> str:
        key = f"ui.c.rule.{finding.rule_id.replace('-', '_')}.{field}"
        if self.context.translator.has_key(key):
            return self.context.tr(key)
        if field == "title":
            return finding.title
        if field == "detail":
            return finding.detail
        return finding.suggestion

    def _ref_label(self, ref: ModRef) -> str:
        record = next(
            (item for item in self._state.catalogue.records if item.ref == ref),
            None,
        )
        return record.display_name if record is not None else str(ref)

    def _save_association_text(self, association: CrashSaveAssociation) -> str:
        status = self.context.tr(f"ui.c.diagnostics.save_status.{association.status}")
        if not association.candidates:
            return self.context.tr(
                "ui.c.diagnostics.save_association",
                status=status,
                baseline=self.context.tr(
                    f"ui.c.diagnostics.save_baseline.{association.baseline_source}"
                ),
            )
        candidates = self.context.tr("ui.c.common.list_separator").join(
            f"{candidate.save_name}: "
            + ", ".join(
                (
                    *candidate.missing_saved_tokens,
                    *candidate.extra_active_tokens,
                    *candidate.inactive_tokens,
                    *candidate.missing_or_mismatch_tokens,
                )
            )
            for candidate in association.candidates
        )
        return self.context.tr(
            "ui.c.diagnostics.save_candidates",
            status=status,
            candidates=candidates,
            baseline=self.context.tr(
                f"ui.c.diagnostics.save_baseline.{association.baseline_source}"
            ),
        )

    def _dependency_text(self, evidence: tuple[DependencyDiagnosticEvidence, ...]) -> str:
        parts: list[str] = []
        for item in evidence:
            category = self.context.tr(f"ui.c.diagnostics.dependency_category.{item.category}")
            status = self.context.tr(f"ui.c.diagnostics.dependency_status.{item.status}")
            refs = ", ".join(self._ref_label(ref) for ref in item.refs)
            text = self.context.tr(
                "ui.c.diagnostics.dependency_evidence",
                category=category,
                status=status,
                refs=refs or self.context.tr("ui.c.common.unavailable"),
            )
            if item.messages:
                text += self.context.tr(
                    "ui.c.diagnostics.dependency_messages",
                    messages=" · ".join(item.messages),
                )
            parts.append(text)
        return self.context.tr("ui.c.common.list_separator").join(parts)

    def _issue_text(self, code: str) -> str:
        key = f"ui.c.diagnostics.issue_code.{code}"
        if self.context.translator.has_key(key):
            return self.context.tr(key, code=code)
        if code.startswith("save_scan_"):
            return self.context.tr(
                "ui.c.diagnostics.issue_code.save_scan",
                code=code.removeprefix("save_scan_"),
            )
        return self.context.tr("ui.c.diagnostics.issue_code.fallback", code=code)

    def _navigate_finding(self, item: DiagnosticFinding) -> None:
        association = item.save_association
        if (
            association is not None
            and association.specific_save_identified
            and len(association.candidates) == 1
        ):
            self.context.request_navigation("saves", association.candidates[0].save_path)
            return
        if association is not None and association.candidates:
            self.context.request_navigation("saves", None)
            return
        if item.finding.suspected_mods:
            self.context.request_navigation("conflicts", item.finding.suspected_mods[0])

    def _navigate_for_ref(self, ref: ModRef) -> None:
        self._rule_filter = None
        self.context.request_navigation("conflicts", ref)

    def _observed_time(self, excerpt: str) -> str:
        match = _TIME_PREFIX.match(excerpt)
        if match:
            return match.group("time")
        return self.context.tr("ui.c.diagnostics.time_unavailable")

    def _open_log_directory(self) -> None:
        docs_root = self._state.catalogue.docs_root
        if docs_root is None:
            self.context.error.emit(self.context.tr("ui.c.diagnostics.log_missing"))
            return
        target = Path(docs_root) / "log"
        result = self.context.open_directory(target)
        if not result.ok:
            self.status.setText(self.context.tr("ui.c.diagnostics.log_open_failed"))

    def _export_report(self) -> None:
        if self._report is None:
            return
        suggested = f"diagnostics-{datetime.now().astimezone():%Y%m%d_%H%M%S}.json"
        selected, _ = QFileDialog.getSaveFileName(
            self,
            self.context.tr("ui.c.diagnostics.export_title"),
            suggested,
            self.context.tr("ui.c.diagnostics.json_filter"),
        )
        if not selected:
            return
        facade = self.context.facade
        report = self._report
        destination = Path(selected)

        def work(_job: Any) -> Path:
            return facade.export_report(report, destination, redact=True)

        def success(path: object) -> None:
            self.context.notice.emit(self.context.tr("ui.c.diagnostics.exported", path=str(path)))

        self._set_job_loading(_JOB_EXPORT, True)
        submitted = self.context.run_job(
            _JOB_EXPORT,
            work,
            on_success=success,
            on_error=self.status.setText,
            on_finished=lambda _status: self._set_job_loading(_JOB_EXPORT, False),
            mutating=True,
        )
        if not submitted:
            self._set_job_loading(_JOB_EXPORT, False)

    def _confirm_clear_cache(self) -> None:
        if self._state.process_status is not None and self._state.process_status.blocks_writes:
            self.context.error.emit(self.context.tr("ui.c.diagnostics.cache_locked"))
            return
        box = QMessageBox(self)
        box.setWindowTitle(self.context.tr("ui.c.diagnostics.clear_title"))
        box.setText(self.context.tr("ui.c.diagnostics.clear_confirm"))
        confirm = box.addButton(
            self.context.tr("ui.c.diagnostics.clear_action"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        box.addButton(
            self.context.tr("ui.c.common.cancel"),
            QMessageBox.ButtonRole.RejectRole,
        )
        box.exec()
        if box.clickedButton() is not confirm:
            return
        facade = self.context.facade

        def work(_job: Any) -> CacheClearResult:
            return facade.clear_shader_cache()

        def success(result: object) -> None:
            if not isinstance(result, CacheClearResult):
                return
            if result.backup_path is not None and not result.failure_reason:
                backup = (
                    str(result.backup_path)
                    if result.backup_path is not None
                    else self.context.tr("ui.c.common.unavailable")
                )
                text = self.context.tr(
                    "ui.c.diagnostics.clear_success",
                    path=backup,
                )
                self.context.notice.emit(text)
                self.status.setText(text)
            else:
                text = result.failure_reason or self.context.tr("ui.c.diagnostics.clear_failed")
                self.context.error.emit(text)
                self.status.setText(text)
            self._start_scan()

        self._set_job_loading(_JOB_CLEAR, True)
        submitted = self.context.run_job(
            _JOB_CLEAR,
            work,
            on_success=success,
            on_error=self.status.setText,
            on_finished=lambda _status: self._set_job_loading(_JOB_CLEAR, False),
            mutating=True,
        )
        if not submitted:
            self._set_job_loading(_JOB_CLEAR, False)

    def _on_progress(self, key: str, current: int, total: int) -> None:
        if key != _JOB_SCAN:
            return
        self.progress.show()
        if total <= 0:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, total)
            self.progress.setValue(current)

    def _update_controls(self) -> None:
        running = bool(self._state.process_status and self._state.process_status.blocks_writes)
        busy = bool(self._active_jobs)
        self.scan_button.setEnabled(not self._loading and self._profile_id is not None)
        self.export_button.setEnabled(self._report is not None and not busy)
        self.clear_cache_button.setEnabled(not running and not busy)
        self.clean_logs_button.setEnabled(
            not running and not busy and self._state.catalogue.docs_root is not None
        )
        self.open_log_button.setEnabled(self._state.catalogue.docs_root is not None and not busy)

    def retranslate_ui(self) -> None:
        self.title.setText(self.context.tr("ui.c.diagnostics.title"))
        self.scan_button.setText(self.context.tr("ui.c.diagnostics.scan"))
        self.clean_logs_button.setText(self.context.tr("ui.c.diagnostics.clean_logs"))
        self.open_log_button.setText(self.context.tr("ui.c.diagnostics.open_log"))
        self.export_button.setText(self.context.tr("ui.c.diagnostics.export"))
        self.clear_cache_button.setText(self.context.tr("ui.c.diagnostics.clear_cache"))
        self.environment.retranslate_ui()
        self.search_edit.setPlaceholderText(self.context.tr("ui.c.diagnostics.search_placeholder"))
        self.findings_tree.setHeaderLabels(
            [
                self.context.tr("ui.c.diagnostics.column_level"),
                self.context.tr("ui.c.diagnostics.column_title"),
                self.context.tr("ui.c.diagnostics.column_mods"),
                self.context.tr("ui.c.diagnostics.column_time"),
            ]
        )
        self.detail_explanation_title.setText(self.context.tr("ui.c.diagnostics.column_detail"))
        self.detail_excerpt_title.setText(self.context.tr("ui.c.diagnostics.excerpt_title"))
        self.detail_suggestion_title.setText(self.context.tr("ui.c.diagnostics.column_suggestion"))
        audit_btn_text = self.context.tr("ui.c.diagnostics.run_static_audit")
        if audit_btn_text == "ui.c.diagnostics.run_static_audit":
            audit_btn_text = "对嫌疑 Mod 运行静态检查"
        self.static_audit_action_button.setText(audit_btn_text)
        self.copy_excerpt_button.setText(self.context.tr("ui.c.diagnostics.copy_excerpt"))
        self.issues_list.setHeaderLabels(
            [
                self.context.tr("ui.c.diagnostics.issue_kind"),
                self.context.tr("ui.c.diagnostics.issue_code"),
                self.context.tr("ui.c.diagnostics.column_file"),
                self.context.tr("ui.c.diagnostics.column_detail"),
            ]
        )
        self.issues_title.setText(self.context.tr("ui.c.diagnostics.issues_title"))
        self._render_report()
        if self._loading:
            self.status.setText(self.context.tr("ui.c.diagnostics.scanning"))
        elif self._report is not None:
            self.status.setText(
                self.context.tr(
                    "ui.c.diagnostics.scan_complete",
                    files=len(self._report.scanned_files),
                    findings=len(self._report.findings),
                )
            )

    def _apply_theme(self) -> None:
        tokens = self.context.tokens
        self.environment.risk.setStyleSheet(f"color: {tokens.status_high};")
        self.issues_list.setStyleSheet(
            f"font-family: {tokens.mono_font_stack}; font-size: {tokens.mono_px:g}px;"
        )
        self._render_report()


__all__ = ["DiagnosticsPage"]
