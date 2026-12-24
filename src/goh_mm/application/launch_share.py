"""launch_share use cases for the workbench."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from goh_mm.application import activation, catalogue, snapshots
from goh_mm.application.session import (
    FacadeError,
    StaleStateError,
    WorkbenchSession,
)
from goh_mm.application.state import (
    WorkbenchState,
)
from goh_mm.core.models import (
    ModRef,
    ModSource,
    OptionsWriteResult,
    PresetRecord,
    ShareCodeEntry,
    ShareCodeImportResult,
)
from goh_mm.services.launcher_service import LauncherService
from goh_mm.services.preset_share_service import PresetShareService
from goh_mm.services.workbench_models import (
    LaunchResult,
    ShortcutResult,
)

logger = logging.getLogger(__name__)


def list_presets(session: WorkbenchSession) -> tuple[PresetRecord, ...]:
    """通过 PresetShareService 读取全部预设。"""
    return PresetShareService(session.config_service).list()


def create_preset(
    session: WorkbenchSession,
    name: str,
    refs: Sequence[ModRef] | None = None,
    *,
    notes: str = "",
    overwrite: bool = False,
    expected_revision: int | None = None,
) -> PresetRecord:
    """新建或显式覆盖预设；默认保存完整草稿 refs，包括 Missing。"""
    with session._lock:
        session._require_revision(expected_revision)
        try:
            selected = tuple(refs if refs is not None else session._state.active.all_draft_refs)
        except ValueError as exc:
            raise FacadeError(str(exc)) from exc
        service = PresetShareService(session.config_service)
        saved = service.save(
            PresetRecord(name=name, mods=selected, notes=notes),
            overwrite=overwrite,
        )
        revision = session._state.revision + 1
        presets = service.list()
        session._state = replace(
            session._state,
            revision=revision,
            config=replace(session._state.config, presets=presets),
            presets=presets,
        )
        snapshots.record_history(
            session,
            session.state.active.profile_id or "",
            "preset:" + saved.name,
            tuple(ref.options_token() for ref in selected),
        )
        return saved


def save_current_preset(
    session: WorkbenchSession,
    name: str,
    *,
    notes: str = "",
    overwrite: bool = False,
    expected_revision: int | None = None,
) -> PresetRecord:
    """把当前草稿的完整引用和顺序保存为预设，包括 Missing。"""
    return create_preset(
        session,
        name,
        notes=notes,
        overwrite=overwrite,
        expected_revision=expected_revision,
    )


def delete_preset(
    session: WorkbenchSession,
    name: str,
    *,
    expected_revision: int | None = None,
) -> PresetRecord:
    """删除指定预设并更新冻结 State。"""
    with session._lock:
        session._require_revision(expected_revision)
        service = PresetShareService(session.config_service)
        deleted = service.delete(name)
        revision = session._state.revision + 1
        presets = service.list()
        session._state = replace(
            session._state,
            revision=revision,
            config=replace(session._state.config, presets=presets),
            presets=presets,
        )
        return deleted


def rename_preset(
    session: WorkbenchSession,
    old_name: str,
    new_name: str,
    *,
    overwrite: bool = False,
    expected_revision: int | None = None,
) -> PresetRecord:
    """重命名预设；仅显式 overwrite 才允许替换同名项。"""
    with session._lock:
        session._require_revision(expected_revision)
        service = PresetShareService(session.config_service)
        renamed = service.rename(old_name, new_name, overwrite=overwrite)
        revision = session._state.revision + 1
        presets = service.list()
        session._state = replace(
            session._state,
            revision=revision,
            config=replace(session._state.config, presets=presets),
            presets=presets,
        )
        return renamed


def export_preset_share_code(session: WorkbenchSession, name: str, *, legacy: bool = False) -> str:
    """按预设完整顺序导出；旧版格式无法表示来源。"""
    with session._lock:
        preset = PresetShareService(session.config_service).get(name)
        if preset is None:
            raise FacadeError(f"预设不存在：{name}")
        records_by_ref = {record.ref: record for record in session._state.catalogue.records}
        entries = tuple(
            ShareCodeEntry(
                mod_id=ref.mod_id,
                name=(records_by_ref[ref].display_name if ref in records_by_ref else ""),
                source=ref.source,
            )
            for ref in preset.mods
        )
        game_version = session._state.catalogue.game_version
    service = PresetShareService(session.config_service)
    if legacy:
        return service.encode_legacy_entries(preset.name, entries)
    return service.encode_standard_entries(
        preset.name,
        entries,
        game_version=game_version,
    )


def import_preset_share_code(session: WorkbenchSession, code: str) -> ShareCodeImportResult:
    """解码分享码并保留当前模组库中未找到的来源。"""
    with session._lock:
        records = session._state.catalogue.records
    return PresetShareService(session.config_service).import_share_code(code, records)


def import_share_to_draft(
    session: WorkbenchSession,
    code: str,
    *,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """解码分享码并按 payload 原顺序载入 draft，不写 options。"""
    catalogue._ensure_profile_for_operation(session, None)
    result = import_preset_share_code(session, code)
    return load_share_result_to_draft(
        session,
        result,
        expected_revision=expected_revision,
    )


def load_share_result_to_draft(
    session: WorkbenchSession,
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
    return catalogue.set_draft_refs(session, refs, expected_revision=expected_revision)


def load_preset_draft(
    session: WorkbenchSession,
    name: str,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
) -> WorkbenchState:
    """GUI 选择预设时只把预设引用载入草稿，绝不写 options。"""
    catalogue._ensure_profile_for_operation(session, profile_id)
    session._require_revision(expected_revision)
    with session._lock:
        preset = PresetShareService(session.config_service).get(name)
    if preset is None:
        raise FacadeError(f"预设不存在：{name}")
    return catalogue.set_draft_refs(
        session,
        preset.mods,
        expected_revision=expected_revision,
    )


def apply_preset(
    session: WorkbenchSession,
    name: str,
    *,
    profile_id: str | None = None,
    expected_revision: int | None = None,
) -> OptionsWriteResult:
    """在指定 Profile 中先形成草稿，再通过统一安全写入口应用。"""
    catalogue._ensure_profile_for_operation(session, profile_id)
    session._require_revision(expected_revision)
    if profile_id is not None and profile_id != session.state.active.profile_id:
        refreshed = catalogue.refresh(session, profile_id=profile_id)
        if not refreshed.applied:
            raise StaleStateError(
                expected_revision if expected_revision is not None else session.state.revision,
                session.state.revision,
            )
    preset = PresetShareService(session.config_service).get(name)
    if preset is None:
        raise FacadeError(f"预设不存在：{name}")
    catalogue.set_draft_refs(session, preset.mods)
    return activation.apply_active(session)


def launch(
    session: WorkbenchSession,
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
    catalogue._ensure_profile_for_operation(session, profile_id)
    session._require_revision(expected_revision)
    game_root = _require_game_root(session)
    with session._lock:
        launcher = session._state.config.launcher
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
        guard=session.guard,
        runner=session.launcher_runner,
        uri_opener=session.launcher_uri_opener,
    )
    if preset_name is not None:
        service.preflight(
            selected_mode, extra_args=arguments, no_mods=resolved_no_mods, safe=resolved_safe
        )
        apply_preset(session, preset_name, profile_id=profile_id)
    return service.launch(
        selected_mode,
        extra_args=arguments,
        no_mods=resolved_no_mods,
        safe=resolved_safe,
    )


def create_shortcut(
    session: WorkbenchSession,
    preset_name: str,
    output_path: Path,
    workbench_executable: Path,
    *,
    icon_path: Path | None = None,
    overwrite: bool = False,
) -> ShortcutResult:
    """显式创建指向本工作台 `--cli launch --preset` 的快捷方式。"""
    if PresetShareService(session.config_service).get(preset_name) is None:
        raise FacadeError(f"预设不存在：{preset_name}")
    game_root = _require_game_root(session)
    return LauncherService(
        game_root,
        guard=session.guard,
        runner=session.launcher_runner,
        uri_opener=session.launcher_uri_opener,
    ).create_shortcut(
        preset_name,
        output_path,
        workbench_executable,
        icon_path=icon_path,
        overwrite=overwrite,
    )


def _require_game_root(session: WorkbenchSession) -> Path:
    if session.state.active.status != "ready":
        catalogue._ensure_profile_for_operation(session, None)
    with session._lock:
        game_root = session._state.catalogue.game_root
    if game_root is None or not game_root.is_dir():
        raise FacadeError("尚未定位有效的游戏根目录。")
    return game_root
