"""预设分享码双格式导出、导入和 Missing 联动对话框。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import WorkbenchState
from goh_mm.ui.dialogs.missing_mods_dialog import MissingModsDialog

if TYPE_CHECKING:
    from goh_mm.ui.context import UiContext


class ShareCodeDialog(QDialog):
    """标准 GOHMW1 与旧版兼容分享码对话框。"""

    import_completed = Signal(object)
    missing_requested = Signal(object)

    def __init__(
        self,
        context: UiContext,
        preset_name: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self._preset_name = preset_name
        self._missing_dialog: MissingModsDialog | None = None
        self._export_busy = False
        self._last_import_counts: tuple[int, int] | None = None
        self._last_import_state: WorkbenchState | None = None
        self.setObjectName("shareCodeDialog")
        self.setModal(False)
        self.setMinimumSize(720, 560)
        self._build_ui()
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.state_changed.connect(self.set_state)
        self.context.busy_changed.connect(self._set_context_busy)
        self.context.theme_changed.connect(self._apply_theme)
        self.finished.connect(self._disconnect_context)
        self.set_state(self.context.state)
        self._apply_theme()
        self.retranslate_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("shareCodeTabs")
        layout.addWidget(self.tabs, 1)

        self.export_tab = QWidget(self)
        export_layout = QVBoxLayout(self.export_tab)
        export_layout.setContentsMargins(0, 12, 0, 0)
        self.export_form = QFormLayout()
        self.preset_label = QLabel(self.export_tab)
        self.preset_combo = QComboBox(self.export_tab)
        self.preset_combo.setObjectName("sharePresetCombo")
        self.preset_combo.currentIndexChanged.connect(self._update_export_enabled)
        self.export_form.addRow(self.preset_label, self.preset_combo)
        export_layout.addLayout(self.export_form)

        self.format_group = QGroupBox(self.export_tab)
        format_layout = QVBoxLayout(self.format_group)
        self.standard_radio = QRadioButton(self.format_group)
        self.standard_radio.setObjectName("standardShareFormat")
        self.standard_radio.setChecked(True)
        self.legacy_radio = QRadioButton(self.format_group)
        self.legacy_radio.setObjectName("legacyShareFormat")
        format_layout.addWidget(self.standard_radio)
        format_layout.addWidget(self.legacy_radio)
        export_layout.addWidget(self.format_group)

        export_actions = QHBoxLayout()
        self.generate_button = QPushButton(self.export_tab)
        self.generate_button.setObjectName("generateShareCodeButton")
        self.generate_button.setIcon(self.context.icon("fa5s.share-alt"))
        self.generate_button.clicked.connect(self._export_code)
        self.copy_button = QPushButton(self.export_tab)
        self.copy_button.setObjectName("copyShareCodeButton")
        self.copy_button.setIcon(self.context.icon("fa5s.copy"))
        self.copy_button.clicked.connect(self._copy_code)
        export_actions.addWidget(self.generate_button)
        export_actions.addWidget(self.copy_button)
        export_actions.addStretch(1)
        export_layout.addLayout(export_actions)

        self.code_edit = QPlainTextEdit(self.export_tab)
        self.code_edit.setObjectName("shareCodeOutput")
        self.code_edit.setReadOnly(True)
        self.code_edit.setMinimumHeight(180)
        export_layout.addWidget(self.code_edit, 1)
        self.export_status = QLabel(self.export_tab)
        self.export_status.setObjectName("shareExportStatus")
        self.export_status.setWordWrap(True)
        export_layout.addWidget(self.export_status)
        self.tabs.addTab(self.export_tab, "")

        self.import_tab = QWidget(self)
        import_layout = QVBoxLayout(self.import_tab)
        import_layout.setContentsMargins(0, 12, 0, 0)
        self.import_label = QLabel(self.import_tab)
        import_layout.addWidget(self.import_label)
        self.import_edit = QPlainTextEdit(self.import_tab)
        self.import_edit.setObjectName("shareCodeInput")
        self.import_edit.setMinimumHeight(200)
        import_layout.addWidget(self.import_edit, 1)
        import_actions = QHBoxLayout()
        self.import_button = QPushButton(self.import_tab)
        self.import_button.setObjectName("importShareCodeButton")
        self.import_button.setIcon(self.context.icon("fa5s.file-import"))
        self.import_button.clicked.connect(self._import_code)
        self.import_status = QLabel(self.import_tab)
        self.import_status.setObjectName("shareImportStatus")
        self.import_status.setWordWrap(True)
        import_actions.addWidget(self.import_button)
        import_actions.addWidget(self.import_status, 1)
        import_layout.addLayout(import_actions)
        self.import_results = QListWidget(self.import_tab)
        self.import_results.setObjectName("shareImportResults")
        self.import_results.setVisible(False)
        import_layout.addWidget(self.import_results, 1)
        self.tabs.addTab(self.import_tab, "")

        self.button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box, alignment=Qt.AlignmentFlag.AlignRight)

    def set_state(self, state: WorkbenchState) -> None:
        """更新预设和按钮状态，但保留输入框文本与当前标签。"""
        previous = self.preset_combo.currentData()
        desired = self._preset_name or previous
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem(
            self.context.tr("ui.b.share.select_preset"),
            None,
        )
        for preset in state.presets:
            self.preset_combo.addItem(preset.name, preset.name)
        if desired is not None:
            index = self.preset_combo.findData(desired)
            if index >= 0:
                self.preset_combo.setCurrentIndex(index)
        if self.preset_combo.currentIndex() < 0 and self.preset_combo.count():
            self.preset_combo.setCurrentIndex(0)
        self.preset_combo.blockSignals(False)
        self._update_export_enabled()

    def retranslate_ui(self) -> None:
        """刷新双格式、导入区和标准关闭按钮。"""
        tr = self.context.tr
        self.setWindowTitle(tr("ui.b.share.title"))
        self.tabs.setTabText(0, tr("ui.b.share.export_tab"))
        self.tabs.setTabText(1, tr("ui.b.share.import_tab"))
        self.preset_label.setText(tr("ui.b.share.preset"))
        self.preset_combo.setItemText(0, tr("ui.b.share.select_preset"))
        self.format_group.setTitle(tr("ui.b.share.format_group"))
        self.standard_radio.setText(tr("ui.b.share.standard"))
        self.legacy_radio.setText(tr("ui.b.share.legacy"))
        self.generate_button.setText(tr("ui.b.share.generate"))
        self.copy_button.setText(tr("ui.b.share.copy"))
        self.code_edit.setPlaceholderText(tr("ui.b.share.output_placeholder"))
        if self.export_status.property("state_key") == "success":
            self.export_status.setText(tr("ui.b.share.export_success"))
        elif not self.export_status.text() or self.export_status.property("state_key") == "empty":
            self.export_status.setText(tr("ui.b.share.export_empty"))
            self.export_status.setProperty("state_key", "empty")
        self.import_label.setText(tr("ui.b.share.import_help"))
        self.import_edit.setPlaceholderText(tr("ui.b.share.input_placeholder"))
        self.import_button.setText(tr("ui.b.share.import_btn"))
        close_button = self.button_box.button(QDialogButtonBox.StandardButton.Close)
        if close_button is not None:
            close_button.setText(tr("ui.b.common.close"))
        if (
            self.import_status.property("state_key") == "success"
            and self._last_import_counts is not None
        ):
            resolved, missing = self._last_import_counts
            self.import_status.setText(
                tr(
                    "ui.b.share.import_success",
                    resolved=resolved,
                    missing=missing,
                )
            )
        elif not self.import_status.text() or self.import_status.property("state_key") == "empty":
            self.import_status.setText(tr("ui.b.share.import_empty"))
            self.import_status.setProperty("state_key", "empty")
        self._populate_import_results()

    def _selected_preset(self) -> str | None:
        value = self.preset_combo.currentData()
        return str(value) if value is not None else None

    def _apply_theme(self) -> None:
        tokens = self.context.tokens
        self.generate_button.setIcon(self.context.icon("fa5s.share-alt"))
        self.copy_button.setIcon(self.context.icon("fa5s.copy"))
        self.import_button.setIcon(self.context.icon("fa5s.file-import"))
        self.tabs.setStyleSheet(
            "QTabWidget::pane {"
            f"border: 1px solid {tokens.border_subtle};"
            f"background: {tokens.bg_surface};"
            "}"
            "QTabBar::tab {"
            f"background: {tokens.bg_elevated}; color: {tokens.text_secondary};"
            "padding: 8px 18px; margin-right: 2px;"
            "}"
            "QTabBar::tab:selected {"
            f"color: {tokens.text_primary}; background: {tokens.bg_surface};"
            f"border-bottom: 2px solid {tokens.accent_primary};"
            "}"
        )

    def _update_export_enabled(self) -> None:
        enabled = (
            self._selected_preset() is not None and not self._export_busy and not self.context.busy
        )
        self.generate_button.setEnabled(enabled)
        self.copy_button.setEnabled(bool(self.code_edit.toPlainText().strip()))

    def _set_context_busy(self, _busy: bool) -> None:
        self._update_export_enabled()
        self.import_button.setEnabled(not self.context.busy)

    def _export_code(self) -> None:
        preset_name = self._selected_preset()
        if preset_name is None:
            self.context.notice.emit(self.context.tr("ui.b.share.select_preset"))
            return
        legacy = self.legacy_radio.isChecked()
        facade = self.context.facade
        self._export_busy = True
        accepted = self.context.run_job(
            "ui.share.export",
            lambda _job: facade.export_preset_share_code(
                preset_name,
                legacy=legacy,
            ),
            on_success=self._export_succeeded,
            on_error=lambda message: self.export_status.setText(message),
            on_finished=lambda _status: self._export_finished(),
        )
        if not accepted:
            self._export_busy = False
            self._update_export_enabled()
        else:
            self._update_export_enabled()

    def _export_succeeded(self, code: str) -> None:
        self.code_edit.setPlainText(code)
        self.export_status.setText(self.context.tr("ui.b.share.export_success"))
        self.export_status.setProperty("state_key", "success")

    def _export_finished(self) -> None:
        self._export_busy = False
        self._update_export_enabled()

    def _copy_code(self) -> None:
        code = self.code_edit.toPlainText().strip()
        if not code:
            return
        QApplication.clipboard().setText(code)
        self.context.notice.emit(self.context.tr("ui.b.share.copied"))

    def _import_code(self) -> None:
        code = self.import_edit.toPlainText().strip()
        if not code:
            self.import_status.setText(self.context.tr("ui.b.share.need_code"))
            self.import_status.setProperty("state_key", "error")
            return
        expected_revision = self.context.state.revision
        facade = self.context.facade
        self.import_button.setEnabled(False)
        accepted = self.context.run_job(
            "ui.share.import",
            lambda _job: facade.import_share_to_draft(
                code,
                expected_revision=expected_revision,
            ),
            on_success=self._import_succeeded,
            on_error=self._import_failed,
            on_finished=self._import_finished,
        )
        if not accepted:
            self.import_button.setEnabled(True)
            self.context.notice.emit(self.context.tr("ui.b.share.busy"))

    def _import_succeeded(self, state: WorkbenchState) -> None:
        missing_entries = state.active.missing_entries
        missing_count = len(missing_entries)
        resolved_count = len(state.active.draft_entries) - missing_count
        self._last_import_counts = (resolved_count, missing_count)
        self._last_import_state = state
        self._populate_import_results()
        self.import_status.setText(
            self.context.tr(
                "ui.b.share.import_success",
                resolved=resolved_count,
                missing=missing_count,
            )
        )
        self.import_status.setProperty("state_key", "success")
        self.import_completed.emit(state)
        missing_payload = tuple(missing_entries)
        self.missing_requested.emit(missing_payload)
        if missing_payload:
            self._missing_dialog = MissingModsDialog(
                self.context,
                missing_payload,
                self,
            )
            self._missing_dialog.show()

    def _import_failed(self, message: str) -> None:
        self._last_import_state = None
        self._last_import_counts = None
        self.import_results.clear()
        self.import_results.setVisible(False)
        self.import_status.setText(message)
        self.import_status.setProperty("state_key", "error")

    def _import_finished(self, _status: str) -> None:
        self.import_button.setEnabled(not self.context.busy)

    def _populate_import_results(self) -> None:
        self.import_results.clear()
        state = self._last_import_state
        if state is None:
            self.import_results.setVisible(False)
            return
        for entry in state.active.draft_entries:
            name = (
                entry.record.display_name
                if entry.record is not None
                else (entry.ref.mod_id if entry.ref is not None else entry.token)
            )
            self.import_results.addItem(
                self.context.tr(
                    "ui.b.share.import_result_missing"
                    if entry.missing
                    else "ui.b.share.import_result_matched",
                    name=name,
                    token=entry.token,
                )
            )
        self.import_results.setVisible(bool(state.active.draft_entries))

    def _disconnect_context(self, _result: int) -> None:
        for signal, callback in (
            (self.context.language_changed, self.retranslate_ui),
            (self.context.state_changed, self.set_state),
            (self.context.busy_changed, self._set_context_busy),
            (self.context.theme_changed, self._apply_theme),
        ):
            try:
                signal.disconnect(callback)
            except (RuntimeError, TypeError):
                continue
