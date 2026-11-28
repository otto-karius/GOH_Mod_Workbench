"""在无覆盖率追踪的独立进程中测量完整原版首建和缓存性能。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (
    _REPO_ROOT / "src",
    _REPO_ROOT / ".venv" / "Lib" / "site-packages",
):
    _candidate_str = str(_candidate)
    if _candidate.exists() and _candidate_str not in sys.path:
        sys.path.insert(0, _candidate_str)

from goh_mm.services.vfs_index_service import VfsIndexService  # noqa: E402


def main() -> int:
    """只在显式指定的隔离数据库写索引，游戏与用户文档始终只读。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game-root", required=True, type=Path)
    parser.add_argument("--game-log", required=True, type=Path)
    parser.add_argument("--workshop-root", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    arguments = parser.parse_args()
    game = arguments.game_root.resolve()
    game_log = arguments.game_log.resolve()
    database = arguments.database.resolve()
    for protected in (game, game_log.parent.parent, arguments.workshop_root.resolve()):
        if database == protected or database.is_relative_to(protected):
            parser.error("性能测试数据库必须放在游戏、Workshop 和 GoH 文档以外的隔离目录。")
    if database.exists():
        parser.error("首次索引测试必须使用尚不存在的新数据库，不能把缓存冒充首建。")
    if sys.gettrace() is not None or "coverage" in sys.modules:
        parser.error("性能测量进程不能启用代码追踪器；覆盖率需在其它功能用例中测量。")
    started = time.perf_counter()
    index = VfsIndexService(database)
    initial = index.index_vanilla(game, game_log_path=game_log)
    first_seconds = time.perf_counter() - started
    started = time.perf_counter()
    cached = index.index_vanilla(game, game_log_path=game_log)
    cached_seconds = time.perf_counter() - started
    print(
        json.dumps(
            {
                "first_seconds_including_initialization": first_seconds,
                "cached_seconds": cached_seconds,
                "initial": asdict(initial),
                "cached": asdict(cached),
                "tracer_enabled": False,
            },
            ensure_ascii=False,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
