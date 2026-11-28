"""SettingsDialog 与 ImportDialog 的公开交互测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QDialogButtonBox, QFileDialog, QPushButton

from goh_mm.application.state import (
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchDiagnostic,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    LegacyImportReport,
    ProcessStatus,
    ProfileInfo,
)
from goh_mm.services.workbench_models import ImportFile, ImportPreview, ImportResult
from goh_mm.ui.dialogs.import_dialog import ImportDialog
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog


def _state(config: AppConfig | None = None) -> WorkbenchState:
    selected = config or AppConfig.default()
    return WorkbenchState(
        revision=7,
        config=selected,
        catalogue=CatalogueState.empty(),
        active=ActiveState.empty(),
        index=IndexState.empty(),
        conflicts=ConflictState.empty(),
        presets=selected.presets,
        issues=(),
        process_status=None,
        refreshed_at=123,
    )


class _JobContext:
    def progress(self, current: int, total: int) -> None:
        del current, total

    def cancelled(self) -> bool:
        return False


class _Context(QObject):
    state_changed = Signal(object)
    busy_changed = Signal(bool)
    notice = Signal(str)
    error = Signal(str)
    navigate = Signal(str, object)
    language_changed = Signal()
    theme_changed = Signal()
    job_progress = Signal(str, int, int)
    job_finished = Signal(str, str)

    def __init__(self, facade: Any) -> None:
        super().__init__()
        self.facade = facade
        self._language = "zh_CN"
        self._theme = "tactical_dark"
        self.translation_prefix = "TR"
        self.busy = False
        self.jobs: list[tuple[str, bool]] = []

    @property
    def state(self) -> WorkbenchState:
        return self.facade.state

    def tr(self, key: str, **values: Any) -> str:
        if values:
            rendered = ",".join(f"{name}={value}" for name, value in values.items())
            return f"{self.translation_prefix}:{key}:{rendered}"
        return f"{self.translation_prefix}:{key}"

    def run_job(
        self,
        key: str,
        work,
        *,
        on_success=None,
        on_error=None,
        on_finished=None,
        mutating: bool = False,
    ) -> bool:
        if mutating and self.busy:
            return False
        self.jobs.append((key, mutating))
        if mutating:
            self.busy = True
            self.busy_changed.emit(True)
        try:
            result = work(_JobContext())
        except Exception as exc:
            self.error.emit(str(exc))
            if on_error is not None:
                on_error(str(exc))
            if on_finished is not None:
                on_finished("error")
            return True
        finally:
            if mutating:
                self.busy = False
                self.busy_changed.emit(False)
        if on_success is not None:
            on_success(result)
        if on_finished is not None:
            on_finished("success")
        return True

    def sync_state(self) -> None:
        self.state_changed.emit(self.facade.state)

    def cancel_job(self, key: str) -> None:
        del key

    def set_language(self, language: str) -> None:
        self._language = language
        self.language_changed.emit()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.theme_changed.emit()

    def request_navigation(self, page: str, payload=None) -> None:
        self.navigate.emit(page, payload)

    def shutdown(self) -> None:
        return None


class _Facade:
    def __init__(self, tmp_path: Path) -> None:
        self.state = _state()
        self.update_calls: list[dict[str, Any]] = []
        self.apply_calls = 0
        self.discard_calls = 0
        self.refresh_calls = 0
        self.selected_profiles: list[str] = []
        self.import_calls: list[dict[str, Any]] = []
        self.inspect_calls: list[tuple[Path, str | None]] = []
        self.inspect_result: ImportPreview | ImportResult | Exception = self._preview(tmp_path)
        self.import_result: ImportResult | Exception = self._import_result(tmp_path)
        self.app_paths = SimpleNamespace(thumbs_cache_dir=tmp_path / "thumbs")
        self.config_service = SimpleNamespace()

    @staticmethod
    def _preview(
        tmp_path: Path,
        *,
        target_exists: bool = False,
        target_name_confirmed: bool = True,
    ) -> ImportPreview:
        return ImportPreview(
            source=tmp_path / "source.zip",
            archive_kind="zip",
            requested_target_name=None,
            target_name="safe_mod",
            target_name_confirmed=target_name_confirmed,
            target_name_issue=None if target_name_confirmed else "目录名需要确认。",
            target_path=tmp_path / "game" / "mods" / "safe_mod",
            mod_name="Safe Mod",
            mod_info_relative_path="mod.info",
            files=(ImportFile("mod.info", 12, "a" * 64),),
            file_count=1,
            total_bytes=12,
            target_exists=target_exists,
        )

    @staticmethod
    def _import_result(tmp_path: Path) -> ImportResult:
        preview = _Facade._preview(tmp_path)
        return ImportResult(
            source=preview.source,
            preview=preview,
            target_path=preview.target_path,
            backup_path=None,
            cancelled=False,
            elapsed_ms=1.0,
        )

    def update_settings(self, **sections: Any) -> WorkbenchState:
        self.update_calls.append(sections)
        config = self.state.config
        config = replace(
            config,
            paths=sections.get("paths", config.paths),
            ui=sections.get("ui", config.ui),
            launcher=sections.get("launcher", config.launcher),
            safety=sections.get("safety", config.safety),
        )
        self.state = replace(self.state, config=config, presets=config.presets)
        return self.state

    def refresh(self) -> SimpleNamespace:
        self.refresh_calls += 1
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def apply_active(self) -> SimpleNamespace:
        self.apply_calls += 1
        self.state = replace(
            self.state,
            active=replace(self.state.active, dirty=False),
        )
        return SimpleNamespace(changed=True)

    def discard_draft(self) -> WorkbenchState:
        self.discard_calls += 1
        self.state = replace(
            self.state,
            active=replace(self.state.active, dirty=False, draft_entries=()),
        )
        return self.state

    def select_profile(self, profile_id: str) -> SimpleNamespace:
        self.selected_profiles.append(profile_id)
        self.state = replace(
            self.state,
            active=replace(self.state.active, profile_id=profile_id),
        )
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def inspect_import(self, source: Path, target_name: str | None = None) -> ImportPreview:
        self.inspect_calls.append((source, target_name))
        if isinstance(self.inspect_result, Exception):
            raise self.inspect_result
        return self.inspect_result

    def import_mod(
        self, source: Path, target_name: str | None = None, **kwargs: Any
    ) -> ImportResult:
        self.import_calls.append({"source": source, "target_name": target_name, **kwargs})
        if isinstance(self.import_result, Exception):
            raise self.import_result
        return self.import_result


def test_settings_dialog_has_four_tabs_and_translated_standard_buttons(
    qtbot,
    tmp_path: Path,
) -> None:
    """四页配置和 QDialogButtonBox 的标准按钮必须走 context.tr。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    dialog.show()

    buttons = dialog.findChild(QDialogButtonBox, "settingsButtonBox")
    assert dialog.tabs.count() == 5
    assert buttons is not None
    assert buttons.button(QDialogButtonBox.Ok).text() == "TR:ui.d.settings.save"
    assert buttons.button(QDialogButtonBox.Cancel).text() == "TR:ui.d.common.cancel"


