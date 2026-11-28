"""运行规范要求的完整阶段门禁，并保存各命令的实际输出和退出码。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


def source_hashes(root: Path) -> dict[str, str]:
    """绑定门禁结果与实际源码，防止运行期间的修改使结果失效。"""
    paths = [root / "pyproject.toml", root / "uv.lock"]
    for directory in ("src", "tests", "scripts", "assets", "packaging"):
        base = root / directory
        if base.is_dir():
            paths.extend(
                path
                for path in base.rglob("*")
                if path.is_file() and "__pycache__" not in path.parts
            )
    hashes = {}
    for path in sorted(paths):
        if path.is_file():
            with path.open("rb") as stream:
                hashes[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
    return hashes


def main() -> int:
    """所有失败均保留，不以最终一个命令的退出码覆盖先前失败。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=("1", "2", "3", "4"))
    parser.add_argument("--coverage", action="store_true")
    arguments = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    # 调用者通过 uv run 启动本脚本，子命令复用其已同步解释器，避免嵌套 uv 缓存锁。
    python = [sys.executable, "-I", "-X", "utf8", "-m"]
    recorded_at = datetime.now().astimezone()
    destination = (
        root
        / "docs"
        / "evidence"
        / f"phase{arguments.phase}-gates-{recorded_at.strftime('%Y%m%d_%H%M%S_%f')}"
    )
    destination.mkdir(parents=True)
    commands = [
        ("format", [*python, "ruff", "format", "--check", "."]),
        ("lint", [*python, "ruff", "check", "."]),
        ("types", [*python, "ty", "check", "src/"]),
        ("tests", [*python, "pytest", "-ra"]),
    ]
    if arguments.coverage:
        commands[-1][1].extend(
            [
                "--cov=goh_mm.core",
                "--cov=goh_mm.services",
                "--cov=goh_mm.application",
                "--cov=goh_mm.cli",
                "--cov=goh_mm.i18n",
                "--cov-report=term-missing",
                f"--cov-report=json:{destination / 'coverage.json'}",
                "--cov-fail-under=85",
            ]
        )
    environment = dict(os.environ, PYTHONUTF8="1", QT_QPA_PLATFORM="offscreen")
    results = []
    before = source_hashes(root)
    for name, command in commands:
        print(f"正在执行：{' '.join(command)}", flush=True)
        started = time.monotonic()
        with (
            (destination / f"{name}.log").open("w", encoding="utf-8") as log,
            subprocess.Popen(
                command,
                cwd=root,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            ) as process,
        ):
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                log.write(line)
                log.flush()
            exit_code = process.wait()
        results.append(
            {
                "name": name,
                "command": command,
                "exit_code": exit_code,
                "duration_seconds": time.monotonic() - started,
                "log": str(destination / f"{name}.log"),
            }
        )
    after = source_hashes(root)
    changed = [
        name for name in sorted(set(before) | set(after)) if before.get(name) != after.get(name)
    ]
    summary = {
        "phase": arguments.phase,
        "recorded_at": recorded_at.isoformat(),
        "all_passed": not changed and all(item["exit_code"] == 0 for item in results),
        "source_hashes": after,
        "changed_during_verification": changed,
        "checks": results,
    }
    (destination / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"门禁证据：{destination}", flush=True)
    print(f"全部通过：{summary['all_passed']}", flush=True)
    return 0 if summary["all_passed"] else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
