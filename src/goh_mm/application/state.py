"""GUI 与 CLI 共用的冻结应用状态模型。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from goh_mm.core.models import (
    AppConfig,
    CatalogueDiagnostic,
    ConflictSeverity,
    DependencyAnalysis,
    IndexResult,
    ModRecord,
    ModRef,
    OverlapPair,
    PoConflict,
    PresetRecord,
    ProcessStatus,
    ProfileInfo,
    SaveModReport,
    VfsConflict,
    VfsDeleteConflict,
    WorkshopChange,
    WorkshopMeta,
)

CatalogueStatus = Literal["not_loaded", "ready", "failed"]
ActiveStatus = Literal["not_loaded", "ready", "failed"]
IndexStatus = Literal["not_indexed", "ready", "partial", "failed"]
ConflictStatus = Literal["not_analyzed", "ready", "stale", "failed"]


@dataclass(frozen=True, slots=True)
class WorkbenchDiagnostic:
    """门面级隔离问题，不包含可变映射或容器。"""

    code: str
    message: str
    path: Path | None = None
    ref: ModRef | None = None


@dataclass(frozen=True, slots=True)
class CatalogueState:
    """模组库、Profile 与探测结果的不可变快照。"""

    status: CatalogueStatus
    records: tuple[ModRecord, ...]
    diagnostics: tuple[CatalogueDiagnostic, ...]
    profiles: tuple[ProfileInfo, ...]
    game_root: Path | None
    workshop_root: Path | None
    docs_root: Path | None
    game_version: str | None
    scanned_at: int | None
    revision: int
    build_id: str | None = None
    workshop_items: tuple[WorkshopMeta, ...] = ()
    workshop_changes: tuple[WorkshopChange, ...] = ()
    dlc: tuple[tuple[str, bool], ...] = ()

    @classmethod
    def empty(cls) -> CatalogueState:
        """构造尚未执行显式刷新的空状态。"""
        return cls(
            status="not_loaded",
            records=(),
            diagnostics=(),
            profiles=(),
            game_root=None,
            workshop_root=None,
            docs_root=None,
            game_version=None,
            scanned_at=None,
            revision=0,
            build_id=None,
        )


@dataclass(frozen=True, slots=True)
class ActiveEntry:
    """草稿中的单个 engine token 及其精确安装记录映射。"""

    token: str
    ref: ModRef | None
    record: ModRecord | None
    patch_id: int
    missing: bool
    missing_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ActiveState:
    """磁盘保存顺序与用户草稿分离的加载状态。"""

    status: ActiveStatus
    profile_id: str | None
    options_path: Path | None
    saved_tokens: tuple[str, ...]
    draft_entries: tuple[ActiveEntry, ...]
    duplicate_saved_tokens: tuple[str, ...]
    duplicate_draft_tokens: tuple[str, ...]
    dependencies: DependencyAnalysis | None
    dirty: bool
    loaded_at: int | None
    revision: int

    @classmethod
    def empty(cls) -> ActiveState:
        """构造尚未选择 Profile 的空加载状态。"""
        return cls(
            status="not_loaded",
            profile_id=None,
            options_path=None,
            saved_tokens=(),
            draft_entries=(),
            duplicate_saved_tokens=(),
            duplicate_draft_tokens=(),
            dependencies=None,
            dirty=False,
            loaded_at=None,
            revision=0,
        )

    @property
    def draft_tokens(self) -> tuple[str, ...]:
        """返回草稿完整 token，缺失项仍保留原位。"""
        return tuple(entry.token for entry in self.draft_entries)

    @property
    def draft_refs(self) -> tuple[ModRef, ...]:
        """返回可解析为安装记录的草稿引用。"""
        return tuple(
            entry.ref for entry in self.draft_entries if entry.ref is not None and not entry.missing
        )

    @property
    def all_draft_refs(self) -> tuple[ModRef, ...]:
        """按草稿顺序返回全部预期来源，包含 Missing 并拒绝无来源非法项。"""
        refs: list[ModRef] = []
        for entry in self.draft_entries:
            if entry.ref is None:
                raise ValueError(f"无法从 engine token {entry.token!r} 构造模组来源引用。")
            refs.append(entry.ref)
        return tuple(refs)

    @property
    def missing_entries(self) -> tuple[ActiveEntry, ...]:
        """返回仍需用户处理的缺失或来源不匹配条目。"""
        return tuple(entry for entry in self.draft_entries if entry.missing)


@dataclass(frozen=True, slots=True)
class ConflictSummary:
    """按四个 GoH 严重度计算的冻结计数。"""

    critical: int
    high: int
    medium: int
    low: int
    total: int

    @classmethod
    def from_conflicts(cls, conflicts: tuple[VfsConflict, ...]) -> ConflictSummary:
        """从完整冲突集合生成计数，不把未分析状态伪装为 0。"""
        counts = {
            ConflictSeverity.CRITICAL: 0,
            ConflictSeverity.HIGH: 0,
            ConflictSeverity.MEDIUM: 0,
            ConflictSeverity.LOW: 0,
        }
        for conflict in conflicts:
            counts[conflict.severity] += 1
        return cls(
            critical=counts[ConflictSeverity.CRITICAL],
            high=counts[ConflictSeverity.HIGH],
            medium=counts[ConflictSeverity.MEDIUM],
            low=counts[ConflictSeverity.LOW],
            total=len(conflicts),
        )


@dataclass(frozen=True, slots=True)
class ConflictState:
    """冲突分析结果及其对应的草稿 revision。"""

    status: ConflictStatus
    profile_id: str | None
    revision: int
    conflicts: tuple[VfsConflict, ...]
    summary: ConflictSummary | None
    severity_filter: ConflictSeverity | None
    analyzed_at: int | None
    stale: bool
    error: str | None = None
    delete_conflicts: tuple[VfsDeleteConflict, ...] = ()
    overlap_pairs: tuple[OverlapPair, ...] = ()
    po_conflicts: tuple[PoConflict, ...] = ()
    po_issues: tuple[str, ...] = ()

    @classmethod
    def empty(cls) -> ConflictState:
        """构造尚未进行冲突分析的状态。"""
        return cls(
            status="not_analyzed",
            profile_id=None,
            revision=0,
            conflicts=(),
            summary=None,
            severity_filter=None,
            analyzed_at=None,
            stale=False,
            delete_conflicts=(),
            overlap_pairs=(),
        )


@dataclass(frozen=True, slots=True)
class IndexState:
    """当前 Profile 的 VFS 索引构建结果。"""

    status: IndexStatus
    profile_id: str | None
    revision: int
    results: tuple[IndexResult, ...]
    sources: tuple[str, ...]
    completed_at: int | None
    stale: bool = False
    error: str | None = None

    @classmethod
    def empty(cls) -> IndexState:
        """构造尚未检查或建立索引的状态。"""
        return cls(
            status="not_indexed",
            profile_id=None,
            revision=0,
            results=(),
            sources=(),
            completed_at=None,
        )


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """apply_active 前拒绝写入的具体原因。"""

    code: str
    message: str
    ref: ModRef | None = None
    path: Path | None = None


@dataclass(frozen=True, slots=True)
class ActiveValidation:
    """依赖、目录与缺失项的完整只读校验结果。"""

    valid: bool
    issues: tuple[ValidationIssue, ...]
    dependency_analysis: DependencyAnalysis | None


@dataclass(frozen=True, slots=True)
class DependencyPlan:
    """自动补入可安装前置后的稳定拓扑候选。"""

    requested_refs: tuple[ModRef, ...]
    planned_refs: tuple[ModRef, ...]
    added_refs: tuple[ModRef, ...]
    analysis: DependencyAnalysis


@dataclass(frozen=True, slots=True)
class RefreshResult:
    """显式刷新结果；陈旧后台任务不会覆盖较新的草稿。"""

    applied: bool
    stale: bool
    state: WorkbenchState


@dataclass(frozen=True, slots=True)
class SnapshotPreview:
    """合法 options 快照与当前保存顺序的只读差异。"""

    snapshot_tokens: tuple[str, ...]
    current_tokens: tuple[str, ...]
    added_tokens: tuple[str, ...]
    removed_tokens: tuple[str, ...]
    order_changed: bool
    profile_id: str | None = None
    snapshot_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkbenchState:
    """GUI 可整体替换显示的冻结应用快照。"""

    revision: int
    config: AppConfig
    catalogue: CatalogueState
    active: ActiveState
    index: IndexState
    conflicts: ConflictState
    presets: tuple[PresetRecord, ...]
    issues: tuple[WorkbenchDiagnostic, ...]
    process_status: ProcessStatus | None
    refreshed_at: int | None


@dataclass(frozen=True, slots=True)
class SaveOrderDraftResult:
    """存档顺序写入草稿的只读结果；永远不会表示 options 已写入。"""

    can_apply: bool
    missing_tokens: tuple[str, ...]
    state: WorkbenchState
    report: SaveModReport
    options_written: bool = False
    message: str = ""