def test_settings_language_theme_preview_cancel_restores_and_does_not_save(
    qtbot,
    tmp_path: Path,
) -> None:
    """预览切换即时生效，Cancel 恢复原语言/主题且不提交配置。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    dialog.language_combo.setCurrentIndex(dialog.language_combo.findData("en_US"))
    dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("clean_light"))
    assert context._language == "en_US"
    assert context._theme == "clean_light"

    dialog.reject()

    assert context._language == "zh_CN"
    assert context._theme == "tactical_dark"
    assert facade.update_calls == []


def test_settings_save_uses_one_mutating_worker_and_captures_widget_values(
    qtbot,
    tmp_path: Path,
) -> None:
    """Save 由 worker 提交，UISettings/路径/启动/安全值先被捕获。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    dialog.game_path_edit.setText(str(tmp_path / "game"))
    dialog.workshop_path_edit.setText(str(tmp_path / "workshop"))
    dialog.docs_path_edit.setText(str(tmp_path / "docs"))
    dialog.language_combo.setCurrentIndex(dialog.language_combo.findData("en_US"))
    dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("clean_light"))
    dialog.launch_mode_combo.setCurrentIndex(dialog.launch_mode_combo.findData("exe"))
    dialog.no_mods_check.setChecked(True)
    dialog.safe_check.setChecked(True)
    dialog.snapshot_limit_spin.setValue(12)

    dialog.save_button.click()

    assert context.jobs[-1] == ("settings.save", True)
    assert len(facade.update_calls) == 1
    call = facade.update_calls[0]
    assert call["paths"].game_path == tmp_path / "game"
    assert call["ui"].language == "en_US"
    assert call["ui"].theme == "clean_light"
    assert call["launcher"].mode == "exe"
    assert call["launcher"].safe_no_mods is True
    assert call["safety"].max_snapshots_per_profile == 12


