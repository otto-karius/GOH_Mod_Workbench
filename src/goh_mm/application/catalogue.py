"""catalogue use cases for the workbench."""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from goh_mm import __version__ as APP_VERSION
from goh_mm.application.session import (
    FacadeError,
    FacadeProfileError,
    WorkbenchSession,
)
from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    DependencyPlan,
    IndexState,
    RefreshResult,
    WorkbenchDiagnostic,
    WorkbenchState,
)
from goh_mm.core.exceptions import GohMMError
from goh_mm.core.gem_parser import normalize_mod_tokens
from goh_mm.core.models import (
    AppConfig,
    CatalogueDiagnostic,
    ConfigPaths,
    LauncherSettings,
    ModRecord,
    ModRef,
    ModSource,
    ProcessStatus,
    ProfileInfo,
    SafetySettings,
    SteamDiscoveryResult,
    UiSettings,
    UpdateSettings,
    WorkshopMeta,
)
from goh_mm.services.catalogue_service import CatalogueService
from goh_mm.services.options_service import (
    OptionsService,
    analyze_dependencies,
)
from goh_mm.services.update_service import UpdateCheckResult, UpdateService
from goh_mm.services.workshop_history import changes, dlc_status

logger = logging.getLogger(__name__)


def refresh(
    session: WorkbenchSession,
    profile_id: str | None = None,
    *,
    expected_revision: int | None = None,
) -> RefreshResult:
    """显式执行只读发现、模组扫描与 options 读取。"""
    start_revision = session._require_revision(expected_revision)
    issues: list[WorkbenchDiagnostic] = []
    discovered: SteamDiscoveryResult | None = None
    try:
        discovered = session.discovery.discover()
    except (GohMMError, OSError, ValueError) as exc:
        issues.append(
            WorkbenchDiagnostic(
                code="discovery_failed",
                message=f"Steam 或游戏目录探测失败：{exc}",
            )
        )

    config = session.config_service.load()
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
            profiles = session.discovery.discover_profiles(docs_root)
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
            workshop_items = session.discovery.parse_workshop_metadata(workshop_root.parent.parent)
        except (GohMMError, OSError, ValueError) as exc:
            issues.append(
                WorkbenchDiagnostic(
                    code="workshop_metadata_failed",
                    message=f"手动 Workshop 元数据读取失败：{exc}",
                    path=workshop_root,
                )
            )

    selected_profile = _select_profile(
        profile_id=profile_id,
        configured_profile=config.paths.active_profile_id,
        discovered_profile=discovered_active_profile,
        profiles=profiles,
        issues=issues,
    )
    if selected_profile is not None and selected_profile.game_version is not None:
        game_version = selected_profile.game_version
    elif game_root is not None and docs_root is not None:
        game_version = session.discovery.discover_game_version(game_root, docs_root)

    local_mods_root = _resolve_local_mods_root(config, game_root)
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

    active = _load_active_state(session, selected_profile, records, issues)
    from sqlite3 import Error as SqlError

    try:
        drift = changes(
            session.app_paths.data_dir / "workshop.sqlite", active.profile_id or "", workshop_items
        )
    except (GohMMError, OSError, SqlError) as exc:
        issues.append(WorkbenchDiagnostic(code="history_failed", message=str(exc), path=None))
        drift = ()
    dlc = dlc_status(docs_root / "log" / "game.log") if docs_root else {}
    process_status = session.guard.status()
    now = int(time.time())

    with session._lock:
        if session._state.revision != start_revision:
            return RefreshResult(applied=False, stale=True, state=session._state)
        revision = session._state.revision + 1
        latest_ui = session.config_service.load().ui
        state_config = replace(
            config,
            ui=replace(config.ui, window_geometry=latest_ui.window_geometry),
        )
        previous_active = session._state.active
        should_preserve_draft = (
            selected_profile is not None
            and previous_active.profile_id == selected_profile.profile_id
            and previous_active.dirty
        )
        if should_preserve_draft:
            preserved_entries = tuple(
                _entry_for_preserved_entry(session, entry, records)
                for entry in previous_active.draft_entries
            )
            active = _active_with_entries(
                session,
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
            workshop_items=workshop_items,
            workshop_changes=drift,
            dlc=tuple(dlc.items()),
            build_id=(
                discovered.manifest.build_id
                if discovered is not None and game_root == discovered.game_root
                else None
            ),
        )
        session._state = WorkbenchState(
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
        return RefreshResult(applied=True, stale=False, state=session._state)


def update_settings(
    session: WorkbenchSession,
    *,
    paths: ConfigPaths | None = None,
    ui: UiSettings | None = None,
    launcher: LauncherSettings | None = None,
    safety: SafetySettings | None = None,
    update: UpdateSettings | None = None,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """只更新显式配置段；保留最新预设、草稿和其他未变配置。"""
    with session._lock:
        session._require_revision(expected_revision)
        latest = session.config_service.load()
        path_change = paths is not None and paths != latest.paths
        updated = replace(
            latest,
            paths=latest.paths if paths is None else paths,
            ui=latest.ui if ui is None else ui,
            launcher=latest.launcher if launcher is None else launcher,
            safety=latest.safety if safety is None else safety,
            update=latest.update if update is None else update,
        )
        session.config_service.save(updated)
        revision = session._state.revision + 1
        issues = tuple(issue for issue in session._state.issues if issue.code != "refresh-required")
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
        session._state = replace(
            session._state,
            revision=revision,
            config=updated,
            presets=updated.presets,
            issues=issues,
        )
        return session._state


def check_for_updates(
    session: WorkbenchSession,
    *,
    current_version: str = APP_VERSION,
    service: UpdateService | None = None,
) -> UpdateCheckResult:
    """在只读状态下查询 GitHub Releases 最新版本（方案 A）。"""
    checker = service or UpdateService()
    return checker.check_latest(current_version=current_version)


def update_window_geometry(
    session: WorkbenchSession,
    window_geometry: tuple[int, int, int, int],
) -> WorkbenchState:
    """在 Facade 锁内仅合并窗口几何，不影响业务 revision。"""
    if (
        len(window_geometry) != 4
        or any(isinstance(value, bool) or not isinstance(value, int) for value in window_geometry)
        or window_geometry[2] <= 0
        or window_geometry[3] <= 0
    ):
        raise FacadeError("窗口几何必须是包含正宽高的四个整数。")
    with session._lock:
        latest = session.config_service.load()
        updated = replace(
            latest,
            ui=replace(latest.ui, window_geometry=window_geometry),
        )
        session.config_service.save(updated)
        session._state = replace(
            session._state,
            config=updated,
            presets=updated.presets,
        )
        return session._state


def poll_process_status(session: WorkbenchSession) -> ProcessStatus:
    """轻量更新进程状态；仅状态真实变化时才更新不可变快照。"""
    status = session.guard.status()
    with session._lock:
        if status != session._state.process_status:
            logger.info(
                "检测到游戏进程状态变化：running=%s pid=%s",
                status.running,
                status.pid,
            )
            session._state = replace(session._state, process_status=status)
    return status


def set_draft_tokens(
    session: WorkbenchSession,
    tokens: tuple[str, ...] | list[str],
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """用原始 engine token 设置草稿，未知 ID 作为缺失项原位保留。"""
    normalized, duplicates = normalize_mod_tokens(tokens)
    with session._lock:
        session._require_revision(expected_revision)
        revision = session._state.revision + 1
        entries = tuple(
            _entry_for_token(session, token, session._state.catalogue.records)
            for token in normalized
        )
        active = _active_with_entries(
            session,
            entries,
            duplicates=duplicates,
            revision=revision,
        )
        conflicts = session._stale_conflicts(revision)
        session._state = replace(
            session._state,
            revision=revision,
            active=active,
            conflicts=conflicts,
        )
        return session._state


def set_draft_refs(
    session: WorkbenchSession,
    refs: tuple[ModRef, ...] | list[ModRef],
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """用显式来源引用设置草稿，不从相同 engine token 猜测来源。"""
    with session._lock:
        session._require_revision(expected_revision)
        revision = session._state.revision + 1
        records = session._state.catalogue.records
        entries = tuple(
            _entry_for_explicit_ref(
                session,
                ref,
                _preferred_token_for_ref(session, ref),
                records,
            )
            for ref in refs
        )
        duplicates = _duplicate_engine_tokens(entries)
        if duplicates:
            rendered = "、".join(repr(token) for token in duplicates)
            raise FacadeError(f"显式 refs 包含无法同时表示的重复 engine token：{rendered}")
        active = _active_with_entries(
            session,
            entries,
            duplicates=(),
            revision=revision,
        )
        session._state = replace(
            session._state,
            revision=revision,
            active=active,
            conflicts=session._stale_conflicts(revision),
        )
        return session._state


def select_profile(
    session: WorkbenchSession,
    profile_id: str,
    *,
    expected_revision: int | None = None,
) -> RefreshResult:
    """显式切换 Profile，并复用完整只读刷新流程。"""
    return refresh(session, profile_id, expected_revision=expected_revision)


def discard_draft(
    session: WorkbenchSession,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """显式丢弃草稿并恢复当前已保存顺序，不修改 options。"""
    with session._lock:
        session._require_revision(expected_revision)
        active = session._state.active
        if active.status != "ready":
            raise FacadeProfileError("当前没有可丢弃的草稿。")
        revision = session._state.revision + 1
        entries = tuple(
            _entry_for_token(session, token, session._state.catalogue.records)
            for token in active.saved_tokens
        )
        restored = _active_with_entries(
            session,
            entries,
            duplicates=active.duplicate_saved_tokens,
            revision=revision,
            saved_tokens=active.saved_tokens,
            duplicate_saved_tokens=active.duplicate_saved_tokens,
            dirty=False,
        )
        session._state = replace(
            session._state,
            revision=revision,
            active=restored,
            conflicts=session._stale_conflicts(revision),
        )
        return session._state


def add_mod(
    session: WorkbenchSession,
    ref: ModRef,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """把来源明确的新增项追加到草稿末尾。"""
    with session._lock:
        session._require_revision(expected_revision)
        if any(entry.ref == ref for entry in session._state.active.draft_entries):
            return session._state
        refs = (*session._state.active.all_draft_refs, ref)
        return set_draft_refs(session, refs, expected_revision=expected_revision)


def remove_mod(
    session: WorkbenchSession,
    ref: ModRef,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """按完整来源引用从草稿移除，不删除任何磁盘 Mod。"""
    with session._lock:
        session._require_revision(expected_revision)
        refs = tuple(entry.ref for entry in session._state.active.draft_entries if entry.ref != ref)
        if any(item is None for item in refs):
            raise FacadeError("草稿含无法构造来源的条目，不能安全重排。")
        return set_draft_refs(
            session,
            tuple(item for item in refs if item is not None),
            expected_revision=expected_revision,
        )


def move_mod(
    session: WorkbenchSession,
    ref: ModRef,
    offset: int,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """按给定偏移移动一个草稿项，边界外移动保持稳定。"""
    if offset == 0:
        return session.state
    with session._lock:
        session._require_revision(expected_revision)
        refs = list(session._state.active.all_draft_refs)
        index = next(
            (
                index
                for index, entry in enumerate(session._state.active.draft_entries)
                if entry.ref == ref
            ),
            None,
        )
        if index is None:
            raise FacadeError(f"草稿中不存在模组：{ref}")
        destination = max(0, min(len(refs) - 1, index + offset))
        if destination == index:
            return session._state
        moved = refs.pop(index)
        refs.insert(destination, moved)
        return set_draft_refs(session, refs, expected_revision=expected_revision)


def reorder_draft(
    session: WorkbenchSession,
    refs: Sequence[ModRef],
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """按完整 refs 重排草稿，保留 Missing 与显式来源。"""
    with session._lock:
        session._require_revision(expected_revision)
        current_refs = session._state.active.all_draft_refs
        ordered = sorted(refs, key=str)
        current_ordered = sorted(current_refs, key=str)
        if len(ordered) != len(current_ordered) or ordered != current_ordered:
            raise FacadeError("重排引用必须与当前草稿的完整来源集合完全一致。")
        return set_draft_refs(session, tuple(refs), expected_revision=expected_revision)


def reorder_draft_tokens(
    session: WorkbenchSession,
    tokens: Sequence[str],
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """按现有唯一 token 映射重排，保留每个条目的显式期望 ref。"""
    normalized: list[str] = []
    for token in tokens:
        values, _ = normalize_mod_tokens((token,))
        normalized.append(values[0])
    with session._lock:
        session._require_revision(expected_revision)
        entries = session._state.active.draft_entries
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
                raise FacadeError(f"草稿 token {entry.token!r} 存在来源歧义，不能按 token 重排。")
            by_token[folded] = entry
        refs: list[ModRef] = []
        for token in normalized:
            entry = by_token[token.casefold()]
            if entry.ref is None:
                raise FacadeError(f"无法从 engine token {entry.token!r} 构造模组来源引用。")
            refs.append(entry.ref)
        return set_draft_refs(session, refs, expected_revision=expected_revision)


def plan_dependencies(
    session: WorkbenchSession,
    refs: Sequence[ModRef] | None = None,
) -> DependencyPlan:
    """使用 OptionsService 依赖分析补入可安装前置并给出稳定方案。"""
    with session._lock:
        requested = tuple(refs if refs is not None else session._state.active.draft_refs)
        records = session._state.catalogue.records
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
                dependent_index = planned.index(dependent) if dependent in planned else len(planned)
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
    session: WorkbenchSession,
    ref: ModRef,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """追加一个模组并一并激活所有已安装前置。"""
    with session._lock:
        session._require_revision(expected_revision)
        refs = tuple(dict.fromkeys((*session._state.active.draft_refs, ref)))
    plan = plan_dependencies(session, refs)
    return set_draft_refs(session, plan.planned_refs, expected_revision=expected_revision)


def sort_draft(
    session: WorkbenchSession,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """稳定拓扑排序草稿；缺失、成环或无需重排时保留原顺序与冲突缓存并写回依赖分析。"""
    with session._lock:
        session._require_revision(expected_revision)
        active = session._state.active
        analysis = analyze_dependencies(active.draft_refs, session._state.catalogue.records)
        if (
            active.missing_entries
            or analysis.missing
            or analysis.cycles
            or analysis.sorted_refs is None
            or analysis.sorted_refs == active.draft_refs
        ):
            session._state = replace(
                session._state,
                active=replace(active, dependencies=analysis),
            )
            return session._state
        ordered_refs = analysis.sorted_refs
    return reorder_draft(session, ordered_refs, expected_revision=expected_revision)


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
    session: WorkbenchSession,
    profile: ProfileInfo | None,
    records: tuple[ModRecord, ...],
    issues: list[WorkbenchDiagnostic],
) -> ActiveState:
    if profile is None:
        return ActiveState.empty()
    try:
        service = OptionsService(
            profile.options_path,
            session.app_paths.snapshots_dir,
            guard=session.guard,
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
    entries = tuple(_entry_for_token(session, token, records) for token in saved_tokens)
    return _active_with_entries(
        session,
        entries,
        duplicates=duplicate_tokens,
        revision=session._state.revision,
        profile=profile,
        saved_tokens=saved_tokens,
        duplicate_saved_tokens=duplicate_tokens,
        dirty=False,
        records=records,
    )


def _active_with_entries(
    session: WorkbenchSession,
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
    current = session._state.active
    selected_profile_id = profile.profile_id if profile is not None else current.profile_id
    options_path = profile.options_path if profile is not None else current.options_path
    saved = current.saved_tokens if saved_tokens is None else saved_tokens
    saved_duplicates = (
        current.duplicate_saved_tokens if duplicate_saved_tokens is None else duplicate_saved_tokens
    )
    refs = tuple(entry.ref for entry in entries if entry.ref is not None and not entry.missing)
    dependency_analysis = analyze_dependencies(
        refs,
        session._state.catalogue.records if records is None else records,
    )
    comparison_records = session._state.catalogue.records if records is None else records
    if dirty is None:
        saved_entries = tuple(
            _entry_for_token(session, token, comparison_records) for token in saved
        )
        draft_identity = tuple((entry.token, entry.ref, entry.missing) for entry in entries)
        saved_identity = tuple((entry.token, entry.ref, entry.missing) for entry in saved_entries)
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


def _ensure_profile_for_operation(session: WorkbenchSession, profile_id: str | None) -> None:
    current = session.state.active.profile_id
    if profile_id is not None and profile_id != current:
        result = refresh(session, profile_id=profile_id)
        if not result.applied:
            raise FacadeError("Profile 切换期间应用状态已变化，请重试。")
    elif session.state.active.status != "ready":
        result = refresh(session)
        if not result.applied:
            raise FacadeError("Profile 加载期间应用状态已变化，请重试。")


def _resolve_local_mods_root(config: AppConfig, game_root: Path | None) -> Path | None:
    if config.paths.local_mods_path is not None:
        return config.paths.local_mods_path
    return game_root / "mods" if game_root is not None else None


def _entry_for_token(
    session: WorkbenchSession,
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
        ref=_infer_missing_ref(canonical),
        record=None,
        patch_id=patch_id,
        missing=True,
        missing_reason="当前模组库中没有与该 engine token 精确匹配的记录。",
    )


def _entry_for_explicit_ref(
    session: WorkbenchSession,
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
    session: WorkbenchSession,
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
    return _entry_for_explicit_ref(session, entry.ref, entry.token, records)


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


def _infer_missing_ref(token: str) -> ModRef:
    base, _, _ = token.rpartition(":")
    if base.casefold().startswith("mod_"):
        workshop_id = base[4:]
        if workshop_id.isdigit():
            return ModRef(ModSource.WORKSHOP, workshop_id)
    return ModRef(ModSource.LOCAL, base)


def _preferred_token_for_ref(session: WorkbenchSession, ref: ModRef) -> str:
    for entry in session._state.active.draft_entries:
        if entry.ref == ref:
            return entry.token
    for token in session._state.active.saved_tokens:
        entry = _entry_for_token(session, token, session._state.catalogue.records)
        if entry.ref == ref:
            return entry.token
    record = next(
        (item for item in session._state.catalogue.records if item.ref == ref),
        None,
    )
    if record is None:
        return ref.options_token(0)
    if record.ref.source is ModSource.LOCAL and record.patch_ids:
        return record.ref.options_token(max(record.patch_ids))
    return record.ref.options_token(0)
