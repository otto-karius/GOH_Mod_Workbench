"""分享码、缺失模组与快捷方式弹窗的无头 UI 测试。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ModRef,
    ModSource,
    PresetRecord,
    ProcessStatus,
    ShareCodeEntry,
)
from goh_mm.i18n.translator import placeholders
from goh_mm.services.launcher_service import ShortcutConflictError
from goh_mm.services.workbench_models import ShortcutResult
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs import shortcut_dialog as shortcut_module
from goh_mm.ui.dialogs.missing_mods_dialog import MissingModsDialog
from goh_mm.ui.dialogs.share_code_dialog import ShareCodeDialog
from goh_mm.ui.dialogs.shortcut_dialog import ShortcutDialog
from goh_mm.ui.theme import resolve_theme_tokens


class _Signal:
    def __init__(self) -> None:
        self._callbacks: list[Any] = []

    def connect(self, callback: Any) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def disconnect(self, callback: Any) -> None:
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def emit(self, *args: object) -> None:
        for callback in tuple(self._callbacks):
            callback(*args)


class _Translator:
    def __init__(self) -> None:
        fragment = Path(__file__).resolve().parents[2] / "docs" / "phase3-i18n-b.json"
        self.messages = json.loads(fragment.read_text(encoding="utf-8"))
        self.language = "zh_CN"

    def text(self, key: str, **values: object) -> str:
        template = self.messages.get(self.language, {}).get(key, key)
        return template.format(**values)


class _Job:
    def progress(self, _current: int, _total: int) -> None:
        return

    def cancelled(self) -> bool:
        return False


class _Facade:
    def __init__(self, state: WorkbenchState) -> None:
        self.state = state
        self.export_calls: list[tuple[str, bool]] = []
        self.import_calls: list[tuple[str, int | None]] = []
        self.shortcut_calls: list[tuple[str, Path, Path, bool]] = []

    def export_preset_share_code(self, name: str, *, legacy: bool = False) -> str:
        self.export_calls.append((name, legacy))
        return "LEGACY-CODE" if legacy else "GOHMW1:STANDARD"

    def import_share_to_draft(
        self,
        code: str,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        self.import_calls.append((code, expected_revision))
        entries = (
            ActiveEntry(
                token="present_mod:0",  # noqa: S106
                ref=ModRef(ModSource.LOCAL, "present_mod"),
                record=None,
                patch_id=0,
                missing=False,
            ),
            ActiveEntry(
                token="mod_999:0",  # noqa: S106
                ref=ModRef(ModSource.WORKSHOP, "999"),
                record=None,
                patch_id=0,
                missing=True,
                missing_reason="未安装",
            ),
        )
        self.state = replace(
            self.state,
            revision=self.state.revision + 1,
            active=replace(
                self.state.active,
                draft_entries=entries,
                dirty=True,
                revision=self.state.revision + 1,
            ),
        )
        return self.state

    def create_shortcut(
        self,
        preset_name: str,
        output_path: Path,
        workbench_executable: Path,
        *,
        icon_path: Path | None = None,
        overwrite: bool = False,
    ) -> ShortcutResult:
        del icon_path
        self.shortcut_calls.append((preset_name, output_path, workbench_executable, overwrite))
        if output_path.exists() and not overwrite:
            raise ShortcutConflictError("fixture shortcut already exists")
        return ShortcutResult(
            output_path=output_path,
            target_path=workbench_executable,
            arguments=f'--cli launch --preset "{preset_name}"',
            icon_path=workbench_executable,
        )


class _Context:
    def __init__(self, facade: _Facade) -> None:
        self.facade = facade
        self._theme = "tactical_dark"
        self.translator = _Translator()
        self.state_changed = _Signal()
        self.busy_changed = _Signal()
        self.notice = _Signal()
        self.error = _Signal()
        self.navigate = _Signal()
        self.language_changed = _Signal()
        self.theme_changed = _Signal()
        self.busy = False
        self.icon_calls: list[tuple[str, str]] = []

    @property
    def state(self) -> WorkbenchState:
        return self.facade.state

    @property
    def tokens(self):
        return resolve_theme_tokens(self._theme)

    def icon(
        self,
        name: str,
        *,
        color_role: str = "primary",
        **_options: object,
    ) -> QIcon:
        """记录主题图标请求，由共享 Context 负责当前主题着色。"""
        self.icon_calls.append((name, color_role))
        return QIcon()

    def tr(self, key: str, **values: object) -> str:
        return self.translator.text(key, **values)

    def run_job(
        self,
        key: str,
        work: Any,
        *,
        on_success: Any = None,
        on_error: Any = None,
        on_finished: Any = None,
        mutating: bool = False,
    ) -> bool:
        del key, mutating
        try:
            result = work(_Job())
        except Exception as exc:
            message = str(exc)
            self.error.emit(message)
            if on_error is not None:
                on_error(message)
            if on_finished is not None:
                on_finished("error")
            return True
        self.state_changed.emit(self.state)
        if on_success is not None:
            on_success(result)
        if on_finished is not None:
            on_finished("success")
        return True

    def set_language(self, language: str) -> None:
        self.translator.language = language
        self.language_changed.emit()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.theme_changed.emit()

    def open_directory(self, path: Path) -> Any:
        from goh_mm.ui.desktop_opener import DesktopOpener

        result = DesktopOpener().open_local_directory(path)
        if not result.ok and result.error:
            self.error.emit(result.error)
        return result

    def open_workshop(self, workshop_id: str, *, prefer_steam: bool = True) -> Any:
        from goh_mm.ui.desktop_opener import DesktopOpener

        result = DesktopOpener().open_workshop_page(workshop_id, prefer_steam=prefer_steam)
        if not result.ok and result.error:
            self.error.emit(result.error)
        return result


def _ui_context(context: _Context) -> UiContext:
    """把测试替身显式收窄为对话框所需的最小 UiContext 契约。"""
    return cast(UiContext, context)


def _state(
    *,
    revision: int = 7,
    presets: tuple[PresetRecord, ...] = (),
) -> WorkbenchState:
    active = ActiveState(
        status="ready",
        profile_id="offline",
        options_path=Path("fixture/options.set"),
        saved_tokens=(),
        draft_entries=(),
        duplicate_saved_tokens=(),
        duplicate_draft_tokens=(),
        dependencies=None,
        dirty=False,
        loaded_at=1,
        revision=revision,
    )
    return WorkbenchState(
        revision=revision,
        config=AppConfig.default(),
        catalogue=CatalogueState(
            status="ready",
            records=(),
            diagnostics=(),
            profiles=(),
            game_root=Path("fixture/game"),
            workshop_root=Path("fixture/workshop"),
            docs_root=Path("fixture/docs"),
            game_version="1.069.0",
            scanned_at=1,
            revision=revision,
        ),
        active=active,
        index=IndexState.empty(),
        conflicts=ConflictState.empty(),
        presets=presets,
        issues=(),
        process_status=ProcessStatus(running=False),
        refreshed_at=1,
    )


def test_missing_dialog_limits_links_to_workshop_and_copies_all(
    qtbot: Any,
    captured_external_urls: list[str],
) -> None:
    """数字本地 ID 无 fileId 时不外链；工坊 ID 生成两种链接，复制保持输入顺序。"""
    context = _Context(_Facade(_state()))
    dialog = MissingModsDialog(
        _ui_context(context),
        (
            ShareCodeEntry("3843004374", "Workshop Mod"),
            ModRef(ModSource.LOCAL, "12345"),
            "super_menu:0",
        ),
    )
    qtbot.addWidget(dialog)
    dialog.show()

    assert [item.workshop_id for item in dialog.missing_items] == [
        "3843004374",
        None,
        None,
    ]
    steam_button = dialog.findChild(type(dialog.copy_button), "steamButton_0")
    local_steam_button = dialog.findChild(type(dialog.copy_button), "steamButton_1")
    assert steam_button is not None
    assert steam_button.isEnabled()
    assert local_steam_button is not None
    assert not local_steam_button.isEnabled()

    steam_button.click()
    browser_button = dialog.findChild(type(dialog.copy_button), "browserButton_0")
    assert browser_button is not None
    browser_button.click()
    assert captured_external_urls == [
        "steam://url/CommunityFilePage/3843004374",
        "https://steamcommunity.com/sharedfiles/filedetails/?id=3843004374",
    ]

    dialog.copy_all()
    clipboard = QApplication.clipboard().text()
    assert clipboard.splitlines() == [
        "Workshop Mod\tmod_3843004374:0",
        "12345\t12345:0",
        "super_menu\tsuper_menu:0",
    ]

    context.set_language("en_US")
    assert dialog.missing_items[0].token == "mod_3843004374:0"  # noqa: S105
    assert dialog.windowTitle() == "Missing Mods"


def test_share_import_loads_complete_draft_and_opens_missing_dialog(qtbot: Any) -> None:
    """成功导入通过 Facade 形成完整 draft，并展示所有 Missing 来源。"""
    context = _Context(_Facade(_state(revision=11)))
    dialog = ShareCodeDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)
    completed: list[WorkbenchState] = []
    missing: list[object] = []
    dialog.import_completed.connect(completed.append)
    dialog.missing_requested.connect(missing.append)
    dialog.import_edit.setPlainText("SHARE-CODE")

    dialog.import_button.click()

    assert context.facade.import_calls == [("SHARE-CODE", 11)]
    assert completed
    assert completed[0].active.draft_entries
    assert missing
    assert dialog.import_status.property("state_key") == "success"
    assert dialog._missing_dialog is not None
    assert [item.workshop_id for item in dialog._missing_dialog.missing_items] == ["999"]
    assert dialog.import_results.count() == 2
    assert "已匹配" in dialog.import_results.item(0).text()
    assert "缺失" in dialog.import_results.item(1).text()
    context.set_language("en_US")
    assert "Import complete" in dialog.import_status.text()
    assert "Matched" in dialog.import_results.item(0).text()
    assert "Missing" in dialog.import_results.item(1).text()


def test_share_export_supports_standard_and_legacy_without_losing_code(qtbot: Any) -> None:
    """标准/兼容格式均通过 worker 导出，切换语言保留输入与生成结果。"""
    presets = (PresetRecord("Preset A", (ModRef(ModSource.LOCAL, "fixture"),)),)
    context = _Context(_Facade(_state(presets=presets)))
    dialog = ShareCodeDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)

    dialog.generate_button.click()
    assert context.facade.export_calls[-1] == ("Preset A", False)
    assert dialog.code_edit.toPlainText() == "GOHMW1:STANDARD"
    dialog.legacy_radio.setChecked(True)
    dialog.generate_button.click()
    assert context.facade.export_calls[-1] == ("Preset A", True)
    assert dialog.code_edit.toPlainText() == "LEGACY-CODE"

    dialog.import_edit.setPlainText("保留的输入")
    context.set_language("en_US")
    assert dialog.import_edit.toPlainText() == "保留的输入"
    assert dialog.code_edit.toPlainText() == "LEGACY-CODE"
    assert dialog.standard_radio.isChecked() is False
    assert dialog.legacy_radio.isChecked() is True


def test_share_import_error_is_visible_and_does_not_emit_success(qtbot: Any) -> None:
    """非法分享码只显示错误状态，不发出完成或 Missing 信号。"""
    facade = _Facade(_state())

    def fail(code: str, *, expected_revision: int | None = None) -> WorkbenchState:
        del code
        del expected_revision
        raise ValueError("fixture invalid share code")

    facade.import_share_to_draft = fail  # type: ignore[method-assign]
    context = _Context(facade)
    dialog = ShareCodeDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)
    completed: list[object] = []
    dialog.import_completed.connect(completed.append)
    dialog.import_edit.setPlainText("BAD")

    dialog.import_button.click()

    assert not completed
    assert dialog.import_status.property("state_key") == "error"
    assert "fixture invalid share code" in dialog.import_status.text()


def test_share_export_requires_matching_preset_context(qtbot: Any) -> None:
    """构造时指定的预设不存在时不得转而导出另一预设。"""
    presets = (PresetRecord("Other", (ModRef(ModSource.LOCAL, "other"),)),)
    context = _Context(_Facade(_state(presets=presets)))
    dialog = ShareCodeDialog(_ui_context(context), "Missing")
    qtbot.addWidget(dialog)

    assert not dialog.generate_button.isEnabled()
    dialog.generate_button.click()
    assert context.facade.export_calls == []


def test_shortcut_dialog_uses_packaged_executable_and_injected_service(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """打包模式以当前预设、用户路径和真实工作台 EXE 调用服务。"""
    executable = tmp_path / "Workbench.exe"
    executable.write_bytes(b"fixture")
    output = tmp_path / "Preset A.lnk"
    monkeypatch.setattr(
        shortcut_module,
        "_packaged_workbench_executable",
        lambda: executable,
    )
    context = _Context(_Facade(_state()))
    dialog = ShortcutDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)
    dialog.output_edit.setText(str(output))

    dialog.create_button.click()

    assert context.facade.shortcut_calls == [("Preset A", output, executable, False)]
    assert dialog.status_label.property("state_key") == "success"
    context.set_language("en_US")
    assert "Shortcut created" in dialog.status_label.text()


def test_shortcut_existing_output_requires_confirmation(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目标已存在时取消确认零调用；确认后显式 overwrite。"""
    executable = tmp_path / "Workbench.exe"
    executable.write_bytes(b"fixture")
    output = tmp_path / "existing.lnk"
    output.write_bytes(b"existing")
    monkeypatch.setattr(
        shortcut_module,
        "_packaged_workbench_executable",
        lambda: executable,
    )
    context = _Context(_Facade(_state()))
    dialog = ShortcutDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)
    dialog.output_edit.setText(str(output))
    monkeypatch.setattr(dialog, "_confirm_overwrite", lambda _name: False)

    dialog.create_button.click()
    assert context.facade.shortcut_calls == [("Preset A", output, executable, False)]

    monkeypatch.setattr(dialog, "_confirm_overwrite", lambda _name: True)
    dialog.create_button.click()
    qtbot.waitUntil(
        lambda: len(context.facade.shortcut_calls) >= 3,
        timeout=1000,
    )
    assert context.facade.shortcut_calls == [
        ("Preset A", output, executable, False),
        ("Preset A", output, executable, False),
        ("Preset A", output, executable, True),
    ]


