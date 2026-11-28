"""MainWindow 骨架、快捷键、状态和显式启动测试。"""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import qtawesome as qta
from PySide6.QtCore import QMimeData, QObject, QPointF, Qt, QUrl, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import QDialog, QWidget

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import (
    AppConfig,
    ModRecord,
    ModRef,
    ModSource,
    PresetRecord,
    ProcessStatus,
    ProfileInfo,
    SteamDiscoveryResult,
    SteamManifestInfo,
    VersionCompat,
)
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.i18n.translator import Translator
from goh_mm.ui.context import UiContext
from goh_mm.ui.main_window import MainWindow
from goh_mm.ui.theme import CLEAN_LIGHT_TOKENS, TACTICAL_DARK_TOKENS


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
        self.busy = False
        self.translation_prefix = "TR"
        self._tokens = TACTICAL_DARK_TOKENS
        self.jobs: list[tuple[str, bool]] = []
        self.process_poll_interval: int | None = None

    @property
    def state(self) -> WorkbenchState:
        return self.facade.state

    @property
    def tokens(self):
        return self._tokens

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
        self.sync_state()
        if on_finished is not None:
            on_finished("success")
        return True

    def sync_state(self) -> None:
        self.state_changed.emit(self.facade.state)

    def cancel_job(self, key: str) -> None:
        del key

    def set_language(self, language: str) -> None:
        del language
        self.language_changed.emit()

    def set_theme(self, theme: str) -> None:
        self._tokens = CLEAN_LIGHT_TOKENS if theme == "clean_light" else TACTICAL_DARK_TOKENS
        self.theme_changed.emit()

    def request_navigation(self, page: str, payload: object = None) -> None:
        self.navigate.emit(page, payload)

    def start_process_polling(self, *, interval_ms: int = 2000, immediate: bool = True) -> None:
        self.process_poll_interval = interval_ms
        if immediate:
            self.poll_process_now()

    def poll_process_now(self) -> bool:
        return self.run_job(
            "process.poll",
            lambda _job: self.facade.poll_process_status(),
        )

    def shutdown(self) -> None:
        return None


def _record(source: ModSource, mod_id: str) -> ModRecord:
    ref = ModRef(source, mod_id)
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixture") / mod_id,
        display_name=mod_id,
        raw_name=mod_id,
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )


def _app_paths(tmp_path: Path) -> AppPaths:
    data_dir = tmp_path / "app-data"
    return AppPaths(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        vfs_index_file=data_dir / "vfs_index.sqlite3",
        snapshots_dir=data_dir / "snapshots",
        thumbs_cache_dir=data_dir / "thumbs_cache",
        logs_dir=data_dir / "logs",
        portable=False,
    )


class _SlowDiscovery:
    """在真实 refresh 前阻塞，模拟超过几何防抖窗口的全盘发现。"""

    def __init__(self, environment: SimpleNamespace) -> None:
        self.environment = environment
        self.started = threading.Event()
        self.release = threading.Event()

    def discover(self) -> SteamDiscoveryResult:
        self.started.set()
        if not self.release.wait(3):
            raise TimeoutError("测试未释放慢 refresh。")
        profiles = tuple(
            ProfileInfo(
                profile_id=options_path.parent.name,
                options_path=options_path,
                nickname=None,
                online=options_path.parent.name.isdigit(),
                modified_at=options_path.stat().st_mtime,
                game_version="1.069.0",
            )
            for options_path in sorted(
                (self.environment.docs_root / "profiles").glob("*/options.set"),
                key=lambda path: path.parent.name.casefold(),
            )
        )
        return SteamDiscoveryResult(
            steam_root=self.environment.root / "steam",
            library_root=self.environment.library_root,
            game_root=self.environment.game_root,
            docs_root=self.environment.docs_root,
            workshop_path=self.environment.workshop_root,
            manifest=SteamManifestInfo(
                install_dir=self.environment.game_root,
                build_id="fixture-build",
                language="english",
                game_directory_name=self.environment.game_root.name,
            ),
            profiles=profiles,
            active_profile_id="offline",
            game_version="1.069.0",
            game_language_directory="default",
            workshop_items=(),
        )

    def discover_profiles(
        self,
        docs_root: Path,
        nicknames: dict[str, str] | None = None,
    ) -> tuple[ProfileInfo, ...]:
        del nicknames
        return tuple(
            ProfileInfo(
                profile_id=options_path.parent.name,
                options_path=options_path,
                nickname=None,
                online=options_path.parent.name.isdigit(),
                modified_at=options_path.stat().st_mtime,
                game_version="1.069.0",
            )
            for options_path in sorted(
                (docs_root / "profiles").glob("*/options.set"),
                key=lambda path: path.parent.name.casefold(),
            )
        )

    def parse_workshop_metadata(self, workshop_root: Path):
        del workshop_root
        return ()

    def discover_game_version(self, game_root: Path, docs_root: Path) -> str:
        del game_root, docs_root
        return "1.069.0"


