"""Phase 3 C 组冲突、存档、诊断与开发者页面的 pytest-qt 测试。"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QFileDialog, QGridLayout, QHeaderView, QMessageBox

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    IndexState,
    SnapshotPreview,
    WorkbenchState,
)
from goh_mm.core.constants import LOG_DIAGNOSTIC_RULES
from goh_mm.core.models import (
    AppConfig,
    ConflictSeverity,
    IndexResult,
    LogFinding,
    ModRecord,
    ModRef,
    ModSource,
    OptionsRestoreResult,
    OptionsSnapshot,
    ProcessStatus,
    ProfileInfo,
    SaveModItemStatus,
    SaveModReport,
    VersionCompat,
    VfsConflict,
    VfsDiff,
    VfsDiffSide,
)
from goh_mm.services.diagnostics_models import (
    CacheClearResult,
    CacheInfo,
    CrashEvidence,
    CrashEvidenceLine,
    CrashSaveAssociation,
    DependencyDiagnosticEvidence,
    DiagnosticFinding,
    DiagnosticsReport,
    RenderSettings,
    SaveBindingDifference,
    SaveScanIssue,
    SaveScanResult,
    ThirdPartyFile,
)
from goh_mm.ui.pages.conflicts_page import ConflictsPage
from goh_mm.ui.pages.diagnostics_page import DiagnosticsPage
from goh_mm.ui.pages.saves_page import SavesPage
from goh_mm.ui.theme import CLEAN_LIGHT_TOKENS, TACTICAL_DARK_TOKENS


class _FakeTranslator:
    """使用 C 组 fragment 的真实双语文本。"""

    def __init__(self) -> None:
        path = Path("docs/phase3-i18n-c.json")
        raw = json.loads(path.read_text(encoding="utf-8"))
        self._dictionaries = {"zh_CN": raw["zh_CN"], "en_US": raw["en_US"]}
        self.language = "zh_CN"

    def has_key(self, key: str) -> bool:
        return key in self._dictionaries[self.language]

    def text(self, key: str, **values: Any) -> str:
        template = self._dictionaries[self.language].get(key, key)
        return template.format(**values)


class _FakeContext(QObject):
    """同步执行任务的 UiContext 替身，不启动真实线程或外部程序。"""

    state_changed = Signal(object)
    busy_changed = Signal(bool)
    notice = Signal(str)
    error = Signal(str)
    navigate = Signal(str, object)
    language_changed = Signal()
    theme_changed = Signal()
    job_progress = Signal(str, int, int)
    job_finished = Signal(str, str)

    def __init__(self, facade: _FakeFacade) -> None:
        super().__init__()
        self.facade = facade
        self.translator = _FakeTranslator()
        self.tokens = TACTICAL_DARK_TOKENS
        self.task_calls: list[tuple[str, bool]] = []
        self.navigations: list[tuple[str, object | None]] = []
        self.notices: list[str] = []
        self.errors: list[str] = []
        self.notice.connect(self.notices.append)
        self.error.connect(self.errors.append)
        self.navigate.connect(lambda page, payload: self.navigations.append((page, payload)))

    @property
    def state(self) -> WorkbenchState:
        return self.facade.state

    @property
    def busy(self) -> bool:
        return False

    def tr(self, key: str, **values: Any) -> str:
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
        self.task_calls.append((key, mutating))
        job = SimpleNamespace(
            cancelled=lambda: False,
            raise_if_cancelled=lambda: None,
            progress=lambda current, total: self.job_progress.emit(key, current, total),
        )
        try:
            result = work(job)
        except Exception as exc:
            if on_error is not None:
                on_error(str(exc))
            if on_finished is not None:
                on_finished("error")
            self.job_finished.emit(key, "error")
            return True
        self.sync_state()
        if on_success is not None:
            on_success(result)
        if on_finished is not None:
            on_finished("success")
        self.job_finished.emit(key, "success")
        return True

    def cancel_job(self, key: str) -> bool:
        del key
        return False

    def sync_state(self) -> WorkbenchState:
        self.state_changed.emit(self.facade.state)
        return self.facade.state

    def request_navigation(self, page: str, payload: object | None = None) -> None:
        self.navigate.emit(page, payload)

    def set_language(self, language: str) -> None:
        self.translator.language = language
        self.language_changed.emit()

    def icon(
        self,
        _name: str,
        *,
        color_role: str = "primary",
        **_options: object,
    ) -> QIcon:
        del color_role
        return QIcon()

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


class _FakeFacade:
    """只暴露页面依赖的公开 Facade 方法并记录调用。"""

    def __init__(self, state: WorkbenchState) -> None:
        self.state = state
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.results: dict[str, Any] = {}

    def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args, kwargs))
        if name in self.results:
            return self.results[name]
        return self.state

    def analyze_conflicts(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("analyze_conflicts", *args, **kwargs)

    def reorder_draft(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("reorder_draft", *args, **kwargs)

    def read_diff(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("read_diff", *args, **kwargs)

    def scan_saves(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("scan_saves", *args, **kwargs)

    def list_snapshots(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("list_snapshots", *args, **kwargs)

    def apply_save_order(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("apply_save_order", *args, **kwargs)

    def apply_active(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("apply_active", *args, **kwargs)

    def save_current_preset(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("save_current_preset", *args, **kwargs)

    def preview_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("preview_snapshot", *args, **kwargs)

    def export_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("export_snapshot", *args, **kwargs)

    def restore_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("restore_snapshot", *args, **kwargs)

    def diagnose_log(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("diagnose_log", *args, **kwargs)

    def export_report(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("export_report", *args, **kwargs)

    def clear_shader_cache(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("clear_shader_cache", *args, **kwargs)

    def update_settings(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("update_settings", *args, **kwargs)


def _record(
    mod_id: str,
    *,
    source: ModSource = ModSource.LOCAL,
    name: str | None = None,
) -> ModRecord:
    ref = ModRef(source, mod_id)
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixture") / mod_id,
        display_name=name or mod_id,
        raw_name=name or mod_id,
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )


def _workbench_state(
    tmp_path: Path,
    *,
    records: tuple[ModRecord, ...] | None = None,
    conflicts: tuple[VfsConflict, ...] = (),
    process_running: bool = False,
    revision: int = 5,
) -> WorkbenchState:
    actual_records = records if records is not None else (_record("first"), _record("second"))
    summary = ConflictSummary.from_conflicts(conflicts)
    profile = ProfileInfo(
        profile_id="offline",
        options_path=tmp_path / "profiles" / "offline" / "options.set",
        nickname="Offline",
        online=False,
        modified_at=1.0,
        game_version="1.069.0",
    )
    entries = tuple(
        ActiveEntry(
            token=record.ref.options_token(0),
            ref=record.ref,
            record=record,
            patch_id=0,
            missing=False,
        )
        for record in actual_records
    )
    catalogue = CatalogueState(
        status="ready",
        records=actual_records,
        diagnostics=(),
        profiles=(profile,),
        game_root=tmp_path / "game",
        workshop_root=tmp_path / "workshop",
        docs_root=tmp_path / "docs",
        game_version="1.069.0",
        scanned_at=1,
        revision=revision,
    )
    active = ActiveState(
        status="ready",
        profile_id="offline",
        options_path=profile.options_path,
        saved_tokens=tuple(entry.token for entry in entries),
        draft_entries=entries,
        duplicate_saved_tokens=(),
        duplicate_draft_tokens=(),
        dependencies=None,
        dirty=False,
        loaded_at=1,
        revision=revision,
    )
    index = IndexState(
        status="ready",
        profile_id="offline",
        revision=revision,
        results=(
            IndexResult(
                source_key="vanilla",
                root_path=tmp_path / "game",
                fingerprint="abc",
                entry_count=350_402,
                archive_count=44,
                raw_entry_count=350_402,
                mount_order=(),
                vanilla=True,
                changed=False,
                removed=False,
                indexed_at=1,
                elapsed_ms=1.0,
            ),
        ),
        sources=("vanilla",),
        completed_at=1,
    )
    conflict_state = ConflictState(
        status="ready" if conflicts else "not_analyzed",
        profile_id="offline",
        revision=revision,
        conflicts=conflicts,
        summary=summary if conflicts else None,
        severity_filter=None,
        analyzed_at=1 if conflicts else None,
        stale=False,
    )
    config = AppConfig.default()
    return WorkbenchState(
        revision=revision,
        config=config,
        catalogue=catalogue,
        active=active,
        index=index,
        conflicts=conflict_state,
        presets=(),
        issues=(),
        process_status=ProcessStatus(
            running=process_running,
            process_name="call_to_arms.exe" if process_running else None,
            pid=42 if process_running else None,
        ),
        refreshed_at=1,
    )


def _conflict(
    path: str,
    severity: ConflictSeverity,
    winner: ModRef,
    loser: ModRef,
) -> VfsConflict:
    return VfsConflict(
        vfs_path=path,
        severity=severity,
        category=severity.value,
        reason="fixture",
        winner=winner,
        losers=(loser,),
        overrides_vanilla=True,
        vanilla_source="resource/vanilla.pak",
    )


def _save_report(tmp_path: Path) -> SaveModReport:
    return SaveModReport(
        save_path=tmp_path / "profiles" / "offline" / "campaign" / "fixture.sav",
        save_kind="campaign",
        save_name="fixture",
        game_version="1.069.0",
        timestamp=1_700_000_000,
        army="ger",
        enemy_army="rus",
        region="talvisota",
        difficulty="heroic",
        played_games=2,
        required_tokens=("super_menu:0", "mod_3843004374:0"),
        item_statuses=(
            SaveModItemStatus(
                token="super_menu:0",  # noqa: S106
                status="missing_or_mismatch",
                resolved_ref=None,
                expected_position=0,
                current_position=None,
            ),
            SaveModItemStatus(
                token="mod_3843004374:0",  # noqa: S106
                status="inactive",
                resolved_ref=ModRef(ModSource.WORKSHOP, "3843004374"),
                expected_position=1,
                current_position=None,
            ),
        ),
        overall_status="missing_or_mismatch",
        saveinfo_version=9,
    )


def _diagnostic_report(tmp_path: Path) -> DiagnosticsReport:
    ref = ModRef(ModSource.LOCAL, "first")
    critical = DiagnosticFinding(
        finding=LogFinding(
            level="critical",
            rule_id="dynamic-campaign-crash",
            title="dynamic",
            detail="detail",
            source_file=str(tmp_path / "docs" / "log" / "game.log"),
            line_number=10,
            suspected_mods=(ref,),
            suggestion="suggestion",
        ),
        raw_excerpt="[10:20:30] load_dynamic_campaign",
        certainty="candidate",
        vfs_lookup_status="indexed_match",
        save_association=CrashSaveAssociation(
            status="candidate_differences",
            specific_save_identified=False,
            candidates=(
                SaveBindingDifference(
                    save_path=tmp_path / "profiles/offline/campaign/fixture.sav",
                    save_name="fixture",
                    save_kind="campaign",
                    saveinfo_version=9,
                    required_tokens=("first:0",),
                    active_tokens=("second:0",),
                    ready_tokens=(),
                    order_diff_tokens=(),
                    inactive_tokens=(),
                    missing_or_mismatch_tokens=("first:0",),
                    missing_saved_tokens=("first:0",),
                    extra_active_tokens=("second:0",),
                    order_diff=False,
                    changed_refs=(ref,),
                ),
            ),
            message="candidate",
            baseline_source="options_set",
            baseline_note="note",
        ),
        dependency_evidence=(),
    )
    warning = DiagnosticFinding(
        finding=LogFinding(
            level="warning",
            rule_id="high-antialiasing",
            title="msaa",
            detail="8x",
            source_file=str(tmp_path / "options.set"),
            line_number=4,
            suspected_mods=(),
            suggestion="lower",
        ),
        raw_excerpt='{antialiasing "8x"}',
        certainty="candidate",
        vfs_lookup_status="not_requested",
    )
    noise = DiagnosticFinding(
        finding=LogFinding(
            level="noise",
            rule_id="enumerator-noise",
            title="noise",
            detail="noise",
            source_file=str(tmp_path / "docs" / "log" / "game.log"),
            line_number=2,
            suspected_mods=(),
            suggestion="collapse",
        ),
        raw_excerpt="Enumerator",
        certainty="noise",
        vfs_lookup_status="not_requested",
    )
    crash = CrashEvidence(
        source_file=str(tmp_path / "docs" / "log" / "minidumps" / "new.crash.mdmp.log"),
        start_line=1,
        end_line=4,
        lines=(
            CrashEvidenceLine("exception_marker", 1, "*** Exception ***"),
            CrashEvidenceLine("access_violation", 2, "EXCEPTION_ACCESS_VIOLATION"),
            CrashEvidenceLine("gui_stack", 3, "> gui:test"),
            CrashEvidenceLine("version_header", 4, "CALL TO ARMS - v1.069.0"),
        ),
        raw_excerpt="crash",
    )
    return DiagnosticsReport(
        findings=(critical, warning, noise),
        render_settings=RenderSettings("GPU", "1920x1080", "8x", "fullscreen"),
        cache_info=None,
        third_party_files=(),
        scanned_files=(tmp_path / "docs" / "log" / "game.log",),
        issues=(),
        scanned_at=1,
        crash_evidence=(crash,),
    )


def test_pages_construct_lazily_and_retranslate_without_scanning(
    qtbot: Any, tmp_path: Path
) -> None:
    """构造只建界面；语言热切换更新已有控件且不触发 Facade 读取。"""
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    context = _FakeContext(facade)
    pages = (
        ConflictsPage(context),
        SavesPage(context),
        DiagnosticsPage(context),
    )
    for page in pages:
        qtbot.addWidget(page)

    assert facade.calls == []
    assert pages[0].title.text() == "冲突与 VFS 审计"
    assert pages[0].cards[ConflictSeverity.CRITICAL].value.text() == "—"
    assert pages[0].status.text() == "冲突尚未分析。"
    assert "—" in pages[2].filter_buttons["critical"].text()
    context.set_language("en_US")

    assert pages[0].title.text() == "Conflicts and VFS Audit"
    assert pages[1].title.text() == "Saves and Profile History"
    assert pages[2].title.text() == "Logs and Crash Diagnostics"
    assert facade.calls == []


def test_conflicts_page_filters_matrix_reverses_draft_and_opens_diff(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """冲突页展示摘要/双视角，反转只重排草稿，Diff 通过异步 Facade 打开。"""
    first = _record("first")
    second = _record("second")
    critical = _conflict(
        "set/breed/presets/perks/health.inc",
        ConflictSeverity.CRITICAL,
        second.ref,
        first.ref,
    )
    high = _conflict(
        "set/multiplayer/units/roster_conquest.set",
        ConflictSeverity.HIGH,
        second.ref,
        first.ref,
    )
    state = _workbench_state(
        tmp_path,
        records=(first, second),
        conflicts=(critical, high),
    )
    facade = _FakeFacade(state)
    facade.results["read_diff"] = VfsDiff(
        vfs_path=critical.vfs_path,
        ignore_whitespace=False,
        winner=VfsDiffSide(
            "local::second",
            second.ref,
            critical.vfs_path,
            True,
            False,
            6,
            "resource/test.pak",
            "set/test.set",
            "new",
        ),
        loser=VfsDiffSide(
            "local::first",
            first.ref,
            critical.vfs_path,
            True,
            False,
            3,
            "resource/test.pak",
            "set/test.set",
            "old",
        ),
        vanilla=VfsDiffSide(
            "vanilla",
            None,
            critical.vfs_path,
            True,
            False,
            3,
            "resource/vanilla.pak",
            "set/test.set",
            "base",
        ),
        winner_vs_loser=(),
        winner_vs_vanilla=(),
        loser_vs_vanilla=(),
    )
    context = _FakeContext(facade)
    page = ConflictsPage(context)
    qtbot.addWidget(page)
    monkeypatch.setattr(page, "_start_analysis", lambda: None)

    assert page.file_table.rowCount() == 2
    assert page.cards[ConflictSeverity.CRITICAL].value.text() == "1"
    assert page.baseline.text() == "原版 44 包 / 350,402 条目 · 缓存命中"
    index = page.severity_filter.findData(ConflictSeverity.HIGH)
    page.severity_filter.setCurrentIndex(index)
    assert page.file_table.rowCount() == 1
    page.handle_navigation(first.ref)
    assert page.tabs.currentIndex() == 1
    assert page.mod_combo.currentData() == first.ref

    page.clear_mod_filter()
    assert page.severity_filter.currentData() == ConflictSeverity.HIGH
    page.file_table.selectRow(0)
    page.reverse_button.click()
    reorder = next(call for call in facade.calls if call[0] == "reorder_draft")
    assert tuple(reorder[1][0]) == (second.ref, first.ref)
    assert not any(call[0] == "apply_active" for call in facade.calls)

    page.file_table.selectRow(0)
    page.compare_button.click()
    assert page.last_diff_dialog is not None
    assert page.last_diff_dialog._diff is not None
    page.last_diff_dialog.close()


def test_saves_page_binding_warning_apply_gate_and_snapshot_preview(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存档四态、告警、缺失门槛和快照预览均由真实控件动作触发。"""
    report = _save_report(tmp_path)
    snapshot = OptionsSnapshot(
        snapshot_id="options-123",
        path=tmp_path / "snapshot.set",
        metadata_path=tmp_path / "snapshot.set.json",
        profile_id="offline",
        created_at="2026-11-27T00:00:00+08:00",
        reason="manual",
        mod_count=1,
        sha256="abc",
        notes="fixture note",
    )
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    facade.results["scan_saves"] = SaveScanResult(
        reports=(report,),
        issues=(SaveScanIssue(report.save_path, "invalid_zip", "fixture"),),
    )
    facade.results["list_snapshots"] = (snapshot,)
    facade.results["apply_save_order"] = SimpleNamespace(
        can_apply=False,
        missing_tokens=("super_menu:0",),
        state=state,
        report=report,
        options_written=False,
        message="missing",
    )
    facade.results["preview_snapshot"] = SnapshotPreview(
        snapshot_tokens=("old:0",),
        current_tokens=("new:0",),
        added_tokens=("new:0",),
        removed_tokens=("old:0",),
        order_changed=False,
    )
    context = _FakeContext(facade)
    page = SavesPage(context)
    qtbot.addWidget(page)
    missing_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(page, "_show_missing_dialog", missing_calls.append)

    page.on_activated()
    assert page.save_table.rowCount() == 1
    assert page.snapshot_table.rowCount() == 1
    assert page.snapshot_table.columnCount() == 5
    assert page.snapshot_table.item(0, 2).text() == "fixture note"
    assert page.snapshot_table.item(0, 4).text() == "options-123"
    page.save_table.selectRow(0)
    assert page.token_table.rowCount() == 2
    assert not page.warning_card.isHidden()
    page.apply_save_button.click()
    assert missing_calls == [("super_menu:0",)]
    assert facade.calls[-1][0] == "apply_save_order"
    assert not any(call[0] == "apply_active" for call in facade.calls)

    page.snapshot_table.selectRow(0)
    preview_calls = [call for call in facade.calls if call[0] == "preview_snapshot"]
    assert preview_calls
    assert page.snapshot_preview.topLevelItem(0).text(1) == "old:0"
    assert page.snapshot_preview.topLevelItem(0).text(2) == "new:0"
    assert "恢复只会更新模组列表" in page.snapshot_preview_hint.text()
    facade.results["preview_snapshot"] = SnapshotPreview(
        snapshot_tokens=("same:0",),
        current_tokens=("same:0",),
        added_tokens=(),
        removed_tokens=(),
        order_changed=False,
    )
    page.snapshot_table.clearSelection()
    page.snapshot_table.selectRow(0)
    assert page.snapshot_preview.topLevelItemCount() == 1
    assert page.snapshot_preview.topLevelItem(0).text(1) == "same:0"
    assert page.snapshot_preview.topLevelItem(0).text(2) == "same:0"
    assert "快照与当前加载顺序一致" in page.snapshot_preview_hint.text()

    facade.results["preview_snapshot"] = SnapshotPreview(
        snapshot_tokens=("first:0", "second:0"),
        current_tokens=("second:0", "first:0"),
        added_tokens=(),
        removed_tokens=(),
        order_changed=True,
    )
    page.snapshot_table.clearSelection()
    page.snapshot_table.selectRow(0)
    assert [
        (
            page.snapshot_preview.topLevelItem(row).text(1),
            page.snapshot_preview.topLevelItem(row).text(2),
        )
        for row in range(2)
    ] == [("first:0", "second:0"), ("second:0", "first:0")]
    assert "加载顺序不同" in page.snapshot_preview_hint.text()


