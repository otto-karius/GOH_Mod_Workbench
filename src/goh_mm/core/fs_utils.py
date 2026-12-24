"""安全文件系统操作：原子写入、完整备份与编码回退。"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import zipfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO

from goh_mm.core.exceptions import ArchiveSecurityError, AtomicWriteError, BackupError
from goh_mm.core.windows_security import explain_permission_error, is_permission_os_error

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
        "COM¹",
        "COM²",
        "COM³",
        "LPT¹",
        "LPT²",
        "LPT³",
    }
)
_WINDOWS_INVALID_FILENAME_CHARACTERS = frozenset('<>:"|?*')
ZipExtractionProgress = Callable[[int, int], None]


@dataclass(frozen=True, slots=True)
class _ZipEntryPlan:
    info: zipfile.ZipInfo
    relative_path: PurePosixPath
    is_directory: bool


def timestamp_token(moment: datetime | None = None) -> str:
    """返回秒级时间戳 `YYYYMMDD_HHMMSS`。"""
    return (moment or datetime.now()).strftime("%Y%m%d_%H%M%S")


def _fsync_file(file_path: Path) -> None:
    with file_path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def commit_temp_file(source: Path, target: Path, *, overwrite: bool) -> None:
    """Commit a completed same-directory file without a check/replace race."""
    if overwrite:
        os.replace(source, target)
    elif os.name == "nt":
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    overwrite: bool = True,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """使用同目录临时文件、flush、fsync 和 replace 原子写入。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor: int | None = None
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=target.parent,
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        commit_temp_file(temporary_path, target, overwrite=overwrite)
        temporary_path = None
        _fsync_directory(target.parent)
    except OSError as exc:
        detail = explain_permission_error(exc, target) if is_permission_os_error(exc) else str(exc)
        raise AtomicWriteError(f"无法原子写入 {target}：{detail}") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """以指定编码原子写入文本。"""
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: Path, data: Mapping[str, Any] | list[Any]) -> None:
    """以 UTF-8、可读缩进和 LF 原子写入 JSON。"""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


def _copy_to_new_file(source: Path, target: Path) -> None:
    """排他创建目标并复制完整内容，目标已存在时失败。"""
    with source.open("rb") as source_stream, target.open("xb") as target_stream:
        shutil.copyfileobj(source_stream, target_stream, length=1024 * 1024)
        target_stream.flush()
        os.fsync(target_stream.fileno())


