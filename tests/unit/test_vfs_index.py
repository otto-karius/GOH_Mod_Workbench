"""VFS 索引展平、增量缓存、事务保护与只读读取测试。"""

from __future__ import annotations

import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from goh_mm.core.exceptions import (
    VfsCancelledError,
    VfsContentError,
    VfsIndexError,
    VfsProtectedDestinationError,
)
from goh_mm.core.models import ModRecord, ModRef, ModSource, VersionCompat
from goh_mm.services.vfs_index_service import VfsIndexService


def _record(folder: Path) -> ModRecord:
    return ModRecord(
        ref=ModRef(ModSource.LOCAL, "fixture_mod"),
        folder_path=folder,
        display_name="Fixture Mod",
        raw_name="Fixture Mod",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )


def _write_zip(path: Path, members: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)


@pytest.fixture
def mod_fixture(tmp_path: Path) -> Path:
    """构造散文件、子目录归档、本地化和数字补丁混合 Mod。"""
    root = tmp_path / "fixture_mod"
    (root / "resource" / "set").mkdir(parents=True)
    (root / "resource" / "set" / "value.set").write_text("base", encoding="utf-8")
    (root / "resource" / "set" / "scatter_only.set").write_text(
        "scatter",
        encoding="utf-8",
    )
    (root / "localizations" / "ch").mkdir(parents=True)
    (root / "localizations" / "ch" / "text.po").write_text('msgid "Base"', encoding="utf-8")
    _write_zip(
        root / "resource" / "map.pak",
        {"map/fixture.mi": b"map"},
    )
    _write_zip(
        root / "resource" / "entity" / "objects.pak",
        {"fixture.ent": b"entity"},
    )
    _write_zip(
        root / "localizations" / "ch.pak",
        {"ch/text.po": b'msgid "Localized"'},
    )
    _write_zip(
        root / "1.pat",
        {
            ".patch": b"description",
            "resource/set/value.set": b"patch-1",
            "resource/set/added.set": b"added-1",
        },
    )
    _write_zip(
        root / "2.pat",
        {
            "resource/set/value.set": b"patch-2",
        },
    )
    return root


def test_index_mod_flattens_archives_patches_localizations_and_stats(
    tmp_path: Path,
    mod_fixture: Path,
) -> None:
    """索引按规范展平路径、补丁升序覆盖，并区分三类计数。"""
    database = tmp_path / "vfs.sqlite3"
    service = VfsIndexService(database)
    progress: list[tuple[int, int]] = []

    result = service.index_mod(
        _record(mod_fixture),
        progress=lambda current, total: progress.append((current, total)),
    )

    assert result.changed
    assert not result.removed
    assert result.archive_count == 5
    assert result.raw_entry_count == 10
    assert result.entry_count == 6
    assert result.mount_order[-2:] == ("1.pat", "2.pat")
    assert progress[0] == (0, 8)
    assert progress[-1][0] == progress[-1][1]
    assert service.paths_for_source("local::fixture_mod") == frozenset(
        {
            "set/value.set",
            "map/fixture.mi",
            "entity/fixture.ent",
            "localizations/ch/text.po",
            "set/added.set",
            "set/scatter_only.set",
        }
    )
    assert service.read_bytes("local::fixture_mod", "SET/VALUE.SET") == b"patch-2"
    assert service.read_bytes("local::fixture_mod", "entity/fixture.ent") == b"entity"
    assert service.search("local::fixture_mod", "VALUE")[0].vfs_path == "set/value.set"
    assert service.search("local::fixture_mod", "set/", limit=1) == service.entries(
        "local::fixture_mod",
        ("set/added.set",),
    )
    assert service.source_summary("local::fixture_mod") == service.source_summary(
        "local::fixture_mod"
    )

    with closing(sqlite3.connect(database)) as connection:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        columns = {row[1] for row in connection.execute("PRAGMA table_info(index_sources)")}
    assert journal_mode.casefold() == "wal"
    assert {"archive_count", "raw_entry_count", "entry_count"}.issubset(columns)