def test_saves_navigation_payload_waits_for_lazy_scan_result(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """真实异步顺序下，导航 payload 要等存档扫描完成后才能选中目标。"""
    report = _save_report(tmp_path)
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    facade.results["scan_saves"] = SaveScanResult(reports=(report,), issues=())
    facade.results["list_snapshots"] = ()
    context = _FakeContext(facade)
    page = SavesPage(context)
    qtbot.addWidget(page)

    page.handle_navigation(report.save_path)
    assert page.selected_report() is None
    assert page._pending_save_path == report.save_path
    page.on_activated()
    assert page.selected_report() == report
    assert page._pending_save_path is None
    assert page.tabs.currentIndex() == 0


def test_diagnostics_page_groups_actions_export_and_cache_clear(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    captured_external_urls: list[str],
) -> None:
    """三级分组、噪点折叠、候选导航、脱敏导出与缓存结果均可操作。"""
    report = _diagnostic_report(tmp_path)
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    facade.results["diagnose_log"] = report
    destination = tmp_path / "report.json"
    facade.results["export_report"] = destination
    facade.results["clear_shader_cache"] = CacheClearResult(
        cache_path=tmp_path / "docs/shader_cache",
        backup_path=tmp_path / "backups/cache",
        preserved_paths=(),
        file_count=2,
        total_bytes=10,
        cleared=True,
    )
    context = _FakeContext(facade)
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)

    page.on_activated()
    assert isinstance(page.environment.layout(), QGridLayout)
    assert page.environment.labels["adapter.value"].wordWrap()
    assert page.environment.labels["cache.value"].wordWrap()
    assert page.issues_title.isHidden()
    assert page.issues_list.isHidden()
    assert page.findings_tree.topLevelItemCount() == 3
    assert "3" in page.filter_buttons["actionable"].text()
    assert "2" in page.filter_buttons["critical"].text()
    assert "1" in page.filter_buttons["warning"].text()
    assert "1" in page.filter_buttons["noise"].text()
    assert page.findings_tree.currentItem() is not None
    assert page.findings_tree.topLevelItem(0) is not None

    page.filter_buttons["noise"].click()
    assert page.findings_tree.topLevelItemCount() == 1
    page.filter_buttons["actionable"].click()
    assert page.findings_tree.topLevelItemCount() == 3

    target_row = page.findings_tree.topLevelItem(1)
    assert target_row is not None
    page.findings_tree.setCurrentItem(target_row)
    assert not page.detail_action_button.isHidden()
    page.detail_action_button.click()
    assert context.navigations[-1][0] == "saves"
    assert context.navigations[-1][1] is None

    (tmp_path / "docs" / "log").mkdir(parents=True, exist_ok=True)
    page.open_log_button.click()
    assert captured_external_urls
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(destination), ""),
    )
    page.export_button.click()
    assert any(call[0] == "export_report" for call in facade.calls)

    monkeypatch.setattr(QMessageBox, "exec", lambda box: 0)
    monkeypatch.setattr(
        QMessageBox,
        "clickedButton",
        lambda box: next(button for button in box.buttons() if button.text() == "导出完整备份"),
    )
    page.clear_cache_button.click()
    assert any(call[0] == "clear_shader_cache" for call in facade.calls)
    assert any("backups" in notice and "原缓存未改动" in notice for notice in context.notices)

    context.set_language("en_US")
    assert page.title.text() == "Logs and Crash Diagnostics"
    assert page.findings_tree.headerItem().text(0) == "Level"