def _state(
    *,
    dirty: bool = False,
    process: ProcessStatus | None = None,
    build_id: str | None = "fixture-build",
) -> WorkbenchState:
    effective_process = process or ProcessStatus(running=False)
    config = AppConfig.default()
    local_ref = ModRef(ModSource.LOCAL, "local_mod")
    profiles = (
        ProfileInfo(
            profile_id="offline",
            options_path=Path("C:/fixture/offline/options.set"),
            nickname=None,
            online=False,
            modified_at=1.0,
            game_version="1.069.0",
        ),
        ProfileInfo(
            profile_id="123",
            options_path=Path("C:/fixture/123/options.set"),
            nickname="player",
            online=True,
            modified_at=2.0,
            game_version="1.069.0",
        ),
    )
    catalogue = CatalogueState(
        status="ready",
        records=(
            _record(ModSource.LOCAL, "local_mod"),
            _record(ModSource.WORKSHOP, "123456"),
        ),
        diagnostics=(),
        profiles=profiles,
        game_root=Path("C:/fixture/game"),
        workshop_root=Path("C:/fixture/workshop"),
        docs_root=Path("C:/fixture/docs"),
        game_version="1.069.0",
        scanned_at=1,
        revision=1,
        build_id=build_id,
    )
    active = ActiveState(
        status="ready",
        profile_id="offline",
        options_path=Path("C:/fixture/offline/options.set"),
        saved_tokens=(),
        draft_entries=(
            (
                ActiveEntry(
                    token=local_ref.options_token(0),
                    ref=local_ref,
                    record=catalogue.records[0],
                    patch_id=0,
                    missing=False,
                ),
            )
            if dirty
            else ()
        ),
        duplicate_saved_tokens=(),
        duplicate_draft_tokens=(),
        dependencies=None,
        dirty=dirty,
        loaded_at=1,
        revision=1,
    )
    conflicts = ConflictState(
        status="ready",
        profile_id="offline",
        revision=1,
        conflicts=(),
        summary=ConflictSummary(0, 0, 0, 0, 0),
        severity_filter=None,
        analyzed_at=1,
        stale=False,
    )
    return WorkbenchState(
        revision=1,
        config=config,
        catalogue=catalogue,
        active=active,
        index=IndexState.empty(),
        conflicts=conflicts,
        presets=(PresetRecord("preset", ()),),
        issues=(),
        process_status=effective_process,
        refreshed_at=1,
    )