def test_new_schema_has_complete_named_indexes_and_page_size(tmp_path: Path) -> None:
    """新库两个命名索引均非 partial，并使用优化后的页大小。"""
    database = tmp_path / "schema.sqlite3"
    VfsIndexService(database)
    with closing(sqlite3.connect(database)) as connection:
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        indexes = {row[1]: row[4] for row in connection.execute("PRAGMA index_list(vfs_entries)")}
        source_columns = connection.execute("PRAGMA index_info(idx_vfs_entries_source)").fetchall()
        path_columns = connection.execute("PRAGMA index_info(idx_vfs_entries_path)").fetchall()
        source_sql = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_vfs_entries_source'
            """
        ).fetchone()[0]
    assert page_size == 16384
    assert indexes["idx_vfs_entries_source"] == 0
    assert indexes["idx_vfs_entries_path"] == 0
    assert tuple(row[2] for row in source_columns) == ("source_key",)
    assert tuple(row[2] for row in path_columns) == ("vfs_path",)
    assert "WHERE" not in source_sql.upper()


def test_old_partial_source_index_is_migrated_without_data_loss(
    tmp_path: Path,
    mod_fixture: Path,
) -> None:
    """旧版 partial source 索引自动替换为全量索引，条目和读取结果保持不变。"""
    database = tmp_path / "legacy.sqlite3"
    service = VfsIndexService(database)
    record = _record(mod_fixture)
    service.index_mod(record)
    expected_paths = service.paths_for_source(str(record.ref))
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("DROP INDEX idx_vfs_entries_source")
        connection.execute(
            """
            CREATE INDEX idx_vfs_entries_source
            ON vfs_entries(source_key)
            WHERE source_key <> 'vanilla'
            """
        )
        connection.commit()

    migrated = VfsIndexService(database)

    with closing(sqlite3.connect(database)) as connection:
        partial = next(
            row[4]
            for row in connection.execute("PRAGMA index_list(vfs_entries)")
            if row[1] == "idx_vfs_entries_source"
        )
        source_sql = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'index' AND name = 'idx_vfs_entries_source'
            """
        ).fetchone()[0]
    assert partial == 0
    assert "WHERE" not in source_sql.upper()
    assert migrated.paths_for_source(str(record.ref)) == expected_paths
    assert migrated.read_bytes(str(record.ref), "set/value.set") == b"patch-2"


def test_incremental_cache_and_source_mutation_invalidation(
    tmp_path: Path,
    mod_fixture: Path,
) -> None:
    """重复扫描命中缓存，文件变更和删除会刷新或移除旧索引。"""
    service = VfsIndexService(tmp_path / "vfs.sqlite3")
    record = _record(mod_fixture)

    first = service.index_mod(record)
    second = service.index_mod(record)
    assert first.changed
    assert not second.changed

    target = mod_fixture / "resource" / "set" / "scatter_only.set"
    target.write_text("external-change", encoding="utf-8")
    changed = service.index_mod(record)
    assert changed.changed
    assert service.read_bytes(str(record.ref), "set/scatter_only.set") == b"external-change"

    target.unlink()
    after_delete = service.index_mod(record)
    assert after_delete.changed
    assert "set/scatter_only.set" not in service.paths_for_source(str(record.ref))

    removed = service.index_source(str(record.ref), mod_fixture / "missing")
    assert removed.changed
    assert removed.removed
    assert service.source_summary(str(record.ref)) is None


def test_cancel_and_bad_archive_preserve_previous_complete_index(
    tmp_path: Path,
    mod_fixture: Path,
) -> None:
    """取消或归档损坏时，已提交的旧源索引保持不变。"""
    service = VfsIndexService(tmp_path / "vfs.sqlite3")
    record = _record(mod_fixture)
    committed = service.index_mod(record)
    before_paths = service.paths_for_source(str(record.ref))

    with pytest.raises(VfsCancelledError):
        service.index_mod(record, cancel=lambda: True)
    assert service.source_summary(str(record.ref)).fingerprint == committed.fingerprint

    (mod_fixture / "resource" / "map.pak").write_bytes(b"not a zip")
    with pytest.raises(VfsIndexError):
        service.index_mod(record)
    assert service.source_summary(str(record.ref)).fingerprint == committed.fingerprint
    assert service.paths_for_source(str(record.ref)) == before_paths