def test_settings_save_reports_required_refresh_after_path_change(
    qtbot,
    tmp_path: Path,
) -> None:
    """路径变更保存后明确提示刷新或切档，不自动扫描或应用 options。"""
    facade = _Facade(tmp_path)
    original_update = facade.update_settings

    def update_with_refresh_issue(**sections: Any) -> WorkbenchState:
        state = original_update(**sections)
        state_with_issue = replace(
            state,
            issues=(
                WorkbenchDiagnostic(
                    code="refresh-required",
                    message="fixture refresh required",
                ),
            ),
        )
        facade.state = state_with_issue
        return state_with_issue

    facade.update_settings = update_with_refresh_issue
    context = _Context(facade)
    notices: list[str] = []
    context.notice.connect(notices.append)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    dialog.game_path_edit.setText(str(tmp_path / "new-game"))

    dialog.save()

    assert notices == ["TR:ui.d.settings.refresh_required"]
    assert facade.refresh_calls == 0
    assert facade.apply_calls == 0


def test_settings_active_profile_change_applies_dirty_draft_then_switches(
    qtbot,
    tmp_path: Path,
) -> None:
    """activeProfile 变更先应用 dirty draft，再保存设置并切档。"""
    facade = _Facade(tmp_path)
    profiles = (
        ProfileInfo(
            profile_id="offline",
            options_path=tmp_path / "offline/options.set",
            nickname=None,
            online=False,
            modified_at=1.0,
            game_version="1.069.0",
        ),
        ProfileInfo(
            profile_id="online",
            options_path=tmp_path / "online/options.set",
            nickname="fixture",
            online=True,
            modified_at=2.0,
            game_version="1.069.0",
        ),
    )
    facade.state = replace(
        facade.state,
        catalogue=replace(facade.state.catalogue, profiles=profiles),
        active=replace(
            facade.state.active,
            status="ready",
            profile_id="offline",
            options_path=tmp_path / "offline/options.set",
            dirty=True,
        ),
    )
    context = _Context(facade)
    dialog = SettingsDialog(
        context,
        path_validator=lambda _paths: (),
        unsaved_choice=lambda: "save",
    )
    qtbot.addWidget(dialog)
    dialog.profile_combo.setCurrentIndex(dialog.profile_combo.findData("online"))

    dialog.save_button.click()

    assert facade.apply_calls == 1
    assert facade.update_calls[0]["paths"].active_profile_id == "online"
    assert facade.selected_profiles == ["online"]


def test_settings_retranslate_preserves_tab_selection_and_form_values(
    qtbot,
    tmp_path: Path,
) -> None:
    """语言热切换只更新现有文案，不重建页面或丢表单数据。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    dialog.tabs.setCurrentIndex(3)
    dialog.game_path_edit.setText("fixture-path")
    background_jobs = list(context.jobs)

    context.language_changed.emit()

    assert dialog.tabs.currentIndex() == 3
    assert dialog.game_path_edit.text() == "fixture-path"
    assert context.jobs == background_jobs


def test_settings_retranslate_updates_dynamic_profile_and_path_status(
    qtbot,
    tmp_path: Path,
) -> None:
    """语言热切换同步动态 Profile 与路径状态，不重建或重扫数据。"""
    facade = _Facade(tmp_path)
    facade.state = replace(
        facade.state,
        catalogue=replace(
            facade.state.catalogue,
            profiles=(
                ProfileInfo(
                    profile_id="offline",
                    options_path=tmp_path / "offline/options.set",
                    nickname=None,
                    online=False,
                    modified_at=1.0,
                    game_version="1.069.0",
                ),
            ),
        ),
    )
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog.path_labels["game"].text() == "TR:ui.d.settings.path_valid",
        timeout=1000,
    )
    background_jobs = list(context.jobs)

    context.translation_prefix = "EN"
    context.language_changed.emit()

    assert "EN:ui.d.settings.profile_offline" in dialog.profile_combo.itemText(0)
    assert dialog.path_labels["game"].text() == "EN:ui.d.settings.path_valid"
    assert context.jobs == background_jobs


def test_settings_busy_save_is_rejected_without_leaving_buttons_disabled(
    qtbot,
    tmp_path: Path,
) -> None:
    """其它变更任务运行时设置保存明确拒绝，提交控件保持可用状态。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    context.busy = True
    context.busy_changed.emit(True)

    dialog.save()

    assert facade.update_calls == []
    assert dialog._saving is False
    assert dialog.cancel_button.isEnabled()
    assert dialog.save_button.isEnabled() is False


