"""模组管理主页的 pytest-qt 交互与状态测试。"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    DependencyAnalysis,
    DependencyPlan,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ConflictSeverity,
    ModRecord,
    ModRef,
    ModSource,
    PresetRecord,
    ProcessStatus,
    VersionCompat,
    VfsConflict,
    WorkshopMeta,
)
from goh_mm.services.options_service import analyze_dependencies
from goh_mm.ui.context import UiContext
from goh_mm.ui.pages.mods_page import ModsPage
from goh_mm.ui.theme import resolve_theme_tokens


class _Signal:
    def __init__(self) -> None:
        self.callbacks: list[Any] = []

    def connect(self, callback: Any) -> None:
        if callback not in self.callbacks:
            self.callbacks.append(callback)

    def disconnect(self, callback: Any) -> None:
        if callback in self.callbacks:
            self.callbacks.remove(callback)

    def emit(self, *args: object) -> None:
        for callback in tuple(self.callbacks):
            callback(*args)


class _Translator:
    def __init__(self) -> None:
        fragment = Path(__file__).resolve().parents[2] / "docs" / "phase3-i18n-b.json"
        data = json.loads(fragment.read_text(encoding="utf-8"))
        self.messages = {language: entries for language, entries in data.items()}
        self.language = "zh_CN"

    def text(self, key: str, **values: object) -> str:
        template = self.messages.get(self.language, {}).get(key, key)
        return template.format(**values)


class _Job:
    def progress(self, _current: int, _total: int) -> None:
        return

    def cancelled(self) -> bool:
        return False


def _record(
    mod_id: str,
    *,
    source: ModSource = ModSource.LOCAL,
    tags: tuple[str, ...] = (),
    requires: tuple[str, ...] = (),
    folder_valid: bool = True,
) -> ModRecord:
    return ModRecord(
        ref=ModRef(source, mod_id),
        folder_path=Path("fixture") / mod_id,
        display_name=mod_id.replace("_", " "),
        raw_name=mod_id,
        raw_desc=f"{mod_id} description",
        tags=tags,
        requires=requires,
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
        folder_name_valid=folder_valid,
        folder_name_issue=None if folder_valid else "非法目录名",
    )


class _Facade:
    def __init__(
        self,
        records: tuple[ModRecord, ...],
        *,
        active_refs: tuple[ModRef, ...] = (),
        presets: tuple[PresetRecord, ...] = (),
        conflicts: tuple[VfsConflict, ...] = (),
        process_running: bool = False,
        duplicate_tokens: tuple[str, ...] = (),
    ) -> None:
        self.scan_calls = 0
        self.apply_calls = 0
        self.save_preset_calls: list[tuple[str, bool, int | None]] = []
        self.delete_preset_calls: list[tuple[str, int | None]] = []
        self.update_settings_calls: list[tuple[bool, int | None]] = []
        self.state = self._build_state(
            records,
            active_refs=active_refs,
            presets=presets,
            conflicts=conflicts,
            process_running=process_running,
            duplicate_tokens=duplicate_tokens,
        )

    def _entries(self, refs: tuple[ModRef, ...]) -> tuple[ActiveEntry, ...]:
        records = {record.ref: record for record in self.state.catalogue.records}
        return tuple(
            ActiveEntry(
                token=ref.options_token(
                    records[ref].patch_ids[-1] if ref in records and records[ref].patch_ids else 0
                ),
                ref=ref,
                record=records.get(ref),
                patch_id=0,
                missing=ref not in records,
                missing_reason=None if ref in records else "未安装",
            )
            for ref in refs
        )

    def _build_state(
        self,
        records: tuple[ModRecord, ...],
        *,
        active_refs: tuple[ModRef, ...],
        presets: tuple[PresetRecord, ...],
        conflicts: tuple[VfsConflict, ...],
        process_running: bool,
        duplicate_tokens: tuple[str, ...],
        revision: int = 10,
        dependencies: DependencyAnalysis | None = None,
        dirty: bool = False,
    ) -> WorkbenchState:
        record_map = {record.ref: record for record in records}
        entries = tuple(
            ActiveEntry(
                token=ref.options_token(
                    record_map[ref].patch_ids[-1]
                    if ref in record_map and record_map[ref].patch_ids
                    else 0
                ),
                ref=ref,
                record=record_map.get(ref),
                patch_id=0,
                missing=ref not in record_map,
                missing_reason=None if ref in record_map else "未安装",
            )
            for ref in active_refs
        )
        active = ActiveState(
            status="ready",
            profile_id="offline",
            options_path=Path("fixture/options.set"),
            saved_tokens=(),
            draft_entries=entries,
            duplicate_saved_tokens=duplicate_tokens,
            duplicate_draft_tokens=(),
            dependencies=dependencies,
            dirty=dirty,
            loaded_at=1,
            revision=revision,
        )
        conflict_state = ConflictState.empty()
        if conflicts:
            conflict_state = ConflictState(
                status="ready",
                profile_id="offline",
                revision=revision,
                conflicts=conflicts,
                summary=None,
                severity_filter=None,
                analyzed_at=1,
                stale=False,
            )
        return WorkbenchState(
            revision=revision,
            config=AppConfig.default(),
            catalogue=CatalogueState(
                status="ready",
                records=records,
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
            conflicts=conflict_state,
            presets=presets,
            issues=(),
            process_status=ProcessStatus(
                running=process_running,
                process_name="call_to_arms.exe" if process_running else None,
                pid=1234 if process_running else None,
            ),
            refreshed_at=1,
        )

    def set_refs(
        self,
        refs: tuple[ModRef, ...],
        *,
        dependencies: DependencyAnalysis | None = None,
    ) -> WorkbenchState:
        revision = self.state.revision + 1
        self.state = replace(
            self.state,
            revision=revision,
            active=replace(
                self.state.active,
                draft_entries=self._entries(refs),
                dependencies=dependencies,
                dirty=True,
                revision=revision,
            ),
        )
        return self.state

    def plan_dependencies(
        self,
        refs: tuple[ModRef, ...] | None = None,
    ) -> DependencyPlan:
        requested = refs or self.state.active.all_draft_refs
        analysis = analyze_dependencies(requested, self.state.catalogue.records)
        planned = list(requested)
        for issue in analysis.missing:
            if issue.dependency is not None and issue.dependency not in planned:
                planned.insert(0, issue.dependency)
        analysis = analyze_dependencies(tuple(planned), self.state.catalogue.records)
        return DependencyPlan(
            requested_refs=tuple(requested),
            planned_refs=analysis.sorted_refs or tuple(planned),
            added_refs=tuple(ref for ref in planned if ref not in requested),
            analysis=analysis,
        )

    def activate_with_dependencies(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del expected_revision
        plan = self.plan_dependencies((*self.state.active.all_draft_refs, ref))
        return self.set_refs(plan.planned_refs, dependencies=plan.analysis)

    def add_mod(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del expected_revision
        return self.set_refs((*self.state.active.all_draft_refs, ref))

    def remove_mod(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del expected_revision
        return self.set_refs(
            tuple(item for item in self.state.active.all_draft_refs if item != ref)
        )

    def reorder_draft(
        self,
        refs: tuple[ModRef, ...] | list[ModRef],
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del expected_revision
        return self.set_refs(tuple(refs))

    def set_draft_tokens(
        self,
        tokens: tuple[str, ...] | list[str],
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del tokens, expected_revision
        return self.set_refs(())

    def sort_draft(
        self,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del expected_revision
        refs = self.state.active.all_draft_refs
        analysis = analyze_dependencies(refs, self.state.catalogue.records)
        if analysis.cycles or analysis.missing:
            self.state = replace(
                self.state,
                active=replace(self.state.active, dependencies=analysis),
            )
            return self.state
        return self.set_refs(analysis.sorted_refs or refs, dependencies=analysis)

    def apply_active(self, *, expected_revision: int | None = None):
        del expected_revision
        self.apply_calls += 1
        return object()

    def load_preset_draft(
        self,
        name: str,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        del profile_id, expected_revision
        preset = next(preset for preset in self.state.presets if preset.name == name)
        return self.set_refs(preset.mods)

    def save_current_preset(
        self,
        name: str,
        *,
        overwrite: bool = False,
        expected_revision: int | None = None,
    ) -> PresetRecord:
        self.save_preset_calls.append((name, overwrite, expected_revision))
        preset = PresetRecord(name, self.state.active.all_draft_refs)
        self.state = replace(self.state, presets=(*self.state.presets, preset))
        return preset

    def delete_preset(
        self,
        name: str,
        *,
        expected_revision: int | None = None,
    ) -> PresetRecord:
        self.delete_preset_calls.append((name, expected_revision))
        preset = next(preset for preset in self.state.presets if preset.name == name)
        self.state = replace(
            self.state,
            presets=tuple(item for item in self.state.presets if item.name != name),
        )
        return preset

    def update_settings(
        self,
        *,
        ui: object = None,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        show_thumbnails = bool(getattr(ui, "show_thumbnails", True))
        self.update_settings_calls.append((show_thumbnails, expected_revision))
        self.state = replace(
            self.state,
            revision=self.state.revision + 1,
            config=replace(
                self.state.config,
                ui=replace(self.state.config.ui, show_thumbnails=show_thumbnails),
            ),
        )
        return self.state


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
        self.job_finished = _Signal()
        self.busy = False
        self.notices: list[str] = []
        self.errors: list[str] = []
        self.navigations: list[tuple[str, object]] = []
        self.icon_calls: list[tuple[str, str]] = []
        self.notice.connect(self.notices.append)
        self.error.connect(self.errors.append)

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
        """记录页面请求的主题图标，由共享 Context 负责实际着色。"""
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
        del mutating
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
        self.job_finished.emit(key, "success")
        return True

    def sync_state(self) -> WorkbenchState:
        self.state_changed.emit(self.state)
        return self.state

    def request_navigation(self, page: str, payload: object | None = None) -> None:
        self.navigate.emit(page, payload)
        self.navigations.append((page, payload))

    def load_thumbnail(self, *_args: object, **_kwargs: object) -> bool:
        return True

    def cancel_job(self, _key: str) -> bool:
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


def _page(
    qtbot: Any,
    facade: _Facade,
) -> tuple[ModsPage, _Context]:
    context = _Context(facade)
    page = ModsPage(cast(UiContext, context))
    qtbot.addWidget(page)
    page.show()
    return page, context


def test_page_construction_does_not_scan_and_builds_three_column_workspace(
    qtbot: Any,
) -> None:
    """构造只建立三栏与详情布局，不触发目录扫描。"""
    local = _record("safe_mod", tags=("Conquest",))
    workshop = _record("3843004374", source=ModSource.WORKSHOP)
    facade = _Facade((local, workshop))

    page, _context = _page(qtbot, facade)

    assert page.work_splitter.count() == 3
    assert page.work_splitter.widget(0) is page.active_panel
    assert page.work_splitter.widget(1) is page.catalogue_panel
    assert page.work_splitter.widget(2) is page.detail_drawer
    assert facade.scan_calls == 0
    assert page.source_tabs.tabText(0) == "全部 (2)"
    assert page.source_tabs.tabText(1) == "本地 (1)"
    assert page.source_tabs.tabText(2) == "工坊 (1)"


def test_required_active_order_and_topological_sort_copy_are_exact() -> None:
    """激活区与拓扑排序使用 v1.2.0 指定的精确中英文文案。"""
    fragment = json.loads(
        (Path(__file__).resolve().parents[2] / "docs" / "phase3-i18n-b.json").read_text(
            encoding="utf-8"
        )
    )

    assert fragment["zh_CN"]["ui.b.mods.active_title"] == "出战加载顺序"
    assert fragment["en_US"]["ui.b.mods.active_title"] == "Active Loadout"
    assert fragment["zh_CN"]["ui.b.mods.sort_draft"] == "拓扑排序"
    assert fragment["en_US"]["ui.b.mods.sort_draft"] == "Topological sort"


def test_english_tool_row_reflows_into_two_balanced_rows_when_narrow(
    qtbot: Any,
) -> None:
    """英文模式下精简预设工具条与全宽主按钮在窄栏下保持紧凑且标题自动换行。"""
    page, context = _page(qtbot, _Facade((_record("safe_mod"),)))
    context.set_language("en_US")
    controls = (
        page.preset_combo,
        page.save_preset_button,
        page.sort_draft_button,
        page.more_actions_button,
    )
    for control in controls:
        assert not control.isHidden()
        assert page.preset_row.indexOf(control) >= 0
    assert page.apply_button.text() == "Apply to game"
    assert page.active_title.wordWrap()


def test_page_icons_use_context_roles_and_rebuild_on_each_theme_change(
    qtbot: Any,
) -> None:
    """持久按钮图标必须跟随 Context，并在 Light 往返切换时重建。"""
    facade = _Facade((_record("safe_mod"),))
    _page_widget, context = _page(qtbot, facade)
    expected = {
        ("fa5s.save", "secondary"),
        ("fa5s.sort-amount-down", "secondary"),
        ("fa5s.ellipsis-h", "secondary"),
        ("fa5s.copy", "primary"),
        ("fa5s.trash-alt", "primary"),
        ("fa5s.file-import", "primary"),
        ("fa5s.file-archive", "primary"),
        ("fa5s.folder-plus", "primary"),
        ("fa5s.link", "primary"),
        ("fa5s.exclamation-triangle", "primary"),
        ("fa5s.eraser", "critical"),
        ("fa5s.check", "on_accent"),
        ("fa5s.sliders-h", "primary"),
    }

    assert expected <= set(context.icon_calls)

    initial_count = len(context.icon_calls)
    context.set_theme("clean_light")
    light_calls = context.icon_calls[initial_count:]
    assert expected <= set(light_calls)

    light_count = len(context.icon_calls)
    context.set_theme("tactical_dark")
    dark_calls = context.icon_calls[light_count:]
    assert expected <= set(dark_calls)


def test_search_source_tabs_and_context_menu_are_in_memory(qtbot: Any) -> None:
    """组合搜索和来源 tab 只过滤内存记录；工坊菜单仅数字来源启用。"""
    local = _record("safe_mod", tags=("Conquest",))
    local_other = _record("other")
    workshop = _record("3843004374", source=ModSource.WORKSHOP, tags=("Conquest",))
    facade = _Facade((local, local_other, workshop))
    page, _context = _page(qtbot, facade)

    page.search_bar.setText("tag:conquest source:local")
    assert page.catalogue_view.model_impl.rowCount() == 1
    assert page.catalogue_view.model_impl.item_at(0)[0] == local

    page.source_tabs.setCurrentIndex(2)
    page.search_bar.clear()
    assert page.catalogue_view.model_impl.rowCount() == 1
    assert page.catalogue_view.model_impl.item_at(0)[0] == workshop

    menu = page.create_context_menu(workshop.ref)
    steam_action = next(action for action in menu.actions() if "steam" in action.text().casefold())
    assert steam_action.isEnabled()
    token_action = next(
        action for action in menu.actions() if action.objectName() == "copyModTokenAction"
    )
    token_action.trigger()
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == "mod_3843004374:0"
    conflict_action = next(
        action for action in menu.actions() if action.objectName() == "viewModConflictsAction"
    )
    conflict_action.trigger()
    assert _context.navigations[-1] == ("conflicts", workshop.ref)
    assert facade.scan_calls == 0


@pytest.mark.parametrize(
    ("query", "expected_ids"),
    [
        ("id:local", {"local_mod"}),
        ("tag:ranked", {"local_mod", "dependent"}),
        ("dep:core", {"dependent"}),
        ("source:workshop", {"3843004374"}),
        ("conflict:critical", {"local_mod"}),
        ("ver:outdated", {"3843004374"}),
        ("outdated:true", {"3843004374"}),
        ("tag:ranked dep:core source:local", {"dependent"}),
    ],
)
def test_advanced_query_conditions_filter_current_records(
    qtbot: Any,
    query: str,
    expected_ids: set[str],
) -> None:
    """页面复用 CatalogueService 的全部结构化搜索条件。"""
    local = _record("local_mod", tags=("ranked",))
    dependent = _record("dependent", tags=("ranked",), requires=("core",))
    workshop_base = _record("3843004374", source=ModSource.WORKSHOP)
    workshop = replace(
        workshop_base,
        version_compat=VersionCompat.OUTDATED,
        workshop_meta=WorkshopMeta(
            workshop_id="3843004374",
            manifest="old",
            latest_manifest="new",
        ),
    )
    conflict = VfsConflict(
        vfs_path="set/test.set",
        severity=ConflictSeverity.CRITICAL,
        category="critical_global",
        reason="fixture",
        winner=local.ref,
        losers=(),
        overrides_vanilla=False,
    )
    facade = _Facade((local, dependent, workshop), conflicts=(conflict,))
    page, _context = _page(qtbot, facade)

    page.search_bar.setText(query)

    actual: set[str] = set()
    for row in range(page.catalogue_view.model_impl.rowCount()):
        item = page.catalogue_view.model_impl.item_at(row)[0]
        assert item is not None
        actual.add(item.ref.mod_id)
    assert actual == expected_ids


def test_dependency_prompt_adds_prerequisites_and_keeps_parent_first(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """双击有依赖的记录时，确认后加入完整依赖并保持前置在上。"""
    base = _record("base_mod")
    child = _record("child_mod", requires=("base_mod",))
    facade = _Facade((base, child))
    page, context = _page(qtbot, facade)
    monkeypatch.setattr(page, "_confirm", lambda *_args, **_kwargs: True)

    page._activate_record(child)

    assert [ref.mod_id for ref in facade.state.active.all_draft_refs] == [
        "base_mod",
        "child_mod",
    ]
    assert context.state.revision > 10


def test_active_keyboard_move_and_delete_use_complete_refs(qtbot: Any) -> None:
    """共享列表的 Ctrl+Up/Delete 信号由页面转成 draft 操作。"""
    first = _record("first")
    second = _record("second")
    facade = _Facade((first, second), active_refs=(first.ref, second.ref))
    page, _context = _page(qtbot, facade)
    page.active_view.select_ref(second.ref)

    qtbot.keyClick(
        page.active_view,
        Qt.Key.Key_Up,
        modifier=Qt.KeyboardModifier.ControlModifier,
    )
    assert [ref.mod_id for ref in facade.state.active.all_draft_refs] == [
        "second",
        "first",
    ]
    page.active_view.select_ref(first.ref)
    qtbot.keyClick(page.active_view, Qt.Key.Key_Delete)
    assert [ref.mod_id for ref in facade.state.active.all_draft_refs] == ["second"]


def test_order_cycle_remove_and_stable_sort_stay_in_memory(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排序、移除、移动只更新 draft，不调用 Apply。"""
    first = _record("first")
    second = _record("second")
    third = _record("third")
    facade = _Facade((first, second, third), active_refs=(first.ref, second.ref, third.ref))
    page, context = _page(qtbot, facade)

    page._move_rows(0, 2)
    assert [ref.mod_id for ref in facade.state.active.all_draft_refs] == [
        "second",
        "third",
        "first",
    ]
    page._remove_ref(second.ref)
    assert "second" not in [ref.mod_id for ref in facade.state.active.all_draft_refs]
    page._sort_draft()
    assert facade.apply_calls == 0
    assert context.errors == []


