"""主 Agent 独立测量真实原版 VFS，所有索引写入临时目录。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

from goh_mm.services.vfs_index_service import VfsIndexService


def test_real_vanilla_index_completeness_cache_and_performance(
    real_environment: dict[str, Any], tmp_path: Path
) -> None:
    """完整原版含本地化的全新索引须低于 3 秒，复用指纹缓存须低于 100 毫秒。"""
    game = Path(real_environment["game_root"])
    docs = Path(real_environment["docs_root"])
    database = tmp_path / "real-vfs.sqlite3"
    # 追踪器使此实测从 2.66s 增至 4.58s；独立进程保持真实运行条件与原门槛。
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COV_CORE_", "COVERAGE_"))
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            str(Path(__file__).resolve().parents[2] / "scripts/measure_real_vfs.py"),
            "--game-root",
            str(game),
            "--game-log",
            str(docs / "log/game.log"),
            "--workshop-root",
            real_environment["workshop_root"],
            "--database",
            str(database),
        ],
        env=environment,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        timeout=45,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert completed.returncode == 0, completed.stderr
    measured = json.loads(completed.stdout)
    assert measured["tracer_enabled"] is False
    initial = measured["initial"]
    second = measured["cached"]
    first_seconds = measured["first_seconds_including_initialization"]
    cached_seconds = measured["cached_seconds"]
    index = VfsIndexService(database)
    observations = {
        "resource_packages": real_environment["package_count"],
        "resource_raw_entries": real_environment["raw_entry_count"],
        "all_archive_count": initial["archive_count"],
        "all_raw_entries": initial["raw_entry_count"],
        "unique_entries": initial["entry_count"],
        "first_seconds_including_initialization": first_seconds,
        "cached_seconds": cached_seconds,
        "first_changed": initial["changed"],
        "second_changed": second["changed"],
    }
    print("真实 VFS 性能观察：" + json.dumps(observations, ensure_ascii=False))
    assert initial["archive_count"] == 47
    physical_archive_counts = {}
    for filename, count in real_environment["mount_order"]:
        path = Path(filename)
        if path.is_relative_to(game):
            relative = path.relative_to(game)
            if relative.parts[0].lower() in {"resource", "localizations"}:
                physical_archive_counts[relative.as_posix().lower()] = int(count)
    scatter_count = sum(
        path.is_file() and path.suffix.lower() != ".pak"
        for root in (game / "resource", game / "localizations")
        for path in root.rglob("*")
    )
    expected_raw_count = sum(physical_archive_counts.values()) + scatter_count
    assert initial["raw_entry_count"] == expected_raw_count
    assert initial["entry_count"] > 300_000
    assert initial["changed"]
    assert not second["changed"]
    assert second["fingerprint"] == initial["fingerprint"]
    assert first_seconds < 3.0, f"完整首次原版索引耗时 {first_seconds:.3f} 秒，尚未满足规范。"
    assert cached_seconds < 0.100, f"缓存命中耗时 {cached_seconds:.3f} 秒，尚未满足规范。"
    selected_path = "interface/pages/main/logo.png"
    entry = index.entries("vanilla", (selected_path,))[0]
    assert entry.container_relpath == "resource/_dlc7.pak"
    with zipfile.ZipFile(game / "resource/_dlc7.pak") as archive:
        expected = archive.read(selected_path)
    assert index.read_bytes("vanilla", selected_path) == expected
