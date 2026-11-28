"""主 Agent 独立检验索引升级失败时保留旧库结构与完整数据。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import goh_mm.services.vfs_index_service as vfs_module
from goh_mm.core.exceptions import VfsIndexError
from goh_mm.services.vfs_index_service import VfsIndexService


def test_failed_partial_index_upgrade_preserves_existing_index_and_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完整替代索引创建失败时，旧 partial 索引及两个源的行必须同时保留。"""
    database = tmp_path / "legacy.sqlite3"
    service = VfsIndexService(database)
    for name, vanilla in (("vanilla", True), ("local:review", False)):
        root = tmp_path / name.replace(":", "_")
        text = root / "resource/set/review.set"
        text.parent.mkdir(parents=True)
        text.write_text(f"{{value {name}}}", encoding="utf-8")
        service.index_source(name, root, vanilla=vanilla)

    legacy_sql = (
        "CREATE INDEX idx_vfs_entries_source ON vfs_entries(source_key) "
        "WHERE source_key <> 'vanilla'"
    )
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("DROP INDEX idx_vfs_entries_source")
        connection.execute(legacy_sql)
        connection.commit()
        previous_rows = connection.execute(
            "SELECT * FROM vfs_entries ORDER BY source_key, vfs_path"
        ).fetchall()
        previous_sources = connection.execute(
            "SELECT * FROM index_sources ORDER BY source_key"
        ).fetchall()

    # 模拟 SQLite 无法创建新索引；只向公开构造入口注入真实 SQL 错误。
    monkeypatch.setattr(vfs_module, "_SOURCE_INDEX_SQL", "CREATE INDEX invalid SQL")
    with pytest.raises(VfsIndexError, match="syntax error"):
        VfsIndexService(database)

    with closing(sqlite3.connect(database)) as connection:
        remaining = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'idx_vfs_entries_source'"
        ).fetchone()
        assert remaining is not None, "失败升级不得留下已删除旧索引的半迁移状态。"
        assert remaining[0] == legacy_sql
        assert (
            connection.execute("SELECT * FROM vfs_entries ORDER BY source_key, vfs_path").fetchall()
            == previous_rows
        )
        assert (
            connection.execute("SELECT * FROM index_sources ORDER BY source_key").fetchall()
            == previous_sources
        )