def test_settings_auto_detect_and_legacy_import_run_through_workers(
    qtbot,
    tmp_path: Path,
) -> None:
    """路径探测和旧配置迁移均在 worker 中调用注入边界。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    detector_calls: list[bool] = []
    importer_calls: list[Path] = []
    detect_result = SimpleNamespace(
        game_root=tmp_path / "detected-game",
        workshop_path=tmp_path / "detected-workshop",
        docs_root=tmp_path / "detected-docs",
        active_profile_id="offline",
    )
    report = LegacyImportReport(
        imported_paths=("game_path", "docs_path"),
        imported_presets=("fixture",),
        renamed_presets=(),
        ignored_fields=(),
    )

    def detect():
        detector_calls.append(True)
        return detect_result

    def import_legacy(path: Path):
        importer_calls.append(path)
        return report

    dialog = SettingsDialog(
        context,
        path_detector=detect,
        path_validator=lambda _paths: (),
        legacy_importer=import_legacy,
    )
    qtbot.addWidget(dialog)
    dialog.detect_paths_button.click()
    assert detector_calls == [True]
    assert dialog.game_path_edit.text() == str(detect_result.game_root)
    assert dialog.workshop_path_edit.text() == str(detect_result.workshop_path)
    assert dialog.docs_path_edit.text() == str(detect_result.docs_root)

    dialog.legacy_import_button.click()
    assert importer_calls
    assert dialog.migration_status_label.text().startswith("TR:ui.d.settings.legacy_imported")


def test_settings_directory_browser_updates_path_and_status(
    qtbot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """手动浏览只把选择写回现有字段，并即时更新合法状态。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    selected = tmp_path / "selected-game"
    selected.mkdir()
    calls: list[str] = []

    def choose_directory(_parent, title, current):
        calls.extend((title, current))
        return str(selected)

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", choose_directory)
    browse = dialog.findChild(QPushButton, "gamePathBrowse")
    assert browse is not None

    browse.click()

    assert dialog.game_path_edit.text() == str(selected)
    qtbot.waitUntil(
        lambda: dialog.path_labels["game"].text() == "TR:ui.d.settings.path_valid",
        timeout=1000,
    )
    assert dialog.path_labels["game"].text() == "TR:ui.d.settings.path_valid"
    assert calls[0] == "TR:ui.d.settings.browse"


