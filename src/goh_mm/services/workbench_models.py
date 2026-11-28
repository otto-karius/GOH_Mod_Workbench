"""安全导入、文件摘要与启动服务的冻结领域模型。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ArchiveKind = Literal["folder", "zip", "7z", "tar", "tar.gz", "tgz", "rar"]


@dataclass(frozen=True, slots=True)
class ImportFile:
    """导入预览或最终安装中的单个普通文件。"""

    relative_path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True, slots=True)
class ImportPreview:
    """只读预检结果；不表示已经向游戏目录写入任何文件。"""

    source: Path
    archive_kind: ArchiveKind
    requested_target_name: str | None
    target_name: str
    target_name_confirmed: bool
    target_name_issue: str | None
    target_path: Path
    mod_name: str
    mod_info_relative_path: str
    files: tuple[ImportFile, ...]
    file_count: int
    total_bytes: int
    target_exists: bool
    warnings: tuple[str, ...] = ()

    @property
    def requires_target_name_confirmation(self) -> bool:
        """候选目标名是否仍需调用方明确采用后才能提交。"""
        return not self.target_name_confirmed


@dataclass(frozen=True, slots=True)
class ImportResult:
    """一次隔离导入的结果，包括备份与清理告警。"""

    source: Path
    preview: ImportPreview
    target_path: Path | None
    backup_path: Path | None
    cancelled: bool
    elapsed_ms: float
    cleanup_warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FileDigest:
    """文件相对路径、大小和 SHA-256 快照。"""

    relative_path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True, slots=True)
class LaunchRequest:
    """经过参数校验、即将交给注入执行器的启动请求。"""

    mode: Literal["steam", "exe"]
    target: str
    arguments: tuple[str, ...]
    working_directory: Path | None
    steam_uri: str | None


@dataclass(frozen=True, slots=True)
class LaunchResult:
    """显式启动请求的执行回执。"""

    request: LaunchRequest
    process_id: int | None = None


@dataclass(frozen=True, slots=True)
class ShortcutResult:
    """预设快捷方式生成结果。"""

    output_path: Path
    target_path: Path
    arguments: str
    icon_path: Path