def test_conflicts_page_summary_matrix_double_click_and_hot_switch_selection(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """冲突摘要、部分索引、矩阵与双击 Diff 都连接到真实页面动作。"""
    first = _record("first")
    second = _record("second")
    conflict = _conflict(
        "set/multiplayer/units/roster_conquest.set",
        ConflictSeverity.HIGH,
        second.ref,
        first.ref,
    )
    state = _workbench_state(tmp_path, records=(first, second), conflicts=(conflict,))
    state = replace(
        state,
        index=replace(state.index, status="partial"),
    )
    facade = _FakeFacade(state)
    facade.results["analyze_conflicts"] = state
    facade.results["read_diff"] = VfsDiff(
        vfs_path=conflict.vfs_path,
        ignore_whitespace=False,
        winner=VfsDiffSide(
            "local::second",
            second.ref,
            conflict.vfs_path,
            True,
            False,
            6,
            "resource/dlc1.pak",
            conflict.vfs_path,
            "new",
        ),
        loser=VfsDiffSide(
            "local::first",
            first.ref,
            conflict.vfs_path,
            True,
            False,
            3,
            "resource/dlc1.pak",
            conflict.vfs_path,
            "old",
        ),
        vanilla=VfsDiffSide(
            "vanilla",
            None,
            conflict.vfs_path,
            True,
            False,
            4,
            "resource/vanilla.pak",
            conflict.vfs_path,
            "base",
        ),
        winner_vs_loser=(),
        winner_vs_vanilla=(),
        loser_vs_vanilla=(),
    )
    context = _FakeContext(facade)
    page = ConflictsPage(context)
    qtbot.addWidget(page)

    assert [page.tabs.tabText(index) for index in range(2)] == [
        "按冲突文件",
        "按模组矩阵",
    ]
    assert page.cards[ConflictSeverity.CRITICAL].title.text() == "高危全局"
    assert page.cards[ConflictSeverity.HIGH].title.text() == "征服与核心"
    assert page.cards[ConflictSeverity.MEDIUM].title.text() == "地图与界面"
    assert page.cards[ConflictSeverity.LOW].title.text() == "资源与文本"
    assert context.tokens.status_high in page.cards[ConflictSeverity.HIGH].value.styleSheet()
    context.tokens = CLEAN_LIGHT_TOKENS
    context.theme_changed.emit()
    assert CLEAN_LIGHT_TOKENS.status_high in page.cards[ConflictSeverity.HIGH].value.styleSheet()
    assert "350,402" in page.baseline.text()
    assert "索引不完整" in page.baseline.text()
    header = page.file_table.horizontalHeader()
    assert header.sectionResizeMode(0) == QHeaderView.ResizeMode.ResizeToContents
    assert header.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch
    assert header.sectionResizeMode(3) == QHeaderView.ResizeMode.Stretch
    assert page.file_table.item(0, 1).toolTip() == conflict.vfs_path

    page.handle_navigation(first.ref)
    assert page.covered_by_list.count() == 1
    assert page.covered_by_list.item(0).text() == "second"
    second_index = page.mod_combo.findData(second.ref)
    page.mod_combo.setCurrentIndex(second_index)
    assert page.covers_list.count() == 1
    assert page.covers_list.item(0).text() == "first"
    context.sync_state()
    assert page.mod_combo.currentData() == second.ref

    page.analyze_button.click()
    analysis_call = next(call for call in facade.calls if call[0] == "analyze_conflicts")
    assert analysis_call[2]["severity"] is None
    assert page.severity_filter.currentData() is None
    context.job_progress.emit("ui.c.conflicts.analyze", 2, 4)
    assert page.progress.maximum() == 4
    assert page.progress.value() == 2

    page.file_table.selectRow(0)
    selected = page._selected_conflict()
    analysis_calls = sum(call[0] == "analyze_conflicts" for call in facade.calls)
    context.set_language("en_US")
    assert page.file_table.currentRow() >= 0
    assert page._selected_conflict() == selected
    assert sum(call[0] == "analyze_conflicts" for call in facade.calls) == analysis_calls

    page.file_table.cellDoubleClicked.emit(0, 0)
    assert page.last_diff_dialog is not None
    assert page.last_diff_dialog._diff is not None
    assert page.last_diff_dialog._diff.vfs_path == conflict.vfs_path
    page.last_diff_dialog.close()

    # 点击指标卡应联动筛选并可再次点击取消筛选
    page.cards[ConflictSeverity.CRITICAL].clicked.emit(ConflictSeverity.CRITICAL)
    assert page.severity_filter.currentData() == ConflictSeverity.CRITICAL
    assert page.cards[ConflictSeverity.CRITICAL].property("active") is True
    assert page.file_table.rowCount() == 0
    page.cards[ConflictSeverity.CRITICAL].clicked.emit(ConflictSeverity.CRITICAL)
    assert page.severity_filter.currentData() is None
    assert page.file_table.rowCount() == 1

    # 矩阵视图双击与 first/second 相关的冲突项可直接进 Diff
    page.tabs.setCurrentIndex(1)
    page.mod_combo.setCurrentIndex(page.mod_combo.findData(first.ref))
    assert page.covered_by_list.count() == 1
    page.covered_by_list.itemDoubleClicked.emit(page.covered_by_list.item(0))
    assert page.last_diff_dialog is not None
    assert page.last_diff_dialog._diff is not None
    page.last_diff_dialog.close()


def test_conflicts_reverse_selects_named_loser_and_only_changes_draft(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """多 Loser 冲突必须由用户选中具体被覆盖项后再反转顺序。"""
    first = _record("first")
    third = _record("third")
    second = _record("second")
    conflict = VfsConflict(
        vfs_path="set/shared.set",
        severity=ConflictSeverity.CRITICAL,
        category="critical_global",
        reason="fixture",
        winner=second.ref,
        losers=(first.ref, third.ref),
        overrides_vanilla=True,
        vanilla_source="resource/vanilla.pak",
    )
    state = _workbench_state(
        tmp_path,
        records=(first, third, second),
        conflicts=(conflict,),
    )
    facade = _FakeFacade(state)
    context = _FakeContext(facade)
    page = ConflictsPage(context)
    qtbot.addWidget(page)

    page.file_table.selectRow(0)
    assert "命中高危全局文件" in page.file_table.item(0, 0).toolTip()
    assert page.reverse_loser_combo.count() == 2
    first_index = page.reverse_loser_combo.findData(first.ref)
    page.reverse_loser_combo.setCurrentIndex(first_index)
    assert "first" in page.reverse_button.text()
    assert "second" in page.reverse_button.text()
    page.reverse_button.click()
    reorder = next(call for call in facade.calls if call[0] == "reorder_draft")
    assert tuple(reorder[1][0]) == (third.ref, second.ref, first.ref)
    assert not any(call[0] == "apply_active" for call in facade.calls)
    context.set_language("en_US")
    assert "critical global file" in page.file_table.item(0, 0).toolTip()


def test_saves_page_four_statuses_snapshot_order_and_positive_apply_branch(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四种存档状态着色正确，快照倒序，热切换保留选择且正向套用可提示下一步。"""
    base = _save_report(tmp_path)
    statuses = ("ready", "order_diff", "inactive", "missing_or_mismatch")
    reports = tuple(
        replace(
            base,
            save_path=base.save_path.with_name(f"{status}.sav"),
            save_name=status,
            save_kind="campaign" if status in {"ready", "inactive"} else "save",
            game_version="" if status == "missing_or_mismatch" else "1.069.0",
            required_tokens=(f"{status}:0",),
            item_statuses=(
                SaveModItemStatus(
                    token=f"{status}:0",
                    status=status,
                    resolved_ref=None if status == "missing_or_mismatch" else first.ref,
                    expected_position=0,
                    current_position=0 if status == "ready" else None,
                ),
            ),
            overall_status=status,
        )
        for status in statuses
        for first in (_record("first"),)
    )
    snapshots = (
        OptionsSnapshot(
            snapshot_id="options-old",
            path=tmp_path / "old.set",
            metadata_path=tmp_path / "old.set.json",
            profile_id="offline",
            created_at="2026-11-25T00:00:00+08:00",
            reason="应用 options.set 前自动备份",
            mod_count=2,
            sha256="old",
            notes="旧配置保护点",
        ),
        OptionsSnapshot(
            snapshot_id="options-new",
            path=tmp_path / "new.set",
            metadata_path=tmp_path / "new.set.json",
            profile_id="offline",
            created_at="2026-11-27T00:00:00+08:00",
            reason="手动快照",
            mod_count=1,
            sha256="new",
            notes="稳定复现前",
        ),
    )
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    facade.results["scan_saves"] = SaveScanResult(reports=reports, issues=())
    facade.results["list_snapshots"] = snapshots
    facade.results["preview_snapshot"] = SnapshotPreview(
        snapshot_tokens=("old:0",),
        current_tokens=("new:0",),
        added_tokens=("new:0",),
        removed_tokens=("old:0",),
        order_changed=False,
    )
    facade.results["apply_save_order"] = SimpleNamespace(
        can_apply=True,
        missing_tokens=(),
        state=state,
        report=reports[0],
        options_written=False,
        message="draft",
    )
    context = _FakeContext(facade)
    page = SavesPage(context)
    qtbot.addWidget(page)
    prompt_calls: list[None] = []
    monkeypatch.setattr(page, "_ask_after_save_order", lambda: prompt_calls.append(None))

    page.on_activated()
    assert page.tabs.count() == 2
    assert page.save_table.rowCount() == 4
    assert page.snapshot_table.rowCount() == 2
    save_header = page.save_table.horizontalHeader()
    assert save_header.sectionResizeMode(1) == QHeaderView.ResizeMode.ResizeToContents
    assert save_header.sectionResizeMode(2) == QHeaderView.ResizeMode.Stretch
    assert save_header.sectionResizeMode(6) == QHeaderView.ResizeMode.Stretch
    snapshot_header = page.snapshot_table.horizontalHeader()
    assert snapshot_header.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch
    assert snapshot_header.sectionResizeMode(2) == QHeaderView.ResizeMode.Stretch
    assert page.snapshot_table.item(0, 2).toolTip() == "稳定复现前"
    assert page.snapshot_table.item(0, 2).text() == "稳定复现前"
    assert page.snapshot_table.item(0, 4).text() == "options-new"
    assert page.snapshot_table.item(0, 1).text() == "手动快照"
    assert page.snapshot_table.item(1, 1).text() == "应用 options.set 前自动备份"
    assert page.save_table.item(3, 3).text() == "未知"
    assert page.save_table.item(0, 1).text() == "征服"
    assert page.save_table.item(1, 1).text() == "常规存档"
    assert page.save_table.item(2, 6).text().endswith("有未激活 Mod")
    expected_colors = (
        context.tokens.status_ok,
        context.tokens.status_high,
        context.tokens.accent_primary,
        context.tokens.status_critical,
    )
    assert tuple(
        page.save_table.item(row, 6).foreground().color().name().casefold() for row in range(4)
    ) == tuple(color.casefold() for color in expected_colors)

    page.snapshot_table.selectRow(0)
    preview_calls = sum(call[0] == "preview_snapshot" for call in facade.calls)
    page.save_table.selectRow(0)
    context.set_language("en_US")
    assert page.selected_report() == reports[0]
    assert page.selected_snapshot_id() == "options-new"
    assert sum(call[0] == "preview_snapshot" for call in facade.calls) == preview_calls
    assert page.snapshot_table.item(0, 1).text() == "Manual snapshot"
    assert page.status.text().startswith("Scanned 4 saves")
    context.tokens = CLEAN_LIGHT_TOKENS
    context.theme_changed.emit()
    assert (
        page.save_table.item(2, 6).foreground().color().name().casefold()
        == CLEAN_LIGHT_TOKENS.accent_primary.casefold()
    )

    page.apply_save_button.click()
    assert prompt_calls == [None]
    assert any(call[0] == "apply_save_order" for call in facade.calls)
    assert not any(call[0] == "apply_active" for call in facade.calls)

    changed = replace(state, revision=state.revision + 1)
    facade.state = changed
    context.state_changed.emit(changed)
    assert page.save_table.rowCount() == 0
    assert page.token_table.rowCount() == 0
    assert not page.apply_save_button.isEnabled()


def test_saves_page_running_process_blocks_snapshot_restore(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """游戏运行时恢复按钮禁用；空闲并确认后才调用受保护恢复。"""
    snapshot = OptionsSnapshot(
        snapshot_id="options-restore",
        path=tmp_path / "restore.set",
        metadata_path=tmp_path / "restore.set.json",
        profile_id="offline",
        created_at="2026-11-27T00:00:00+08:00",
        reason="manual",
        mod_count=0,
        sha256="abc",
    )
    state = _workbench_state(tmp_path, process_running=True)
    facade = _FakeFacade(state)
    facade.results["scan_saves"] = SaveScanResult(reports=(), issues=())
    facade.results["list_snapshots"] = (snapshot,)
    facade.results["preview_snapshot"] = SnapshotPreview(
        snapshot_tokens=(),
        current_tokens=(),
        added_tokens=(),
        removed_tokens=(),
        order_changed=False,
    )
    facade.results["restore_snapshot"] = OptionsRestoreResult(
        options_path=state.active.options_path,
        restored_from=snapshot.path,
        protection_snapshot=None,
    )
    context = _FakeContext(facade)
    page = SavesPage(context)
    qtbot.addWidget(page)
    page.on_activated()
    page.snapshot_table.selectRow(0)

    assert not page.restore_button.isEnabled()
    page._restore_selected_snapshot()
    assert not any(call[0] == "restore_snapshot" for call in facade.calls)
    page._apply_options()
    assert not any(call[0] == "apply_active" for call in facade.calls)
    apply_enabled: list[bool] = []

    def inspect_apply(box: QMessageBox) -> int:
        apply_enabled.append(
            next(
                button for button in box.buttons() if button.text() == "应用到 options.set"
            ).isEnabled()
        )
        return 0

    monkeypatch.setattr(QMessageBox, "exec", inspect_apply)
    monkeypatch.setattr(
        QMessageBox,
        "clickedButton",
        lambda box: next(button for button in box.buttons() if button.text() == "稍后"),
    )
    page._ask_after_save_order()
    assert apply_enabled == [False]

    stopped = replace(state, process_status=ProcessStatus(False))
    facade.state = stopped
    context.state_changed.emit(stopped)
    assert page.restore_button.isEnabled()
    assert page.export_button.isEnabled()
    facade.results["export_snapshot"] = tmp_path / "options.set.backup"
    page.export_button.click()
    assert any(call[0] == "export_snapshot" for call in facade.calls)
    assert "options.set.backup" in page.status.text()
    page._apply_options()
    assert any(call[0] == "apply_active" for call in facade.calls)
    monkeypatch.setattr(QMessageBox, "exec", lambda box: 0)
    monkeypatch.setattr(
        QMessageBox,
        "clickedButton",
        lambda box: next(button for button in box.buttons() if button.text() == "恢复"),
    )
    page.restore_button.click()
    restore_call = next(call for call in facade.calls if call[0] == "restore_snapshot")
    assert restore_call[1][0] == snapshot.snapshot_id
    assert restore_call[2]["profile_id"] == "offline"
    assert restore_call[2]["expected_revision"] == stopped.revision
    assert context.notices


def test_saves_after_apply_prompt_routes_all_three_choices(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存档套用后的应用、另存预设和稍后三条用户路径均有实际动作。"""
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    context = _FakeContext(facade)
    page = SavesPage(context)
    qtbot.addWidget(page)
    routed: list[str] = []
    monkeypatch.setattr(page, "_apply_options", lambda: routed.append("apply"))
    monkeypatch.setattr(page, "_save_order_as_preset", lambda: routed.append("preset"))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: 0)

    for label, expected in (
        ("应用到 options.set", "apply"),
        ("另存为预设", "preset"),
        ("稍后", "later"),
    ):
        monkeypatch.setattr(
            QMessageBox,
            "clickedButton",
            lambda box, target=label: next(
                button for button in box.buttons() if button.text() == target
            ),
        )
        page._ask_after_save_order()
        if expected == "later":
            assert "仅保留加载顺序草稿" in context.notices[-1]
        else:
            assert routed[-1] == expected

    assert routed == ["apply", "preset"]


def test_diagnostics_environment_cache_third_party_evidence_and_hot_switch(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """环境条、缓存提醒、第三方文件、原始摘录及热切换字段均可实际渲染。"""
    report = _diagnostic_report(tmp_path)
    critical = replace(
        report.findings[0],
        dependency_evidence=(
            DependencyDiagnosticEvidence(
                category="missing",
                status="linked",
                refs=(_record("first").ref,),
                tokens=("first:0",),
                messages=("dependency first:0 was not active",),
            ),
        ),
    )
    warning = report.findings[1]
    no_breed = DiagnosticFinding(
        finding=LogFinding(
            level="warning",
            rule_id="no-breed-cleanup-chain",
            title="no breed",
            detail="chain",
            source_file=str(tmp_path / "docs/log/game.log"),
            line_number=20,
            suspected_mods=(),
            suggestion="clear cache",
        ),
        raw_excerpt="[10:21:00] no breed found",
        certainty="candidate",
        vfs_lookup_status="indexed_no_match",
    )
    mod_critical = DiagnosticFinding(
        finding=LogFinding(
            level="critical",
            rule_id="missing-civilian-define",
            title="missing define",
            detail="health.inc",
            source_file=str(tmp_path / "docs/log/game.log"),
            line_number=25,
            suspected_mods=(_record("second").ref,),
            suggestion="inspect override",
        ),
        raw_excerpt="[10:22:00] civilian define missing",
        certainty="candidate",
        vfs_lookup_status="indexed_match",
    )
    noises = tuple(
        DiagnosticFinding(
            finding=LogFinding(
                level="noise",
                rule_id=rule_id,
                title=rule_id,
                detail=rule_id,
                source_file=str(tmp_path / "docs/log/game.log"),
                line_number=index + 30,
                suspected_mods=(),
                suggestion="ignore",
            ),
            raw_excerpt=rule_id,
            certainty="noise",
            vfs_lookup_status="not_requested",
        )
        for index, rule_id in enumerate(
            ("enumerator-noise", "no-doctrines-noise", "localization-redefinition-noise")
        )
    )
    cache = CacheInfo(
        path=tmp_path / "docs/shader_cache/dx11.0",
        exists=True,
        file_count=3,
        total_bytes=600 * 1024**2,
        last_modified=1_700_000_000.0,
        size_warning=True,
        age_warning=True,
    )
    third_party = ThirdPartyFile(
        path=tmp_path / "game/binaries/x64/inject.dll",
        relative_path="binaries\\x64\\inject.dll",
        reason="常见代理/注入器文件名，仅作第三方文件线索。",
    )
    third_party_finding = DiagnosticFinding(
        finding=LogFinding(
            level="warning",
            rule_id="third-party-binary",
            title="third party",
            detail=third_party.reason,
            source_file=str(third_party.path),
            line_number=0,
            suspected_mods=(),
            suggestion="inspect",
        ),
        raw_excerpt=third_party.relative_path,
        certainty="candidate",
        vfs_lookup_status="not_requested",
    )
    cache_findings = tuple(
        DiagnosticFinding(
            finding=LogFinding(
                level="warning",
                rule_id=rule_id,
                title=rule_id,
                detail=rule_id,
                source_file=str(cache.path),
                line_number=0,
                suspected_mods=(),
                suggestion="backup then clear",
            ),
            raw_excerpt=raw_excerpt,
            certainty="candidate",
            vfs_lookup_status="not_requested",
        )
        for rule_id, raw_excerpt in (
            ("shader-cache-size-warning", "total_bytes=600MiB"),
            ("shader-cache-age-warning", "last_modified=old"),
        )
    )
    report = replace(
        report,
        findings=(
            critical,
            warning,
            no_breed,
            mod_critical,
            third_party_finding,
            *cache_findings,
            *noises,
        ),
        cache_info=cache,
        third_party_files=(third_party,),
    )
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    facade.results["diagnose_log"] = report
    facade.results["export_report"] = tmp_path / "diagnostics.json"
    context = _FakeContext(facade)
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)

    page.on_activated()
    assert page.environment.labels["adapter.value"].text() == "GPU"
    assert page.environment.labels["resolution.value"].text() == "1920x1080"
    assert page.environment.labels["antialiasing.value"].text() == "8x"
    assert page.environment.labels["window_mode.value"].text() == "fullscreen"
    assert "600.0 MiB" in page.environment.labels["cache.value"].text()
    assert not page.environment.risk.isHidden()
    assert "8x" in page.environment.risk.text()
    assert not page.environment.cache_risk.isHidden()
    assert "512 MiB" in page.environment.cache_risk.text()
    assert "30 天" in page.environment.cache_risk.text()
    assert page.findings_tree.topLevelItemCount() == 8
    page.filter_buttons["noise"].click()
    assert page.findings_tree.topLevelItemCount() == 3
    noise_item = page.findings_tree.topLevelItem(0)
    assert noise_item is not None
    noise_identity = noise_item.data(0, Qt.ItemDataRole.UserRole).entry_key
    page.findings_tree.setCurrentItem(noise_item)

    page.filter_buttons["actionable"].click()
    assert page.findings_tree.topLevelItemCount() == 8
    crash_row = page.findings_tree.topLevelItem(0)
    critical_row = page.findings_tree.topLevelItem(1)
    assert crash_row is not None
    assert critical_row is not None
    page.findings_tree.setCurrentItem(crash_row)
    assert "crash" in page.detail_excerpt.toPlainText()
    page.findings_tree.setCurrentItem(critical_row)
    assert "load_dynamic_campaign" in page.detail_excerpt.toPlainText()
    assert "dependency first:0 was not active" in page.detail_meta.text()

    third_party_row = next(
        page.findings_tree.topLevelItem(row)
        for row in range(page.findings_tree.topLevelItemCount())
        if "inject.dll" in page.findings_tree.topLevelItem(row).text(2)
    )
    page.findings_tree.setCurrentItem(third_party_row)
    assert "仅为环境线索" in page.detail_explanation.text()

    page.findings_tree.setCurrentItem(critical_row)
    diagnose_calls = sum(call[0] == "diagnose_log" for call in facade.calls)
    context.set_language("en_US")
    current = page.findings_tree.currentItem()
    assert current is not None
    assert current.text(1) == "Dynamic Conquest load crash clue"
    assert "The crash location involves dynamic Conquest loading" in page.detail_explanation.text()
    assert "load_dynamic_campaign" in page.detail_excerpt.toPlainText()
    assert not page.detail_action_button.isHidden()
    assert page.detail_action_button.text() == "View candidate saves"

    third_party_row = next(
        page.findings_tree.topLevelItem(row)
        for row in range(page.findings_tree.topLevelItemCount())
        if "inject.dll" in page.findings_tree.topLevelItem(row).text(2)
    )
    page.findings_tree.setCurrentItem(third_party_row)
    assert "environment clue only" in page.detail_explanation.text()
    assert "common proxy or injector file name" in page.detail_explanation.text()
    assert any(
        page.findings_tree.topLevelItem(row).text(1) == "Shader cache size reminder"
        for row in range(page.findings_tree.topLevelItemCount())
    )
    assert sum(call[0] == "diagnose_log" for call in facade.calls) == diagnose_calls
    assert page.status.text().startswith("Scanned 1 log files")

    page.filter_buttons["noise"].click()
    page.findings_tree.setCurrentItem(page.findings_tree.topLevelItem(0))
    context.tokens = CLEAN_LIGHT_TOKENS
    context.theme_changed.emit()
    noise_current = page.findings_tree.currentItem()
    assert noise_current is not None
    assert noise_current.data(0, Qt.ItemDataRole.UserRole).entry_key == noise_identity

    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(tmp_path / "diagnostics.json"), ""),
    )
    page.export_button.click()
    export_call = next(call for call in facade.calls if call[0] == "export_report")
    assert export_call[2]["redact"] is True
    assert ("ui.c.diagnostics.export", True) in context.task_calls

    page.filter_buttons["critical"].click()
    assert page.findings_tree.topLevelItemCount() == 3
    mod_row = page.findings_tree.topLevelItem(2)
    assert mod_row is not None
    page.findings_tree.setCurrentItem(mod_row)
    assert not page.detail_action_button.isHidden()
    page.detail_action_button.click()
    assert context.navigations[-1][0] == "conflicts"


