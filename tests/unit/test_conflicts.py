"""VFS Last Mounted Wins、严重度和三方 Diff 测试。"""

from __future__ import annotations

from pathlib import Path

from goh_mm.core.models import ConflictSeverity, ModRef, ModSource, VfsDiff
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.vfs_index_service import VfsIndexService


def _write_resource(root: Path, relative: str, content: bytes | str) -> None:
    path = root / "resource" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)


def _index(
    service: VfsIndexService,
    tmp_path: Path,
    source_name: str,
    files: dict[str, bytes | str],
) -> ModRef:
    root = tmp_path / source_name
    for relative, content in files.items():
        _write_resource(root, relative, content)
    source = ModRef(ModSource.LOCAL, source_name)
    service.index_source(str(source), root)
    return source


def test_analyze_uses_last_mounted_winner_and_excludes_inactive_sources(
    tmp_path: Path,
) -> None:
    """激活列表末项胜出，原版只提供覆盖基线，非激活源绝不进入冲突。"""
    index = VfsIndexService(tmp_path / "vfs.sqlite3")
    vanilla_root = tmp_path / "vanilla"
    _write_resource(
        vanilla_root,
        "set/breed/presets/perks/health.inc",
        "vanilla",
    )
    index.index_source("vanilla", vanilla_root, vanilla=True)
    first = _index(
        index,
        tmp_path,
        "first",
        {"set/breed/presets/perks/health.inc": "first"},
    )
    second = _index(
        index,
        tmp_path,
        "second",
        {"set/breed/presets/perks/health.inc": "second"},
    )
    third = _index(
        index,
        tmp_path,
        "third",
        {"set/breed/presets/perks/health.inc": "third"},
    )
    _index(
        index,
        tmp_path,
        "inactive",
        {"set/breed/presets/perks/health.inc": "inactive"},
    )
    service = ConflictService(index)

    conflicts = service.analyze((first, second, third))

    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict.winner == third
    assert conflict.losers == (first, second)
    assert conflict.severity is ConflictSeverity.CRITICAL
    assert conflict.category == "critical_global"
    assert conflict.overrides_vanilla
    assert conflict.vanilla_source == "resource/set/breed/presets/perks/health.inc"


def test_high_overlap_pair_escalates_and_reports_statistics(tmp_path: Path) -> None:
    """五文件且 80% 以上重叠的双份升级为 critical，并返回可复核统计。"""
    index = VfsIndexService(tmp_path / "vfs.sqlite3")
    shared = {f"texture/fixture/{number}.dds": f"texture-{number}" for number in range(5)}
    first = _index(index, tmp_path, "high_first", shared)
    second = _index(index, tmp_path, "high_second", shared)
    service = ConflictService(index)

    pairs = service.overlap_pairs((first, second))
    conflicts = service.analyze((first, second))

    assert len(pairs) == 1
    assert pairs[0].overlap_count == 5
    assert pairs[0].overlap_ratio == 1.0
    assert pairs[0].critical
    assert len(conflicts) == 5
    assert all(item.severity is ConflictSeverity.CRITICAL for item in conflicts)
    assert all(item.winner == second for item in conflicts)


def test_three_way_text_diff_is_frozen_and_supports_whitespace(
    tmp_path: Path,
) -> None:
    """三方 Diff 返回文本、大小、容器和逐段行差异，并可忽略空白。"""
    index = VfsIndexService(tmp_path / "vfs.sqlite3")
    vanilla_root = tmp_path / "vanilla"
    _write_resource(
        vanilla_root,
        "set/example.set",
        "header\r\ncommon\r\nold\r\n",
    )
    index.index_source("vanilla", vanilla_root, vanilla=True)
    first = _index(
        index,
        tmp_path,
        "text_first",
        {"set/example.set": "header\r\ncommon\r\nloser\r\n"},
    )
    second = _index(
        index,
        tmp_path,
        "text_second",
        {"set/example.set": " header \r\ncommon\r\nwinner\r\n"},
    )
    service = ConflictService(index)
    conflict = service.analyze((first, second))[0]

    diff = service.read_diff(conflict, first, ignore_whitespace=True)

    assert isinstance(diff, VfsDiff)
    assert diff.winner.ref == second
    assert diff.loser.ref == first
    assert diff.vanilla.source_key == "vanilla"
    assert diff.winner.container_relpath == "resource/set/example.set"
    assert diff.loser.container_relpath == "resource/set/example.set"
    assert diff.vanilla.container_relpath == "resource/set/example.set"
    assert diff.winner.text is not None
    assert diff.loser.text is not None
    assert diff.vanilla.text is not None
    assert any(hunk.tag == "equal" for hunk in diff.winner_vs_loser)
    assert any(hunk.tag == "replace" for hunk in diff.winner_vs_vanilla)


def test_binary_diff_keeps_metadata_without_decoding(tmp_path: Path) -> None:
    """二进制冲突只返回大小和容器信息，不生成乱码文本。"""
    index = VfsIndexService(tmp_path / "vfs.sqlite3")
    first = _index(
        index,
        tmp_path,
        "binary_first",
        {"texture/shared.png": b"\x89PNG-first"},
    )
    second = _index(
        index,
        tmp_path,
        "binary_second",
        {"texture/shared.png": b"\x89PNG-second"},
    )
    service = ConflictService(index)
    conflict = service.analyze((first, second))[0]

    diff = service.read_diff(conflict)

    assert diff.winner.is_binary
    assert diff.loser.is_binary
    assert diff.winner.text is None
    assert diff.loser.text is None
    assert diff.winner.file_size == len(b"\x89PNG-second")
    assert diff.winner.member_name is None
    assert diff.winner_vs_loser == ()


def test_suffix_only_severity_rule_matches_nested_video_path(tmp_path: Path) -> None:
    """video_bkg.dds 后缀规则必须匹配 texture 子目录，不能误归 LOW。"""
    index = VfsIndexService(tmp_path / "vfs.sqlite3")
    first = _index(
        index,
        tmp_path,
        "video_first",
        {"texture/menu/video_bkg.dds": b"first"},
    )
    second = _index(
        index,
        tmp_path,
        "video_second",
        {"texture/menu/video_bkg.dds": b"second"},
    )

    conflict = ConflictService(index).analyze((first, second))[0]

    assert conflict.severity is ConflictSeverity.MEDIUM