class _Facade:
    def __init__(self, state: WorkbenchState) -> None:
        self.state = state
        self.app_paths = SimpleNamespace(
            thumbs_cache_dir=Path("C:/fixture/thumbs"),
        )
        self.refresh_calls = 0
        self.poll_calls = 0
        self.apply_calls = 0
        self.discard_calls = 0
        self.launch_calls: list[dict[str, Any]] = []
        self.selected_profiles: list[str] = []
        self.update_settings_calls: list[dict[str, Any]] = []
        self.geometry_calls: list[tuple[int, int, int, int]] = []

    def refresh(self):
        self.refresh_calls += 1
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def poll_process_status(self) -> ProcessStatus:
        self.poll_calls += 1
        return self.state.process_status or ProcessStatus(running=False)

    def apply_active(self):
        self.apply_calls += 1
        self.state = replace(
            self.state,
            active=replace(self.state.active, dirty=False),
        )
        return SimpleNamespace(changed=True)

    def discard_draft(self):
        self.discard_calls += 1
        self.state = replace(
            self.state,
            active=replace(
                self.state.active,
                draft_entries=(),
                dirty=False,
            ),
        )
        return self.state

    def select_profile(self, profile_id: str):
        self.selected_profiles.append(profile_id)
        self.state = replace(
            self.state,
            active=replace(self.state.active, profile_id=profile_id),
        )
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def launch(self, **kwargs: Any):
        self.launch_calls.append(kwargs)
        return SimpleNamespace(request=SimpleNamespace(target="fixture"))

    def update_settings(self, **kwargs: Any) -> WorkbenchState:
        self.update_settings_calls.append(kwargs)
        ui = kwargs.get("ui", self.state.config.ui)
        self.state = replace(
            self.state,
            config=replace(self.state.config, ui=ui),
        )
        return self.state

    def update_window_geometry(
        self,
        geometry: tuple[int, int, int, int],
    ) -> WorkbenchState:
        self.geometry_calls.append(geometry)
        self.state = replace(
            self.state,
            config=replace(
                self.state.config,
                ui=replace(self.state.config.ui, window_geometry=geometry),
            ),
        )
        return self.state


