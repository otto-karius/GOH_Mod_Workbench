"""安全 Mod 导入的正常、失败与竞态回归测试。"""

from __future__ import annotations

import stat
import tarfile
import zipfile
from dataclasses import FrozenInstanceError
from pathlib import Path

import py7zr
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.exceptions import ArchiveSecurityError, ProcessRunningError
from goh_mm.services import mod_import_service
from goh_mm.services.archive_support import normalized_member_path
from goh_mm.services.catalogue_service import validate_local_mod_directory_name
from goh_mm.services.mod_import_service import (
    ImportConflictError,
    ImportStaleTargetError,
    ImportValidationError,
    ModImportService,
    TargetNameConfirmationRequired,
    UnsupportedArchiveError,
    _safe_target_suggestion,
)


class _Guard:
    def __init__(self, running: bool = False, *, fail_on_call: int | None = None) -> None:
        self.running = running
        self.fail_on_call = fail_on_call
        self.calls = 0

    def ensure_stopped(self) -> None:
        self.calls += 1
        if self.running or self.calls == self.fail_on_call:
            raise ProcessRunningError("call_to_arms.exe", 4321)


def _write_mod(root: Path) -> None:
    root.mkdir(parents=True)
    (root / "mod.info").write_text('{mod {name "安全导入测试"}}', encoding="utf-8")
    resource = root / "resource" / "set"
    resource.mkdir(parents=True)
    (resource / "fixture.set").write_bytes(b"{fixture value}\r\n")


def _zip_mod(tmp_path: Path, *, wrapper: str | None = "包裹目录") -> Path:
    payload = tmp_path / "zip-source"
    _write_mod(payload)
    archive = tmp_path / "fixture.zip"
    prefix = f"{wrapper}/" if wrapper else ""
    with zipfile.ZipFile(archive, "w") as package:
        if wrapper:
            package.writestr(f"{wrapper}/", b"")
        for path in sorted(payload.rglob("*")):
            if path.is_file():
                package.writestr(
                    prefix + path.relative_to(payload).as_posix(),
                    path.read_bytes(),
                )
    return archive


def _tar_mod(tmp_path: Path, *, compression: str = "") -> Path:
    payload = tmp_path / "tar-source"
    _write_mod(payload / "wrapper")
    suffix = ".tar.gz" if compression == "gz" else ".tar"
    archive = tmp_path / f"fixture{suffix}"
    with tarfile.open(archive, f"w:{compression}" if compression else "w") as package:
        package.add(payload / "wrapper", arcname="wrapper")
    return archive


def _seven_zip_mod(tmp_path: Path) -> Path:
    archive = tmp_path / "fixture.7z"
    with py7zr.SevenZipFile(archive, "w") as package:
        package.writestr('{mod {name "7z Mod"}}', "wrapper/mod.info")
        package.writestr(b"{seven zip}\r\n", "wrapper/resource/set/test.set")
        package.writestr(b"", "wrapper/resource/empty.bin")
    return archive


@pytest.fixture
def isolated_import_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    game_root = tmp_path / "game"
    backup_root = tmp_path / "backups"
    source = tmp_path / "source_mod"
    _write_mod(source)
    return game_root, backup_root, source


def test_inspect_folder_is_read_only_and_suggests_valid_name(tmp_path: Path) -> None:
    """普通 inspect 只在系统暂存区读取，并返回合法目标名与完整文件摘要。"""
    game_root = tmp_path / "game"
    backup_root = tmp_path / "backups"
    source = tmp_path / "Super Menu!"
    _write_mod(source)
    service = ModImportService(game_root, backup_root, guard=_Guard())

    preview = service.inspect_source(source, "Super Menu!")

    assert preview.target_name == "super_menu"
    assert preview.target_path == game_root / "mods" / "super_menu"
    assert preview.file_count == 2
    assert {item.relative_path for item in preview.files} == {
        "mod.info",
        "resource/set/fixture.set",
    }
    assert any("建议使用 super_menu" in warning for warning in preview.warnings)
    assert not (game_root / "mods").exists()


