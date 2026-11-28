"""低完整性下外部打开回退、主窗预警横幅及设置页路径光标位置回归测试。"""

from __future__ import annotations

import errno
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from goh_mm.application.state import (
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import AppConfig, ProcessStatus
from goh_mm.core.windows_security import ProcessIntegrity
from goh_mm.i18n.translator import Translator
from goh_mm.ui.context import UiContext
from goh_mm.ui.desktop_opener import DesktopOpener
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.main_window import MainWindow
from tests.ui.test_main_window import _Facade as _MainFacade
from tests.ui.test_main_window import _Page as _MainPage
from tests.ui.test_main_window import _state as _main_state
from tests.ui.test_main_window import _Toast as _MainToast
from tests.ui.test_settings_import import _Context as _SettingsContext
from tests.ui.test_settings_import import _Facade as _SettingsFacade


def test_workshop_skips_steam_uri_under_low_integrity_and_notifies(qtbot, tmp_path: Path) -> None:
    """低完整性进程下应主动跳过 steam:// 以免触发 Steam 致命错误，回退到浏览器并提示。"""
    del qtbot
    started: list[str] = []
    opener = DesktopOpener(
        startfile_fn=started.append,
        qt_open_fn=lambda _url: False,
        integrity_fn=lambda: ProcessIntegrity(level="low", rid=0x1000),
        is_windows=True,
    )

    result = opener.open_workshop_page("3843004374", prefer_steam=True)
    assert result.ok is True
    assert result.used_fallback is True
    assert result.error == "low_integrity_blocked_steam"
    assert started == ["https://steamcommunity.com/sharedfiles/filedetails/?id=3843004374"]

    state = WorkbenchState(
        revision=1,
        config=AppConfig.default(),
        catalogue=CatalogueState.empty(),
        active=ActiveState.empty(),
        index=IndexState.empty(),
        conflicts=ConflictState.empty(),
        presets=(),
        issues=(),
        process_status=ProcessStatus(running=False),
        refreshed_at=1,
    )
    facade = SimpleNamespace(
        state=state,
        app_paths=SimpleNamespace(thumbs_cache_dir=tmp_path / "thumbs"),
    )
    context = UiContext(
        facade,  # type: ignore[arg-type]
        Translator(language="zh_CN"),
        opener=opener,
    )
    notices: list[str] = []
    context.notice.connect(notices.append)
    try:
        ctx_result = context.open_workshop("3843004374")
        assert ctx_result.ok is True
        assert any("低完整性" in item for item in notices)
    finally:
        context.shutdown()
        context.tasks.wait_for_done(3000)


def test_local_directory_falls_back_to_explorer_and_explains_winerror5(
    qtbot,
    tmp_path: Path,
) -> None:
    """startfile 遇到 WinError 5 时回退至 explorer.exe；全部失败时附带中文权限诊断。"""
    del qtbot
    target = tmp_path / "local_mod"
    target.mkdir()
    explorer_calls: list[str] = []

    def _deny_startfile(_target: str) -> None:
        raise PermissionError(errno.EACCES, "[WinError 5] 拒绝访问。")

    opener_ok = DesktopOpener(
        startfile_fn=_deny_startfile,
        explorer_fn=explorer_calls.append,
        qt_open_fn=lambda _url: False,
        integrity_fn=lambda: ProcessIntegrity(level="low", rid=0x1000),
        is_windows=True,
    )
    ok_result = opener_ok.open_local_directory(target)
    assert ok_result.ok is True
    assert explorer_calls == [str(target.resolve())]

    def _deny_explorer(_target: str) -> None:
        raise PermissionError(errno.EACCES, "explorer blocked")

    opener_fail = DesktopOpener(
        startfile_fn=_deny_startfile,
        explorer_fn=_deny_explorer,
        qt_open_fn=lambda _url: False,
        integrity_fn=lambda: ProcessIntegrity(level="low", rid=0x1000),
        is_windows=True,
    )
    fail_result = opener_fail.open_local_directory(target)
    assert fail_result.ok is False
    assert fail_result.error is not None
    assert "低完整性模式" in fail_result.error


def test_main_window_integrity_banner_visibility_copy_and_navigation(qtbot, tmp_path: Path) -> None:
    """低完整性状态下主窗口显示警示横幅，支持一键复制 icacls 修复命令与跳转诊断页。"""
    translator = Translator(language="zh_CN")

    class _RealTrContext(UiContext):
        def start_process_polling(
            self, *, interval_ms: int = 2000, immediate: bool = False
        ) -> None:
            del interval_ms, immediate

    def _build_window(
        level: str, rid: int
    ) -> tuple[MainWindow, _RealTrContext, list[tuple[str, object]], list[str]]:
        state = _main_state()
        facade = _MainFacade(state)
        facade.app_paths = SimpleNamespace(
            thumbs_cache_dir=tmp_path / "thumbs",
            data_dir=tmp_path / "portable" / "data",
            portable=True,
        )
        ctx = _RealTrContext(facade, translator)  # type: ignore[arg-type]
        nav_calls: list[tuple[str, object]] = []
        notices: list[str] = []
        ctx.navigate.connect(lambda page, payload: nav_calls.append((page, payload)))
        ctx.notice.connect(notices.append)
        pages = {
            key: _MainPage(ctx)  # type: ignore[arg-type]
            for key in ("mods", "conflicts", "saves", "diagnostics", "workbench")
        }
        factories = {key: (lambda _c, _p, page=page: page) for key, page in pages.items()}
        win = MainWindow(
            ctx,
            page_factories=factories,
            toast_factory=_MainToast,
            integrity_fn=lambda: ProcessIntegrity(level=level, rid=rid),  # type: ignore[arg-type]
        )
        qtbot.addWidget(win)
        win.show()
        qtbot.wait(10)
        return win, ctx, nav_calls, notices

    win_low, ctx_low, nav_calls, notices = _build_window("low", 0x1000)
    try:
        assert win_low.integrity_banner.isVisible() is True
        assert "低完整性" in win_low.integrity_label.text()

        win_low.integrity_copy_button.click()
        clipboard = QApplication.clipboard()
        assert clipboard is not None
        assert "icacls" in clipboard.text()
        assert str(tmp_path / "portable") in clipboard.text()
        assert notices

        win_low.integrity_diag_button.click()
        assert nav_calls
        assert nav_calls[-1][0] == "diagnostics"
    finally:
        ctx_low.shutdown()
        ctx_low.tasks.wait_for_done(3000)

    win_med, ctx_med, _, _ = _build_window("medium", 0x2000)
    try:
        assert win_med.integrity_banner.isVisible() is False
    finally:
        ctx_med.shutdown()
        ctx_med.tasks.wait_for_done(3000)


def test_settings_dialog_resets_long_path_cursor_to_zero(qtbot, tmp_path: Path) -> None:
    """设置页回填及自动探测超长路径后，输入框光标必须在最左侧以显示盘符。"""
    long_base = "C:/VeryLongDirectoryNameForVerification/" + "SubFolderLevel/" * 8
    facade = _SettingsFacade(tmp_path)
    long_paths = replace(
        facade.state.config.paths,
        game_path=Path(long_base + "Call to Arms - Gates of Hell"),
        workshop_path=Path(long_base + "steamapps/workshop/content/400750"),
        docs_path=Path(long_base + "Documents/My Games/gates of hell"),
    )
    facade.state = replace(
        facade.state,
        config=replace(facade.state.config, paths=long_paths),
    )
    context = _SettingsContext(facade)
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    dialog.show()

    assert dialog.game_path_edit.cursorPosition() == 0
    assert dialog.workshop_path_edit.cursorPosition() == 0
    assert dialog.docs_path_edit.cursorPosition() == 0

    dialog.game_path_edit.setCursorPosition(len(dialog.game_path_edit.text()))
    dialog._apply_detected_paths(
        SimpleNamespace(
            game_path=long_base + "DetectedGame",
            workshop_path=long_base + "DetectedWorkshop",
            docs_path=long_base + "DetectedDocs",
            active_profile_id=None,
        )  # type: ignore[arg-type]
    )
    assert dialog.game_path_edit.cursorPosition() == 0
    assert dialog.workshop_path_edit.cursorPosition() == 0
    assert dialog.docs_path_edit.cursorPosition() == 0
