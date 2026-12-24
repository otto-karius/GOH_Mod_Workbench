"""vfs use cases for the workbench."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

from goh_mm.application import catalogue
from goh_mm.application.session import (
    FacadeError,
    WorkbenchSession,
)
from goh_mm.application.state import (
    ConflictState,
    ConflictSummary,
    IndexState,
)
from goh_mm.core.models import (
    IndexResult,
    ModRecord,
    ModRef,
    VfsConflict,
    VfsDiff,
)
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.po_service import po_conflicts
from goh_mm.services.static_audit_service import (
    StaticAuditDepth,
    StaticAuditReport,
    StaticAuditService,
)
from goh_mm.services.vfs_index_service import VfsIndexService


def rebuild_vfs(
    session: WorkbenchSession,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> IndexState:
    """显式重建原版与当前激活 Mod 的 VFS 索引。"""
    catalogue._ensure_profile_for_operation(session, profile_id)
    start_revision = session._require_revision(expected_revision)
    with session._lock:
        game_root = session._state.catalogue.game_root
        docs_root = session._state.catalogue.docs_root
        records = tuple(
            entry.record
            for entry in session._state.active.draft_entries
            if entry.record is not None and not entry.missing
        )
        profile = session._state.active.profile_id
    if game_root is None:
        raise FacadeError("尚未定位游戏根目录，无法建立 VFS 索引。")
    index = VfsIndexService(session.app_paths.vfs_index_file)
    results, sources = _build_index(
        session,
        index,
        game_root=game_root,
        docs_root=docs_root,
        records=records,
        progress=progress,
        cancel=cancel,
    )
    with session._lock:
        if session._state.revision != start_revision:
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
        revision = session._state.revision + 1
        status = "partial" if any(result.removed for result in results) else "ready"
        index_state = IndexState(
            status=status,
            profile_id=profile,
            revision=revision,
            results=results,
            sources=sources,
            completed_at=int(time.time()),
        )
        session._state = replace(
            session._state,
            revision=revision,
            active=replace(session._state.active, revision=revision),
            index=index_state,
            conflicts=session._stale_conflicts(revision),
        )
        return index_state


def analyze_conflicts(
    session: WorkbenchSession,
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
    catalogue._ensure_profile_for_operation(session, profile_id)
    start_revision = session._require_revision(expected_revision)
    with session._lock:
        game_root = session._state.catalogue.game_root
        docs_root = session._state.catalogue.docs_root
        active_refs = session._state.active.draft_refs
        records = tuple(
            entry.record
            for entry in session._state.active.draft_entries
            if entry.record is not None and not entry.missing
        )
        profile = session._state.active.profile_id
    if game_root is None:
        raise FacadeError("尚未定位游戏根目录，无法分析冲突。")
    index = VfsIndexService(session.app_paths.vfs_index_file)
    results, sources = _build_index(
        session,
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
    delete_rules = {record.ref: record.delete_paths for record in records if record.delete_paths}
    delete_conflicts = conflict_service.analyze_deletes(active_refs, delete_rules)
    collisions, po_issues = po_conflicts(index, active_refs)
    summary = _conflict_summary(conflicts)
    with session._lock:
        if session._state.revision != start_revision:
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
        revision = session._state.revision + 1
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
            po_conflicts=collisions,
            po_issues=po_issues,
        )
        index_state = IndexState(
            status="partial" if any(result.removed for result in results) else "ready",
            profile_id=profile,
            revision=revision,
            results=results,
            sources=sources,
            completed_at=int(time.time()),
        )
        session._state = replace(
            session._state,
            revision=revision,
            active=replace(session._state.active, revision=revision),
            index=index_state,
            conflicts=conflict_state,
        )
        return conflict_state


def read_diff(
    session: WorkbenchSession,
    vfs_path: str,
    *,
    loser: ModRef | None = None,
    ignore_whitespace: bool = False,
) -> VfsDiff:
    """读取已分析冲突的 Winner、Loser 与原版三方 Diff。"""
    with session._lock:
        conflicts = session._state.conflicts
        if conflicts.status != "ready" or conflicts.stale:
            raise FacadeError("冲突结果尚未分析或已被新草稿标记为陈旧。")
        matches = tuple(item for item in conflicts.conflicts if item.vfs_path == vfs_path)
    if len(matches) != 1:
        raise FacadeError(f"当前冲突结果中不存在唯一的文件：{vfs_path}")
    index = VfsIndexService(session.app_paths.vfs_index_file)
    return ConflictService(index).read_diff(
        matches[0],
        loser=loser,
        ignore_whitespace=ignore_whitespace,
    )


def run_static_audit(
    session: WorkbenchSession,
    *,
    refs: Sequence[ModRef] | None = None,
    depth: StaticAuditDepth = "quick",
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> StaticAuditReport:
    """按需建立 VFS 索引并只读运行分层 Mod 静态检查。"""
    with session._lock:
        game_root = session._state.catalogue.game_root
        docs_root = session._state.catalogue.docs_root
        catalogue_records = session._state.catalogue.records
        active_refs = session._state.active.draft_refs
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
    index = VfsIndexService(session.app_paths.vfs_index_file)
    _build_index(
        session,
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


def _build_index(
    session: WorkbenchSession,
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


def _conflict_summary(conflicts: tuple[VfsConflict, ...]) -> ConflictSummary:
    return ConflictSummary.from_conflicts(conflicts)