@pytest.mark.parametrize(
    "requested_name",
    [
        "Super Menu!",
        "中文模组",
        "bad-name",
        "CON",
        "CON.txt",
        "../escape",
        r"..\escape",
        "",
    ],
)
def test_explicit_unsafe_target_requires_explicit_adoption(
    tmp_path: Path,
    requested_name: str,
) -> None:
    """显式非法名称只作为未确认建议，import 不得静默清洗后安装。"""
    source = tmp_path / "source"
    _write_mod(source)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(source, requested_name)

    assert preview.target_name_confirmed is False
    assert preview.requires_target_name_confirmation
    assert preview.target_name_issue
    assert preview.target_name == normalized_member_path(preview.target_name)
    assert any("明确采用" in warning for warning in preview.warnings)
    with pytest.raises(TargetNameConfirmationRequired, match="明确采用") as caught:
        service.import_mod(source, requested_name)
    assert caught.value.suggested_target_name == preview.target_name
    assert not preview.target_path.exists()


def test_absolute_target_path_is_suggested_but_never_installed_implicitly(
    tmp_path: Path,
) -> None:
    """绝对路径只转为未确认建议，不能作为目标或逃逸 mods 根。"""
    source = tmp_path / "source"
    _write_mod(source)
    requested = str(tmp_path / "absolute-escape")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(source, requested)

    assert preview.target_name_confirmed is False
    assert preview.target_path.parent == tmp_path / "game" / "mods"
    with pytest.raises(TargetNameConfirmationRequired):
        service.import_mod(source, requested)
    assert not (tmp_path / "absolute-escape").exists()


def test_none_default_uses_legal_original_folder_name_without_confirmation(
    tmp_path: Path,
) -> None:
    """None 默认推导优先保留合法原目录名，可直接导入。"""
    source = tmp_path / "safe_mod"
    _write_mod(source)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(source)
    result = service.import_mod(source)

    assert preview.target_name == "safe_mod"
    assert preview.target_name_confirmed is True
    assert not preview.requires_target_name_confirmation
    assert preview.target_name_issue is None
    assert result.target_path == tmp_path / "game" / "mods" / "safe_mod"


def test_none_default_with_invalid_original_folder_requires_confirmation(
    tmp_path: Path,
) -> None:
    """None 推导遇到非法原目录名时不得自动清洗安装。"""
    source = tmp_path / "中文 Mod-name"
    _write_mod(source)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(source)

    assert preview.target_name_confirmed is False
    assert preview.requires_target_name_confirmation
    assert preview.target_name_issue
    with pytest.raises(TargetNameConfirmationRequired, match="明确采用"):
        service.import_mod(source)
    assert not (tmp_path / "game" / "mods" / preview.target_name).exists()


@pytest.mark.parametrize(
    ("wrapper", "expected_name"),
    [
        ("safe_zip", "safe_zip"),
        (None, "safe_archive"),
    ],
)
def test_archive_none_default_uses_legal_wrapper_or_archive_stem(
    tmp_path: Path,
    wrapper: str | None,
    expected_name: str,
) -> None:
    """ZIP 默认名优先合法唯一包裹目录，否则使用合法归档文件名。"""
    archive = _zip_mod(tmp_path, wrapper=wrapper)
    if wrapper is None:
        archive = archive.rename(tmp_path / "safe_archive.zip")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(archive)
    result = service.import_mod(archive)

    assert preview.target_name == expected_name
    assert preview.target_name_confirmed is True
    assert result.target_path == tmp_path / "game" / "mods" / expected_name