def test_shortcut_click_never_probes_output_path_on_gui_thread(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存在性检查必须封装在后台上创建任务中，点击回调不得访问路径。"""
    executable = tmp_path / "Workbench.exe"
    executable.write_bytes(b"fixture")
    monkeypatch.setattr(
        shortcut_module,
        "_packaged_workbench_executable",
        lambda: executable,
    )
    context = _Context(_Facade(_state()))
    dialog = ShortcutDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)
    dialog.output_edit.setText(r"\\server\share\Preset A.lnk")
    submitted: list[tuple[str, Any]] = []

    def capture_job(
        key: str,
        work: Any,
        **_kwargs: object,
    ) -> bool:
        submitted.append((key, work))
        return True

    class _GuiProbePath:
        def __init__(self, value: str) -> None:
            self._path = Path(value)

        @property
        def name(self) -> str:
            return self._path.name

        def exists(self) -> bool:
            raise AssertionError("输出路径不得在 GUI 点击回调中同步探测")

    monkeypatch.setattr(context, "run_job", capture_job)
    monkeypatch.setattr(shortcut_module, "Path", _GuiProbePath)

    dialog.create_button.click()

    assert submitted
    assert submitted[0][0] == "ui.shortcut.create"


def test_shortcut_dialog_disables_source_runtime(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源码运行不创建指向 python.exe 的快捷方式。"""
    monkeypatch.setattr(shortcut_module, "_packaged_workbench_executable", lambda: None)
    context = _Context(_Facade(_state()))
    dialog = ShortcutDialog(_ui_context(context), "Preset A")
    qtbot.addWidget(dialog)
    dialog.show()

    assert not dialog.create_button.isEnabled()
    assert dialog.packaging_warning.isVisible()
    dialog.create_button.click()
    assert context.facade.shortcut_calls == []


def test_dialog_texts_use_common_close_button_translation(qtbot: Any) -> None:
    """三个弹窗的标准关闭按钮由 context.tr 提供。"""
    context = _Context(_Facade(_state()))
    missing = MissingModsDialog(_ui_context(context), ())
    shortcut = ShortcutDialog(_ui_context(context), "Preset A")
    share = ShareCodeDialog(_ui_context(context), "Preset A")
    for dialog in (missing, shortcut, share):
        qtbot.addWidget(dialog)
        button = dialog.button_box.button(QDialogButtonBox.StandardButton.Close)
        assert button is not None
        assert button.text() == "关闭"


def test_dialog_icons_follow_context_roles_and_refresh_on_theme_change(
    qtbot: Any,
) -> None:
    """三弹窗的持久图标不绕过 Context，且在 Light/Dark 切换时重设。"""
    context = _Context(_Facade(_state()))
    dialogs = (
        MissingModsDialog(
            _ui_context(context),
            (ShareCodeEntry("3843004374", "Workshop Mod"),),
        ),
        ShareCodeDialog(_ui_context(context), "Preset A"),
        ShortcutDialog(_ui_context(context), "Preset A"),
    )
    for dialog in dialogs:
        qtbot.addWidget(dialog)
    expected = {
        ("fa5s.copy", "primary"),
        ("fa5s.share-alt", "primary"),
        ("fa5s.file-import", "primary"),
        ("fa5s.folder-open", "primary"),
        ("fa5s.link", "primary"),
        ("fa5b.steam", "primary"),
        ("fa5s.external-link-alt", "primary"),
    }
    assert expected <= set(context.icon_calls)

    for theme in ("clean_light", "tactical_dark"):
        initial_count = len(context.icon_calls)
        context.set_theme(theme)
        refreshed = context.icon_calls[initial_count:]
        assert expected <= set(refreshed)


def test_phase3_b_sources_do_not_bypass_themed_icon_context() -> None:
    """B 组源码不得直接调用 qta.icon 或写死白色，避免 Light 低对比回归。"""
    root = Path(__file__).resolve().parents[2]
    sources = (
        root / "src" / "goh_mm" / "ui" / "pages" / "mods_page.py",
        root / "src" / "goh_mm" / "ui" / "dialogs" / "missing_mods_dialog.py",
        root / "src" / "goh_mm" / "ui" / "dialogs" / "share_code_dialog.py",
        root / "src" / "goh_mm" / "ui" / "dialogs" / "shortcut_dialog.py",
    )
    for source in sources:
        text = source.read_text(encoding="utf-8")
        assert "qta.icon" not in text, source
        assert "import qtawesome" not in text, source
        assert re.search(r"(?i)(?:#fff(?:fff)?\\b|\\bwhite\\b)", text) is None, source


def test_phase3_b_locale_fragment_has_exact_key_and_placeholder_parity() -> None:
    """B 组 fragment 的中英文键集、前缀和占位符必须完全一致。"""
    fragment_path = Path(__file__).resolve().parents[2] / "docs" / "phase3-i18n-b.json"
    data = json.loads(fragment_path.read_text(encoding="utf-8"))
    chinese = data["zh_CN"]
    english = data["en_US"]

    assert set(chinese) == set(english)
    assert all(key.startswith("ui.b.") for key in chinese)
    for key in chinese:
        assert placeholders(chinese[key]) == placeholders(english[key]), key


def test_phase3_b_sources_only_use_declared_locale_keys() -> None:
    """B 组 UI 源码中的 `ui.b.*` 键都必须存在于 fragment。"""
    root = Path(__file__).resolve().parents[2]
    fragment = json.loads((root / "docs" / "phase3-i18n-b.json").read_text(encoding="utf-8"))
    declared = set(fragment["zh_CN"])
    sources = (
        root / "src" / "goh_mm" / "ui" / "pages" / "mods_page.py",
        root / "src" / "goh_mm" / "ui" / "dialogs" / "missing_mods_dialog.py",
        root / "src" / "goh_mm" / "ui" / "dialogs" / "share_code_dialog.py",
        root / "src" / "goh_mm" / "ui" / "dialogs" / "shortcut_dialog.py",
    )
    used: set[str] = set()
    for source in sources:
        used.update(re.findall(r'"(ui\.b\.[A-Za-z0-9_.]+)"', source.read_text(encoding="utf-8")))

    assert used
    assert used <= declared
