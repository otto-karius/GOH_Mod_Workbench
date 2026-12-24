"""导入与开发者同步共用的安全文件树操作。"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import IO

from goh_mm.core.exceptions import ArchiveSecurityError, BackupError
from goh_mm.core.fs_utils import safe_join, sha256_file, timestamp_token, validate_archive_member
from goh_mm.services.workbench_models import FileDigest

ProgressCallback = Callable[[int, int], None]
CancelCallback = Callable[[], bool]

_COPY_CHUNK_SIZE = 1024 * 1024


class OperationCancelledError(Exception):
    """调用方在流式复制阶段主动取消。"""


def is_link_or_reparse(path: Path) -> bool:
    """识别符号链接、junction 与 Windows reparse point。"""
    candidate = Path(path)
    try:
        if candidate.is_symlink():
            return True
        is_junction = getattr(candidate, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        metadata = candidate.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ArchiveSecurityError(f"无法验证路径链接状态：{candidate}") from exc
    attributes = getattr(metadata, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and attributes & reparse_flag)


def assert_no_link_components(path: Path) -> None:
    """拒绝目标本身及任一现有父路径中的链接或 reparse point。"""
    current = Path(path)
    while True:
        if is_link_or_reparse(current):
            raise ArchiveSecurityError(f"路径包含链接或 reparse point：{current}")
        parent = current.parent
        if parent == current:
            return
        current = parent


def normalized_member_path(member_name: str) -> str:
    """校验归档成员并返回不含尾斜杠的 POSIX 相对路径。"""
    normalized_input = member_name.replace("\\", "/").rstrip("/")
    if not normalized_input:
        raise ArchiveSecurityError(f"归档成员名非法：{member_name!r}")
    validated = validate_archive_member(normalized_input)
    return validated.as_posix()


def validate_member_set(
    members: Iterable[tuple[str, bool, int]],
    *,
    max_total_bytes: int,
    max_members: int,
) -> tuple[tuple[str, bool, int], ...]:
    """统一预检成员名称、类型、重名、路径前缀冲突与声明大小。"""
    normalized: list[tuple[str, bool, int]] = []
    seen: dict[str, bool] = {}
    declared_total = 0
    for raw_name, is_directory, size_bytes in members:
        if len(normalized) >= max_members:
            raise ArchiveSecurityError("归档成员数量超过安全上限。")
        relative_path = normalized_member_path(raw_name)
        if size_bytes < 0:
            raise ArchiveSecurityError(f"归档成员大小非法：{raw_name}")
        folded = relative_path.casefold()
        if folded in seen:
            raise ArchiveSecurityError(f"归档包含大小写折叠后重名成员：{relative_path}")
        seen[folded] = is_directory
        if not is_directory:
            declared_total += size_bytes
            if declared_total > max_total_bytes:
                raise ArchiveSecurityError(
                    f"归档声明解压总大小超过安全上限 {max_total_bytes} 字节。"
                )
        normalized.append((relative_path, is_directory, size_bytes))
    if len(normalized) > max_members:
        raise ArchiveSecurityError("归档成员数量超过安全上限。")

    files = {name.casefold() for name, is_directory, _ in normalized if not is_directory}
    for relative_path, _is_directory, _size in normalized:
        parts = relative_path.split("/")
        for index in range(1, len(parts)):
            if "/".join(parts[:index]).casefold() in files:
                raise ArchiveSecurityError(f"归档文件与子路径冲突：{relative_path}")
    return tuple(normalized)


def create_safe_directory(destination: Path, relative_path: str) -> Path:
    """在暂存根中创建不含链接的目录。"""
    target = safe_join(destination, relative_path)
    assert_no_link_components(target)
    target.mkdir(parents=True, exist_ok=True)
    assert_no_link_components(target)
    return target


def open_safe_new_file(destination: Path, relative_path: str) -> tuple[Path, IO[bytes]]:
    """在暂存根中排他创建普通文件，不接受既有目标。"""
    target = safe_join(destination, relative_path)
    assert_no_link_components(target.parent)
    target.parent.mkdir(parents=True, exist_ok=True)
    assert_no_link_components(target.parent)
    try:
        return target, target.open("xb")
    except FileExistsError as exc:
        raise ArchiveSecurityError(f"拒绝覆盖暂存目录中的既有文件：{target}") from exc


def copy_stream_limited(
    source: IO[bytes],
    target: IO[bytes],
    *,
    total_state: list[int],
    max_total_bytes: int,
    progress: ProgressCallback | None,
    declared_total: int,
) -> int:
    """流式复制并在每次实际写入前后执行累计限额与进度回调。"""
    copied = 0
    while chunk := source.read(_COPY_CHUNK_SIZE):
        copied += len(chunk)
        total_state[0] += len(chunk)
        if total_state[0] > max_total_bytes:
            raise ArchiveSecurityError(f"实际解压总大小超过安全上限 {max_total_bytes} 字节。")
        target.write(chunk)
        if progress is not None:
            progress(min(total_state[0], declared_total), declared_total)
    target.flush()
    os.fsync(target.fileno())
    return copied


def directory_file_manifest(
    root: Path,
    *,
    include: Callable[[str], bool] | None = None,
) -> tuple[FileDigest, ...]:
    """无链接遍历目录，返回按大小写折叠路径稳定排序的文件指纹。"""
    root_path = Path(root)
    if not root_path.exists():
        return ()
    if not root_path.is_dir() or is_link_or_reparse(root_path):
        raise ArchiveSecurityError(f"目录不存在、不是普通目录或包含链接：{root_path}")

    records: list[FileDigest] = []

    def visit(directory: Path, prefix: str) -> None:
        try:
            entries = sorted(
                os.scandir(directory),
                key=lambda entry: (entry.name.casefold(), entry.name),
            )
        except OSError as exc:
            raise ArchiveSecurityError(f"无法读取目录 {directory}：{exc}") from exc
        for entry in entries:
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            normalized_member_path(relative)
            path = Path(entry.path)
            if entry.is_symlink() or is_link_or_reparse(path):
                raise ArchiveSecurityError(f"目录包含链接或 reparse point：{path}")
            try:
                if entry.is_dir(follow_symlinks=False):
                    normalized_member_path(relative)
                    visit(path, relative)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise ArchiveSecurityError(f"目录包含设备或非常规文件：{path}")
                metadata_before = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ArchiveSecurityError(f"无法读取目录成员 {path}：{exc}") from exc
            if include is not None and not include(relative.replace("\\", "/")):
                continue
            digest = sha256_file(path)
            try:
                metadata_after = path.stat(follow_symlinks=False)
            except OSError as exc:
                raise ArchiveSecurityError(f"无法复查目录成员 {path}：{exc}") from exc
            if (metadata_before.st_size, metadata_before.st_mtime_ns) != (
                metadata_after.st_size,
                metadata_after.st_mtime_ns,
            ):
                raise ArchiveSecurityError(f"目录成员在 SHA-256 计算期间发生变化：{path}")
            records.append(
                FileDigest(
                    relative_path=relative.replace("\\", "/"),
                    size_bytes=metadata_after.st_size,
                    sha256=digest,
                )
            )

    visit(root_path, "")
    records.sort(key=lambda item: (item.relative_path.casefold(), item.relative_path))
    return tuple(records)


def directory_path_manifest(
    root: Path,
    *,
    include: Callable[[str], bool] | None = None,
) -> tuple[str, ...]:
    """返回纳入复制范围的普通目录相对路径，包含空目录。"""
    root_path = Path(root)
    if not root_path.exists():
        return ()
    if not root_path.is_dir() or is_link_or_reparse(root_path):
        raise ArchiveSecurityError(f"目录不存在、不是普通目录或包含链接：{root_path}")
    directories: list[str] = []

    def visit(directory: Path, prefix: str) -> None:
        try:
            entries = sorted(
                os.scandir(directory),
                key=lambda entry: (entry.name.casefold(), entry.name),
            )
        except OSError as exc:
            raise ArchiveSecurityError(f"无法读取目录 {directory}：{exc}") from exc
        for entry in entries:
            relative = f"{prefix}/{entry.name}" if prefix else entry.name
            path = Path(entry.path)
            if entry.is_symlink() or is_link_or_reparse(path):
                raise ArchiveSecurityError(f"目录包含链接或 reparse point：{path}")
            if not entry.is_dir(follow_symlinks=False):
                continue
            normalized = relative.replace("\\", "/")
            normalized_member_path(normalized)
            if include is None or include(normalized):
                directories.append(normalized)
            visit(path, relative)

    visit(root_path, "")
    directories.sort(key=lambda value: (value.count("/"), value.casefold(), value))
    return tuple(directories)


def manifest_hash(records: Sequence[FileDigest]) -> str:
    """对有序文件清单、大小和内容哈希计算聚合指纹。"""
    digest = hashlib.sha256()
    for record in sorted(
        records,
        key=lambda item: (item.relative_path.casefold(), item.relative_path),
    ):
        digest.update(record.relative_path.casefold().encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(record.size_bytes).encode("ascii"))
        digest.update(b"\0")
        digest.update(record.sha256.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def manifest_map(records: Sequence[FileDigest]) -> dict[str, FileDigest]:
    """按大小写折叠路径索引文件清单。"""
    return {record.relative_path.casefold(): record for record in records}


def copy_directory_contents(
    source: Path,
    destination: Path,
    *,
    include: Callable[[str], bool] | None = None,
    destination_exists: bool = False,
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
) -> tuple[FileDigest, ...]:
    """按预检后的普通文件排他复制目录内容，并返回目标清单。"""
    source_records = directory_file_manifest(source, include=include)
    source_directories = directory_path_manifest(source, include=include)
    total_bytes = sum(record.size_bytes for record in source_records)
    copied_total = 0
    destination_path = Path(destination)
    if destination_exists:
        if not destination_path.is_dir() or is_link_or_reparse(destination_path):
            raise ArchiveSecurityError(f"既有复制目标不是普通目录：{destination_path}")
    else:
        assert_no_link_components(destination_path.parent)
        destination_path.mkdir(parents=True, exist_ok=False)
        assert_no_link_components(destination_path)
    for relative_path in source_directories:
        create_safe_directory(destination_path, relative_path)
    for record in source_records:
        if cancel is not None and cancel():
            raise OperationCancelledError("操作已由调用方取消。")
        source_file = Path(source) / Path(*record.relative_path.split("/"))
        target_file, target_stream = open_safe_new_file(destination_path, record.relative_path)
        try:
            with source_file.open("rb") as source_stream:
                copied = copy_stream_limited(
                    source_stream,
                    target_stream,
                    total_state=[copied_total],
                    max_total_bytes=total_bytes,
                    progress=progress,
                    declared_total=total_bytes,
                )
        finally:
            target_stream.close()
        copied_total += copied
        if target_file.is_symlink() or sha256_file(target_file) != record.sha256:
            raise ArchiveSecurityError(f"目录复制后 SHA-256 不一致：{target_file}")
    if progress is not None:
        progress(total_bytes, total_bytes)
    return source_records


def copy_manifest_files(
    source: Path,
    destination: Path,
    records: Sequence[FileDigest],
    *,
    directories: Sequence[str] = (),
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
) -> None:
    """把指定文件指纹对应的普通文件排他复制到既有暂存目录。"""
    copied_total = 0
    total_bytes = sum(record.size_bytes for record in records)
    destination_path = Path(destination)
    for relative_path in directories:
        create_safe_directory(destination_path, relative_path)
    for record in records:
        if cancel is not None and cancel():
            raise OperationCancelledError("操作已由调用方取消。")
        source_file = Path(source) / Path(*record.relative_path.split("/"))
        target, target_stream = open_safe_new_file(destination_path, record.relative_path)
        try:
            with source_file.open("rb") as source_stream:
                copied = copy_stream_limited(
                    source_stream,
                    target_stream,
                    total_state=[copied_total],
                    max_total_bytes=max(total_bytes, copied_total),
                    progress=progress,
                    declared_total=total_bytes,
                )
        finally:
            target_stream.close()
        copied_total += copied
        if target.is_symlink() or sha256_file(target) != record.sha256:
            raise ArchiveSecurityError(f"文件复制后 SHA-256 不一致：{target}")
    if progress is not None:
        progress(total_bytes, total_bytes)


def create_directory_backup(
    source: Path,
    backup_root: Path,
    *,
    category: str,
    label: str,
) -> Path:
    """先复制并验证完整目录备份，成功后返回备份路径。"""
    source_path = Path(source)
    backup_parent = Path(backup_root) / category / label
    assert_no_link_components(backup_parent)
    backup_parent.mkdir(parents=True, exist_ok=True)
    assert_no_link_components(backup_parent)
    timestamp = timestamp_token()
    destination: Path | None = None
    for sequence in range(10_000):
        suffix = "" if sequence == 0 else f"_{sequence:03d}"
        candidate = backup_parent / f"{label}-{timestamp}{suffix}"
        if candidate.exists():
            continue
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        except Exception as exc:
            raise BackupError(f"无法创建目录备份 {candidate}：{exc}") from exc
        try:
            copy_directory_contents(source_path, candidate, destination_exists=True)
        except Exception as exc:
            shutil.rmtree(candidate, ignore_errors=True)
            raise BackupError(f"无法创建完整目录备份 {candidate}：{exc}") from exc
        destination = candidate
        break
    if destination is None:
        raise BackupError("同一秒内目录备份过多，无法生成唯一备份名。")

    source_manifest = directory_file_manifest(source_path)
    backup_manifest = directory_file_manifest(destination)
    source_directories = directory_path_manifest(source_path)
    backup_directories = directory_path_manifest(destination)
    if (
        manifest_hash(source_manifest) != manifest_hash(backup_manifest)
        or source_directories != backup_directories
    ):
        shutil.rmtree(destination, ignore_errors=True)
        raise BackupError("目录备份完整性与源目录指纹不一致。")
    return destination


def materialize_backup(source: Path, destination: Path) -> tuple[FileDigest, ...]:
    """把已验证备份复制到新的恢复暂存目录。"""
    if destination.exists():
        raise BackupError(f"恢复暂存目标已存在：{destination}")
    return copy_directory_contents(source, destination)


def unique_quarantine_path(parent: Path, label: str) -> Path:
    """在目标父目录创建唯一且不存在的隔离路径名。"""
    import secrets

    # Keep quarantine names shorter than the staging and payload path on Win32.
    for _ in range(100):
        candidate = parent / f".gohmm-old-{secrets.token_hex(5)}"
        if not candidate.exists():
            return candidate
    raise BackupError("无法生成唯一旧目录隔离路径。")


def new_staging_directory(parent: Path, *, prefix: str) -> Path:
    """在指定父目录中创建与最终目标同卷的排他暂存目录。"""
    parent_path = Path(parent)
    assert_no_link_components(parent_path)
    parent_path.mkdir(parents=True, exist_ok=True)
    assert_no_link_components(parent_path)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=parent_path))
