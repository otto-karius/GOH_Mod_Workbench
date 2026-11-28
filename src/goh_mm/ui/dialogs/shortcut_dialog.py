"""预设快捷方式输出路径选择与后台创建对话框。"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QStandardPaths, Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from goh_mm.services.launcher_service import ShortcutConflictError
from goh_mm.services.workbench_models import ShortcutResult

_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


def _sanitize_windows_filename(name: str) -> str:
    """保留中文等可读 Unicode 字符，仅剔除 Windows 非法文件名字符与保留名。"""
    cleaned = "".join("_" if ord(ch) < 32 or ch in '<>:"/\\|?*' else ch for ch in name.strip())
    cleaned = cleaned.strip(" .")
    if not cleaned:
        return "preset"
    if cleaned.upper() in _WINDOWS_RESERVED_STEMS:
        return f"_{cleaned}"
    return cleaned


if TYPE_CHECKING:
    from goh_mm.application.facade import WorkbenchFacade
    from goh_mm.ui.context import UiContext


@dataclass(frozen=True, slots=True)
class _ShortcutAttempt:
    """后台创建结果；冲突时不把 GUI 文案或控件带进 worker。"""

    result: ShortcutResult | None = None
    conflict: bool = False


def _attempt_shortcut(
    facade: WorkbenchFacade,
    preset_name: str,
    output_path: Path,
    workbench_executable: Path,
    *,
    overwrite: bool,
) -> _ShortcutAttempt:
    """在线程池内复用 Facade/LauncherService 的存在性检查与创建流程。"""
    try:
        result = facade.create_shortcut(
            preset_name,
            output_path,
            workbench_executable,
            overwrite=overwrite,
        )
    except ShortcutConflictError:
        if overwrite:
            raise
        return _ShortcutAttempt(conflict=True)
    return _ShortcutAttempt(result=result)


def _packaged_workbench_executable() -> Path | None:
    """仅打包运行返回真实工作台 EXE；源码运行不制造 python.exe 快捷方式。"""
    if not bool(getattr(sys, "frozen", False)):
        return None
    executable = Path(sys.executable)
    return executable if executable.suffix.casefold() == ".exe" and executable.is_file() else None


class ShortcutDialog(QDialog):
    """为已有预设创建 `--cli launch --preset` 快捷方式。"""

    def __init__(
        self,
        context: UiContext,
        preset_name: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.preset_name = preset_name
        self._workbench_executable = _packaged_workbench_executable()
        self._busy = False
        self._last_result_path: Path | None = None
        self._pending_overwrite: tuple[Path, Path] | None = None
        self.setObjectName("shortcutDialog")
        self.setModal(False)
        self.setMinimumWidth(620)
        self._build_ui()
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.busy_changed.connect(self._set_context_busy)
        self.context.theme_changed.connect(self._refresh_icons)
        self.finished.connect(self._disconnect_context)
        self._suggest_default_path()
        self.retranslate_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self.preset_label = QLabel(self)
        self.preset_label.setObjectName("shortcutPresetLabel")
        self.preset_label.setWordWrap(True)
        layout.addWidget(self.preset_label)

        self.packaging_warning = QLabel(self)
        self.packaging_warning.setObjectName("shortcutPackagingWarning")
        self.packaging_warning.setWordWrap(True)
        self.packaging_warning.setVisible(self._workbench_executable is None)
        layout.addWidget(self.packaging_warning)

        self.output_label = QLabel(self)
        layout.addWidget(self.output_label)
        path_row = QHBoxLayout()
        self.output_edit = QLineEdit(self)
        self.output_edit.setObjectName("shortcutOutputPath")
        self.output_edit.setReadOnly(True)
        self.output_edit.textChanged.connect(self._update_create_enabled)
        self.browse_button = QPushButton(self)
        self.browse_button.setObjectName("shortcutBrowseButton")
        self.browse_button.setIcon(self.context.icon("fa5s.folder-open"))
        self.browse_button.clicked.connect(self._browse)
        path_row.addWidget(self.output_edit, 1)
        path_row.addWidget(self.browse_button)
        layout.addLayout(path_row)

        self.argument_hint = QLabel(self)
        self.argument_hint.setObjectName("shortcutArgumentHint")
        self.argument_hint.setWordWrap(True)
        self.argument_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.argument_hint)

        self.status_label = QLabel(self)
        self.status_label.setObjectName("shortcutStatus")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch(1)

        footer = QHBoxLayout()
        self.create_button = QPushButton(self)
        self.create_button.setObjectName("createShortcutButton")
        self.create_button.setIcon(self.context.icon("fa5s.link"))
        self.create_button.clicked.connect(self._create_shortcut)
        footer.addWidget(self.create_button)
        footer.addStretch(1)
        self.button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        self.button_box.rejected.connect(self.reject)
        footer.addWidget(self.button_box)
        layout.addLayout(footer)

    def _suggest_default_path(self) -> None:
        desktop = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation)
        base = Path(desktop) if desktop else Path.home()
        filename = f"{_sanitize_windows_filename(self.preset_name)}.lnk"
        self.output_edit.setText(str(base / filename))

    def retranslate_ui(self) -> None:
        """刷新预设上下文、按钮、提示和标准关闭文本。"""
        tr = self.context.tr
        self.setWindowTitle(tr("ui.b.shortcut.title"))
        self.preset_label.setText(tr("ui.b.shortcut.preset", name=self.preset_name))
        self.packaging_warning.setText(tr("ui.b.shortcut.packaging_only"))
        self.output_label.setText(tr("ui.b.shortcut.output"))
        self.browse_button.setText(tr("ui.b.shortcut.browse"))
        self.argument_hint.setText(
            tr(
                "ui.b.shortcut.arguments",
                preset=self.preset_name,
            )
        )
        self.create_button.setText(tr("ui.b.shortcut.create"))
        close_button = self.button_box.button(QDialogButtonBox.StandardButton.Close)
        if close_button is not None:
            close_button.setText(tr("ui.b.common.close"))
        if not self.status_label.text() or self.status_label.property("state_key") == "empty":
            self.status_label.setText(tr("ui.b.shortcut.ready"))
            self.status_label.setProperty("state_key", "empty")
        elif (
            self.status_label.property("state_key") == "success"
            and self._last_result_path is not None
        ):
            self.status_label.setText(
                tr(
                    "ui.b.shortcut.success",
                    path=str(self._last_result_path),
                )
            )
        self._update_create_enabled()

    def _update_create_enabled(self) -> None:
        self.create_button.setEnabled(
            not self._busy
            and not self.context.busy
            and self._workbench_executable is not None
            and bool(self.output_edit.text().strip().casefold().endswith(".lnk"))
        )

    def _set_context_busy(self, _busy: bool) -> None:
        self._update_create_enabled()

    def _refresh_icons(self) -> None:
        """主题变化后重建快捷方式弹窗图标。"""
        self.browse_button.setIcon(self.context.icon("fa5s.folder-open"))
        self.create_button.setIcon(self.context.icon("fa5s.link"))

    def _browse(self) -> None:
        selected, _filter = QFileDialog.getSaveFileName(
            self,
            self.context.tr("ui.b.shortcut.choose_title"),
            self.output_edit.text(),
            self.context.tr("ui.b.shortcut.file_filter"),
        )
        if selected:
            if not selected.casefold().endswith(".lnk"):
                selected += ".lnk"
            self.output_edit.setText(selected)

    def _create_shortcut(self) -> None:
        executable = self._workbench_executable
        output_text = self.output_edit.text().strip()
        if executable is None:
            self.context.error.emit(self.context.tr("ui.b.shortcut.packaging_only"))
            return
        if not output_text:
            self.context.notice.emit(self.context.tr("ui.b.shortcut.need_output"))
            return
        output = Path(output_text)
        self._pending_overwrite = None
        self._submit_shortcut_attempt(output, executable, overwrite=False)

    def _submit_shortcut_attempt(
        self,
        output: Path,
        executable: Path,
        *,
        overwrite: bool,
    ) -> None:
        """提交一次后台创建；首次冲突由服务返回后再在 GUI 请求确认。"""
        facade = self.context.facade
        preset_name = self.preset_name
        self._busy = True
        self.create_button.setEnabled(False)
        self.status_label.setText(self.context.tr("ui.b.shortcut.creating"))
        self.status_label.setProperty("state_key", "working")
        accepted = self.context.run_job(
            "ui.shortcut.create",
            lambda _job: _attempt_shortcut(
                facade,
                preset_name,
                output,
                executable,
                overwrite=overwrite,
            ),
            on_success=lambda attempt: self._attempt_succeeded(
                attempt,
                output,
                executable,
            ),
            on_error=self._failed,
            on_finished=self._attempt_finished,
            mutating=True,
        )
        if not accepted:
            self._busy = False
            self._pending_overwrite = None
            self._update_create_enabled()
            self.context.notice.emit(self.context.tr("ui.b.shortcut.busy"))

    def _attempt_succeeded(
        self,
        attempt: _ShortcutAttempt,
        output: Path,
        executable: Path,
    ) -> None:
        """只在 GUI 线程处理冲突确认；确认后等待 mutating 任务完成再重试。"""
        if attempt.conflict:
            if self._confirm_overwrite(output.name):
                self._pending_overwrite = (output, executable)
            else:
                self._set_ready_status()
            return
        assert attempt.result is not None
        self._created(attempt.result)

    def _attempt_finished(self, status: str) -> None:
        """任务结束后恢复按钮；已确认的覆盖在下一轮事件循环安全重试。"""
        pending = self._pending_overwrite
        self._pending_overwrite = None
        if status == "success" and pending is not None:
            output, executable = pending
            QTimer.singleShot(
                0,
                lambda: self._submit_shortcut_attempt(
                    output,
                    executable,
                    overwrite=True,
                ),
            )
            return
        self._busy = False
        self._update_create_enabled()

    def _set_ready_status(self) -> None:
        """取消覆盖时清除进行中状态，保留当前输出路径。"""
        self.status_label.setText(self.context.tr("ui.b.shortcut.ready"))
        self.status_label.setProperty("state_key", "empty")

    def _confirm_overwrite(self, filename: str) -> bool:
        tr = self.context.tr
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            tr("ui.b.shortcut.overwrite_title"),
            tr(
                "ui.b.shortcut.overwrite_body",
                name=filename,
            ),
            parent=self,
        )
        yes = box.addButton(tr("ui.b.common.overwrite"), QMessageBox.ButtonRole.AcceptRole)
        no = box.addButton(tr("ui.b.common.cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        return box.clickedButton() is yes

    def _created(self, result: ShortcutResult) -> None:
        self._last_result_path = result.output_path
        self.status_label.setText(
            self.context.tr(
                "ui.b.shortcut.success",
                path=str(result.output_path),
            )
        )
        self.status_label.setProperty("state_key", "success")
        self.context.notice.emit(self.context.tr("ui.b.shortcut.success_notice"))

    def _failed(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setProperty("state_key", "error")

    def _disconnect_context(self, _result: int) -> None:
        for signal, callback in (
            (self.context.language_changed, self.retranslate_ui),
            (self.context.busy_changed, self._set_context_busy),
            (self.context.theme_changed, self._refresh_icons),
        ):
            try:
                signal.disconnect(callback)
            except (RuntimeError, TypeError):
                continue