def test_transaction_failure_rolls_back_full_indexes_and_other_sources(
    tmp_path: Path,
    mod_fixture: Path,
) -> None:
    """替换事务失败时旧 source、其他 source 和两个完整索引均保持不变。"""
    database = tmp_path / "vfs.sqlite3"
    service = VfsIndexService(database)
    record = _record(mod_fixture)
    committed = service.index_mod(record)
    before_paths = service.paths_for_source(str(record.ref))
    other_root = tmp_path / "other"
    _write_zip(other_root / "resource" / "other.pak", {"set/other.set": b"other"})
    service.index_source("local::other", other_root)
    other_paths = service.paths_for_source("local::other")
    bad_records = {
        "first": (
            str(record.ref),
            "set/duplicate.set",
            "resource/map.pak",
            "map/fixture.mi",
            1,
            1,
        ),
        "second": (
            str(record.ref),
            "set/duplicate.set",
            "resource/map.pak",
            "map/fixture.mi",
            1,
            2,
        ),
    }

    with pytest.raises(VfsIndexError, match="事务失败"):
        service._replace_source(
            source_key=str(record.ref),
            root=mod_fixture,
            fingerprint="replacement",
            archive_count=1,
            raw_entry_count=2,
            mount_order=("resource/map.pak",),
            vanilla=False,
            indexed_at=1,
            records=bad_records,
            cancel=None,
        )

    assert service.source_summary(str(record.ref)).fingerprint == committed.fingerprint
    assert service.paths_for_source(str(record.ref)) == before_paths
    assert service.paths_for_source("local::other") == other_paths
    with closing(sqlite3.connect(database)) as connection:
        partials = {row[1]: row[4] for row in connection.execute("PRAGMA index_list(vfs_entries)")}
    assert partials["idx_vfs_entries_source"] == 0
    assert partials["idx_vfs_entries_path"] == 0


def test_transaction_cancel_after_index_drop_rolls_back_old_index(
    tmp_path: Path,
    mod_fixture: Path,
) -> None:
    """事务内取消发生在索引删除后，也必须回滚旧数据和完整索引。"""
    database = tmp_path / "cancel.sqlite3"
    service = VfsIndexService(database)
    record = _record(mod_fixture)
    committed = service.index_mod(record)
    before_paths = service.paths_for_source(str(record.ref))
    checks = iter((False, True))

    with pytest.raises(VfsCancelledError):
        service._replace_source(
            source_key=str(record.ref),
            root=mod_fixture,
            fingerprint="cancelled",
            archive_count=0,
            raw_entry_count=0,
            mount_order=(),
            vanilla=False,
            indexed_at=1,
            records={},
            cancel=lambda: next(checks, True),
        )

    assert service.source_summary(str(record.ref)).fingerprint == committed.fingerprint
    assert service.paths_for_source(str(record.ref)) == before_paths
    with closing(sqlite3.connect(database)) as connection:
        partial = next(
            row[4]
            for row in connection.execute("PRAGMA index_list(vfs_entries)")
            if row[1] == "idx_vfs_entries_source"
        )
    assert partial == 0


def test_vanilla_uses_log_mount_order_and_keeps_dlc7_fallback_last(tmp_path: Path) -> None:
    """原版只扫 resource/localizations，并支持日志顺序与 _dlc7 后备最后。"""
    game_root = tmp_path / "game"
    _write_zip(
        game_root / "resource" / "a.pak",
        {"set/shared.set": b"a"},
    )
    _write_zip(
        game_root / "resource" / "b.pak",
        {"set/shared.set": b"b"},
    )
    _write_zip(
        game_root / "resource" / "_dlc7.pak",
        {"set/shared.set": b"dlc7"},
    )
    _write_zip(
        game_root / "localizations" / "ch.pak",
        {"ch/text.po": b"localized"},
    )
    (game_root / "mods" / "ignored").mkdir(parents=True)
    (game_root / "binaries").mkdir()
    game_log = tmp_path / "game.log"
    game_log.write_text(
        "Mount package "
        + (game_root / "resource" / "b.pak").as_posix()
        + " with 1 entries\r\n"
        + "Mount package "
        + (game_root / "resource" / "a.pak").as_posix()
        + " with 1 entries\r\n"
        + "Mount package "
        + (game_root / "resource" / "_dlc7.pak").as_posix()
        + " with 1 entries\r\n",
        encoding="utf-8",
    )
    service = VfsIndexService(tmp_path / "vfs.sqlite3")

    logged = service.index_vanilla(game_root, game_log_path=game_log)
    fallback = service.index_vanilla(game_root)

    assert logged.mount_order == (
        "resource/b.pak",
        "resource/a.pak",
        "resource/_dlc7.pak",
        "localizations/ch.pak",
    )
    assert fallback.mount_order[-1] == "resource/_dlc7.pak"
    assert service.read_bytes("vanilla", "set/shared.set") == b"dlc7"
    assert service.read_bytes("vanilla", "localizations/ch/text.po") == b"localized"
    assert "mods/ignored" not in service.paths_for_source("vanilla")


