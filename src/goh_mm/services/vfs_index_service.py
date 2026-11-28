"""GoH VFS 增量索引、只读内容读取与安全导出。"""

from __future__ import annotations

import contextlib
import gc
import hashlib
import io
import json
import os
import re
import sqlite3
import threading
import time
import zipfile
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, Literal, cast

from goh_mm.core.constants import (
    FALLBACK_LAST_ARCHIVE_NAMES,
    VANILLA_SOURCE_KEY,
    VFS_EXPORT_LIMIT,
    VFS_ROOTS,
)
from goh_mm.core.exceptions import (
    VfsCancelledError,
    VfsContentError,
    VfsExportError,
    VfsIndexError,
    VfsProtectedDestinationError,
)
from goh_mm.core.fs_utils import atomic_write_bytes, iter_decoded_lines
from goh_mm.core.models import (
    IndexResult,
    IndexSourceSummary,
    ModRecord,
    VfsEntry,
)

IndexProgress = Callable[[int, int], None]
CancelCheck = Callable[[], bool]
MountOrder = Sequence[str | Path]
_IndexRow = tuple[str, str, str, str | None, int, int]

_MOUNT_PATTERN = re.compile(
    r"Mount package\s+(?P<path>.+?)\s+with\s+\d+\s+entries",
    re.IGNORECASE,
)
_MOUNT_LOG_TAIL_BYTES = 128 * 1024
_INDEX_GC_LOCK = threading.Lock()
_INDEX_PAGE_SIZE = 16384
_SOURCE_INDEX_SQL = "CREATE INDEX idx_vfs_entries_source ON vfs_entries(source_key)"


@dataclass(frozen=True, slots=True)
class _PhysicalFile:
    path: Path
    relative_path: str
    area: Literal["resource", "localizations", "patch"]
    kind: Literal["archive", "patch", "scatter"]
    member_prefix: str
    size: int
    mtime_ns: int


def _normalize_vfs_path(value: str) -> str:
    text = value.replace("\\", "/").strip().lower()
    return _normalize_lower_vfs_path(text)


def _normalize_lower_vfs_path(text: str) -> str:
    """验证已转小写的逻辑路径并返回其规范形式。"""
    if not text or text.startswith("/"):
        raise VfsIndexError(f"VFS 路径非法：{text!r}")
    if ".." not in text and "//" not in text and "\x00" not in text:
        return text
    normalized = text
    if normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    if (
        not normalized
        or "\x00" in normalized
        or "//" in normalized
        or normalized in {".", ".."}
        or normalized.startswith(("./", "../"))
        or normalized.endswith(("/.", "/.."))
        or "/./" in normalized
        or "/../" in normalized
    ):
        raise VfsIndexError(f"VFS 路径包含空段、控制字符或父目录跳转：{text!r}")
    return normalized


def _strip_leading_directory(path: str, directory: str) -> str | None:
    parts = path.split("/")
    if parts and parts[0].casefold() == directory.casefold():
        return "/".join(parts[1:])
    return None


def _scatter_vfs_path(file: _PhysicalFile) -> str:
    if file.area == "localizations":
        return _normalize_vfs_path(file.relative_path)
    stripped = _strip_leading_directory(file.relative_path, "resource")
    if stripped is None:
        raise VfsIndexError(f"无法展平散文件路径：{file.relative_path}")
    return _normalize_vfs_path(stripped)


def _resolve_inside(root: Path, relative_path: str) -> Path:
    root_path = root.resolve()
    target = root_path.joinpath(*PurePosixPath(relative_path).parts).resolve()
    try:
        target.relative_to(root_path)
    except ValueError as exc:
        raise VfsIndexError(f"物理路径逃逸索引源根目录：{relative_path}") from exc
    return target


@contextmanager
def _suspend_gc() -> Generator[None]:
    """索引构建期间暂停循环 GC，并串行化进程内构建调用。"""
    with _INDEX_GC_LOCK:
        was_enabled = gc.isenabled()
        if was_enabled:
            gc.disable()
        try:
            yield
        finally:
            if was_enabled:
                gc.enable()


