"""以独立于应用实现的标准库只读观察器记录本机验收样本。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import zipfile
from pathlib import Path


def decode_lines(data: bytes) -> str:
    """按行处理引擎混合编码，不把单次全文解码作为观察依据。"""
    lines = []
    for line in data.splitlines(keepends=True):
        for encoding in ("utf-8", "gb18030"):
            try:
                lines.append(line.decode(encoding))
                break
            except UnicodeDecodeError:
                continue
        else:
            lines.append(line.decode("utf-8", errors="replace"))
    return "".join(lines)


def inspect(game: Path, docs: Path, workshop: Path) -> dict:
    """保存真实来源、原始包条目数和存档状态摘录，绝不提取或修改源文件。"""
    started = time.perf_counter()
    packages = []
    for path in sorted((game / "resource").rglob("*.pak")):
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            packages.append(
                {
                    "path": path.relative_to(game).as_posix(),
                    "size": path.stat().st_size,
                    "raw_entries": len(members),
                    "file_entries": sum(not item.is_dir() for item in members),
                }
            )
    result = {
        "game_root": str(game),
        "workshop_root": str(workshop),
        "docs_root": str(docs),
        "resource_packages": packages,
        "package_count": len(packages),
        "raw_entry_count": sum(item["raw_entries"] for item in packages),
        "file_entry_count": sum(item["file_entries"] for item in packages),
        "central_directory_seconds": time.perf_counter() - started,
        "profiles": [],
        "saves": [],
    }
    for profile in sorted((docs / "profiles").iterdir()):
        options = profile / "options.set"
        if not options.is_file():
            continue
        data = options.read_bytes()
        result["profiles"].append(
            {
                "id": profile.name,
                "options_sha256": hashlib.sha256(data).hexdigest(),
                "options_bytes": len(data),
                "crlf_count": data.count(b"\r\n"),
                "bare_lf_count": data.count(b"\n") - data.count(b"\r\n"),
                "has_mods_block": b"{mods" in data,
                "tokens": re.findall(rb'"((?:mod_\d+|super_menu)(?::\d+)?)"', data),
            }
        )
        for kind in ("campaign", "save"):
            for save in sorted((profile / kind).glob("*.sav")):
                with zipfile.ZipFile(save) as archive:
                    status = decode_lines(archive.read("status"))
                result["saves"].append(
                    {
                        "profile_id": profile.name,
                        "kind": kind,
                        "path": str(save),
                        "status_excerpt": status[:16000],
                        "status_sha256": hashlib.sha256(status.encode("utf-8")).hexdigest(),
                    }
                )
    log_path = docs / "log" / "game.log"
    if log_path.is_file():
        log_text = decode_lines(log_path.read_bytes())
        result["mount_order"] = re.findall(r"Mount package (.+?) with (\d+) entries", log_text)
        result["game_version_lines"] = [
            line for line in log_text.splitlines() if "GATES OF HELL - v" in line
        ]
    result["recent_crashes"] = []
    crashes = sorted(
        (docs / "log" / "minidumps").glob("*.crash.mdmp.log"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )[:5]
    for path in crashes:
        lines = decode_lines(path.read_bytes()).splitlines()
        matches = [
            {"line": index, "text": text}
            for index, text in enumerate(lines, 1)
            if any(
                pattern in text
                for pattern in (
                    "EXCEPTION_ACCESS_VIOLATION",
                    "load_dynamic_campaign",
                    "btn_army_prev",
                    "Integer expected",
                    "pattern not found",
                )
            )
        ]
        result["recent_crashes"].append({"path": str(path), "matches": matches})
    return result


def main() -> None:
    """仅将观察结果写入明确指定的项目证据目录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", required=True, type=Path)
    parser.add_argument("--docs", required=True, type=Path)
    parser.add_argument("--workshop", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = inspect(args.game, args.docs, args.workshop)
    for profile in result["profiles"]:
        profile["tokens"] = [token.decode("ascii") for token in profile["tokens"]]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "package_count",
                    "raw_entry_count",
                    "file_entry_count",
                    "central_directory_seconds",
                    "profiles",
                )
            },
            ensure_ascii=False,
        )
    )
    print(f"存档样本 {len(result['saves'])}，崩溃样本 {len(result['recent_crashes'])}")


if __name__ == "__main__":
    main()