def test_read_export_limits_and_protected_roots(tmp_path: Path, mod_fixture: Path) -> None:
    """读取执行双重上限，导出不覆盖且拒绝写入任一索引源根。"""
    service = VfsIndexService(tmp_path / "vfs.sqlite3")
    record = _record(mod_fixture)
    service.index_mod(record)

    with pytest.raises(VfsContentError):
        service.read_bytes(str(record.ref), "set/value.set", max_bytes=2)

    export_dir = tmp_path / "export"
    exported = service.export_entry(str(record.ref), "set/value.set", export_dir)
    assert exported.read_bytes() == b"patch-2"
    with pytest.raises(VfsContentError):
        service.export_entry(str(record.ref), "set/value.set", exported)
    with pytest.raises(VfsProtectedDestinationError):
        service.export_entry(
            str(record.ref),
            "set/value.set",
            mod_fixture / "blocked.set",
        )


def test_unicode_paths_use_lower_without_casefold_collapse(tmp_path: Path) -> None:
    """路径规范只执行 lower，保留 Straße 与 strasse 为两个不同键。"""
    root = tmp_path / "unicode"
    _write_zip(
        root / "resource" / "unicode.pak",
        {
            "set/Straße.inc": b"sharp",
            "set/strasse.inc": b"double-s",
        },
    )
    service = VfsIndexService(tmp_path / "vfs.sqlite3")
    service.index_source("local::unicode", root)

    assert service.paths_for_source("local::unicode") == {
        "set/straße.inc",
        "set/strasse.inc",
    }
    assert service.read_bytes("local::unicode", "set/straße.inc") == b"sharp"


def test_non_ascii_legacy_zip_name_falls_back_to_cp437(tmp_path: Path) -> None:
    """ASCII 快速解析失败时回退 cp437，保留非 ASCII legacy 文件名语义。"""
    root = tmp_path / "legacy_encoding"
    archive_path = root / "resource" / "legacy.pak"
    archive_path.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive_path, "w") as archive:
        info = zipfile.ZipInfo("ab.txt")
        info.compress_type = zipfile.ZIP_STORED
        archive.writestr(info, b"legacy")
    raw = archive_path.read_bytes()
    archive_path.write_bytes(raw.replace(b"ab.txt", b"\x82\x82.txt"))

    with zipfile.ZipFile(archive_path) as archive:
        assert archive.namelist() == ["éé.txt"]
    service = VfsIndexService(tmp_path / "legacy.sqlite3")
    result = service.index_source("local::legacy", root)

    assert result.entry_count == 1
    assert service.paths_for_source("local::legacy") == frozenset({"éé.txt"})
    assert service.read_bytes("local::legacy", "éé.txt") == b"legacy"


def test_mount_log_keeps_separated_resource_and_localization_groups(
    tmp_path: Path,
) -> None:
    """非 Mount 统计行不得切断同一次启动内的资源与本地化挂载序列。"""
    game_root = tmp_path / "game"
    resource = game_root / "resource" / "a.pak"
    localization = game_root / "localizations" / "ch.pak"
    _write_zip(resource, {"set/a.set": b"a"})
    _write_zip(localization, {"ch/a.po": b"localized"})
    log = tmp_path / "game.log"
    log.write_text(
        f"Mount package {resource.as_posix()} with 1 entries\r\n"
        "STARTUP statistics: another system\r\n"
        f"Mount package {localization.as_posix()} with 1 entries\r\n",
        encoding="utf-8",
    )

    assert VfsIndexService.mount_order_from_log(log, game_root) == (
        "resource/a.pak",
        "localizations/ch.pak",
    )