def test_diagnostics_running_process_blocks_cache_clear_before_confirmation(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """进程运行中清理按钮禁用，直接调用也会在弹窗前拒绝且零清理调用。"""
    state = _workbench_state(tmp_path, process_running=True)
    facade = _FakeFacade(state)
    facade.results["diagnose_log"] = _diagnostic_report(tmp_path)
    context = _FakeContext(facade)
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)
    page.on_activated()

    assert not page.clear_cache_button.isEnabled()
    page._confirm_clear_cache()
    assert not any(call[0] == "clear_shader_cache" for call in facade.calls)
    assert context.errors
    assert "锁定" in context.errors[-1]


def test_diagnostics_minimum_width_uses_readable_grid_and_action_rows(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """最小内容宽度下环境字段不叠字，日志树保留完整行高和操作按钮宽度。"""
    report = replace(
        _diagnostic_report(tmp_path),
        render_settings=RenderSettings(
            "NVIDIA GeForce RTX 3050 Laptop GPU with a long adapter name",
            "1920x1080",
            "8x",
            "windowed_fullscreen",
        ),
        cache_info=CacheInfo(
            path=tmp_path / "docs/shader_cache/dx11.0",
            exists=True,
            file_count=362,
            total_bytes=4_800_000,
            last_modified=1_700_000_000.0,
            size_warning=True,
            age_warning=True,
        ),
    )
    state = _workbench_state(tmp_path)
    facade = _FakeFacade(state)
    facade.results["diagnose_log"] = report
    context = _FakeContext(facade)
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)
    page.resize(900, 520)
    page.show()
    page.on_activated()
    qtbot.wait(10)

    labels = [
        page.environment.labels[name]
        for name in (
            "adapter.value",
            "resolution.value",
            "antialiasing.value",
            "window_mode.value",
            "cache.value",
        )
    ]
    assert all(label.wordWrap() for label in labels)
    assert all(
        not left.geometry().intersects(right.geometry())
        for index, left in enumerate(labels)
        for right in labels[index + 1 :]
    )
    assert page.issues_title.isHidden()
    assert page.findings_tree.viewport().height() >= 120
    assert page.detail_panel.isVisible()

    row = page.findings_tree.topLevelItem(1)
    assert row is not None
    page.findings_tree.setCurrentItem(row)
    assert not page.detail_action_button.isHidden()
    assert (
        page.detail_action_button.minimumWidth()
        >= page.detail_action_button.minimumSizeHint().width()
        or page.detail_action_button.width() >= page.detail_action_button.minimumSizeHint().width()
    )


