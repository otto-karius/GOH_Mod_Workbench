"""v1.1.0 隐藏 UI 缺陷防回归专项测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMainWindow, QStatusBar

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ConflictSeverity,
    ModRecord,
    ModRef,
    ModSource,
    ProcessStatus,
    ProfileInfo,
    UiSettings,
    VersionCompat,
    VfsConflict,
)
from goh_mm.i18n.translator import Translator
from goh_mm.services.config_service import ConfigService
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.pages.mods_page import ModsPage
from goh_mm.ui.widgets.mod_list_view import ModListDelegate, ModListView
from goh_mm.ui.widgets.toast import Toast


class _MiniFacade:
    def __init__(self, state: WorkbenchState, root: Path) -> None:
        self.state = state
        self.app_paths = type("Paths", (), {"thumbs_cache_dir": root / "thumbs"})()
        self.config_service = ConfigService(root / "config.json")
        self.poll_returns: list[ProcessStatus] = [
            state.process_status or ProcessStatus(running=False)
        ]

    def poll_process_status(self) -> ProcessStatus:
        status = self.poll_returns[0]
        self.state = replace(self.state, process_status=status)
        return status


def _base_state(
    root: Path,
    *,
    records: tuple[ModRecord, ...] = (),
    active_refs: tuple[ModRef, ...] = (),
    dirty: bool = False,
) -> WorkbenchState:
    entries = tuple(ActiveEntry(ref.options_token(0), ref, None, 0, False) for ref in active_refs)
    saved_tokens = tuple(entry.token for entry in entries) if not dirty else ()
    return WorkbenchState(
        revision=3,
        config=replace(AppConfig.default(), ui=replace(UiSettings(), show_thumbnails=False)),
        catalogue=CatalogueState(
            status="ready",
            records=records,
            diagnostics=(),
            profiles=(
                ProfileInfo("offline", root / "options.set", "Offline", False, 1.0, "1.069.0"),
            ),
            game_root=root,
            workshop_root=root,
            docs_root=root,
            game_version="1.069.0",
            scanned_at=1,
            revision=1,
            build_id=None,
        ),
        active=ActiveState(
            status="ready",
            profile_id="offline",
            options_path=root / "options.set",
            saved_tokens=saved_tokens,
            draft_entries=entries if not dirty else (),
            duplicate_saved_tokens=(),
            duplicate_draft_tokens=(),
            dependencies=None,
            dirty=dirty,
            loaded_at=1,
            revision=1,
        ),
        index=IndexState.empty(),
        conflicts=ConflictState.empty(),
        presets=(),
        issues=(),
        process_status=ProcessStatus(running=False),
        refreshed_at=1,
    )


def test_process_poll_unchanged_never_broadcasts_state_or_resets_model(
    qtbot,
    tmp_path: Path,
) -> None:
    """2 秒进程轮询当进程状态未变时，禁止广播 state_changed 或触发模型 reset。"""
    record = ModRecord(
        ref=ModRef(ModSource.LOCAL, "alpha"),
        folder_path=tmp_path / "alpha",
        display_name="alpha",
        raw_name="alpha",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )
    state = _base_state(tmp_path, records=(record,), active_refs=(record.ref,))
    facade = _MiniFacade(state, tmp_path)
    context = UiContext(cast(Any, facade), Translator(language="zh_CN"))
    view = ModListView(context, active=True)
    qtbot.addWidget(view)
    view.set_state(state)

    state_events: list[WorkbenchState] = []
    process_events: list[object] = []
    resets: list[bool] = []
    context.state_changed.connect(state_events.append)
    context.process_status_changed.connect(process_events.append)
    view.model_impl.modelAboutToBeReset.connect(lambda: resets.append(True))

    try:
        # 1. 状态未变时调用 poll_process_now：静默完成，不触发任何信号或重绘
        assert context.poll_process_now()
        qtbot.waitUntil(lambda: not context.tasks.is_running("process.poll"), timeout=3000)
        assert state_events == []
        assert process_events == []
        assert resets == []

        # 2. 状态真实变化时：仅发 process_status_changed，绝不发全站 state_changed 或重置列表
        facade.poll_returns[0] = ProcessStatus(running=True, pid=9999)
        assert context.poll_process_now()
        qtbot.waitUntil(lambda: bool(process_events), timeout=3000)
        assert state_events == []
        assert resets == []
        assert cast(ProcessStatus, process_events[0]).pid == 9999
    finally:
        context.shutdown()
        context.tasks.wait_for_done(3000)


def test_clearing_active_mods_still_allows_apply_to_vanilla(qtbot, tmp_path: Path) -> None:
    """清空所有已启用模组后，必须依然允许点击应用以写回纯净原版 options.set。"""
    state = _base_state(tmp_path, records=(), active_refs=(), dirty=True)
    facade = _MiniFacade(state, tmp_path)
    context = UiContext(cast(Any, facade), Translator(language="zh_CN"))
    page = ModsPage(context)
    qtbot.addWidget(page)
    try:
        page.set_state(state)
        assert page._can_apply() is True
        assert page.apply_button.isEnabled() is True
    finally:
        context.shutdown()
        context.tasks.wait_for_done(3000)


def test_right_click_on_row_badges_never_triggers_left_click_actions(
    qtbot,
    tmp_path: Path,
) -> None:
    """右键点击列表行内角标和上移按钮时只弹菜单，不得误触发左键跳转或排序。"""
    first = ModRecord(
        ref=ModRef(ModSource.WORKSHOP, "3843004374"),
        folder_path=tmp_path / "3843004374",
        display_name="Workshop Alpha",
        raw_name="Workshop Alpha",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )
    conflict = VfsConflict(
        vfs_path="set/test.set",
        severity=ConflictSeverity.CRITICAL,
        category="critical_global",
        reason="fixture",
        winner=first.ref,
        losers=(),
        overrides_vanilla=False,
    )
    state = replace(
        _base_state(tmp_path, records=(first,), active_refs=(first.ref,)),
        conflicts=ConflictState(
            status="ready",
            profile_id="offline",
            revision=3,
            conflicts=(conflict,),
            summary=ConflictSummary(critical=1, high=0, medium=0, low=0, total=1),
            severity_filter=None,
            analyzed_at=1,
            stale=False,
        ),
    )
    facade = _MiniFacade(state, tmp_path)
    context = UiContext(cast(Any, facade), Translator(language="zh_CN"))
    view = ModListView(context, active=True)
    qtbot.addWidget(view)
    view.resize(460, 140)
    view.show()
    view.set_state(state)
    try:
        delegate = cast(ModListDelegate, view.itemDelegate())
        index = view.model_impl.index(0, 0)
        option = view._delegate_option(delegate, index)
        badge_rect = delegate.conflict_badge_rect(option, index)
        up_rect, down_rect = delegate.move_button_rects(option, index)

        conflicts_hits: list[ModRef] = []
        move_hits: list[tuple[ModRef, int]] = []
        view.conflicts_requested.connect(conflicts_hits.append)
        view.move_requested.connect(lambda ref, delta: move_hits.append((ref, delta)))

        for pos in (badge_rect.center(), up_rect.center(), down_rect.center()):
            QTest.mouseClick(view.viewport(), Qt.MouseButton.RightButton, pos=pos)

        assert conflicts_hits == []
        assert move_hits == []
    finally:
        context.shutdown()
        context.tasks.wait_for_done(3000)


def test_toast_positions_above_status_bar_and_settings_path_property_refreshes(
    qtbot,
    tmp_path: Path,
) -> None:
    """Toast 悬浮在状态栏上方不遮挡正文；设置页路径校验写入并刷新 pathState。"""
    window = QMainWindow()
    qtbot.addWidget(window)
    bar = QStatusBar(window)
    window.setStatusBar(bar)
    window.resize(900, 600)
    window.show()
    toast = Toast(window)
    toast.show_message("操作完成", duration_ms=0)
    qtbot.wait(10)
    assert toast.isVisible()
    assert toast.geometry().bottom() <= bar.geometry().top()

    valid_dir = tmp_path / "valid_game"
    valid_dir.mkdir()
    state = _base_state(tmp_path)
    facade = _MiniFacade(state, tmp_path)
    context = UiContext(cast(Any, facade), Translator(language="zh_CN"))
    dialog = SettingsDialog(
        context,
        path_validator=lambda _paths: (),
    )
    qtbot.addWidget(dialog)
    try:
        dialog._path_statuses["game"] = "valid"
        dialog._path_statuses["workshop"] = "invalid"
        dialog._path_statuses["docs"] = "error"
        dialog._path_status_errors["docs"] = "访问受限"
        dialog._render_path_statuses()
        assert dialog.path_labels["game"].property("pathState") == "valid"
        assert dialog.path_edits["game"].property("pathState") == "valid"
        assert dialog.path_labels["workshop"].property("pathState") == "invalid"
        assert dialog.path_edits["workshop"].property("pathState") == "invalid"
        assert dialog.path_labels["docs"].property("pathState") == "error"
        assert dialog.path_edits["docs"].property("pathState") == "error"
        assert "访问受限" in dialog.path_labels["docs"].toolTip()
    finally:
        dialog.close()
        context.shutdown()
        context.tasks.wait_for_done(3000)
        assert window.pos() != QPoint(-99999, -99999)
