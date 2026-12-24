"""diagnostics use cases for the workbench."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from goh_mm.application import catalogue
from goh_mm.application.session import (
    FacadeError,
    FacadeSafetyError,
    WorkbenchSession,
)
from goh_mm.core.exceptions import GohMMError
from goh_mm.services.diagnostics_models import (
    CacheClearResult,
    DiagnosticsIssue,
    DiagnosticsReport,
    SaveScanResult,
)
from goh_mm.services.log_diagnostics_service import LogDiagnosticsService
from goh_mm.services.options_service import (
    OptionsService,
)
from goh_mm.services.save_inspector_service import SaveInspectorService
from goh_mm.services.vfs_index_service import VfsIndexService


def diagnose_log(
    session: WorkbenchSession,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
) -> DiagnosticsReport:
    """扫描日志、崩溃记录、渲染设置与缓存，不启动游戏。"""
    catalogue._ensure_profile_for_operation(session, profile_id)
    session._require_revision(expected_revision)
    with session._lock:
        docs_root = session._state.catalogue.docs_root
        options_path = session._state.active.options_path
        game_root = session._state.catalogue.game_root
        workshop_root = session._state.catalogue.workshop_root
        available_records = session._state.catalogue.records
    if docs_root is None:
        raise FacadeError("尚未定位 GoH 文档目录，无法诊断日志。")
    extra_issues: list[DiagnosticsIssue] = []
    saved_tokens: tuple[str, ...] = ()
    if options_path is not None:
        try:
            saved_tokens = OptionsService(
                options_path,
                session.app_paths.snapshots_dir,
                guard=session.guard,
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
        for entry in (catalogue._entry_for_token(session, token, available_records),)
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
    if session.app_paths.vfs_index_file.is_file():
        index = VfsIndexService(session.app_paths.vfs_index_file)
    app_root = session.app_paths.data_dir.parent if session.app_paths.portable else None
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
    session: WorkbenchSession,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
) -> DiagnosticsReport:
    """GUI 稳定别名：执行完整只读诊断。"""
    return diagnose_log(
        session,
        profile_id=profile_id,
        expected_revision=expected_revision,
    )


def export_diagnostic_report(
    session: WorkbenchSession,
    report: DiagnosticsReport,
    destination: Path,
    *,
    redact: bool = True,
) -> Path:
    """原子导出诊断报告，并保护全部游戏与用户文档根。"""
    _assert_export_destination(session, destination)
    return LogDiagnosticsService.export_report(
        report,
        destination,
        redact=redact,
    )


def export_report(
    session: WorkbenchSession,
    report: DiagnosticsReport,
    destination: Path,
    *,
    redact: bool = True,
) -> Path:
    """GUI 稳定别名：导出诊断报告。"""
    return export_diagnostic_report(
        session,
        report,
        destination,
        redact=redact,
    )


def clear_shader_cache(session: WorkbenchSession) -> CacheClearResult:
    """仅创建离线备份，保留原缓存。"""
    with session._lock:
        docs_root = session._state.catalogue.docs_root
    if docs_root is None:
        raise FacadeError("尚未定位 GoH 文档目录，无法清理着色器缓存。")
    _assert_export_destination(session, session.app_paths.snapshots_dir / "shader_cache")
    return LogDiagnosticsService.clear_shader_cache(
        docs_root,
        session.app_paths.snapshots_dir / "shader_cache",
        guard=session.guard,
    )


def _assert_export_destination(session: WorkbenchSession, destination: Path) -> None:
    target = Path(destination).expanduser().resolve(strict=False)
    configured = (
        session._state.config.paths.game_path,
        session._state.config.paths.local_mods_path,
        session._state.config.paths.workshop_path,
        session._state.config.paths.docs_path,
        session._state.catalogue.game_root,
        session._state.catalogue.workshop_root,
        session._state.catalogue.docs_root,
    )
    for root in configured:
        if root is None:
            continue
        resolved_root = Path(root).expanduser().resolve(strict=False)
        if target == resolved_root or target.is_relative_to(resolved_root):
            raise FacadeSafetyError(f"拒绝导出到游戏、Workshop 或 GoH 文档敏感目录：{target}")
