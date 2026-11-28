"""只读记录受保护目录的完整 SHA-256，供开发前后独立核验。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import time
from datetime import datetime
from pathlib import Path


def _hash_file(path: Path) -> str:
    """流式读取文件，避免把大型游戏资源包载入内存。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def capture(roots: dict[str, Path]) -> dict:
    """记录每个文件的真实内容与目录成员，不跟随目录联接或符号链接。"""
    result: dict = {"captured_at": datetime.now().astimezone().isoformat(), "roots": {}}
    started = time.monotonic()
    for label, root in roots.items():
        root = root.resolve(strict=True)
        entries = {}
        byte_count = 0
        for parent, dirs, files in os.walk(root, followlinks=False):
            parent_path = Path(parent)
            for name in sorted(dirs + files):
                path = parent_path / name
                relative = path.relative_to(root).as_posix()
                before = path.lstat()
                reparse = bool(getattr(before, "st_file_attributes", 0) & 0x400)
                if path.is_symlink() or reparse:
                    entries[relative] = {"kind": "link", "target": os.readlink(path)}
                    if name in dirs:
                        dirs.remove(name)
                elif stat.S_ISDIR(before.st_mode):
                    entries[relative] = {"kind": "directory"}
                else:
                    digest = _hash_file(path)
                    after = path.stat()
                    if (before.st_size, before.st_mtime_ns) != (
                        after.st_size,
                        after.st_mtime_ns,
                    ):
                        raise RuntimeError(f"生成基线时文件发生变化，请重试：{path}")
                    entries[relative] = {
                        "kind": "file",
                        "size": after.st_size,
                        "sha256": digest,
                        "mtime_ns": after.st_mtime_ns,
                    }
                    byte_count += after.st_size
            if len(entries) and len(entries) % 5000 == 0:
                print(f"{label}: 已读取 {len(entries)} 个成员", flush=True)
        result["roots"][label] = {"path": str(root), "entries": entries}
        print(
            f"{label}: {len(entries)} 个成员，{byte_count:,} 字节，"
            f"累计耗时 {time.monotonic() - started:.1f} 秒",
            flush=True,
        )
    result["duration_seconds"] = time.monotonic() - started
    return result


def compare(baseline: dict, current: dict) -> list[str]:
    """逐成员比较内容；时间戳独立记录，内容一致无需归为字节改动。"""
    changes = []
    for label in sorted(set(baseline["roots"]) | set(current["roots"])):
        previous = baseline["roots"].get(label, {}).get("entries", {})
        latest = current["roots"].get(label, {}).get("entries", {})
        for name in sorted(set(previous) | set(latest)):
            left = {k: v for k, v in previous.get(name, {}).items() if k != "mtime_ns"}
            right = {k: v for k, v in latest.get(name, {}).items() if k != "mtime_ns"}
            if left != right:
                changes.append(f"{label}/{name}")
    return changes


def main() -> int:
    """只向显式指定的项目证据文件写结果，受保护目录仅以 rb 方式读取。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", nargs=2, action="append", metavar=("名称", "路径"))
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    baseline = (
        json.loads(arguments.baseline.read_text(encoding="utf-8")) if arguments.baseline else None
    )
    roots = (
        {key: Path(value["path"]) for key, value in baseline["roots"].items()}
        if baseline
        else {name: Path(path) for name, path in arguments.root or []}
    )
    if not roots:
        parser.error("必须提供至少一个 --root，或指定 --baseline")
    output_path = arguments.output.resolve()
    for root in roots.values():
        if output_path.is_relative_to(root.resolve()):
            parser.error("证据输出禁止位于受保护目录内")
    result = capture(roots)
    if baseline:
        result["changed_entries"] = compare(baseline, result)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if baseline:
        print(f"字节或成员变化：{len(result['changed_entries'])}", flush=True)
        for entry in result["changed_entries"][:50]:
            print(entry)
        return int(bool(result["changed_entries"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
