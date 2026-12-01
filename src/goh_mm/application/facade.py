"""GUI 与 CLI 共享的统一业务门面。"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from goh_mm import __version__ as APP_VERSION
from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    ActiveValidation,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    DependencyPlan,
    IndexState,
    RefreshResult,
    SaveOrderDraftResult,
    SnapshotPreview,
    ValidationIssue,
    WorkbenchDiagnostic,
    WorkbenchState,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GohMMError
from goh_mm.core.gem_parser import normalize_mod_tokens
from goh_mm.core.models import (
    AppConfig,
    CatalogueDiagnostic,
    ConfigPaths,
    IndexResult,
    LauncherSettings,
    ModRecord,
    ModRef,
    ModSource,
    OptionsRestoreResult,
    OptionsSnapshot,
    OptionsWriteResult,
    PresetRecord,
    ProcessStatus,
    ProfileInfo,
    SafetySettings,
    SaveModReport,
    ShareCodeEntry,
    ShareCodeImportResult,
    SteamDiscoveryResult,
    UiSettings,
    UpdateSettings,
    VersionCompat,
    VfsConflict,
    VfsDiff,
    WorkshopMeta,
)
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services.catalogue_service import CatalogueService
from goh_mm.services.config_service import ConfigService
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.diagnostics_models import (
    CacheClearResult,
    DiagnosticsIssue,
    DiagnosticsReport,
    SaveScanResult,
    SaveSyncPlan,
)
from goh_mm.services.launcher_service import LauncherService, LaunchRunner, UriOpener
from goh_mm.services.log_diagnostics_service import LogDiagnosticsService
from goh_mm.services.mod_import_service import ModImportService
from goh_mm.services.options_service import (
    OptionsService,
    analyze_dependencies,
)
from goh_mm.services.preset_share_service import PresetShareService
from goh_mm.services.save_inspector_service import SaveInspectorService
from goh_mm.services.static_audit_service import (
    StaticAuditDepth,
    StaticAuditReport,
    StaticAuditService,
)
from goh_mm.services.update_service import UpdateCheckResult, UpdateService
from goh_mm.services.vfs_index_service import VfsIndexService
from goh_mm.services.workbench_models import (
    ImportPreview,
    ImportResult,
    LaunchResult,
    ShortcutResult,
)

logger = logging.getLogger(__name__)


class FacadeError(GohMMError):
    """门面无法完成调用方请求。"""


class FacadeProfileError(FacadeError):
    """指定 Profile 不存在或不可读取。"""


class FacadeSafetyError(FacadeError):
    """危险操作未通过安全边界。"""


class FacadeValidationError(FacadeError):
    """激活草稿存在阻止写入的问题。"""

    def __init__(self, validation: ActiveValidation) -> None:
        self.validation = validation
        detail = "；".join(issue.message for issue in validation.issues)
        super().__init__(f"激活草稿未通过校验：{detail}")


class StaleStateError(FacadeError):
    """调用方基于旧 revision 发起了修改。"""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"应用状态已变化：期望 revision {expected}，当前为 {actual}。")


class WorkbenchFacade:
    """聚合只读发现与受保护业务服务，不复制服务内部安全实现。"""

    def __init__(
        self,
        app_paths: AppPaths,
        *,
        guard: ProcessGuard | None = None,
        discovery: SteamDiscovery | None = None,
        launcher_runner: LaunchRunner | None = None,
        launcher_uri_opener: UriOpener | None = None,
    ) -> None:
        self.app_paths = app_paths
        self.guard = guard or ProcessGuard()
        self.discovery = discovery or SteamDiscovery()
        self.launcher_runner = launcher_runner
        self.launcher_uri_opener = launcher_uri_opener
        self.config_service = ConfigService(app_paths.config_file)
        self._lock = threading.RLock()
        config = self.config_service.load()
        self._state = WorkbenchState(
            revision=0,
            config=config,
            catalogue=CatalogueState.empty(),
            active=ActiveState.empty(),
            index=IndexState.empty(),
            conflicts=ConflictState.empty(),
            presets=config.presets,
            issues=(),
            process_status=None,
            refreshed_at=None,
        )

    @property
    def state(self) -> WorkbenchState:
        """返回当前不可变状态快照。"""
        with self._lock:
            return self._state

    def refresh(
        self,
        profile_id: str | None = None,
        *,
        expected_revision: int | None = None,
    ) -> RefreshResult:
        """显式执行只读发现、模组扫描与 options 读取。"""
        start_revision = self._require_revision(expected_revision)
        issues: list[WorkbenchDiagnostic] = []
        discovered: SteamDiscoveryResult | None = None
        try:
            discovered = self.discovery.discover()
        except (GohMMError, OSError, ValueError) as exc:
            issues.append(
                WorkbenchDiagnostic(
                    code="discovery_failed",
                    message=f"Steam 或游戏目录探测失败：{exc}",
                )
            )

        config = self.config_service.load()
        game_root = config.paths.game_path
        workshop_root = config.paths.workshop_path
        docs_root = config.paths.docs_path
        profiles: tuple[ProfileInfo, ...] = ()
        game_version: str | None = None
        workshop_items: tuple[WorkshopMeta, ...] = ()
        discovered_active_profile: str | None = None
        if discovered is not None:
            game_root = game_root or discovered.game_root
            workshop_root = workshop_root or discovered.workshop_path
            docs_root = docs_root or discovered.docs_root
            game_version = discovered.game_version
            if docs_root == discovered.docs_root:
                profiles = discovered.profiles
                discovered_active_profile = discovered.active_profile_id
        if (discovered is None or docs_root != discovered.docs_root) and docs_root is not None:
            try:
                profiles = self.discovery.discover_profiles(docs_root)
            except (GohMMError, OSError, ValueError) as exc:
                issues.append(
                    WorkbenchDiagnostic(
                        code="profiles_failed",
                        message=f"手动文档目录中的 Profile 枚举失败：{exc}",
                        path=docs_root,
                    )
                )
        if discovered is not None and workshop_root == discovered.workshop_path:
            workshop_items = discovered.workshop_items
        elif workshop_root is not None:
            try:
                workshop_items = self.discovery.parse_workshop_metadata(workshop_root.parent.parent)
            except (GohMMError, OSError, ValueError) as exc:
                issues.append(
                    WorkbenchDiagnostic(
                        code="workshop_metadata_failed",
                        message=f"手动 Workshop 元数据读取失败：{exc}",
                        path=workshop_root,
                    )
                )

        selected_profile = self._select_profile(
            profile_id=profile_id,
            configured_profile=config.paths.active_profile_id,
            discovered_profile=discovered_active_profile,
            profiles=profiles,
            issues=issues,
        )
        if selected_profile is not None and selected_profile.game_version is not None:
            game_version = selected_profile.game_version
        elif game_root is not None and docs_root is not None:
            game_version = self.discovery.discover_game_version(game_root, docs_root)

        local_mods_root = self._resolve_local_mods_root(config, game_root)
        records: tuple[ModRecord, ...] = ()
        catalogue_diagnostics: tuple[CatalogueDiagnostic, ...] = ()
        scanned_at: int | None = None
        if local_mods_root is not None or workshop_root is not None:
            try:
                catalogue = CatalogueService(current_game_version=game_version).scan(
                    local_mods_path=local_mods_root,
                    workshop_path=workshop_root,
                    workshop_metadata={item.workshop_id: item for item in workshop_items},
                )
                records = catalogue.records
                catalogue_diagnostics = catalogue.diagnostics
                scanned_at = catalogue.scanned_at
            except (GohMMError, OSError, ValueError) as exc:
                issues.append(
                    WorkbenchDiagnostic(
                        code="catalogue_failed",
                        message=f"模组库扫描失败：{exc}",
                        path=game_root,
                    )
                )

        active = self._load_active_state(selected_profile, records, issues)
        process_status = self.guard.status()
        now = int(time.time())

        with self._lock:
            if self._state.revision != start_revision:
                return RefreshResult(applied=False, stale=True, state=self._state)
            revision = self._state.revision + 1
            latest_ui = self.config_service.load().ui
            state_config = replace(
                config,
                ui=replace(config.ui, window_geometry=latest_ui.window_geometry),
            )
            previous_active = self._state.active
            should_preserve_draft = (
                selected_profile is not None
                and previous_active.profile_id == selected_profile.profile_id
                and previous_active.dirty
            )
            if should_preserve_draft:
                preserved_entries = tuple(
                    self._entry_for_preserved_entry(entry, records)
                    for entry in previous_active.draft_entries
                )
                active = self._active_with_entries(
                    preserved_entries,
                    duplicates=previous_active.duplicate_draft_tokens,
                    revision=revision,
                    profile=selected_profile,
                    saved_tokens=active.saved_tokens,
                    duplicate_saved_tokens=active.duplicate_saved_tokens,
                    records=records,
                )
            else:
                active = replace(active, revision=revision)
            catalogue_state = CatalogueState(
                status="failed" if issues and not records else "ready",
                records=records,
                diagnostics=catalogue_diagnostics,
                profiles=profiles,
                game_root=game_root,
                workshop_root=workshop_root,
                docs_root=docs_root,
                game_version=game_version,
                scanned_at=scanned_at,
                revision=revision,
                build_id=(
                    discovered.manifest.build_id
                    if discovered is not None and game_root == discovered.game_root
                    else None
                ),
            )
            self._state = WorkbenchState(
                revision=revision,
                config=state_config,
                catalogue=catalogue_state,
                active=active,
                index=IndexState.empty(),
                conflicts=ConflictState.empty(),
                presets=state_config.presets,
                issues=tuple(issues),
                process_status=process_status,
                refreshed_at=now,
            )
            return RefreshResult(applied=True, stale=False, state=self._state)

    def update_settings(
        self,
        *,
        paths: ConfigPaths | None = None,
        ui: UiSettings | None = None,
        launcher: LauncherSettings | None = None,
        safety: SafetySettings | None = None,
        update: UpdateSettings | None = None,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """只更新显式配置段；保留最新预设、草稿和其他未变配置。"""
        with self._lock:
            self._require_revision(expected_revision)
            latest = self.config_service.load()
            path_change = paths is not None and paths != latest.paths
            updated = replace(
                latest,
                paths=latest.paths if paths is None else paths,
                ui=latest.ui if ui is None else ui,
                launcher=latest.launcher if launcher is None else launcher,
                safety=latest.safety if safety is None else safety,
                update=latest.update if update is None else update,
            )
            self.config_service.save(updated)
            revision = self._state.revision + 1
            issues = tuple(
                issue for issue in self._state.issues if issue.code != "refresh-required"
            )
            if path_change:
                issues = (
                    *issues,
                    WorkbenchDiagnostic(
                        code="refresh-required",
                        message=(
                            "游戏、Workshop、GoH 文档或 activeProfile 配置已变更；"
                            "当前草稿已保留，请明确选择 Profile 或执行 refresh。"
                        ),
                    ),
                )
            self._state = replace(
                self._state,
                revision=revision,
                config=updated,
                presets=updated.presets,
                issues=issues,
            )
            return self._state

    def check_for_updates(
        self,
        *,
        current_version: str = APP_VERSION,
        service: UpdateService | None = None,
    ) -> UpdateCheckResult:
        """在只读状态下查询 GitHub Releases 最新版本（方案 A）。"""
        checker = service or UpdateService()
        return checker.check_latest(current_version=current_version)

    def update_window_geometry(
        self,
        window_geometry: tuple[int, int, int, int],
    ) -> WorkbenchState:
        """在 Facade 锁内仅合并窗口几何，不影响业务 revision。"""
        if (
            len(window_geometry) != 4
            or any(
                isinstance(value, bool) or not isinstance(value, int) for value in window_geometry
            )
            or window_geometry[2] <= 0
            or window_geometry[3] <= 0
        ):
            raise FacadeError("窗口几何必须是包含正宽高的四个整数。")
        with self._lock:
            latest = self.config_service.load()
            updated = replace(
                latest,
                ui=replace(latest.ui, window_geometry=window_geometry),
            )
            self.config_service.save(updated)
            self._state = replace(
                self._state,
                config=updated,
                presets=updated.presets,
            )
            return self._state

    def poll_process_status(self) -> ProcessStatus:
        """轻量更新进程状态；仅状态真实变化时才更新不可变快照。"""
        status = self.guard.status()
        with self._lock:
            if status != self._state.process_status:
                logger.info(
                    "检测到游戏进程状态变化：running=%s pid=%s",
                    status.running,
                    status.pid,
                )
                self._state = replace(self._state, process_status=status)
        return status

    def set_draft_tokens(
        self,
        tokens: tuple[str, ...] | list[str],
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """用原始 engine token 设置草稿，未知 ID 作为缺失项原位保留。"""
        normalized, duplicates = normalize_mod_tokens(tokens)
        with self._lock:
            self._require_revision(expected_revision)
            revision = self._state.revision + 1
            entries = tuple(
                self._entry_for_token(token, self._state.catalogue.records) for token in normalized
            )
            active = self._active_with_entries(
                entries,
                duplicates=duplicates,
                revision=revision,
            )
            conflicts = self._stale_conflicts(revision)
            self._state = replace(
                self._state,
                revision=revision,
                active=active,
                conflicts=conflicts,
            )
            return self._state

    def set_draft_refs(
        self,
        refs: tuple[ModRef, ...] | list[ModRef],
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """用显式来源引用设置草稿，不从相同 engine token 猜测来源。"""
        with self._lock:
            self._require_revision(expected_revision)
            revision = self._state.revision + 1
            records = self._state.catalogue.records
            entries = tuple(
                self._entry_for_explicit_ref(
                    ref,
                    self._preferred_token_for_ref(ref),
                    records,
                )
                for ref in refs
            )
            duplicates = self._duplicate_engine_tokens(entries)
            if duplicates:
                rendered = "、".join(repr(token) for token in duplicates)
                raise FacadeError(f"显式 refs 包含无法同时表示的重复 engine token：{rendered}")
            active = self._active_with_entries(
                entries,
                duplicates=(),
                revision=revision,
            )
            self._state = replace(
                self._state,
                revision=revision,
                active=active,
                conflicts=self._stale_conflicts(revision),
            )
            return self._state

    def select_profile(
        self,
        profile_id: str,
        *,
        expected_revision: int | None = None,
    ) -> RefreshResult:
        """显式切换 Profile，并复用完整只读刷新流程。"""
        return self.refresh(profile_id, expected_revision=expected_revision)

    def discard_draft(
        self,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """显式丢弃草稿并恢复当前已保存顺序，不修改 options。"""
        with self._lock:
            self._require_revision(expected_revision)
            active = self._state.active
            if active.status != "ready":
                raise FacadeProfileError("当前没有可丢弃的草稿。")
            revision = self._state.revision + 1
            entries = tuple(
                self._entry_for_token(token, self._state.catalogue.records)
                for token in active.saved_tokens
            )
            restored = self._active_with_entries(
                entries,
                duplicates=active.duplicate_saved_tokens,
                revision=revision,
                saved_tokens=active.saved_tokens,
                duplicate_saved_tokens=active.duplicate_saved_tokens,
                dirty=False,
            )
            self._state = replace(
                self._state,
                revision=revision,
                active=restored,
                conflicts=self._stale_conflicts(revision),
            )
            return self._state

    def add_mod(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """把来源明确的新增项追加到草稿末尾。"""
        with self._lock:
            self._require_revision(expected_revision)
            if any(entry.ref == ref for entry in self._state.active.draft_entries):
                return self._state
            refs = (*self._state.active.all_draft_refs, ref)
            return self.set_draft_refs(refs, expected_revision=expected_revision)

    def remove_mod(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """按完整来源引用从草稿移除，不删除任何磁盘 Mod。"""
        with self._lock:
            self._require_revision(expected_revision)
            refs = tuple(
                entry.ref for entry in self._state.active.draft_entries if entry.ref != ref
            )
            if any(item is None for item in refs):
                raise FacadeError("草稿含无法构造来源的条目，不能安全重排。")
            return self.set_draft_refs(
                tuple(item for item in refs if item is not None),
                expected_revision=expected_revision,
            )

    def move_mod(
        self,
        ref: ModRef,
        offset: int,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """按给定偏移移动一个草稿项，边界外移动保持稳定。"""
        if offset == 0:
            return self.state
        with self._lock:
            self._require_revision(expected_revision)
            refs = list(self._state.active.all_draft_refs)
            index = next(
                (
                    index
                    for index, entry in enumerate(self._state.active.draft_entries)
                    if entry.ref == ref
                ),
                None,
            )
            if index is None:
                raise FacadeError(f"草稿中不存在模组：{ref}")
            destination = max(0, min(len(refs) - 1, index + offset))
            if destination == index:
                return self._state
            moved = refs.pop(index)
            refs.insert(destination, moved)
            return self.set_draft_refs(refs, expected_revision=expected_revision)

    def reorder_draft(
        self,
        refs: Sequence[ModRef],
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """按完整 refs 重排草稿，保留 Missing 与显式来源。"""
        with self._lock:
            self._require_revision(expected_revision)
            current_refs = self._state.active.all_draft_refs
            ordered = sorted(refs, key=str)
            current_ordered = sorted(current_refs, key=str)
            if len(ordered) != len(current_ordered) or ordered != current_ordered:
                raise FacadeError("重排引用必须与当前草稿的完整来源集合完全一致。")
            return self.set_draft_refs(tuple(refs), expected_revision=expected_revision)

    def reorder_draft_tokens(
        self,
        tokens: Sequence[str],
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """按现有唯一 token 映射重排，保留每个条目的显式期望 ref。"""
        normalized: list[str] = []
        for token in tokens:
            values, _ = normalize_mod_tokens((token,))
            normalized.append(values[0])
        with self._lock:
            self._require_revision(expected_revision)
            entries = self._state.active.draft_entries
            current_tokens = tuple(entry.token.casefold() for entry in entries)
            requested_tokens = tuple(token.casefold() for token in normalized)
            if len(current_tokens) != len(requested_tokens) or set(current_tokens) != set(
                requested_tokens
            ):
                raise FacadeError("重排 token 必须与当前草稿的完整 token 集合完全一致。")
            by_token: dict[str, ActiveEntry] = {}
            for entry in entries:
                folded = entry.token.casefold()
                if folded in by_token:
                    raise FacadeError(
                        f"草稿 token {entry.token!r} 存在来源歧义，不能按 token 重排。"
                    )
                by_token[folded] = entry
            refs: list[ModRef] = []
            for token in normalized:
                entry = by_token[token.casefold()]
                if entry.ref is None:
                    raise FacadeError(f"无法从 engine token {entry.token!r} 构造模组来源引用。")
                refs.append(entry.ref)
            return self.set_draft_refs(refs, expected_revision=expected_revision)

    def plan_dependencies(
        self,
        refs: Sequence[ModRef] | None = None,
    ) -> DependencyPlan:
        """使用 OptionsService 依赖分析补入可安装前置并给出稳定方案。"""
        with self._lock:
            requested = tuple(refs if refs is not None else self._state.active.draft_refs)
            records = self._state.catalogue.records
            planned = list(dict.fromkeys(requested))
            added: list[ModRef] = []
            limit = max(1, len(records) + len(planned) + 1)
            for _ in range(limit):
                analysis = analyze_dependencies(tuple(planned), records)
                insertions: list[tuple[int, ModRef]] = []
                for issue in analysis.missing:
                    dependency = issue.dependency
                    dependent = issue.dependent
                    if dependency is None or dependency in planned:
                        continue
                    dependent_index = (
                        planned.index(dependent) if dependent in planned else len(planned)
                    )
                    insertions.append((dependent_index, dependency))
                if not insertions:
                    break
                for dependent_index, dependency in sorted(
                    insertions,
                    key=lambda item: (item[0], str(item[1]).casefold()),
                ):
                    if dependency not in planned:
                        planned.insert(min(dependent_index, len(planned)), dependency)
                        added.append(dependency)
            analysis = analyze_dependencies(tuple(planned), records)
            stable = analysis.sorted_refs or tuple(planned)
            return DependencyPlan(
                requested_refs=requested,
                planned_refs=stable,
                added_refs=tuple(added),
                analysis=analysis,
            )

    def activate_with_dependencies(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """追加一个模组并一并激活所有已安装前置。"""
        with self._lock:
            self._require_revision(expected_revision)
            refs = tuple(dict.fromkeys((*self._state.active.draft_refs, ref)))
        plan = self.plan_dependencies(refs)
        return self.set_draft_refs(plan.planned_refs, expected_revision=expected_revision)

    def sort_draft(
        self,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """稳定拓扑排序草稿；缺失、成环或无需重排时保留原顺序与冲突缓存并写回依赖分析。"""
        with self._lock:
            self._require_revision(expected_revision)
            active = self._state.active
            analysis = analyze_dependencies(active.draft_refs, self._state.catalogue.records)
            if (
                active.missing_entries
                or analysis.missing
                or analysis.cycles
                or analysis.sorted_refs is None
                or analysis.sorted_refs == active.draft_refs
            ):
                self._state = replace(
                    self._state,
                    active=replace(active, dependencies=analysis),
                )
                return self._state
            ordered_refs = analysis.sorted_refs
        return self.reorder_draft(ordered_refs, expected_revision=expected_revision)

    def validate_active(self) -> ActiveValidation:
        """验证缺失项、引擎非法目录、版本兼容和依赖问题。"""
        with self._lock:
            return self._validate_active_locked()

    def apply_active(
        self,
        *,
        expected_revision: int | None = None,
        reason: str = "应用 options.set 前自动备份",
    ) -> OptionsWriteResult:
        """显式应用草稿；写入、进程锁与快照完全交给 OptionsService。"""
        with self._lock:
            self._require_revision(expected_revision)
            validation = self._validate_active_locked()
            if not validation.valid:
                raise FacadeValidationError(validation)
            service = self._options_service()
            result = service.write_mod_tokens(
                self._state.active.draft_tokens,
                reason=reason,
            )
            logger.info(
                "应用 active 到 options.set：profile=%s changed=%s mods=%d",
                service.profile_id,
                result.changed,
                len(result.normalized_tokens),
            )
            self._prune_snapshots(service)
            revision = self._state.revision + (1 if result.changed else 0)
            entries = tuple(
                self._entry_for_token(token, self._state.catalogue.records)
                for token in result.normalized_tokens
            )
            active = self._active_with_entries(
                entries,
                duplicates=result.duplicate_tokens,
                revision=revision,
                profile=None,
                saved_tokens=result.normalized_tokens,
                duplicate_saved_tokens=result.duplicate_tokens,
                dirty=False,
            )
            self._state = replace(
                self._state,
                revision=revision,
                active=active,
                conflicts=self._stale_conflicts(revision),
            )
            return result

    def validate_active_state(self) -> ActiveValidation:
        """兼容 GUI 的显式命名，返回与 validate_active 相同的冻结结果。"""
        return self.validate_active()

    def create_snapshot(
        self,
        *,
        notes: str = "",
        reason: str = "手动快照",
        expected_revision: int | None = None,
    ) -> OptionsSnapshot | None:
        """用户主动创建 options 快照，并透传独立备注。"""
        with self._lock:
            self._require_revision(expected_revision)
            service = self._options_service()
            snapshot = service.create_snapshot(reason=reason, notes=notes)
            self._prune_snapshots(service)
            if snapshot is not None:
                revision = self._state.revision + 1
                self._state = replace(self._state, revision=revision)
            return snapshot

    def list_snapshots(self, profile_id: str | None = None) -> tuple[OptionsSnapshot, ...]:
        """只从 OptionsService 清单返回快照，不接受用户文件路径。"""
        with self._lock:
            service = self._options_service(profile_id)
            return service.list_snapshots()

    def preview_snapshot(
        self,
        snapshot_id: str,
        *,
        profile_id: str | None = None,
    ) -> SnapshotPreview:
        """按已列出的精确 ID 只读预览，并复用服务端完整快照校验。"""
        if (
            not isinstance(snapshot_id, str)
            or not snapshot_id
            or snapshot_id != snapshot_id.strip()
            or snapshot_id in {".", ".."}
            or "/" in snapshot_id
            or "\\" in snapshot_id
        ):
            raise FacadeSafetyError("快照预览只接受已列出的精确 ID，不接受文件路径。")
        if profile_id is not None and (
            not profile_id or profile_id in {".", ".."} or "/" in profile_id or "\\" in profile_id
        ):
            raise FacadeSafetyError("Profile ID 非法，不能用于快照预览。")
        with self._lock:
            service = self._options_service(profile_id)
            try:
                matches = tuple(
                    snapshot
                    for snapshot in service.list_snapshots()
                    if snapshot.snapshot_id == snapshot_id
                )
                if len(matches) != 1:
                    raise FacadeSafetyError(f"快照 ID 不存在或存在歧义：{snapshot_id}")
                inspected = service.preview_snapshot(snapshot_id)
                current_tokens = service.read_mod_tokens()
                snapshot_tokens = inspected.mod_tokens
                if (
                    inspected.snapshot.snapshot_id != snapshot_id
                    or inspected.snapshot.profile_id != service.profile_id
                ):
                    raise FacadeSafetyError("快照校验结果与实际 ID 或 Profile 不一致。")
            except FacadeSafetyError:
                raise
            except (GohMMError, OSError, ValueError) as exc:
                raise FacadeSafetyError(f"无法安全预览快照 {snapshot_id}：{exc}") from exc
            snapshot_set = set(snapshot_tokens)
            current_set = set(current_tokens)
            added_tokens = tuple(token for token in current_tokens if token not in snapshot_set)
            removed_tokens = tuple(token for token in snapshot_tokens if token not in current_set)
            snapshot_common = tuple(token for token in snapshot_tokens if token in current_set)
            current_common = tuple(token for token in current_tokens if token in snapshot_set)
            order_changed = snapshot_common != current_common
            return SnapshotPreview(
                snapshot_tokens=snapshot_tokens,
                current_tokens=current_tokens,
                added_tokens=added_tokens,
                removed_tokens=removed_tokens,
                order_changed=order_changed,
                profile_id=service.profile_id,
                snapshot_id=snapshot_id,
            )

    def restore_snapshot(
        self,
        snapshot_id: str,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> OptionsRestoreResult:
        """仅按已列出的 snapshot_id 恢复，不接受任意路径。"""
        with self._lock:
            self._require_revision(expected_revision)
            service = self._options_service(profile_id)
            matches = tuple(
                snapshot
                for snapshot in service.list_snapshots()
                if snapshot.snapshot_id == snapshot_id
            )
            if len(matches) != 1:
                raise FacadeSafetyError(f"快照 ID 不存在或存在歧义：{snapshot_id}")
            result = service.restore_snapshot(matches[0].path)
            self._prune_snapshots(service)
            if profile_id is None or profile_id == self._state.active.profile_id:
                saved_tokens = service.read_mod_tokens()
                duplicate_tokens = service.read_duplicate_tokens()
                revision = self._state.revision + 1
                entries = tuple(
                    self._entry_for_token(token, self._state.catalogue.records)
                    for token in saved_tokens
                )
                self._state = replace(
                    self._state,
                    revision=revision,
                    active=self._active_with_entries(
                        entries,
                        duplicates=duplicate_tokens,
                        revision=revision,
                        saved_tokens=saved_tokens,
                        duplicate_saved_tokens=duplicate_tokens,
                        dirty=False,
                    ),
                    conflicts=self._stale_conflicts(revision),
                )
            return result

    def list_presets(self) -> tuple[PresetRecord, ...]:
        """通过 PresetShareService 读取全部预设。"""
        return PresetShareService(self.config_service).list()

    def create_preset(
        self,
        name: str,
        refs: Sequence[ModRef] | None = None,
        *,
        notes: str = "",
        overwrite: bool = False,
        expected_revision: int | None = None,
    ) -> PresetRecord:
        """新建或显式覆盖预设；默认保存完整草稿 refs，包括 Missing。"""
        with self._lock:
            self._require_revision(expected_revision)
            try:
                selected = tuple(refs if refs is not None else self._state.active.all_draft_refs)
            except ValueError as exc:
                raise FacadeError(str(exc)) from exc
            service = PresetShareService(self.config_service)
            saved = service.save(
                PresetRecord(name=name, mods=selected, notes=notes),
                overwrite=overwrite,
            )
            revision = self._state.revision + 1
            presets = service.list()
            self._state = replace(
                self._state,
                revision=revision,
                config=replace(self._state.config, presets=presets),
                presets=presets,
            )
            return saved

    def save_current_preset(
        self,
        name: str,
        *,
        notes: str = "",
        overwrite: bool = False,
        expected_revision: int | None = None,
    ) -> PresetRecord:
        """把当前草稿的完整引用和顺序保存为预设，包括 Missing。"""
        return self.create_preset(
            name,
            notes=notes,
            overwrite=overwrite,
            expected_revision=expected_revision,
        )

    def delete_preset(
        self,
        name: str,
        *,
        expected_revision: int | None = None,
    ) -> PresetRecord:
        """删除指定预设并更新冻结 State。"""
        with self._lock:
            self._require_revision(expected_revision)
            service = PresetShareService(self.config_service)
            deleted = service.delete(name)
            revision = self._state.revision + 1
            presets = service.list()
            self._state = replace(
                self._state,
                revision=revision,
                config=replace(self._state.config, presets=presets),
                presets=presets,
            )
            return deleted

    def rename_preset(
        self,
        old_name: str,
        new_name: str,
        *,
        overwrite: bool = False,
        expected_revision: int | None = None,
    ) -> PresetRecord:
        """重命名预设；仅显式 overwrite 才允许替换同名项。"""
        with self._lock:
            self._require_revision(expected_revision)
            service = PresetShareService(self.config_service)
            renamed = service.rename(old_name, new_name, overwrite=overwrite)
            revision = self._state.revision + 1
            presets = service.list()
            self._state = replace(
                self._state,
                revision=revision,
                config=replace(self._state.config, presets=presets),
                presets=presets,
            )
            return renamed

    def export_preset_share_code(self, name: str, *, legacy: bool = False) -> str:
        """按预设完整顺序导出；旧版格式无法表示来源。"""
        with self._lock:
            preset = PresetShareService(self.config_service).get(name)
            if preset is None:
                raise FacadeError(f"预设不存在：{name}")
            records_by_ref = {record.ref: record for record in self._state.catalogue.records}
            entries = tuple(
                ShareCodeEntry(
                    mod_id=ref.mod_id,
                    name=(records_by_ref[ref].display_name if ref in records_by_ref else ""),
                    source=ref.source,
                )
                for ref in preset.mods
            )
            game_version = self._state.catalogue.game_version
        service = PresetShareService(self.config_service)
        if legacy:
            return service.encode_legacy_entries(preset.name, entries)
        return service.encode_standard_entries(
            preset.name,
            entries,
            game_version=game_version,
        )

    def import_preset_share_code(self, code: str) -> ShareCodeImportResult:
        """解码分享码并保留当前模组库中未找到的来源。"""
        with self._lock:
            records = self._state.catalogue.records
        return PresetShareService(self.config_service).import_share_code(code, records)

    def import_share_to_draft(
        self,
        code: str,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """解码分享码并按 payload 原顺序载入 draft，不写 options。"""
        self._ensure_profile_for_operation(None)
        result = self.import_preset_share_code(code)
        return self.load_share_result_to_draft(
            result,
            expected_revision=expected_revision,
        )

    def load_share_result_to_draft(
        self,
        result: ShareCodeImportResult,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """直接复用已解码 payload entries，保留来源、顺序和 Missing 并保序去重。"""
        refs: list[ModRef] = []
        seen: set[tuple[ModSource, str]] = set()
        for entry in result.payload.entries:
            source = entry.source
            if source is None:
                source = ModSource.WORKSHOP if entry.mod_id.isdigit() else ModSource.LOCAL
            try:
                ref = ModRef(source, entry.mod_id)
            except ValueError as exc:
                raise FacadeError(f"分享码条目无法构造模组来源：{entry.mod_id!r}") from exc
            dedupe_key = (ref.source, ref.mod_id.casefold())
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            refs.append(ref)
        return self.set_draft_refs(refs, expected_revision=expected_revision)

    def load_preset_draft(
        self,
        name: str,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        """GUI 选择预设时只把预设引用载入草稿，绝不写 options。"""
        self._ensure_profile_for_operation(profile_id)
        self._require_revision(expected_revision)
        with self._lock:
            preset = PresetShareService(self.config_service).get(name)
        if preset is None:
            raise FacadeError(f"预设不存在：{name}")
        return self.set_draft_refs(
            preset.mods,
            expected_revision=expected_revision,
        )

    def apply_preset(
        self,
        name: str,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> OptionsWriteResult:
        """在指定 Profile 中先形成草稿，再通过统一安全写入口应用。"""
        self._ensure_profile_for_operation(profile_id)
        self._require_revision(expected_revision)
        if profile_id is not None and profile_id != self.state.active.profile_id:
            refreshed = self.refresh(profile_id=profile_id)
            if not refreshed.applied:
                raise StaleStateError(
                    expected_revision if expected_revision is not None else self.state.revision,
                    self.state.revision,
                )
        preset = PresetShareService(self.config_service).get(name)
        if preset is None:
            raise FacadeError(f"预设不存在：{name}")
        self.set_draft_refs(preset.mods)
        return self.apply_active()

    def rebuild_vfs(
        self,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> IndexState:
        """显式重建原版与当前激活 Mod 的 VFS 索引。"""
        self._ensure_profile_for_operation(profile_id)
        start_revision = self._require_revision(expected_revision)
        with self._lock:
            game_root = self._state.catalogue.game_root
            docs_root = self._state.catalogue.docs_root
            records = tuple(
                entry.record
                for entry in self._state.active.draft_entries
                if entry.record is not None and not entry.missing
            )
            profile = self._state.active.profile_id
        if game_root is None:
            raise FacadeError("尚未定位游戏根目录，无法建立 VFS 索引。")
        index = VfsIndexService(self.app_paths.vfs_index_file)
        results, sources = self._build_index(
            index,
            game_root=game_root,
            docs_root=docs_root,
            records=records,
            progress=progress,
            cancel=cancel,
        )
        with self._lock:
            if self._state.revision != start_revision:
                return replace(
                    IndexState(
                        status="partial",
                        profile_id=profile,
                        revision=start_revision,
                        results=results,
                        sources=sources,
                        completed_at=int(time.time()),
                        stale=True,
                    ),
                )
            revision = self._state.revision + 1
            status = "partial" if any(result.removed for result in results) else "ready"
            index_state = IndexState(
                status=status,
                profile_id=profile,
                revision=revision,
                results=results,
                sources=sources,
                completed_at=int(time.time()),
            )
            self._state = replace(
                self._state,
                revision=revision,
                active=replace(self._state.active, revision=revision),
                index=index_state,
                conflicts=self._stale_conflicts(revision),
            )
            return index_state

    def analyze_conflicts(
        self,
        *,
        severity: str | None = None,
        profile_id: str | None = None,
        expected_revision: int | None = None,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> ConflictState:
        """重建必要索引后计算 Last Mounted Wins 冲突并可筛选输出。"""
        from goh_mm.core.models import ConflictSeverity

        selected_severity: ConflictSeverity | None = None
        if severity is not None:
            try:
                selected_severity = ConflictSeverity(severity.casefold())
            except ValueError as exc:
                raise FacadeError(f"未知冲突严重度：{severity}") from exc
        self._ensure_profile_for_operation(profile_id)
        start_revision = self._require_revision(expected_revision)
        with self._lock:
            game_root = self._state.catalogue.game_root
            docs_root = self._state.catalogue.docs_root
            active_refs = self._state.active.draft_refs
            records = tuple(
                entry.record
                for entry in self._state.active.draft_entries
                if entry.record is not None and not entry.missing
            )
            profile = self._state.active.profile_id
        if game_root is None:
            raise FacadeError("尚未定位游戏根目录，无法分析冲突。")
        index = VfsIndexService(self.app_paths.vfs_index_file)
        results, sources = self._build_index(
            index,
            game_root=game_root,
            docs_root=docs_root,
            records=records,
            progress=progress,
            cancel=cancel,
        )
        conflict_service = ConflictService(index)
        conflicts = conflict_service.analyze(active_refs)
        overlap_pairs = conflict_service.overlap_pairs(active_refs)
        delete_rules = {
            record.ref: record.delete_paths for record in records if record.delete_paths
        }
        delete_conflicts = conflict_service.analyze_deletes(active_refs, delete_rules)
        summary = self._conflict_summary(conflicts)
        with self._lock:
            if self._state.revision != start_revision:
                return ConflictState(
                    status="stale",
                    profile_id=profile,
                    revision=start_revision,
                    conflicts=(),
                    summary=None,
                    severity_filter=selected_severity,
                    analyzed_at=None,
                    stale=True,
                )
            revision = self._state.revision + 1
            filtered = (
                tuple(item for item in conflicts if item.severity is selected_severity)
                if selected_severity is not None
                else conflicts
            )
            conflict_state = ConflictState(
                status="ready",
                profile_id=profile,
                revision=revision,
                conflicts=filtered,
                summary=summary,
                severity_filter=selected_severity,
                analyzed_at=int(time.time()),
                stale=False,
                delete_conflicts=delete_conflicts,
                overlap_pairs=overlap_pairs,
            )
            index_state = IndexState(
                status="partial" if any(result.removed for result in results) else "ready",
                profile_id=profile,
                revision=revision,
                results=results,
                sources=sources,
                completed_at=int(time.time()),
            )
            self._state = replace(
                self._state,
                revision=revision,
                active=replace(self._state.active, revision=revision),
                index=index_state,
                conflicts=conflict_state,
            )
            return conflict_state

    def read_diff(
        self,
        vfs_path: str,
        *,
        loser: ModRef | None = None,
        ignore_whitespace: bool = False,
    ) -> VfsDiff:
        """读取已分析冲突的 Winner、Loser 与原版三方 Diff。"""
        with self._lock:
            conflicts = self._state.conflicts
            if conflicts.status != "ready" or conflicts.stale:
                raise FacadeError("冲突结果尚未分析或已被新草稿标记为陈旧。")
            matches = tuple(item for item in conflicts.conflicts if item.vfs_path == vfs_path)
        if len(matches) != 1:
            raise FacadeError(f"当前冲突结果中不存在唯一的文件：{vfs_path}")
        index = VfsIndexService(self.app_paths.vfs_index_file)
        return ConflictService(index).read_diff(
            matches[0],
            loser=loser,
            ignore_whitespace=ignore_whitespace,
        )

    def run_static_audit(
        self,
        *,
        refs: Sequence[ModRef] | None = None,
        depth: StaticAuditDepth = "quick",
        progress_cb: Callable[[int, int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> StaticAuditReport:
        """按需建立 VFS 索引并只读运行分层 Mod 静态检查。"""
        with self._lock:
            game_root = self._state.catalogue.game_root
            docs_root = self._state.catalogue.docs_root
            catalogue_records = self._state.catalogue.records
            active_refs = self._state.active.draft_refs
            target_refs = active_refs if refs is None else tuple(refs)
        if game_root is None:
            raise FacadeError("尚未定位游戏根目录，无法执行静态检查。")
        record_by_ref_map = {record.ref: record for record in catalogue_records}
        target_records = tuple(
            record_by_ref_map[ref] for ref in target_refs if ref in record_by_ref_map
        )
        index_records_map = {record.ref: record for record in target_records}
        for ref in active_refs:
            if ref in record_by_ref_map:
                index_records_map.setdefault(ref, record_by_ref_map[ref])
        index = VfsIndexService(self.app_paths.vfs_index_file)
        self._build_index(
            index,
            game_root=game_root,
            docs_root=docs_root,
            records=tuple(index_records_map.values()),
            progress=progress_cb,
            cancel=cancel_check,
        )
        return StaticAuditService(index).audit(
            records=target_records,
            all_catalogue_records=catalogue_records,
            active_refs=active_refs,
            depth=depth,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    def scan_saves(
        self,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> SaveScanResult:
        """只读扫描当前 Profile 的 campaign/save 存档并逐文件隔离错误。"""
        self._ensure_profile_for_operation(profile_id)
        self._require_revision(expected_revision)
        with self._lock:
            options_path = self._state.active.options_path
            records = self._state.catalogue.records
            draft_tokens = self._state.active.draft_tokens
        if options_path is None:
            raise FacadeProfileError("尚未选择 Profile，无法扫描存档。")
        return SaveInspectorService().scan_profile(
            options_path.parent,
            records,
            draft_tokens,
        )

    def apply_save_order(
        self,
        report: SaveModReport,
        *,
        expected_revision: int | None = None,
    ) -> SaveOrderDraftResult:
        """把存档顺序只写入草稿，并明确报告能否继续应用到 options。"""
        service = SaveInspectorService()
        plan: SaveSyncPlan = service.make_sync_plan(report)
        with self._lock:
            self._require_revision(expected_revision)
            profile_path = self._state.active.options_path
            if profile_path is None:
                raise FacadeProfileError("尚未选择 Profile，无法套用存档顺序。")
            try:
                report.save_path.resolve().relative_to(profile_path.parent.resolve())
            except ValueError as exc:
                raise FacadeSafetyError("存档不属于当前 Profile 目录。") from exc
            tokens = plan.load_tokens if plan.can_apply else report.required_tokens
            message = (
                "存档顺序已载入草稿；存在缺失或来源不匹配项，未写 options。"
                if not plan.can_apply
                else "存档顺序已载入草稿；options 未写入。"
            )
        state = self.set_draft_tokens(tokens, expected_revision=expected_revision)
        if not plan.can_apply:
            with self._lock:
                revision = self._state.revision + 1
                issues = tuple(
                    issue for issue in self._state.issues if issue.code != "save-order-missing"
                )
                self._state = replace(
                    self._state,
                    revision=revision,
                    active=replace(self._state.active, revision=revision),
                    issues=(
                        *issues,
                        WorkbenchDiagnostic(
                            code="save-order-missing",
                            message=(
                                f"存档 {report.save_name!r} 含 {len(plan.missing_tokens)} "
                                "个缺失或来源不匹配项；草稿已保留原始 token，options 未写入。"
                            ),
                            path=report.save_path,
                        ),
                    ),
                )
                state = self._state
        return SaveOrderDraftResult(
            can_apply=plan.can_apply,
            missing_tokens=plan.missing_tokens,
            state=state,
            report=report,
            options_written=False,
            message=message,
        )

    def apply_save_order_from_path(
        self,
        save_path: Path,
        *,
        expected_revision: int | None = None,
    ) -> SaveOrderDraftResult:
        """从明确存档路径只读解析后套用 draft。"""
        with self._lock:
            records = self._state.catalogue.records
            active_tokens = self._state.active.draft_tokens
        report = SaveInspectorService().inspect(save_path, records, active_tokens)
        return self.apply_save_order(report, expected_revision=expected_revision)

    def diagnose_log(
        self,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> DiagnosticsReport:
        """扫描日志、崩溃记录、渲染设置与缓存，不启动游戏。"""
        self._ensure_profile_for_operation(profile_id)
        self._require_revision(expected_revision)
        with self._lock:
            docs_root = self._state.catalogue.docs_root
            options_path = self._state.active.options_path
            game_root = self._state.catalogue.game_root
            workshop_root = self._state.catalogue.workshop_root
            available_records = self._state.catalogue.records
        if docs_root is None:
            raise FacadeError("尚未定位 GoH 文档目录，无法诊断日志。")
        extra_issues: list[DiagnosticsIssue] = []
        saved_tokens: tuple[str, ...] = ()
        if options_path is not None:
            try:
                saved_tokens = OptionsService(
                    options_path,
                    self.app_paths.snapshots_dir,
                    guard=self.guard,
                ).read_mod_tokens()
            except (GohMMError, OSError, ValueError) as exc:
                extra_issues.append(
                    DiagnosticsIssue(
                        options_path,
                        "saved_options_unreadable",
                        f"无法读取当前磁盘 options.set 的 Mod 基线：{exc}",
                    )
                )
        save_scan = SaveScanResult(reports=(), issues=())
        if options_path is not None:
            save_scan = SaveInspectorService().scan_profile(
                options_path.parent,
                available_records,
                saved_tokens,
            )
        active_records = tuple(
            entry.record
            for token in saved_tokens
            for entry in (self._entry_for_token(token, available_records),)
            if entry.record is not None and not entry.missing
        )
        extra_issues.extend(
            DiagnosticsIssue(
                item.save_path,
                f"save_scan_{item.code}",
                item.message,
            )
            for item in save_scan.issues
        )
        index: VfsIndexService | None = None
        if self.app_paths.vfs_index_file.is_file():
            index = VfsIndexService(self.app_paths.vfs_index_file)
        app_root = self.app_paths.data_dir.parent if self.app_paths.portable else None
        steam_shader_cache_dir: Path | None = None
        if workshop_root is not None:
            # workshop_root 形如 <steamapps>/workshop/content/400750
            candidate = workshop_root.parent.parent.parent / "shadercache" / "400750"
            if candidate.is_dir():
                steam_shader_cache_dir = candidate
        elif game_root is not None:
            # game_root 形如 <steamapps>/common/<installdir>
            candidate = game_root.parent.parent / "shadercache" / "400750"
            if candidate.is_dir():
                steam_shader_cache_dir = candidate
        report = LogDiagnosticsService().scan(
            docs_root,
            options_path=options_path,
            game_root=game_root,
            workshop_root=workshop_root,
            app_root=app_root,
            active_records=active_records,
            available_records=available_records,
            save_reports=save_scan.reports,
            index=index,
            steam_shader_cache_dir=steam_shader_cache_dir,
        )
        if not extra_issues:
            return report
        return replace(
            report,
            issues=(*report.issues, *extra_issues),
        )

    def diagnose(
        self,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> DiagnosticsReport:
        """GUI 稳定别名：执行完整只读诊断。"""
        return self.diagnose_log(
            profile_id=profile_id,
            expected_revision=expected_revision,
        )

    def export_diagnostic_report(
        self,
        report: DiagnosticsReport,
        destination: Path,
        *,
        redact: bool = True,
    ) -> Path:
        """原子导出诊断报告，并保护全部游戏与用户文档根。"""
        self._assert_export_destination(destination)
        return LogDiagnosticsService.export_report(
            report,
            destination,
            redact=redact,
        )

    def export_report(
        self,
        report: DiagnosticsReport,
        destination: Path,
        *,
        redact: bool = True,
    ) -> Path:
        """GUI 稳定别名：导出诊断报告。"""
        return self.export_diagnostic_report(
            report,
            destination,
            redact=redact,
        )

    def clear_shader_cache(self) -> CacheClearResult:
        """显式备份并清理缓存；调用方必须检查 cleared 与 failure_reason。"""
        with self._lock:
            docs_root = self._state.catalogue.docs_root
        if docs_root is None:
            raise FacadeError("尚未定位 GoH 文档目录，无法清理着色器缓存。")
        return LogDiagnosticsService.clear_shader_cache(
            docs_root,
            self.app_paths.snapshots_dir / "shader_cache",
            guard=self.guard,
        )

    def inspect_import(
        self,
        source: Path,
        target_name: str | None = None,
    ) -> ImportPreview:
        """只读预检导入源，不在游戏目录创建文件。"""
        game_root, local_mods_root = self._require_import_roots()
        return ModImportService(
            game_root,
            self.app_paths.snapshots_dir / "imports",
            local_mods_root=local_mods_root,
            guard=self.guard,
        ).inspect_source(source, target_name)

    def import_mod(
        self,
        source: Path,
        target_name: str | None = None,
        *,
        overwrite: bool = False,
        progress: Callable[[int, int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> ImportResult:
        """显式安全导入；取消结果由调用方检查 cancelled/target_path。"""
        game_root, local_mods_root = self._require_import_roots()
        return ModImportService(
            game_root,
            self.app_paths.snapshots_dir / "imports",
            local_mods_root=local_mods_root,
            guard=self.guard,
        ).import_mod(
            source,
            target_name=target_name,
            overwrite=overwrite,
            progress=progress,
            cancel=cancel,
        )

    def launch(
        self,
        *,
        preset_name: str | None = None,
        mode: str | None = None,
        no_mods: bool | None = None,
        safe: bool | None = None,
        extra_args: str | Sequence[str] | None = None,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> LaunchResult:
        """用户显式调用后安全应用预设并启动 Steam URI 或游戏可执行文件。"""
        self._ensure_profile_for_operation(profile_id)
        self._require_revision(expected_revision)
        if preset_name is not None:
            self.apply_preset(preset_name, profile_id=profile_id)
        game_root = self._require_game_root()
        with self._lock:
            launcher = self._state.config.launcher
        selected_mode = mode or launcher.mode
        if selected_mode not in {"steam", "exe"}:
            raise FacadeError(f"未知启动模式：{selected_mode}")
        resolved_no_mods = launcher.safe_no_mods if no_mods is None else bool(no_mods)
        resolved_safe = launcher.safe_reset_cfg if safe is None else bool(safe)
        arguments = launcher.extra_args if extra_args is None else extra_args
        logger.info(
            "准备启动游戏：mode=%s preset=%s no_mods=%s safe=%s",
            selected_mode,
            preset_name or "-",
            resolved_no_mods,
            resolved_safe,
        )
        service = LauncherService(
            game_root,
            guard=self.guard,
            runner=self.launcher_runner,
            uri_opener=self.launcher_uri_opener,
        )
        return service.launch(
            selected_mode,
            extra_args=arguments,
            no_mods=resolved_no_mods,
            safe=resolved_safe,
        )

    def create_shortcut(
        self,
        preset_name: str,
        output_path: Path,
        workbench_executable: Path,
        *,
        icon_path: Path | None = None,
        overwrite: bool = False,
    ) -> ShortcutResult:
        """显式创建指向本工作台 `--cli launch --preset` 的快捷方式。"""
        if PresetShareService(self.config_service).get(preset_name) is None:
            raise FacadeError(f"预设不存在：{preset_name}")
        game_root = self._require_game_root()
        return LauncherService(
            game_root,
            guard=self.guard,
            runner=self.launcher_runner,
            uri_opener=self.launcher_uri_opener,
        ).create_shortcut(
            preset_name,
            output_path,
            workbench_executable,
            icon_path=icon_path,
            overwrite=overwrite,
        )

    def _require_revision(self, expected_revision: int | None) -> int:
        with self._lock:
            actual = self._state.revision
            if expected_revision is not None and expected_revision != actual:
                raise StaleStateError(expected_revision, actual)
            return actual

    @staticmethod
    def _select_profile(
        *,
        profile_id: str | None,
        configured_profile: str | None,
        discovered_profile: str | None,
        profiles: tuple[ProfileInfo, ...],
        issues: list[WorkbenchDiagnostic],
    ) -> ProfileInfo | None:
        by_id = {profile.profile_id: profile for profile in profiles}
        if profile_id is not None:
            selected = by_id.get(profile_id)
            if selected is None:
                raise FacadeProfileError(f"Profile 不存在或缺少 options.set：{profile_id}")
            return selected
        if configured_profile is not None:
            selected = by_id.get(configured_profile)
            if selected is not None:
                return selected
            if profiles:
                issues.append(
                    WorkbenchDiagnostic(
                        code="configured_profile_missing",
                        message=(
                            f"配置中的 Profile {configured_profile!r} 不存在，已选择最新可用档案。"
                        ),
                    )
                )
        if discovered_profile is not None and discovered_profile in by_id:
            return by_id[discovered_profile]
        return max(profiles, key=lambda item: item.modified_at, default=None)

    def _load_active_state(
        self,
        profile: ProfileInfo | None,
        records: tuple[ModRecord, ...],
        issues: list[WorkbenchDiagnostic],
    ) -> ActiveState:
        if profile is None:
            return ActiveState.empty()
        try:
            service = OptionsService(
                profile.options_path,
                self.app_paths.snapshots_dir,
                guard=self.guard,
            )
            saved_tokens = service.read_mod_tokens()
            duplicate_tokens = service.read_duplicate_tokens()
        except (GohMMError, OSError, ValueError) as exc:
            issues.append(
                WorkbenchDiagnostic(
                    code="options_unreadable",
                    message=f"无法读取 Profile options.set：{exc}",
                    path=profile.options_path,
                )
            )
            return ActiveState(
                status="failed",
                profile_id=profile.profile_id,
                options_path=profile.options_path,
                saved_tokens=(),
                draft_entries=(),
                duplicate_saved_tokens=(),
                duplicate_draft_tokens=(),
                dependencies=None,
                dirty=False,
                loaded_at=int(time.time()),
                revision=0,
            )
        entries = tuple(self._entry_for_token(token, records) for token in saved_tokens)
        return self._active_with_entries(
            entries,
            duplicates=duplicate_tokens,
            revision=self._state.revision,
            profile=profile,
            saved_tokens=saved_tokens,
            duplicate_saved_tokens=duplicate_tokens,
            dirty=False,
            records=records,
        )

    def _active_with_entries(
        self,
        entries: tuple[ActiveEntry, ...],
        *,
        duplicates: tuple[str, ...],
        revision: int,
        profile: ProfileInfo | None = None,
        saved_tokens: tuple[str, ...] | None = None,
        duplicate_saved_tokens: tuple[str, ...] | None = None,
        dirty: bool | None = None,
        records: tuple[ModRecord, ...] | None = None,
    ) -> ActiveState:
        current = self._state.active
        selected_profile_id = profile.profile_id if profile is not None else current.profile_id
        options_path = profile.options_path if profile is not None else current.options_path
        saved = current.saved_tokens if saved_tokens is None else saved_tokens
        saved_duplicates = (
            current.duplicate_saved_tokens
            if duplicate_saved_tokens is None
            else duplicate_saved_tokens
        )
        refs = tuple(entry.ref for entry in entries if entry.ref is not None and not entry.missing)
        dependency_analysis = analyze_dependencies(
            refs,
            self._state.catalogue.records if records is None else records,
        )
        comparison_records = self._state.catalogue.records if records is None else records
        if dirty is None:
            saved_entries = tuple(
                self._entry_for_token(token, comparison_records) for token in saved
            )
            draft_identity = tuple((entry.token, entry.ref, entry.missing) for entry in entries)
            saved_identity = tuple(
                (entry.token, entry.ref, entry.missing) for entry in saved_entries
            )
            dirty = draft_identity != saved_identity
        return ActiveState(
            status="ready" if selected_profile_id is not None else "not_loaded",
            profile_id=selected_profile_id,
            options_path=options_path,
            saved_tokens=tuple(saved),
            draft_entries=entries,
            duplicate_saved_tokens=tuple(saved_duplicates),
            duplicate_draft_tokens=tuple(duplicates),
            dependencies=dependency_analysis,
            dirty=dirty,
            loaded_at=int(time.time()),
            revision=revision,
        )

    def _validate_active_locked(self) -> ActiveValidation:
        active = self._state.active
        issues: list[ValidationIssue] = []
        seen_tokens: set[str] = set()
        for entry in active.draft_entries:
            folded_token = entry.token.casefold()
            if folded_token in seen_tokens:
                issues.append(
                    ValidationIssue(
                        code="duplicate-engine-token",
                        message=(
                            f"草稿包含重复 engine token {entry.token!r}；"
                            "来源或补丁不同也无法安全写入。"
                        ),
                        ref=entry.ref,
                    )
                )
            else:
                seen_tokens.add(folded_token)
            if entry.missing:
                issues.append(
                    ValidationIssue(
                        code="missing-mod",
                        message=(
                            f"缺少可精确匹配的模组：{entry.token}"
                            f"{f'（{entry.missing_reason}）' if entry.missing_reason else ''}"
                        ),
                        ref=entry.ref,
                        path=entry.record.folder_path if entry.record is not None else None,
                    )
                )
                continue
            record = entry.record
            if record is not None and (
                not record.folder_path.is_dir() or record.folder_path.is_symlink()
            ):
                issues.append(
                    ValidationIssue(
                        code="mod-folder-missing",
                        message=f"模组目录已不存在或不是普通目录：{record.folder_path}",
                        ref=record.ref,
                        path=record.folder_path,
                    )
                )
            if record is not None and not record.folder_name_valid:
                issues.append(
                    ValidationIssue(
                        code="invalid-folder-name",
                        message=(
                            f"Mod 目录名不合法，GEM2 将忽略：{record.folder_path.name}"
                            f"{self._parenthetical(record.folder_name_issue)}"
                        ),
                        ref=record.ref,
                        path=record.folder_path,
                    )
                )
            if record is not None and record.version_compat in {
                VersionCompat.OUTDATED,
                VersionCompat.FUTURE,
            }:
                issues.append(
                    ValidationIssue(
                        code="version-incompatible",
                        message=f"模组版本与当前游戏不兼容，GEM2 将禁用：{record.display_name}",
                        ref=record.ref,
                        path=record.folder_path,
                    )
                )
        analysis = analyze_dependencies(active.draft_refs, self._state.catalogue.records)
        for issue in analysis.issues:
            issues.append(
                ValidationIssue(
                    code=f"{issue.kind.value}-dependency",
                    message=issue.message,
                    ref=issue.dependent or issue.dependency,
                )
            )
        return ActiveValidation(
            valid=not issues,
            issues=tuple(issues),
            dependency_analysis=analysis,
        )

    def _options_service(self, profile_id: str | None = None) -> OptionsService:
        active = self._state.active
        selected_id = profile_id or active.profile_id
        if selected_id is None:
            raise FacadeProfileError("尚未选择 Profile，无法访问 options.set。")
        options_path = (
            active.options_path
            if active.profile_id == selected_id and active.options_path is not None
            else self._profile_options_path(selected_id)
        )
        if options_path is None:
            raise FacadeProfileError(f"无法定位 Profile 的 options.set：{selected_id}")
        return OptionsService(
            options_path,
            self.app_paths.snapshots_dir,
            guard=self.guard,
        )

    def _profile_options_path(self, profile_id: str) -> Path | None:
        profile = next(
            (item for item in self._state.catalogue.profiles if item.profile_id == profile_id),
            None,
        )
        if profile is not None:
            return profile.options_path
        docs_root = self._state.catalogue.docs_root
        return docs_root / "profiles" / profile_id / "options.set" if docs_root else None

    def _prune_snapshots(self, service: OptionsService) -> None:
        limit = self._state.config.safety.max_snapshots_per_profile
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise FacadeSafetyError("快照上限必须为正整数；未删除任何快照。")
        snapshots = service.list_snapshots()
        if len(snapshots) <= limit:
            return
        if not snapshots or not self._snapshot_complete(snapshots[0]):
            return
        expected_dir = (service.snapshots_root / service.profile_id).resolve()
        for snapshot in snapshots[limit:]:
            snapshot_path = snapshot.path.resolve()
            metadata_path = snapshot.metadata_path.resolve()
            if snapshot_path.parent != expected_dir or metadata_path.parent != expected_dir:
                raise FacadeSafetyError("快照清单包含越界路径，已停止修剪。")
            if snapshot_path.suffix.casefold() != ".set":
                raise FacadeSafetyError("快照文件扩展名异常，已停止修剪。")
            snapshot_path.unlink()
            metadata_path.unlink(missing_ok=True)

    def _snapshot_complete(self, snapshot: OptionsSnapshot) -> bool:
        if not snapshot.path.is_file() or not snapshot.metadata_path.is_file():
            return False
        try:
            raw = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return False
        return (
            isinstance(raw, dict)
            and raw.get("snapshot_id") == snapshot.snapshot_id
            and raw.get("profile_id") == snapshot.profile_id
            and raw.get("sha256") == snapshot.sha256
        )

    def _ensure_profile_for_operation(self, profile_id: str | None) -> None:
        current = self.state.active.profile_id
        if profile_id is not None and profile_id != current:
            result = self.refresh(profile_id=profile_id)
            if not result.applied:
                raise FacadeError("Profile 切换期间应用状态已变化，请重试。")
        elif self.state.active.status != "ready":
            result = self.refresh()
            if not result.applied:
                raise FacadeError("Profile 加载期间应用状态已变化，请重试。")

    def _build_index(
        self,
        index: VfsIndexService,
        *,
        game_root: Path,
        docs_root: Path | None,
        records: tuple[ModRecord, ...],
        progress: Callable[[int, int], None] | None,
        cancel: Callable[[], bool] | None,
    ) -> tuple[tuple[IndexResult, ...], tuple[str, ...]]:
        results = [
            index.index_vanilla(
                game_root,
                game_log_path=docs_root / "log" / "game.log" if docs_root else None,
                progress=progress,
                cancel=cancel,
            )
        ]
        results.extend(
            index.index_mod(
                record,
                progress=progress,
                cancel=cancel,
            )
            for record in records
        )
        return tuple(results), index.sources()

    @staticmethod
    def _conflict_summary(conflicts: tuple[VfsConflict, ...]) -> ConflictSummary:
        return ConflictSummary.from_conflicts(conflicts)

    @staticmethod
    def _resolve_local_mods_root(config: AppConfig, game_root: Path | None) -> Path | None:
        if config.paths.local_mods_path is not None:
            return config.paths.local_mods_path
        return game_root / "mods" if game_root is not None else None

    def _require_import_roots(self) -> tuple[Path, Path]:
        if self.state.active.status != "ready":
            self._ensure_profile_for_operation(None)
        with self._lock:
            config = self._state.config
            game_root = self._state.catalogue.game_root
        local_mods_root = self._resolve_local_mods_root(config, game_root)
        if game_root is not None and game_root.is_dir():
            return game_root, (local_mods_root or game_root / "mods")
        if local_mods_root is not None and local_mods_root.is_dir():
            return local_mods_root.parent, local_mods_root
        raise FacadeError("尚未定位有效的游戏根目录或本地 Mods 目录。")

    def _require_game_root(self) -> Path:
        if self.state.active.status != "ready":
            self._ensure_profile_for_operation(None)
        with self._lock:
            game_root = self._state.catalogue.game_root
        if game_root is None or not game_root.is_dir():
            raise FacadeError("尚未定位有效的游戏根目录。")
        return game_root

    def _assert_export_destination(self, destination: Path) -> None:
        target = Path(destination).expanduser().resolve(strict=False)
        configured = (
            self._state.config.paths.game_path,
            self._state.config.paths.local_mods_path,
            self._state.config.paths.workshop_path,
            self._state.config.paths.docs_path,
            self._state.catalogue.game_root,
            self._state.catalogue.workshop_root,
            self._state.catalogue.docs_root,
        )
        for root in configured:
            if root is None:
                continue
            resolved_root = Path(root).expanduser().resolve(strict=False)
            if target == resolved_root or target.is_relative_to(resolved_root):
                raise FacadeSafetyError(f"拒绝导出到游戏、Workshop 或 GoH 文档敏感目录：{target}")

    @staticmethod
    def _parenthetical(value: str | None) -> str:
        return f"（{value}）" if value else ""

    def _entry_for_token(
        self,
        token: str,
        records: tuple[ModRecord, ...],
    ) -> ActiveEntry:
        normalized, _ = normalize_mod_tokens((token,))
        canonical = normalized[0]
        base, _, patch_text = canonical.rpartition(":")
        patch_id = int(patch_text) if patch_text.isdigit() else 0
        matches: list[ModRecord] = []
        for record in records:
            if record.ref.source is ModSource.WORKSHOP:
                if record.ref.options_token(0).casefold() == canonical.casefold():
                    matches.append(record)
                continue
            record_base, _, _ = record.ref.options_token(0).rpartition(":")
            if record_base != base.casefold():
                continue
            if patch_id != 0 and patch_id not in record.patch_ids:
                continue
            matches.append(record)
        matches.sort(
            key=lambda item: (
                0 if item.ref.source is ModSource.WORKSHOP else 1,
                str(item.ref).casefold(),
            )
        )
        if matches:
            record = matches[0]
            return ActiveEntry(
                token=canonical,
                ref=record.ref,
                record=record,
                patch_id=patch_id,
                missing=False,
            )
        return ActiveEntry(
            token=canonical,
            ref=self._infer_missing_ref(canonical),
            record=None,
            patch_id=patch_id,
            missing=True,
            missing_reason="当前模组库中没有与该 engine token 精确匹配的记录。",
        )

    def _entry_for_explicit_ref(
        self,
        ref: ModRef,
        token: str,
        records: tuple[ModRecord, ...],
    ) -> ActiveEntry:
        """按显式来源解析记录，相同 token 的其它来源不能冒充匹配。"""
        normalized, _ = normalize_mod_tokens((token,))
        canonical = normalized[0]
        base, _, patch_text = canonical.rpartition(":")
        patch_id = int(patch_text) if patch_text.isdigit() else 0
        expected_base, _, _ = ref.options_token(0).rpartition(":")
        if base.casefold() != expected_base.casefold():
            raise FacadeError(f"显式来源 {ref} 与 engine token {canonical!r} 不匹配。")

        record = next((item for item in records if item.ref == ref), None)
        if (
            record is not None
            and ref.source is ModSource.LOCAL
            and patch_id != 0
            and patch_id not in record.patch_ids
        ):
            record = None
        if record is not None and ref.source is ModSource.WORKSHOP:
            canonical = record.ref.options_token(0)
            patch_id = 0
        if record is not None:
            return ActiveEntry(
                token=canonical,
                ref=ref,
                record=record,
                patch_id=patch_id,
                missing=False,
            )

        collision = next(
            (
                item
                for item in records
                if item.ref != ref and item.ref.options_token(0).casefold() == canonical.casefold()
            ),
            None,
        )
        reason = f"明确来源 {ref} 未安装"
        if collision is not None:
            reason += f"；相同 engine token 属于 {collision.ref}，不能替代"
        return ActiveEntry(
            token=canonical,
            ref=ref,
            record=None,
            patch_id=patch_id,
            missing=True,
            missing_reason=f"{reason}。",
        )

    def _entry_for_preserved_entry(
        self,
        entry: ActiveEntry,
        records: tuple[ModRecord, ...],
    ) -> ActiveEntry:
        if entry.ref is None:
            return replace(
                entry,
                record=None,
                missing=True,
                missing_reason="无法构造来源引用，已保留原始 engine token。",
            )
        return self._entry_for_explicit_ref(entry.ref, entry.token, records)

    @staticmethod
    def _duplicate_engine_tokens(entries: tuple[ActiveEntry, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        duplicates: list[str] = []
        for entry in entries:
            folded = entry.token.casefold()
            if folded in seen:
                duplicates.append(entry.token)
            else:
                seen.add(folded)
        return tuple(duplicates)

    @staticmethod
    def _infer_missing_ref(token: str) -> ModRef:
        base, _, _ = token.rpartition(":")
        if base.casefold().startswith("mod_"):
            workshop_id = base[4:]
            if workshop_id.isdigit():
                return ModRef(ModSource.WORKSHOP, workshop_id)
        return ModRef(ModSource.LOCAL, base)

    def _preferred_token_for_ref(self, ref: ModRef) -> str:
        for entry in self._state.active.draft_entries:
            if entry.ref == ref:
                return entry.token
        for token in self._state.active.saved_tokens:
            entry = self._entry_for_token(token, self._state.catalogue.records)
            if entry.ref == ref:
                return entry.token
        record = next(
            (item for item in self._state.catalogue.records if item.ref == ref),
            None,
        )
        if record is None:
            return ref.options_token(0)
        if record.ref.source is ModSource.LOCAL and record.patch_ids:
            return record.ref.options_token(max(record.patch_ids))
        return record.ref.options_token(0)

    def _stale_conflicts(self, revision: int) -> ConflictState:
        state = self._state.conflicts
        if state.status == "not_analyzed":
            return state
        return replace(
            state,
            status="stale",
            revision=revision,
            stale=True,
        )
