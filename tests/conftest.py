"""单元测试公共夹具。"""

from __future__ import annotations

import json
import os
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

_protected_roots: tuple[Path, ...] = ()
_runtime_protection_active = False


def _is_protected(value: object) -> bool:
    """以完整实际路径识别真实游戏、Workshop 和 GoH 用户文档。"""
    if not isinstance(value, (str, bytes, os.PathLike)):
        return False
    path = Path(os.fsdecode(value)).resolve()
    return any(path == root or path.is_relative_to(root) for root in _protected_roots)


def _audit_read_only(event: str, arguments: tuple[object, ...]) -> None:
    """在全部单元/集成/UI 测试的 Python 运行边界阻止真实写入和游戏启动。"""
    if not _runtime_protection_active:
        return
    if event in {"subprocess.Popen", "os.startfile", "os.startfile/2", "os.system"}:
        command = str(arguments).casefold()
        if any(
            token in command
            for token in (
                "call_to_arms.exe",
                "call_to_arms_ed.exe",
                "steam://rungameid/400750",
                "steam://run/400750",
                "-applaunch",
            )
        ):
            raise PermissionError("自动化测试禁止启动真实游戏或编辑器。")
    if not _protected_roots:
        return
    if event == "open":
        path, mode, flags = arguments[:3]
        if isinstance(flags, int):
            writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
            if writing and _is_protected(path):
                raise PermissionError(f"自动化测试禁止写入真实文件：{path}（{mode}）")
    elif event in {"os.remove", "os.rmdir", "os.mkdir", "os.truncate", "os.chmod", "os.utime"}:
        if _is_protected(arguments[0]):
            raise PermissionError(f"自动化测试禁止变更真实路径：{arguments[0]}")
    elif event in {"os.rename", "os.link", "os.symlink", "shutil.copyfile"}:
        candidates = arguments[:2] if event in {"os.rename", "os.link"} else arguments[1:2]
        if any(_is_protected(value) for value in candidates):
            raise PermissionError(f"自动化测试禁止移动或覆盖真实文件：{arguments[:2]}")


sys.addaudithook(_audit_read_only)


@pytest.fixture(scope="session")
def environment_record() -> dict:
    """读取独立观察样本；缺少本机样本只影响真实环境集成，不跳过普通测试。"""
    evidence = Path(__file__).resolve().parents[1] / "docs/evidence/real-environment.json"
    if not evidence.is_file():
        return {}
    return json.loads(evidence.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def forbid_protected_mutations(environment_record: dict) -> Iterator[None]:
    """全部测试写入仅限临时副本，防线与被测业务实现相互独立。"""
    global _protected_roots, _runtime_protection_active
    _protected_roots = tuple(
        Path(environment_record[key]).resolve()
        for key in ("game_root", "workshop_root", "docs_root")
        if key in environment_record
    )
    _runtime_protection_active = True
    try:
        yield
    finally:
        _runtime_protection_active = False
        _protected_roots = ()


@pytest.fixture
def options_bytes() -> bytes:
    """提供一个含嵌套画质块与 mods 块的最小 CRLF options.set。"""
    return (
        b"{options\r\n"
        b'\t{video\r\n\t\t{antialiasing "8x"}\r\n\t}\r\n'
        b'\t{mods\r\n\t\t"mod_3837938886"\r\n\t}\r\n'
        b"}\r\n"
    )


@pytest.fixture
def isolated_snapshot_root(tmp_path: Path) -> Path:
    """快照测试根目录。"""
    return tmp_path / "snapshots"


@pytest.fixture
def isolated_goh_environment(tmp_path: Path) -> SimpleNamespace:
    """按真实 Steam 与 GoH 层级构造完全隔离的测试环境。"""
    fixtures_root = tmp_path / "fixtures"
    library_root = fixtures_root / "steam-library"
    game_root = library_root / "steamapps" / "common" / "Call to Arms - Gates of Hell"
    docs_root = fixtures_root / "Documents" / "my games" / "gates of hell"
    workshop_root = library_root / "steamapps" / "workshop" / "content" / "400750"
    workshop_mod = workshop_root / "3843004374"
    local_mod = game_root / "mods" / "super_menu"
    profile = docs_root / "profiles" / "offline"
    binaries = game_root / "binaries" / "x64"
    resource = game_root / "resource"
    campaign = profile / "campaign"
    log_dir = docs_root / "log"
    for directory in (
        binaries,
        resource,
        workshop_mod,
        local_mod,
        profile,
        campaign,
        log_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    (local_mod / "mod.info").write_text(
        '{mod {name "Super Menu"}}',
        encoding="utf-8",
    )
    (workshop_mod / "mod.info").write_text(
        '{mod {name "Workshop Fixture"} {minGameVersion "any"}}',
        encoding="utf-8",
    )
    (profile / "options.set").write_bytes(
        b"{options\r\n"
        b'\t{video {antialiasing "8x"}}\r\n'
        b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n'
        b"}\r\n"
    )
    (profile / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')

    pak_path = resource / "gamelogic.pak"
    with zipfile.ZipFile(pak_path, "w") as archive:
        archive.writestr("set/test_fixture.set", b"{fixture value}\r\n")

    sav_path = campaign / "campaign_test.sav"
    status = (
        b"{saveinfo\r\n"
        b"\t{version 9}\r\n"
        b'\t{gameVersion "1.069.0"}\r\n'
        b"\t{mapPoints { {name hq_a} }}\r\n"
        b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n' + '\t{name "测试存档"}\r\n'.encode() + b"}\r\n"
    )
    with zipfile.ZipFile(sav_path, "w") as archive:
        archive.writestr("status", status)

    game_log_path = log_dir / "game.log"
    game_log_path.write_bytes(
        b"CALL TO ARMS - GATES OF HELL - v1.069.0 - standard x64\r\n"
        + "初始化完成\r\n".encode("gb18030")
        + "warning: 测试中文\n".encode()
    )
    return SimpleNamespace(
        root=fixtures_root,
        library_root=library_root,
        game_root=game_root,
        docs_root=docs_root,
        profile=profile,
        options_path=profile / "options.set",
        settings_path=profile / "settings.set",
        local_mod=local_mod,
        workshop_root=workshop_root,
        workshop_mod=workshop_mod,
        pak=pak_path,
        sav=sav_path,
        game_log=game_log_path,
    )


@pytest.fixture
def fake_pak(isolated_goh_environment: SimpleNamespace) -> Path:
    """返回位于标准游戏目录 `resource/` 下的只读 `.pak`。"""
    return isolated_goh_environment.pak


@pytest.fixture
def fake_sav(isolated_goh_environment: SimpleNamespace) -> Path:
    """返回位于当前 Profile `campaign/` 下的 `.sav`。"""
    return isolated_goh_environment.sav


@pytest.fixture
def fake_game_log(isolated_goh_environment: SimpleNamespace) -> Path:
    """返回位于 GoHDocs `log/` 下的混编编码日志。"""
    return isolated_goh_environment.game_log