def test_diagnostics_realistic_critical_volume_keeps_columns_and_rows_readable(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """真实 31 条严重日志不得因自动换行被挤成超高大行或竖字。"""
    base_report = _diagnostic_report(tmp_path)
    base = base_report.findings[0]
    criticals = tuple(
        replace(
            base,
            finding=replace(
                base.finding,
                line_number=100 + index,
                source_file=str(
                    tmp_path / "docs" / "log" / "minidumps" / f"2026-11-25_22-06_t{17032 + index}"
                    "_v10690000.crash.mdmp.log"
                ),
                title=(
                    "Dynamic Conquest load crash candidate with a deliberately "
                    f"long explanation #{index}"
                ),
                detail=(
                    "Exception and load_dynamic_campaign appeared in the same crash "
                    "segment; this remains a candidate diagnosis and requires evidence."
                ),
                suggestion=(
                    "Review the complete evidence, compare current options with candidate "
                    "saves, and verify the suspected mod chain before changing anything."
                ),
            ),
            raw_excerpt=(
                f"[22:06:{index % 60:02d}] EXCEPTION_ACCESS_VIOLATION "
                "load_dynamic_campaign *** Exception *** "
            )
            * 6,
        )
        for index in range(31)
    )
    report = replace(
        base_report,
        findings=criticals,
        crash_evidence=(),
    )
    facade = _FakeFacade(_workbench_state(tmp_path))
    facade.results["diagnose_log"] = report
    context = _FakeContext(facade)
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)
    page.resize(1000, 620)
    page.show()
    page.on_activated()
    qtbot.wait(20)

    tree = page.findings_tree
    assert tree.topLevelItemCount() == 31
    assert not tree.wordWrap()
    assert tree.horizontalScrollBar().maximum() == 0
    header = tree.header()
    assert header.count() == 4
    assert header.sectionResizeMode(0) == QHeaderView.ResizeMode.ResizeToContents
    assert header.sectionResizeMode(1) == QHeaderView.ResizeMode.Stretch
    assert header.sectionResizeMode(2) == QHeaderView.ResizeMode.Stretch
    assert header.sectionResizeMode(3) == QHeaderView.ResizeMode.ResizeToContents
    assert all(
        header.sectionSize(column)
        >= header.fontMetrics().horizontalAdvance(tree.headerItem().text(column))
        for column in range(header.count())
    )
    first = tree.topLevelItem(0)
    assert first is not None
    assert 20 <= tree.visualItemRect(first).height() <= 64
    tree.setCurrentItem(first)
    assert "EXCEPTION_ACCESS_VIOLATION" in page.detail_excerpt.toPlainText()
    assert "load_dynamic_campaign" in page.detail_excerpt.toPlainText()
    assert not page.detail_action_button.isHidden()


