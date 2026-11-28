"""领域异常层级。"""

from __future__ import annotations


class GohMMError(Exception):
    """GOH Mod Workbench 的基础异常。"""


class ProcessRunningError(GohMMError):
    """游戏或编辑器正在运行时拒绝危险写入。"""

    def __init__(self, process_name: str, pid: int | None = None) -> None:
        self.process_name = process_name
        self.pid = pid
        location = f"（PID: {pid}）" if pid is not None else ""
        super().__init__(f"检测到 {process_name} 正在运行{location}，已锁定写入。")


class GemParseError(GohMMError):
    """GEM 文本语法错误。"""

    def __init__(
        self,
        line: int,
        column: int,
        message: str,
        *,
        byte_offset: int | None = None,
    ) -> None:
        self.line = line
        self.column = column
        self.byte_offset = byte_offset
        self.message = message
        offset = f"，字节偏移 {byte_offset}" if byte_offset is not None else ""
        super().__init__(f"第 {line} 行第 {column} 列{offset}：{message}")


class GemEncodingError(GohMMError):
    """GEM 文件编码不受支持。"""


class AtomicWriteError(GohMMError):
    """原子写入或完整备份失败。"""


class BackupError(GohMMError):
    """写前备份创建失败。"""


class ConfigError(GohMMError):
    """配置文件损坏或不符合 Schema。"""


class ShareCodeError(GohMMError):
    """分享码格式错误、校验失败或超出安全上限。"""


class PresetError(GohMMError):
    """预设持久化操作失败。"""


class PresetNotFoundError(PresetError):
    """指定预设不存在。"""


class PresetConflictError(PresetError):
    """同名预设已存在且未明确允许覆盖。"""


class ArchiveSecurityError(GohMMError):
    """压缩包成员可能逃逸目标目录或使用不安全链接。"""


class SteamDiscoveryError(GohMMError):
    """无法可靠定位 Steam 或 GoH 安装。"""


class CatalogueError(GohMMError):
    """模组库无法读取或结构非法。"""


class VfsIndexError(GohMMError):
    """VFS 索引创建、读取或数据库事务失败。"""


class VfsCancelledError(VfsIndexError):
    """调用方主动取消 VFS 索引。"""


class VfsContentError(VfsIndexError):
    """VFS 记录缺失、越界或超过读取上限。"""


class VfsExportError(VfsContentError):
    """VFS 只读导出目标不合法或写入失败。"""


class VfsProtectedDestinationError(VfsExportError):
    """导出目标位于已知游戏或 Mod 根目录内。"""


class ConflictServiceError(GohMMError):
    """冲突分析或三方 Diff 无法完成。"""


class ThumbnailError(GohMMError):
    """缩略图加载或缓存失败。"""


class ThumbnailCancelledError(ThumbnailError):
    """调用方主动取消缩略图解码。"""


class DependencyCycleError(GohMMError):
    """依赖图含环，无法生成稳定拓扑顺序。"""

    def __init__(self, cycles: tuple[tuple[str, ...], ...]) -> None:
        self.cycles = cycles
        rendered = "；".join(" -> ".join(cycle) for cycle in cycles)
        super().__init__(f"检测到循环依赖，无法排序：{rendered}")
