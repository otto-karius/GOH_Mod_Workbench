"""主 Agent 独立验收 GUI 依赖的真实快照预览、备注与 msgfmt 状态。"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GohMMError, SteamDiscoveryError
from goh_mm.core.models import AppConfig, ConfigPaths
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services.config_service import ConfigService


class _ConfiguredDiscovery(SteamDiscovery):
    """只替换本机探测，后续配置/Profile/Options 解析仍走真实引擎。"""

    def discover(self):
        raise SteamDiscoveryError("本组仅使用已配置隔离环境。")


def _facade(environment: SimpleNamespace, tmp_path: Path, processes: list) -> WorkbenchFacade:
    paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    ConfigService(paths.config_file).save(
        replace(
            AppConfig.default(),
            paths=ConfigPaths(
                game_path=environment.game_root,
                workshop_path=environment.workshop_root,
                docs_path=environment.docs_root,
                active_profile_id="offline",
            ),
        )
    )
    facade = WorkbenchFacade(
        paths,
        discovery=_ConfiguredDiscovery(),
        guard=ProcessGuard(process_probe=lambda: processes),
    )
    assert facade.refresh().applied
    return facade


def _snapshot_bytes(root: Path) -> dict[str, bytes]:
    """对自有快照沙箱建立逐字节观察，不依赖被测服务返回值。"""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_geometry_metadata_survives_inflight_refresh_without_invalidating_draft(
    isolated_goh_environment: SimpleNamespace, tmp_path: Path, monkeypatch
) -> None:
    """窗口移动属于元数据：刷新扫描中保存几何不能制造冲突或回退位置。"""
    environment = isolated_goh_environment
    facade = _facade(environment, tmp_path, [])
    initial_revision = facade.state.revision
    original_options = environment.options_path.read_bytes()
    original_draft = facade.state.active.draft_tokens
    started = threading.Event()
    release = threading.Event()

    def slow_discovery():
        started.set()
        assert release.wait(3)
        raise SteamDiscoveryError("隔离环境仅使用已配置路径。")

    monkeypatch.setattr(facade.discovery, "discover", slow_discovery)
    geometry = (30, 40, 1260, 780)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(facade.refresh)
        try:
            assert started.wait(2)
            result = facade.update_window_geometry(geometry)
            assert result.revision == initial_revision
            assert result.active.draft_tokens == original_draft
        finally:
            release.set()
        refreshed = pending.result(timeout=4)
    assert refreshed.applied
    assert not refreshed.stale
    assert facade.state.config.ui.window_geometry == geometry
    assert ConfigService(facade.app_paths.config_file).load().ui.window_geometry == geometry
    assert facade.state.active.draft_tokens == original_draft
    assert environment.options_path.read_bytes() == original_options


def test_snapshot_preview_notes_legacy_compatibility_and_read_only_safety(
    isolated_goh_environment: SimpleNamespace, tmp_path: Path
) -> None:
    """完整预览读取当前盘面、备注可往返，运行中只读允许，拒绝路径/跨档/坏 hash。"""
    environment = isolated_goh_environment
    processes: list[tuple[int, str]] = []
    facade = _facade(environment, tmp_path, processes)
    options = environment.options_path
    options.write_bytes(b'{options {mods "super_menu:0" "mod_3843004374:0"}}')
    facade.refresh()
    snapshot = facade.create_snapshot(notes="独立备注：中文、空格与 ; 分号", reason="手动快照")
    assert snapshot is not None
    assert snapshot.notes == "独立备注：中文、空格与 ; 分号"
    assert facade.list_snapshots()[0].notes == snapshot.notes
    options.write_bytes(b'{options {mods "mod_3843004374:0" "super_menu:0"}}')
    current_bytes = options.read_bytes()
    before = _snapshot_bytes(facade.app_paths.snapshots_dir)
    state = facade.state
    processes.append((9876, "call_to_arms.exe"))
    preview = facade.preview_snapshot(snapshot.snapshot_id)
    assert preview.snapshot_tokens == ("super_menu:0", "mod_3843004374:0")
    assert preview.current_tokens == ("mod_3843004374:0", "super_menu:0")
    assert preview.order_changed
    assert not preview.added_tokens
    assert not preview.removed_tokens
    assert facade.state == state
    for invalid in ("unknown", str(snapshot.path), "../" + snapshot.snapshot_id):
        with pytest.raises(GohMMError):
            facade.preview_snapshot(invalid)
    with pytest.raises(GohMMError):
        facade.preview_snapshot(snapshot.snapshot_id, profile_id="12345")
    assert _snapshot_bytes(facade.app_paths.snapshots_dir) == before
    assert options.read_bytes() == current_bytes

    metadata = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
    metadata.pop("notes")
    snapshot.metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    legacy_before = _snapshot_bytes(facade.app_paths.snapshots_dir)
    assert facade.list_snapshots()[0].notes == ""
    assert facade.preview_snapshot(snapshot.snapshot_id).snapshot_tokens == preview.snapshot_tokens
    assert _snapshot_bytes(facade.app_paths.snapshots_dir) == legacy_before
    snapshot.path.write_bytes(b'{options {mods "tampered:0"}}')
    with pytest.raises(GohMMError):
        facade.preview_snapshot(snapshot.snapshot_id)
    assert options.read_bytes() == current_bytes
