"""存档审查与日志诊断服务的冻结返回模型。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from goh_mm.core.models import LogFinding, ModRef, SaveModReport

SaveScanIssueCode = Literal[
    "file_missing",
    "not_a_file",
    "invalid_zip",
    "missing_status",
    "duplicate_status",
    "status_too_large",
    "invalid_status_encoding",
    "invalid_status_syntax",
    "invalid_saveinfo",
    "io_error",
]
VfsLookupStatus = Literal[
    "not_requested",
    "index_unavailable",
    "indexed_no_match",
    "indexed_match",
]
CrashEvidenceKind = Literal[
    "exception_marker",
    "termination",
    "access_violation",
    "gui_stack",
    "version_header",
    "call_stack",
    "error_context",
]
CrashSaveAssociationStatus = Literal[
    "no_save_reports",
    "baseline_unavailable",
    "no_binding_difference",
    "candidate_differences",
]
SaveBaselineSource = Literal[
    "explicit_active_tokens",
    "options_set",
    "unavailable",
]
DependencyEvidenceCategory = Literal[
    "cycle",
    "missing",
    "version_mismatch",
]
DependencyEvidenceStatus = Literal["linked", "insufficient"]


@dataclass(frozen=True, slots=True)
class SaveScanIssue:
    """扫描单个存档时的隔离错误。"""

    save_path: Path
    code: SaveScanIssueCode
    message: str


@dataclass(frozen=True, slots=True)
class SaveScanResult:
    """一个 Profile 内成功报告与逐文件错误的不可变集合。"""

    reports: tuple[SaveModReport, ...]
    issues: tuple[SaveScanIssue, ...]


@dataclass(frozen=True, slots=True)
class SaveSyncPlan:
    """由存档绑定顺序生成的只读加载方案草稿。"""

    report: SaveModReport
    can_apply: bool
    load_tokens: tuple[str, ...]
    refs: tuple[ModRef, ...]
    missing_tokens: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RenderSettings:
    """从 options.set 提取的本机渲染设置摘要。"""

    adapter: str | None = None
    resolution: str | None = None
    antialiasing: str | None = None
    window_mode: str | None = None


@dataclass(frozen=True, slots=True)
class CacheInfo:
    """着色器缓存的只读统计与提醒状态。"""

    path: Path
    exists: bool
    file_count: int
    total_bytes: int
    last_modified: float | None
    size_warning: bool
    age_warning: bool


@dataclass(frozen=True, slots=True)
class ThirdPartyFile:
    """binaries/x64 中疑似第三方文件的线索。"""

    path: Path
    relative_path: str
    reason: str


@dataclass(frozen=True, slots=True)
class DiagnosticsIssue:
    """诊断过程中可展示的隔离问题。"""

    path: Path | None
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class CrashEvidenceLine:
    """同一崩溃段内的一条原始特征行及其物理行号。"""

    kind: CrashEvidenceKind
    line_number: int
    raw_text: str


@dataclass(frozen=True, slots=True)
class CrashEvidence:
    """按异常/启动边界隔离的结构化崩溃尾段证据。"""

    source_file: str
    start_line: int
    end_line: int
    lines: tuple[CrashEvidenceLine, ...]
    raw_excerpt: str


@dataclass(frozen=True, slots=True)
class SaveBindingDifference:
    """动态征服候选与单个 campaign 存档的只读绑定差异。"""

    save_path: Path
    save_name: str
    save_kind: Literal["campaign", "save"]
    saveinfo_version: int | None
    required_tokens: tuple[str, ...]
    active_tokens: tuple[str, ...] | None
    ready_tokens: tuple[str, ...]
    order_diff_tokens: tuple[str, ...]
    inactive_tokens: tuple[str, ...]
    missing_or_mismatch_tokens: tuple[str, ...]
    missing_saved_tokens: tuple[str, ...]
    extra_active_tokens: tuple[str, ...]
    order_diff: bool
    changed_refs: tuple[ModRef, ...]


@dataclass(frozen=True, slots=True)
class CrashSaveAssociation:
    """动态征服日志与存档扫描结果之间的非因果候选关联。"""

    status: CrashSaveAssociationStatus
    specific_save_identified: bool
    candidates: tuple[SaveBindingDifference, ...]
    message: str
    baseline_source: SaveBaselineSource
    baseline_note: str


@dataclass(frozen=True, slots=True)
class DependencyDiagnosticEvidence:
    """依赖/停用日志可连接到的结构证据，不代表关键词已证明根因。"""

    category: DependencyEvidenceCategory
    status: DependencyEvidenceStatus
    refs: tuple[ModRef, ...]
    tokens: tuple[str, ...]
    messages: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DiagnosticFinding:
    """保留原始日志摘录和 VFS 反查状态的一条诊断结果。"""

    finding: LogFinding
    raw_excerpt: str
    certainty: Literal["candidate", "noise"]
    vfs_lookup_status: VfsLookupStatus
    save_association: CrashSaveAssociation | None = None
    dependency_evidence: tuple[DependencyDiagnosticEvidence, ...] = ()


@dataclass(frozen=True, slots=True)
class MountedModsComparison:
    """game.log 最后启动实际挂载模组列表与当前 options.set 的对比结果。"""

    log_tokens: tuple[str, ...]
    options_tokens: tuple[str, ...]
    matches_current_options: bool
    only_in_log: tuple[str, ...]
    only_in_options: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DiagnosticsReport:
    """一次日志、渲染环境和缓存体检的冻结结果。"""

    findings: tuple[DiagnosticFinding, ...]
    render_settings: RenderSettings | None
    cache_info: CacheInfo | None
    third_party_files: tuple[ThirdPartyFile, ...]
    scanned_files: tuple[Path, ...]
    issues: tuple[DiagnosticsIssue, ...]
    scanned_at: int
    crash_evidence: tuple[CrashEvidence, ...] = ()
    mounted_comparison: MountedModsComparison | None = None
    steam_shader_cache: CacheInfo | None = None


@dataclass(frozen=True, slots=True)
class CacheClearResult:
    """着色器缓存备份清理的结果。"""

    cache_path: Path
    backup_path: Path | None
    preserved_paths: tuple[Path, ...]
    file_count: int
    total_bytes: int
    cleared: bool
    failure_reason: str | None = None


__all__ = [
    "CacheClearResult",
    "CacheInfo",
    "CrashEvidence",
    "CrashEvidenceKind",
    "CrashEvidenceLine",
    "CrashSaveAssociation",
    "CrashSaveAssociationStatus",
    "DependencyDiagnosticEvidence",
    "DependencyEvidenceCategory",
    "DependencyEvidenceStatus",
    "DiagnosticFinding",
    "DiagnosticsIssue",
    "DiagnosticsReport",
    "MountedModsComparison",
    "RenderSettings",
    "SaveBaselineSource",
    "SaveBindingDifference",
    "SaveScanIssue",
    "SaveScanIssueCode",
    "SaveScanResult",
    "SaveSyncPlan",
    "ThirdPartyFile",
    "VfsLookupStatus",
]
