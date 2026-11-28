"""主 Agent 从独立样本与公开接口核验 VFS 和冲突语义。"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import pytest

from goh_mm.core.exceptions import VfsCancelledError, VfsContentError, VfsProtectedDestinationError
from goh_mm.core.models import ConflictSeverity, ModRef, ModSource
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.vfs_index_service import VfsIndexService


def _write_zip(path: Path, entries: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def _write_loose(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_mixed_loose_pak_pat_and_localization_are_one_logical_namespace(tmp_path: Path) -> None:
    """手工算出的覆盖结果须同时涵盖散文件、子目录包、数字补丁与本地化。"""
    root = tmp_path / "mixed"
    _write_loose(root, "mod.info", b'{mod {name "Mixed"}}')
    _write_loose(root, "resource/set/loose.set", b"loose")
    _write_loose(root, "localizations/ch/interface/loose.po", b"loose translation")
    _write_zip(root / "resource/base.pak", {"set/packed.inc": b"base", "map/a.mi": b"map"})
    _write_zip(
        root / "resource/entity/extra.pak",
        {"unit/new.def": b"relative prefix", "entity/full.def": b"full prefix"},
    )
    _write_zip(root / "localizations/ch.pak", {"ch/interface/packed.po": b"packed translation"})
    _write_zip(root / "2.pat", {".patch": b"descriptor", "set/packed.inc": b"patch two"})
    _write_zip(root / "1.pat", {".patch": b"descriptor", "resource/set/packed.inc": b"patch one"})
    index = VfsIndexService(tmp_path / "index.sqlite3")
    initial = index.index_source("local::mixed", root)
    assert initial.changed
    assert index.paths_for_source("local::mixed") == {
        "set/loose.set",
        "set/packed.inc",
        "map/a.mi",
        "entity/unit/new.def",
        "entity/full.def",
        "localizations/ch/interface/loose.po",
        "localizations/ch/interface/packed.po",
    }
    assert index.read_bytes("local::mixed", "set/packed.inc") == b"patch two"
    assert index.read_bytes("local::mixed", "entity/unit/new.def") == b"relative prefix"
    assert not index.index_source("local::mixed", root).changed
    (root / "resource/set/loose.set").unlink()
    assert index.index_source("local::mixed", root).changed
    assert "set/loose.set" not in index.paths_for_source("local::mixed")


def test_cancelled_rebuild_preserves_the_previously_completed_index(tmp_path: Path) -> None:
    """利用公开进度回调取消已扫描的新版本，旧索引及摘要必须继续可用。"""
    root = tmp_path / "mod"
    _write_loose(root, "resource/set/original.set", b"original")
    index = VfsIndexService(tmp_path / "index.sqlite3")
    index.index_source("local::demo", root)
    before = index.source_summary("local::demo")
    _write_loose(root, "resource/set/new.set", b"new")
    cancelled = False

    def cancel_after_scan(current: int, total: int) -> None:
        nonlocal cancelled
        if current == total and total > 0:
            cancelled = True

    with pytest.raises(VfsCancelledError):
        index.index_source(
            "local::demo", root, progress=cancel_after_scan, cancel=lambda: cancelled
        )
    assert index.source_summary("local::demo") == before
    assert index.paths_for_source("local::demo") == {"set/original.set"}
    assert index.read_bytes("local::demo", "set/original.set") == b"original"


def test_real_mount_order_keeps_resource_and_localization_mount_groups(
    real_environment: dict[str, Any],
) -> None:
    """STARTUP 统计行分隔的资源和本地化挂载段属于同一启动，不能丢掉资源段。"""
    game = Path(real_environment["game_root"])
    log = Path(real_environment["docs_root"]) / "log" / "game.log"
    expected = []
    for filename, _count in real_environment["mount_order"]:
        path = Path(filename)
        if path.is_relative_to(game):
            relative = path.relative_to(game)
            if relative.parts[0].lower() in {"resource", "localizations"}:
                value = relative.as_posix()
                if value not in expected:
                    expected.append(value)
    assert len(expected) == 47
    assert VfsIndexService.mount_order_from_log(log, game) == tuple(expected)


def test_path_lowercasing_does_not_collapse_distinct_unicode_names(tmp_path: Path) -> None:
    """规范要求转小写，不能把不同路径的德文 ß 改写为两个 s。"""
    root = tmp_path / "mod"
    _write_zip(root / "resource/test.pak", {"set/Straße.inc": b"sharp", "set/strasse.inc": b"ss"})
    index = VfsIndexService(tmp_path / "index.sqlite3")
    index.index_source("local::unicode", root)
    assert index.paths_for_source("local::unicode") == {"set/straße.inc", "set/strasse.inc"}
    assert index.read_bytes("local::unicode", "set/straße.inc") == b"sharp"
    assert index.read_bytes("local::unicode", "set/strasse.inc") == b"ss"


def test_conflict_severity_and_reversal_obey_literal_rules(tmp_path: Path) -> None:
    """四条共享路径未达双份阈值，分别验证全局、征服、背景和文本分级。"""
    paths = {
        "set/breed/presets/perks/health.inc": ConflictSeverity.CRITICAL,
        "set/multiplayer/units/roster_conquest.set": ConflictSeverity.HIGH,
        "texture/menu/video_bkg.dds": ConflictSeverity.MEDIUM,
        "localizations/ch/interface/name.po": ConflictSeverity.LOW,
    }
    index = VfsIndexService(tmp_path / "index.sqlite3")
    refs = (ModRef(ModSource.LOCAL, "first"), ModRef(ModSource.LOCAL, "second"))
    for ref in refs:
        root = tmp_path / ref.mod_id
        for path in paths:
            physical = path if path.startswith("localizations/") else f"resource/{path}"
            _write_loose(root, physical, str(ref).encode())
        index.index_source(str(ref), root)
    service = ConflictService(index)
    conflicts = {item.vfs_path: item for item in service.analyze(refs)}
    assert {path: item.severity for path, item in conflicts.items()} == paths
    assert all(item.winner == refs[1] and item.losers == (refs[0],) for item in conflicts.values())
    assert all(item.winner == refs[0] for item in service.analyze(tuple(reversed(refs))))


def test_stale_index_size_cannot_bypass_actual_read_quota_and_exports_are_protected(
    tmp_path: Path,
) -> None:
    """磁盘内容增长后仍按实际读取限额拒绝，导出不得覆盖另一个已索引 Mod。"""
    first, second = tmp_path / "first", tmp_path / "second"
    _write_loose(first, "resource/set/test.inc", b"a")
    _write_loose(second, "resource/set/test.inc", b"second")
    index = VfsIndexService(tmp_path / "index.sqlite3")
    index.index_source("local::first", first)
    index.index_source("local::second", second)
    (first / "resource/set/test.inc").write_bytes(b"a" * 20)
    with pytest.raises(VfsContentError):
        index.read_bytes("local::first", "set/test.inc", max_bytes=5)
    with pytest.raises(VfsProtectedDestinationError):
        index.export_entry(
            "local::first", "set/test.inc", second / "resource/set/test.inc", overwrite=True
        )
    assert (second / "resource/set/test.inc").read_bytes() == b"second"