def test_passing_preview_suggestion_is_explicit_adoption_and_installs(
    tmp_path: Path,
) -> None:
    """调用方传入预览给出的合法名称后，才视为明确采用并允许安装。"""
    source = tmp_path / "source"
    _write_mod(source)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())
    preview = service.inspect_source(source, "Super Menu!")

    result = service.import_mod(source, preview.target_name)

    assert result.target_path == preview.target_path
    assert result.target_path is not None
    assert (result.target_path / "mod.info").is_file()


def test_import_folder_installs_after_staging(
    isolated_import_env: tuple[Path, Path, Path],
) -> None:
    """文件夹导入在暂存校验完成后安装，并保留其他 Mod。"""
    game_root, backup_root, source = isolated_import_env
    other_mod = game_root / "mods" / "keep_me"
    other_mod.mkdir(parents=True)
    (other_mod / "sentinel").write_bytes(b"unchanged")
    progress: list[tuple[int, int]] = []
    service = ModImportService(game_root, backup_root, guard=_Guard())

    result = service.import_mod(
        source,
        "safe_mod",
        progress=lambda current, total: progress.append((current, total)),
    )

    assert not result.cancelled
    assert result.backup_path is None
    assert result.target_path == game_root / "mods" / "safe_mod"
    assert (result.target_path / "resource" / "set" / "fixture.set").is_file()
    assert (other_mod / "sentinel").read_bytes() == b"unchanged"
    assert progress[-1][0] == progress[-1][1]
    assert not tuple((game_root / "mods").glob(".gohmm-import-*"))


def test_existing_target_requires_explicit_overwrite(
    isolated_import_env: tuple[Path, Path, Path],
) -> None:
    """未显式 overwrite 时既有目标与备份根均保持原样。"""
    game_root, backup_root, source = isolated_import_env
    target = game_root / "mods" / "safe_mod"
    target.mkdir(parents=True)
    (target / "sentinel").write_bytes(b"old")
    service = ModImportService(game_root, backup_root, guard=_Guard())

    with pytest.raises(ImportConflictError):
        service.import_mod(source, "safe_mod")

    assert (target / "sentinel").read_bytes() == b"old"
    assert not backup_root.exists()


def test_overwrite_creates_verified_full_backup(
    isolated_import_env: tuple[Path, Path, Path],
) -> None:
    """显式覆盖前保留完整旧目录，并且只替换单个目标。"""
    game_root, backup_root, source = isolated_import_env
    target = game_root / "mods" / "safe_mod"
    old_source = source.parent / "old_source"
    _write_mod(old_source)
    (old_source / "sentinel").write_bytes(b"old")
    (old_source / "empty_directory").mkdir()
    ModImportService(game_root, backup_root, guard=_Guard()).import_mod(old_source, "safe_mod")
    other_mod = game_root / "mods" / "other"
    other_mod.mkdir()
    (other_mod / "sentinel").write_bytes(b"keep")
    service = ModImportService(game_root, backup_root, guard=_Guard())

    result = service.import_mod(source, "safe_mod", overwrite=True)

    assert result.backup_path is not None
    assert (result.backup_path / "sentinel").read_bytes() == b"old"
    assert (result.backup_path / "empty_directory").is_dir()
    assert not (target / "sentinel").exists()
    assert (target / "mod.info").is_file()
    assert (other_mod / "sentinel").read_bytes() == b"keep"


def test_process_lock_is_checked_after_staging_and_cleans_only_own_staging(
    isolated_import_env: tuple[Path, Path, Path],
) -> None:
    """游戏在暂存完成后运行时不写目标，也不留下本次暂存目录。"""
    game_root, backup_root, source = isolated_import_env
    target = game_root / "mods" / "safe_mod"
    target.mkdir(parents=True)
    (target / "sentinel").write_bytes(b"old")
    guard = _Guard(running=True)
    service = ModImportService(game_root, backup_root, guard=guard)

    with pytest.raises(ProcessRunningError):
        service.import_mod(source, "safe_mod", overwrite=True)

    assert guard.calls == 1
    assert (target / "sentinel").read_bytes() == b"old"
    assert not tuple((game_root / "mods").glob(".gohmm-import-*"))


