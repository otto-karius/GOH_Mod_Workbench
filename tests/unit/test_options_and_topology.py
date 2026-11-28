"""options 安全写入、快照、依赖和模组库扫描测试。"""

from __future__ import annotations

import hashlib
import json
import stat
import zipfile
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import pytest

from goh_mm.core.exceptions import (
    ArchiveSecurityError,
    DependencyCycleError,
    ProcessRunningError,
)
from goh_mm.core.fs_utils import safe_extract_zip
from goh_mm.core.models import (
    ConflictSeverity,
    DependencyIssueKind,
    LogFinding,
    ModRecord,
    ModRef,
    ModSource,
    SaveModItemStatus,
    SaveModReport,
    VersionCompat,
    VfsConflict,
    WorkshopMeta,
)
from goh_mm.services.catalogue_service import (
    CatalogueService,
    check_version_compatibility,
    find_preview_image,
    parse_mod_info,
    suggest_valid_mod_folder_name,
    validate_local_mod_directory_name,
)
from goh_mm.services.options_service import (
    OptionsService,
    SnapshotValidationError,
    StaleOptionsError,
    analyze_dependencies,
    stable_topological_sort,
)


class _Guard:
    def __init__(self, running: bool = False) -> None:
        self.running = running

    def ensure_stopped(self) -> None:
        if self.running:
            raise ProcessRunningError("call_to_arms.exe", 1234)


def _fixed_clock() -> datetime:
    return datetime(2026, 11, 26, 23, 30, tzinfo=UTC)


def _options(tokens: tuple[str, ...]) -> bytes:
    mod_lines = b"".join(f'\t\t"{token}"\r\n'.encode() for token in tokens)
    return b'{options\r\n\t{video {antialiasing "8x"}}\r\n\t{mods\r\n' + mod_lines + b"\t}\r\n}\r\n"


def _record(
    ref: ModRef,
    *,
    display_name: str | None = None,
    requires: tuple[str, ...] = (),
    minimum: str | None = None,
    maximum: str | None = None,
    folder_name_valid: bool = True,
    folder_name_issue: str | None = None,
    tags: tuple[str, ...] = (),
    workshop_meta: WorkshopMeta | None = None,
) -> ModRecord:
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixtures") / ref.mod_id,
        display_name=display_name or ref.mod_id,
        raw_name=display_name or ref.mod_id,
        raw_desc=f"{display_name or ref.mod_id} description",
        tags=tags,
        requires=requires,
        min_game_version=minimum,
        max_game_version=maximum,
        version_compat=VersionCompat.ANY,
        folder_name_valid=folder_name_valid,
        folder_name_issue=folder_name_issue,
        workshop_meta=workshop_meta,
    )


def test_write_creates_snapshot_and_restore_creates_protection_snapshot(tmp_path: Path) -> None:
    """每次实际写入或恢复前均保留完整 options 快照。"""
    profile_dir = tmp_path / "1000000001"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    original = _options(("super_menu:0",))
    options_path.write_bytes(original)
    guard = _Guard()
    service = OptionsService(
        options_path,
        tmp_path / "snapshots",
        guard=guard,
        clock=_fixed_clock,
    )

    first_write = service.write_mod_tokens(["mod_3837938886"])
    assert first_write.changed
    assert first_write.snapshot is not None
    assert first_write.snapshot.path.read_bytes() == original

    second_write = service.write_mod_tokens(["super_menu:0", "mod_3838344354"])
    assert second_write.snapshot is not None
    assert second_write.snapshot.snapshot_id.endswith("_001")
    assert service.list_snapshots()[0].snapshot_id == second_write.snapshot.snapshot_id

    before_second = _options(("mod_3837938886:0",))
    service.restore_snapshot(second_write.snapshot.path)
    assert options_path.read_bytes() == before_second

    restore = service.restore_snapshot(first_write.snapshot.path)
    assert options_path.read_bytes() == original
    assert restore.protection_snapshot is not None
    assert restore.protection_snapshot.reason == "恢复 options.set 前保护备份"
    assert len(service.list_snapshots()) == 4