def test_numeric_dlc_and_explicit_priority(tmp_path: Path) -> None:
    root = tmp_path / "game"
    for name in ["_dlc10.pak", "_DLC2.pak", "base.pak"]:
        _write_zip(root / "resource" / name, {"set/item": name.encode()})
    service = VfsIndexService(tmp_path / "dlc.db")
    result = service.index_vanilla(root)
    assert result.mount_order == ("resource/base.pak", "resource/_DLC2.pak", "resource/_dlc10.pak")
    assert service.read_bytes("vanilla", "set/item") == b"_dlc10.pak"
    service.index_vanilla(root, mount_order=result.mount_order[::-1])
    assert service.read_bytes("vanilla", "set/item") == b"base.pak"


def test_increment_preserves_indexes_and_active_reader(
    tmp_path: Path, mod_fixture: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "increment.db"
    service = VfsIndexService(db)
    root = tmp_path / "game"
    _write_zip(root / "resource" / "test.pak", {"set/value.set": b"base"})
    service.index_vanilla(root)
    queries = []
    connect = service._connect

    def trace():
        connection = connect()
        connection.set_trace_callback(queries.append)
        return connection

    monkeypatch.setattr(service, "_connect", trace)
    with closing(sqlite3.connect(db)) as reader:
        reader.execute("BEGIN")
        query = "SELECT sum(entry_count) FROM index_sources"
        assert reader.execute(query).fetchone() == (1,)
        assert service.index_mod(_record(mod_fixture)).changed
        (mod_fixture / "resource" / "extra.txt").write_bytes(b"new")
        assert service.index_mod(_record(mod_fixture)).changed
        assert reader.execute(query).fetchone() == (1,)
        reader.rollback()
        assert reader.execute(query).fetchone()[0] > 1
    assert any("INSERT INTO vfs_entries" in q for q in queries)
    assert not any("DROP INDEX" in q.upper() for q in queries)
    assert service.read_bytes("vanilla", "set/value.set") == b"base"


def test_pages_and_compatibility_reader(tmp_path: Path) -> None:
    root = tmp_path / "base"
    db = tmp_path / "test.db"
    service = VfsIndexService(db)
    pak = root / "resource" / "test.pak"
    names = {f"SET/{i:04}.set": str(i).encode() for i in range(2050)}
    _write_zip(pak, names)
    loose = root / "resource" / "set" / "0001.set"
    loose.parent.mkdir()
    loose.write_bytes(b"override")
    progress = []
    info = service.index_vanilla(root, progress=lambda i, n: progress.append((i, n)))
    assert info.entry_count == 2050
    assert progress[-1] == (2, 2)
    assert service.read_bytes("vanilla", "set/0001.set") == b"override"
    assert service.read_bytes("vanilla", "set/1024.set") == b"1024"
    rows = service.entries("vanilla")
    assert len(rows) == 2050
    assert service.search("vanilla", "SET/", offset=1023, limit=3) == rows[1023:1026]
    assert service.entries("vanilla", ["set/2049.set", "set/1023.set", "set/1023.set"]) == (
        rows[1023],
        rows[-1],
    )
    assert service.entries("vanilla", []) == ()
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM vfs_pages_v2").fetchone() == (3,)
    with zipfile.ZipFile(pak, "a") as z:
        z.comment = b"legacy"
    assert service.index_vanilla(root).changed
    assert service.entries("vanilla") == rows
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT count(*) FROM vfs_pages_v2").fetchone() == (0,)


def test_page_rollback_and_removal(tmp_path: Path) -> None:
    root = tmp_path / "vanilla"
    service = VfsIndexService(tmp_path / "index.db")
    pak = root / "resource" / "test.pak"
    _write_zip(pak, {"set/one": b"old"})
    previous = service.index_vanilla(root)
    _write_zip(pak, {"set/two": b"newer"})
    with closing(sqlite3.connect(service.db_path)) as c:
        c.execute(
            "CREATE TRIGGER fail_page BEFORE INSERT ON vfs_pages_v2 "
            "BEGIN SELECT RAISE(ABORT,'failure'); END"
        )
    with pytest.raises(VfsIndexError, match="failure"):
        service.index_vanilla(root)
    assert service.source_summary("vanilla").fingerprint == previous.fingerprint
    assert service.paths_for_source("vanilla") == {"set/one"}
    assert service.index_vanilla(tmp_path / "absent").removed
    assert not service.paths_for_source("vanilla")
