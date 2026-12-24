"""主 Agent 对导入、源码同步与真实本机 RAR 后端的独立验收。"""

from __future__ import annotations

import hashlib
import re
import shutil
import struct
import zipfile
import zlib
from pathlib import Path

import pytest

from goh_mm.core.exceptions import ArchiveSecurityError, GohMMError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.mod_import_service import ImportConflictError, ModImportService

_MOD_INFO = b'{mod {name "Review Fixture"} {minGameVersion "any"}}'


def _write_mod(root: Path, content: bytes) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "mod.info").write_bytes(_MOD_INFO)
    (root / "resource" / "set").mkdir(parents=True, exist_ok=True)
    (root / "resource/set/review.inc").write_bytes(content)
    return root


def _available_seven_zip_exe() -> Path | None:
    """仅读本机注册到 PATH 的静态 shim，不执行或解释批处理文本。"""
    found = shutil.which("7z.exe") or shutil.which("7z")
    if found is None:
        return None
    path = Path(found)
    if path.suffix.lower() == ".exe":
        return path
    if path.suffix.lower() in {".cmd", ".bat"}:
        match = re.fullmatch(r'\s*"([^"\r\n]+\.exe)"\s+%\*\s*', path.read_text(encoding="utf-8"))
        if match and Path(match.group(1)).is_file():
            return Path(match.group(1))
    return None


def _vint(value: int) -> bytes:
    """按 RARLAB 公开格式编码测试用变长无符号整数。"""
    output = bytearray()
    while True:
        part = value & 0x7F
        value >>= 7
        output.append(part | (0x80 if value else 0))
        if not value:
            return bytes(output)


def _rar_block(kind: int, flags: int, body: bytes, data: bytes = b"", extra: bytes = b"") -> bytes:
    """写入带正确 CRC32 的 RAR5 store 块，不实现任何压缩算法。"""
    header = _vint(kind) + _vint(flags)
    if flags & 1:
        header += _vint(len(extra))
    if flags & 2:
        header += _vint(len(data))
    header += body + extra
    sized = _vint(len(header)) + header
    return struct.pack("<I", zlib.crc32(sized)) + sized + data


def _write_stored_rar(path: Path, files: dict[str, bytes]) -> None:
    """使用自有微型文本生成 RARLAB 官方格式样本，避免下载第三方 Mod。"""
    # 格式事实来源：https://www.rarlab.com/technote.htm，采用 Windows Host OS、Store 与 CRC32。
    output = b"Rar!\x1a\x07\x01\x00" + _rar_block(1, 0, _vint(0))
    for name, data in files.items():
        encoded_name = name.encode("utf-8")
        file_body = (
            _vint(4)
            + _vint(len(data))
            + _vint(0x20)
            + struct.pack("<I", zlib.crc32(data))
            + _vint(0)
            + _vint(0)
            + _vint(len(encoded_name))
            + encoded_name
        )
        output += _rar_block(2, 2, file_body, data)
    path.write_bytes(output + _rar_block(5, 0, _vint(0)))


def test_zip_preview_is_read_only_and_confirmed_replacement_has_complete_backup(
    tmp_path: Path,
) -> None:
    """预检不安装；确认覆盖后旧目标完整备份，其他 Mod 与导入源不变。"""
    game = tmp_path / "game"
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("outer/mod.info", _MOD_INFO)
        output.writestr("outer/resource/set/review.inc", b"new")
    original_archive = hashlib.sha256(archive.read_bytes()).hexdigest()
    service = ModImportService(
        game, tmp_path / "backups", guard=ProcessGuard(process_probe=lambda: ())
    )
    preview = service.inspect_source(archive, "review")
    assert preview.file_count == 2
    assert not (game / "mods").exists()
    previous = _write_mod(tmp_path / "previous", b"old")
    (previous / "old_only.txt").write_bytes(b"old only")
    target = service.import_mod(previous, "review").target_path
    assert target is not None
    sibling = _write_mod(game / "mods/keep", b"unrelated")
    with pytest.raises(ImportConflictError):
        service.import_mod(archive, "review")
    assert (target / "resource/set/review.inc").read_bytes() == b"old"
    result = service.import_mod(archive, "review", overwrite=True)
    assert not result.cancelled
    assert result.backup_path is not None
    assert (target / "resource/set/review.inc").read_bytes() == b"new"
    assert not (target / "old_only.txt").exists()
    old_copies = list(result.backup_path.rglob("old_only.txt"))
    assert len(old_copies) == 1
    assert old_copies[0].read_bytes() == b"old only"
    assert (sibling / "resource/set/review.inc").read_bytes() == b"unrelated"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == original_archive