def test_saves_and_conflicts_tables_fill_width_with_full_headers_and_tooltips(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """长真实数据下列宽填满视口，关键列伸缩，完整值保留 tooltip。"""
    report = replace(
        _save_report(tmp_path),
        save_name="a_very_long_conquest_campaign_name",
        army="germany",
        enemy_army="soviet_union",
        region="talvisota_extended_campaign_region",
    )
    conflict = _conflict(
        "set/multiplayer/units/a/very/long/roster_conquest_path.set",
        ConflictSeverity.HIGH,
        ModRef(ModSource.LOCAL, "second"),
        ModRef(ModSource.LOCAL, "first"),
    )
    state = _workbench_state(
        tmp_path,
        records=(_record("first"), _record("second")),
        conflicts=(conflict,),
    )
    facade = _FakeFacade(state)
    facade.results["scan_saves"] = SaveScanResult(reports=(report,), issues=())
    facade.results["list_snapshots"] = ()
    context = _FakeContext(facade)
    saves = SavesPage(context)
    conflicts = ConflictsPage(context)
    qtbot.addWidget(saves)
    qtbot.addWidget(conflicts)
    saves.resize(900, 520)
    conflicts.resize(900, 520)
    saves.show()
    conflicts.show()
    saves.on_activated()
    qtbot.wait(10)

    save_header = saves.save_table.horizontalHeader()
    save_header_text = saves.save_table.horizontalHeaderItem(6).text()
    assert save_header.sectionSize(6) >= save_header.fontMetrics().horizontalAdvance(
        save_header_text
    )
    assert sum(save_header.sectionSize(column) for column in range(7)) >= (
        saves.save_table.viewport().width() - 4
    )
    assert saves.save_table.item(0, 0).toolTip() == report.save_name
    assert saves.save_table.item(0, 2).toolTip().endswith("talvisota_extended_campaign_region")

    conflict_header = conflicts.file_table.horizontalHeader()
    conflict_header_text = conflicts.file_table.horizontalHeaderItem(2).text()
    assert conflict_header.sectionSize(2) >= conflict_header.fontMetrics().horizontalAdvance(
        conflict_header_text
    )
    assert (
        sum(conflict_header.sectionSize(column) for column in range(5))
        >= conflicts.file_table.viewport().width() - 4
    )
    assert conflicts.file_table.item(0, 1).toolTip() == conflict.vfs_path


def test_diagnostics_specific_save_binding_navigates_to_exact_path(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """只有服务明确识别唯一存档时才把该路径作为导航 payload。"""
    report = _diagnostic_report(tmp_path)
    original = report.findings[0]
    association = original.save_association
    assert association is not None
    identified = replace(
        original,
        save_association=replace(association, specific_save_identified=True),
    )
    facade = _FakeFacade(_workbench_state(tmp_path))
    facade.results["diagnose_log"] = replace(report, findings=(identified,), crash_evidence=())
    context = _FakeContext(facade)
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)
    page.on_activated()

    row = page.findings_tree.topLevelItem(0)
    assert row is not None
    page.findings_tree.setCurrentItem(row)
    assert not page.detail_action_button.isHidden()
    page.detail_action_button.click()
    assert context.navigations[-1] == ("saves", association.candidates[0].save_path)


def test_c_fragment_locale_keys_and_placeholders_match() -> None:
    """C 组 fragment 的中英文键和占位符必须完全一致。"""
    from goh_mm.i18n.translator import placeholders

    data = json.loads(Path("docs/phase3-i18n-c.json").read_text(encoding="utf-8"))
    zh = data["zh_CN"]
    en = data["en_US"]
    assert set(zh) == set(en)
    assert all(key.startswith("ui.c.") for key in zh)
    assert all(placeholders(zh[key]) == placeholders(en[key]) for key in zh)
    assert all(zh[key].strip() and en[key].strip() for key in zh)
    assert not any(re.search(r"[\u3400-\u9fff]", value) for value in en.values())

    source_files = (
        Path("src/goh_mm/ui/pages/conflicts_page.py"),
        Path("src/goh_mm/ui/pages/saves_page.py"),
        Path("src/goh_mm/ui/pages/diagnostics_page.py"),
        Path("src/goh_mm/ui/dialogs/diff_dialog.py"),
    )
    literal_keys: set[str] = set()
    for source in source_files:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "tr"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                literal_keys.add(node.args[0].value)
    assert literal_keys <= set(zh)

    dynamic_keys = {
        *(f"ui.c.severity.{level}" for level in ("critical", "high", "medium", "low")),
        *(f"ui.c.saves.kind.{kind}" for kind in ("campaign", "save")),
        *(
            f"ui.c.saves.status.{status}"
            for status in ("ready", "order_diff", "inactive", "missing_or_mismatch")
        ),
        *(
            f"ui.c.saves.snapshot_reason.{reason}"
            for reason in ("manual", "automatic_apply", "restore_protection")
        ),
        *(
            f"ui.c.conflicts.reason.{category}"
            for category in (
                "critical_global",
                "conquest_core",
                "map_interface",
                "resource_text",
            )
        ),
        *(
            f"ui.c.diagnostics.mod_lookup.{status}"
            for status in (
                "not_requested",
                "index_unavailable",
                "indexed_no_match",
                "indexed_match",
            )
        ),
        *(
            f"ui.c.diagnostics.third_party_reason.{reason}"
            for reason in ("injector_name", "config_or_asi")
        ),
        *(
            f"ui.c.diagnostics.environment.{field}"
            for field in ("adapter", "resolution", "antialiasing", "window_mode", "cache")
        ),
        *(f"ui.c.diagnostics.group.{level}" for level in ("critical", "warning", "noise")),
        *(f"ui.c.diagnostics.group.{level}_label" for level in ("critical", "warning", "noise")),
        *(
            f"ui.c.diagnostics.save_status.{status}"
            for status in (
                "no_save_reports",
                "baseline_unavailable",
                "no_binding_difference",
                "candidate_differences",
            )
        ),
        *(
            f"ui.c.diagnostics.save_baseline.{source}"
            for source in ("explicit_active_tokens", "options_set", "unavailable")
        ),
        *(
            f"ui.c.diagnostics.dependency_category.{category}"
            for category in ("cycle", "missing", "version_mismatch")
        ),
        *(f"ui.c.diagnostics.dependency_status.{status}" for status in ("linked", "insufficient")),
        *(
            f"ui.c.diagnostics.crash_kind.{kind}"
            for kind in (
                "exception_marker",
                "termination",
                "access_violation",
                "gui_stack",
                "version_header",
            )
        ),
        *(f"ui.c.audit_severity.{severity}" for severity in ("error", "warning", "info")),
    }
    save_issue_codes = (
        "file_missing",
        "not_a_file",
        "invalid_zip",
        "missing_status",
        "duplicate_status",
        "status_too_large",
        "invalid_status_encoding",
        "invalid_status_syntax",
        "invalid_saveinfo",
        "io_error",
    )
    audit_codes = (
        "archive-check-incomplete",
        "army-slot-five",
        "high-risk-override-critical",
        "high-risk-override-high",
        "inf-missing-r",
        "inf-missing-rm",
        "inf-read",
        "inf-row-missing-r",
        "inf-row-missing-rm",
        "inf-too-large",
        "invalid-folder-name",
        "invalid-mod-info",
        "missing-mod-info",
        "msgfmt-check",
        "msgfmt-unavailable",
        "msgfmt-timeout",
        "msgfmt-no-result",
        "msgfmt-run-failed",
        "po-content-type",
        "po-encoding",
        "po-header",
        "po-header-newline",
        "po-missing-msgstr",
        "po-orphan-msgstr",
        "po-too-large",
        "po-unclosed-quote",
        "unsafe-directory-tree",
    )
    dynamic_keys.update(f"ui.c.saves.issue_code.{code}" for code in save_issue_codes)
    dynamic_keys.update(f"ui.c.audit_code.{code}" for code in audit_codes)
    for rule in LOG_DIAGNOSTIC_RULES:
        rule_key = rule.rule_id.replace("-", "_")
        dynamic_keys.update(
            f"ui.c.rule.{rule_key}.{field}" for field in ("title", "detail", "suggestion")
        )
    for rule_id in ("shader-cache-size-warning", "shader-cache-age-warning"):
        rule_key = rule_id.replace("-", "_")
        dynamic_keys.update(
            f"ui.c.rule.{rule_key}.{field}" for field in ("title", "detail", "suggestion")
        )
    assert dynamic_keys <= set(zh)


def test_c_background_work_closures_do_not_reference_page_widgets() -> None:
    """后台 work 函数不得通过 self 捕获页面或 QWidget。"""
    source_files = (
        Path("src/goh_mm/ui/pages/conflicts_page.py"),
        Path("src/goh_mm/ui/pages/saves_page.py"),
        Path("src/goh_mm/ui/pages/diagnostics_page.py"),
        Path("src/goh_mm/ui/dialogs/diff_dialog.py"),
    )
    work_nodes: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for source in source_files:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        work_nodes.extend(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "work"
        )
    assert work_nodes
    assert all(
        not any(
            isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == "self"
            for node in ast.walk(worker)
        )
        for worker in work_nodes
    )
