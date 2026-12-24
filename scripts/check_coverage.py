"""Check non-UI line and branch coverage separately."""

import json
import sys
from pathlib import Path


def check(files: dict, module: str, line: int, branch: int) -> None:
    rows = [
        v["summary"]
        for k, v in files.items()
        if "ui" not in Path(k).parts and (module == "all" or Path(k).stem == module)
    ]
    if not rows:
        raise SystemExit(f"No coverage for {module}")
    for key, total, threshold in [
        ("covered_lines", "num_statements", line),
        ("covered_branches", "num_branches", branch),
    ]:
        numerator = sum(r[key] for r in rows)
        denominator = sum(r[total] for r in rows)
        print(module, key, numerator, denominator)
        if numerator * 100 < denominator * threshold:
            raise SystemExit(f"{module} below {threshold}%")


if __name__ == "__main__":
    files = json.loads(Path(sys.argv[1]).read_bytes())["files"]
    check(files, "all", 85, 80)
    for module in (
        "fs_utils",
        "process_guard",
        "options_service",
        "mod_import_service",
        "archive_support",
        "mount_log",
        "developer_service",
        "project_pack",
    ):
        check(files, module, 95, 90)