def test_process_start_after_old_target_isolation_restores_original(
    isolated_import_env: tuple[Path, Path, Path],
) -> None:
    """旧目标隔离后游戏启动时，提交前回滚恢复完整原目标。"""
    game_root, backup_root, source = isolated_import_env
    target = game_root / "mods" / "safe_mod"
    old_source = source.parent / "old_source"
    _write_mod(old_source)
    (old_source / "sentinel").write_bytes(b"old")
    (old_source / "empty_directory").mkdir()
    ModImportService(game_root, backup_root, guard=_Guard()).import_mod(old_source, "safe_mod")
    guard = _Guard(fail_on_call=4)
    service = ModImportService(game_root, backup_root, guard=guard)

    with pytest.raises(ProcessRunningError):
        service.import_mod(source, "safe_mod", overwrite=True)

    assert guard.calls == 4
    assert (target / "sentinel").read_bytes() == b"old"
    assert not tuple((game_root / "mods").glob(".gohmm-old-*"))


def test_external_target_change_during_backup_aborts_commit(
    isolated_import_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """备份期间目标变化必须通过 SHA 状态复查拦截。"""
    game_root, backup_root, source = isolated_import_env
    target = game_root / "mods" / "safe_mod"
    old_source = source.parent / "old_source"
    _write_mod(old_source)
    (old_source / "sentinel").write_bytes(b"old")
    (old_source / "empty_directory").mkdir()
    ModImportService(game_root, backup_root, guard=_Guard()).import_mod(old_source, "safe_mod")
    service = ModImportService(game_root, backup_root, guard=_Guard())
    original_backup = mod_import_service.create_directory_backup

    def backup_then_change(source_path: Path, backup_root_path: Path, **kwargs: object) -> Path:
        result = original_backup(source_path, backup_root_path, **kwargs)
        (target / "external").write_bytes(b"changed")
        return result

    monkeypatch.setattr(mod_import_service, "create_directory_backup", backup_then_change)
    with pytest.raises(ImportStaleTargetError):
        service.import_mod(source, "safe_mod", overwrite=True)

    assert (target / "sentinel").read_bytes() == b"old"
    assert (target / "external").read_bytes() == b"changed"


def test_zip_wrapper_directory_trailing_slash_is_accepted(tmp_path: Path) -> None:
    """ZIP 合法目录尾斜杠不应被误判为非法成员。"""
    game_root = tmp_path / "game"
    archive = _zip_mod(tmp_path)
    service = ModImportService(game_root, tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(archive, "zip_mod")

    assert preview.mod_info_relative_path == "包裹目录/mod.info"
    assert preview.file_count == 2


def test_zip_slip_is_rejected_before_target_changes(tmp_path: Path) -> None:
    """ZIP 路径逃逸在暂存阶段被拦截，既有目标不变。"""
    game_root = tmp_path / "game"
    target = game_root / "mods" / "zip_mod"
    target.mkdir(parents=True)
    (target / "sentinel").write_bytes(b"old")
    archive = tmp_path / "slip.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("../escape/mod.info", '{mod {name "escape"}}')
    service = ModImportService(game_root, tmp_path / "backups", guard=_Guard())

    with pytest.raises(ArchiveSecurityError):
        service.import_mod(archive, "zip_mod", overwrite=True)

    assert (target / "sentinel").read_bytes() == b"old"


def test_zip_symlink_is_rejected(tmp_path: Path) -> None:
    """ZIP Unix symlink 位即使携带普通内容也必须拒绝。"""
    archive = tmp_path / "symlink.zip"
    info = zipfile.ZipInfo("wrapper/link")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("wrapper/mod.info", '{mod {name "link"}}')
        package.writestr(info, b"outside")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    with pytest.raises(ArchiveSecurityError):
        service.inspect_source(archive)


def test_seven_zip_uses_writer_factory_limited_output(tmp_path: Path) -> None:
    """7z 通过 WriterFactory 逐文件输出且能正常定位包裹层。"""
    archive = _seven_zip_mod(tmp_path)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(archive, "seven_mod")
    result = service.import_mod(archive, "seven_mod")

    assert preview.mod_info_relative_path == "wrapper/mod.info"
    assert result.target_path is not None
    assert (result.target_path / "resource" / "set" / "test.set").read_bytes() == (
        b"{seven zip}\r\n"
    )
    assert (result.target_path / "resource" / "empty.bin").read_bytes() == b""


@pytest.mark.parametrize("compression", ["", "gz"])
def test_tar_and_tar_gz_are_streamed_safely(tmp_path: Path, compression: str) -> None:
    """普通 TAR 与 TAR.GZ 均支持唯一包裹层。"""
    archive = _tar_mod(tmp_path, compression=compression)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(archive, "tar_mod")

    assert preview.archive_kind in {"tar", "tar.gz"}
    assert preview.mod_info_relative_path == "wrapper/mod.info"


@pytest.mark.parametrize("member_type", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE])
def test_tar_links_and_devices_are_rejected(tmp_path: Path, member_type: bytes) -> None:
    """TAR 符号链接、硬链接与设备成员在写文件前拒绝。"""
    archive = tmp_path / "special.tar"
    with tarfile.open(archive, "w") as package:
        info = tarfile.TarInfo("wrapper/link")
        info.type = member_type
        info.linkname = "outside"
        package.addfile(info)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    with pytest.raises(ArchiveSecurityError):
        service.inspect_source(archive)


def test_multiple_mod_roots_are_not_silently_selected(tmp_path: Path) -> None:
    """根层与包裹层或两个包裹层同时含 mod.info 时必须拒绝。"""
    source = tmp_path / "multiple"
    _write_mod(source)
    _write_mod(source / "another")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    with pytest.raises(ImportValidationError, match="多个可能的 Mod 根"):
        service.inspect_source(source)


def test_deeper_nested_mod_info_is_not_guessed(tmp_path: Path) -> None:
    """超过唯一一层包裹的 mod.info 不会被私自选中。"""
    source = tmp_path / "nested"
    _write_mod(source / "outer" / "inner")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    with pytest.raises(ImportValidationError, match="唯一一层"):
        service.inspect_source(source)


def test_cancel_returns_clean_result_and_removes_only_own_staging(tmp_path: Path) -> None:
    """取消只清理本次暂存，不碰 mods 根内其他目录。"""
    game_root = tmp_path / "game"
    source = tmp_path / "source"
    _write_mod(source)
    keep = game_root / "mods" / "keep"
    keep.mkdir(parents=True)
    (keep / "sentinel").write_bytes(b"keep")
    service = ModImportService(game_root, tmp_path / "backups", guard=_Guard())

    result = service.import_mod(source, "cancelled", cancel=lambda: True)

    assert result.cancelled
    assert result.target_path is None
    assert (keep / "sentinel").read_bytes() == b"keep"
    assert not (game_root / "mods" / "cancelled").exists()
    assert not tuple((game_root / "mods").glob(".gohmm-import-*"))


def test_archive_size_limit_is_enforced_before_install(tmp_path: Path) -> None:
    """超量归档在预检阶段拒绝且不创建目标。"""
    archive = _zip_mod(tmp_path)
    service = ModImportService(
        tmp_path / "game",
        tmp_path / "backups",
        guard=_Guard(),
        max_total_bytes=8,
    )

    with pytest.raises(ArchiveSecurityError, match="总大小"):
        service.inspect_source(archive, "limited")

    assert not (tmp_path / "game" / "mods" / "limited").exists()


def test_rar_without_backend_has_clear_chinese_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未安装 7-Zip/UnRAR 时给出可执行的离线指引。"""
    archive = tmp_path / "fixture.rar"
    archive.write_bytes(b"not-a-real-rar")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())
    monkeypatch.setattr(service, "_detect_rar_backend", lambda: None)

    with pytest.raises(UnsupportedArchiveError, match="未检测到 7-Zip 或 UnRAR"):
        service.inspect_source(archive)


def test_rar_batch_shim_resolves_to_controlled_real_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单行 `%*` 转发 shim 应解析为真实 EXE，避免 Windows 自动启动 cmd.exe。"""
    real_executable = tmp_path / "7z.exe"
    real_executable.write_bytes(b"fixture")
    shim = tmp_path / "7z.cmd"
    shim.write_text(f'"{real_executable}" %*\r\n', encoding="utf-8")
    monkeypatch.setattr(
        mod_import_service.shutil,
        "which",
        lambda name: str(shim) if name == "7z" else None,
    )
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    backend = service._detect_rar_backend()

    assert backend is not None
    assert backend.kind == "7z"
    assert backend.executable == real_executable


def test_rar_complex_batch_shim_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多行或含命令链的 shim 不得交给 Windows batch 解释器。"""
    shim = tmp_path / "7z.cmd"
    shim.write_text("@echo off\r\necho unsafe & exit /b 1\r\n", encoding="utf-8")
    monkeypatch.setattr(
        mod_import_service.shutil,
        "which",
        lambda name: str(shim) if name == "7z" else None,
    )
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    with pytest.raises(UnsupportedArchiveError, match="shim"):
        service._detect_rar_backend()


def test_rar_seven_zip_listing_parses_files_and_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """7-Zip 机器清单中的普通文件、目录和大小被严格解析。"""
    archive = tmp_path / "fixture.rar"
    archive.write_bytes(b"fixture")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())
    listing = (
        b"Path = wrapper\n"
        b"Size = 0\n"
        b"Attributes = D\n"
        b"Folder = +\n"
        b"\n"
        b"Path = wrapper/mod.info\n"
        b"Size = 21\n"
        b"Attributes = A\n"
        b"Folder = -\n"
        b"\n"
    )
    monkeypatch.setattr(service, "_run_listing_command", lambda _command: listing)

    members = service._list_rar_with_7z(archive, Path("7z.exe"))

    assert members == (
        ("wrapper", True, 0),
        ("wrapper/mod.info", False, 21),
    )


@pytest.mark.parametrize(
    "listing",
    [
        b"Path = wrapper/link\nSize = 1\nAttributes = L\nFolder = -\n\n",
        (b"Path = wrapper/link\nSize = 1\nAttributes = A\nSymbolic Link = outside\nFolder = -\n\n"),
    ],
)
def test_rar_seven_zip_listing_rejects_link_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listing: bytes,
) -> None:
    """7-Zip 清单中的符号链接属性或目标字段必须在解压前拒绝。"""
    archive = tmp_path / "fixture.rar"
    archive.write_bytes(b"fixture")
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())
    monkeypatch.setattr(service, "_run_listing_command", lambda _command: listing)

    with pytest.raises(ArchiveSecurityError, match="链接"):
        service._list_rar_with_7z(archive, Path("7z.exe"))


def test_source_folder_reparse_point_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源目录 reparse point 即使目录枚举可用也必须拒绝。"""
    source = tmp_path / "source"
    _write_mod(source)
    linked = source / "resource" / "set" / "fixture.set"
    monkeypatch.setattr(
        mod_import_service,
        "is_link_or_reparse",
        lambda path: path == linked,
    )
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    with pytest.raises(ArchiveSecurityError, match="链接或 reparse point"):
        service.inspect_source(source)


def test_import_models_are_frozen(tmp_path: Path) -> None:
    """预览结果不能被调用方原地修改。"""
    game_root = tmp_path / "game"
    source = tmp_path / "source"
    _write_mod(source)
    preview = ModImportService(
        game_root,
        tmp_path / "backups",
        guard=_Guard(),
    ).inspect_source(source, "frozen")

    with pytest.raises(FrozenInstanceError):
        preview.target_name = "changed"  # type: ignore[misc]


def test_reserved_win32_target_name_is_safely_suggested(tmp_path: Path) -> None:
    """CON 等设备名即使符合 ASCII 字符集，也不得成为实际目标。"""
    source = tmp_path / "source"
    _write_mod(source)
    service = ModImportService(tmp_path / "game", tmp_path / "backups", guard=_Guard())

    preview = service.inspect_source(source, "CON")

    assert preview.target_name == "con_mod"
    assert any("GEM2/Win32" in warning for warning in preview.warnings)


@given(st.text(max_size=80))
@settings(max_examples=250, deadline=None)
def test_target_name_suggestion_always_produces_safe_basename(raw_name: str) -> None:
    """任意名称建议都满足单层 GEM2 与 Win32 basename 不变量。"""
    candidate = _safe_target_suggestion(raw_name)

    assert normalized_member_path(candidate) == candidate
    valid, issue = validate_local_mod_directory_name(candidate)
    assert valid, issue


def test_import_source_cannot_be_target_or_inside_target(tmp_path: Path) -> None:
    """源码与导入目标互为祖先时拒绝，避免覆盖自身来源。"""
    game_root = tmp_path / "game"
    target = game_root / "mods" / "safe_mod"
    _write_mod(target)
    service = ModImportService(game_root, tmp_path / "backups", guard=_Guard())

    with pytest.raises(ImportValidationError, match="互为祖先"):
        service.import_mod(target, "safe_mod", overwrite=True)

    assert (target / "mod.info").is_file()


def test_backup_root_inside_game_mods_is_rejected(tmp_path: Path) -> None:
    """备份根不得进入游戏会扫描的 mods 根。"""
    game_root = tmp_path / "game"
    source = tmp_path / "source"
    _write_mod(source)
    service = ModImportService(
        game_root,
        game_root / "mods" / "backups",
        guard=_Guard(),
    )

    with pytest.raises(ImportValidationError, match="备份根"):
        service.import_mod(source, "safe_mod")


def test_unowned_target_cannot_be_adopted(isolated_import_env):
    game, backups, source = isolated_import_env
    dest = game / "mods" / "external"
    _write_mod(dest)
    service = ModImportService(game, backups, guard=_Guard())
    with pytest.raises(ImportConflictError):
        service.import_mod(source, "external", overwrite=True)
    assert (dest / "mod.info").is_file()
    assert not backups.exists()


def test_managed_target_drift_and_reserved_patch(isolated_import_env):
    game, backups, source = isolated_import_env
    service = ModImportService(game, backups, guard=_Guard())
    with pytest.raises(ImportValidationError):
        service.import_mod(source, "zz_workbench_patch")
    result = service.import_mod(source, "local")
    (result.target_path / "added").write_bytes(b"user")
    with pytest.raises(ImportStaleTargetError):
        service.import_mod(source, "local", overwrite=True)
    assert (result.target_path / "added").read_bytes() == b"user"
    (source / ".workbench-patch.json").write_bytes(b"{}")
    with pytest.raises(ImportValidationError):
        service.import_mod(source, "other")


def test_receipt_failure_rolls_back(isolated_import_env, monkeypatch):
    game, backups, source = isolated_import_env
    service = ModImportService(game, backups, guard=_Guard())
    target = service.import_mod(source, "local").target_path
    (source / "new").write_bytes(b"new")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(mod_import_service, "atomic_write_json", fail)
    with pytest.raises(OSError, match="disk full"):
        service.import_mod(source, "local", overwrite=True)
    assert not (target / "new").exists()
    assert (target / "mod.info").is_file()
    assert not tuple(target.parent.glob(".gohmm-old-*"))