@pytest.mark.parametrize(
    "requested", ["Bad Name", "bad-name", "中文", "../escape", "CON", "  review  "]
)
def test_illegal_import_name_requires_explicit_adoption_of_the_preview_suggestion(
    tmp_path: Path, requested: str
) -> None:
    """只给建议不等于已获用户采用，非法名称必须拒绝直装，再由明确合法名提交。"""
    source = _write_mod(tmp_path / "source", b"read only")
    game = tmp_path / "game"
    service = ModImportService(
        game, tmp_path / "backups", guard=ProcessGuard(process_probe=lambda: ())
    )
    preview = service.inspect_source(source, requested)
    assert preview.target_name != requested
    assert not preview.target_path.exists()
    with pytest.raises(GohMMError, match=r"名称|目录|采用|确认"):
        service.import_mod(source, requested)
    assert not preview.target_path.exists()
    assert (source / "resource/set/review.inc").read_bytes() == b"read only"
    result = service.import_mod(source, preview.target_name)
    assert not result.cancelled
    assert result.target_path == preview.target_path
    assert (preview.target_path / "resource/set/review.inc").read_bytes() == b"read only"


def test_real_seven_zip_extracts_self_generated_rar5_without_touching_originals(
    tmp_path: Path,
) -> None:
    """本机真实 7-Zip 需能读取官方 store 格式微型 RAR，并只安装到临时游戏副本。"""
    executable = _available_seven_zip_exe()
    if executable is None:
        pytest.skip("未检测到真实 7-Zip exe，RAR 为有后端时启用的条件功能。")
    archive = tmp_path / "review.rar"
    files = {"mod.info": _MOD_INFO, "resource/set/review.inc": b"rar payload"}
    _write_stored_rar(archive, files)
    original = archive.read_bytes()
    service = ModImportService(
        tmp_path / "game",
        tmp_path / "backups",
        guard=ProcessGuard(process_probe=lambda: ()),
        rar_backend=executable,
    )
    preview = service.inspect_source(archive, "review")
    assert preview.file_count == 2
    result = service.import_mod(archive, "review")
    assert result.target_path is not None
    for relative, data in files.items():
        assert (result.target_path / relative).read_bytes() == data
    assert archive.read_bytes() == original


def test_auto_rar_backend_handles_shell_metacharacters_as_literal_filename(tmp_path: Path) -> None:
    """批处理 shim 不能解释文件名中的 &，无害 echo 标记仅作为参数边界探针。"""
    if _available_seven_zip_exe() is None:
        pytest.skip("没有可实际验证的本机 RAR 后端。")
    archive = tmp_path / "review&echo.GOH_WORKBENCH_ARG_PROBE&x.rar"
    _write_stored_rar(archive, {"mod.info": _MOD_INFO})
    service = ModImportService(
        tmp_path / "game", tmp_path / "backups", guard=ProcessGuard(process_probe=lambda: ())
    )
    preview = service.inspect_source(archive, "review")
    assert preview.file_count == 1
    assert preview.mod_name == "Review Fixture"


def test_real_rar5_redirection_record_is_rejected_before_install(tmp_path: Path) -> None:
    """实际 7-Zip 解析出的 RAR5 Windows symlink 元数据必须被拒绝。"""
    executable = _available_seven_zip_exe()
    if executable is None:
        pytest.skip("未检测到真实 RAR 后端。")
    archive = tmp_path / "redirection.rar"
    _write_stored_rar(archive, {"mod.info": _MOD_INFO})
    existing = archive.read_bytes()
    end = _rar_block(5, 0, _vint(0))
    name = b"resource/jump"
    link_target = b"../../outside.txt"
    redirection_body = _vint(5) + _vint(2) + _vint(0) + _vint(len(link_target)) + link_target
    extra = _vint(len(redirection_body)) + redirection_body
    file_body = (
        _vint(4)
        + _vint(0)
        + _vint(0x20)
        + struct.pack("<I", 0)
        + _vint(0)
        + _vint(0)
        + _vint(len(name))
        + name
    )
    archive.write_bytes(existing[: -len(end)] + _rar_block(2, 3, file_body, extra=extra) + end)
    game = tmp_path / "game"
    service = ModImportService(
        game,
        tmp_path / "backups",
        guard=ProcessGuard(process_probe=lambda: ()),
        rar_backend=executable,
    )
    with pytest.raises(ArchiveSecurityError):
        service.inspect_source(archive, "review")
    assert not (game / "mods").exists()
    assert not (tmp_path / "outside.txt").exists()
