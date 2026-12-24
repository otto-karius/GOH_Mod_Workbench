"""WorkbenchFacade 的公开 State、刷新和草稿并发契约测试。"""

from __future__ import annotations

import zipfile
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from shutil import copy2
from types import SimpleNamespace

import pytest

from goh_mm.application import SnapshotPreview
from goh_mm.application.facade import (
    FacadeError,
    FacadeSafetyError,
    FacadeValidationError,
    StaleStateError,
    WorkbenchFacade,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import ProcessRunningError, ShareCodeError
from goh_mm.core.gem_parser import (
    parse_gem_bytes,
    read_mod_tokens,
    replace_options_mods,
)
from goh_mm.core.models import (
    ConfigPaths,
    ModRef,
    ModSource,
    PresetRecord,
    ProcessStatus,
    ProfileInfo,
    SafetySettings,
    ShareCodeEntry,
    SteamDiscoveryResult,
    SteamManifestInfo,
)
from goh_mm.services.config_service import ConfigService
from goh_mm.services.preset_share_service import PresetShareService
from goh_mm.services.workbench_models import (
    ShortcutResult,
)


class _Guard:
    """提供不访问真实游戏进程的写锁替身。"""

    def __init__(self, *, running: bool = False) -> None:
        self.running = running

    def status(self) -> ProcessStatus:
        return ProcessStatus(
            running=self.running,
            process_name="call_to_arms.exe" if self.running else None,
            pid=4321 if self.running else None,
        )

    def is_running(self) -> bool:
        return self.running

    def ensure_stopped(self) -> None:
        if self.running:
            from goh_mm.core.exceptions import ProcessRunningError

            raise ProcessRunningError("call_to_arms.exe", 4321)


class _Discovery:
    """只返回隔离夹具，不探测真实 Steam。"""

    def __init__(self, result: SteamDiscoveryResult) -> None:
        self.result = result
        self.calls = 0

    def discover(self) -> SteamDiscoveryResult:
        self.calls += 1
        return self.result

    def discover_profiles(
        self,
        docs_root: Path,
        nicknames: dict[str, str] | None = None,
    ) -> tuple[ProfileInfo, ...]:
        del nicknames
        return tuple(
            ProfileInfo(
                profile_id=options_path.parent.name,
                options_path=options_path,
                nickname=None,
                online=options_path.parent.name.isdigit(),
                modified_at=options_path.stat().st_mtime,
                game_version="1.069.0",
            )
            for options_path in sorted(
                (docs_root / "profiles").glob("*/options.set"),
                key=lambda path: path.parent.name.casefold(),
            )
        )

    def parse_workshop_metadata(self, workshop_root: Path):
        del workshop_root
        return ()


def _app_paths(tmp_path: Path) -> AppPaths:
    data_dir = tmp_path / "app-data"
    return AppPaths(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        vfs_index_file=data_dir / "vfs_index.sqlite3",
        snapshots_dir=data_dir / "snapshots",
        thumbs_cache_dir=data_dir / "thumbs_cache",
        logs_dir=data_dir / "logs",
        portable=False,
    )


def _discovery_result(environment: SimpleNamespace) -> SteamDiscoveryResult:
    profiles = tuple(
        ProfileInfo(
            profile_id=options_path.parent.name,
            options_path=options_path,
            nickname=None,
            online=options_path.parent.name.isdigit(),
            modified_at=options_path.stat().st_mtime,
            game_version="1.069.0",
        )
        for options_path in sorted(
            (environment.docs_root / "profiles").glob("*/options.set"),
            key=lambda path: path.parent.name.casefold(),
        )
    )
    return SteamDiscoveryResult(
        steam_root=environment.library_root.parent.parent,
        library_root=environment.library_root,
        game_root=environment.game_root,
        docs_root=environment.docs_root,
        workshop_path=environment.workshop_root,
        manifest=SteamManifestInfo(
            install_dir=environment.game_root,
            build_id="fixture-build",
            language="english",
            game_directory_name=environment.game_root.name,
        ),
        profiles=profiles,
        active_profile_id="offline",
        game_version="1.069.0",
        game_language_directory="default",
        workshop_items=(),
    )


def test_construction_is_lightweight_and_refresh_commits_frozen_state(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """构造不探测或扫描；显式刷新后才加载文件且全部 State 容器均为 tuple。"""
    discovery = _Discovery(_discovery_result(isolated_goh_environment))
    facade = WorkbenchFacade(_app_paths(tmp_path), guard=_Guard(), discovery=discovery)
    original_options = isolated_goh_environment.options_path.read_bytes()

    assert discovery.calls == 0
    assert facade.state.catalogue.records == ()
    assert facade.state.active.status == "not_loaded"

    result = facade.refresh()
    state = result.state

    assert result.applied
    assert not result.stale
    assert discovery.calls == 1
    assert state.active.profile_id == "offline"
    assert state.catalogue.build_id == "fixture-build"
    assert state.active.saved_tokens == ("super_menu:0",)
    assert state.active.draft_tokens == ("super_menu:0",)
    assert {record.ref.mod_id for record in state.catalogue.records} == {
        "3843004374",
        "super_menu",
    }
    assert isinstance(state.catalogue.records, tuple)
    assert isinstance(state.catalogue.diagnostics, tuple)
    assert isinstance(state.catalogue.profiles, tuple)
    assert isinstance(state.active.saved_tokens, tuple)
    assert isinstance(state.active.draft_entries, tuple)
    assert isinstance(state.issues, tuple)
    assert state.process_status == ProcessStatus(running=False)
    assert isolated_goh_environment.options_path.read_bytes() == original_options
    assert not (tmp_path / "app-data" / "snapshots").exists()
    assert not (tmp_path / "app-data" / "vfs_index.sqlite3").exists()

    with pytest.raises(FrozenInstanceError):
        state.active.profile_id = "changed"  # type: ignore[misc]


def test_refresh_keeps_single_bad_mod_diagnostics_without_losing_catalogue(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """单个缺 mod.info 的目录只形成隔离告警，其他模组仍可见。"""
    broken = isolated_goh_environment.game_root / "mods" / "broken_mod"
    broken.mkdir()
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )

    state = facade.refresh().state

    assert {record.ref.mod_id for record in state.catalogue.records} == {
        "super_menu",
        "3843004374",
    }
    assert any(item.code == "missing-mod-info" for item in state.catalogue.diagnostics)


def test_concurrent_draft_change_makes_refresh_result_stale_without_overwrite(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """后台刷新期间的新草稿必须获胜，较旧的发现结果不得回写。"""
    holder: dict[str, WorkbenchFacade] = {}
    discovery_result = _discovery_result(isolated_goh_environment)

    class MutatingDiscovery(_Discovery):
        def discover(self) -> SteamDiscoveryResult:
            super().discover()
            holder["facade"].set_draft_tokens(("missing_mod:3",))
            return self.result

    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=MutatingDiscovery(discovery_result),
    )
    holder["facade"] = facade

    result = facade.refresh()

    assert not result.applied
    assert result.stale
    assert result.state.active.draft_tokens == ("missing_mod:3",)
    assert result.state.active.draft_entries[0].missing
    assert result.state.active.draft_entries[0].token == "missing_mod:3"  # noqa: S105
    assert result.state.active.profile_id is None


def test_same_profile_refresh_preserves_dirty_draft_and_reloads_saved_tokens(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """同档 F5 保留刷新前草稿，同时 saved_tokens 必须重新读取真实盘面。"""
    second = isolated_goh_environment.game_root / "mods" / "second"
    second.mkdir()
    (second / "mod.info").write_text('{mod {name "Second"}}', encoding="utf-8")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("second:0",))
    isolated_goh_environment.options_path.write_bytes(
        b'{options\r\n\t{mods\r\n\t\t"mod_3843004374:0"\r\n\t}\r\n}\r\n'
    )
    options_after_external_change = isolated_goh_environment.options_path.read_bytes()

    refreshed = facade.refresh()

    assert refreshed.applied
    assert refreshed.state.active.saved_tokens == ("mod_3843004374:0",)
    assert refreshed.state.active.draft_tokens == ("second:0",)
    assert refreshed.state.active.draft_entries[0].missing is False
    assert refreshed.state.active.dirty
    assert isolated_goh_environment.options_path.read_bytes() == options_after_external_change


def test_same_profile_refresh_reparses_draft_against_changed_catalogue(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """刷新后的新增项恢复、消失项保留为 Missing，token 顺序不变。"""
    second = isolated_goh_environment.game_root / "mods" / "second"
    second.mkdir()
    (second / "mod.info").write_text('{mod {name "Second"}}', encoding="utf-8")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("second:0", "late_mod:0"))
    second.rename(tmp_path / "second-disabled")
    late = isolated_goh_environment.game_root / "mods" / "late_mod"
    late.mkdir()
    (late / "mod.info").write_text('{mod {name "Late"}}', encoding="utf-8")

    refreshed = facade.refresh()

    entries = refreshed.state.active.draft_entries
    assert refreshed.state.active.draft_tokens == ("second:0", "late_mod:0")
    assert tuple(entry.missing for entry in entries) == (True, False)
    assert entries[0].missing_reason is not None
    assert entries[1].record is not None
    assert entries[1].record.display_name == "Late"


def test_same_profile_refresh_preserves_an_explicit_empty_dirty_draft(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """清空全部后的空 draft 也是有效未保存状态，F5 不得恢复 saved_tokens。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(())
    assert facade.state.active.dirty

    refreshed = facade.refresh()

    assert refreshed.state.active.draft_tokens == ()
    assert refreshed.state.active.saved_tokens == ("super_menu:0",)
    assert refreshed.state.active.dirty


def test_path_settings_change_then_refresh_keeps_dirty_draft_as_missing(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """手动路径变更后的同 Profile F5 仍保留草稿，并标记消失项。"""
    second = isolated_goh_environment.game_root / "mods" / "second"
    second.mkdir()
    (second / "mod.info").write_text('{mod {name "Second"}}', encoding="utf-8")
    empty_game = tmp_path / "new-game"
    (empty_game / "mods").mkdir(parents=True)
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("second:0",))
    options_before = isolated_goh_environment.options_path.read_bytes()
    changed = replace(facade.state.config.paths, game_path=empty_game)

    after_settings = facade.update_settings(paths=changed)
    refreshed = facade.refresh()

    assert after_settings.active.draft_tokens == ("second:0",)
    assert any(issue.code == "refresh-required" for issue in after_settings.issues)
    assert refreshed.state.active.draft_tokens == ("second:0",)
    assert refreshed.state.active.missing_entries[0].token == "second:0"  # noqa: S105
    assert refreshed.state.active.saved_tokens == ("super_menu:0",)
    assert refreshed.state.active.dirty
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_draft_preserves_saved_patch_and_exact_engine_token_identity(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """已保存补丁保持原位，mod_ 前缀只在本地记录存在时映射为本地来源。"""
    local_mod: Path = isolated_goh_environment.local_mod
    (local_mod / "1.pat").write_bytes(b"one")
    (local_mod / "2.pat").write_bytes(b"two")
    local_prefixed = isolated_goh_environment.game_root / "mods" / "mod_123"
    local_prefixed.mkdir()
    (local_prefixed / "mod.info").write_text('{mod {name "Local Prefixed"}}', encoding="utf-8")
    new_mod = isolated_goh_environment.game_root / "mods" / "new_mod"
    new_mod.mkdir()
    (new_mod / "mod.info").write_text('{mod {name "New Mod"}}', encoding="utf-8")
    (new_mod / "3.pat").write_bytes(b"three")
    (new_mod / "4.pat").write_bytes(b"four")
    isolated_goh_environment.options_path.write_bytes(
        b"{options\r\n"
        b"\t{mods\r\n"
        b'\t\t"super_menu:1"\r\n'
        b'\t\t"mod_123:0"\r\n'
        b'\t\t"ghost_mod:7"\r\n'
        b"\t}\r\n"
        b"}\r\n"
    )
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )

    state = facade.refresh().state
    entries = {entry.token: entry for entry in state.active.draft_entries}

    assert state.active.draft_tokens == ("super_menu:1", "mod_123:0", "ghost_mod:7")
    assert entries["super_menu:1"].patch_id == 1
    assert entries["super_menu:1"].ref is not None
    assert entries["super_menu:1"].ref.source.value == "local"
    assert entries["mod_123:0"].ref is not None
    assert entries["mod_123:0"].ref is not None
    assert entries["mod_123:0"].ref.source.value == "local"
    assert entries["mod_123:0"].missing is False
    assert entries["ghost_mod:7"].missing is True
    assert entries["ghost_mod:7"].ref is not None
    assert entries["ghost_mod:7"].ref.source.value == "local"

    local_record = next(
        record for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )
    prefixed_record = next(
        record for record in state.catalogue.records if record.ref.mod_id == "mod_123"
    )
    new_record = next(
        record for record in state.catalogue.records if record.ref.mod_id == "new_mod"
    )
    updated = facade.set_draft_refs((local_record.ref, prefixed_record.ref, new_record.ref))

    assert updated.active.draft_tokens == ("super_menu:1", "mod_123:0", "new_mod:4")


def test_apply_active_snapshots_and_updates_saved_tokens(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """apply_active 仅在显式调用时写入，并复用 OptionsService 的完整快照。"""
    options_path: Path = isolated_goh_environment.options_path
    (isolated_goh_environment.local_mod / "1.pat").write_bytes(b"one")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    draft = facade.set_draft_tokens(("super_menu:1",))

    assert draft.active.dirty
    result = facade.apply_active()

    assert result.changed
    assert result.snapshot is not None
    assert result.snapshot.path.read_bytes() == (
        b"{options\r\n"
        b'\t{video {antialiasing "8x"}}\r\n'
        b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n'
        b"}\r\n"
    )
    assert '"super_menu:1"' in options_path.read_text(encoding="utf-8")
    assert facade.state.active.saved_tokens == ("super_menu:1",)
    assert facade.state.active.draft_tokens == ("super_menu:1",)
    assert not facade.state.active.dirty
    assert len(facade.list_snapshots()) == 1


@pytest.mark.parametrize("reason", ["missing", "invalid-folder", "running"])
def test_apply_active_rejects_invalid_draft_without_writing(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
    reason: str,
) -> None:
    """缺失、非法目录和进程锁都在写入前给出明确失败。"""
    options_path: Path = isolated_goh_environment.options_path
    original = options_path.read_bytes()
    if reason == "invalid-folder":
        invalid = isolated_goh_environment.game_root / "mods" / "bad-name"
        invalid.mkdir()
        (invalid / "mod.info").write_text('{mod {name "Invalid"}}', encoding="utf-8")
    guard = _Guard(running=reason == "running")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=guard,
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    if reason == "missing":
        facade.set_draft_tokens(("missing_mod:0",))
        with pytest.raises(FacadeValidationError, match=r"missing_mod|缺失"):
            facade.apply_active()
    elif reason == "invalid-folder":
        record = next(
            item for item in facade.state.catalogue.records if item.ref.mod_id == "bad-name"
        )
        facade.set_draft_refs((record.ref,))
        with pytest.raises(FacadeValidationError, match=r"目录名|bad-name"):
            facade.apply_active()
    else:
        facade.set_draft_tokens(("super_menu:0",))
        with pytest.raises(ProcessRunningError):
            facade.apply_active()

    assert options_path.read_bytes() == original


def test_revision_guard_rejects_edits_from_old_state(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """GUI 携带旧 revision 的编辑必须失败而不是覆盖当前草稿。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    old_revision = facade.state.revision
    facade.set_draft_tokens(("super_menu:1",))

    with pytest.raises(StaleStateError, match="revision"):
        facade.set_draft_tokens(("missing:0",), expected_revision=old_revision)

    assert facade.state.active.draft_tokens == ("super_menu:1",)


def test_discard_draft_explicitly_restores_saved_order_without_writing_disk(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """只有显式 discard 才用 saved_tokens 覆盖草稿，磁盘保持不变。"""
    second = isolated_goh_environment.game_root / "mods" / "second"
    second.mkdir()
    (second / "mod.info").write_text('{mod {name "Second"}}', encoding="utf-8")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("second:0",))
    options_before = isolated_goh_environment.options_path.read_bytes()

    discarded = facade.discard_draft()

    assert discarded.active.draft_tokens == ("super_menu:0",)
    assert discarded.active.saved_tokens == ("super_menu:0",)
    assert discarded.active.dirty is False
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_explicit_profile_switch_loads_target_saved_order_instead_of_old_draft(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """切档是独立显式动作，只加载目标 Profile 的已保存顺序。"""
    second = isolated_goh_environment.game_root / "mods" / "second"
    second.mkdir()
    (second / "mod.info").write_text('{mod {name "Second"}}', encoding="utf-8")
    other_profile = isolated_goh_environment.docs_root / "profiles" / "123456789"
    other_profile.mkdir()
    other_options = other_profile / "options.set"
    other_options.write_bytes(b'{options\r\n\t{mods\r\n\t\t"second:0"\r\n\t}\r\n}\r\n')
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("ghost:0",))
    old_options = isolated_goh_environment.options_path.read_bytes()
    other_options_before = other_options.read_bytes()

    switched = facade.select_profile("123456789")

    assert switched.applied
    assert switched.state.active.profile_id == "123456789"
    assert switched.state.active.saved_tokens == ("second:0",)
    assert switched.state.active.draft_tokens == ("second:0",)
    assert switched.state.active.dirty is False
    assert isolated_goh_environment.options_path.read_bytes() == old_options
    assert other_options.read_bytes() == other_options_before


def test_dependency_plan_adds_available_parent_and_stable_sort_preserves_children(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """依赖方案补入可安装前置，稳定拓扑使父项先加载。"""
    parent = isolated_goh_environment.game_root / "mods" / "base_parent"
    child = isolated_goh_environment.game_root / "mods" / "child_mod"
    parent.mkdir()
    child.mkdir()
    (parent / "mod.info").write_text('{mod {name "Parent"}}', encoding="utf-8")
    (child / "mod.info").write_text(
        '{mod {name "Child"} {require "base_parent"}}',
        encoding="utf-8",
    )
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    state = facade.refresh().state
    parent_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "base_parent"
    )
    child_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "child_mod"
    )

    plan = facade.plan_dependencies((child_ref,))

    assert plan.added_refs == (parent_ref,)
    assert plan.planned_refs == (parent_ref, child_ref)
    assert plan.analysis.issues == ()

    facade.set_draft_refs((child_ref, parent_ref))
    sorted_state = facade.sort_draft()
    assert sorted_state.active.draft_refs == (parent_ref, child_ref)


def test_snapshot_limit_keeps_newest_complete_snapshots_only(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """显式快照操作按配置上限修剪本应用自己的快照与旁车。"""
    paths = _app_paths(tmp_path)
    config = facade_config_safety(paths, max_snapshots=2)
    facade = WorkbenchFacade(
        paths,
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()

    first = facade.create_snapshot(reason="first")
    second = facade.create_snapshot(reason="second")
    third = facade.create_snapshot(reason="third")

    if config.safety.max_snapshots_per_profile != 2:
        raise AssertionError("测试配置夹具错误")
    snapshots = facade.list_snapshots()
    assert first is not None
    assert second is not None
    assert third is not None
    assert len(snapshots) == 2
    assert tuple(item.snapshot_id for item in snapshots) == (
        third.snapshot_id,
        second.snapshot_id,
    )
    assert not first.path.exists()
    assert not first.metadata_path.exists()


def test_snapshot_restore_only_accepts_listed_id_and_refreshes_active_state(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """恢复按清单 ID 选择，不拼路径，完成后 saved/draft 与磁盘一致。"""
    options_path: Path = isolated_goh_environment.options_path
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    state = facade.refresh().state
    local_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )
    workshop_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "3843004374"
    )
    facade.set_draft_refs((workshop_ref,))
    changed = facade.apply_active()
    assert changed.snapshot is not None
    original_snapshot_id = changed.snapshot.snapshot_id
    facade.create_snapshot(reason="current-workshop")
    facade.set_draft_refs((local_ref,))
    facade.apply_active()

    restored = facade.restore_snapshot(original_snapshot_id)

    assert restored.restored_from.name.startswith("options-")
    assert facade.state.active.saved_tokens == ("super_menu:0",)
    assert facade.state.active.draft_tokens == ("super_menu:0",)
    document = parse_gem_bytes(options_path.read_bytes())
    tokens, _ = read_mod_tokens(document)
    assert tokens == ("super_menu:0",)
    with pytest.raises(FacadeSafetyError):
        facade.restore_snapshot(str(options_path.parent / original_snapshot_id))


def test_preset_crud_share_and_cross_profile_apply_are_profile_scoped(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """预设写入配置，分享码保留来源，跨 Profile 应用只写入目标档案。"""
    second_profile = isolated_goh_environment.docs_root / "profiles" / "123456789"
    second_profile.mkdir()
    second_options = second_profile / "options.set"
    second_options.write_bytes(b'{options\r\n\t{mods\r\n\t\t"mod_3843004374:0"\r\n\t}\r\n}\r\n')
    first_options_before = isolated_goh_environment.options_path.read_bytes()
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    state = facade.refresh().state
    local_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )

    created = facade.create_preset("征服测试", (local_ref,), notes="fixture")
    assert created.name == "征服测试"
    assert facade.list_presets() == (created,)
    assert facade.state.config.presets == (created,)

    share_code = facade.export_preset_share_code("征服测试")
    imported = facade.import_preset_share_code(share_code)
    assert imported.resolved == (local_ref,)
    assert imported.missing == ()

    result = facade.apply_preset("征服测试", profile_id="123456789")

    assert result.changed
    assert facade.state.active.profile_id == "123456789"
    assert facade.state.active.saved_tokens == ("super_menu:0",)
    assert '"super_menu:0"' in second_options.read_text(encoding="utf-8")
    assert isolated_goh_environment.options_path.read_bytes() == first_options_before
    assert facade.list_snapshots("123456789")

    renamed = facade.rename_preset("征服测试", "征服稳定版")
    assert renamed.name == "征服稳定版"
    assert facade.state.config.presets == (renamed,)
    deleted = facade.delete_preset("征服稳定版")
    assert deleted.name == "征服稳定版"
    assert facade.list_presets() == ()
    assert facade.state.config.presets == ()


def test_preset_save_keeps_missing_refs_and_exact_draft_order(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """create/save 默认保存完整 refs，不能裁掉 Missing 或改变顺序。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("missing_local:0", "mod_3843004374:0", "super_menu:0"))
    options_before = isolated_goh_environment.options_path.read_bytes()
    expected = (
        ModRef(ModSource.LOCAL, "missing_local"),
        ModRef(ModSource.WORKSHOP, "3843004374"),
        ModRef(ModSource.LOCAL, "super_menu"),
    )

    created = facade.create_preset("完整草稿")
    saved = facade.save_current_preset("另存草稿")

    assert created.mods == expected
    assert saved.mods == expected
    assert tuple(item.mods for item in facade.list_presets()) == (expected, expected)
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_import_share_to_draft_preserves_entries_order_sources_and_missing(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """分享入口直接使用 payload.entries，不丢来源、不重排、不写 options。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    options_before = isolated_goh_environment.options_path.read_bytes()
    service = PresetShareService()
    code = service.encode_standard_entries(
        "分享顺序",
        (
            ShareCodeEntry("918273", "Missing Workshop", ModSource.WORKSHOP),
            ShareCodeEntry("absent_local", "Missing Local", ModSource.LOCAL),
            ShareCodeEntry("super_menu", "Installed Local", ModSource.LOCAL),
        ),
        game_version="1.069.0",
    )

    state = facade.import_share_to_draft(code)

    expected = (
        ModRef(ModSource.WORKSHOP, "918273"),
        ModRef(ModSource.LOCAL, "absent_local"),
        ModRef(ModSource.LOCAL, "super_menu"),
    )
    assert state.active.draft_tokens == (
        "mod_918273:0",
        "absent_local:0",
        "super_menu:0",
    )
    assert tuple(entry.ref for entry in state.active.draft_entries) == expected
    assert tuple(entry.missing for entry in state.active.draft_entries) == (
        True,
        True,
        False,
    )
    assert state.active.dirty
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_same_engine_token_source_change_is_dirty_and_survives_refresh(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """saved token 相同但显式来源不同仍是未保存变更，F5 不能洗掉 Missing。"""
    workshop = isolated_goh_environment.workshop_root / "123"
    workshop.mkdir()
    (workshop / "mod.info").write_text('{mod {name "Workshop only"}}', encoding="utf-8")
    isolated_goh_environment.options_path.write_bytes(
        b'{options\r\n\t{mods\r\n\t\t"mod_123:0"\r\n\t}\r\n}\r\n'
    )
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    expected_ref = ModRef(ModSource.LOCAL, "mod_123")

    changed = facade.set_draft_refs((expected_ref,))
    refreshed = facade.refresh()

    assert changed.active.saved_tokens == ("mod_123:0",)
    assert changed.active.draft_tokens == ("mod_123:0",)
    assert changed.active.dirty
    assert changed.active.missing_entries[0].ref == expected_ref
    assert refreshed.state.active.draft_entries[0].ref == expected_ref
    assert refreshed.state.active.missing_entries[0].ref == expected_ref
    assert refreshed.state.active.dirty
    assert not facade.validate_active().valid


def test_move_and_reorder_preserve_explicit_local_missing_ref(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """move/reorder/F5 均不能把显式 Local Missing 洗成同 token 的 Workshop。"""
    workshop = isolated_goh_environment.workshop_root / "123"
    workshop.mkdir()
    (workshop / "mod.info").write_text('{mod {name "Workshop only"}}', encoding="utf-8")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    expected_local = ModRef(ModSource.LOCAL, "mod_123")
    installed_local = ModRef(ModSource.LOCAL, "super_menu")
    options_before = isolated_goh_environment.options_path.read_bytes()

    facade.set_draft_refs((installed_local, expected_local))
    moved = facade.move_mod(expected_local, -1)
    reordered = facade.reorder_draft((installed_local, expected_local))
    token_reordered = facade.reorder_draft_tokens(("mod_123:0", "super_menu:0"))
    refreshed = facade.refresh()

    assert tuple(entry.ref for entry in moved.active.draft_entries) == (
        expected_local,
        installed_local,
    )
    assert tuple(entry.ref for entry in reordered.active.draft_entries) == (
        installed_local,
        expected_local,
    )
    assert tuple(entry.ref for entry in token_reordered.active.draft_entries) == (
        expected_local,
        installed_local,
    )
    assert tuple(entry.ref for entry in refreshed.state.active.draft_entries) == (
        expected_local,
        installed_local,
    )
    assert token_reordered.active.draft_entries[0].missing is True
    assert refreshed.state.active.draft_entries[0].missing is True
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_same_engine_token_explicit_refs_reject_without_mutating_old_draft(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """set/preset/share 的同 token 不同来源均拒绝，旧 draft 保持不变。"""
    workshop = isolated_goh_environment.workshop_root / "123"
    workshop.mkdir()
    (workshop / "mod.info").write_text('{mod {name "Workshop only"}}', encoding="utf-8")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    old_ref = ModRef(ModSource.LOCAL, "super_menu")
    facade.set_draft_refs((old_ref,))
    old_revision = facade.state.revision
    options_before = isolated_goh_environment.options_path.read_bytes()
    colliding_refs = (
        ModRef(ModSource.LOCAL, "mod_123"),
        ModRef(ModSource.WORKSHOP, "123"),
    )

    with pytest.raises(FacadeError, match="engine token"):
        facade.set_draft_refs(colliding_refs)
    assert facade.state.revision == old_revision
    assert facade.state.active.all_draft_refs == (old_ref,)

    facade.create_preset("冲突预设", colliding_refs)
    preset_load_revision = facade.state.revision
    with pytest.raises(FacadeError, match="engine token"):
        facade.load_preset_draft("冲突预设")
    assert facade.state.revision == preset_load_revision
    assert facade.state.active.all_draft_refs == (old_ref,)

    code = PresetShareService().encode_standard_entries(
        "冲突分享",
        (
            ShareCodeEntry("mod_123", "", ModSource.LOCAL),
            ShareCodeEntry("123", "", ModSource.WORKSHOP),
        ),
        game_version="1.069.0",
    )
    share_load_revision = facade.state.revision
    with pytest.raises(FacadeError, match="engine token"):
        facade.import_share_to_draft(code)
    assert facade.state.revision == share_load_revision
    assert facade.state.active.all_draft_refs == (old_ref,)
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_raw_options_tokens_still_use_phase1_engine_dedupe(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """无来源 raw token 不走显式 ref 冲突拒绝，仍按引擎规则稳定去重。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()

    state = facade.set_draft_tokens(("mod_3843004374", "mod_3843004374:0"))

    assert state.active.draft_tokens == ("mod_3843004374:0",)
    assert state.active.duplicate_draft_tokens == ("mod_3843004374:0",)


def test_load_share_result_to_draft_reuses_decoded_payload_without_reparse(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """已解码 ShareCodeImportResult 可直接形成 draft，便于 GUI 分步处理。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    legacy = PresetShareService().encode_legacy_entries(
        "旧版来源推断",
        (
            ShareCodeEntry("3843004374", "Workshop"),
            ShareCodeEntry("super_menu", "Local"),
        ),
    )
    result = facade.import_preset_share_code(legacy)
    options_before = isolated_goh_environment.options_path.read_bytes()

    state = facade.load_share_result_to_draft(result)

    assert tuple(entry.ref for entry in state.active.draft_entries) == (
        ModRef(ModSource.WORKSHOP, "3843004374"),
        ModRef(ModSource.LOCAL, "super_menu"),
    )
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_share_entry_encoding_rejects_empty_id_without_fabricating_record() -> None:
    """显式 entries API 对空 ID 明确失败，不能构造伪造 ModRecord。"""
    service = PresetShareService()

    with pytest.raises(ShareCodeError, match="缺少 ID"):
        service.encode_standard_entries(
            "非法条目",
            (ShareCodeEntry("", "empty", ModSource.LOCAL),),
            game_version="1.069.0",
        )
    with pytest.raises(ShareCodeError, match="缺少 ID"):
        service.encode_legacy_entries(
            "非法条目",
            (ShareCodeEntry("", "empty", ModSource.LOCAL),),
        )


def test_manual_paths_override_discovery_and_enumerate_the_selected_docs_root(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """手动 docs/game/workshop 路径优先，Profile 必须从手动 docs 根枚举。"""
    manual_docs = tmp_path / "manual-docs" / "my games" / "gates of hell"
    manual_profile = manual_docs / "profiles" / "manual_profile"
    manual_profile.mkdir(parents=True)
    manual_options = manual_profile / "options.set"
    manual_options.write_bytes(b"{options}\r\n")
    manual_game = tmp_path / "manual-game"
    manual_workshop = tmp_path / "manual-workshop"
    (manual_game / "mods").mkdir(parents=True)
    manual_workshop.mkdir()
    paths = _app_paths(tmp_path)
    config_service = ConfigService(paths.config_file)
    config = config_service.load()
    config = replace(
        config,
        paths=ConfigPaths(
            game_path=manual_game,
            workshop_path=manual_workshop,
            docs_path=manual_docs,
        ),
    )
    config_service.save(config)
    discovery = _Discovery(_discovery_result(isolated_goh_environment))
    facade = WorkbenchFacade(paths, guard=_Guard(), discovery=discovery)

    state = facade.refresh().state

    assert state.catalogue.game_root == manual_game
    assert state.catalogue.workshop_root == manual_workshop
    assert state.catalogue.docs_root == manual_docs
    assert tuple(profile.profile_id for profile in state.catalogue.profiles) == ("manual_profile",)
    assert state.active.profile_id == "manual_profile"
    assert state.active.options_path == manual_options


def test_rebuild_analyze_and_three_way_diff_use_shared_services(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """VFS、Last Mounted Wins 与三方 Diff 均从同一索引服务读取。"""
    relative = Path("resource/set/breed/presets/perks/health.inc")
    vanilla_path = isolated_goh_environment.game_root / relative
    local_path = isolated_goh_environment.local_mod / relative
    workshop_path = isolated_goh_environment.workshop_mod / relative
    for path, content in (
        (vanilla_path, b"vanilla\r\n"),
        (local_path, b"local\r\n"),
        (workshop_path, b"workshop\r\n"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    state = facade.refresh().state
    local_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )
    workshop_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "3843004374"
    )
    facade.set_draft_refs((workshop_ref, local_ref))

    index = facade.rebuild_vfs()
    conflicts = facade.analyze_conflicts()

    assert index.status == "ready"
    assert index.stale is False
    assert "vanilla" in index.sources
    assert str(workshop_ref) in index.sources
    assert str(local_ref) in index.sources
    assert conflicts.status == "ready"
    assert conflicts.summary is not None
    assert conflicts.summary.critical == 1
    conflict = conflicts.conflicts[0]
    assert conflict.winner == local_ref
    assert conflict.vanilla_source is not None

    diff = facade.read_diff(conflict.vfs_path, loser=workshop_ref)
    assert diff.winner.text == "local\r\n"
    assert diff.loser.text == "workshop\r\n"
    assert diff.vanilla.text == "vanilla\r\n"


def test_stale_index_result_does_not_replace_new_draft_or_commit_index_state(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """后台索引期间发生草稿修改时返回 stale，不写入冻结 index state。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    mutated = False

    def progress(current: int, total: int) -> None:
        nonlocal mutated
        del current, total
        if not mutated:
            mutated = True
            facade.set_draft_tokens(("newer_draft:0",))

    result = facade.rebuild_vfs(progress=progress)

    assert result.stale is True
    assert facade.state.active.draft_tokens == ("newer_draft:0",)
    assert facade.state.index.status == "not_indexed"


def test_save_scan_and_apply_order_only_change_draft_and_preserve_missing(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """存档按原始 token 顺序填充草稿，缺失项和未保存状态均保留。"""
    save_path = isolated_goh_environment.profile / "campaign" / "exact.sav"
    with zipfile.ZipFile(save_path, "w") as archive:
        archive.writestr(
            "status",
            (
                '{saveinfo {gameVersion "1.069.0"} '
                '{mods "missing_mod:7" "super_menu:0"} {name "Exact"}}'
            ),
        )
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    options_before = isolated_goh_environment.options_path.read_bytes()

    scan = facade.scan_saves()
    report = next(item for item in scan.reports if item.save_path == save_path)
    loaded = facade.apply_save_order(report)
    state = loaded.state

    assert scan.issues == ()
    assert report.required_tokens == ("missing_mod:7", "super_menu:0")
    assert loaded.can_apply is False
    assert loaded.missing_tokens == ("missing_mod:7",)
    assert loaded.options_written is False
    assert state.active.draft_tokens == ("missing_mod:7", "super_menu:0")
    assert state.active.missing_entries[0].token == "missing_mod:7"  # noqa: S105
    assert state.active.saved_tokens == ("super_menu:0",)
    assert state.active.dirty
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_complete_save_order_is_draft_only_and_reports_can_apply(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """完整存档顺序返回 can_apply=True，但仍固定 options_written=False。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("mod_3843004374:0",))
    options_before = isolated_goh_environment.options_path.read_bytes()
    scan = facade.scan_saves()
    report = next(item for item in scan.reports if item.save_path == isolated_goh_environment.sav)

    loaded = facade.apply_save_order(report)

    assert loaded.can_apply is True
    assert loaded.missing_tokens == ()
    assert loaded.options_written is False
    assert loaded.state.active.draft_tokens == ("super_menu:0",)
    assert isolated_goh_environment.options_path.read_bytes() == options_before


def test_update_settings_preserves_draft_and_uses_latest_config_sections(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """语言设置更新只改显式配置段，不丢草稿、不写 options、不启动游戏。"""
    launched: list[str] = []
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
        launcher_uri_opener=launched.append,
    )
    facade.refresh()
    preset = facade.create_preset(
        "保留预设",
        (
            next(
                record.ref
                for record in facade.state.catalogue.records
                if record.ref.mod_id == "super_menu"
            ),
        ),
    )
    facade.set_draft_tokens(("draft_only:3",))
    options_before = isolated_goh_environment.options_path.read_bytes()
    revision_before = facade.state.revision
    ui = replace(facade.state.config.ui, language="en_US", theme="clean_light")

    updated = facade.update_settings(ui=ui)

    saved = ConfigService(facade.app_paths.config_file).load()
    assert updated.revision == revision_before + 1
    assert updated.active.draft_tokens == ("draft_only:3",)
    assert updated.presets == (preset,)
    assert saved.presets == (preset,)
    assert saved.ui.language == "en_US"
    assert saved.ui.theme == "clean_light"
    assert isolated_goh_environment.options_path.read_bytes() == options_before
    assert launched == []


def test_update_settings_path_changes_request_refresh_without_overwriting_draft(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """路径/activeProfile 变更保留当前 draft，并明确标记需要 refresh。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("draft_only:4",))
    changed_paths = replace(facade.state.config.paths, active_profile_id="another_profile")

    updated = facade.update_settings(paths=changed_paths)

    assert updated.active.draft_tokens == ("draft_only:4",)
    assert any(issue.code == "refresh-required" for issue in updated.issues)


def test_update_settings_reloads_latest_external_config_and_checks_revision(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """设置更新以最新配置文件为基线，旧 revision 不得先写后报错。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("draft_only:6",))
    config_service = ConfigService(facade.app_paths.config_file)
    external = config_service.load()
    external_preset = PresetRecord(
        name="外部新增预设",
        mods=(ModRef(ModSource.LOCAL, "external_mod"),),
    )
    external = replace(
        external,
        ui=replace(external.ui, language="en_US"),
        presets=(external_preset,),
    )
    config_service.save(external)
    options_before = isolated_goh_environment.options_path.read_bytes()
    safety = replace(facade.state.config.safety, max_snapshots_per_profile=12)

    updated = facade.update_settings(safety=safety)

    assert updated.config.ui.language == "en_US"
    assert updated.presets == (external_preset,)
    assert updated.config.presets == (external_preset,)
    assert updated.config.safety.max_snapshots_per_profile == 12
    assert updated.active.draft_tokens == ("draft_only:6",)
    assert isolated_goh_environment.options_path.read_bytes() == options_before

    old_revision = updated.revision
    facade.set_draft_tokens(("newer:0",))
    config_before_stale = config_service.load()
    with pytest.raises(StaleStateError):
        facade.update_settings(
            ui=replace(updated.config.ui, language="zh_CN"),
            expected_revision=old_revision,
        )
    assert config_service.load() == config_before_stale


def test_poll_process_status_does_not_change_business_revision_or_draft(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """两秒轮询只更新进程字段，不推进 revision 或覆盖草稿。"""
    guard = _Guard()
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=guard,
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    facade.set_draft_tokens(("draft_only:5",))
    revision = facade.state.revision
    active_revision = facade.state.active.revision
    guard.running = True

    status = facade.poll_process_status()

    assert status.running is True
    assert facade.state.process_status == status
    assert facade.state.revision == revision
    assert facade.state.active.revision == active_revision
    assert facade.state.active.draft_tokens == ("draft_only:5",)


def test_load_preset_draft_does_not_apply_options(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """GUI 选择预设只形成草稿，只有显式 apply 才写 options。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    state = facade.refresh().state
    local_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )
    workshop_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "3843004374"
    )
    facade.create_preset("draft-preset", (workshop_ref, local_ref))
    options_before = isolated_goh_environment.options_path.read_bytes()

    draft = facade.load_preset_draft("draft-preset")

    assert draft.active.draft_tokens == ("mod_3843004374:0", "super_menu:0")
    assert draft.active.saved_tokens == ("super_menu:0",)
    assert draft.active.dirty is True
    assert isolated_goh_environment.options_path.read_bytes() == options_before
    assert facade.list_snapshots() == ()


def test_diagnostics_findings_export_and_cache_result_checks(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """诊断读取 DiagnosticFinding 包装；缓存清理返回真实业务结果。"""
    isolated_goh_environment.game_log.write_bytes(
        b"CALL TO ARMS - GATES OF HELL - v1.069.0\r\n"
        b'{options {video {antialiasing "8x"}}}\r\n'
        b"define not found: missing civilian\r\n"
    )
    cache_file = isolated_goh_environment.docs_root / "shader_cache" / "dx11.0" / "cache.bin"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(b"cache")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()

    report = facade.diagnose()
    destination = tmp_path / "reports" / "diagnostics.json"
    exported = facade.export_report(report, destination)

    assert any(item.finding.rule_id == "missing-civilian-define" for item in report.findings)
    assert all(hasattr(item, "finding") for item in report.findings)
    assert exported == destination
    assert destination.is_file()

    cleared = facade.clear_shader_cache()
    assert cleared.cleared is False
    assert cleared.backup_path is not None
    assert cleared.backup_path.is_dir()
    assert cache_file.read_bytes() == b"cache"
    cache_file.write_bytes(b"locked")
    running_facade = WorkbenchFacade(
        _app_paths(tmp_path / "running"),
        guard=_Guard(running=True),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    running_facade.refresh()
    refused = running_facade.clear_shader_cache()
    assert refused.cleared is False
    assert refused.failure_reason is not None
    assert cache_file.is_file()


def test_import_cancel_and_success_results_are_returned_without_false_success(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """取消导入必须返回 cancelled，仅成功结果才带 target_path。"""
    source = tmp_path / "import-source"
    source.mkdir()
    (source / "mod.info").write_text('{mod {name "Imported"}}', encoding="utf-8")
    (source / "resource").mkdir()
    (source / "resource" / "value.txt").write_text("value", encoding="utf-8")
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()

    preview = facade.inspect_import(source, target_name="imported_mod")
    cancelled = facade.import_mod(
        source,
        target_name="imported_mod",
        cancel=lambda: True,
    )

    assert preview.target_name == "imported_mod"
    assert preview.file_count == 2
    assert cancelled.cancelled is True
    assert cancelled.target_path is None
    assert not (isolated_goh_environment.game_root / "mods" / "imported_mod").exists()

    imported = facade.import_mod(source, target_name="imported_mod")
    assert imported.cancelled is False
    assert imported.target_path == isolated_goh_environment.game_root / "mods" / "imported_mod"
    assert imported.target_path.is_dir()


def test_launch_applies_preset_then_uses_injected_launchers_only(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """启动前完成预设安全应用；Steam URI 与进程执行器均为显式注入替身。"""
    uri_calls: list[str] = []
    runner_calls: list[tuple[tuple[str, ...], Path | None]] = []
    options_path = isolated_goh_environment.options_path

    def uri_opener(uri: str) -> None:
        uri_calls.append(uri)
        document = parse_gem_bytes(options_path.read_bytes())
        tokens, _ = read_mod_tokens(document)
        assert tokens == ("super_menu:0", "mod_3843004374:0")

    def runner(argv: tuple[str, ...] | list[str], *, cwd: Path | None) -> object:
        runner_calls.append((tuple(argv), cwd))
        return object()

    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
        launcher_runner=runner,
        launcher_uri_opener=uri_opener,
    )
    state = facade.refresh().state
    local_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )
    workshop_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "3843004374"
    )
    facade.create_preset("launch-preset", (local_ref, workshop_ref))

    result = facade.launch(
        preset_name="launch-preset",
        mode="steam",
        no_mods=True,
        safe=True,
        extra_args='--fixture "two words"',
    )

    assert len(uri_calls) == 1
    assert "400750" in uri_calls[0]
    assert result.request.arguments == ("--fixture", "two words", "-no_mods", "-safe")
    assert runner_calls == []
    assert facade.list_snapshots()

    exe = isolated_goh_environment.game_root / "binaries" / "x64" / "call_to_arms.exe"
    exe.write_bytes(b"MZ")
    exe_result = facade.launch(
        mode="exe",
        extra_args="--second",
    )
    assert exe_result.request.mode == "exe"
    assert runner_calls
    assert runner_calls[0][0][0] == str(exe)


def test_launch_is_rejected_while_game_runs_without_calling_injected_opener(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """运行中的游戏进程在 URI/执行器边界前被拒绝。"""
    opened: list[str] = []
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(running=True),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
        launcher_uri_opener=opened.append,
    )
    facade.refresh()

    with pytest.raises(ProcessRunningError):
        facade.launch(mode="steam")

    assert opened == []


def test_create_shortcut_explicitly_delegates_to_launcher_service(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快捷方式只有显式方法调用才进入 LauncherService，并验证预设存在。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    state = facade.refresh().state
    local_ref = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "super_menu"
    )
    facade.create_preset("shortcut-preset", (local_ref,))
    executable = tmp_path / "GOH_Mod_Workbench.exe"
    executable.write_bytes(b"MZ")
    output = tmp_path / "Desktop" / "shortcut.lnk"
    calls: list[tuple[object, ...]] = []

    def fake_create_shortcut(
        self: object,
        preset_name: str,
        output_path: Path,
        workbench_executable: Path,
        *,
        icon_path: Path | None = None,
        overwrite: bool = False,
    ) -> ShortcutResult:
        calls.append((self, preset_name, output_path, workbench_executable, icon_path, overwrite))
        return ShortcutResult(
            output_path=output_path,
            target_path=workbench_executable,
            arguments="--cli launch --preset shortcut-preset",
            icon_path=icon_path or workbench_executable,
        )

    monkeypatch.setattr(
        "goh_mm.services.launcher_service.LauncherService.create_shortcut",
        fake_create_shortcut,
    )

    result = facade.create_shortcut("shortcut-preset", output, executable)

    assert result.output_path == output
    assert calls
    assert calls[0][1] == "shortcut-preset"


def _write_options_tokens(options_path: Path, tokens: tuple[str, ...]) -> None:
    """把隔离 options.set 的 mods 区替换为给定 token；只用于临时夹具。"""
    replacement = replace_options_mods(
        options_path.read_bytes(),
        tokens,
        newline=b"\r\n",
    )
    options_path.write_bytes(replacement.data)


def test_preview_snapshot_is_frozen_read_only_and_reports_order_and_set_diff(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """合法快照预览复用真实校验，准确报告新增、移除和仅顺序变化。"""
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    options_path = isolated_goh_environment.options_path
    first = "super_menu:0"
    second = "mod_3843004374:0"
    third = "extra_local:0"
    _write_options_tokens(options_path, (first, second))

    snapshot = facade.create_snapshot(notes="预览基线")

    assert snapshot is not None
    assert snapshot.reason == "手动快照"
    assert snapshot.notes == "预览基线"
    snapshot_bytes = snapshot.path.read_bytes()
    metadata_bytes = snapshot.metadata_path.read_bytes()
    revision = facade.state.revision
    snapshot_ids = tuple(item.snapshot_id for item in facade.list_snapshots())

    identical = facade.preview_snapshot(snapshot.snapshot_id)
    assert isinstance(identical, SnapshotPreview)
    assert identical.snapshot_tokens == (first, second)
    assert identical.current_tokens == (first, second)
    assert identical.added_tokens == ()
    assert identical.removed_tokens == ()
    assert identical.order_changed is False
    assert identical.profile_id == "offline"
    assert identical.snapshot_id == snapshot.snapshot_id

    _write_options_tokens(options_path, (second, first))
    reordered = facade.preview_snapshot(snapshot.snapshot_id)
    assert reordered.added_tokens == ()
    assert reordered.removed_tokens == ()
    assert reordered.order_changed is True

    _write_options_tokens(options_path, (first, third))
    changed = facade.preview_snapshot(snapshot.snapshot_id)
    assert changed.added_tokens == (third,)
    assert changed.removed_tokens == (second,)
    assert changed.order_changed is False

    _write_options_tokens(options_path, (second, first, third))
    current_bytes = options_path.read_bytes()
    mixed = facade.preview_snapshot(snapshot.snapshot_id)
    assert mixed.added_tokens == (third,)
    assert mixed.removed_tokens == ()
    assert mixed.order_changed is True

    assert options_path.read_bytes() == current_bytes
    assert snapshot.path.read_bytes() == snapshot_bytes
    assert snapshot.metadata_path.read_bytes() == metadata_bytes
    assert facade.state.revision == revision
    assert tuple(item.snapshot_id for item in facade.list_snapshots()) == snapshot_ids
    with pytest.raises(FrozenInstanceError):
        identical.order_changed = True


def test_preview_snapshot_rejects_paths_unknown_ids_profile_mismatch_and_corruption(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """预览只接受已列出的精确 ID，并拒绝路径、错误归属和损坏内容。"""
    paths = _app_paths(tmp_path)
    facade = WorkbenchFacade(
        paths,
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    snapshot = facade.create_snapshot(notes="合法基线")
    assert snapshot is not None
    revision = facade.state.revision

    with pytest.raises(FacadeSafetyError):
        facade.preview_snapshot(str(isolated_goh_environment.options_path))
    with pytest.raises(FacadeSafetyError):
        facade.preview_snapshot("../" + snapshot.snapshot_id)
    with pytest.raises(FacadeSafetyError):
        facade.preview_snapshot("options-does-not-exist")

    other_profile_dir = paths.snapshots_dir / "123"
    other_profile_dir.mkdir(parents=True)
    copy2(snapshot.path, other_profile_dir / snapshot.path.name)
    copy2(snapshot.metadata_path, other_profile_dir / snapshot.metadata_path.name)
    with pytest.raises(FacadeSafetyError):
        facade.preview_snapshot(snapshot.snapshot_id, profile_id="123")

    snapshot.path.write_bytes(b"{options\r\n}\r\n")
    with pytest.raises(FacadeSafetyError):
        facade.preview_snapshot(snapshot.snapshot_id)
    assert facade.state.revision == revision


def test_window_geometry_merges_latest_ui_without_business_revision(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """几何 metadata 只合并窗口字段，保留最新语言/主题且不推进业务 revision。"""
    paths = _app_paths(tmp_path)
    facade = WorkbenchFacade(
        paths,
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    facade.refresh()
    desired_ui = replace(
        facade.state.config.ui,
        language="en_US",
        theme="clean_light",
    )
    facade.update_settings(ui=desired_ui)
    revision = facade.state.revision

    updated = facade.update_window_geometry((40, 50, 1240, 800))

    assert updated.revision == revision
    assert updated.config.ui.language == "en_US"
    assert updated.config.ui.theme == "clean_light"
    assert updated.config.ui.window_geometry == (40, 50, 1240, 800)
    persisted = ConfigService(paths.config_file).load()
    assert persisted.ui.language == "en_US"
    assert persisted.ui.theme == "clean_light"
    assert persisted.ui.window_geometry == (40, 50, 1240, 800)


def facade_config_safety(paths: AppPaths, *, max_snapshots: int) -> object:
    """把隔离配置的快照上限设置为测试值。"""
    from dataclasses import replace

    from goh_mm.services.config_service import ConfigService

    service = ConfigService(paths.config_file)
    config = service.load()
    config = replace(
        config,
        safety=SafetySettings(max_snapshots_per_profile=max_snapshots),
    )
    service.save(config)
    return config


def test_unavailable_services(tmp_path, isolated_goh_environment):
    from goh_mm.application import snapshots

    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    for operation in (
        f.create_snapshot,
        f.clear_shader_cache,
        f.run_static_audit,
        f.discard_draft,
        lambda: f.read_diff("missing"),
        lambda: f.analyze_conflicts(severity="invalid"),
        lambda: snapshots._options_service(f, "unknown"),
    ):
        with pytest.raises(FacadeError):
            operation()
    assert f._stale_conflicts(1) is f.state.conflicts
    f.refresh()
    f._state = replace(
        f.state,
        catalogue=replace(f.state.catalogue, game_root=None, docs_root=None),
        active=replace(f.state.active, options_path=None),
    )
    for operation in (
        f.rebuild_vfs,
        f.analyze_conflicts,
        f.diagnose_log,
        f.scan_saves,
        lambda: f.inspect_import(tmp_path / "missing"),
    ):
        with pytest.raises(FacadeError):
            operation()


def test_order_boundary_and_missing_preset(tmp_path, isolated_goh_environment):
    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    f.refresh()
    saved = f.state
    ref = saved.active.draft_refs[0]
    absent = ModRef(ModSource.LOCAL, "absent")
    assert f.move_mod(ref, 0) is saved
    assert f.move_mod(ref, -1) is saved
    for op in (
        lambda: f.move_mod(absent, -1),
        lambda: f.reorder_draft([]),
        lambda: f.reorder_draft_tokens([]),
        lambda: f.export_preset_share_code("absent"),
        lambda: f.load_preset_draft("absent"),
        lambda: f.apply_preset("absent"),
        lambda: f.create_shortcut("absent", tmp_path / "missing.lnk", tmp_path / "missing.exe"),
    ):
        with pytest.raises(FacadeError):
            op()
    assert f.state is saved
    assert f.add_mod(ref) is saved
    f.set_draft_tokens(("super_menu:0", "super_menu:0", "mod_123456789:0"))
    entries = f.state.active.draft_entries
    assert len(entries) == 2
    # A damaged draft can still supply two records for the same engine token.
    f._state = replace(f.state, active=replace(f.state.active, draft_entries=entries + entries[:1]))
    assert "duplicate-engine-token" in {i.code for i in f.validate_active().issues}
    with pytest.raises(FacadeError):
        f.reorder_draft_tokens(f.state.active.draft_tokens)


def test_audit_and_diagnostic_destinations(tmp_path, isolated_goh_environment):
    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    f.refresh()
    f.run_static_audit()
    f.analyze_conflicts(severity="low")
    with pytest.raises(FacadeError, match="唯一"):
        f.read_diff("absent")
    report = f.diagnose_log()
    with pytest.raises(FacadeSafetyError):
        f.export_report(report, isolated_goh_environment.options_path)
    game = tmp_path / "steamapps" / "common" / "game"
    game.mkdir(parents=True)
    (game.parent.parent / "shadercache" / "400750").mkdir(parents=True)
    f._state = replace(
        f.state,
        catalogue=replace(f.state.catalogue, workshop_root=None, game_root=game),
        active=replace(f.state.active, options_path=None),
    )
    assert f.diagnose_log() is not None


def test_snapshot_pruning_rejects_altered_listing(tmp_path, isolated_goh_environment):
    from goh_mm.application import snapshots

    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    f.refresh()
    snap = f.create_snapshot()
    assert snapshots._profile_options_path(f, "offline") == isolated_goh_environment.options_path
    service = snapshots._options_service(f)
    listing = [snap, snap]
    service.list_snapshots = lambda: listing
    for limit in (0, 1):
        f._state = replace(
            f.state,
            config=replace(
                f.state.config,
                safety=replace(f.state.config.safety, max_snapshots_per_profile=limit),
            ),
        )
        for bad in (tmp_path / "escape.set", snap.path.with_suffix(".ini")):
            listing[1] = replace(snap, path=bad)
            with pytest.raises(FacadeSafetyError):
                snapshots._prune_snapshots(f, service)
    snap.metadata_path.write_bytes(b"{")
    snapshots._prune_snapshots(f, service)
    snap.metadata_path.unlink()
    assert not snapshots._snapshot_complete(f, snap)
    assert snap.path.exists()


def test_slice_compatibility_and_stale_results(tmp_path, isolated_goh_environment):
    from goh_mm.application import developer

    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    game, local = developer._require_import_roots(f)
    assert local == game / "mods"
    f.create_preset("legacy")
    code = f.export_preset_share_code("legacy", legacy=True)
    assert not code.startswith("GOHMW1")
    assert f.import_preset_share_code(code).payload.entries[0].mod_id == "super_menu"
    f.analyze_conflicts()
    assert f._stale_conflicts(f.state.revision + 1).stale
    f._state = replace(
        f.state,
        catalogue=replace(f.state.catalogue, game_root=None),
        config=replace(f.state.config, paths=replace(f.state.config.paths, local_mods_path=local)),
    )
    assert developer._require_import_roots(f) == (game, local)


def test_offline_archive_never_chooses_restore_target(tmp_path, isolated_goh_environment):
    from goh_mm.cli.main import main

    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    f.refresh()
    snap = f.create_snapshot()
    raw = snap.path.read_bytes()
    original = isolated_goh_environment.options_path
    original.unlink()
    assert f.list_snapshots("offline")[0].snapshot_id == snap.snapshot_id
    assert f.export_snapshot(snap.snapshot_id, profile_id="offline").read_bytes() == raw
    for cmd, code in [("export", 0), ("restore", 2)]:
        assert (
            main(
                ["snapshots", cmd, snap.snapshot_id, "--profile", "offline"],
                facade_factory=lambda: f,
            )
            == code
        )
    assert not original.exists()


def test_reject_unlisted_or_redirected_profile(tmp_path, isolated_goh_environment, monkeypatch):
    from goh_mm.services import archive_support

    f = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=_Guard(),
        discovery=_Discovery(_discovery_result(isolated_goh_environment)),
    )
    f.refresh()
    snap = f.create_snapshot()
    original = isolated_goh_environment.options_path
    alternate = tmp_path / "outside" / "offline" / "options.set"
    alternate.parent.mkdir(parents=True)
    data = b'{options {mods "keep:0"}}'
    alternate.write_bytes(data)
    for bad in (
        str(alternate.parent),
        "",
        "..",
        "./offline",
        "A/B",
        "../offline",
        "CON",
        "offline.",
        "x:y",
        "unknown",
    ):
        with pytest.raises(FacadeSafetyError):
            f.restore_snapshot(snap.snapshot_id, profile_id=bad)
    saved = f.state
    profile = next(p for p in saved.catalogue.profiles if p.profile_id == "offline")
    for records in [(), (profile, profile), (replace(profile, options_path=alternate),)]:
        f._state = replace(saved, catalogue=replace(saved.catalogue, profiles=records))
        with pytest.raises(FacadeSafetyError):
            f.restore_snapshot(snap.snapshot_id)
    f._state = replace(saved, active=replace(saved.active, options_path=alternate))
    with pytest.raises(FacadeSafetyError):
        f.restore_snapshot(snap.snapshot_id)
    f._state = saved
    monkeypatch.setattr(archive_support, "is_link_or_reparse", lambda path: path == original.parent)
    with pytest.raises(FacadeSafetyError):
        f.restore_snapshot(snap.snapshot_id)
    assert alternate.read_bytes() == data
    assert original.read_bytes() == snap.path.read_bytes()


def test_store_rejects_nested_ids_and_invalid_notes(tmp_path):
    from goh_mm.services.options_service import (
        OptionsService,
        OptionsServiceError,
        SnapshotStore,
        SnapshotValidationError,
    )

    with pytest.raises(SnapshotValidationError):
        SnapshotStore("parent/child", tmp_path)
    service = OptionsService(
        tmp_path / "offline" / "options.set", tmp_path / "snapshots", guard=_Guard()
    )
    with pytest.raises(OptionsServiceError):
        service.create_snapshot(notes=123)
    assert not (tmp_path / "snapshots").exists()


def test_install_patch_and_restore_draft(tmp_path, isolated_goh_environment):
    from goh_mm.services.archive_support import directory_file_manifest
    from goh_mm.services.patch_service import plan_merge, plan_po
    from goh_mm.services.vfs_index_service import VfsIndexService

    env = isolated_goh_environment
    original_options = env.options_path.read_bytes()
    addon = env.game_root / "mods" / "addon"
    addon.mkdir(exist_ok=True)
    (addon / "mod.info").write_bytes(b'{mod {name "Addon"}}')
    for name in ("super_menu", "addon"):
        (env.game_root / "mods" / name / "resource" / "set").mkdir(parents=True, exist_ok=True)
        folder = env.game_root / "mods" / name / "localizations" / "en"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.po").write_bytes(f'msgid "key"\nmsgstr "{name}"\n'.encode())
        (env.game_root / "mods" / name / "resource" / "set" / "entitymanager.set").write_bytes(
            f"{{{name}}}".encode()
        )
    protected = [env.game_root, env.docs_root, env.workshop_root]
    baseline = [directory_file_manifest(p) for p in protected]
    f = WorkbenchFacade(
        _app_paths(tmp_path), guard=_Guard(), discovery=_Discovery(_discovery_result(env))
    )
    f.refresh()
    f.set_draft_refs([ModRef(ModSource.LOCAL, key) for key in ("super_menu", "addon")])
    old = f.state.active.draft_tokens
    conflicts = f.analyze_conflicts()
    index = VfsIndexService(f.app_paths.vfs_index_file)
    item = next(x for x in conflicts.conflicts if x.vfs_path == "set/entitymanager.set")
    merge = plan_merge(index, item)
    po = plan_po(index, conflicts.po_conflicts[0])
    f.update_patch(
        [(merge, {0: "winner", 1: "winner"}), (po, {})], expected_revision=f.state.revision
    )
    assert f.state.active.draft_tokens == (*old, "zz_workbench_patch:0")
    assert not f.state.active.draft_entries[-1].missing
    assert env.options_path.read_bytes() == original_options
    f.update_patch(None, expected_revision=f.state.revision)
    assert f.state.active.draft_tokens == old
    assert [directory_file_manifest(p) for p in protected] == baseline


def test_acf_drift_cli_snapshot_and_preset(tmp_path, isolated_goh_environment, capsys):
    import json

    from goh_mm.cli.main import main
    from goh_mm.core.exceptions import SteamDiscoveryError
    from goh_mm.core.steam_discovery import SteamDiscovery

    env = isolated_goh_environment
    root = env.workshop_root.parent.parent
    acf = root / "appworkshop_400750.acf"
    discovery = _Discovery(_discovery_result(env))
    reader = SteamDiscovery(environ={}, home=tmp_path)
    acf.write_text('"AppWorkshop"\n{\n"broken"\n{')
    with pytest.raises(SteamDiscoveryError):
        reader.parse_workshop_metadata(root)

    def set_version(version):
        acf.write_text(
            '"AppWorkshop"\n{\n"WorkshopItemsInstalled"\n{\n"3843004374"\n{\n"manifest" "'
            + version
            + '"\n"timeupdated" "'
            + version
            + '"\n"NeedsUpdate" "1"\n}\n}\n}'
        )
        discovery.result = replace(
            discovery.result, workshop_items=reader.parse_workshop_metadata(root)
        )

    set_version("100")
    env.options_path.write_bytes(b'{options {mods "mod_3843004374:0"}}')
    f = WorkbenchFacade(_app_paths(tmp_path), guard=_Guard(), discovery=discovery)
    f.refresh()
    before = env.options_path.read_bytes()
    snap = f.create_snapshot()
    set_version("200")
    assert main(["status", "--json"], facade_factory=lambda: f) == 0
    change = json.loads(capsys.readouterr().out)["workshop_changes"][0]
    assert change["baseline"] == snap.snapshot_id
    assert change["changed"]
    assert change["pending"]
    assert change["manifest"] == "200"
    f.create_preset("retain")
    set_version("300")
    f.refresh()
    assert f.state.catalogue.workshop_changes[0].baseline == "preset:retain"
    assert env.options_path.read_bytes() == before


def test_rejected_launch_preserves_config(tmp_path, isolated_goh_environment):
    from goh_mm.core.process_guard import ProcessGuard

    opened = []
    env = isolated_goh_environment
    facade = WorkbenchFacade(
        _app_paths(tmp_path),
        guard=ProcessGuard(monitor_game=True, process_probe=lambda: [(100, "call_to_arms.exe")]),
        discovery=_Discovery(_discovery_result(env)),
        launcher_uri_opener=opened.append,
        launcher_runner=lambda *a, **kw: opened.append("runner"),
    )
    state = facade.refresh().state
    local = next(
        record.ref for record in state.catalogue.records if record.ref.mod_id == "3843004374"
    )
    facade.create_preset("repeat", (local,))
    before = env.options_path.read_bytes()
    with pytest.raises(ProcessRunningError):
        facade.launch(preset_name="repeat", mode="steam")
    assert not opened

    assert before == env.options_path.read_bytes()