def create_full_backup(
    source: Path,
    backup_dir: Path,
    *,
    prefix: str | None = None,
    moment: datetime | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> Path:
    """在写前创建完整备份；同秒重名自动追加 `_001` 等序号。"""
    source_path = Path(source)
    if not source_path.is_file():
        raise BackupError(f"待备份文件不存在：{source_path}")
    destination_dir = Path(backup_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    stem = prefix or source_path.stem
    suffix = source_path.suffix
    timestamp = timestamp_token(moment)

    destination: Path | None = None
    for sequence in range(10000):
        collision_suffix = "" if sequence == 0 else f"_{sequence:03d}"
        candidate = destination_dir / f"{stem}-{timestamp}{collision_suffix}{suffix}"
        try:
            _copy_to_new_file(source_path, candidate)
        except FileExistsError:
            continue
        except OSError as exc:
            raise BackupError(f"无法创建完整备份 {candidate}：{exc}") from exc
        destination = candidate
        break

    if destination is None:
        raise BackupError("同一秒内备份文件过多，无法生成唯一备份名。")

    if metadata is not None:
        metadata_path = destination.with_suffix(destination.suffix + ".json")
        try:
            atomic_write_json(metadata_path, metadata)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    _fsync_directory(destination_dir)
    return destination


def sha256_bytes(data: bytes) -> str:
    """计算字节内容 SHA-256。"""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """流式计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def decode_bytes_safely(data: bytes, *, strip_utf8_bom: bool = False) -> str:
    """按 UTF-8、GB18030、UTF-8 替换顺序安全解码。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode("gb18030")
        except UnicodeDecodeError:
            text = data.decode("utf-8", errors="replace")
    if strip_utf8_bom and text.startswith("\ufeff"):
        return text[1:]
    return text


def iter_decoded_lines(
    source: Path | BinaryIO,
    *,
    strip_utf8_bom: bool = False,
    max_bytes: int | None = None,
    max_lines: int | None = None,
) -> Iterator[str]:
    """逐行执行 UTF-8、GB18030、replace 解码，并支持日志头部上限。"""
    close_stream = False
    if isinstance(source, Path):
        stream = source.open("rb")
        close_stream = True
    else:
        stream = source
    bytes_read = 0
    line_count = 0
    try:
        while max_lines is None or line_count < max_lines:
            remaining = None if max_bytes is None else max_bytes - bytes_read
            if remaining is not None and remaining <= 0:
                break
            raw_line = stream.readline() if remaining is None else stream.readline(remaining)
            if not raw_line:
                break
            bytes_read += len(raw_line)
            line_count += 1
            yield decode_bytes_safely(raw_line, strip_utf8_bom=strip_utf8_bom)
    finally:
        if close_stream:
            stream.close()


def read_text_safely(path: Path, *, strip_utf8_bom: bool = False) -> str:
    """按行读取可能混合 UTF-8 与 GB18030 的文件。"""
    return "".join(
        iter_decoded_lines(
            Path(path),
            strip_utf8_bom=strip_utf8_bom,
        )
    )


def validate_archive_member(member_name: str) -> PurePosixPath:
    """拒绝路径逃逸及会被 Win32 规整为其他目标的成员名。"""
    normalized = member_name.replace("\\", "/")
    if not normalized:
        raise ArchiveSecurityError(f"压缩包成员名非法：{member_name!r}")
    windows_path = PureWindowsPath(member_name)
    posix_path = PurePosixPath(normalized)
    if windows_path.drive or posix_path.is_absolute() or normalized.startswith("/"):
        raise ArchiveSecurityError(f"压缩包成员使用绝对路径：{member_name}")
    raw_parts = normalized.split("/")
    if any(part == "" for part in raw_parts):
        raise ArchiveSecurityError(f"压缩包成员含空路径段：{member_name}")
    for part in raw_parts:
        if any(ord(character) < 32 or ord(character) == 127 for character in part):
            raise ArchiveSecurityError(f"压缩包成员路径含控制字符：{member_name}")
        if ":" in part:
            raise ArchiveSecurityError(f"压缩包成员路径含 NTFS 数据流或盘符冒号：{member_name}")
        if any(character in _WINDOWS_INVALID_FILENAME_CHARACTERS for character in part):
            raise ArchiveSecurityError(f"压缩包成员路径含 Windows 禁用字符：{member_name}")
        if part.endswith((" ", ".")):
            raise ArchiveSecurityError(
                f"压缩包成员路径段以空格或点结尾，可能被 Win32 规整：{member_name}"
            )
        canonical_part = part.rstrip(" .")
        if canonical_part in {".", ".."}:
            raise ArchiveSecurityError(f"压缩包成员试图跳出目标目录：{member_name}")
        device_name = part.split(".", maxsplit=1)[0].upper()
        if device_name in _WINDOWS_RESERVED_DEVICE_NAMES:
            raise ArchiveSecurityError(f"压缩包成员使用 Windows 保留设备名：{member_name}")
    return posix_path


def safe_join(root: Path, member_name: str) -> Path:
    """把已验证成员名安全拼接到根目录并再次检查边界。"""
    relative = validate_archive_member(member_name)
    root_path = Path(root).resolve()
    target = (root_path / Path(*relative.parts)).resolve()
    try:
        target.relative_to(root_path)
    except ValueError as exc:
        raise ArchiveSecurityError(f"压缩包成员逃逸目标目录：{member_name}") from exc
    return target


def _is_link_like(path: Path) -> bool:
    """识别 symlink、Windows junction 与其他 reparse point。"""
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ArchiveSecurityError(f"无法验证路径链接状态：{path}") from exc
    attributes = getattr(metadata, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and attributes & reparse_flag)


def assert_no_link_components(path: Path) -> None:
    current = path
    while True:
        if _is_link_like(current):
            raise ArchiveSecurityError(f"目标路径包含链接或 reparse point：{current}")
        parent = current.parent
        if parent == current:
            return
        current = parent


def _validate_existing_targets(destination: Path, plans: tuple[_ZipEntryPlan, ...]) -> None:
    assert_no_link_components(destination)
    if destination.exists() and not destination.is_dir():
        raise ArchiveSecurityError("解压目标必须是目录。")
    for plan in plans:
        parts = plan.relative_path.parts
        for index in range(len(parts)):
            target = destination.joinpath(*parts[: index + 1])
            is_final = index == len(parts) - 1
            assert_no_link_components(target)
            if not is_final:
                if target.exists() and not target.is_dir():
                    raise ArchiveSecurityError(f"解压目标父路径不是目录：{target}")
                continue
            if plan.is_directory:
                if target.exists() and not target.is_dir():
                    raise ArchiveSecurityError(f"目录成员与既有文件冲突：{target}")
            elif target.exists():
                raise ArchiveSecurityError(f"拒绝覆盖既有文件：{target}")


def _zip_entry_is_special(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(mode)
    if file_type == stat.S_IFLNK:
        return True
    if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
        return True
    return info.is_dir() and file_type not in {0, stat.S_IFDIR}


def _preflight_zip(
    archive: zipfile.ZipFile,
    destination: Path,
    *,
    max_total_bytes: int,
    max_members: int,
) -> tuple[_ZipEntryPlan, ...]:
    infos = archive.infolist()
    if len(infos) > max_members:
        raise ArchiveSecurityError("压缩包成员数量超过安全上限。")

    plans: list[_ZipEntryPlan] = []
    seen_names: dict[str, bool] = {}
    declared_total = 0
    for info in infos:
        raw_name = info.filename
        normalized_name = raw_name.rstrip("/\\")
        relative = validate_archive_member(normalized_name)
        is_directory = info.is_dir() or raw_name.endswith(("/", "\\"))
        if _zip_entry_is_special(info):
            raise ArchiveSecurityError(f"压缩包包含符号链接或非常规文件：{raw_name}")
        if info.flag_bits & 0x1:
            raise ArchiveSecurityError(f"不支持加密压缩包成员：{raw_name}")

        normalized_key = relative.as_posix().casefold()
        if normalized_key in seen_names:
            raise ArchiveSecurityError(f"压缩包包含大小写折叠后重名成员：{relative.as_posix()}")
        seen_names[normalized_key] = is_directory
        if not is_directory:
            if info.file_size < 0:
                raise ArchiveSecurityError(f"压缩包成员大小非法：{raw_name}")
            declared_total += info.file_size
            if declared_total > max_total_bytes:
                raise ArchiveSecurityError("压缩包声明解压总大小超过安全上限。")
        plans.append(
            _ZipEntryPlan(
                info=info,
                relative_path=relative,
                is_directory=is_directory,
            )
        )

    file_paths = {
        plan.relative_path.as_posix().casefold() for plan in plans if not plan.is_directory
    }
    for plan in plans:
        parts = plan.relative_path.parts
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index]).casefold()
            if prefix in file_paths:
                raise ArchiveSecurityError(
                    f"压缩包文件与子路径冲突：{plan.relative_path.as_posix()}"
                )
    _validate_existing_targets(destination, tuple(plans))
    return tuple(plans)


def safe_extract_zip(
    archive_path: Path,
    destination: Path,
    *,
    max_total_bytes: int = 20 * 1024**3,
    max_members: int = 200_000,
    progress: ZipExtractionProgress | None = None,
) -> tuple[Path, ...]:
    """预检并安全解压 ZIP；流式限额且绝不覆盖目标既有文件。"""
    if max_total_bytes < 0 or max_members < 0:
        raise ValueError("解压安全上限不能为负数。")
    source_archive = Path(archive_path)
    destination_path = Path(destination)
    if not source_archive.is_file():
        raise ArchiveSecurityError(f"压缩包不存在：{source_archive}")

    staging_root: Path | None = None
    created_files: list[Path] = []
    created_directories: list[Path] = []
    plans: tuple[_ZipEntryPlan, ...] = ()
    committed = False
    try:
        with zipfile.ZipFile(source_archive) as archive:
            plans = _preflight_zip(
                archive,
                destination_path,
                max_total_bytes=max_total_bytes,
                max_members=max_members,
            )
            missing_directories: list[Path] = []
            current_directory = destination_path
            while not current_directory.exists():
                missing_directories.append(current_directory)
                current_directory = current_directory.parent
            if current_directory.is_symlink() or not current_directory.is_dir():
                raise ArchiveSecurityError(f"解压目标路径非法：{destination_path}")
            for directory in reversed(missing_directories):
                directory.mkdir()
                created_directories.append(directory)
            staging_root = Path(tempfile.mkdtemp(prefix=".gohmm-extract-", dir=destination_path))
            total_bytes = sum(plan.info.file_size for plan in plans if not plan.is_directory)
            processed_bytes = 0
            if progress is not None:
                progress(0, total_bytes)

            for plan in plans:
                target = staging_root.joinpath(*plan.relative_path.parts)
                if plan.is_directory:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with archive.open(plan.info, "r") as source, target.open("xb") as output:
                        while chunk := source.read(1024 * 1024):
                            processed_bytes += len(chunk)
                            if processed_bytes > max_total_bytes:
                                raise ArchiveSecurityError("压缩包实际解压大小超过安全上限。")
                            output.write(chunk)
                            if progress is not None:
                                progress(processed_bytes, total_bytes)
                        output.flush()
                        os.fsync(output.fileno())
                except ArchiveSecurityError:
                    raise
                except (
                    EOFError,
                    NotImplementedError,
                    RuntimeError,
                    zipfile.BadZipFile,
                ) as exc:
                    raise ArchiveSecurityError(f"压缩包成员解压失败：{plan.info.filename}") from exc

            _validate_existing_targets(destination_path, plans)
            for plan in sorted(
                (item for item in plans if item.is_directory),
                key=lambda item: len(item.relative_path.parts),
            ):
                target = destination_path.joinpath(*plan.relative_path.parts)
                if not target.exists():
                    target.mkdir(parents=True)
                    created_directories.append(target)

            for plan in (item for item in plans if not item.is_directory):
                target = destination_path.joinpath(*plan.relative_path.parts)
                missing_parent = target.parent
                missing_parents: list[Path] = []
                while not missing_parent.exists() and missing_parent != destination_path:
                    missing_parents.append(missing_parent)
                    missing_parent = missing_parent.parent
                for missing_directory in reversed(missing_parents):
                    missing_directory.mkdir()
                    created_directories.append(missing_directory)
                assert_no_link_components(target.parent)
                try:
                    with (
                        (staging_root.joinpath(*plan.relative_path.parts)).open("rb") as source,
                        target.open("xb") as output,
                    ):
                        created_files.append(target)
                        shutil.copyfileobj(source, output, length=1024 * 1024)
                        output.flush()
                        os.fsync(output.fileno())
                except FileExistsError as exc:
                    raise ArchiveSecurityError(f"拒绝覆盖既有文件：{target}") from exc

            if progress is not None:
                progress(processed_bytes, total_bytes)
            extracted_paths = tuple(
                destination_path.joinpath(*plan.relative_path.parts) for plan in plans
            )
            committed = True
            return extracted_paths
    except (OSError, zipfile.BadZipFile) as exc:
        if isinstance(exc, ArchiveSecurityError):
            raise
        raise ArchiveSecurityError(f"无法安全解压 ZIP：{exc}") from exc
    finally:
        if staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)
        if not committed:
            for file_path in reversed(created_files):
                file_path.unlink(missing_ok=True)
            for directory in reversed(created_directories):
                with contextlib.suppress(OSError):
                    directory.rmdir()


def replace_directory_atomic(source: Path, target: Path) -> None:
    """原子替换目录；若源与目标跨卷（EXDEV），先同盘暂存拷贝后再替换。"""
    source_path = Path(source)
    target_path = Path(target)
    try:
        os.replace(source_path, target_path)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            if is_permission_os_error(exc):
                raise PermissionError(explain_permission_error(exc, target_path)) from exc
            raise
    target_path.parent.mkdir(parents=True, exist_ok=True)
    same_volume_stage = Path(tempfile.mkdtemp(prefix=".gohmm-move-", dir=target_path.parent))
    staged_copy = same_volume_stage / "payload"
    try:
        shutil.copytree(source_path, staged_copy, symlinks=False)
        os.replace(staged_copy, target_path)
    except OSError as exc:
        if is_permission_os_error(exc):
            raise PermissionError(explain_permission_error(exc, target_path)) from exc
        raise
    finally:
        shutil.rmtree(same_volume_stage, ignore_errors=True)
    shutil.rmtree(source_path, ignore_errors=True)