def test_snapshot_notes_roundtrip_and_legacy_sidecar_defaults_to_empty(
    tmp_path: Path,
) -> None:
    """新侧车保存备注，自动快照默认为空，旧侧车缺字段按空读取。"""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    options_path.write_bytes(_options(("super_menu:0",)))
    service = OptionsService(options_path, tmp_path / "snapshots", guard=_Guard())

    automatic = service.write_mod_tokens(["mod_3837938886"])
    assert automatic.snapshot is not None
    assert automatic.snapshot.notes == ""
    automatic_metadata = json.loads(automatic.snapshot.metadata_path.read_text(encoding="utf-8"))
    assert automatic_metadata["notes"] == ""

    manual = service.create_snapshot(
        reason="手动快照",
        notes="保留征服主力顺序",
    )
    assert manual is not None
    assert manual.notes == "保留征服主力顺序"
    listed = next(
        snapshot
        for snapshot in service.list_snapshots()
        if snapshot.snapshot_id == manual.snapshot_id
    )
    assert listed.notes == "保留征服主力顺序"

    legacy_metadata = json.loads(manual.metadata_path.read_text(encoding="utf-8"))
    legacy_metadata.pop("notes")
    manual.metadata_path.write_text(
        json.dumps(legacy_metadata, ensure_ascii=False),
        encoding="utf-8",
    )
    legacy = next(
        snapshot
        for snapshot in service.list_snapshots()
        if snapshot.snapshot_id == manual.snapshot_id
    )
    assert legacy.notes == ""


def test_snapshot_notes_reject_non_string_metadata(tmp_path: Path) -> None:
    """损坏的 notes 类型不能经字符串强转静默进入模型。"""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    options_path.write_bytes(_options(()))
    service = OptionsService(options_path, tmp_path / "snapshots", guard=_Guard())
    snapshot = service.create_snapshot(notes="有效备注")
    assert snapshot is not None
    metadata = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
    metadata["notes"] = 123
    snapshot.metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(SnapshotValidationError, match="notes"):
        service.list_snapshots()
    with pytest.raises(SnapshotValidationError, match="notes"):
        service.preview_snapshot(snapshot.snapshot_id)


def test_preview_snapshot_is_strict_and_read_only(tmp_path: Path) -> None:
    """preview 校验 Profile/哈希/AST 后返回 mods，且不创建任何文件或改写源。"""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    options_path.write_bytes(_options(("super_menu:0", "Super_Menu:0", "mod_3838344354")))
    service = OptionsService(options_path, tmp_path / "snapshots", guard=_Guard())
    snapshot = service.create_snapshot(reason="手动快照", notes="只读预览")
    assert snapshot is not None
    options_before = options_path.read_bytes()
    snapshot_before = snapshot.path.read_bytes()
    metadata_before = snapshot.metadata_path.read_bytes()
    files_before = tuple(
        sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file())
    )

    preview = service.preview_snapshot(snapshot.snapshot_id)

    assert preview.snapshot.notes == "只读预览"
    assert preview.snapshot.sha256 == hashlib.sha256(snapshot_before).hexdigest()
    assert preview.mod_tokens == ("super_menu:0", "mod_3838344354:0")
    assert preview.duplicate_tokens == ("super_menu:0",)
    assert options_path.read_bytes() == options_before
    assert snapshot.path.read_bytes() == snapshot_before
    assert snapshot.metadata_path.read_bytes() == metadata_before
    assert (
        tuple(sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*") if path.is_file()))
        == files_before
    )


def test_preview_snapshot_rejects_unknown_cross_profile_hash_and_ast(
    tmp_path: Path,
) -> None:
    """未知 ID、跨档、内容哈希损坏和错误根 AST 均不得提供预览。"""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    options_path.write_bytes(_options(("super_menu:0",)))
    service = OptionsService(options_path, tmp_path / "snapshots", guard=_Guard())
    snapshot = service.create_snapshot()
    assert snapshot is not None

    with pytest.raises(SnapshotValidationError, match="未找到"):
        service.preview_snapshot("options-unknown")

    metadata = json.loads(snapshot.metadata_path.read_text(encoding="utf-8"))
    metadata["profile_id"] = "other-profile"
    snapshot.metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False),
        encoding="utf-8",
    )
    with pytest.raises(SnapshotValidationError, match="Profile"):
        service.preview_snapshot(snapshot.snapshot_id)

    metadata["profile_id"] = "profile"
    snapshot.metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False),
        encoding="utf-8",
    )
    snapshot.path.write_bytes(_options(("mod_3837938886",)))
    with pytest.raises(SnapshotValidationError, match="SHA-256"):
        service.preview_snapshot(snapshot.snapshot_id)

    invalid_root = b'{other {mods {"super_menu:0"}}}\r\n'
    snapshot.path.write_bytes(invalid_root)
    metadata["sha256"] = hashlib.sha256(invalid_root).hexdigest()
    snapshot.metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False),
        encoding="utf-8",
    )
    with pytest.raises(SnapshotValidationError, match="根块"):
        service.preview_snapshot(snapshot.snapshot_id)
    assert options_path.read_bytes() == _options(("super_menu:0",))