def test_settings_path_status_debounce_discards_stale_and_reports_errors(
    qtbot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """防抖代次丢弃旧结果，路径探测异常显示失败而非绿色通过。"""
    facade = _Facade(tmp_path)
    context = _Context(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    qtbot.waitUntil(
        lambda: dialog.path_labels["game"].text() == "TR:ui.d.settings.path_valid",
        timeout=1000,
    )
    deferred: list[tuple[str, Any, dict[str, Any]]] = []

    def defer_job(key, work, **callbacks):
        deferred.append((key, work, callbacks))
        return True

    def observe_directory(path: Path) -> bool:
        if path.name == "latest-path":
            raise PermissionError("network path unavailable")
        return True

    monkeypatch.setattr(context, "run_job", defer_job)
    monkeypatch.setattr(Path, "is_dir", observe_directory)
    dialog.game_path_edit.setText("first-path")
    qtbot.waitUntil(lambda: len(deferred) == 1, timeout=1000)
    dialog.game_path_edit.setText("latest-path")
    qtbot.waitUntil(lambda: len(deferred) == 2, timeout=1000)

    _first_key, first_work, first_callbacks = deferred[0]
    first_callbacks["on_success"](first_work(_JobContext()))
    assert dialog.path_labels["game"].text() == "TR:ui.d.settings.path_checking"

    _latest_key, latest_work, latest_callbacks = deferred[1]
    latest_callbacks["on_success"](latest_work(_JobContext()))
    assert dialog.path_labels["game"].text() == "TR:ui.d.settings.path_error"
    assert "network path unavailable" in dialog.path_labels["game"].toolTip()


def _make_import_dialog(
    qtbot,
    facade: _Facade,
    *,
    overwrite_confirm=None,
) -> tuple[ImportDialog, _Context]:
    context = _Context(facade)
    dialog = ImportDialog(
        context,
        Path("source.zip"),
        overwrite_confirm=overwrite_confirm,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.wait(10)
    return dialog, context


def test_import_dialog_previews_and_commits_safe_target(
    qtbot,
    tmp_path: Path,
) -> None:
    """预检只读，清晰目标才允许提交导入。"""
    facade = _Facade(tmp_path)
    dialog, context = _make_import_dialog(qtbot, facade)

    assert facade.inspect_calls
    assert dialog.target_edit.text() == "safe_mod"
    assert dialog.import_button.isEnabled()
    dialog.import_button.click()

    assert len(facade.import_calls) == 1
    assert facade.import_calls[0]["target_name"] == "safe_mod"
    assert facade.import_calls[0]["overwrite"] is False
    assert context.jobs[-1] == ("import.commit", True)


def test_import_dialog_requires_explicit_adoption_of_suggested_target(
    qtbot,
    tmp_path: Path,
) -> None:
    """服务要求确认时必须先勾选建议目录，再执行导入。"""
    facade = _Facade(tmp_path)
    facade.inspect_result = facade._preview(
        tmp_path,
        target_name_confirmed=False,
    )
    dialog, _context = _make_import_dialog(qtbot, facade)

    assert dialog.confirmation_check is not None
    assert dialog.confirmation_check.isVisible()
    assert dialog.import_button.isEnabled() is False
    dialog.confirmation_check.setChecked(True)
    assert dialog.import_button.isEnabled()
    dialog.import_button.click()

    assert facade.import_calls[0]["target_name"] == "safe_mod"


def test_import_dialog_requires_overwrite_confirmation(
    qtbot,
    tmp_path: Path,
) -> None:
    """已有目标只有确认后才向服务传 overwrite=True。"""
    facade = _Facade(tmp_path)
    facade.inspect_result = facade._preview(tmp_path, target_exists=True)
    dialog, _context = _make_import_dialog(
        qtbot,
        facade,
        overwrite_confirm=lambda: True,
    )

    dialog.import_button.click()

    assert facade.import_calls[0]["overwrite"] is True


def test_import_dialog_disables_real_write_while_game_runs(
    qtbot,
    tmp_path: Path,
) -> None:
    """进程运行态下预检可显示，但提交按钮保持禁用。"""
    facade = _Facade(tmp_path)
    facade.state = replace(
        facade.state,
        process_status=ProcessStatus(running=True, pid=4321),
    )
    dialog, _context = _make_import_dialog(qtbot, facade)

    assert dialog.preview is not None
    assert dialog.import_button.isEnabled() is False
    assert dialog.status_label.text() == "TR:ui.d.import.process_locked"


def test_import_dialog_retranslate_preserves_preview_target_and_job_count(
    qtbot,
    tmp_path: Path,
) -> None:
    """Import 语言切换不重跑预检，也不丢已展示预览。"""
    facade = _Facade(tmp_path)
    dialog, context = _make_import_dialog(qtbot, facade)
    inspect_count = len(facade.inspect_calls)
    job_count = len(context.jobs)

    context.language_changed.emit()

    assert dialog.preview is not None
    assert dialog.target_edit.text() == "safe_mod"
    assert len(facade.inspect_calls) == inspect_count
    assert len(context.jobs) == job_count


def test_import_dialog_retranslate_updates_existing_status_and_summary(
    qtbot,
    tmp_path: Path,
) -> None:
    """语言热切换更新已显示的动态状态和摘要，不重新预检。"""
    facade = _Facade(tmp_path)
    dialog, context = _make_import_dialog(qtbot, facade)
    inspect_count = len(facade.inspect_calls)

    context.translation_prefix = "EN"
    context.language_changed.emit()

    assert dialog.status_label.text() == "EN:ui.d.import.ready"
    assert dialog.summary_label.text().startswith("EN:ui.d.import.summary")
    assert len(facade.inspect_calls) == inspect_count


def test_import_dialog_busy_changes_disable_real_import(qtbot, tmp_path: Path) -> None:
    """其它变更任务开始后立即禁用真实导入，结束后恢复。"""
    facade = _Facade(tmp_path)
    dialog, context = _make_import_dialog(qtbot, facade)
    assert dialog.import_button.isEnabled()

    context.busy = True
    context.busy_changed.emit(True)
    assert dialog.import_button.isEnabled() is False

    context.busy = False
    context.busy_changed.emit(False)
    assert dialog.import_button.isEnabled()


def test_import_dialog_propagates_cancel_and_error_without_success(
    qtbot,
    tmp_path: Path,
) -> None:
    """取消结果与预检错误都不得显示成功。"""
    facade = _Facade(tmp_path)
    facade.import_result = replace(
        facade._import_result(tmp_path),
        target_path=None,
        cancelled=True,
    )
    dialog, _context = _make_import_dialog(qtbot, facade)
    dialog.import_button.click()
    assert dialog.status_label.text() == "TR:ui.d.import.cancelled"

    failing = _Facade(tmp_path)
    failing.inspect_result = RuntimeError("fixture import failure")
    error_dialog, _ = _make_import_dialog(qtbot, failing)
    assert error_dialog.status_label.text().startswith("TR:ui.d.import.error")