class _Page(QWidget):
    def __init__(self, context: _Context, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.states: list[WorkbenchState] = []
        self.activations = 0
        self.focus_search_calls = 0
        self.focus_active_calls = 0
        self.apply_calls = 0
        self.clear_calls = 0
        self.retranslate_calls = 0
        self.context.state_changed.connect(self.set_state)
        self.context.language_changed.connect(self.retranslate_ui)
        self.set_state(context.state)
        self.retranslate_ui()

    def set_state(self, state: WorkbenchState) -> None:
        self.states.append(state)

    def retranslate_ui(self) -> None:
        self.retranslate_calls += 1

    def on_activated(self) -> None:
        self.activations += 1

    def handle_navigation(self, payload: object) -> None:
        del payload

    def focus_search(self) -> None:
        self.focus_search_calls += 1

    def focus_active(self) -> None:
        self.focus_active_calls += 1

    def apply_active(self) -> None:
        self.apply_calls += 1

    def clear_active(self) -> None:
        self.clear_calls += 1


class _Toast(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.messages: list[tuple[str, bool]] = []

    def show_message(
        self,
        text: str,
        *,
        error: bool = False,
        duration_ms: int = 4000,
    ) -> None:
        del duration_ms
        self.messages.append((text, error))


class _ImportDialog(QDialog):
    def __init__(
        self,
        context: _Context,
        source: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.source = source


class _SettingsDialogForTest(QDialog):
    developer_mode_preview_changed = Signal(bool)

    def __init__(
        self,
        context: _Context,
        parent: QWidget | None,
        during_exec,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.during_exec = during_exec

    def exec(self) -> int:
        self.during_exec()
        return 1


def _window(
    qtbot,
    state: WorkbenchState,
    *,
    unsaved_choice=None,
    launch_dirty_choice=None,
    settings_factory=None,
) -> tuple[MainWindow, _Facade, _Context, dict[str, _Page]]:
    facade = _Facade(state)
    context = _Context(facade)
    pages = {
        key: _Page(context) for key in ("mods", "conflicts", "saves", "diagnostics", "workbench")
    }
    factories = {key: (lambda _context, _parent, page=page: page) for key, page in pages.items()}
    imported: list[Path] = []

    def import_factory(_context, source: Path, parent: QWidget) -> QDialog:
        imported.append(source)
        return _ImportDialog(_context, source, parent)

    window = MainWindow(
        context,
        page_factories=factories,
        import_factory=import_factory,
        toast_factory=_Toast,
        unsaved_choice=unsaved_choice,
        launch_dirty_choice=launch_dirty_choice,
        settings_factory=settings_factory,
    )
    window._test_imported_sources = imported
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(10)
    return window, facade, context, pages


def test_main_window_skeleton_startup_refresh_status_and_process_timer(
    qtbot,
) -> None:
    window, facade, context, pages = _window(qtbot, _state())

    assert window.minimumWidth() == 1180
    assert window.minimumHeight() == 740
    assert window.width() == 1380
    assert window.height() == 860
    assert window.nav.count() == 4
    assert window.brand_icon.pixmap() is not None
    assert not window.brand_icon.pixmap().isNull()
    assert window.brand_label.text() == "TR:app.title"
    assert window.brand_credit.text() == "TR:branding.credit"
    assert window.brand_credit.objectName() == "Secondary"
    assert all(
        window.nav.item(row).data(Qt.ItemDataRole.UserRole) not in {"settings", "workbench"}
        for row in range(window.nav.count())
    )
    assert window.sponsor_button.objectName() == "sponsorButton"
    assert window.settings_button.objectName() == "settingsButton"
    assert context.process_poll_interval == 2000
    assert facade.refresh_calls >= 1
    assert facade.poll_calls >= 1
    assert window.process_label.text() == "TR:process.idle"
    assert pages["mods"].states
    assert "TR:ui.d.main.status_summary" in window.status_label.text()
    assert "critical=0,high=0,medium=0,low=0" in window.status_label.text()


def test_version_tooltip_contains_game_path_and_manifest_build_id(qtbot) -> None:
    """版本 tooltip 从冻结 State 穿透游戏目录和 Steam manifest BuildID。"""
    window, facade, context, _pages = _window(
        qtbot,
        _state(build_id="400750-build-fixture"),
    )

    tooltip = window.version_label.toolTip()
    assert str(Path("C:/fixture/game")) in tooltip
    assert "400750-build-fixture" in tooltip

    context.translation_prefix = "EN"
    context.language_changed.emit()
    assert window.version_label.toolTip().startswith("EN:ui.d.main.version_source_detail")
    assert "400750-build-fixture" in window.version_label.toolTip()

    facade.state = _state(build_id=None)
    context.state_changed.emit(facade.state)
    assert "EN:common.unknown" in window.version_label.toolTip()


def test_running_game_shows_pid_and_full_write_lock_banner(qtbot) -> None:
    """游戏运行时顶栏保留 PID，并显示可先保存预设的完整写锁引导。"""
    window, facade, context, _pages = _window(
        qtbot,
        _state(process=ProcessStatus(running=True, pid=4321)),
    )

    assert "4321" in window.process_label.text()
    assert window.write_lock_banner.isVisible()
    assert window.write_lock_banner.text() == "TR:process.write_locked"
    assert TACTICAL_DARK_TOKENS.status_critical in window.write_lock_banner.styleSheet()
    assert window.launch_button.isEnabled() is False

    facade.state = _state(process=ProcessStatus(running=False))
    context.state_changed.emit(facade.state)
    assert window.write_lock_banner.isVisible() is False


def test_default_page_assembly_with_real_context_and_translator(qtbot) -> None:
    """真实 UiContext、Translator、五页和共享 widgets 能完成无副作用装配。"""
    facade = _Facade(_state())
    context = UiContext(facade, Translator(language="zh_CN"))
    window = MainWindow(context)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: facade.refresh_calls >= 1, timeout=3000)
    qtbot.waitUntil(lambda: facade.poll_calls >= 1, timeout=3000)

    assert window.stack.count() == 4
    assert window.nav.count() == 4
    assert window.windowTitle().startswith("GOH Mod Workbench")
    context.shutdown()


def test_navigation_qtawesome_icons_rebuild_from_current_theme_tokens(
    qtbot,
    monkeypatch: Any,
) -> None:
    """暗浅主题切换时重建导航图标，并只使用当前 ThemeTokens 颜色。"""
    original_icon = qta.icon
    calls: list[tuple[str, dict[str, Any]]] = []

    def capture_icon(name: str, *args: Any, **kwargs: Any):
        calls.append((name, dict(kwargs)))
        return original_icon(name, *args, **kwargs)

    monkeypatch.setattr(qta, "icon", capture_icon)
    window, _facade, context, _pages = _window(qtbot, _state())
    dark_keys = tuple(window.nav.item(row).icon().cacheKey() for row in range(window.nav.count()))
    calls.clear()

    context.set_theme("clean_light")

    light_keys = tuple(window.nav.item(row).icon().cacheKey() for row in range(window.nav.count()))
    assert dark_keys != light_keys
    assert len(calls) == window.nav.count() + 6
    nav_calls = calls[: window.nav.count()]
    launch_calls = calls[window.nav.count() : window.nav.count() + 2]
    share_call, sponsor_call, settings_call, theme_call = calls[-4], calls[-3], calls[-2], calls[-1]
    assert {values["color"] for _name, values in nav_calls} == {CLEAN_LIGHT_TOKENS.text_secondary}
    assert {values["color"] for _name, values in launch_calls} == {CLEAN_LIGHT_TOKENS.on_accent}
    assert share_call[0] == "fa5s.share-alt"
    assert share_call[1]["color"] == CLEAN_LIGHT_TOKENS.text_secondary
    assert sponsor_call[0] == "fa5s.heart"
    assert settings_call[1]["color"] == CLEAN_LIGHT_TOKENS.text_secondary
    assert theme_call[1]["color"] == CLEAN_LIGHT_TOKENS.text_secondary


def test_window_geometry_is_persisted_by_background_worker(qtbot) -> None:
    window, facade, context, _pages = _window(qtbot, _state())
    window.resize(1210, 780)

    qtbot.waitUntil(lambda: bool(facade.geometry_calls), timeout=2000)

    assert context.jobs[-1] == ("window.geometry", True)
    geometry = facade.geometry_calls[-1]
    assert geometry[2] == 1210
    assert geometry[3] == 780


def test_slow_refresh_and_resize_do_not_report_stale_geometry_revision(
    qtbot,
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
    monkeypatch,
) -> None:
    """慢 refresh 越过几何防抖窗口后，几何 metadata 合并不制造 revision 错误。"""
    discovery = _SlowDiscovery(isolated_goh_environment)
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=ProcessGuard(process_probe=lambda: ()),
        discovery=discovery,
    )
    geometry_started = threading.Event()
    geometry_release = threading.Event()
    geometry_saved = threading.Event()
    original_update_geometry = facade.update_window_geometry

    def blocked_update_geometry(
        geometry: tuple[int, int, int, int],
    ) -> WorkbenchState:
        geometry_started.set()
        if not geometry_release.wait(3):
            raise TimeoutError("测试未释放几何写入。")
        result = original_update_geometry(geometry)
        geometry_saved.set()
        return result

    monkeypatch.setattr(
        facade,
        "update_window_geometry",
        blocked_update_geometry,
    )
    context = UiContext(facade, Translator(language="zh_CN"))
    errors: list[str] = []
    finished: list[tuple[str, str]] = []
    context.error.connect(errors.append)
    context.job_finished.connect(
        lambda key, status: finished.append((key, status)),
    )
    pages = {
        key: _Page(context) for key in ("mods", "conflicts", "saves", "diagnostics", "workbench")
    }
    factories = {key: (lambda _context, _parent, page=page: page) for key, page in pages.items()}
    window = MainWindow(
        context,
        page_factories=factories,
        toast_factory=_Toast,
        unsaved_choice=lambda: "discard",
    )
    qtbot.addWidget(window)
    window.show()
    try:
        qtbot.waitUntil(discovery.started.is_set, timeout=2000)
        window.resize(1210, 780)
        qtbot.waitUntil(geometry_started.is_set, timeout=2000)
        assert facade.state.revision == 0
        geometry_release.set()
        qtbot.waitUntil(geometry_saved.is_set, timeout=2000)
        discovery.release.set()
        qtbot.waitUntil(
            lambda: {
                "window.geometry",
                "window.refresh",
            }.issubset({key for key, _status in finished}),
            timeout=4000,
        )
    finally:
        discovery.release.set()
        geometry_release.set()
        context.shutdown()
        assert context.tasks.wait_for_done(3000)
        window.close()

    assert errors == []
    assert facade.state.catalogue.status == "ready"
    geometry = facade.state.config.ui.window_geometry
    assert geometry is not None
    assert geometry[2:] == (1210, 780)


def test_process_lock_disables_launch_without_workbench_page(qtbot) -> None:
    window, facade, context, _pages = _window(qtbot, _state())
    assert window.nav.count() == 4
    facade.state = _state(process=ProcessStatus(running=True, pid=4321))
    context.state_changed.emit(facade.state)
    assert window.launch_button.isEnabled() is False


def test_process_state_updates_preserve_pending_launch_controls(qtbot) -> None:
    """两秒进程轮询同步状态时不得覆盖用户尚未使用的启动选择。"""
    window, facade, context, _pages = _window(qtbot, _state())
    window.launch_mode_combo.setCurrentIndex(window.launch_mode_combo.findData("exe"))
    window.extra_args_edit.setText('-windowed "fixture value"')
    window.no_mods_check.setChecked(True)
    window.safe_check.setChecked(True)
    updated_process = ProcessStatus(running=False)
    facade.state = replace(facade.state, process_status=updated_process)

    context.state_changed.emit(facade.state)

    assert window.launch_mode_combo.currentData() == "exe"
    assert window.extra_args_edit.text() == '-windowed "fixture value"'
    assert window.no_mods_check.isChecked() is True
    assert window.safe_check.isChecked() is True


def test_status_bar_does_not_show_stale_conflict_counts_as_current(qtbot) -> None:
    """草稿 revision 过期后必须显示未分析，不得把旧摘要继续当当前结果。"""
    state = _state()
    stale_state = replace(
        state,
        conflicts=replace(state.conflicts, stale=True),
    )
    window, _facade, _context, _pages = _window(qtbot, stale_state)

    assert "TR:ui.d.main.conflicts_stale" in window.status_label.text()
    assert "TR:ui.d.main.conflicts:" not in window.status_label.text()


def test_language_signal_retranslates_each_page_only_once(qtbot) -> None:
    """页面自行监听语言信号，MainWindow 不再集中重复调用。"""
    window, _facade, context, pages = _window(qtbot, _state())
    baseline = {key: page.retranslate_calls for key, page in pages.items()}

    context.language_changed.emit()

    assert {key: page.retranslate_calls - baseline[key] for key, page in pages.items()} == {
        key: 1 for key in pages
    }
    assert window.nav.item(0).text() == "TR:nav.mods"


def test_brand_credit_is_identical_in_both_languages(qtbot) -> None:
    """品牌署名在中英文切换后保持同一可读文本。"""
    window, _facade, context, _pages = _window(qtbot, _state())
    assert window.brand_credit.text() == "TR:branding.credit"

    context.translation_prefix = "EN"
    context.language_changed.emit()

    assert window.brand_credit.text() == "EN:branding.credit"
    assert Translator(language="zh_CN").text("branding.credit") == "by Otto Karius"
    assert Translator(language="en_US").text("branding.credit") == "by Otto Karius"


def test_global_shortcuts_delegate_to_mods_page(qtbot) -> None:
    window, _facade, _context, pages = _window(qtbot, _state())
    mods = pages["mods"]
    window.activateWindow()
    qtbot.keyClick(window, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(window, Qt.Key.Key_L, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(window, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier)
    qtbot.keyClick(
        window,
        Qt.Key.Key_C,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
    )

    assert mods.focus_search_calls == 1
    assert mods.focus_active_calls == 1
    assert mods.apply_calls == 1
    assert mods.clear_calls == 1


def test_launch_requires_explicit_click_and_dirty_save(qtbot) -> None:
    window, facade, _context, _pages = _window(
        qtbot,
        _state(dirty=True),
        launch_dirty_choice=lambda: "save",
    )
    assert facade.launch_calls == []

    window.launch_button.click()

    assert facade.apply_calls == 1
    assert len(facade.launch_calls) == 1
    assert facade.launch_calls[0]["mode"] == "steam"
    assert facade.launch_calls[0]["no_mods"] is False


def test_launch_forwards_exe_mode_arguments_and_safe_flags(qtbot) -> None:
    """显式启动把 EXE 模式、原始参数字符串和安全选项完整传给 Facade。"""
    window, facade, _context, _pages = _window(qtbot, _state())
    window.launch_mode_combo.setCurrentIndex(window.launch_mode_combo.findData("exe"))
    window.extra_args_edit.setText('-windowed "fixture value"')
    window.no_mods_check.setChecked(True)
    window.safe_check.setChecked(True)

    window.launch_button.click()

    assert facade.launch_calls == [
        {
            "mode": "exe",
            "no_mods": True,
            "safe": True,
            "extra_args": '-windowed "fixture value"',
        }
    ]


def test_drop_opens_import_dialog_with_local_source(qtbot, tmp_path: Path) -> None:
    window, _facade, _context, _pages = _window(qtbot, _state())
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(tmp_path))])
    event = QDropEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    window.dropEvent(event)

    assert window._test_imported_sources == [tmp_path]


def test_drop_does_not_probe_local_path_type_on_the_gui_thread(
    qtbot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """拖放入口只传递本地 URL，类型判断由后台 ImportDialog 完成。"""

    def forbidden_probe(_path: Path) -> bool:
        raise AssertionError("拖放 GUI 回调不得同步探测路径类型")

    monkeypatch.setattr(Path, "is_dir", forbidden_probe)
    window, _facade, _context, _pages = _window(qtbot, _state())
    source = tmp_path / "unclassified-source.bin"
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source))])
    event = QDropEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    window.dropEvent(event)

    assert window._test_imported_sources == [source]