def test_write_is_rejected_while_game_is_running(tmp_path: Path) -> None:
    """进程锁命中时不得产生任何写入或快照。"""
    profile_dir = tmp_path / "offline"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    original = _options(())
    options_path.write_bytes(original)
    service = OptionsService(
        options_path,
        tmp_path / "snapshots",
        guard=_Guard(running=True),
    )

    with pytest.raises(ProcessRunningError):
        service.write_mod_tokens(["super_menu:0"])

    assert options_path.read_bytes() == original
    assert service.list_snapshots() == ()


def test_options_write_uses_crlf_for_new_block_without_reformatting_source(
    tmp_path: Path,
) -> None:
    """LF 源文件只保留原非 Mod 字节，新建 mods 块仍固定使用 CRLF。"""
    profile_dir = tmp_path / "offline"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    original = b'{options\n\t{video\n\t\t{antialiasing "8x"}\n\t}\n}\n'
    options_path.write_bytes(original)
    service = OptionsService(options_path, tmp_path / "snapshots", guard=_Guard())

    service.write_mod_tokens(["super_menu:0"])

    assert options_path.read_bytes() == (
        b"{options\n"
        b'\t{video\n\t\t{antialiasing "8x"}\n\t}\n'
        b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n'
        b"}\n"
    )


def test_external_change_after_backup_aborts_stale_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """基线 CAS 防止备份期间的并发画质修改被旧内容覆盖。"""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    original = _options(())
    external = original.replace(b'"8x"', b'"2x"')
    options_path.write_bytes(original)
    service = OptionsService(options_path, tmp_path / "snapshots", guard=_Guard())
    original_snapshot = service._create_snapshot

    def snapshot_then_change(*, reason: str):
        result = original_snapshot(reason=reason)
        options_path.write_bytes(external)
        return result

    monkeypatch.setattr(service, "_create_snapshot", snapshot_then_change)
    with pytest.raises(StaleOptionsError):
        service.write_mod_tokens(["super_menu:0"])
    assert options_path.read_bytes() == external


