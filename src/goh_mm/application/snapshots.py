"""snapshots use cases for the workbench."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from goh_mm.application import catalogue
from goh_mm.application.session import (
    FacadeProfileError,
    FacadeSafetyError,
    WorkbenchSession,
)
from goh_mm.application.state import (
    SaveOrderDraftResult,
    SnapshotPreview,
    WorkbenchDiagnostic,
)
from goh_mm.core.exceptions import ArchiveSecurityError, GohMMError
from goh_mm.core.fs_utils import validate_archive_member
from goh_mm.core.models import (
    OptionsRestoreResult,
    OptionsSnapshot,
    SaveModReport,
)
from goh_mm.services.archive_support import assert_no_link_components
from goh_mm.services.diagnostics_models import (
    SaveScanResult,
    SaveSyncPlan,
)
from goh_mm.services.options_service import (
    OptionsService,
    SnapshotStore,
)
from goh_mm.services.save_inspector_service import SaveInspectorService


def create_snapshot(
    session: WorkbenchSession,
    *,
    notes: str = "",
    reason: str = "手动快照",
    expected_revision: int | None = None,
) -> OptionsSnapshot | None:
    """用户主动创建 options 快照，并透传独立备注。"""
    with session._lock:
        session._require_revision(expected_revision)
        service = _options_service(session)
        snapshot = service.create_snapshot(reason=reason, notes=notes)
        _prune_snapshots(session, service)
        if snapshot is not None:
            revision = session._state.revision + 1
            session._state = replace(session._state, revision=revision)
        return snapshot


def list_snapshots(
    session: WorkbenchSession, profile_id: str | None = None
) -> tuple[OptionsSnapshot, ...]:
    """只从 OptionsService 清单返回快照，不接受用户文件路径。"""
    with session._lock:
        return _snapshot_store(session, profile_id).list_snapshots()


def preview_snapshot(
    session: WorkbenchSession,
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
    with session._lock:
        service = _options_service(session, profile_id)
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


def export_snapshot(
    session: WorkbenchSession, snapshot_id: str, *, profile_id: str | None = None
) -> Path:
    """仅从当前工作台的快照清单导出。"""
    with session._lock:
        return _snapshot_store(session, profile_id).export_snapshot(snapshot_id)


def restore_snapshot(
    session: WorkbenchSession,
    snapshot_id: str,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
) -> OptionsRestoreResult:
    """仅按已列出的 snapshot_id 恢复，不接受任意路径。"""
    with session._lock:
        session._require_revision(expected_revision)
        service = _options_service(session, profile_id)
        matches = tuple(
            snapshot for snapshot in service.list_snapshots() if snapshot.snapshot_id == snapshot_id
        )
        if len(matches) != 1:
            raise FacadeSafetyError(f"快照 ID 不存在或存在歧义：{snapshot_id}")
        result = service.restore_snapshot(matches[0].path)
        _prune_snapshots(session, service)
        if profile_id is None or profile_id == session._state.active.profile_id:
            saved_tokens = service.read_mod_tokens()
            duplicate_tokens = service.read_duplicate_tokens()
            revision = session._state.revision + 1
            entries = tuple(
                catalogue._entry_for_token(session, token, session._state.catalogue.records)
                for token in saved_tokens
            )
            session._state = replace(
                session._state,
                revision=revision,
                active=catalogue._active_with_entries(
                    session,
                    entries,
                    duplicates=duplicate_tokens,
                    revision=revision,
                    saved_tokens=saved_tokens,
                    duplicate_saved_tokens=duplicate_tokens,
                    dirty=False,
                ),
                conflicts=session._stale_conflicts(revision),
            )
        return result


def scan_saves(
    session: WorkbenchSession,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
) -> SaveScanResult:
    """只读扫描当前 Profile 的 campaign/save 存档并逐文件隔离错误。"""
    catalogue._ensure_profile_for_operation(session, profile_id)
    session._require_revision(expected_revision)
    with session._lock:
        options_path = session._state.active.options_path
        records = session._state.catalogue.records
        draft_tokens = session._state.active.draft_tokens
    if options_path is None:
        raise FacadeProfileError("尚未选择 Profile，无法扫描存档。")
    return SaveInspectorService().scan_profile(
        options_path.parent,
        records,
        draft_tokens,
    )


def apply_save_order(
    session: WorkbenchSession,
    report: SaveModReport,
    *,
    expected_revision: int | None = None,
) -> SaveOrderDraftResult:
    """把存档顺序只写入草稿，并明确报告能否继续应用到 options。"""
    service = SaveInspectorService()
    plan: SaveSyncPlan = service.make_sync_plan(report)
    with session._lock:
        session._require_revision(expected_revision)
        profile_path = session._state.active.options_path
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
    state = catalogue.set_draft_tokens(session, tokens, expected_revision=expected_revision)
    if not plan.can_apply:
        with session._lock:
            revision = session._state.revision + 1
            issues = tuple(
                issue for issue in session._state.issues if issue.code != "save-order-missing"
            )
            session._state = replace(
                session._state,
                revision=revision,
                active=replace(session._state.active, revision=revision),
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
            state = session._state
    return SaveOrderDraftResult(
        can_apply=plan.can_apply,
        missing_tokens=plan.missing_tokens,
        state=state,
        report=report,
        options_written=False,
        message=message,
    )


def apply_save_order_from_path(
    session: WorkbenchSession,
    save_path: Path,
    *,
    expected_revision: int | None = None,
) -> SaveOrderDraftResult:
    """从明确存档路径只读解析后套用 draft。"""
    with session._lock:
        records = session._state.catalogue.records
        active_tokens = session._state.active.draft_tokens
    report = SaveInspectorService().inspect(save_path, records, active_tokens)
    return apply_save_order(session, report, expected_revision=expected_revision)


def _selected_profile(session: WorkbenchSession, profile_id: str | None) -> str:
    selected = session._state.active.profile_id if profile_id is None else profile_id
    if selected is None:
        raise FacadeProfileError("尚未选择 Profile，无法访问 options.set。")
    try:
        if not isinstance(selected, str) or len(validate_archive_member(selected).parts) != 1:
            raise FacadeSafetyError("Profile ID 非法。")
    except ArchiveSecurityError as exc:
        raise FacadeSafetyError("Profile ID 非法。") from exc
    return selected


def _snapshot_store(session: WorkbenchSession, profile_id: str | None) -> SnapshotStore:
    return SnapshotStore(
        _selected_profile(session, profile_id), session.app_paths.snapshots_dir, guard=session.guard
    )


def _options_service(session: WorkbenchSession, profile_id: str | None = None) -> OptionsService:
    selected_id = _selected_profile(session, profile_id)
    path = _profile_options_path(session, selected_id)
    active = session._state.active
    if active.profile_id == selected_id and active.options_path != path:
        raise FacadeSafetyError("当前档案路径已变化，请重新刷新。")
    service = OptionsService(path, session.app_paths.snapshots_dir, guard=session.guard)
    service.on_snapshot = lambda label, tokens: record_history(session, selected_id, label, tokens)
    return service


def record_history(
    session: WorkbenchSession, profile: str, label: str, tokens: tuple[str, ...]
) -> None:
    from goh_mm.services.workshop_history import capture

    ids = {token.split(":")[0][4:] for token in tokens if token.casefold().startswith("mod_")}
    capture(
        session.app_paths.data_dir / "workshop.sqlite",
        session.guard,
        profile,
        label,
        ids,
        session.state.catalogue.workshop_items,
    )


def _profile_options_path(session: WorkbenchSession, profile_id: str) -> Path:
    catalog = session._state.catalogue
    matches = [p.options_path for p in catalog.profiles if p.profile_id == profile_id]
    if len(matches) != 1:
        raise FacadeSafetyError("Profile 未登记或存在歧义。")
    roots = [catalog.docs_root / "profiles"] if catalog.docs_root else []
    local = getattr(session.discovery, "environ", {}).get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "digitalmindsoft" / "gates of hell" / "profiles")
    path = matches[0]
    if not any(path == root / profile_id / "options.set" for root in roots):
        raise FacadeSafetyError("配置路径不属于已登记的 Profile。")
    try:
        assert_no_link_components(path)
    except ArchiveSecurityError as exc:
        raise FacadeSafetyError("配置路径不可重定向。") from exc
    return path


def _prune_snapshots(session: WorkbenchSession, service: OptionsService) -> None:
    limit = session._state.config.safety.max_snapshots_per_profile
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise FacadeSafetyError("快照上限必须为正整数；未删除任何快照。")
    snapshots = service.list_snapshots()
    if len(snapshots) <= limit:
        return
    if not snapshots or not _snapshot_complete(session, snapshots[0]):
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


def _snapshot_complete(session: WorkbenchSession, snapshot: OptionsSnapshot) -> bool:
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
