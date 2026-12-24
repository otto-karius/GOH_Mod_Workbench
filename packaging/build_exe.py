"""构建并自检 GOH Mod Workbench PyInstaller onedir 发行目录。"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from goh_mm.core.models import AppConfig, ConfigPaths
from goh_mm.core.windows_security import inspect_path_security
from goh_mm.services.config_service import ConfigService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
ASSETS_ROOT = PROJECT_ROOT / "assets"
SPEC_PATH = PROJECT_ROOT / "packaging" / "goh_mod_workbench.spec"
DIST_ROOT = PROJECT_ROOT / "dist"
APP_DIST = DIST_ROOT / "GOH_Mod_Workbench"
WORK_ROOT = PROJECT_ROOT / "build" / "pyinstaller"
BUILD_EVIDENCE_ROOT = PROJECT_ROOT / "build"
EXE_NAME = "GOH_Mod_Workbench.exe"
CLI_EXE_NAME = "GOH_Mod_Workbench_CLI.exe"
APP_NAME = "GOH_Mod_Workbench"
APP_VERSION = "2.0.3"
PORTABLE_BUNDLE_NAME = f"GOH_Mod_Workbench_v{APP_VERSION}_Portable"
_SKIP_PARTS = frozenset({"__pycache__", ".pytest_cache"})
_SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})
_FORBIDDEN_PRODUCT_NAMES = frozenset(
    {
        "call_to_arms.exe",
        "call_to_arms_ed.exe",
        "call_to_arms_server.exe",
        "call_to_arms_workshop.exe",
        "options.set",
        "config.json",
        "vfs_index.sqlite3",
    }
)
_FORBIDDEN_PRODUCT_SUFFIXES = frozenset(
    {".pak", ".sav", ".log", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm"}
)
_BRANDING_SOURCE_SHA256 = "637ad8c06b2137a66d770bf363567743f22084af2ce8925e082c1596f1b3b874"
_BRANDING_ICO_SIZES = (16, 24, 32, 48, 64, 128, 256)


class BuildError(RuntimeError):
    """构建或产物自检失败。"""


def _configure_console_streams() -> None:
    """让构建日志本身也稳定输出 UTF-8。"""
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except (AttributeError, OSError):
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            cast(Any, stream).reconfigure(
                encoding="utf-8",
                errors="backslashreplace",
                write_through=True,
            )
        except (AttributeError, OSError, ValueError):
            continue


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _included(path: Path) -> bool:
    return not (
        any(part in _SKIP_PARTS for part in path.parts) or path.suffix.casefold() in _SKIP_SUFFIXES
    )


def _snapshot_inputs(root: Path = PROJECT_ROOT) -> dict[str, str]:
    """对源码、资源、构建配置和文档入口做内容快照。"""
    candidates: list[Path] = []
    for directory_name in ("src", "assets"):
        directory = root / directory_name
        if directory.is_dir():
            candidates.extend(path for path in directory.rglob("*") if path.is_file())
    packaging_dir = root / "packaging"
    if packaging_dir.is_dir():
        candidates.extend(path for path in packaging_dir.glob("*.py") if path.is_file())
        candidates.append(packaging_dir / "goh_mod_workbench.spec")
    candidates.extend(
        root / name
        for name in (
            "README.md",
            "pyproject.toml",
            "uv.lock",
            "scripts/generate_branding_assets.py",
        )
    )
    snapshot: dict[str, str] = {}
    for path in sorted(set(candidates), key=lambda item: item.as_posix()):
        if not path.is_file() or not _included(path):
            continue
        snapshot[path.relative_to(root).as_posix()] = _sha256_file(path)
    if not snapshot:
        raise BuildError("构建输入快照为空，拒绝继续构建。")
    return snapshot


def _snapshot_digest(snapshot: dict[str, str]) -> str:
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _assert_within(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    resolved_root = root.resolve()
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        raise BuildError(f"拒绝操作构建根目录之外的路径：{resolved}")
    return resolved


def _remove_tree(path: Path) -> None:
    resolved = _assert_within(path, PROJECT_ROOT)
    if resolved.exists():
        shutil.rmtree(resolved)


def _pyinstaller_version() -> str:
    try:
        return importlib.metadata.version("pyinstaller")
    except importlib.metadata.PackageNotFoundError as exc:
        raise BuildError("未安装 PyInstaller。请先运行 `uv sync --group build`。") from exc


def _run_pyinstaller() -> tuple[list[str], str]:
    if importlib.util.find_spec("PyInstaller") is None:
        raise BuildError("未找到 PyInstaller 模块。请先运行 `uv sync --group build`。")
    _remove_tree(APP_DIST)
    _remove_tree(WORK_ROOT)
    DIST_ROOT.mkdir(parents=True, exist_ok=True)
    BUILD_EVIDENCE_ROOT.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--log-level",
        "INFO",
        "--distpath",
        str(DIST_ROOT),
        "--workpath",
        str(WORK_ROOT),
        str(SPEC_PATH),
    ]
    completed = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=1800,
        check=False,
    )
    output = completed.stdout.decode("utf-8", errors="replace")
    log_path = BUILD_EVIDENCE_ROOT / "GOH_Mod_Workbench-build.log"
    log_path.write_text(output, encoding="utf-8")
    print(output)
    print(f"PyInstaller 退出码：{completed.returncode}")
    if completed.returncode != 0:
        raise BuildError(f"PyInstaller 构建失败，完整日志：{log_path}")
    return command, output


def _copy_latest_optional_resources() -> None:
    readme = PROJECT_ROOT / "README.md"
    if not readme.is_file():
        raise BuildError("缺少 README.md，无法形成可发布目录。")
    shutil.copy2(readme, APP_DIST / "README.md")


def _require_file(path: Path) -> None:
    if not path.is_file() or path.stat().st_size <= 0:
        raise BuildError(f"发行目录缺少必要文件：{path}")


def _find_first(paths: list[Path], *, description: str) -> Path:
    if not paths:
        raise BuildError(f"发行目录缺少必要资源：{description}")
    return paths[0]


def _validate_locale_pair(
    root: Path,
    *,
    source_root: Path,
) -> None:
    zh_path = root / "zh_CN.json"
    en_path = root / "en_US.json"
    _require_file(zh_path)
    _require_file(en_path)
    zh = json.loads(zh_path.read_text(encoding="utf-8"))
    en = json.loads(en_path.read_text(encoding="utf-8"))
    if not isinstance(zh, dict) or not isinstance(en, dict):
        raise BuildError(f"locale 根节点必须是 JSON 对象：{root}")
    if set(zh) != set(en):
        raise BuildError(f"locale 中英文键不一致：{root}")
    for name, packaged in (("zh_CN.json", zh_path), ("en_US.json", en_path)):
        source = source_root / name
        _require_file(source)
        if packaged.read_bytes() != source.read_bytes():
            raise BuildError(f"发行 locale 与当前源码不一致：{name}")


def _validate_branding_assets(assets_root: Path) -> None:
    """校验原始徽标、嵌入 PNG 的 SVG 与七帧 ICO 的确定性结构。"""
    source = assets_root / "branding" / "goh_workbench.png"
    png = assets_root / "icons" / "app.png"
    svg = assets_root / "icons" / "app.svg"
    ico = assets_root / "icons" / "app.ico"
    for path in (source, png, svg, ico):
        _require_file(path)
    if _sha256_file(source) != _BRANDING_SOURCE_SHA256:
        raise BuildError("发行品牌源 PNG 与用户原始 SHA-256 不一致。")
    png_bytes = png.read_bytes()
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise BuildError("app.png 不是有效 PNG。")
    svg_bytes = svg.read_bytes()
    marker = b"data:image/png;base64,"
    if b"<image " not in svg_bytes or marker not in svg_bytes:
        raise BuildError("app.svg 不是内嵌 PNG 的确定性包装。")
    encoded = svg_bytes.split(marker, 1)[1].split(b'"', 1)[0]
    try:
        embedded = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise BuildError(f"app.svg 内嵌 PNG 的 Base64 无效：{exc}") from exc
    if embedded != png_bytes:
        raise BuildError("app.svg 内嵌 PNG 与 app.png 不一致。")
    ico_bytes = ico.read_bytes()
    if len(ico_bytes) < 6:
        raise BuildError("app.ico 头部不完整。")
    reserved, kind, count = struct.unpack_from("<HHH", ico_bytes)
    if (reserved, kind, count) != (0, 1, len(_BRANDING_ICO_SIZES)):
        raise BuildError("app.ico 不是预期的七帧 Windows 图标。")
    sizes: list[int] = []
    for index in range(count):
        entry = 6 + index * 16
        width = ico_bytes[entry] or 256
        height = ico_bytes[entry + 1] or 256
        if width != height:
            raise BuildError("app.ico 帧必须为正方形。")
        sizes.append(width)
        payload_size = struct.unpack_from("<I", ico_bytes, entry + 8)[0]
        payload_offset = struct.unpack_from("<I", ico_bytes, entry + 12)[0]
        payload = ico_bytes[payload_offset : payload_offset + payload_size]
        if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            raise BuildError(f"app.ico 的 {width}px 帧不是 PNG。")
    if tuple(sizes) != _BRANDING_ICO_SIZES:
        raise BuildError(f"app.ico 尺寸顺序错误：{tuple(sizes)}")


def _product_file_manifest(app_dir: Path) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    for path in sorted(
        (item for item in app_dir.rglob("*") if item.is_file()),
        key=lambda item: item.as_posix(),
    ):
        if path.is_symlink():
            raise BuildError(f"发行目录不得包含符号链接：{path}")
        relative = path.relative_to(app_dir).as_posix()
        files[relative] = {
            "size_bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
        }
    return files


def _pe_subsystem(exe_path: Path) -> int | None:
    """读取真实 Windows PE 文件的 OptionalHeader.Subsystem（GUI=2，CUI=3）。"""
    data = exe_path.read_bytes()
    if len(data) < 0x100 or data[:2] != b"MZ":
        return None
    pe_offset = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_offset + 24 + 70 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return None
    opt_offset = pe_offset + 24
    magic = struct.unpack_from("<H", data, opt_offset)[0]
    if magic not in {0x10B, 0x20B}:
        return None
    return int(struct.unpack_from("<H", data, opt_offset + 68)[0])


def _validate_product(app_dir: Path = APP_DIST) -> dict[str, Any]:
    _require_file(app_dir / EXE_NAME)
    _require_file(app_dir / CLI_EXE_NAME)
    internal = app_dir / "_internal"
    if not internal.is_dir():
        raise BuildError("发行目录缺少 PyInstaller `_internal` 目录。")
    for relative in (
        "assets/icons/app.svg",
        "assets/icons/app.ico",
        "assets/icons/app.png",
        "assets/branding/goh_workbench.png",
        "goh_mm/i18n/locales/zh_CN.json",
        "goh_mm/i18n/locales/en_US.json",
    ):
        _require_file(internal / relative)
    _require_file(app_dir / "README.md")
    _validate_locale_pair(
        internal / "goh_mm" / "i18n" / "locales",
        source_root=SOURCE_ROOT / "goh_mm" / "i18n" / "locales",
    )
    branding_sources = (
        ASSETS_ROOT / "icons" / "app.svg",
        ASSETS_ROOT / "icons" / "app.ico",
        ASSETS_ROOT / "icons" / "app.png",
        ASSETS_ROOT / "branding" / "goh_workbench.png",
    )
    for source in branding_sources:
        relative = source.relative_to(ASSETS_ROOT)
        packaged = internal / "assets" / relative
        if packaged.read_bytes() != source.read_bytes():
            raise BuildError(f"发行图标与当前源码不一致：{source.name}")
    _validate_branding_assets(internal / "assets")

    all_files = [path for path in app_dir.rglob("*") if path.is_file()]
    extensions = [p for p in all_files if p.match("goh_mm_native*.pyd")]
    if (
        len(extensions) != 1
        or extensions[0].stat().st_size > 5000000
        or any("webengine" in p.name.lower() for p in all_files)
    ):
        raise BuildError("Native extension or Qt footprint invalid")
    qwindows = _find_first(
        [path for path in all_files if path.name.casefold() == "qwindows.dll"],
        description="Qt platforms/qwindows.dll",
    )
    qt_core = _find_first(
        [path for path in all_files if path.name.casefold() == "qt6core.dll"],
        description="Qt6Core.dll",
    )
    qsvg = _find_first(
        [path for path in all_files if path.name.casefold() in {"qsvg.dll", "qsvgicon.dll"}],
        description="Qt SVG/image format plugin",
    )
    qjpeg = _find_first(
        [path for path in all_files if path.name.casefold() == "qjpeg.dll"],
        description="Qt JPEG image format plugin (qjpeg.dll)",
    )
    qwebp = _find_first(
        [path for path in all_files if path.name.casefold() == "qwebp.dll"],
        description="Qt WebP image format plugin (qwebp.dll)",
    )
    qico = _find_first(
        [path for path in all_files if path.name.casefold() == "qico.dll"],
        description="Qt ICO image format plugin (qico.dll)",
    )
    qta_font = _find_first(
        [
            path
            for path in all_files
            if path.suffix.casefold() == ".ttf" and "qtawesome" in path.as_posix().casefold()
        ],
        description="qtawesome 字体",
    )
    qta_charmap = _find_first(
        [
            path
            for path in all_files
            if path.suffix.casefold() == ".json"
            and "charmap" in path.name.casefold()
            and "qtawesome" in path.as_posix().casefold()
        ],
        description="qtawesome charmap JSON",
    )
    for forbidden in ("tests", "docs", "data"):
        if (app_dir / forbidden).exists():
            raise BuildError(f"发行目录不得包含 {forbidden}/。")
    for path in all_files:
        if (
            path.name.casefold() in _FORBIDDEN_PRODUCT_NAMES
            or path.suffix.casefold() in _FORBIDDEN_PRODUCT_SUFFIXES
        ):
            raise BuildError(f"发行目录包含禁止的真实游戏、缓存、日志或测试文件：{path}")
    exe_security = inspect_path_security(app_dir / EXE_NAME)
    if exe_security.low_integrity:
        raise BuildError(
            f"发行 EXE 带有异常 Low Mandatory Level 标签，禁止发布：{app_dir / EXE_NAME}"
        )
    cli_security = inspect_path_security(app_dir / CLI_EXE_NAME)
    if cli_security.low_integrity:
        raise BuildError(
            f"发行 CLI EXE 带有异常 Low Mandatory Level 标签，禁止发布：{app_dir / CLI_EXE_NAME}"
        )
    gui_subsys = _pe_subsystem(app_dir / EXE_NAME)
    if gui_subsys is not None and gui_subsys != 2:
        raise BuildError(
            f"主程序 {EXE_NAME} 必须为纯 GUI 子系统 (2，避免弹控制台黑框)，实际为：{gui_subsys}"
        )
    cli_subsys = _pe_subsystem(app_dir / CLI_EXE_NAME)
    if cli_subsys is not None and cli_subsys != 3:
        raise BuildError(f"命令行程序 {CLI_EXE_NAME} 必须为 CUI 子系统 (3)，实际为：{cli_subsys}")
    return {
        "exe": str(Path(EXE_NAME)),
        "cli_exe": str(Path(CLI_EXE_NAME)),
        "gui_subsystem": gui_subsys,
        "cli_subsystem": cli_subsys,
        "internal_root": str(internal.relative_to(app_dir)),
        "qwindows": str(qwindows.relative_to(app_dir)),
        "qt6_core": str(qt_core.relative_to(app_dir)),
        "qsvg_plugin": str(qsvg.relative_to(app_dir)),
        "qjpeg_plugin": str(qjpeg.relative_to(app_dir)),
        "qwebp_plugin": str(qwebp.relative_to(app_dir)),
        "qico_plugin": str(qico.relative_to(app_dir)),
        "qtawesome_font": str(qta_font.relative_to(app_dir)),
        "qtawesome_charmap": str(qta_charmap.relative_to(app_dir)),
        "file_count": len(all_files),
        "total_bytes": sum(path.stat().st_size for path in all_files),
    }


def _write_portable_fixture(portable_app: Path) -> Path:
    """只在临时 portable 副本中创建隔离配置和空 GoH 夹具。"""
    data_dir = portable_app / "data"
    game_root = portable_app / "fixtures" / "game"
    workshop_root = portable_app / "fixtures" / "workshop"
    docs_root = portable_app / "fixtures" / "docs"
    profile = docs_root / "profiles" / "offline"
    for directory in (
        data_dir,
        game_root / "binaries" / "x64",
        game_root / "resource",
        game_root / "localizations",
        game_root / "mods",
        workshop_root,
        profile / "campaign",
        profile / "save",
        docs_root / "log",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    (profile / "options.set").write_bytes(b"{options\r\n}\r\n")
    (profile / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')
    config = replace(
        AppConfig.default(),
        paths=ConfigPaths(
            game_path=game_root,
            workshop_path=workshop_root,
            docs_path=docs_root,
            active_profile_id="offline",
        ),
    )
    ConfigService(data_dir / "config.json").save(config)
    (portable_app / "portable.flag").write_bytes(b"")
    return data_dir


def _decode_process_output(
    completed: subprocess.CompletedProcess[bytes],
    label: str,
) -> tuple[str, str]:
    try:
        stdout = completed.stdout.decode("utf-8", errors="strict")
        stderr = completed.stderr.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise BuildError(f"{label} 输出不是有效 UTF-8：{exc}") from exc
    return stdout, stderr


def _run_cli_smoke(app_dir: Path) -> dict[str, Any]:
    portable_root = Path(tempfile.mkdtemp(prefix="goh-portable-smoke-"))
    portable_app = portable_root / APP_NAME
    try:
        shutil.copytree(app_dir, portable_app)
        data_dir = _write_portable_fixture(portable_app)
        executable = portable_app / EXE_NAME
        cli_executable = portable_app / CLI_EXE_NAME
        environment = os.environ.copy()
        for variable in (
            "PYTHONIOENCODING",
            "PYTHONUTF8",
            "PYTHONLEGACYWINDOWSSTDIO",
        ):
            environment.pop(variable, None)
        environment["APPDATA"] = str(portable_root / "appdata")
        environment["LOCALAPPDATA"] = str(portable_root / "localappdata")
        environment["QT_QPA_PLATFORM"] = "offscreen"

        commands = {
            "help": [str(cli_executable), "--help"],
            "status": [str(cli_executable), "status", "--json"],
            "preset_list": [str(cli_executable), "preset", "list"],
            "invalid": [str(cli_executable), "status", "--invalid-option"],
        }
        results: dict[str, Any] = {}
        for label, command in commands.items():
            completed = subprocess.run(
                command,
                cwd=portable_app,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=60,
                check=False,
            )
            stdout, stderr = _decode_process_output(completed, label)
            expected_code = 2 if label == "invalid" else 0
            if completed.returncode != expected_code:
                raise BuildError(
                    f"CLI {label} 退出码错误：{completed.returncode}，预期 {expected_code}\n"
                    f"stdout={stdout}\nstderr={stderr}"
                )
            if "Traceback" in stdout or "Traceback" in stderr:
                raise BuildError(f"CLI {label} 输出包含 Python traceback。")
            results[label] = {
                "exit_code": completed.returncode,
                "stdout": stdout,
                "stderr": stderr,
            }
        try:
            status_payload = json.loads(results["status"]["stdout"])
        except json.JSONDecodeError as exc:
            raise BuildError(f"CLI status --json 不是有效 JSON：{exc}") from exc
        if status_payload.get("profile_id") != "offline":
            raise BuildError(f"portable CLI status 未读取隔离 Profile：{status_payload}")
        if "status" not in results["help"]["stdout"]:
            raise BuildError("CLI --help 未列出 status 命令。")
        if "尚无预设" not in results["preset_list"]["stdout"]:
            raise BuildError("CLI preset list 未输出预期中文内容。")
        if "错误" not in results["invalid"]["stderr"]:
            raise BuildError("CLI 参数错误未输出中文错误。")
        # 额外验证冻结 GUI 入口能顺利加载精简后的 Qt 插件并向 goh_mm.log 写入日志
        gui_proc = subprocess.Popen(
            [str(executable)],
            cwd=portable_app,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            try:
                gui_out_b, gui_err_b = gui_proc.communicate(timeout=3.0)
            except subprocess.TimeoutExpired:
                gui_proc.terminate()
                try:
                    gui_out_b, gui_err_b = gui_proc.communicate(timeout=5.0)
                except subprocess.TimeoutExpired:
                    gui_proc.kill()
                    gui_out_b, gui_err_b = gui_proc.communicate(timeout=5.0)
        finally:
            if gui_proc.poll() is None:
                gui_proc.kill()
        gui_stdout = gui_out_b.decode("utf-8", errors="replace")
        gui_stderr = gui_err_b.decode("utf-8", errors="replace")
        if "Traceback" in gui_stdout or "Traceback" in gui_stderr:
            raise BuildError(f"GUI smoke 启动出现 Python traceback：\n{gui_stdout}\n{gui_stderr}")
        log_file = data_dir / "logs" / "goh_mm.log"
        if not log_file.is_file() or log_file.stat().st_size <= 0:
            raise BuildError(f"GUI smoke 未生成非空 goh_mm.log：{log_file}")
        results["gui_log_bytes"] = log_file.stat().st_size
        results["data_dir"] = str(data_dir)
        results["status_payload"] = status_payload
        return results
    finally:
        shutil.rmtree(portable_root, ignore_errors=True)


def _write_failure_evidence(
    *,
    message: str,
    before_snapshot: dict[str, str] | None = None,
    after_snapshot: dict[str, str] | None = None,
) -> Path:
    BUILD_EVIDENCE_ROOT.mkdir(parents=True, exist_ok=True)
    path = BUILD_EVIDENCE_ROOT / "GOH_Mod_Workbench-build-failure.json"
    path.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(UTC).isoformat(),
                "message": message,
                "before_snapshot_sha256": (
                    _snapshot_digest(before_snapshot) if before_snapshot else None
                ),
                "after_snapshot_sha256": (
                    _snapshot_digest(after_snapshot) if after_snapshot else None
                ),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _normalize_dist_integrity(target_dir: Path) -> None:
    """断开发行输出目录从工作区继承的低完整性标签与拒绝删除权限。"""
    resolved = _assert_within(target_dir, DIST_ROOT)
    if sys.platform != "win32" or not resolved.exists():
        return
    probe_targets = [
        resolved,
        resolved / EXE_NAME,
        resolved / CLI_EXE_NAME,
        resolved / APP_NAME / EXE_NAME,
        resolved / APP_NAME / CLI_EXE_NAME,
    ]
    needs_fix = any(
        inspect_path_security(path).has_blocker for path in probe_targets if path.exists()
    )
    if not needs_fix:
        return
    icacls_exe = shutil.which("icacls") or "icacls"
    steps = [
        [icacls_exe, str(resolved), "/inheritance:d"],
        [icacls_exe, str(resolved), "/remove:d", "Everyone", "/T", "/C"],
        [icacls_exe, str(resolved), "/setintegritylevel", "Medium", "/T", "/C"],
    ]
    for cmd in steps:
        completed = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=120,
            check=False,
        )
        if completed.returncode != 0:
            output = completed.stdout.decode("utf-8", errors="replace").strip()
            raise BuildError(f"清洗发行目录权限标签失败（{' '.join(cmd)}）：{output}")


def _package_portable_zip(app_dir: Path) -> dict[str, Any]:
    """在 dist 下打包携带 portable.flag 且零数据脏文件的纯净便携版与 ZIP。"""
    bundle_root = DIST_ROOT / PORTABLE_BUNDLE_NAME
    portable_app = bundle_root / APP_NAME
    zip_path = DIST_ROOT / f"{PORTABLE_BUNDLE_NAME}.zip"
    sha_path = DIST_ROOT / f"{PORTABLE_BUNDLE_NAME}.zip.sha256"
    _remove_tree(bundle_root)
    for path in (zip_path, sha_path):
        if path.exists():
            path.unlink()
    portable_app.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(app_dir, portable_app)
    (portable_app / "portable.flag").write_bytes(b"")
    _normalize_dist_integrity(bundle_root)
    _validate_product(portable_app)
    with zipfile.ZipFile(
        zip_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        for file_path in sorted(
            (item for item in portable_app.rglob("*") if item.is_file()),
            key=lambda item: item.as_posix(),
        ):
            arcname = file_path.relative_to(bundle_root).as_posix()
            archive.write(file_path, arcname=arcname)
    zip_sha = _sha256_file(zip_path)
    sha_path.write_text(f"{zip_sha} *{zip_path.name}\n", encoding="utf-8")
    return {
        "portable_dir": str(bundle_root),
        "zip_path": str(zip_path),
        "zip_bytes": zip_path.stat().st_size,
        "zip_sha256": zip_sha,
        "sha256_path": str(sha_path),
    }


def build(*, development: bool = False, portable_zip: bool = False) -> dict[str, Any]:
    """执行 onedir 构建、源码一致性检查、产物检查、smoke 与可选便携打包。"""
    before_snapshot = _snapshot_inputs()
    before_digest = _snapshot_digest(before_snapshot)
    print(f"构建前源码/资源快照：{before_digest}（{len(before_snapshot)} 个文件）")
    pyinstaller_version = _pyinstaller_version()
    command, _build_log = _run_pyinstaller()
    _copy_latest_optional_resources()
    _normalize_dist_integrity(APP_DIST)
    product_check = _validate_product()
    cli_smoke = _run_cli_smoke(APP_DIST)
    after_snapshot = _snapshot_inputs()
    after_digest = _snapshot_digest(after_snapshot)
    if before_snapshot != after_snapshot:
        changed = sorted(
            key
            for key in set(before_snapshot) | set(after_snapshot)
            if before_snapshot.get(key) != after_snapshot.get(key)
        )
        raise BuildError(
            "构建期间源码或资源发生变化，本次产物不得作为最终包：" + "、".join(changed)
        )
    product_files = _product_file_manifest(APP_DIST)
    manifest = {
        "app": "GOH Mod Workbench",
        "version": APP_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "release_status": "development-not-final" if development else "final",
        "is_final": not development,
        "pyinstaller_version": pyinstaller_version,
        "command": command,
        "source_snapshot_sha256": before_digest,
        "source_snapshot_files": before_snapshot,
        "post_build_snapshot_sha256": after_digest,
        "product_check": product_check,
        "cli_smoke": cli_smoke,
        "product_files": product_files,
    }
    # Build command and temporary fixture paths stay local.
    (BUILD_EVIDENCE_ROOT / "local-smoke.json").write_text(
        json.dumps(
            {"command": manifest.pop("command"), "smoke": manifest.pop("cli_smoke")},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    manifest_path = APP_DIST / "build-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    latest_manifest = BUILD_EVIDENCE_ROOT / "GOH_Mod_Workbench-build-manifest.json"
    shutil.copy2(manifest_path, latest_manifest)
    if portable_zip:
        portable_info = _package_portable_zip(APP_DIST)
        manifest["portable_bundle"] = {
            k: Path(v).name if k.endswith(("_path", "_dir")) else v
            for k, v in portable_info.items()
        }
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        shutil.copy2(manifest_path, latest_manifest)
        print(f"纯净便携目录：{portable_info['portable_dir']}")
        print(f"纯净便携 ZIP：{portable_info['zip_path']} ({portable_info['zip_bytes']} bytes)")
        print(f"ZIP SHA-256：{portable_info['zip_sha256']}")
    print(f"发行目录：{APP_DIST}")
    print(f"EXE SHA-256：{_sha256_file(APP_DIST / EXE_NAME)}")
    print(f"构建清单：{manifest_path}")
    return manifest


def main(argv: list[str] | None = None) -> int:
    """命令行入口；默认生成最终包，`--development` 明确标记开发包。"""
    _configure_console_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--development",
        action="store_true",
        help="构建并验证开发包，构建清单标记为 development-not-final",
    )
    parser.add_argument(
        "--portable-zip",
        action="store_true",
        help="在 dist 下输出带 portable.flag 的纯净便携目录、ZIP 与 SHA256",
    )
    parser.add_argument("--inno-setup", action="store_true")
    arguments = parser.parse_args(sys.argv[1:] if argv is None else argv)
    before_snapshot: dict[str, str] | None = None
    try:
        before_snapshot = _snapshot_inputs()
        build(development=arguments.development, portable_zip=arguments.portable_zip)
        if arguments.inno_setup:
            compiler = shutil.which("ISCC.exe") or str(
                Path(os.environ["PROGRAMFILES(X86)"]) / "Inno Setup 6/ISCC.exe"
            )
            setup = DIST_ROOT / f"{APP_NAME}_v{APP_VERSION}_Setup.exe"
            subprocess.run([compiler, "/Q", str(SPEC_PATH.with_suffix(".iss"))], check=True)
            _require_file(setup)
            setup.with_suffix(".exe.sha256").write_text(
                f"{_sha256_file(setup)} *{setup.name}\n", encoding="ascii"
            )
    except (BuildError, OSError, ValueError, json.JSONDecodeError) as exc:
        failure_path = _write_failure_evidence(
            message=str(exc),
            before_snapshot=before_snapshot,
            after_snapshot=_snapshot_inputs() if before_snapshot else None,
        )
        print(f"构建失败：{exc}", file=sys.stderr)
        print(f"失败证据：{failure_path}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
