"""独立压力检查：唯一锚点之间反复出现的大量重复块。"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from goh_mm.core.models import ModRef, ModSource
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.vfs_index_service import VfsIndexService

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def worker(root: Path) -> None:
    index = VfsIndexService(root / "vfs.sqlite3")
    for name, letters in (("winner", ("a", "b")), ("loser", ("b", "a")), ("vanilla", ("c", "b"))):
        chunks = ["{review\n"]
        for number in range(220):
            chunks.append(f'{{anchor "{number}"}}\n')
            chunks.extend(f"{{item {letters[0]}}}\n" for _ in range(240))
            chunks.extend(f"{{item {letters[1]}}}\n" for _ in range(240))
            chunks.append(f'{{changed "{name}_{number}"}}\n')
        chunks.append("}\n")
        data = "".join(chunks).encode("utf-8")
        target = root / name / "resource/set/segments.set"
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        index.index_source(
            "vanilla" if name == "vanilla" else f"local::{name}",
            root / name,
            vanilla=name == "vanilla",
        )
    refs = [ModRef(ModSource.LOCAL, name) for name in ("loser", "winner")]
    service = ConflictService(index)
    conflict = service.analyze(refs)[0]
    print(json.dumps({"stage": "before_read_diff", "bytes": len(data)}), flush=True)
    started = time.perf_counter()
    result = service.read_diff(conflict)
    comparisons = (result.winner_vs_loser, result.winner_vs_vanilla, result.loser_vs_vanilla)
    # 验收不只计时：两侧都必须连续、无遗漏地重建，保守整块应明确标识。
    for hunks, left, right in (
        (comparisons[0], result.winner.text, result.loser.text),
        (comparisons[1], result.winner.text, result.vanilla.text),
        (comparisons[2], result.loser.text, result.vanilla.text),
    ):
        assert "".join(line for hunk in hunks for line in hunk.left_lines) == left
        assert "".join(line for hunk in hunks for line in hunk.right_lines) == right
        for hunk in hunks:
            if hunk.tag == "equal":
                assert hunk.left_lines == hunk.right_lines
    print(
        json.dumps(
            {
                "stage": "completed",
                "read_diff_seconds": time.perf_counter() - started,
                "hunks": len(result.winner_vs_loser),
                "coarse_counts": [sum(hunk.coarse for hunk in hunks) for hunks in comparisons],
                "lossless": True,
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--report", type=Path)
        arguments = parser.parse_args()
        sandbox = PROJECT_ROOT / ".tmp"
        sandbox.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=sandbox) as directory:
            started = time.perf_counter()
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-X",
                    "utf8",
                    str(Path(__file__).resolve()),
                    "--worker",
                    directory,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                output, error = process.communicate(timeout=5)
                timed_out = False
            except subprocess.TimeoutExpired:
                process.kill()
                output, error = process.communicate(timeout=2)
                timed_out = True
            report = {
                "timed_out": timed_out,
                "wall_seconds": time.perf_counter() - started,
                "stdout": output.decode(),
                "stderr": error.decode(),
                "exit_code": process.returncode,
                "source_hashes": {
                    name: hashlib.sha256((PROJECT_ROOT / name).read_bytes()).hexdigest()
                    for name in (
                        "src/goh_mm/services/conflict_service.py",
                        "src/goh_mm/core/models.py",
                        "scripts/review_segmented_diff.py",
                    )
                },
            }
            if arguments.report:
                arguments.report.write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            print(json.dumps(report, ensure_ascii=False, indent=2))
            raise SystemExit(1 if timed_out or process.returncode else 0)
