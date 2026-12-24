"""v1.1.0 核心与服务层隐藏缺陷防回归专项测试。"""

from __future__ import annotations

import errno
import logging
from dataclasses import replace
from pathlib import Path

import pytest

import goh_mm.app as app_module
from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.fs_utils import replace_directory_atomic
from goh_mm.core.models import (
    AppConfig,
    ConfigPaths,
    LauncherSettings,
    ModRef,
    ModSource,
    ProcessStatus,
    ShareCodeEntry,
    ShareCodeImportResult,
    ShareCodePayload,
)
from goh_mm.services.log_diagnostics_service import _third_party_files
from goh_mm.ui.dialogs.shortcut_dialog import _sanitize_windows_filename


def _make_app_paths(root: Path) -> AppPaths:
    data_dir = root / "data"
    return AppPaths(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        vfs_index_file=data_dir / "vfs_index.sqlite3",
        snapshots_dir=data_dir / "snapshots",
        thumbs_cache_dir=data_dir / "thumbs_cache",
        logs_dir=data_dir / "logs",
        portable=True,
    )


def test_facade_launch_overrides_no_mods_and_safe_without_sticky_or(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配置勾选 safe_no_mods/safe_reset_cfg 时，显式传入 False 必须真正关闭，传 None 继承。"""
    app_paths = _make_app_paths(tmp_path)
    facade = WorkbenchFacade(app_paths)
    facade.config_service.save(
        replace(
            AppConfig.default(),
            paths=ConfigPaths(game_path=tmp_path),
            launcher=LauncherSettings(
                mode="exe",
                safe_no_mods=True,
                safe_reset_cfg=True,
            ),
        )
    )
    facade._state = replace(
        facade._state,
        config=facade.config_service.load(),
        process_status=ProcessStatus(running=False),
    )

    recorded_requests: list[object] = []

    class _FakeLauncher:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def launch(
            self,
            mode: str = "steam",
            *,
            extra_args: object = (),
            no_mods: bool = False,
            safe: bool = False,
        ) -> object:
            recorded_requests.append(
                {
                    "mode": mode,
                    "extra_args": extra_args,
                    "no_mods": no_mods,
                    "safe": safe,
                }
            )
            return type("LaunchRes", (), {"launched": True, "command": ("call_to_arms.exe",)})()

    monkeypatch.setattr("goh_mm.application.launch_share.LauncherService", _FakeLauncher)

    # 1. 显式传 False 必须覆盖配置中的 True
    facade.launch(no_mods=False, safe=False)
    assert recorded_requests[-1]["no_mods"] is False  # type: ignore[index]
    assert recorded_requests[-1]["safe"] is False  # type: ignore[index]

    # 2. 不传（None）时继承配置里的 True
    facade.launch(no_mods=None, safe=None)
    assert recorded_requests[-1]["no_mods"] is True  # type: ignore[index]
    assert recorded_requests[-1]["safe"] is True  # type: ignore[index]


def test_sanitize_windows_filename_preserves_chinese_and_avoids_mod_lnk_collision() -> None:
    """中文预设名称保留全部可读汉字，不再全被下划线洗成重复文件名。"""
    assert _sanitize_windows_filename("东线装甲增强") == "东线装甲增强"
    assert _sanitize_windows_filename("战争机器:测试<V2>") == "战争机器_测试_V2_"
    assert _sanitize_windows_filename("CON") == "_CON"
    assert _sanitize_windows_filename("   ") == "preset"


def test_load_share_result_to_draft_deduplicates_preserving_order(tmp_path: Path) -> None:
    """分享码含大小写不同或重复的同源条目时，载入草稿应按 (source, casefold) 保序去重。"""
    app_paths = _make_app_paths(tmp_path)
    facade = WorkbenchFacade(app_paths)
    payload = ShareCodePayload(
        format="gohmw1",
        name="重复分享预设",
        game_version="1.069.0",
        entries=(
            ShareCodeEntry("3843004374", "Workshop Mod", source=ModSource.WORKSHOP),
            ShareCodeEntry("Local_Mod", "Local One", source=ModSource.LOCAL),
            ShareCodeEntry("3843004374", "Duplicate Workshop", source=ModSource.WORKSHOP),
            ShareCodeEntry("local_mod", "Duplicate Local Different Case", source=ModSource.LOCAL),
        ),
    )
    import_result = ShareCodeImportResult(
        payload=payload,
        resolved=(),
        missing=(),
    )

    state = facade.load_share_result_to_draft(import_result)
    assert state.active.all_draft_refs == (
        ModRef(ModSource.WORKSHOP, "3843004374"),
        ModRef(ModSource.LOCAL, "Local_Mod"),
    )


def test_third_party_binaries_whitelists_official_mss_asi_only(tmp_path: Path) -> None:
    """官方自带 mss/mss64mp3.asi 不再误报，第三方 dxgi.dll 与其它未授权 asi 仍检出。"""
    game_root = tmp_path / "game"
    binaries = game_root / "binaries" / "x64"
    (binaries / "mss").mkdir(parents=True)
    (binaries / "mss" / "mss64mp3.asi").write_bytes(b"official-miles")
    (binaries / "dxgi.dll").write_bytes(b"reshade-proxy")
    (binaries / "custom_hook.asi").write_bytes(b"third-party-asi")

    found = _third_party_files(game_root)
    rel_paths = [item.relative_path for item in found]
    assert "mss/mss64mp3.asi" not in rel_paths
    assert "dxgi.dll" in rel_paths
    assert "custom_hook.asi" in rel_paths


def test_replace_directory_atomic_falls_back_cleanly_on_exdev(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源和目标跨卷导致 os.replace 抛 EXDEV 时，走同盘暂存完成安全替换并清理源码目录。"""
    source = tmp_path / "src_dir"
    target = tmp_path / "dst_dir"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "mod.info").write_text('{name "CrossVolume"}', encoding="utf-8")

    real_replace = app_module.Path.replace
    del real_replace
    import os

    original_os_replace = os.replace
    calls: list[tuple[Path, Path]] = []

    def fake_os_replace(src: object, dst: object) -> None:
        src_p = Path(str(src))
        dst_p = Path(str(dst))
        calls.append((src_p, dst_p))
        if src_p == source and dst_p == target:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        original_os_replace(src_p, dst_p)

    monkeypatch.setattr(os, "replace", fake_os_replace)
    replace_directory_atomic(source, target)

    assert (target / "sub" / "mod.info").read_text(encoding="utf-8") == '{name "CrossVolume"}'
    assert not source.exists()
    assert len(calls) == 2


def test_configure_logging_writes_non_empty_goh_mm_log(tmp_path: Path) -> None:
    """应用日志配置后写入 goh_mm.log 产生非 0 字节完整日志内容。"""
    app_paths = _make_app_paths(tmp_path)
    logger = logging.getLogger("goh_mm")
    saved_handlers = list(logger.handlers)
    for handler in saved_handlers:
        logger.removeHandler(handler)
    try:
        app_module._configure_logging(app_paths)
        logger.info("自检日志写入测试")
        for handler in logger.handlers:
            handler.flush()
        log_file = app_paths.logs_dir / "goh_mm.log"
        assert log_file.is_file()
        assert log_file.stat().st_size > 0
        assert "自检日志写入测试" in log_file.read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            logger.addHandler(handler)
