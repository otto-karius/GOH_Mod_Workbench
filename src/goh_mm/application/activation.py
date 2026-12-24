"""activation use cases for the workbench."""

from __future__ import annotations

import logging
from dataclasses import replace

from goh_mm.application import catalogue, developer, snapshots
from goh_mm.application.session import (
    FacadeSafetyError,
    FacadeValidationError,
    WorkbenchSession,
)
from goh_mm.application.state import (
    ActiveValidation,
    ValidationIssue,
)
from goh_mm.core.models import (
    ModRef,
    ModSource,
    OptionsWriteResult,
    VersionCompat,
)
from goh_mm.services.mod_import_service import ManagedModTransactionPipeline
from goh_mm.services.options_service import (
    analyze_dependencies,
)
from goh_mm.services.patch_service import Output, materialize
from goh_mm.services.vfs_index_service import VfsIndexService

logger = logging.getLogger(__name__)


def validate_active(session: WorkbenchSession) -> ActiveValidation:
    """验证缺失项、引擎非法目录、版本兼容和依赖问题。"""
    with session._lock:
        return _validate_active_locked(session)


def apply_active(
    session: WorkbenchSession,
    *,
    expected_revision: int | None = None,
    reason: str = "应用 options.set 前自动备份",
) -> OptionsWriteResult:
    """显式应用草稿；写入、进程锁与快照完全交给 OptionsService。"""
    with session._lock:
        session._require_revision(expected_revision)
        validation = _validate_active_locked(session)
        if not validation.valid:
            raise FacadeValidationError(validation)
        service = snapshots._options_service(session)
        result = service.write_mod_tokens(
            session._state.active.draft_tokens,
            reason=reason,
        )
        logger.info(
            "应用 active 到 options.set：profile=%s changed=%s mods=%d",
            service.profile_id,
            result.changed,
            len(result.normalized_tokens),
        )
        snapshots._prune_snapshots(session, service)
        revision = session._state.revision + (1 if result.changed else 0)
        entries = tuple(
            catalogue._entry_for_token(session, token, session._state.catalogue.records)
            for token in result.normalized_tokens
        )
        active = catalogue._active_with_entries(
            session,
            entries,
            duplicates=result.duplicate_tokens,
            revision=revision,
            profile=None,
            saved_tokens=result.normalized_tokens,
            duplicate_saved_tokens=result.duplicate_tokens,
            dirty=False,
        )
        session._state = replace(
            session._state,
            revision=revision,
            active=active,
            conflicts=session._stale_conflicts(revision),
        )
        return result


def validate_active_state(session: WorkbenchSession) -> ActiveValidation:
    """兼容 GUI 的显式命名，返回与 validate_active 相同的冻结结果。"""
    return validate_active(session)


def _validate_active_locked(session: WorkbenchSession) -> ActiveValidation:
    active = session._state.active
    issues: list[ValidationIssue] = []
    seen_tokens: set[str] = set()
    for entry in active.draft_entries:
        folded_token = entry.token.casefold()
        if folded_token in seen_tokens:
            issues.append(
                ValidationIssue(
                    code="duplicate-engine-token",
                    message=(
                        f"草稿包含重复 engine token {entry.token!r}；来源或补丁不同也无法安全写入。"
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
                        f"{_parenthetical(record.folder_name_issue)}"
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
    analysis = analyze_dependencies(active.draft_refs, session._state.catalogue.records)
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


def _parenthetical(value: str | None) -> str:
    return f"（{value}）" if value else ""


def update_patch(
    session: WorkbenchSession,
    plans: list[tuple[Output, dict[int, str]]] | None,
    *,
    expected_revision: int,
) -> tuple[str, ...]:
    """Install or retire the managed patch. Only the in-memory order is updated."""
    with session._lock:
        session._require_revision(expected_revision)
        active = session.state.active
        if not active.profile_id or active.status != "ready":
            raise FacadeSafetyError("没有可用档案。")
        game, mods = developer._require_import_roots(session)
        pipe = ManagedModTransactionPipeline(
            game, mods, session.app_paths.snapshots_dir / "imports", session.guard
        )
        ref = ModRef(ModSource.LOCAL, pipe.PATCH)
        if any(
            e.ref is None or (e.ref != ref and e.token.casefold().split(":")[0] == pipe.PATCH)
            for e in active.draft_entries
        ):
            raise FacadeSafetyError("草稿存在来源歧义，无法安全更新补丁。")
        warnings = []
        if plans is None:
            pipe.remove_patch()
        else:
            index = VfsIndexService(session.app_paths.vfs_index_file)
            files = materialize(index, active.profile_id, plans)
            _, warnings = pipe.install_patch(files)
        refreshed = catalogue.refresh(session, active.profile_id)
        if not refreshed.applied:
            raise FacadeSafetyError("补丁目录已更新，请刷新模组清单。")
        entries = tuple(e for e in active.draft_entries if e.ref != ref)
        if plans is not None:
            entry = catalogue._entry_for_explicit_ref(
                session, ref, ref.options_token(0), session.state.catalogue.records
            )
            entries += (entry,)
        revision = session.state.revision + 1
        session._state = replace(
            session.state,
            revision=revision,
            active=catalogue._active_with_entries(
                session,
                entries,
                duplicates=catalogue._duplicate_engine_tokens(entries),
                revision=revision,
            ),
            conflicts=session._stale_conflicts(revision),
        )
        return tuple(warnings)