def test_drag_enter_move_leave_and_drop_update_focus_border(
    qtbot,
    tmp_path: Path,
) -> None:
    """主窗拖放落点通过动态属性和 2px border_focus 明确反馈。"""
    window, _facade, context, _pages = _window(qtbot, _state())
    source = tmp_path / "drag-source.zip"
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source))])
    enter = QDragEnterEvent(
        QPointF(10, 10),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )

    window.dragEnterEvent(enter)

    assert enter.isAccepted()
    assert window.centralWidget().property("dropActive") is True
    assert "2px" in window.centralWidget().styleSheet()
    assert TACTICAL_DARK_TOKENS.border_focus in window.centralWidget().styleSheet()

    move = QDragMoveEvent(
        QPointF(20, 20),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dragMoveEvent(move)
    assert move.isAccepted()
    assert window.centralWidget().property("dropActive") is True

    context.set_theme("clean_light")
    assert CLEAN_LIGHT_TOKENS.border_focus in window.centralWidget().styleSheet()

    window.dragLeaveEvent(QDragLeaveEvent())
    assert window.centralWidget().property("dropActive") is False
    assert CLEAN_LIGHT_TOKENS.border_focus not in window.centralWidget().styleSheet()

    window.dragEnterEvent(enter)
    drop = QDropEvent(
        QPointF(20, 20),
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    window.dropEvent(drop)
    assert drop.isAccepted()
    assert window.centralWidget().property("dropActive") is False
    assert window._test_imported_sources == [source]


def test_close_while_busy_hides_then_finishes_after_idle(qtbot) -> None:
    window, _facade, context, _pages = _window(qtbot, _state())
    context.busy = True
    context.busy_changed.emit(True)

    assert window.close() is False
    assert window.isVisible() is False
    context.busy = False
    context.busy_changed.emit(False)
    qtbot.wait(10)

    assert window._pending_close is False
    assert window.isVisible() is False


def test_main_window_title_has_no_duplicate_suffix_and_ctrl_s_is_page_scoped(
    qtbot,
    monkeypatch,
) -> None:
    """标题不出现相同文本双拼且受控不叠加 Qt DisplayName 后缀；非模组页按 Ctrl+S 不误触发。"""
    window, _facade, context, pages = _window(qtbot, _state())
    assert window.windowTitle().count("TR:app.title") == 1
    assert "TR:app.title · TR:app.title" not in window.windowTitle()
    monkeypatch.setattr(
        context,
        "tr",
        lambda key, **_kwargs: "GOH Mod Workbench" if key in {"app.title", "app.subtitle"} else key,
    )
    window.retranslate_ui()
    assert window.windowTitle() == "GOH Mod Workbench"
    window.nav.setCurrentRow(1)
    qtbot.wait(10)
    mods_page = pages["mods"]
    mods_page.apply_calls = 0
    window.apply_shortcut.activated.emit()
    assert mods_page.apply_calls == 0
