"""校验 GitHub Release 工作流、版本、忽略规则与可选便携产物。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "release.yml"
DOC_PATH = PROJECT_ROOT / "docs" / "github-release.md"
GITIGNORE_PATH = PROJECT_ROOT / ".gitignore"
GITATTRIBUTES_PATH = PROJECT_ROOT / ".gitattributes"
PYPROJECT_PATH = PROJECT_ROOT / "pyproject.toml"
PACKAGE_INIT_PATH = PROJECT_ROOT / "src" / "goh_mm" / "__init__.py"
BUILD_SCRIPT_PATH = PROJECT_ROOT / "packaging" / "build_exe.py"
DIST_ROOT = PROJECT_ROOT / "dist"

VERSION_PATTERN = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
APP_VERSION_PATTERN = re.compile(r'^APP_VERSION = "([^"]+)"$', re.MULTILINE)
INIT_VERSION_PATTERN = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class ContractError(RuntimeError):
    """发布契约不满足要求。"""


def _configure_console_streams() -> None:
    """让 Windows PowerShell 中的中文检查结果稳定输出为 UTF-8。"""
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
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            continue


def _read_text(path: Path) -> str:
    if not path.is_file():
        raise ContractError(f"缺少必要文件：{path.relative_to(PROJECT_ROOT)}")
    return path.read_text(encoding="utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_version(raw: str) -> str:
    """接受 tag 的 v 前缀，但输出不带前缀的版本号。"""
    value = raw.strip()
    if value.startswith("v"):
        value = value[1:]
    if not VERSION_PATTERN.fullmatch(value):
        raise ContractError(f"版本号无效：{raw!r}。请使用 x.y.z，例如 1.5.0；tag 使用 v1.5.0。")
    return value


def expected_bundle_name(version: str) -> str:
    return f"GOH_Mod_Workbench_v{version}_Portable"


def expected_artifact_paths(version: str) -> tuple[Path, Path]:
    bundle = expected_bundle_name(version)
    return DIST_ROOT / f"{bundle}.zip", DIST_ROOT / f"{bundle}.zip.sha256"


def _source_versions() -> tuple[str, str, str]:
    project_data = tomllib.loads(_read_text(PYPROJECT_PATH))
    project_version = project_data.get("project", {}).get("version")
    if not isinstance(project_version, str):
        raise ContractError("pyproject.toml 缺少 project.version。")

    init_text = _read_text(PACKAGE_INIT_PATH)
    init_match = INIT_VERSION_PATTERN.search(init_text)
    if init_match is None:
        raise ContractError("src/goh_mm/__init__.py 缺少 __version__ 定义。")
    init_version = init_match.group(1)

    build_text = _read_text(BUILD_SCRIPT_PATH)
    match = APP_VERSION_PATTERN.search(build_text)
    if match is None:
        raise ContractError("packaging/build_exe.py 缺少 APP_VERSION 定义。")
    build_version = match.group(1)
    expected_name_line = 'PORTABLE_BUNDLE_NAME = f"GOH_Mod_Workbench_v{APP_VERSION}_Portable"'
    if expected_name_line not in build_text:
        raise ContractError("打包器未使用 GOH_Mod_Workbench_v<版本>_Portable 命名约定。")
    return project_version, init_version, build_version


def validate_versions(requested_version: str | None) -> str:
    project_version, init_version, build_version = _source_versions()
    normalized_project = normalize_version(project_version)
    normalized_init = normalize_version(init_version)
    normalized_build = normalize_version(build_version)
    if len({normalized_project, normalized_init, normalized_build}) != 1:
        raise ContractError(
            "版本不一致："
            f"pyproject.toml={project_version}，"
            f"src/goh_mm/__init__.py={init_version}，"
            f"packaging/build_exe.py={build_version}。"
        )
    selected = (
        normalize_version(requested_version)
        if requested_version is not None
        else normalized_project
    )
    if selected != normalized_project:
        raise ContractError(
            f"发布版本 {selected} 与源码版本 {normalized_project} 不一致；"
            "请先同步修改 pyproject.toml、src/goh_mm/__init__.py 和 packaging/build_exe.py。"
        )
    return selected


def _validate_workflow(workflow: str) -> None:
    required_fragments = {
        "workflow_dispatch 手动触发": "workflow_dispatch:",
        "Windows runner": "runs-on: windows-latest",
        "workflow 写 Release 权限": "contents: write",
        "官方 checkout": "actions/checkout@",
        "setup-uv": "astral-sh/setup-uv@",
        "不持久化 checkout 凭据": "persist-credentials: false",
        "便携 ZIP 构建": "packaging/build_exe.py --portable-zip",
        "Setup": "--inno-setup",
        "Native": "maturin develop",
        "Coverage": "scripts/check_coverage.py",
        "Dual assets": "$zip $checksum $setup $setupHash",
        "构建后产物检查": "--verify-artifacts",
        "发布前查询 Release": "gh release view",
        "创建 Release": "gh release create",
        "tag 触发校验已有 tag": "--verify-tag",
        "手动触发指定提交": "--target $env:GITHUB_SHA",
        "Actions token": "GH_TOKEN: ${{ github.token }}",
    }
    missing = [name for name, fragment in required_fragments.items() if fragment not in workflow]
    if missing:
        raise ContractError("release.yml 缺少契约：" + "、".join(missing))
    if re.search(r"tags:\s*\n\s*-\s*[\"']?v\*", workflow) is None:
        raise ContractError('release.yml 必须由 "v*" tag 触发。')

    uses = re.findall(r"^\s*uses:\s*([^\s#]+)", workflow, re.MULTILINE)
    allowed_prefixes = ("actions/checkout@", "astral-sh/setup-uv@")
    forbidden = [item for item in uses if not item.startswith(allowed_prefixes)]
    if forbidden:
        raise ContractError("release.yml 使用了未批准的第三方 action：" + "、".join(forbidden))
    if "git lfs" in workflow.casefold():
        raise ContractError("release.yml 不得使用 Git LFS。")
    if re.search(r"\bgit\s+(?:add|commit|push|tag)\b", workflow, re.IGNORECASE):
        raise ContractError("release.yml 不得在构建工作流中提交、推送或创建 tag。")
    lowered_workflow = workflow.casefold()
    forbidden_release_commands = (
        "gh release upload",
        "gh release edit",
        "gh release delete",
        "--clobber",
    )
    if any(command in lowered_workflow for command in forbidden_release_commands):
        raise ContractError("release.yml 不得覆盖已有 Release 资产。")
    existing_release_branch = re.search(
        r"if\s*\(\s*\$releaseExists\s*\)\s*\{(?P<body>.*?)\}\s*elseif",
        workflow,
        re.DOTALL,
    )
    if existing_release_branch is None or "throw" not in existing_release_branch.group("body"):
        raise ContractError("release.yml 必须在 Release 已存在时明确失败。")

    version_step = re.search(
        r"- name: Resolve and validate release version"
        r"(?P<body>.*?)- name: Install build dependencies",
        workflow,
        re.DOTALL,
    )
    if version_step is None:
        raise ContractError("release.yml 缺少版本解析步骤。")
    preflight = version_step.group("body")
    preflight_fragments = {
        "tag 预检 token": "GH_TOKEN: ${{ github.token }}",
        "tag 预检仓库": "GH_REPO: ${{ github.repository }}",
        "仓库访问探测": 'gh api "repos/$env:GH_REPO"',
        "tag ref 存在性查询": 'gh api "repos/$env:GH_REPO/git/ref/tags/$tag"',
        "tag commit 查询": 'gh api "repos/$env:GH_REPO/commits/$tag"',
        "tag commit 查询失败必须退出": "if ($tagCommitExit -ne 0)",
        "tag commit 与构建提交比较": "if ($tagCommit -ne $env:GITHUB_SHA)",
        "只把明确 404 当作 tag 不存在": "$tagRefError -notmatch",
        "tag push 缺失 tag 必须失败": 'if ($env:EVENT_NAME -eq "push")',
        "已有 tag 标记": '$tagExists = "true"',
        "不存在 tag 标记": '$tagExists = "false"',
        "输出 tag 是否存在": "tag_exists=$tagExists",
    }
    missing_preflight = [
        name for name, fragment in preflight_fragments.items() if fragment not in preflight
    ]
    if missing_preflight:
        raise ContractError("tag 目标预检缺少契约：" + "、".join(missing_preflight))
    if (
        re.search(
            r"if\s*\(\s*\$tagRefError\s+-notmatch\s+'[^']*HTTP[^']*404[^']*'\s*\)\s*\{\s*throw",
            preflight,
            re.DOTALL,
        )
        is None
    ):
        raise ContractError("tag 查询必须先识别明确 HTTP 404，再决定 tag 不存在。")
    required_throws = {
        "tag commit 查询失败": r"if\s*\(\s*\$tagCommitExit\s+-ne\s+0\s*\)\s*\{\s*throw",
        "tag commit 与构建提交不一致": (
            r"if\s*\(\s*\$tagCommit\s+-ne\s+\$env:GITHUB_SHA\s*\)\s*\{\s*throw"
        ),
        "tag push 时 tag 缺失": r'if\s*\(\s*\$env:EVENT_NAME\s+-eq\s+"push"\s*\)\s*\{\s*throw',
    }
    missing_throws = [
        name
        for name, pattern in required_throws.items()
        if re.search(pattern, preflight, re.DOTALL) is None
    ]
    if missing_throws:
        raise ContractError("tag 预检缺少明确失败分支：" + "、".join(missing_throws))
    native_error_setting = "$PSNativeCommandUseErrorActionPreference = $false"
    if workflow.count(native_error_setting) < 2:
        raise ContractError("版本预检和发布步骤必须显式接管原生命令退出码。")
    publish_step = re.search(
        r"- name: Publish GitHub Release(?P<body>.*)",
        workflow,
        re.DOTALL,
    )
    if publish_step is None:
        raise ContractError("release.yml 缺少 Release 发布步骤。")
    if '$env:EVENT_NAME -eq "push" -or $env:TAG_EXISTS -eq "true"' not in publish_step.group(
        "body"
    ):
        raise ContractError("已有 tag 的手动发布必须使用 --verify-tag 路径。")


def validate_repository_contract(version: str) -> None:
    workflow = _read_text(WORKFLOW_PATH)
    _validate_workflow(workflow)

    ignore_lines = {
        line.strip()
        for line in _read_text(GITIGNORE_PATH).splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    required_ignores = {
        ".venv/",
        ".hypothesis/",
        "build/",
        "dist/",
        "data/",
        "docs/evidence/**/appdata/",
        "pytest-of-*/",
    }
    missing_ignores = sorted(required_ignores - ignore_lines)
    if missing_ignores:
        raise ContractError(".gitignore 缺少必要规则：" + "、".join(missing_ignores))
    if any(line.startswith("!dist") for line in ignore_lines):
        raise ContractError(".gitignore 不得重新包含 dist/。")
    if (
        GITATTRIBUTES_PATH.is_file()
        and "filter=lfs" in GITATTRIBUTES_PATH.read_text(encoding="utf-8").casefold()
    ):
        raise ContractError("仓库不得配置 Git LFS；发布 ZIP 应直接作为 Release 资产上传。")

    documentation = _read_text(DOC_PATH)
    doc_fragments = {
        "图形界面发布": "Releases",
        "tag 自动发布": "git push origin v",
        "认证说明": "Authentication",
        "Git 用户名配置": 'git config --global user.name "你的 GitHub 显示名或用户名"',
        "Git 邮箱配置": 'git config --global user.email "你的 GitHub 账户邮箱"',
        "Git 用户名检查": "git config --global --get user.name",
        "Git 邮箱检查": "git config --global --get user.email",
        "运行缓存排除": "docs/evidence/**/appdata/",
        "pytest 缓存排除": "pytest-of-*",
        "hypothesis 缓存排除": ".hypothesis/",
        "证据保留说明": "证据 JSON、Markdown 和截图",
        "LFS 禁令": "Git LFS",
    }
    missing_doc = [
        name for name, fragment in doc_fragments.items() if fragment not in documentation
    ]
    if missing_doc:
        raise ContractError("GitHub 发布文档缺少说明：" + "、".join(missing_doc))

    if version not in expected_bundle_name(version):
        raise AssertionError("内部错误：版本没有出现在产物名中。")


def validate_artifacts(version: str) -> dict[str, object]:
    zip_path, checksum_path = expected_artifact_paths(version)
    if not zip_path.is_file() or zip_path.stat().st_size <= 0:
        raise ContractError(f"缺少非空发布 ZIP：{zip_path.relative_to(PROJECT_ROOT)}")
    if not checksum_path.is_file():
        raise ContractError(f"缺少 SHA-256 文件：{checksum_path.relative_to(PROJECT_ROOT)}")

    setup = DIST_ROOT / f"GOH_Mod_Workbench_v{version}_Setup.exe"
    checksum = setup.with_suffix(".exe.sha256")
    if (
        not setup.is_file()
        or not checksum.is_file()
        or _read_text(checksum).strip() != f"{_sha256_file(setup)} *{setup.name}"
    ):
        raise ContractError("Installer or SHA-256 missing or invalid")
    actual_sha = _sha256_file(zip_path)
    checksum_fields = checksum_path.read_text(encoding="utf-8").strip().split(maxsplit=1)
    if len(checksum_fields) != 2:
        raise ContractError("SHA-256 文件格式无效，应为 '<哈希> *<文件名>'。")
    recorded_sha, recorded_name = checksum_fields
    recorded_name = recorded_name.lstrip("*")
    if not SHA256_PATTERN.fullmatch(recorded_sha.casefold()):
        raise ContractError("SHA-256 文件中的哈希格式无效。")
    if recorded_name != zip_path.name:
        raise ContractError(f"SHA-256 文件指向 {recorded_name}，预期 {zip_path.name}。")
    if recorded_sha.casefold() != actual_sha:
        raise ContractError(f"ZIP SHA-256 不匹配：记录 {recorded_sha}，实际 {actual_sha}。")

    bundle_root = "GOH_Mod_Workbench"
    required_inside = {
        f"{bundle_root}/GOH_Mod_Workbench.exe",
        f"{bundle_root}/GOH_Mod_Workbench_CLI.exe",
        f"{bundle_root}/README.md",
        f"{bundle_root}/build-manifest.json",
        f"{bundle_root}/portable.flag",
    }
    try:
        with zipfile.ZipFile(zip_path) as archive:
            bad_member = archive.testzip()
            if bad_member is not None:
                raise ContractError(f"ZIP 成员 CRC 校验失败：{bad_member}")
            names = {name.rstrip("/") for name in archive.namelist()}
            if any(
                name.startswith(("/", "\\")) or ".." in Path(name).parts or "\\" in name
                for name in names
            ):
                raise ContractError("ZIP 包含绝对路径、反斜杠或路径逃逸成员。")
            if any(name.split("/", 1)[0] != bundle_root for name in names):
                raise ContractError(f"ZIP 根目录必须统一为 {bundle_root}/。")
            modules = [name for name in names if Path(name).match("goh_mm_native*.pyd")]
            if (
                len(modules) != 1
                or archive.getinfo(modules[0]).file_size > 5000000
                or any("webengine" in name.lower() for name in names)
            ):
                raise ContractError("Native extension or Qt footprint invalid")
            native_bytes = archive.read(modules[0]).lower().replace(b"\x00", b"")
            if re.search(rb"[a-z]:[\\/]+users[\\/]+", native_bytes):
                raise ContractError("Native extension contains a Windows user profile path")
            missing_inside = sorted(required_inside - names)
            if missing_inside:
                raise ContractError("ZIP 缺少必要文件：" + "、".join(missing_inside))
            data_prefix = f"{bundle_root}/data/"
            if any(name.startswith(data_prefix) for name in names):
                raise ContractError("ZIP 不得包含便携运行数据 data/。")
            manifest_name = f"{bundle_root}/build-manifest.json"
            manifest = json.loads(archive.read(manifest_name).decode("utf-8"))
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(f"无法验证发布 ZIP：{exc}") from exc

    if not isinstance(manifest, dict):
        raise ContractError("ZIP 内 build-manifest.json 根节点必须是对象。")
    if manifest.get("version") != version:
        raise ContractError(
            f"ZIP 内 build-manifest 版本为 {manifest.get('version')!r}，预期 {version!r}。"
        )
    if manifest.get("is_final") is not True:
        raise ContractError("ZIP 内 build-manifest 未标记为最终发布包。")
    return {
        "zip": zip_path,
        "checksum": checksum_path,
        "sha256": actual_sha,
        "bytes": zip_path.stat().st_size,
        "members": len(names),
    }


def main(argv: list[str] | None = None) -> int:
    _configure_console_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="待发布版本；可带 v 前缀")
    parser.add_argument("--verify-artifacts", action="store_true", help="校验 ZIP 与 SHA-256")
    parser.add_argument("--print-version", action="store_true", help="只输出规范化后的版本号")
    parser.add_argument("--verify-docs", action="store_true")
    parser.add_argument("--verify-i18n", action="store_true")
    args = parser.parse_args(argv)
    try:
        version = validate_versions(args.version)
        validate_repository_contract(version)
        if args.verify_docs:
            readme = _read_text(PROJECT_ROOT / "README.md")
            window = _read_text(PROJECT_ROOT / "src/goh_mm/ui/main_window.py")
            if (
                f"v{version}" not in readme
                or "默认四页，开发者模式开启第五页" not in readme
                or 'PAGE_KEYS = ("mods", "conflicts", "saves", "diagnostics")' not in window
                or "show_developer_tools" not in window
            ):
                raise ContractError("Navigation or version drift")
        if args.verify_i18n:
            from string import Formatter

            def keys(lang: str):
                data = json.loads(_read_text(PROJECT_ROOT / f"src/goh_mm/i18n/locales/{lang}.json"))
                return {
                    key: sorted(
                        field for _, field, _, _ in Formatter().parse(value) if field is not None
                    )
                    for key, value in data.items()
                }

            zh, en = keys("zh_CN"), keys("en_US")
            if zh != en:
                raise ContractError(
                    str([k for k in zh.keys() | en.keys() if zh.get(k) != en.get(k)])
                )
            print(f"i18n {len(zh)} keys, 0 differences")
        artifact = validate_artifacts(version) if args.verify_artifacts else None
    except ContractError as exc:
        print(f"发布契约检查失败：{exc}", file=sys.stderr)
        return 1

    if args.print_version:
        print(version)
        return 0

    print("发布契约检查通过。")
    print(f"版本：{version}")
    print(f"标签：v{version}")
    zip_path, checksum_path = expected_artifact_paths(version)
    print(f"ZIP：{zip_path.relative_to(PROJECT_ROOT).as_posix()}")
    print(f"SHA-256 文件：{checksum_path.relative_to(PROJECT_ROOT).as_posix()}")
    if artifact is not None:
        print(f"ZIP 字节数：{artifact['bytes']}")
        print(f"ZIP 成员数：{artifact['members']}")
        print(f"SHA-256：{artifact['sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
