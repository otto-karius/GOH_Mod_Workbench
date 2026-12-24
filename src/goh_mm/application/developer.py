"""developer use cases for the workbench."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from goh_mm.application import catalogue
from goh_mm.application.session import (
    FacadeError,
    WorkbenchSession,
)
from goh_mm.services.mod_import_service import ManagedModTransactionPipeline, ModImportService
from goh_mm.services.workbench_models import (
    ImportPreview,
    ImportResult,
)


def sync_pipeline(session: WorkbenchSession) -> ManagedModTransactionPipeline:
    game, mods = _require_import_roots(session)
    return ManagedModTransactionPipeline(
        game, mods, session.app_paths.snapshots_dir / "imports", session.guard
    )


def inspect_import(
    session: WorkbenchSession,
    source: Path,
    target_name: str | None = None,
) -> ImportPreview:
    """只读预检导入源，不在游戏目录创建文件。"""
    game_root, local_mods_root = _require_import_roots(session)
    return ModImportService(
        game_root,
        session.app_paths.snapshots_dir / "imports",
        local_mods_root=local_mods_root,
        guard=session.guard,
    ).inspect_source(source, target_name)


def import_mod(
    session: WorkbenchSession,
    source: Path,
    target_name: str | None = None,
    *,
    overwrite: bool = False,
    progress: Callable[[int, int], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> ImportResult:
    """显式安全导入；取消结果由调用方检查 cancelled/target_path。"""
    game_root, local_mods_root = _require_import_roots(session)
    return ModImportService(
        game_root,
        session.app_paths.snapshots_dir / "imports",
        local_mods_root=local_mods_root,
        guard=session.guard,
    ).import_mod(
        source,
        target_name=target_name,
        overwrite=overwrite,
        progress=progress,
        cancel=cancel,
    )


def _require_import_roots(session: WorkbenchSession) -> tuple[Path, Path]:
    if session.state.active.status != "ready":
        catalogue._ensure_profile_for_operation(session, None)
    with session._lock:
        config = session._state.config
        game_root = session._state.catalogue.game_root
    local_mods_root = catalogue._resolve_local_mods_root(config, game_root)
    if game_root is not None and game_root.is_dir():
        return game_root, (local_mods_root or game_root / "mods")
    if local_mods_root is not None and local_mods_root.is_dir():
        return local_mods_root.parent, local_mods_root
    raise FacadeError("尚未定位有效的游戏根目录或本地 Mods 目录。")
