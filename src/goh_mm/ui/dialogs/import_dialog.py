"""安全 Mod 导入预览与确认对话框。"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from goh_mm.services.workbench_models import ImportPreview, ImportResult

if TYPE_CHECKING:
    from goh_mm.ui.context import UiContext

OverwriteConfirm = Callable[[], bool]


class ImportDialog(QDialog):
    """先后台预检，再显式确认目标名和覆盖操作。"""

    completed = Signal(object)

    def __init__(
        self,
        context: UiContext,
        source: Path,
        parent: QWidget | None = None,
        *,
        overwrite_confirm: OverwriteConfirm | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.source = Path(source)
        self.overwrite_confirm = overwrite_confirm or self._ask_overwrite
        self.preview: ImportPreview | None = None
        self._loading = False
        self._commit_running = False
        self._status_key = "ui.d.import.inspecting"
        self._status_values: dict[str, str] = {}
        self._status_before_process_lock: tuple[str, dict[str, str]] | None = None
        self._inspect_key = f"import.inspect.{id(self)}"
        self.setObjectName("importDialog")
        self.setModal(True)
        self.setMinimumSize(680, 480)
        self._build_ui()
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.busy_changed.connect(self._busy_changed)
        self.context.state_changed.connect(self._state_changed)
        self.finished.connect(self._disconnect_context)
        self.retranslate_ui()
        QTimer.singleShot(0, self.start_inspection)

    @property
    def source_value(self) -> Path:
        """返回本弹窗绑定的不可变导入源。"""
        return self.source

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        form = QFormLayout()
        self.source_label = QLabel(self)
        self.source_label.setObjectName("importSource")
        self.source_label.setWordWrap(True)
        self.source_label.setText(str(self.source))
        self.source_form_label = QLabel(self)
        form.addRow(self.source_form_label, self.source_label)

        self.target_edit = QLineEdit(self)
        self.target_edit.setObjectName("importTargetEdit")
        self.target_edit.textChanged.connect(self._target_changed)
        self.target_form_label = QLabel(self)
        form.addRow(self.target_form_label, self.target_edit)
        layout.addLayout(form)

        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("Secondary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.warning_label = QLabel(self)
        self.warning_label.setObjectName("Secondary")
        self.warning_label.setWordWrap(True)
        layout.addWidget(self.warning_label)

        self.confirmation_check = QCheckBox(self)
        self.confirmation_check.setObjectName("targetNameConfirmation")
        self.confirmation_check.setVisible(False)
        self.confirmation_check.toggled.connect(self._confirmation_changed)
        layout.addWidget(self.confirmation_check)

        self.status_label = QLabel(self)
        self.status_label.setObjectName("importStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch(1)

        self.validate_button = QPushButton(self)
        self.validate_button.setObjectName("validateImportTarget")
        self.validate_button.clicked.connect(self.validate_target)
        layout.addWidget(self.validate_button, 0, Qt.AlignmentFlag.AlignLeft)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.button_box.setObjectName("importButtonBox")
        self.import_button = self.button_box.button(QDialogButtonBox.StandardButton.Save)
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.import_button.setProperty("primary", True)
        self.import_button.setEnabled(False)
        self.import_button.clicked.connect(self._import_clicked)
        self.cancel_button.clicked.connect(self._cancel_clicked)
        layout.addWidget(self.button_box)

    def start_inspection(self) -> None:
        """后台执行只读预检。"""
        source = self.source
        target = self.target_edit.text().strip() or None
        facade = self.context.facade
        self._set_status("ui.d.import.inspecting")
        self.import_button.setEnabled(False)
        self.validate_button.setEnabled(False)
        self.context.run_job(
            self._inspect_key,
            lambda _job: facade.inspect_import(source, target),
            on_success=self._apply_preview,
            on_error=self._inspection_failed,
            on_finished=lambda _status: self.validate_button.setEnabled(True),
        )

    def validate_target(self) -> None:
        """按当前目标名重新执行只读预检。"""
        target = self.target_edit.text().strip() or None
        source = self.source
        facade = self.context.facade
        self._set_status("ui.d.import.inspecting")
        self.validate_button.setEnabled(False)
        self.import_button.setEnabled(False)
        self.context.run_job(
            self._inspect_key,
            lambda _job: facade.inspect_import(source, target),
            on_success=self._apply_preview,
            on_error=self._inspection_failed,
            on_finished=lambda _status: self.validate_button.setEnabled(True),
        )

    def _apply_preview(self, preview: ImportPreview) -> None:
        self.preview = preview
        self._loading = True
        try:
            with QSignalBlocker(self.target_edit):
                self.target_edit.setText(preview.target_name)
            with QSignalBlocker(self.confirmation_check):
                self.confirmation_check.setChecked(False)
        finally:
            self._loading = False

        self._render_preview()
        self._set_status(
            "ui.d.import.needs_confirmation"
            if preview.requires_target_name_confirmation
            else "ui.d.import.ready"
        )
        self._update_import_enabled()

    def _inspection_failed(self, message: str) -> None:
        self.preview = None
        self._render_preview()
        self.import_button.setEnabled(False)
        self._set_status("ui.d.import.error", detail=message)

    def _target_changed(self, _text: str) -> None:
        if self._loading:
            return
        if self.preview is not None and self.target_edit.text() != self.preview.target_name:
            self.preview = None
            self._render_preview()
            self._set_status("ui.d.import.target_changed")
        self._update_import_enabled()

    def _confirmation_changed(self, _checked: bool) -> None:
        self._update_import_enabled()

    def _update_import_enabled(self) -> None:
        process = self.context.state.process_status
        process_running = process is not None and process.blocks_writes
        if process_running:
            if self._status_key != "ui.d.import.process_locked":
                self._status_before_process_lock = (
                    self._status_key,
                    dict(self._status_values),
                )
            self._set_status("ui.d.import.process_locked")
            self.import_button.setEnabled(False)
            return
        if self._status_key == "ui.d.import.process_locked":
            if self._status_before_process_lock is None:
                self._set_status(
                    "ui.d.import.needs_confirmation"
                    if (self.preview is not None and self.preview.requires_target_name_confirmation)
                    else "ui.d.import.ready"
                )
            else:
                key, values = self._status_before_process_lock
                self._set_status(key, **values)
            self._status_before_process_lock = None
        if self.preview is None or self._commit_running or self.context.busy:
            self.import_button.setEnabled(False)
            return
        needs_confirmation = (
            self.preview.requires_target_name_confirmation
            and not self.confirmation_check.isChecked()
        )
        self.import_button.setEnabled(not needs_confirmation)

    def _state_changed(self, _state: object) -> None:
        self._update_import_enabled()

    def _import_clicked(self) -> None:
        if self.preview is None:
            self.validate_target()
            return
        if self.context.busy:
            self.context.notice.emit(self.context.tr("ui.d.import.busy"))
            return
        process = self.context.state.process_status
        if process is not None and process.blocks_writes:
            self._update_import_enabled()
            return
        if (
            self.preview.requires_target_name_confirmation
            and not self.confirmation_check.isChecked()
        ):
            return
        if self.preview.target_exists and not self.overwrite_confirm():
            return
        self._start_import(
            target_name=self.preview.target_name,
            overwrite=self.preview.target_exists,
        )

    def _start_import(self, *, target_name: str, overwrite: bool) -> None:
        source = self.source
        facade = self.context.facade
        self._commit_running = True
        self.import_button.setEnabled(False)
        self.validate_button.setEnabled(False)
        self._set_status("ui.d.import.importing")

        def work(job):
            result = facade.import_mod(
                source,
                target_name,
                overwrite=overwrite,
                progress=job.progress,
                cancel=job.cancelled,
            )
            if not result.cancelled and result.target_path is not None:
                facade.refresh()
            return result

        accepted = self.context.run_job(
            "import.commit",
            work,
            mutating=True,
            on_success=self._import_finished,
            on_error=self._inspection_failed,
            on_finished=self._commit_done,
        )
        if not accepted:
            self._commit_running = False
            self.validate_button.setEnabled(True)
            self._set_status("ui.d.import.busy")
            self._update_import_enabled()

    def _import_finished(self, result: ImportResult) -> None:
        if result.cancelled:
            self._set_status("ui.d.import.cancelled")
            return
        if result.target_path is None:
            self._set_status(
                "ui.d.import.error",
                detail=self.context.tr("ui.d.import.no_target"),
            )
            return
        self._set_status("ui.d.import.success", path=str(result.target_path))
        self.context.sync_state()
        self.completed.emit(result)
        self.accept()

    def _commit_done(self, _status: str) -> None:
        self._commit_running = False
        self.validate_button.setEnabled(True)
        self._update_import_enabled()

    def _busy_changed(self, _busy: bool) -> None:
        self._update_import_enabled()

    def _cancel_clicked(self) -> None:
        if self._commit_running:
            self.context.cancel_job("import.commit")
            self.context.notice.emit(self.context.tr("ui.d.import.cancelling"))
            return
        self.reject()

    def reject(self) -> None:
        if self._commit_running:
            self.context.cancel_job("import.commit")
            self.context.notice.emit(self.context.tr("ui.d.import.cancelling"))
            return
        super().reject()

    def retranslate_ui(self) -> None:
        """更新标题、表单、状态与标准按钮文字。"""
        tr = self.context.tr
        self.setWindowTitle(tr("ui.d.import.title"))
        self.source_form_label.setText(tr("ui.d.import.source"))
        self.target_form_label.setText(tr("ui.d.import.target"))
        self.target_edit.setPlaceholderText(tr("ui.d.import.target_placeholder"))
        self.confirmation_check.setText(tr("ui.d.import.confirm_target"))
        self.validate_button.setText(tr("ui.d.import.validate_target"))
        self.import_button.setText(tr("ui.d.import.import"))
        self.cancel_button.setText(tr("ui.d.common.cancel"))
        self._render_preview()
        self._render_status()

    def _set_status(self, key: str, **values: str) -> None:
        self._status_key = key
        self._status_values = values
        self._render_status()

    def _render_status(self) -> None:
        if "detail" in self._status_values:
            text = self.context.tr(
                self._status_key,
                detail=self._status_values["detail"],
            )
        elif "path" in self._status_values:
            text = self.context.tr(
                self._status_key,
                path=self._status_values["path"],
            )
        else:
            text = self.context.tr(self._status_key)
        self.status_label.setText(text)

    def _render_preview(self) -> None:
        preview = self.preview
        if preview is None:
            self.summary_label.clear()
            self.warning_label.clear()
            self.warning_label.setVisible(False)
            with QSignalBlocker(self.confirmation_check):
                self.confirmation_check.setChecked(False)
            self.confirmation_check.setVisible(False)
            return
        self.confirmation_check.setVisible(preview.requires_target_name_confirmation)
        self.warning_label.setText(preview.target_name_issue or "\n".join(preview.warnings))
        self.warning_label.setVisible(bool(preview.target_name_issue or preview.warnings))
        self.summary_label.setText(
            self.context.tr(
                "ui.d.import.summary",
                name=preview.mod_name,
                count=preview.file_count,
                size=self._format_size(preview.total_bytes),
            )
        )

    def _ask_overwrite(self) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.context.tr("ui.d.import.overwrite_title"))
        box.setText(self.context.tr("ui.d.import.overwrite_text"))
        overwrite = box.addButton(
            self.context.tr("ui.d.import.overwrite"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        cancel = box.addButton(
            self.context.tr("ui.d.common.cancel"),
            QMessageBox.ButtonRole.RejectRole,
        )
        box.exec()
        return box.clickedButton() is overwrite and cancel is not None

    @staticmethod
    def _format_size(value: int) -> str:
        if value >= 1024**3:
            return f"{value / 1024**3:.1f} GiB"
        if value >= 1024**2:
            return f"{value / 1024**2:.1f} MiB"
        if value >= 1024:
            return f"{value / 1024:.1f} KiB"
        return f"{value} B"

    def _disconnect_context(self, _result: int) -> None:
        self.context.cancel_job(self._inspect_key)
        with contextlib.suppress(RuntimeError, TypeError):
            self.context.language_changed.disconnect(self.retranslate_ui)
        with contextlib.suppress(RuntimeError, TypeError):
            self.context.busy_changed.disconnect(self._busy_changed)
        with contextlib.suppress(RuntimeError, TypeError):
            self.context.state_changed.disconnect(self._state_changed)
