"""顺序运行真实 Windows Qt 的尺寸、主题、语言与四档 DPI 渲染验收。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    """每个子进程使用独立应用数据；既不点击共享窗口，也不启动游戏。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--pending-updates", action="store_true", help="检查工坊待更新与紧凑列表的矩阵"
    )
    arguments = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    destination = arguments.output.resolve()
    destination.mkdir(parents=True, exist_ok=False)
    cases = [
        ("minimum-100", "1", ["--width", "1180", "--height", "740"]),
        ("default-100", "1", ["--width", "1380", "--height", "860"]),
        (
            "minimum-125",
            "1.25",
            ["--width", "1180", "--height", "740", "--language", "en_US", "--theme", "clean_light"],
        ),
        (
            "minimum-150",
            "1.5",
            [
                "--width",
                "1180",
                "--height",
                "740",
                "--language",
                "zh_CN",
                "--theme",
                "tactical_dark",
            ],
        ),
        ("minimum-200", "2", ["--width", "1180", "--height", "740"]),
        ("dialogs-100", "1", ["--dialogs"]),
        ("dialog-tabs-100", "1", ["--dialogs", "--details"]),
        ("page-tabs-100", "1", ["--width", "1180", "--height", "740", "--details"]),
    ]
    if arguments.pending_updates:
        normal = ["--width", "1180", "--height", "740", "--page", "mods", "--pending-update"]
        cases = [
            (f"pending-{label}", scale, normal.copy())
            for label, scale in (("100", "1"), ("125", "1.25"), ("150", "1.5"), ("200", "2"))
        ] + [
            (f"compact-{label}", scale, [*normal, "--compact-mods"])
            for label, scale in (("100", "1"), ("200", "2"))
        ]
    results = []
    for name, scale, extra in cases:
        command = [
            sys.executable,
            "-I",
            "-X",
            "utf8",
            str(root / "scripts/render_workbench_review.py"),
            "--native",
            "--output",
            str(destination / name),
            *extra,
        ]
        environment = dict(os.environ, QT_QPA_PLATFORM="windows", QT_SCALE_FACTOR=scale)
        started = time.monotonic()
        print(f"开始原生矩阵：{name}，缩放 {scale}", flush=True)
        with (destination / f"{name}.log").open("w", encoding="utf-8") as log:
            try:
                completed = subprocess.run(
                    command,
                    cwd=root,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=150,
                    check=False,
                )
                exit_code = completed.returncode
            except subprocess.TimeoutExpired:
                exit_code = 124
        manifest_file = destination / name / "manifest.json"
        manifest = (
            json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else {}
        )
        captures = manifest.get("captures", [])
        expected_count = (
            4
            if arguments.pending_updates
            else (6 if "--dialogs" in extra else 5) * (1 if "--language" in extra else 4)
        )
        bad_controls = [
            capture["file"]
            for capture in captures
            if capture.get("control_hint_deficits")
            or capture.get("controls_outside_window")
            or capture.get("visible_raw_translation_keys")
        ]
        wrong_scale = [
            capture["file"]
            for capture in captures
            if abs(capture["device_pixel_ratio"] - float(scale)) > 0.01
        ]
        good = (
            exit_code == 0
            and len(captures) == expected_count
            and not manifest.get("errors")
            and not manifest.get("changed_during_render")
            and not bad_controls
            and not wrong_scale
        )
        result = {
            "name": name,
            "scale_factor": scale,
            "exit_code": exit_code,
            "duration_seconds": time.monotonic() - started,
            "captures": len(captures),
            "expected_captures": expected_count,
            "errors": manifest.get("errors", []),
            "changed_during_render": manifest.get("changed_during_render", []),
            "bad_controls": bad_controls,
            "wrong_scale": wrong_scale,
            "automated_checks_passed": good,
        }
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    report = {
        "all_automated_checks_passed": all(result["automated_checks_passed"] for result in results),
        "visual_review_required": True,
        "cases": results,
    }
    (destination / "summary.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0 if report["all_automated_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
