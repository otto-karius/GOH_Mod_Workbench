"""文件夹与归档的安全预检、隔离暂存和带备份导入。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO, Literal

import py7zr
from py7zr import Py7zIO, WriterFactory

from goh_mm.core.exceptions import ArchiveSecurityError, GohMMError
from goh_mm.core.external_process import popen_external, run_external
from goh_mm.core.fs_utils import (
    atomic_write_json,
    decode_bytes_safely,
    safe_extract_zip,
    safe_join,
)
from goh_mm.core.gem_markup import strip_gem_markup
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.archive_support import (
    OperationCancelledError,
    assert_no_link_components,
    copy_stream_limited,
    create_directory_backup,
    create_safe_directory,
    directory_file_manifest,
    is_link_or_reparse,
    manifest_hash,
    new_staging_directory,
    normalized_member_path,
    open_safe_new_file,
    unique_quarantine_path,
    validate_member_set,
)
from goh_mm.services.catalogue_service import (
    parse_mod_info,
    suggest_valid_mod_folder_name,
    validate_local_mod_directory_name,
)
from goh_mm.services.workbench_models import (
    ArchiveKind,
    FileDigest,
    ImportFile,
    ImportPreview,
    ImportResult,
)

ProgressCallback = Callable[[int, int], None]
CancelCallback = Callable[[], bool]

_ARCHIVE_LIMIT_BYTES = 20 * 1024**3
_ARCHIVE_LIMIT_MEMBERS = 200_000
_COMMAND_TIMEOUT_SECONDS = 300
_CREATE_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
_MAX_SHIM_BYTES = 16 * 1024
_BATCH_SUFFIXES = frozenset({".bat", ".cmd"})
_BATCH_BARE_PATH_FORBIDDEN = frozenset('"<>&|^\r\n\t ')
_RAR_COMMON_7Z_PATHS = (
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "7-Zip" / "7z.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "7-Zip" / "7z.exe",
)
_RAR_COMMON_UNRAR_PATHS = (
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "WinRAR" / "UnRAR.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "WinRAR" / "UnRAR.exe",
)


class ModImportError(GohMMError):
    """模组导入失败的基础异常。"""


class UnsupportedArchiveError(ModImportError):
    """归档格式受支持但当前缺少安全后端。"""


class ImportValidationError(ModImportError):
    """源目录或归档无法定位唯一合法 Mod。"""


class TargetNameConfirmationRequired(ImportValidationError):
    """已提供安全建议，但调用方尚未明确采用。"""

    def __init__(
        self,
        suggested_target_name: str,
        issue: str,
    ) -> None:
        self.suggested_target_name = suggested_target_name
        self.issue = issue
        super().__init__(
            f"目标目录名尚未明确采用：{issue} "
            f"预览建议使用 {suggested_target_name!r}；"
            f"请将 target_name 明确设为 {suggested_target_name!r} 后重试。"
        )


class ImportConflictError(ModImportError):
    """目标已存在且调用方未明确允许覆盖。"""


class ImportCancelledError(ModImportError):
    """导入在完成提交前被调用方取消。"""


class ImportStaleTargetError(ModImportError):
    """暂存或备份期间目标被外部程序修改。"""


@dataclass(frozen=True, slots=True)
class _RarBackend:
    kind: Literal["7z", "unrar"]
    executable: Path

    def __post_init__(self) -> None:
        if self.executable.suffix.casefold() != ".exe":
            raise UnsupportedArchiveError("RAR 后端必须直接指向 .exe，不能执行 batch shim。")


def _resolve_single_line_batch_shim(shim_path: Path) -> Path:
    """只解析 `"absolute\\tool.exe" %*` 这一种可控 batch 转发形式。"""
    if is_link_or_reparse(shim_path):
        raise UnsupportedArchiveError("RAR 后端 batch shim 不能是链接或 reparse point。")
    try:
        if shim_path.stat().st_size > _MAX_SHIM_BYTES:
            raise UnsupportedArchiveError("RAR 后端 batch shim 超过安全大小上限。")
        text = decode_bytes_safely(shim_path.read_bytes(), strip_utf8_bom=True)
    except OSError as exc:
        raise UnsupportedArchiveError(f"无法读取 RAR 后端 batch shim：{shim_path}") from exc

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        raise UnsupportedArchiveError(
            "RAR 后端 batch shim 必须是单行转发脚本；"
            "复杂脚本不会被启动，请选择实际的 7z.exe 或 UnRAR.exe。"
        )
    line = lines[0]
    if not line.casefold().endswith("%*"):
        raise UnsupportedArchiveError("RAR 后端 batch shim 必须以 %* 结尾，只允许转发全部参数。")
    executable_text = line[:-2].rstrip()
    if executable_text.startswith('"'):
        if executable_text.count('"') != 2 or not executable_text.endswith('"'):
            raise UnsupportedArchiveError("RAR 后端 batch shim 的 EXE 路径引号或附加命令不合法。")
        executable_text = executable_text[1:-1]
    elif any(character in _BATCH_BARE_PATH_FORBIDDEN for character in executable_text):
        raise UnsupportedArchiveError("RAR 后端 batch shim 的未引用 EXE 路径含空格或命令元字符。")
    if (
        not executable_text
        or "%" in executable_text
        or "!" in executable_text
        or any(ord(character) < 32 for character in executable_text)
    ):
        raise UnsupportedArchiveError(
            "RAR 后端 batch shim 的 EXE 路径含变量或控制字符，已拒绝执行。"
        )
    executable = Path(executable_text)
    if not executable.is_absolute() or executable.suffix.casefold() != ".exe":
        raise UnsupportedArchiveError("RAR 后端 batch shim 必须指向绝对路径的真实 .exe。")
    try:
        resolved = executable.resolve(strict=True)
    except OSError as exc:
        raise UnsupportedArchiveError(
            f"RAR 后端 batch shim 指向的 EXE 不存在：{executable}"
        ) from exc
    if not resolved.is_file():
        raise UnsupportedArchiveError(f"RAR 后端 batch shim 目标不是文件：{resolved}")
    return resolved


def _resolve_backend_executable(path: Path) -> Path:
    """只返回可直接 CreateProcess 的 EXE，拒绝把 batch 交给 cmd 解释。"""
    candidate = path.expanduser()
    suffix = candidate.suffix.casefold()
    if suffix in _BATCH_SUFFIXES:
        return _resolve_single_line_batch_shim(candidate)
    if suffix != ".exe":
        raise UnsupportedArchiveError(
            'RAR 后端只允许实际 .exe，或单行 `"absolute\\tool.exe" %*` shim。'
        )
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise UnsupportedArchiveError(f"RAR 后端不存在：{candidate}") from exc
    if not resolved.is_file():
        raise UnsupportedArchiveError(f"RAR 后端不是普通文件：{resolved}")
    return resolved


@dataclass(slots=True)
class _WriteBudget:
    declared_total: int
    maximum: int
    actual_total: int = 0
    progress: ProgressCallback | None = None
    cancel: CancelCallback | None = None

    def add(self, amount: int) -> None:
        if self.cancel is not None and self.cancel():
            raise ImportCancelledError("导入已由调用方取消。")
        self.actual_total += amount
        if self.actual_total > self.maximum:
            raise ArchiveSecurityError(f"实际解压总大小超过安全上限 {self.maximum} 字节。")
        if self.progress is not None:
            self.progress(
                min(self.actual_total, self.declared_total),
                self.declared_total,
            )


class _SafeSevenZipWriter(Py7zIO):
    """把 py7zr 单成员输出直接限制在预检后的暂存路径。"""

    def __init__(self, target: Path, budget: _WriteBudget, maximum_file_size: int) -> None:
        self._target = target
        self._budget = budget
        self._maximum_file_size = maximum_file_size
        self._stream: IO[bytes] = target.open("xb")
        self._size = 0
        self._closed = False

    def write(self, s: bytes | bytearray) -> int:
        if self._closed:
            raise ArchiveSecurityError("7z 输出流在关闭后仍收到写入。")
        self._size += len(s)
        if self._size > self._maximum_file_size:
            raise ArchiveSecurityError(f"7z 成员超过声明大小或安全上限：{self._target}")
        self._budget.add(len(s))
        return self._stream.write(s)

    def read(self, size: int | None = None) -> bytes:
        raise io_unsupported("7z 路径写入器不支持回读。")

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._stream.seek(offset, whence)

    def flush(self) -> None:
        self._stream.flush()

    def size(self) -> int:
        return self._size

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stream.flush()
        os.fsync(self._stream.fileno())
        self._stream.close()


class _SafeSevenZipWriterFactory(WriterFactory):
    """为 py7zr 1.1.4 的公开 WriterFactory 提供逐文件安全输出。"""

    def __init__(
        self,
        destination: Path,
        members: Sequence[tuple[str, bool, int]],
        budget: _WriteBudget,
    ) -> None:
        self._destination = destination.resolve()
        self._members = {
            safe_join(destination, relative_path).resolve().as_posix().casefold(): size
            for relative_path, is_directory, size in members
            if not is_directory
        }
        self._budget = budget
        self.products: dict[str, _SafeSevenZipWriter] = {}

    def create(self, filename: str) -> Py7zIO:
        resolved = Path(filename).resolve()
        try:
            relative_key = resolved.as_posix().casefold()
        except (OSError, ValueError) as exc:
            raise ArchiveSecurityError(f"7z 输出路径无法解析：{filename}") from exc
        if relative_key not in self._members:
            raise ArchiveSecurityError(f"7z 输出路径不在预检成员清单中：{filename}")
        try:
            resolved.relative_to(self._destination)
        except ValueError as exc:
            raise ArchiveSecurityError(f"7z 输出路径逃逸暂存目录：{filename}") from exc
        assert_no_link_components(resolved.parent)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        assert_no_link_components(resolved.parent)
        writer = _SafeSevenZipWriter(resolved, self._budget, self._members[relative_key])
        self.products[relative_key] = writer
        return writer


def io_unsupported(message: str) -> OSError:
    """构造只读/流式输出器不支持操作的明确错误。"""
    return OSError(message)


def _archive_kind(source: Path) -> ArchiveKind:
    folded = source.name.casefold()
    if source.is_dir():
        return "folder"
    if folded.endswith(".zip"):
        return "zip"
    if folded.endswith(".7z"):
        return "7z"
    if folded.endswith(".tar.gz"):
        return "tar.gz"
    if folded.endswith(".tgz"):
        return "tgz"
    if folded.endswith(".tar"):
        return "tar"
    if folded.endswith(".rar"):
        return "rar"
    raise UnsupportedArchiveError(
        "不支持的导入源；请选择文件夹、ZIP、7z、TAR、TAR.GZ、TGZ 或已启用安全后端的 RAR。"
    )


def _check_cancel(cancel: CancelCallback | None) -> None:
    if cancel is not None and cancel():
        raise ImportCancelledError("导入已由调用方取消。")


def _source_stem(source: Path) -> str:
    folded = source.name.casefold()
    for suffix in (".tar.gz", ".tgz", ".tar", ".rar", ".7z", ".zip"):
        if folded.endswith(suffix):
            return source.name[: -len(suffix)]
    return source.stem


def _safe_target_suggestion(raw_name: str) -> str:
    """在现有建议器结果上继续避开 Win32 设备名与尾点别名。"""
    candidate = suggest_valid_mod_folder_name(raw_name)
    for _attempt in range(100):
        try:
            normalized_member_path(candidate)
            valid, _issue = validate_local_mod_directory_name(candidate)
        except ArchiveSecurityError:
            valid = False
        if valid:
            return candidate
        stem, separator, suffix = candidate.partition(".")
        candidate = f"{stem}_mod{separator}{suffix}" if separator else f"{candidate}_mod"
    raise ImportValidationError("无法生成安全的 Mod 目标目录名。")


def _valid_target_basename(value: str) -> bool:
    """目标名必须是一层合法 basename，并同时满足 GEM2 与 Win32 规则。"""
    if not value or "/" in value or "\\" in value or value in {".", ".."}:
        return False
    try:
        normalized_member_path(value)
    except ArchiveSecurityError:
        return False
    valid, _issue = validate_local_mod_directory_name(value)
    return valid


@dataclass(frozen=True, slots=True)
class _TargetNameResolution:
    requested_name: str | None
    target_name: str
    confirmed: bool
    issue: str | None


def _default_target_candidate(
    source: Path,
    *,
    payload_root: Path | None,
    mod_root: Path | None,
    display_name: str,
) -> str:
    """优先保留源文件夹或归档唯一包裹目录的合法原名。"""
    if source.is_dir():
        candidate = source.name
    elif mod_root is not None and payload_root is not None and mod_root != payload_root:
        candidate = mod_root.name
    else:
        candidate = _source_stem(source)
    return candidate or display_name or "mod"


def _resolve_target_name(
    source: Path,
    *,
    payload_root: Path | None,
    mod_root: Path | None,
    display_name: str,
    target_name: str | None,
) -> _TargetNameResolution:
    """解析目标名并区分已确认合法名与仍需采用的清洗建议。"""
    default_candidate = _default_target_candidate(
        source,
        payload_root=payload_root,
        mod_root=mod_root,
        display_name=display_name,
    )
    if target_name is None:
        if _valid_target_basename(default_candidate):
            return _TargetNameResolution(None, default_candidate, True, None)
        issue = f"默认推导的原目录名 {default_candidate!r} 不是安全的单层 GEM2/Win32 basename。"
        return _TargetNameResolution(
            None,
            _safe_target_suggestion(default_candidate),
            False,
            issue,
        )

    if _valid_target_basename(target_name):
        return _TargetNameResolution(target_name, target_name, True, None)
    issue = f"显式目标名 {target_name!r} 不是安全的单层 GEM2/Win32 basename。"
    return _TargetNameResolution(
        target_name,
        _safe_target_suggestion(target_name or default_candidate),
        False,
        issue,
    )


class ManagedModTransactionPipeline:
    """One same-volume commit path. A receipt outside the game binds each owned tree."""

    _lock = threading.RLock()
    PATCH = "zz_workbench_patch"
    MARKER = ".workbench-patch.json"

    def __init__(self, game: Path, mods: Path, backups: Path, guard: ProcessGuard) -> None:
        self.game = game
        self.mods = mods
        self.backups = backups
        self.guard = guard

    def _check_roots(self) -> None:
        assert_no_link_components(self.mods)
        assert_no_link_components(self.backups)
        if self.mods.resolve() != (
            self.game / "mods"
        ).resolve() or self.backups.resolve().is_relative_to(self.game.resolve()):
            raise ImportValidationError("仅允许写入游戏 mods 下的托管目录，备份须位于游戏外。")

    def stage(self) -> Path:
        self._check_roots()
        self.guard.ensure_stopped()
        return new_staging_directory(self.mods, prefix=".gohmm-import-")

    def _receipt(self, target: Path) -> Path:
        key = hashlib.sha256(str(target.resolve()).casefold().encode()).hexdigest()
        return self.backups / "ownership" / (key + ".json")

    def _state(self, target: Path) -> dict[str, object]:
        assert_no_link_components(target)
        files = directory_file_manifest(target)
        directories = sorted(
            p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_dir()
        )
        stat = target.stat()
        return {
            "managed_by": "GOH_Mod_Workbench",
            "directory": target.name,
            "identity": [stat.st_dev, stat.st_ino],
            "manifest": manifest_hash(files),
            "directories": directories,
        }

    def _owned(self, target: Path) -> dict[str, object]:
        receipt = self._receipt(target)
        assert_no_link_components(receipt)
        try:
            owner = json.loads(receipt.read_bytes())
        except (OSError, ValueError) as exc:
            raise ImportConflictError("没有可信的工作台归属记录，拒绝覆盖。") from exc
        actual = self._state(target)
        if owner != actual:
            raise ImportStaleTargetError("目标与安装时的归属或内容不一致，拒绝覆盖。")
        return actual

    def _verify_patch(self, folder: Path) -> None:
        assert_no_link_components(folder / self.MARKER)
        try:
            marker = json.loads((folder / self.MARKER).read_bytes())
            if (
                not isinstance(marker, dict)
                or marker.get("managed_by") != "GOH_Mod_Workbench"
                or marker.get("patch_id") != self.PATCH
                or type(marker.get("schema_version")) is not int
                or marker["schema_version"] != 1
            ):
                raise ValueError("owner")
            if not isinstance(marker["profile_id"], str) or not marker["profile_id"].strip():
                raise ValueError("profile")
            datetime.fromisoformat(marker["generated_at"])
            if not re.fullmatch("[a-f0-9]{64}", marker["source_snapshot_sha256"]):
                raise ValueError("source")
            files = {
                f.relative_path: f.sha256
                for f in directory_file_manifest(folder)
                if f.relative_path not in {self.MARKER, "mod.info"}
            }
            if (
                not (folder / "mod.info").is_file()
                or not isinstance(marker["entries"], list)
                or not marker["entries"]
            ):
                raise ValueError("entries")
            for item in marker["entries"]:
                path = normalized_member_path(item["vfs_path"])
                rel = path if path.startswith("localizations/") else "resource/" + path
                if (
                    not item["origin_kind"]
                    or not isinstance(item["inputs"], list)
                    or not item["inputs"]
                    or files.pop(rel) != item["output_sha256"]
                ):
                    raise ValueError("entry")
            if files:
                raise ValueError("extra files")
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ImportValidationError("托管补丁标记、归属或文件清单无效。") from exc

    def install_patch(self, files: dict[str, bytes]) -> tuple[Path | None, list[str]]:
        """Only stage validated in-memory output, hash against the approved bytes."""
        validate_member_set(
            ((k, False, len(v)) for k, v in files.items()),
            max_total_bytes=_ARCHIVE_LIMIT_BYTES,
            max_members=_ARCHIVE_LIMIT_MEMBERS,
        )
        expected = manifest_hash(
            [
                FileDigest(k, len(data), hashlib.sha256(data).hexdigest())
                for k, data in files.items()
            ]
        )
        stage = self.stage()
        try:
            payload = create_safe_directory(stage, "payload")
            for name, data in files.items():
                self.guard.ensure_stopped()
                _, handle = open_safe_new_file(payload, name)
                with handle:
                    handle.write(data)
            return self.commit(
                payload, self.PATCH, overwrite=True, expected=expected, stage=stage, patch=True
            )
        finally:
            if stage.exists():
                shutil.rmtree(stage)

    def remove_patch(self) -> Path:
        """Retire a verified patch only after backing it up outside the game."""
        with self._lock:
            self._check_roots()
            self.guard.ensure_stopped()
            target = self.mods / self.PATCH
            state = self._owned(target)
            self._verify_patch(target)
            backup = create_directory_backup(
                target, self.backups, category="patches", label=self.PATCH
            )
            if self._owned(target) != state:
                raise ImportStaleTargetError("备份期间补丁已改变。")
            receipt = self._receipt(target)
            quarantine = unique_quarantine_path(self.mods, self.PATCH)
            self.guard.ensure_stopped()
            target.rename(quarantine)
            try:
                self.guard.ensure_stopped()
                if self._state(quarantine) | {"directory": self.PATCH} != state:
                    raise ImportStaleTargetError("隔离补丁内容发生变化，已停止移除。")
                self.guard.ensure_stopped()
                receipt.unlink()
            except Exception:
                quarantine.rename(target)
                raise
            shutil.rmtree(quarantine)
            return backup

    def commit(
        self,
        payload: Path,
        name: str,
        *,
        overwrite: bool,
        expected: str,
        stage: Path,
        patch: bool = False,
    ) -> tuple[Path | None, list[str]]:
        with self._lock:
            self._check_roots()
            self.guard.ensure_stopped()
            if (
                not validate_local_mod_directory_name(name)[0]
                or normalized_member_path(name) != name
                or (name.casefold() == self.PATCH) != patch
            ):
                raise ImportValidationError("目标名非法或占用托管补丁保留名。")
            assert_no_link_components(payload)
            if (
                stage.parent != self.mods
                or payload.resolve() == stage.resolve()
                or not stage.name.startswith(".gohmm-import-")
                or not payload.resolve().is_relative_to(stage.resolve())
                or not (payload / "mod.info").is_file()
            ):
                raise ImportValidationError("无效暂存目录。")
            if (payload / self.MARKER).exists() and not patch:
                raise ImportValidationError("普通导入不能携带托管补丁标记。")
            target = self.mods / name
            assert_no_link_components(target)
            if target.exists() and not overwrite:
                raise ImportConflictError("目标目录已存在。")
            old = self._owned(target) if target.exists() else None
            if patch:
                for folder in [payload, target] if old else [payload]:
                    self._verify_patch(folder)
            backup = (
                create_directory_backup(target, self.backups, category="imports", label=name)
                if old
                else None
            )
            incoming = self._state(payload)
            if incoming["manifest"] != expected:
                raise ImportStaleTargetError("暂存内容发生变化。")
            incoming["directory"] = name
            receipt = self._receipt(target)
            assert_no_link_components(receipt)
            quarantine = None
            installed = False
            warnings = []
            try:
                self.guard.ensure_stopped()
                if old:
                    if self._owned(target) != old:
                        raise ImportStaleTargetError("备份期间归属发生变化。")
                    quarantine = unique_quarantine_path(self.mods, name)
                    target.rename(quarantine)
                self.guard.ensure_stopped()
                if target.exists():
                    raise ImportStaleTargetError("出现外部目标，禁止替换。")
                payload.rename(target)
                installed = True
                if self._state(target) != incoming:
                    raise ImportStaleTargetError("安装后校验失败。")
                self.guard.ensure_stopped()
                atomic_write_json(receipt, incoming)
            except Exception:
                if installed and target.exists() and self._state(target) == incoming:
                    target.rename(payload)
                if quarantine and quarantine.exists() and not target.exists():
                    quarantine.rename(target)
                raise
            if quarantine:
                try:
                    if self._state(quarantine) | {"directory": name} != old:
                        warnings.append("隔离目录内容发生变化，已保留供人工检查。")
                    else:
                        shutil.rmtree(quarantine)
                except OSError as exc:
                    warnings.append(f"旧目录清理失败：{exc}")
            return backup, warnings


class ModImportService:
    """所有导入先隔离校验，再在进程锁与可验证备份下提交。"""

    def __init__(
        self,
        game_root: Path,
        backup_root: Path,
        *,
        local_mods_root: Path | None = None,
        guard: ProcessGuard | None = None,
        max_total_bytes: int = _ARCHIVE_LIMIT_BYTES,
        max_members: int = _ARCHIVE_LIMIT_MEMBERS,
        rar_backend: Path | None = None,
    ) -> None:
        if max_total_bytes < 0 or max_members < 0:
            raise ValueError("导入安全上限不能为负数。")
        self.game_root = Path(game_root)
        self.local_mods_root = (
            Path(local_mods_root) if local_mods_root is not None else self.game_root / "mods"
        )
        self.backup_root = Path(backup_root)
        self.guard = guard or ProcessGuard()
        self.max_total_bytes = max_total_bytes
        self.max_members = max_members
        self._rar_backend_override = Path(rar_backend) if rar_backend is not None else None
        self.pipeline = ManagedModTransactionPipeline(
            self.game_root, self.local_mods_root, self.backup_root, self.guard
        )

    def inspect_source(
        self,
        source: Path,
        target_name: str | None = None,
    ) -> ImportPreview:
        """在系统临时目录完成完整只读预检，不向游戏目录写入。"""
        source_path = Path(source)
        kind = _archive_kind(source_path)
        staging_root = Path(tempfile.mkdtemp(prefix="gohmm-import-inspect-"))
        try:
            payload_root = staging_root / "payload"
            payload_root.mkdir()
            self._stage_payload(
                source_path,
                payload_root,
                kind,
                progress=None,
                cancel=None,
            )
            return self._build_preview(source_path, payload_root, kind, target_name)
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

    def import_mod(
        self,
        source: Path,
        target_name: str | None = None,
        overwrite: bool = False,
        progress: ProgressCallback | None = None,
        cancel: CancelCallback | None = None,
    ) -> ImportResult:
        """完成全部暂存校验后，才检查进程、备份旧目标并提交。"""
        source_path = Path(source)
        started = time.monotonic()
        kind = _archive_kind(source_path)
        mods_dir = self.local_mods_root
        assert_no_link_components(mods_dir)
        if self.backup_root.resolve().is_relative_to(mods_dir.resolve()):
            raise ImportValidationError("备份根不能位于游戏 mods 目录内。")
        if source_path.is_dir() and self.backup_root.resolve().is_relative_to(
            source_path.resolve()
        ):
            raise ImportValidationError("备份根不能位于只读导入源目录内。")
        staging_root = self.pipeline.stage()
        payload_root = staging_root / "payload"
        try:
            payload_root.mkdir()
            try:
                self._stage_payload(
                    source_path,
                    payload_root,
                    kind,
                    progress=progress,
                    cancel=cancel,
                )
            except (ImportCancelledError, OperationCancelledError):
                preview = self._build_preview_after_cancel(
                    source_path,
                    kind,
                    target_name,
                )
                return ImportResult(
                    source=source_path,
                    preview=preview,
                    target_path=None,
                    backup_path=None,
                    cancelled=True,
                    elapsed_ms=(time.monotonic() - started) * 1000,
                )
            preview = self._build_preview(source_path, payload_root, kind, target_name)
            if preview.requires_target_name_confirmation:
                raise TargetNameConfirmationRequired(
                    preview.target_name,
                    preview.target_name_issue or "目标目录名尚未确认。",
                )
            mod_root = self._locate_mod_root(payload_root)
            expected_manifest = directory_file_manifest(mod_root)
            target = self.local_mods_root / preview.target_name
            source_resolved = source_path.resolve()
            target_resolved = target.resolve()
            if (
                source_resolved == target_resolved
                or source_resolved.is_relative_to(target_resolved)
                or target_resolved.is_relative_to(source_resolved)
            ):
                raise ImportValidationError("导入源与目标不能相同，也不能互为祖先目录。")

            backup_path, cleanup_warnings = self.pipeline.commit(
                mod_root,
                preview.target_name,
                overwrite=overwrite,
                expected=manifest_hash(expected_manifest),
                stage=staging_root,
            )
            return ImportResult(
                source=source_path,
                preview=preview,
                target_path=target,
                backup_path=backup_path,
                cancelled=False,
                elapsed_ms=(time.monotonic() - started) * 1000,
                cleanup_warnings=tuple(cleanup_warnings),
            )
        finally:
            if staging_root.exists():
                shutil.rmtree(staging_root, ignore_errors=True)

    def _build_preview_after_cancel(
        self,
        source: Path,
        kind: ArchiveKind,
        target_name: str | None,
    ) -> ImportPreview:
        """取消结果保持冻结模型完整，但不继续定位或解析不完整内容。"""
        resolution = _resolve_target_name(
            source,
            payload_root=None,
            mod_root=None,
            display_name="",
            target_name=target_name,
        )
        target = self.local_mods_root / resolution.target_name
        warnings = ["导入已取消；不完整暂存目录已清理。"]
        if not resolution.confirmed and resolution.issue is not None:
            warnings.append(
                f"{resolution.issue} 预览建议使用 {resolution.target_name}；该名称尚未明确采用。"
            )
        return ImportPreview(
            source=source,
            archive_kind=kind,
            requested_target_name=resolution.requested_name,
            target_name=resolution.target_name,
            target_name_confirmed=resolution.confirmed,
            target_name_issue=resolution.issue,
            target_path=target,
            mod_name="",
            mod_info_relative_path="",
            files=(),
            file_count=0,
            total_bytes=0,
            target_exists=target.exists(),
            warnings=tuple(warnings),
        )

    def _build_preview(
        self,
        source: Path,
        payload_root: Path,
        kind: ArchiveKind,
        target_name: str | None,
    ) -> ImportPreview:
        mod_root = self._locate_mod_root(payload_root)
        info_path = mod_root / "mod.info"
        if is_link_or_reparse(info_path):
            raise ArchiveSecurityError(f"mod.info 是链接或 reparse point：{info_path}")
        try:
            info = parse_mod_info(info_path.read_bytes())
        except Exception as exc:
            raise ImportValidationError(f"无法解析 mod.info：{exc}") from exc
        display_name = strip_gem_markup(info.name).strip() or info.name
        resolution = _resolve_target_name(
            source,
            payload_root=payload_root,
            mod_root=mod_root,
            display_name=display_name,
            target_name=target_name,
        )
        warnings: list[str] = []
        if not resolution.confirmed and resolution.issue is not None:
            warnings.append(
                f"{resolution.issue} 预览建议使用 {resolution.target_name}；"
                "该名称尚未明确采用，调用方必须单独传入该名称。"
            )
        target_path = self.local_mods_root / resolution.target_name
        target_exists = target_path.exists() or target_path.is_symlink()
        if target_exists:
            warnings.append("只能更新由工作台创建且内容未被外部修改的目录。")
        records = directory_file_manifest(mod_root)
        files = tuple(
            ImportFile(
                relative_path=record.relative_path,
                size_bytes=record.size_bytes,
                sha256=record.sha256,
            )
            for record in records
        )
        relative_info = info_path.relative_to(payload_root).as_posix()
        return ImportPreview(
            source=source,
            archive_kind=kind,
            requested_target_name=resolution.requested_name,
            target_name=resolution.target_name,
            target_name_confirmed=resolution.confirmed,
            target_name_issue=resolution.issue,
            target_path=target_path,
            mod_name=display_name,
            mod_info_relative_path=relative_info,
            files=files,
            file_count=len(files),
            total_bytes=sum(item.size_bytes for item in files),
            target_exists=target_exists,
            warnings=tuple(warnings),
        )

    def _locate_mod_root(self, payload_root: Path) -> Path:
        assert_no_link_components(payload_root)
        root_info = payload_root / "mod.info"
        if is_link_or_reparse(root_info):
            raise ArchiveSecurityError(f"mod.info 是链接或 reparse point：{root_info}")
        candidates: list[Path] = [payload_root] if root_info.is_file() else []
        try:
            children = sorted(
                (path for path in payload_root.iterdir() if path.is_dir()),
                key=lambda path: (path.name.casefold(), path.name),
            )
        except OSError as exc:
            raise ImportValidationError(f"无法读取导入暂存目录：{exc}") from exc
        for child in children:
            if is_link_or_reparse(child):
                raise ArchiveSecurityError(f"Mod 根目录包含链接或 reparse point：{child}")
            child_info = child / "mod.info"
            if is_link_or_reparse(child_info):
                raise ArchiveSecurityError(f"mod.info 是链接或 reparse point：{child_info}")
            if child_info.is_file():
                candidates.append(child)
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise ImportValidationError(
                "未在根目录或唯一一层包裹目录中找到 mod.info；不会猜测更深的 Mod 根。"
            )
        rendered = "、".join(
            path.relative_to(payload_root).as_posix() or "." for path in candidates
        )
        raise ImportValidationError(
            f"发现多个可能的 Mod 根（{rendered}），请只导入一个 Mod 或先清理包裹层。"
        )

    def _stage_payload(
        self,
        source: Path,
        destination: Path,
        kind: ArchiveKind,
        *,
        progress: ProgressCallback | None,
        cancel: CancelCallback | None,
    ) -> None:
        _check_cancel(cancel)
        if kind == "folder":
            self._extract_folder(source, destination, progress=progress, cancel=cancel)
        elif kind == "zip":
            self._extract_zip(source, destination, progress=progress, cancel=cancel)
        elif kind == "7z":
            self._extract_7z(source, destination, progress=progress, cancel=cancel)
        elif kind in {"tar", "tar.gz", "tgz"}:
            self._extract_tar(source, destination, progress=progress, cancel=cancel)
        elif kind == "rar":
            self._extract_rar(source, destination, progress=progress, cancel=cancel)
        else:
            raise AssertionError(f"未处理的归档类型：{kind}")
        _check_cancel(cancel)

    def _extract_zip(
        self,
        source: Path,
        destination: Path,
        *,
        progress: ProgressCallback | None,
        cancel: CancelCallback | None,
    ) -> None:
        def guarded_progress(current: int, total: int) -> None:
            _check_cancel(cancel)
            if progress is not None:
                progress(current, total)

        try:
            safe_extract_zip(
                source,
                destination,
                max_total_bytes=self.max_total_bytes,
                max_members=self.max_members,
                progress=guarded_progress,
            )
        except (ImportCancelledError, OperationCancelledError):
            raise
        except ArchiveSecurityError:
            raise
        except Exception as exc:
            raise ArchiveSecurityError(f"无法安全解压 ZIP：{exc}") from exc

    def _extract_folder(
        self,
        source: Path,
        destination: Path,
        *,
        progress: ProgressCallback | None,
        cancel: CancelCallback | None,
    ) -> None:
        source_manifest_hash = manifest_hash(directory_file_manifest(source))
        members = self._folder_members(source)
        validated = validate_member_set(
            members,
            max_total_bytes=self.max_total_bytes,
            max_members=self.max_members,
        )
        total_bytes = sum(size for _name, is_dir, size in validated if not is_dir)
        written_total = 0
        for relative_path, is_directory, size in validated:
            _check_cancel(cancel)
            if is_directory:
                create_safe_directory(destination, relative_path)
                continue
            source_file = safe_join(source, relative_path)
            target, target_stream = open_safe_new_file(destination, relative_path)
            try:
                with source_file.open("rb") as source_stream:
                    copied = copy_stream_limited(
                        source_stream,
                        target_stream,
                        total_state=[written_total],
                        max_total_bytes=self.max_total_bytes,
                        progress=progress,
                        declared_total=total_bytes,
                    )
            finally:
                target_stream.close()
            written_total += copied
            if copied != size or target.stat().st_size != source_file.stat().st_size:
                raise ArchiveSecurityError(f"文件夹导入复制大小不一致：{source_file}")
        staged_manifest_hash = manifest_hash(directory_file_manifest(destination))
        if staged_manifest_hash != source_manifest_hash:
            raise ArchiveSecurityError(
                "文件夹在预检或复制期间发生变化，暂存 SHA-256 与读取基线不一致。"
            )
        if progress is not None:
            progress(total_bytes, total_bytes)

    def _folder_members(self, source: Path) -> tuple[tuple[str, bool, int], ...]:
        if not source.is_dir() or is_link_or_reparse(source):
            raise ArchiveSecurityError(f"源文件夹不存在或包含链接：{source}")
        members: list[tuple[str, bool, int]] = []

        def visit(directory: Path, prefix: str) -> None:
            try:
                entries = sorted(
                    os.scandir(directory),
                    key=lambda entry: (entry.name.casefold(), entry.name),
                )
            except OSError as exc:
                raise ArchiveSecurityError(f"无法读取源目录 {directory}：{exc}") from exc
            for entry in entries:
                relative_path = f"{prefix}/{entry.name}" if prefix else entry.name
                path = Path(entry.path)
                if entry.is_symlink() or is_link_or_reparse(path):
                    raise ArchiveSecurityError(f"源文件夹包含链接或 reparse point：{path}")
                if entry.is_dir(follow_symlinks=False):
                    members.append((relative_path.replace("\\", "/"), True, 0))
                    visit(path, relative_path)
                elif entry.is_file(follow_symlinks=False):
                    members.append(
                        (
                            relative_path.replace("\\", "/"),
                            False,
                            entry.stat(follow_symlinks=False).st_size,
                        )
                    )
                else:
                    raise ArchiveSecurityError(f"源文件夹包含设备或非常规文件：{path}")
                if len(members) > self.max_members:
                    raise ArchiveSecurityError("源文件夹成员数量超过安全上限。")

        visit(source, "")
        return tuple(members)

    def _extract_tar(
        self,
        source: Path,
        destination: Path,
        *,
        progress: ProgressCallback | None,
        cancel: CancelCallback | None,
    ) -> None:
        try:
            with tarfile.open(source, mode="r:*") as archive:
                raw_members = archive.getmembers()
                members: list[tuple[str, bool, int]] = []
                for member in raw_members:
                    normalized_name = member.name.replace("\\", "/").rstrip("/")
                    if normalized_name in {"", "."} and member.isdir():
                        continue
                    if member.isdir():
                        members.append((normalized_name, True, 0))
                    elif member.isreg():
                        members.append((normalized_name, False, member.size))
                    elif member.issym() or member.islnk():
                        raise ArchiveSecurityError(f"TAR 包含符号链接或硬链接：{member.name}")
                    else:
                        raise ArchiveSecurityError(f"TAR 包含设备、FIFO 或特殊成员：{member.name}")
                validated = validate_member_set(
                    members,
                    max_total_bytes=self.max_total_bytes,
                    max_members=self.max_members,
                )
                total_bytes = sum(size for _name, is_dir, size in validated if not is_dir)
                by_name = {
                    member.name.replace("\\", "/").rstrip("/"): member
                    for member in raw_members
                    if member.name.replace("\\", "/").rstrip("/") not in {"", "."}
                }
                written = 0
                for relative_path, is_directory, size in validated:
                    _check_cancel(cancel)
                    if is_directory:
                        create_safe_directory(destination, relative_path)
                        continue
                    member = by_name[relative_path]
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise ArchiveSecurityError(f"TAR 普通成员无法流式读取：{member.name}")
                    _target, target_stream = open_safe_new_file(destination, relative_path)
                    try:
                        with extracted:
                            copied = copy_stream_limited(
                                extracted,
                                target_stream,
                                total_state=[written],
                                max_total_bytes=self.max_total_bytes,
                                progress=progress,
                                declared_total=total_bytes,
                            )
                    finally:
                        target_stream.close()
                    written += copied
                    if copied != size:
                        raise ArchiveSecurityError(f"TAR 成员实际大小与声明不一致：{relative_path}")
                if written != total_bytes:
                    raise ArchiveSecurityError("TAR 实际解压总量与声明总量不一致。")
                if progress is not None:
                    progress(total_bytes, total_bytes)
        except (ImportCancelledError, OperationCancelledError, ArchiveSecurityError):
            raise
        except (OSError, tarfile.TarError) as exc:
            raise ArchiveSecurityError(f"无法安全解压 TAR：{exc}") from exc

    def _extract_7z(
        self,
        source: Path,
        destination: Path,
        *,
        progress: ProgressCallback | None,
        cancel: CancelCallback | None,
    ) -> None:
        try:
            with (
                source.open("rb") as source_stream,
                py7zr.SevenZipFile(
                    source_stream,
                    mode="r",
                    max_extract_size=self.max_total_bytes,
                ) as archive,
            ):
                file_infos = archive.list()
                members: list[tuple[str, bool, int]] = []
                for info in file_infos:
                    if info.is_symlink or (not info.is_file and not info.is_directory):
                        raise ArchiveSecurityError(
                            f"7z 包含符号链接、设备或未知特殊成员：{info.filename}"
                        )
                    members.append(
                        (
                            info.filename,
                            info.is_directory,
                            info.uncompressed,
                        )
                    )
                validated = validate_member_set(
                    members,
                    max_total_bytes=self.max_total_bytes,
                    max_members=self.max_members,
                )
                for relative_path, is_directory, _size in validated:
                    _check_cancel(cancel)
                    if is_directory:
                        create_safe_directory(destination, relative_path)
                total_bytes = sum(size for _name, is_dir, size in validated if not is_dir)
                budget = _WriteBudget(
                    declared_total=total_bytes,
                    maximum=self.max_total_bytes,
                    progress=progress,
                    cancel=cancel,
                )
                factory = _SafeSevenZipWriterFactory(
                    destination,
                    validated,
                    budget,
                )
                archive.extractall(path=destination, factory=factory)  # noqa: S202
                for relative_path, is_directory, size in validated:
                    target = safe_join(destination, relative_path)
                    if is_directory:
                        if not target.is_dir():
                            raise ArchiveSecurityError(f"7z 合法目录成员未创建：{relative_path}")
                    elif not target.is_file() or target.stat().st_size != size:
                        raise ArchiveSecurityError(
                            f"7z 文件缺失或实际大小与声明不一致：{relative_path}"
                        )
                if progress is not None:
                    progress(total_bytes, total_bytes)
        except (ImportCancelledError, OperationCancelledError, ArchiveSecurityError):
            raise
        except (OSError, py7zr.Bad7zFile, py7zr.DecompressionError) as exc:
            raise ArchiveSecurityError(f"无法安全解压 7z：{exc}") from exc

    def _extract_rar(
        self,
        source: Path,
        destination: Path,
        *,
        progress: ProgressCallback | None,
        cancel: CancelCallback | None,
    ) -> None:
        backend = self._detect_rar_backend()
        if backend is None:
            raise UnsupportedArchiveError(
                "未检测到 7-Zip 或 UnRAR。请先安装 7-Zip/UnRAR，"
                "或把 RAR 解压为文件夹、ZIP、7z 或 TAR 后重新导入。"
            )
        members = (
            self._list_rar_with_7z(source, backend.executable)
            if backend.kind == "7z"
            else self._list_rar_with_unrar(source, backend.executable)
        )
        validated = validate_member_set(
            members,
            max_total_bytes=self.max_total_bytes,
            max_members=self.max_members,
        )
        total_bytes = sum(size for _name, is_dir, size in validated if not is_dir)
        budget = _WriteBudget(total_bytes, self.max_total_bytes, progress=progress, cancel=cancel)
        for relative_path, is_directory, size in validated:
            _check_cancel(cancel)
            if is_directory:
                create_safe_directory(destination, relative_path)
                continue
            _target, target_stream = open_safe_new_file(destination, relative_path)
            try:
                self._stream_rar_member(
                    source,
                    relative_path,
                    backend,
                    target_stream,
                    budget,
                    expected_size=size,
                )
            finally:
                target_stream.close()
        if progress is not None:
            progress(total_bytes, total_bytes)

    def _detect_rar_backend(self) -> _RarBackend | None:
        if self._rar_backend_override is not None:
            executable = self._rar_backend_override
            kind: Literal["7z", "unrar"] = (
                "unrar" if "unrar" in executable.name.casefold() else "7z"
            )
            return _RarBackend(kind, _resolve_backend_executable(executable))
        for command_name in ("7z", "7zz"):
            discovered = shutil.which(command_name)
            if discovered:
                return _RarBackend(
                    "7z",
                    _resolve_backend_executable(Path(discovered)),
                )
        for candidate in _RAR_COMMON_7Z_PATHS:
            if candidate.is_file():
                return _RarBackend("7z", _resolve_backend_executable(candidate))
        unrar = shutil.which("unrar")
        if unrar:
            return _RarBackend("unrar", _resolve_backend_executable(Path(unrar)))
        for candidate in _RAR_COMMON_UNRAR_PATHS:
            if candidate.is_file():
                return _RarBackend("unrar", _resolve_backend_executable(candidate))
        return None

    def _run_listing_command(self, command: Sequence[str]) -> bytes:
        try:
            with tempfile.TemporaryFile() as standard_output, tempfile.TemporaryFile() as error:
                completed = run_external(
                    list(command),
                    stdin=subprocess.DEVNULL,
                    stdout=standard_output,
                    stderr=error,
                    check=False,
                    timeout=_COMMAND_TIMEOUT_SECONDS,
                    creationflags=_CREATE_NO_WINDOW,
                    shell=False,
                )
                if completed.returncode != 0:
                    error.seek(0)
                    diagnostic = error.read(16_384).decode("utf-8", errors="replace")
                    raise UnsupportedArchiveError(
                        "RAR 后端无法读取归档"
                        f"（退出码 {completed.returncode}）：{diagnostic.strip()}"
                    )
                standard_output.seek(0)
                output = standard_output.read(64 * 1024 * 1024 + 1)
                if len(output) > 64 * 1024 * 1024:
                    raise UnsupportedArchiveError("RAR 后端成员清单超过安全大小上限。")
                return output
        except (OSError, subprocess.SubprocessError) as exc:
            raise UnsupportedArchiveError(f"无法运行 RAR 后端：{exc}") from exc

    def _list_rar_with_7z(
        self,
        source: Path,
        executable: Path,
    ) -> tuple[tuple[str, bool, int], ...]:
        output = self._run_listing_command(
            (
                str(executable),
                "l",
                "-slt",
                "-ba",
                "-bd",
                "-y",
                "-p-",
                "-sccUTF-8",
                str(source),
            )
        ).decode("utf-8", errors="replace")
        records: list[tuple[str, bool, int]] = []
        fields: dict[str, str] = {}
        for line in (*output.splitlines(), ""):
            if not line.strip():
                if "Path" in fields:
                    name = fields["Path"]
                    attributes = fields.get("Attributes", "")
                    if (
                        fields.get("Symbolic Link")
                        or fields.get("Hard Link")
                        or attributes.upper().startswith("L")
                    ):
                        raise ArchiveSecurityError(f"RAR 包含符号链接或硬链接：{name}")
                    if fields.get("Encrypted") == "+":
                        raise ArchiveSecurityError(f"RAR 成员已加密，不能静默处理：{name}")
                    is_directory = fields.get("Folder") == "+" or attributes.upper().startswith("D")
                    try:
                        size_bytes = int(fields.get("Size", "0") or 0)
                    except ValueError as exc:
                        raise ArchiveSecurityError(f"RAR 成员大小字段非法：{name}") from exc
                    records.append((name, is_directory, size_bytes))
                fields = {}
                continue
            if " = " in line:
                key, value = line.split(" = ", maxsplit=1)
                fields[key] = value
        return tuple(records)

    def _list_rar_with_unrar(
        self,
        source: Path,
        executable: Path,
    ) -> tuple[tuple[str, bool, int], ...]:
        output = self._run_listing_command(
            (
                str(executable),
                "lt",
                "-c-",
                "-p-",
                str(source),
            )
        ).decode("utf-8", errors="replace")
        records: list[tuple[str, bool, int]] = []
        fields: dict[str, str] = {}
        for line in (*output.splitlines(), ""):
            stripped = line.strip()
            if not stripped:
                if "Name" in fields:
                    name = fields["Name"]
                    member_type = fields.get("Type", "").casefold()
                    attributes = fields.get("Attributes", "")
                    if "symbolic" in member_type or "hard link" in member_type:
                        raise ArchiveSecurityError(f"RAR 包含符号链接或硬链接：{name}")
                    if attributes.upper().startswith("L"):
                        raise ArchiveSecurityError(f"RAR 包含链接成员：{name}")
                    is_directory = "directory" in member_type or attributes.upper().startswith("D")
                    try:
                        size_bytes = int(fields.get("Size", "0") or 0)
                    except ValueError as exc:
                        raise ArchiveSecurityError(f"RAR 成员大小字段非法：{name}") from exc
                    records.append((name, is_directory, size_bytes))
                fields = {}
                continue
            if ":" in stripped:
                key, value = stripped.split(":", maxsplit=1)
                if key in {"Name", "Type", "Size", "Attributes"}:
                    fields[key] = value.strip()
        return tuple(records)

    def _stream_rar_member(
        self,
        source: Path,
        relative_path: str,
        backend: _RarBackend,
        target: IO[bytes],
        budget: _WriteBudget,
        *,
        expected_size: int,
    ) -> None:
        command = (
            (
                str(backend.executable),
                "x",
                "-so",
                "-bd",
                "-y",
                "-p-",
                "-sccUTF-8",
                "--",
                str(source),
                relative_path,
            )
            if backend.kind == "7z"
            else (
                str(backend.executable),
                "p",
                "-inul",
                "-p-",
                "--",
                str(source),
                relative_path,
            )
        )
        process: subprocess.Popen[bytes] | None = None
        timeout_timer: threading.Timer | None = None
        try:
            with tempfile.TemporaryFile() as error:
                process = popen_external(
                    list(command),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=error,
                    creationflags=_CREATE_NO_WINDOW,
                    shell=False,
                )
                assert process.stdout is not None
                timeout_timer = threading.Timer(
                    _COMMAND_TIMEOUT_SECONDS,
                    process.kill,
                )
                timeout_timer.daemon = True
                timeout_timer.start()
                copied = 0
                while chunk := process.stdout.read(1024 * 1024):
                    budget.add(len(chunk))
                    target.write(chunk)
                    copied += len(chunk)
                return_code = process.wait(timeout=_COMMAND_TIMEOUT_SECONDS)
                if return_code != 0:
                    error.seek(0)
                    diagnostic = error.read(16_384).decode("utf-8", errors="replace")
                    raise UnsupportedArchiveError(
                        f"RAR 后端提取成员失败（退出码 {return_code}）：{diagnostic.strip()}"
                    )
                target.flush()
                os.fsync(target.fileno())
                if copied != expected_size:
                    raise ArchiveSecurityError(
                        f"RAR 成员实际大小 {copied} 与声明 {expected_size} 不一致：{relative_path}"
                    )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UnsupportedArchiveError(f"无法流式提取 RAR 成员 {relative_path}：{exc}") from exc
        finally:
            if timeout_timer is not None:
                timeout_timer.cancel()
            if process is not None and process.poll() is None:
                process.kill()
                with contextlib.suppress(subprocess.SubprocessError):
                    process.wait(timeout=5)


__all__ = [
    "ImportCancelledError",
    "ImportConflictError",
    "ImportStaleTargetError",
    "ImportValidationError",
    "ModImportError",
    "ModImportService",
    "TargetNameConfirmationRequired",
    "UnsupportedArchiveError",
]