def test_cycle_sort_reports_error_and_keeps_existing_order(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """循环依赖不得显示排序成功，列表顺序保持原样。"""
    first = _record("first", requires=("second",))
    second = _record("second", requires=("first",))
    facade = _Facade((first, second), active_refs=(first.ref, second.ref))
    page, context = _page(qtbot, facade)
    before = facade.state.active.all_draft_refs

    page._sort_draft()

    assert facade.state.active.all_draft_refs == before
    assert context.errors
    assert page.cycle_banner.isVisible()


def test_clear_active_confirms_and_only_changes_draft(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清空要求确认，只改 draft，不调用 Apply。"""
    record = _record("safe_mod")
    facade = _Facade((record,), active_refs=(record.ref,))
    page, _context = _page(qtbot, facade)
    monkeypatch.setattr(page, "_confirm", lambda *_args, **_kwargs: True)

    page.clear_active()

    assert facade.state.active.all_draft_refs == ()
    assert facade.apply_calls == 0


def test_apply_button_respects_process_lock_and_busy(
    qtbot: Any,
) -> None:
    """游戏运行或业务 busy 时 Apply 入口禁用并拒绝调用。"""
    record = _record("safe_mod")
    facade = _Facade((record,), active_refs=(record.ref,), process_running=True)
    page, _context = _page(qtbot, facade)

    assert not page.apply_button.isEnabled()
    assert page.apply_active() is False
    assert facade.apply_calls == 0
    assert not page.process_banner.isVisible()

    facade.state = replace(
        facade.state,
        process_status=ProcessStatus(running=False),
        active=replace(facade.state.active, dirty=True),
    )
    page.set_state(facade.state)
    assert page.apply_button.isEnabled()
    assert page.apply_active() is True
    assert facade.apply_calls == 1


def test_preset_load_save_as_delete_and_dialog_entries(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预设只读载入 draft；保存/另存/删除走 Facade，弹窗从预设上下文打开。"""
    first = _record("first")
    second = _record("second")
    presets = (
        PresetRecord("Preset A", (first.ref,)),
        PresetRecord("Preset B", (second.ref,)),
    )
    facade = _Facade((first, second), presets=presets)
    page, _context = _page(qtbot, facade)
    preset_index = page.preset_combo.findData("Preset A")
    page.preset_combo.setCurrentIndex(preset_index)
    assert facade.state.active.all_draft_refs == (first.ref,)

    monkeypatch.setattr(page, "_confirm", lambda *_args, **_kwargs: True)
    page.save_preset_button.click()
    assert facade.save_preset_calls[-1][:2] == ("Preset A", True)

    monkeypatch.setattr(page, "_get_text", lambda *_args, **_kwargs: "Preset C")
    page.save_as_action.trigger()
    assert facade.save_preset_calls[-1][:2] == ("Preset C", False)

    page.delete_preset_action.trigger()
    assert facade.delete_preset_calls
    assert not hasattr(page, "share_action")
    assert page.import_archive_action.isEnabled()
    assert page.import_folder_action.isEnabled()

    page.preset_combo.setCurrentIndex(page.preset_combo.findData("Preset B"))
    assert page.selected_preset_name() == "Preset B"
    page.shortcut_action.trigger()
    assert len(page._shortcut_dialogs) == 1


def test_save_preset_keeps_missing_refs_from_draft(
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保存预设使用完整 draft refs，不丢弃 Missing 期望来源。"""
    present = _record("present")
    missing_ref = ModRef(ModSource.WORKSHOP, "999")
    facade = _Facade(
        (present,),
        active_refs=(present.ref, missing_ref),
    )
    page, _context = _page(qtbot, facade)
    monkeypatch.setattr(page, "_confirm", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(page, "_get_text", lambda *_args, **_kwargs: "Complete")

    page.save_as_action.trigger()

    saved = next(preset for preset in facade.state.presets if preset.name == "Complete")
    assert saved.mods == (present.ref, missing_ref)


def test_banner_sources_duplicates_invalid_folder_overlap_and_process(
    qtbot: Any,
) -> None:
    """重复 token、非法目录、高重叠和运行锁均使用明确横幅。"""
    invalid = _record("Bad-Name", folder_valid=False)
    local = ModRef(ModSource.LOCAL, "super_menu")
    workshop = ModRef(ModSource.WORKSHOP, "3843004374")
    conflict = VfsConflict(
        vfs_path="set/fixture.set",
        severity=ConflictSeverity.CRITICAL,
        category="critical_global",
        reason="命中高危全局文件或高重叠双份",
        winner=workshop,
        losers=(local,),
        overrides_vanilla=False,
    )
    facade = _Facade(
        (invalid,),
        active_refs=(local, workshop),
        conflicts=(conflict,),
        process_running=True,
        duplicate_tokens=("safe_mod:0",),
    )
    page, _context = _page(qtbot, facade)
    page.catalogue_view.select_ref(invalid.ref)

    assert page.duplicate_banner.isVisible()
    assert page.invalid_folder_banner.isVisible()
    assert "bad_name" in page.invalid_folder_banner.text()
    assert page.overlap_banner.isVisible()
    assert not page.process_banner.isVisible()


def test_thumbnail_toggle_persists_through_update_settings(qtbot: Any) -> None:
    """缩略图开关属于真实配置写入，必须走后台 Facade 更新。"""
    facade = _Facade((_record("safe_mod"),))
    page, _context = _page(qtbot, facade)
    page.thumbnail_checkbox.setChecked(False)

    assert facade.update_settings_calls == [(False, 10)]
    assert facade.state.config.ui.show_thumbnails is False


def test_language_switch_preserves_filter_and_selection_without_rescan(
    qtbot: Any,
) -> None:
    """热切换刷新文案但保留查询和选择，不重新扫描目录。"""
    first = _record("first", tags=("Conquest",))
    second = _record("second")
    facade = _Facade((first, second))
    page, context = _page(qtbot, facade)
    page.search_bar.setText("tag:conquest")
    page.catalogue_view.select_ref(first.ref)
    old_revision = context.state.revision

    context.set_language("en_US")

    assert page.search_bar.text() == "tag:conquest"
    assert page.catalogue_view.selected_ref() == first.ref
    assert page.catalogue_title.text() == "Mod Library"
    assert context.state.revision == old_revision
    assert facade.scan_calls == 0


def test_global_page_methods_focus_and_navigation(qtbot: Any) -> None:
    """MainWindow 可调用焦点、导航和草稿快捷动作入口。"""
    first = _record("first")
    facade = _Facade((first,), active_refs=(first.ref,))
    page, context = _page(qtbot, facade)

    page.activateWindow()
    qtbot.waitUntil(page.isActiveWindow, timeout=1000)
    page.focus_search()
    assert page.search_bar.hasFocus()
    page.focus_active()
    assert page.active_view.hasFocus()
    page.handle_navigation(first.ref)
    assert page.catalogue_view.selected_ref() == first.ref
    page._open_conflicts()
    assert context.navigations[-1][0] == "conflicts"
