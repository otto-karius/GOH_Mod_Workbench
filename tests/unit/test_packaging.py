"""Phase 4 打包、资源根与发行目录自检测试。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from goh_mm.core import resource_paths

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_BUILD_EXE_PATH = PROJECT_ROOT / "packaging" / "build_exe.py"
_BUILD_SPEC = importlib.util.spec_from_file_location("goh_build_exe", _BUILD_EXE_PATH)
if _BUILD_SPEC is None or _BUILD_SPEC.loader is None:
    raise RuntimeError("无法加载本地构建脚本")
build_exe = importlib.util.module_from_spec(_BUILD_SPEC)
_BUILD_SPEC.loader.exec_module(build_exe)


def test_resource_root_uses_project_in_source_and_meipass_when_frozen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源码与冻结环境分别解析到项目根和 PyInstaller 数据根。"""
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    assert resource_paths.resource_root() == PROJECT_ROOT
    assert resource_paths.assets_dir() == PROJECT_ROOT / "assets"

    frozen_root = tmp_path / "_internal"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(frozen_root), raising=False)
    assert resource_paths.resource_root() == frozen_root.resolve()
    assert resource_paths.resource_path("assets", "icons", "app.ico") == (
        frozen_root.resolve() / "assets" / "icons" / "app.ico"
    )


def test_build_snapshot_excludes_caches_and_detects_source_changes(
    tmp_path: Path,
) -> None:
    """构建输入快照应排除 pyc，并能识别构建期间源码变化。"""
    for relative in (
        "src/pkg/module.py",
        "src/pkg/__pycache__/module.pyc",
        "assets/icons/app.svg",
        "packaging/build_exe.py",
        "packaging/goh_mod_workbench.spec",
        "README.md",
        "pyproject.toml",
        "uv.lock",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"fixture:{relative}", encoding="utf-8")

    first = build_exe._snapshot_inputs(tmp_path)
    assert "src/pkg/__pycache__/module.pyc" not in first
    assert "src/pkg/module.py" in first
    (tmp_path / "src/pkg/module.py").write_text("changed", encoding="utf-8")
    second = build_exe._snapshot_inputs(tmp_path)

    assert build_exe._snapshot_digest(first) != build_exe._snapshot_digest(second)


def test_spec_enables_console_utf8_safe_onedir_and_collects_resources() -> None:
    """spec 保留 console/stdout，并显式收集 locale、assets 和 qtawesome。"""
    spec = (PROJECT_ROOT / "packaging/goh_mod_workbench.spec").read_text(encoding="utf-8")

    assert "console=False" in spec
    assert 'name="GOH_Mod_Workbench_CLI"' in spec
    assert "console=True" in spec
    assert 'contents_directory="_internal"' in spec
    assert 'collect_data_files("qtawesome")' in spec
    assert '(str(assets_root), "assets")' in spec
    assert '(str(package_locales), "goh_mm/i18n/locales")' in spec
    assert '(str(package_locales), "locales")' not in spec
    assert "PySide6.QtSvg" in spec
    assert "PySide6.QtWebEngineCore" in spec
    assert "opengl32sw.dll" in spec


def _make_minimal_product(
    tmp_path: Path,
) -> Path:
    """构造包含全部必要资源的最低限度 onedir 布局。"""
    app = tmp_path / "GOH_Mod_Workbench"
    internal = app / "_internal"
    app.mkdir(parents=True)
    (app / "GOH_Mod_Workbench.exe").write_bytes(b"MZ")
    (app / "GOH_Mod_Workbench_CLI.exe").write_bytes(b"MZ")
    import goh_mm_native

    extension = next(Path(goh_mm_native.__file__).parent.glob("goh_mm_native*.pyd"))
    shutil_targets = (
        (extension, internal / extension.name),
        (PROJECT_ROOT / "assets/icons/app.svg", internal / "assets/icons/app.svg"),
        (PROJECT_ROOT / "assets/icons/app.ico", internal / "assets/icons/app.ico"),
        (PROJECT_ROOT / "assets/icons/app.png", internal / "assets/icons/app.png"),
        (
            PROJECT_ROOT / "assets/branding/goh_workbench.png",
            internal / "assets/branding/goh_workbench.png",
        ),
        (
            PROJECT_ROOT / "src/goh_mm/i18n/locales/zh_CN.json",
            internal / "goh_mm/i18n/locales/zh_CN.json",
        ),
        (
            PROJECT_ROOT / "src/goh_mm/i18n/locales/en_US.json",
            internal / "goh_mm/i18n/locales/en_US.json",
        ),
        (PROJECT_ROOT / "README.md", app / "README.md"),
    )
    for source, target in shutil_targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    for relative, payload in (
        ("PySide6/plugins/platforms/qwindows.dll", b"qt"),
        ("PySide6/Qt6Core.dll", b"qt"),
        ("PySide6/plugins/imageformats/qsvg.dll", b"qt"),
        ("PySide6/plugins/imageformats/qjpeg.dll", b"qt"),
        ("PySide6/plugins/imageformats/qwebp.dll", b"qt"),
        ("PySide6/plugins/imageformats/qico.dll", b"qt"),
        ("qtawesome/fonts/fontawesome5-solid.ttf", b"font"),
        ("qtawesome/fonts/fontawesome5-solid-charmap.json", b"{}"),
    ):
        target = internal / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return app