def test_restore_rechecks_process_guard_after_protection_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复流程在保护备份后若发现游戏启动，必须保持当前文件不变。"""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    options_path = profile_dir / "options.set"
    original = _options(("super_menu:0",))
    options_path.write_bytes(original)
    guard = _Guard()
    service = OptionsService(options_path, tmp_path / "snapshots", guard=guard)
    snapshot = service.create_manual_snapshot()
    assert snapshot is not None
    current = _options(("mod_3837938886",))
    options_path.write_bytes(current)
    original_snapshot = service._create_snapshot

    def snapshot_then_game_starts(*, reason: str):
        result = original_snapshot(reason=reason)
        guard.running = True
        return result

    monkeypatch.setattr(service, "_create_snapshot", snapshot_then_game_starts)
    with pytest.raises(ProcessRunningError):
        service.restore_snapshot(snapshot.path)
    assert options_path.read_bytes() == current


def test_dependency_inversion_missing_and_stable_sort() -> None:
    """依赖前置约束优先，同时保留独立节点的原始相对顺序。"""
    base = ModRef(ModSource.LOCAL, "base")
    child = ModRef(ModSource.LOCAL, "child")
    independent = ModRef(ModSource.LOCAL, "independent")
    missing_child = ModRef(ModSource.LOCAL, "missing_child")
    records = (
        _record(base, display_name="Base Core"),
        _record(child, display_name="Child Mod", requires=("base",)),
        _record(independent, display_name="Independent"),
        _record(missing_child, requires=("not-installed",)),
    )
    active = (child, independent, base, missing_child)

    analysis = analyze_dependencies(active, records)
    assert any(issue.kind is DependencyIssueKind.INVERTED for issue in analysis.issues)
    assert analysis.missing
    sorted_refs = stable_topological_sort(active, records)
    assert sorted_refs.index(base) < sorted_refs.index(child)
    assert sorted_refs.index(independent) < sorted_refs.index(base)


def test_dependency_cycle_is_reported_and_sort_aborts() -> None:
    """双向依赖必须作为环报告，而不是生成伪稳定顺序。"""
    first = ModRef(ModSource.LOCAL, "first")
    second = ModRef(ModSource.LOCAL, "second")
    records = (
        _record(first, requires=("second",)),
        _record(second, requires=("first",)),
    )

    analysis = analyze_dependencies((first, second), records)
    assert analysis.sorted_refs is None
    assert any(issue.kind is DependencyIssueKind.CYCLE for issue in analysis.issues)
    with pytest.raises(DependencyCycleError):
        stable_topological_sort((first, second), records)


@pytest.mark.parametrize(
    ("current", "minimum", "maximum", "expected"),
    [
        ("1.069.0", "any", None, VersionCompat.ANY),
        ("1.069.0", None, None, VersionCompat.ANY),
        ("1.069.0", "1.069", "1.069.9", VersionCompat.COMPATIBLE),
        ("1.070.0", "1.000", "1.069", VersionCompat.OUTDATED),
        ("0.900.0", "1.000", None, VersionCompat.FUTURE),
        ("invalid", "1.0", None, VersionCompat.UNKNOWN),
        (None, "1.0", None, VersionCompat.UNKNOWN),
    ],
)
def test_version_ranges(
    current: str | None,
    minimum: str | None,
    maximum: str | None,
    expected: VersionCompat,
) -> None:
    """`any`、区间两端、补零和非数字版本均按规范判定。"""
    assert check_version_compatibility(current, minimum, maximum) is expected


def test_catalogue_isolates_corrupt_mods_and_supports_advanced_search(tmp_path: Path) -> None:
    """单模组损坏不拖垮全库，且目录、版本、更新和高级筛选可组合。"""
    local_root = tmp_path / "mods"
    workshop_root = tmp_path / "workshop"
    local_root.mkdir()
    workshop_root.mkdir()

    super_menu = local_root / "super_menu"
    super_menu.mkdir()
    (super_menu / "mod.info").write_text(
        '{mod {name "<c(FF0000)>Super</c> Menu"} '
        '{desc "Conquest helper"} {tags "Conquest, UI"} '
        '{require "base"} {minGameVersion "1.000"} {maxGameVersion "1.100"}}',
        encoding="utf-8",
    )
    (super_menu / "1.pat").write_bytes(b"patch")
    (super_menu / "2.pat").write_bytes(b"patch")
    (super_menu / "preview.jpg").write_bytes(b"image")

    base = local_root / "base"
    base.mkdir()
    (base / "mod.info").write_text('{mod {name "Base"}}', encoding="utf-8")

    invalid_name = local_root / "Bad-Name"
    invalid_name.mkdir()
    (invalid_name / "mod.info").write_text('{mod {name "Bad Name"}}', encoding="utf-8")

    corrupt = local_root / "corrupt"
    corrupt.mkdir()
    (corrupt / "mod.info").write_text('{mod {name "unterminated}}', encoding="utf-8")

    workshop = workshop_root / "3843004374"
    workshop.mkdir()
    (workshop / "mod.info").write_text(
        '{mod {name "Workshop Mod"} {tags "Conquest"} {minGameVersion "any"}}',
        encoding="utf-8",
    )
    metadata = WorkshopMeta(
        workshop_id="3843004374",
        manifest="old",
        latest_manifest="new",
    )

    service = CatalogueService(current_game_version="1.069.0")
    snapshot = service.scan(
        local_mods_path=local_root,
        workshop_path=workshop_root,
        workshop_metadata={"3843004374": metadata},
    )

    refs = {record.ref.mod_id for record in snapshot.records}
    assert refs == {"super_menu", "base", "bad-name", "3843004374"}
    assert any(item.code == "invalid-mod-info" for item in snapshot.diagnostics)
    assert any(item.code == "invalid-local-folder-name" for item in snapshot.diagnostics)
    record = next(item for item in snapshot.records if item.ref.mod_id == "super_menu")
    assert record.display_name == "Super Menu"
    assert record.patch_ids == (1, 2)
    assert record.version_compat is VersionCompat.COMPATIBLE

    search = service.search(
        snapshot.records,
        "source:workshop tag:conquest outdated:true",
        conflict_severities={record.ref: ConflictSeverity.HIGH},
    )
    assert tuple(item.ref.mod_id for item in search) == ("3843004374",)


def test_catalogue_deduplicates_by_engine_id_and_prefers_workshop(tmp_path: Path) -> None:
    """本地 mod_<id> 与工坊同引擎 ID 冲突时保留后者并产生 shadowed 告警。"""
    local_root = tmp_path / "mods"
    workshop_root = tmp_path / "workshop"
    for folder in (
        local_root / "mod_3843004374",
        local_root / "super_menu",
        workshop_root / "3843004374",
    ):
        folder.mkdir(parents=True)
        (folder / "mod.info").write_text(
            f'{{mod {{name "{folder.name}"}}}}',
            encoding="utf-8",
        )

    snapshot = CatalogueService(current_game_version="1.069.0").scan(
        local_mods_path=local_root,
        workshop_path=workshop_root,
    )

    assert {record.ref for record in snapshot.records} == {
        ModRef(ModSource.WORKSHOP, "3843004374"),
        ModRef(ModSource.LOCAL, "super_menu"),
    }
    shadowed = next(item for item in snapshot.diagnostics if item.code == "shadowed-by-workshop")
    assert shadowed.ref == ModRef(ModSource.LOCAL, "mod_3843004374")
    assert "保留后者 workshop::3843004374" in shadowed.message


def test_mod_info_reserved_nested_blocks_keep_full_ast() -> None:
    """保留字段的嵌套 delete/file 块须保留完整 AST，同时维持标量 API。"""
    source = (
        "{mod\r\n"
        '\t{name "Fixture"}\r\n'
        '\t{fileId "fixture-id"}\r\n'
        "\t{delete\r\n"
        '\t\t{file "resource/old_a.pak"}\r\n'
        '\t\t{file "resource/old_b.pak"}\r\n'
        "\t}\r\n"
        '\t{custom "scalar"}\r\n'
        "}\r\n"
    )
    encoded = source.encode()

    info = parse_mod_info(encoded)
    scalar_fields = dict(info.reserved_fields)
    block_by_key = {block.key: block for block in info.reserved_blocks}

    assert scalar_fields["custom"] == ("scalar",)
    assert scalar_fields["delete"] == ()
    assert info.reserved_ast is info.reserved_blocks
    delete_block = block_by_key["delete"]
    assert tuple(child.key for child in delete_block.children) == ("file", "file")
    assert tuple(child.values[0].value for child in delete_block.children) == (
        "resource/old_a.pak",
        "resource/old_b.pak",
    )
    assert encoded[delete_block.start_byte : delete_block.end_byte].startswith(b"{delete")


def test_preview_image_fallback_uses_deterministic_root_jpg_png_order(
    tmp_path: Path,
) -> None:
    """固定预览名缺失时仅从根目录图片中按稳定名称顺序选首个。"""
    folder = tmp_path / "mod"
    folder.mkdir()
    (folder / "zeta.JPG").write_bytes(b"jpg")
    (folder / "alpha.png").write_bytes(b"png")
    (folder / "cover.webp").write_bytes(b"webp")
    nested = folder / "nested"
    nested.mkdir()
    (nested / "a.jpg").write_bytes(b"nested")

    assert find_preview_image(folder) == folder / "alpha.png"

    (folder / "logo.jpg").write_bytes(b"fixed")
    assert find_preview_image(folder) == folder / "logo.jpg"


def test_local_directory_diagnostic_and_suggestion_are_engine_oriented() -> None:
    """非法目录告警与建议使用 GEM2 可接受的 ASCII 下划线名。"""
    valid, issue = validate_local_mod_directory_name("Super Menu")
    assert not valid
    assert issue is not None
    assert "GEM2" in issue
    assert suggest_valid_mod_folder_name("Super Menu (中文)") == "super_menu"


def test_phase2_shared_contract_models_are_immutable(tmp_path: Path) -> None:
    """冲突、存档和日志共享模型均可构造且不可原地修改。"""
    ref = ModRef(ModSource.LOCAL, "super_menu")
    conflict = VfsConflict(
        vfs_path="set/test.set",
        severity=ConflictSeverity.HIGH,
        category="load_order",
        reason="后加载覆盖先加载",
        winner=ref,
        losers=(),
        overrides_vanilla=False,
    )
    item = SaveModItemStatus("super_menu:0", "ready", resolved_ref=ref)
    report = SaveModReport(
        save_path=tmp_path / "campaign.sav",
        save_kind="campaign",
        save_name="测试",
        game_version="1.069.0",
        timestamp=1,
        army="ger",
        enemy_army="rus",
        region="talvisota",
        difficulty="heroic",
        played_games=1,
        required_tokens=("super_menu:0",),
        item_statuses=(item,),
        overall_status="ready",
    )
    finding = LogFinding(
        level="critical",
        rule_id="fixture",
        title="测试",
        detail="测试详情",
        source_file="game.log",
        line_number=1,
        suspected_mods=(ref,),
        suggestion="测试建议",
    )

    attribute_name = "reason"
    with pytest.raises(FrozenInstanceError):
        setattr(conflict, attribute_name, "changed")
    assert report.item_statuses == (item,)
    assert finding.suspected_mods == (ref,)


def test_safe_extract_zip_accepts_normal_directory_entries(tmp_path: Path) -> None:
    """合法目录尾斜杠与嵌套文件均写入指定暂存目录。"""
    archive = tmp_path / "normal.zip"
    destination = tmp_path / "staging"
    directory_info = zipfile.ZipInfo("resource/")
    directory_info.create_system = 3
    directory_info.external_attr = (stat.S_IFDIR | 0o755) << 16
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(directory_info, b"")
        package.writestr("resource/set/test.set", b"{fixture value}\r\n")
        package.writestr("resource/本地化/文本.po", 'msgid "测试"'.encode())

    progress: list[tuple[int, int]] = []
    extracted = safe_extract_zip(
        archive,
        destination,
        progress=lambda current, total: progress.append((current, total)),
    )

    assert extracted == (
        destination / "resource",
        destination / "resource" / "set" / "test.set",
        destination / "resource" / "本地化" / "文本.po",
    )
    assert (destination / "resource" / "set" / "test.set").read_bytes() == (b"{fixture value}\r\n")
    assert (destination / "resource" / "本地化" / "文本.po").is_file()
    assert progress[-1][0] == progress[-1][1]


def test_safe_extract_zip_rejects_zip_slip(tmp_path: Path) -> None:
    """父目录跳转成员不得写出暂存目录。"""
    archive = tmp_path / "slip.zip"
    destination = tmp_path / "staging"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("../escape.set", b"escape")

    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(archive, destination)

    assert not (tmp_path / "escape.set").exists()
    assert not destination.exists()


def test_safe_extract_zip_rejects_unix_symlink(tmp_path: Path) -> None:
    """POSIX external_attr 标记的符号链接即使内容普通也必须拒绝。"""
    archive = tmp_path / "symlink.zip"
    info = zipfile.ZipInfo("resource/link")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(info, b"outside-target")

    with pytest.raises(ArchiveSecurityError, match="符号链接"):
        safe_extract_zip(archive, tmp_path / "staging")


def test_safe_extract_zip_enforces_declared_size_limit(tmp_path: Path) -> None:
    """声明大小超上限时在写任何成员前终止。"""
    archive = tmp_path / "bomb.zip"
    destination = tmp_path / "staging"
    destination.mkdir()
    marker = destination / "existing.txt"
    marker.write_bytes(b"keep")
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("resource/big.bin", b"x" * 128)

    with pytest.raises(ArchiveSecurityError, match="总大小"):
        safe_extract_zip(archive, destination, max_total_bytes=32)

    assert marker.read_bytes() == b"keep"
    assert tuple(destination.iterdir()) == (marker,)


def test_safe_extract_zip_rejects_casefold_duplicate_members(tmp_path: Path) -> None:
    """大小写折叠后相同的成员在 Windows 上视为重名。"""
    archive = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("resource/Test.set", b"first")
        package.writestr("resource/test.set", b"second")

    with pytest.raises(ArchiveSecurityError, match="重名"):
        safe_extract_zip(archive, tmp_path / "staging")


def test_safe_extract_zip_never_overwrites_existing_files(tmp_path: Path) -> None:
    """预检发现目标冲突时既有文件保持原样且不写入其他成员。"""
    archive = tmp_path / "conflict.zip"
    destination = tmp_path / "staging"
    existing = destination / "resource" / "existing.set"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"original")
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("resource/existing.set", b"replacement")
        package.writestr("resource/new.set", b"new")

    with pytest.raises(ArchiveSecurityError, match="拒绝覆盖"):
        safe_extract_zip(archive, destination)

    assert existing.read_bytes() == b"original"
    assert not (destination / "resource" / "new.set").exists()


def test_safe_extract_zip_rejects_file_and_child_path_conflict(tmp_path: Path) -> None:
    """文件出现在其自身子路径之后时仍须识别结构冲突。"""
    archive = tmp_path / "prefix-conflict.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("resource/conflict/child.set", b"child")
        package.writestr("resource/conflict", b"parent")

    with pytest.raises(ArchiveSecurityError, match="文件与子路径冲突"):
        safe_extract_zip(archive, tmp_path / "staging")


def test_safe_extract_zip_revalidates_junction_before_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任意成员父路径在进度回调期间变成 junction 时，提交前必须拒绝。"""
    archive = tmp_path / "junction-race.zip"
    destination = tmp_path / "staging"
    watched_parent = destination / "content" / "custom"
    changed = False
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("content/custom/arbitrary-name.bin", b"payload")

    monkeypatch.setattr(
        Path,
        "is_junction",
        lambda path: changed and path == watched_parent,
        raising=False,
    )

    def progress(current: int, total: int) -> None:
        nonlocal changed
        if total > 0 and current == total:
            changed = True

    with pytest.raises(ArchiveSecurityError, match="链接或 reparse point"):
        safe_extract_zip(archive, destination, progress=progress)

    assert not (destination / "content" / "custom" / "arbitrary-name.bin").exists()
