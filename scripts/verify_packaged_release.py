"""主 Agent 独立验证真实冻结 EXE；写入实验仅在自建 FakeGoH/便携副本。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import time
import zipfile
from dataclasses import replace
from pathlib import Path

from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import AppConfig, ConfigPaths, ModRef, ModSource, PresetRecord
from goh_mm.services.config_service import ConfigService


def _digest(path: Path) -> str:
    """对实际交付 EXE 建立内容绑定。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> int:
    """复制整个 onedir，不依赖本机 Python 去代替冻结入口。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--sandbox", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    evidence_path = root / "docs/evidence/real-environment.json"
    observed = (
        json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.is_file() else {}
    )
    protected = [
        Path(observed[key]).resolve()
        for key in ("game_root", "workshop_root", "docs_root")
        if key in observed
    ]
    sandbox, evidence, bundle = (
        args.sandbox.resolve(),
        args.evidence.resolve(),
        args.bundle.resolve(),
    )
    for output in (sandbox, evidence):
        if any(output == path or output.is_relative_to(path) for path in protected):
            parser.error("成品验证输出不得位于真实 GoH 数据中。")
    if not (bundle / "GOH_Mod_Workbench.exe").is_file():
        parser.error("必须提供含 GOH_Mod_Workbench.exe 的完整 onedir 目录。")
    if sandbox.exists() or evidence.exists():
        parser.error("隔离副本与证据目录必须使用全新路径。")
    sandbox.mkdir(parents=True)
    evidence.mkdir(parents=True)
    portable = sandbox / "portable"
    shutil.copytree(bundle, portable)
    executable = portable / "GOH_Mod_Workbench.exe"
    (portable / "portable.flag").write_bytes(b"")
    paths = AppPaths.discover(app_dir=portable, create=True)
    fake_game = sandbox / "FakeGoH"
    fake_docs = sandbox / "FakeDocs"
    fake_workshop = sandbox / "FakeWorkshop"
    profile = fake_docs / "profiles/offline"
    for directory in (
        fake_game / "binaries/x64",
        fake_game / "resource",
        fake_workshop,
        profile,
        fake_docs / "log",
    ):
        directory.mkdir(parents=True)
    # 仅为目录探测的不可执行哨兵；本脚本没有任何 launch 命令。
    (fake_game / "binaries/x64/call_to_arms.exe").write_bytes(b"QA-NOT-AN-EXECUTABLE")
    with zipfile.ZipFile(fake_game / "resource/gamelogic.pak", "w") as archive:
        archive.writestr("set/release_review.set", b"{value vanilla}\n")
    refs = tuple(ModRef(ModSource.LOCAL, name) for name in ("qa_base", "qa_addon"))
    for ref in refs:
        folder = fake_game / "mods" / ref.mod_id
        (folder / "resource/set").mkdir(parents=True)
        (folder / "mod.info").write_text(
            f'{{mod {{name "发行验收 {ref.mod_id}"}} {{minGameVersion "any"}}}}', encoding="utf-8"
        )
        (folder / "resource/set/release_review.set").write_text(
            f"{{value {ref.mod_id}}}\n", encoding="utf-8"
        )
    original = b'{options\r\n\t{video {antialiasing "8x"}}\r\n\t{mods "qa_base:0"}\r\n}\r\n'
    options = profile / "options.set"
    options.write_bytes(original)
    (profile / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')
    (fake_docs / "log/game.log").write_bytes(
        b"CALL TO ARMS - GATES OF HELL - v1.069.0 - standard x64\n"
        b"Error: define not found qa_release_symbol\n"
    )
    preset_name = "发行独立验收 中文预设"
    config = replace(
        AppConfig.default(),
        paths=ConfigPaths(
            game_path=fake_game,
            workshop_path=fake_workshop,
            docs_path=fake_docs,
            active_profile_id="offline",
        ),
        presets=(PresetRecord(preset_name, refs),),
        ui=replace(AppConfig.default().ui, onboarding_seen=True, developer_mode=True),
    )
    ConfigService(paths.config_file).save(config)
    commands: list[dict] = []
    report: dict = {
        "all_passed": False,
        "sandbox": str(sandbox),
        "executable": str(executable),
        "exe_sha256": _digest(executable),
        "commands": commands,
    }
    environment = dict(os.environ)
    for name in ("PYTHONUTF8", "PYTHONIOENCODING", "QT_QPA_PLATFORM", "QT_SCALE_FACTOR"):
        environment.pop(name, None)

    def cli(arguments: list[str], expected_code: int = 0) -> str:
        """原始字节保存，再严格解码 UTF-8；不以环境变量掩盖冻结输出问题。"""
        started = time.monotonic()
        completed = subprocess.run(
            [str(executable), "--cli", *arguments],
            cwd=portable,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=40,
            check=False,
        )
        number = len(commands) + 1
        (evidence / f"{number:02d}-stdout.bin").write_bytes(completed.stdout)
        (evidence / f"{number:02d}-stderr.bin").write_bytes(completed.stderr)
        item = {
            "arguments": arguments,
            "exit_code": completed.returncode,
            "duration_seconds": time.monotonic() - started,
            "stdout_bytes": len(completed.stdout),
            "stderr_bytes": len(completed.stderr),
        }
        commands.append(item)
        output = completed.stdout.decode("utf-8")
        error = completed.stderr.decode("utf-8")
        (evidence / f"{number:02d}-stdout.txt").write_text(output, encoding="utf-8")
        (evidence / f"{number:02d}-stderr.txt").write_text(error, encoding="utf-8")
        assert completed.returncode == expected_code, (arguments, completed.returncode, error)
        print(f"冻结 CLI {number}：{arguments}，exit={completed.returncode}", flush=True)
        return output

    try:
        assert "status" in cli(["--help"])
        first = json.loads(cli(["status", "--json"]))
        assert first["profile_id"] == "offline"
        assert first["saved_tokens"] == ["qa_base:0"]
        assert first["catalogue_count"] == 2
        assert not first["process"]["running"], "真实游戏正在运行，隔离写入验收也遵守进程锁。"
        assert preset_name in cli(["preset", "list"])
        cli(["preset", "apply", preset_name, "--profile", "offline"])
        active = json.loads(cli(["status", "--json"]))
        assert active["saved_tokens"] == ["qa_base:0", "qa_addon:0"]
        assert b'\t{video {antialiasing "8x"}}\r\n' in options.read_bytes()
        audit = json.loads(cli(["audit-conflicts", "--json"]))
        assert audit["summary"]["total"] == 1
        assert audit["conflicts"][0]["winner"]["mod_id"] == "qa_addon"
        diagnosis = json.loads(cli(["diagnose-log", "--json"]))
        assert diagnosis["findings"]
        snapshots = sorted(paths.snapshots_dir.rglob("options-*.set.json"))
        assert snapshots
        snapshot = json.loads(snapshots[0].read_text(encoding="utf-8"))
        snapshot_id = snapshot["snapshot_id"]
        assert snapshot_id in cli(["snapshots", "list", "--profile", "offline"])
        cli(["snapshots", "restore", snapshot_id, "--profile", "offline"])
        assert options.read_bytes() == original
        cli(["unknown-command"], expected_code=2)
        # 同一冻结入口还须验证无 portable.flag 时的隔离 APPDATA 读写位置。
        normal_appdata = sandbox / "normal-appdata"
        normal_config = normal_appdata / "GOHModWorkbench/config.json"
        normal_config.parent.mkdir(parents=True)
        ConfigService(normal_config).save(config)
        (portable / "portable.flag").unlink()
        environment["APPDATA"] = str(normal_appdata)
        try:
            normal_status = json.loads(cli(["status", "--json"]))
            assert normal_status["saved_tokens"] == ["qa_base:0"]
            assert normal_status["catalogue_count"] == 2
        finally:
            (portable / "portable.flag").write_bytes(b"")
        # 最后切为真实只读配置，交由主通过 Sky 观察成品 GUI；此处绝不启动窗口或游戏。
        real_config = replace(
            AppConfig.default(),
            paths=ConfigPaths(
                game_path=protected[0] if len(protected) == 3 else fake_game,
                workshop_path=protected[1] if len(protected) == 3 else fake_workshop,
                docs_path=protected[2] if len(protected) == 3 else fake_docs,
                active_profile_id="1000000001" if len(protected) == 3 else "offline",
            ),
            ui=replace(
                AppConfig.default().ui,
                onboarding_seen=True,
                developer_mode=True,
                language="zh_CN",
                theme="tactical_dark",
                window_geometry=(30, 30, 1380, 860),
            ),
        )
        ConfigService(paths.config_file).save(real_config)
        report.update(
            all_passed=True,
            isolated_apply_restore_exact_bytes=True,
            ready_for_native_gui=True,
            isolated_default_appdata_verified=True,
            original_bundle_sha256=_digest(bundle / "GOH_Mod_Workbench.exe"),
        )
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        print(report["error"], flush=True)
    finally:
        (evidence / "summary.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