class VfsIndexService:
    """管理一个 SQLite VFS 索引库及其增量源替换事务。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA temp_store = MEMORY")
        connection.execute("PRAGMA cache_size = -262144")
        connection.execute("PRAGMA cache_spill = OFF")
        connection.execute("PRAGMA mmap_size = 268435456")
        connection.execute("PRAGMA threads = 4")
        return connection

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection]:
        """提供一个退出时必定关闭的连接上下文。"""
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        new_database = not self.db_path.is_file() or self.db_path.stat().st_size == 0
        migrate_source_index = False
        try:
            with closing(sqlite3.connect(self.db_path, timeout=30)) as connection:
                connection.execute("PRAGMA temp_store = MEMORY")
                if new_database:
                    connection.execute(f"PRAGMA page_size = {_INDEX_PAGE_SIZE}")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS index_sources (
                        source_key       TEXT PRIMARY KEY,
                        root_path        TEXT NOT NULL,
                        fingerprint      TEXT NOT NULL,
                        entry_count      INTEGER NOT NULL,
                        indexed_at       INTEGER NOT NULL,
                        archive_count    INTEGER NOT NULL DEFAULT 0,
                        raw_entry_count  INTEGER NOT NULL DEFAULT 0,
                        mount_order_json TEXT NOT NULL DEFAULT '[]',
                        is_vanilla       INTEGER NOT NULL DEFAULT 0
                    );

                    CREATE TABLE IF NOT EXISTS vfs_entries (
                        source_key        TEXT NOT NULL,
                        vfs_path          TEXT NOT NULL,
                        container_relpath TEXT NOT NULL,
                        member_name       TEXT,
                        is_archive        INTEGER NOT NULL DEFAULT 0,
                        file_size         INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (source_key, vfs_path)
                    ) WITHOUT ROWID;

                    CREATE INDEX IF NOT EXISTS idx_vfs_entries_path
                        ON vfs_entries(vfs_path);
                    CREATE INDEX IF NOT EXISTS idx_vfs_entries_source
                        ON vfs_entries(source_key);
                    """
                )
                if new_database:
                    connection.commit()
                    return
                columns = {
                    cast(str, row[1])
                    for row in connection.execute("PRAGMA table_info(index_sources)")
                }
                additions = {
                    "archive_count": "INTEGER NOT NULL DEFAULT 0",
                    "raw_entry_count": "INTEGER NOT NULL DEFAULT 0",
                    "mount_order_json": "TEXT NOT NULL DEFAULT '[]'",
                    "is_vanilla": "INTEGER NOT NULL DEFAULT 0",
                }
                for column, declaration in additions.items():
                    if column not in columns:
                        connection.execute(
                            f"ALTER TABLE index_sources ADD COLUMN {column} {declaration}"
                        )
                source_index = connection.execute(
                    """
                    SELECT sql
                    FROM sqlite_master
                    WHERE type = 'index' AND name = 'idx_vfs_entries_source'
                    """
                ).fetchone()
                source_index_sql = cast(str, source_index[0]) if source_index is not None else ""
                migrate_source_index = not source_index_sql or bool(
                    re.search(r"\bWHERE\b", source_index_sql, re.IGNORECASE)
                )
                connection.commit()
            if migrate_source_index:
                with closing(sqlite3.connect(self.db_path, timeout=30)) as migration:
                    migration.execute("PRAGMA temp_store = MEMORY")
                    migration.execute("BEGIN IMMEDIATE")
                    try:
                        migration.execute("DROP INDEX IF EXISTS idx_vfs_entries_source")
                        migration.execute(_SOURCE_INDEX_SQL)
                        migration.commit()
                    except BaseException:
                        migration.rollback()
                        raise
        except (OSError, sqlite3.Error) as exc:
            raise VfsIndexError(f"无法初始化 VFS 索引数据库：{exc}") from exc

    def index_source(
        self,
        source_key: str,
        root_path: Path,
        *,
        vanilla: bool = False,
        mount_order: MountOrder | None = None,
        progress: IndexProgress | None = None,
        cancel: CancelCheck | None = None,
    ) -> IndexResult:
        """暂停临时对象 GC 后执行一次完整源索引构建。"""
        with _suspend_gc():
            return self._index_source_impl(
                source_key,
                root_path,
                vanilla=vanilla,
                mount_order=mount_order,
                progress=progress,
                cancel=cancel,
            )

    def _index_source_impl(
        self,
        source_key: str,
        root_path: Path,
        *,
        vanilla: bool = False,
        mount_order: MountOrder | None = None,
        progress: IndexProgress | None = None,
        cancel: CancelCheck | None = None,
    ) -> IndexResult:
        """只读扫描一个源，并在完整构建成功后原子替换旧索引。"""
        started = time.perf_counter()
        normalized_key = source_key.strip()
        if not normalized_key:
            raise VfsIndexError("索引源键不能为空。")
        root = Path(root_path).expanduser().resolve()
        self._check_cancel(cancel)
        if not root.is_dir():
            return self._remove_source(normalized_key, root, vanilla, started)

        physical_files = self._collect_physical_files(root, vanilla)
        self._check_cancel(cancel)
        archives = [item for item in physical_files if item.kind == "archive"]
        patches = sorted(
            (item for item in physical_files if item.kind == "patch"),
            key=lambda item: (int(Path(item.relative_path).stem), item.relative_path.casefold()),
        )
        scatter = [item for item in physical_files if item.kind == "scatter"]
        ordered_archives = self._order_archives(archives, root, mount_order, vanilla)
        process_order = (*ordered_archives, *scatter, *patches)
        actual_mount_order = tuple(
            item.relative_path for item in process_order if item.kind != "scatter"
        )
        fingerprint = self._fingerprint(root, physical_files, actual_mount_order)

        existing = self.source_summary(normalized_key)
        if (
            existing is not None
            and existing.fingerprint == fingerprint
            and existing.root_path == root
            and existing.mount_order == actual_mount_order
        ):
            return IndexResult(
                source_key=normalized_key,
                root_path=root,
                fingerprint=fingerprint,
                entry_count=existing.entry_count,
                archive_count=existing.archive_count,
                raw_entry_count=existing.raw_entry_count,
                mount_order=existing.mount_order,
                vanilla=existing.vanilla,
                changed=False,
                removed=False,
                indexed_at=existing.indexed_at,
                elapsed_ms=(time.perf_counter() - started) * 1000,
            )

        total_files = len(process_order)
        if progress is not None:
            progress(0, total_files)
        records: dict[str, _IndexRow] = {}
        raw_entry_count = 0
        archive_count = 0
        for processed, physical in enumerate(process_order, start=1):
            self._check_cancel(cancel)
            if physical.kind in {"archive", "patch"}:
                archive_count += 1
                try:
                    try:
                        archive_stream = zipfile.ZipFile(
                            physical.path,
                            metadata_encoding="ascii",
                        )
                    except UnicodeDecodeError:
                        archive_stream = zipfile.ZipFile(physical.path)
                    with archive_stream as archive:
                        infos = archive.infolist()
                        raw_entry_count += len(infos)
                        for info in infos:
                            filename = info.filename
                            if filename.endswith("/"):
                                continue
                            member = filename
                            if "\\" in member:
                                member = member.replace("\\", "/")
                            if member.startswith("/"):
                                member = member.lstrip("/")
                            logical = member.lower()
                            if not logical:
                                continue
                            if physical.kind == "patch" and logical.casefold() == ".patch":
                                continue
                            if logical.startswith("resource/"):
                                logical = logical[9:]
                            if not logical:
                                continue
                            if physical.area == "localizations":
                                if not logical.startswith("localizations/"):
                                    logical = f"localizations/{logical}"
                            elif physical.area == "resource" and not logical.startswith(
                                "localizations/"
                            ):
                                separator = logical.find("/")
                                first_component = logical if separator < 0 else logical[:separator]
                                if first_component not in VFS_ROOTS and physical.member_prefix:
                                    logical = f"{physical.member_prefix}/{logical}"
                            records[logical] = (
                                normalized_key,
                                logical,
                                physical.relative_path,
                                filename,
                                1,
                                info.file_size,
                            )
                except (OSError, zipfile.BadZipFile) as exc:
                    raise VfsIndexError(f"索引归档失败：{physical.relative_path}：{exc}") from exc
            else:
                raw_entry_count += 1
                logical = _scatter_vfs_path(physical)
                records[logical] = (
                    normalized_key,
                    logical,
                    physical.relative_path,
                    None,
                    0,
                    physical.size,
                )
            if progress is not None:
                progress(processed, total_files)

        indexed_at = int(time.time())
        self._replace_source(
            source_key=normalized_key,
            root=root,
            fingerprint=fingerprint,
            archive_count=archive_count,
            raw_entry_count=raw_entry_count,
            mount_order=actual_mount_order,
            vanilla=vanilla,
            indexed_at=indexed_at,
            records=records,
            cancel=cancel,
        )
        return IndexResult(
            source_key=normalized_key,
            root_path=root,
            fingerprint=fingerprint,
            entry_count=len(records),
            archive_count=archive_count,
            raw_entry_count=raw_entry_count,
            mount_order=actual_mount_order,
            vanilla=vanilla,
            changed=True,
            removed=False,
            indexed_at=indexed_at,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    def index_vanilla(
        self,
        game_root: Path,
        *,
        mount_order: MountOrder | None = None,
        game_log_path: Path | None = None,
        progress: IndexProgress | None = None,
        cancel: CancelCheck | None = None,
    ) -> IndexResult:
        """索引游戏 resource/localizations，并按日志或确定性后备顺序挂载。"""
        normalized_root = Path(game_root).expanduser().resolve()
        effective_order = mount_order
        if effective_order is None and game_log_path is not None:
            effective_order = self.mount_order_from_log(game_log_path, normalized_root)
        return self.index_source(
            VANILLA_SOURCE_KEY,
            normalized_root,
            vanilla=True,
            mount_order=effective_order,
            progress=progress,
            cancel=cancel,
        )

    def index_mod(
        self,
        record: ModRecord,
        *,
        mount_order: MountOrder | None = None,
        progress: IndexProgress | None = None,
        cancel: CancelCheck | None = None,
    ) -> IndexResult:
        """索引一个 ModRecord 的资源、补丁和本地化。"""
        return self.index_source(
            str(record.ref),
            record.folder_path,
            vanilla=False,
            mount_order=mount_order,
            progress=progress,
            cancel=cancel,
        )

    def sources(self) -> tuple[str, ...]:
        """返回全部已索引源键。"""
        try:
            with self._connection() as connection:
                rows = connection.execute(
                    "SELECT source_key FROM index_sources ORDER BY source_key"
                ).fetchall()
        except sqlite3.Error as exc:
            raise VfsIndexError(f"无法读取索引源列表：{exc}") from exc
        return tuple(cast(str, row["source_key"]) for row in rows)

    def source_summary(self, source_key: str) -> IndexSourceSummary | None:
        """读取单个源的持久化摘要。"""
        try:
            with self._connection() as connection:
                row = connection.execute(
                    "SELECT * FROM index_sources WHERE source_key = ?",
                    (source_key,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise VfsIndexError(f"无法读取索引源摘要：{exc}") from exc
        if row is None:
            return None
        return self._summary_from_row(row)

    def paths_for_source(self, source_key: str) -> frozenset[str]:
        """返回源内全部唯一逻辑路径。"""
        try:
            with self._connection() as connection:
                rows = connection.execute(
                    "SELECT vfs_path FROM vfs_entries WHERE source_key = ?",
                    (source_key,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise VfsIndexError(f"无法读取源 VFS 路径：{exc}") from exc
        return frozenset(cast(str, row["vfs_path"]) for row in rows)

    def entries(
        self,
        source_key: str,
        paths: Iterable[str] | None = None,
    ) -> tuple[VfsEntry, ...]:
        """读取源内全部或指定逻辑路径记录。"""
        try:
            with self._connection() as connection:
                if paths is None:
                    rows = connection.execute(
                        "SELECT * FROM vfs_entries WHERE source_key = ? ORDER BY vfs_path",
                        (source_key,),
                    ).fetchall()
                else:
                    normalized = sorted({_normalize_vfs_path(path) for path in paths})
                    connection.execute(
                        "CREATE TEMP TABLE requested_paths (vfs_path TEXT PRIMARY KEY)"
                    )
                    for start in range(0, len(normalized), 500):
                        chunk = normalized[start : start + 500]
                        connection.executemany(
                            "INSERT OR IGNORE INTO requested_paths(vfs_path) VALUES (?)",
                            ((path,) for path in chunk),
                        )
                    rows = connection.execute(
                        """
                        SELECT entries.*
                        FROM vfs_entries AS entries
                        JOIN requested_paths AS requested
                          ON requested.vfs_path = entries.vfs_path
                        WHERE entries.source_key = ?
                        ORDER BY entries.vfs_path
                        """,
                        (source_key,),
                    ).fetchall()
        except sqlite3.Error as exc:
            raise VfsIndexError(f"无法读取 VFS 条目：{exc}") from exc
        return tuple(self._entry_from_row(row) for row in rows)

    def search(
        self,
        source_key: str,
        query: str,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> tuple[VfsEntry, ...]:
        """按逻辑路径子串搜索源内条目。"""
        if limit < 0 or limit > 10_000 or offset < 0:
            raise ValueError("搜索 limit 必须为 0–10000，offset 不能为负数。")
        normalized_query = query.replace("\\", "/").lower()
        try:
            with self._connection() as connection:
                rows = connection.execute(
                    """
                    SELECT * FROM vfs_entries
                    WHERE source_key = ? AND instr(vfs_path, ?) > 0
                    ORDER BY vfs_path
                    LIMIT ? OFFSET ?
                    """,
                    (source_key, normalized_query, limit, offset),
                ).fetchall()
        except sqlite3.Error as exc:
            raise VfsIndexError(f"无法搜索 VFS 条目：{exc}") from exc
        return tuple(self._entry_from_row(row) for row in rows)

    def read_bytes(
        self,
        source_key: str,
        vfs_path: str,
        *,
        max_bytes: int = 5_000_000,
    ) -> bytes:
        """在声明大小与实际读取两层上限内读取单个文件。"""
        if max_bytes < 0:
            raise ValueError("max_bytes 不能为负数。")
        normalized_path = _normalize_vfs_path(vfs_path)
        records = self.entries(source_key, (normalized_path,))
        if not records:
            raise VfsContentError(f"VFS 条目不存在：{source_key}::{normalized_path}")
        entry = records[0]
        if entry.file_size > max_bytes:
            raise VfsContentError(f"VFS 文件大小 {entry.file_size} 超过读取上限 {max_bytes}。")
        summary = self.source_summary(source_key)
        if summary is None:
            raise VfsContentError(f"索引源不存在：{source_key}")
        container = _resolve_inside(summary.root_path, entry.container_relpath)
        if not container.is_file():
            raise VfsContentError(f"索引源文件已不存在：{container}")

        if entry.is_archive:
            try:
                with zipfile.ZipFile(container) as archive:
                    info = archive.getinfo(cast(str, entry.member_name))
                    if info.file_size > max_bytes:
                        raise VfsContentError(
                            f"归档成员大小 {info.file_size} 超过读取上限 {max_bytes}。"
                        )
                    with archive.open(info) as stream:
                        return self._read_bounded(stream, max_bytes)
            except KeyError as exc:
                raise VfsContentError(f"归档成员不存在：{entry.member_name}") from exc
            except (OSError, zipfile.BadZipFile) as exc:
                raise VfsContentError(f"无法读取归档成员：{exc}") from exc
        with container.open("rb") as stream:
            return self._read_bounded(stream, max_bytes)

    def export_entry(
        self,
        source_key: str,
        vfs_path: str,
        destination: Path,
        *,
        overwrite: bool = False,
        max_bytes: int = VFS_EXPORT_LIMIT,
    ) -> Path:
        """只读导出一个 VFS 条目，禁止写入任何已知索引源根。"""
        target = Path(destination)
        if target.exists() and target.is_dir():
            target = target / PurePosixPath(vfs_path).name
        resolved_target = target.resolve()
        try:
            with self._connection() as connection:
                roots = [
                    Path(cast(str, row["root_path"])).resolve()
                    for row in connection.execute("SELECT root_path FROM index_sources")
                ]
        except sqlite3.Error as exc:
            raise VfsExportError(f"无法验证导出目标：{exc}") from exc
        for root in roots:
            if resolved_target == root or resolved_target.is_relative_to(root):
                raise VfsProtectedDestinationError(
                    f"拒绝把 VFS 文件导出到已知游戏或 Mod 根目录：{resolved_target}"
                )
        if target.exists() and not overwrite:
            raise VfsExportError(f"导出目标已存在，未允许覆盖：{target}")
        data = self.read_bytes(source_key, vfs_path, max_bytes=max_bytes)
        try:
            atomic_write_bytes(target, data)
        except Exception as exc:
            if isinstance(exc, VfsExportError):
                raise
            raise VfsExportError(f"无法导出 VFS 条目：{exc}") from exc
        return target

    @staticmethod
    def mount_order_from_log(game_log_path: Path, game_root: Path) -> tuple[str, ...]:
        """从最新一段 `Mount package` 日志提取相对游戏根目录的归档顺序。"""
        log_path = Path(game_log_path)
        root = Path(game_root).expanduser().resolve()
        if not log_path.is_file():
            return ()
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            start = max(0, size - _MOUNT_LOG_TAIL_BYTES)
            stream.seek(start)
            header = stream.read()
        if start > 0:
            first_newline = header.find(b"\n")
            header = header[first_newline + 1 :] if first_newline >= 0 else b""
        ordered: list[str] = []
        for line in iter_decoded_lines(io.BytesIO(header)):
            match = _MOUNT_PATTERN.search(line)
            if match is None:
                continue
            raw_path = Path(match.group("path").strip().strip('"'))
            try:
                relative = raw_path.resolve().relative_to(root)
            except (OSError, ValueError):
                continue
            if relative.suffix.casefold() == ".pak":
                value = relative.as_posix()
                if value not in ordered:
                    ordered.append(value)
        return tuple(ordered)

    def _remove_source(
        self,
        source_key: str,
        root: Path,
        vanilla: bool,
        started: float,
    ) -> IndexResult:
        existing = self.source_summary(source_key)
        try:
            with self._connection() as connection:
                connection.execute("PRAGMA locking_mode = EXCLUSIVE")
                connection.execute("BEGIN EXCLUSIVE")
                connection.execute("DELETE FROM vfs_entries WHERE source_key = ?", (source_key,))
                connection.execute("DELETE FROM index_sources WHERE source_key = ?", (source_key,))
                connection.commit()
        except sqlite3.Error as exc:
            raise VfsIndexError(f"删除失效索引源失败：{exc}") from exc
        return IndexResult(
            source_key=source_key,
            root_path=root,
            fingerprint="",
            entry_count=0,
            archive_count=0,
            raw_entry_count=0,
            mount_order=(),
            vanilla=vanilla,
            changed=existing is not None,
            removed=existing is not None,
            indexed_at=int(time.time()),
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )

    def _replace_source(
        self,
        *,
        source_key: str,
        root: Path,
        fingerprint: str,
        archive_count: int,
        raw_entry_count: int,
        mount_order: tuple[str, ...],
        vanilla: bool,
        indexed_at: int,
        records: dict[str, _IndexRow],
        cancel: CancelCheck | None,
    ) -> None:
        self._check_cancel(cancel)
        try:
            with self._connection() as connection:
                connection.execute("PRAGMA locking_mode = EXCLUSIVE")
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DROP INDEX IF EXISTS idx_vfs_entries_path")
                connection.execute("DROP INDEX IF EXISTS idx_vfs_entries_source")
                connection.execute("DELETE FROM vfs_entries WHERE source_key = ?", (source_key,))
                connection.execute(
                    """
                    INSERT INTO index_sources (
                        source_key, root_path, fingerprint, entry_count, indexed_at,
                        archive_count, raw_entry_count, mount_order_json, is_vanilla
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET
                        root_path = excluded.root_path,
                        fingerprint = excluded.fingerprint,
                        entry_count = excluded.entry_count,
                        indexed_at = excluded.indexed_at,
                        archive_count = excluded.archive_count,
                        raw_entry_count = excluded.raw_entry_count,
                        mount_order_json = excluded.mount_order_json,
                        is_vanilla = excluded.is_vanilla
                    """,
                    (
                        source_key,
                        str(root),
                        fingerprint,
                        len(records),
                        indexed_at,
                        archive_count,
                        raw_entry_count,
                        json.dumps(mount_order, ensure_ascii=False),
                        int(vanilla),
                    ),
                )
                self._check_cancel(cancel)
                connection.executemany(
                    """
                    INSERT INTO vfs_entries (
                        source_key, vfs_path, container_relpath, member_name,
                        is_archive, file_size
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    records.values(),
                )
                self._check_cancel(cancel)
                connection.execute("CREATE INDEX idx_vfs_entries_path ON vfs_entries(vfs_path)")
                connection.execute(_SOURCE_INDEX_SQL)
                connection.commit()
        except VfsCancelledError:
            raise
        except sqlite3.Error as exc:
            raise VfsIndexError(f"VFS 索引事务失败：{exc}") from exc

    def _collect_physical_files(self, root: Path, vanilla: bool) -> tuple[_PhysicalFile, ...]:
        collected: list[_PhysicalFile] = []
        areas: tuple[tuple[str, Literal["resource", "localizations"]], ...] = (
            ("resource", "resource"),
            ("localizations", "localizations"),
        )
        for directory_name, area in areas:
            directory = root / directory_name
            if not directory.is_dir():
                continue
            for current_root, directory_names, file_names in os.walk(
                directory,
                followlinks=False,
            ):
                current = Path(current_root)
                directory_names[:] = sorted(
                    (name for name in directory_names if not (current / name).is_symlink()),
                    key=str.casefold,
                )
                for file_name in sorted(file_names, key=str.casefold):
                    path = current / file_name
                    if path.is_symlink() or not path.is_file():
                        continue
                    suffix = path.suffix.casefold()
                    kind: Literal["archive", "scatter"] = (
                        "archive" if suffix == ".pak" else "scatter"
                    )
                    stat_result = path.stat()
                    relative_path = path.relative_to(root).as_posix()
                    member_prefix = ""
                    if area == "resource":
                        parent = PurePosixPath(relative_path).relative_to("resource").parent
                        member_prefix = "" if parent.as_posix() == "." else parent.as_posix()
                    collected.append(
                        _PhysicalFile(
                            path=path,
                            relative_path=relative_path,
                            area=area,
                            kind=kind,
                            member_prefix=member_prefix,
                            size=stat_result.st_size,
                            mtime_ns=stat_result.st_mtime_ns,
                        )
                    )
        if not vanilla:
            for path in sorted(root.glob("*.pat"), key=lambda item: item.name.casefold()):
                if path.is_symlink() or not path.is_file() or not path.stem.isdigit():
                    continue
                stat_result = path.stat()
                collected.append(
                    _PhysicalFile(
                        path=path,
                        relative_path=path.relative_to(root).as_posix(),
                        area="patch",
                        kind="patch",
                        member_prefix="",
                        size=stat_result.st_size,
                        mtime_ns=stat_result.st_mtime_ns,
                    )
                )
        return tuple(sorted(collected, key=lambda item: item.relative_path.casefold()))

    @staticmethod
    def _order_archives(
        archives: Sequence[_PhysicalFile],
        root: Path,
        mount_order: MountOrder | None,
        vanilla: bool,
    ) -> tuple[_PhysicalFile, ...]:
        remaining = list(archives)
        ordered: list[_PhysicalFile] = []
        if mount_order:
            tokens = tuple(mount_order)
            for token in tokens:
                raw = str(token).replace("\\", "/")
                candidate_path = Path(token)
                normalized = raw.strip().strip("/").casefold()
                if candidate_path.is_absolute():
                    with contextlib.suppress(ValueError):
                        normalized = (
                            candidate_path.resolve().relative_to(root).as_posix().casefold()
                        )
                matched = next(
                    (
                        item
                        for item in remaining
                        if item.relative_path.casefold() == normalized
                        or item.path.name.casefold() == normalized
                        or item.path.resolve().as_posix().casefold() == raw.casefold()
                    ),
                    None,
                )
                if matched is not None:
                    ordered.append(matched)
                    remaining.remove(matched)
        fallback = sorted(remaining, key=lambda item: _fallback_archive_key(item, vanilla))
        ordered.extend(fallback)
        return tuple(ordered)

    @staticmethod
    def _fingerprint(
        root: Path,
        files: Sequence[_PhysicalFile],
        mount_order: tuple[str, ...],
    ) -> str:
        digest = hashlib.sha256()
        digest.update(root.as_posix().casefold().encode("utf-8"))
        digest.update(b"\0")
        for item in mount_order:
            digest.update(item.encode("utf-8"))
            digest.update(b"\0")
        for file in sorted(files, key=lambda item: item.relative_path.casefold()):
            digest.update(file.relative_path.encode("utf-8"))
            digest.update(b"\0")
            digest.update(str(file.size).encode("ascii"))
            digest.update(b"\0")
            digest.update(str(file.mtime_ns).encode("ascii"))
            digest.update(b"\0")
        return digest.hexdigest()

    @staticmethod
    def _summary_from_row(row: sqlite3.Row) -> IndexSourceSummary:
        mount_order_raw = json.loads(cast(str, row["mount_order_json"]))
        mount_order = tuple(str(item) for item in mount_order_raw)
        return IndexSourceSummary(
            source_key=cast(str, row["source_key"]),
            root_path=Path(cast(str, row["root_path"])),
            fingerprint=cast(str, row["fingerprint"]),
            entry_count=int(row["entry_count"]),
            archive_count=int(row["archive_count"]),
            raw_entry_count=int(row["raw_entry_count"]),
            mount_order=mount_order,
            vanilla=bool(row["is_vanilla"]),
            indexed_at=int(row["indexed_at"]),
        )

    @staticmethod
    def _entry_from_row(row: sqlite3.Row) -> VfsEntry:
        return VfsEntry(
            source_key=cast(str, row["source_key"]),
            vfs_path=cast(str, row["vfs_path"]),
            container_relpath=cast(str, row["container_relpath"]),
            member_name=(cast(str, row["member_name"]) if row["member_name"] is not None else None),
            is_archive=bool(row["is_archive"]),
            file_size=int(row["file_size"]),
        )

    @staticmethod
    def _read_bounded(stream: IO[bytes], max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while chunk := stream.read(min(1024 * 1024, max_bytes - total + 1)):
            total += len(chunk)
            if total > max_bytes:
                raise VfsContentError(f"VFS 文件实际读取超过上限 {max_bytes} 字节。")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _check_cancel(cancel: CancelCheck | None) -> None:
        if cancel is not None and cancel():
            raise VfsCancelledError("VFS 索引已取消，旧索引保持不变。")


def _fallback_archive_key(file: _PhysicalFile, vanilla: bool) -> tuple[int, str]:
    relative = PurePosixPath(file.relative_path)
    last = int(relative.name.casefold() in FALLBACK_LAST_ARCHIVE_NAMES) if vanilla else 0
    return last, file.relative_path.casefold()