def test_product_validation_accepts_required_fake_onedir(
    tmp_path: Path,
) -> None:
    """发行自检接受包含 EXE、locale、图标、Qt 插件和字体的最小布局。"""
    app = _make_minimal_product(tmp_path)

    result = build_exe._validate_product(app)

    assert result["exe"] == "GOH_Mod_Workbench.exe"
    assert result["file_count"] >= 14
    assert result["qwindows"].endswith("qwindows.dll")
    assert result["qjpeg_plugin"].endswith("qjpeg.dll")
    assert result["qtawesome_charmap"].endswith("charmap.json")
    next((app / "_internal").glob("goh_mm_native*.pyd")).unlink()
    with pytest.raises(build_exe.BuildError, match="Native extension"):
        build_exe._validate_product(app)


def test_product_validation_rejects_forbidden_game_files_and_runtime_data(tmp_path: Path) -> None:
    """产物自检必须拒绝真实游戏包、运行态缓存 data/、config.json 与日志。"""
    app = _make_minimal_product(tmp_path)
    (app / "_internal" / "options.set").write_bytes(b"fixture")

    with pytest.raises(build_exe.BuildError, match="禁止"):
        build_exe._validate_product(app)

    clean_app = _make_minimal_product(tmp_path / "clean")
    (clean_app / "data").mkdir()
    (clean_app / "data" / "vfs_index.sqlite3").write_bytes(b"db")
    with pytest.raises(build_exe.BuildError, match="data/"):
        build_exe._validate_product(clean_app)

    clean_log = _make_minimal_product(tmp_path / "clean_log")
    (clean_log / "_internal" / "goh_mm.log").write_bytes(b"log")
    with pytest.raises(build_exe.BuildError, match="禁止"):
        build_exe._validate_product(clean_log)


def test_branding_source_photo_is_unmodified_copy() -> None:
    """项目内品牌 PNG 必须与用户原图字节完全一致。"""
    source = PROJECT_ROOT / "assets/branding/goh_workbench.png"
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")

    assert source.stat().st_size == 1_613_673
    assert hashlib.sha256(source.read_bytes()).hexdigest() == (
        "637ad8c06b2137a66d770bf363567743f22084af2ce8925e082c1596f1b3b874"
    )
    assert "by Otto Karius" in readme
    assert "assets/branding/goh_workbench.png" in readme


def test_failure_manifest_is_serializable(tmp_path: Path, monkeypatch) -> None:
    """失败证据应记录源码变化摘要且保持 UTF-8 JSON。"""
    monkeypatch.setattr(build_exe, "BUILD_EVIDENCE_ROOT", tmp_path)
    path = build_exe._write_failure_evidence(
        message="源码变化",
        before_snapshot={"src/a.py": "before"},
        after_snapshot={"src/a.py": "after"},
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["message"] == "源码变化"
    assert payload["before_snapshot_sha256"] != payload["after_snapshot_sha256"]


def test_product_validation_rejects_low_integrity_exe(tmp_path: Path, monkeypatch) -> None:
    """发行产物自检必须拒绝带有 Low Mandatory Level 标签的可执行文件。"""
    from goh_mm.core.windows_security import DirectorySecurityStatus

    app = _make_minimal_product(tmp_path / "low_label")
    monkeypatch.setattr(
        build_exe,
        "inspect_path_security",
        lambda path: DirectorySecurityStatus(
            path=Path(path),
            exists=True,
            low_integrity=True,
        ),
    )
    with pytest.raises(build_exe.BuildError, match="Low Mandatory Level"):
        build_exe._validate_product(app)
