"""options.set 安全写入、快照恢复与依赖拓扑引擎。"""

from __future__ import annotations

import heapq
import json
import logging
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from goh_mm.core.exceptions import BackupError, DependencyCycleError, GohMMError
from goh_mm.core.fs_utils import (
    assert_no_link_components,
    atomic_write_bytes,
    atomic_write_json,
    create_full_backup,
    sha256_bytes,
    sha256_file,
)
from goh_mm.core.gem_parser import (
    extract_first_value,
    parse_gem_bytes,
    read_mod_tokens,
    replace_options_mods,
)
from goh_mm.core.models import (
    DependencyAnalysis,
    DependencyIssue,
    DependencyIssueKind,
    ModRecord,
    ModRef,
    OptionsRestoreResult,
    OptionsSnapshot,
    OptionsSnapshotPreview,
    OptionsWriteResult,
)
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.catalogue_service import check_version_compatibility

logger = logging.getLogger(__name__)

__all__ = [
    "OptionsService",
    "analyze_dependencies",
    "check_version_compatibility",
    "stable_topological_sort",
]


class WriteGuard(Protocol):
    """可注入的游戏进程写锁。"""

    def ensure_stopped(self) -> None:
        """游戏运行时应抛出异常。"""


class OptionsServiceError(GohMMError):
    """options.set 操作失败。"""


class StaleOptionsError(OptionsServiceError):
    """读取后目标文件被外部程序修改。"""


class SnapshotValidationError(OptionsServiceError):
    """快照内容、哈希或归属校验失败。"""


@dataclass(frozen=True, slots=True)
class SnapshotSidecar:
    """快照旁车元数据 Schema。"""

    snapshot_id: str
    profile_id: str
    created_at: str
    reason: str
    mod_count: int
    sha256: str
    notes: str = ""


def _records_sequence(
    records: Sequence[ModRecord] | Mapping[ModRef, ModRecord],
) -> tuple[ModRecord, ...]:
    if isinstance(records, Mapping):
        return tuple(records.values())
    return tuple(records)


def _normalized_active(active_refs: Sequence[ModRef]) -> tuple[ModRef, ...]:
    seen: set[ModRef] = set()
    normalized: list[ModRef] = []
    for ref in active_refs:
        if ref in seen:
            continue
        seen.add(ref)
        normalized.append(ref)
    return tuple(normalized)


def _matches_requirement(record: ModRecord, requirement: str) -> bool:
    folded = requirement.strip().casefold()
    if not folded:
        return False
    # 兼容 mod_123456:0 / base_mod:0 等带补丁后缀的依赖写法
    base, sep, patch = folded.rpartition(":")
    normalized_req = base if (sep and base and patch.isdigit()) else folded
    candidates = {
        record.ref.mod_id.casefold(),
        record.display_name.casefold(),
        f"mod_{record.ref.mod_id}".casefold(),
    }
    if record.file_id and (file_id := record.file_id.strip().casefold()):
        candidates.add(file_id)
        candidates.add(f"mod_{file_id}")
    return normalized_req in candidates or folded in candidates


def _resolve_requirement(
    requirement: str,
    records: tuple[ModRecord, ...],
    active_positions: Mapping[ModRef, int],
) -> ModRef | None:
    candidates = [record.ref for record in records if _matches_requirement(record, requirement)]
    if not candidates:
        return None
    candidates.sort(
        key=lambda ref: (
            0 if ref in active_positions else 1,
            active_positions.get(ref, 10**9),
            str(ref).casefold(),
        )
    )
    return candidates[0]


def _dependency_edges(
    active: tuple[ModRef, ...],
    records: tuple[ModRecord, ...],
) -> tuple[dict[ModRef, set[ModRef]], tuple[DependencyIssue, ...]]:
    positions = {ref: index for index, ref in enumerate(active)}
    active_set = set(active)
    record_by_ref = {record.ref: record for record in records}
    dependencies: dict[ModRef, set[ModRef]] = {ref: set() for ref in active}
    issues: list[DependencyIssue] = []
    for index, dependent in enumerate(active):
        record = record_by_ref.get(dependent)
        if record is None:
            continue
        for requirement in record.requires:
            dependency = _resolve_requirement(requirement, records, positions)
            if dependency is None or dependency not in active_set:
                issues.append(
                    DependencyIssue(
                        kind=DependencyIssueKind.MISSING,
                        dependent=dependent,
                        dependency=dependency,
                        message=f"{dependent} 所需的模组 {requirement!r} 未安装或未激活。",
                        positions=(index,),
                    )
                )
                continue
            dependencies[dependent].add(dependency)
            dependency_index = positions[dependency]
            if dependency_index > index:
                issues.append(
                    DependencyIssue(
                        kind=DependencyIssueKind.INVERTED,
                        dependent=dependent,
                        dependency=dependency,
                        message=(f"{dependent} 位于前置模组 {dependency} 上方；前置项应更早加载。"),
                        positions=(index, dependency_index),
                    )
                )
    return dependencies, tuple(issues)


def _strongly_connected_components(graph: Mapping[ModRef, set[ModRef]]) -> list[tuple[ModRef, ...]]:
    index = 0
    indices: dict[ModRef, int] = {}
    lowlinks: dict[ModRef, int] = {}
    stack: list[ModRef] = []
    on_stack: set[ModRef] = set()
    components: list[tuple[ModRef, ...]] = []

    def visit(node: ModRef) -> None:
        nonlocal index
        indices[node] = index
        lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for dependency in graph.get(node, set()):
            if dependency not in indices:
                visit(dependency)
                lowlinks[node] = min(lowlinks[node], lowlinks[dependency])
            elif dependency in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[dependency])

        if lowlinks[node] != indices[node]:
            return
        component: list[ModRef] = []
        while stack:
            member = stack.pop()
            on_stack.remove(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1:
            components.append(tuple(reversed(component)))

    for node in graph:
        if node not in indices:
            visit(node)
    return components


def _stable_sort_graph(
    active: tuple[ModRef, ...],
    dependencies: Mapping[ModRef, set[ModRef]],
) -> tuple[tuple[ModRef, ...] | None, tuple[tuple[ModRef, ...], ...]]:
    positions = {ref: index for index, ref in enumerate(active)}
    dependents: dict[ModRef, set[ModRef]] = {ref: set() for ref in active}
    indegree: dict[ModRef, int] = {}
    for dependent, dependency_set in dependencies.items():
        indegree[dependent] = len(dependency_set)
        for dependency in dependency_set:
            dependents[dependency].add(dependent)

    heap = [(positions[ref], str(ref), ref) for ref in active if indegree[ref] == 0]
    heapq.heapify(heap)
    ordered: list[ModRef] = []
    while heap:
        _, _, node = heapq.heappop(heap)
        ordered.append(node)
        for dependent in sorted(
            dependents[node],
            key=lambda ref: (positions[ref], str(ref).casefold()),
        ):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(
                    heap,
                    (positions[dependent], str(dependent), dependent),
                )

    cycles = _strongly_connected_components(dependencies)
    if len(ordered) != len(active):
        unresolved = tuple(node for node in active if node not in ordered)
        if not cycles:
            cycles = tuple((node,) for node in unresolved)
        return None, tuple(cycles)
    return tuple(ordered), ()


def analyze_dependencies(
    active_refs: Sequence[ModRef],
    records: Sequence[ModRecord] | Mapping[ModRef, ModRecord],
) -> DependencyAnalysis:
    """检测缺失、倒置和环依赖，并生成稳定拓扑候选。"""
    active = _normalized_active(active_refs)
    record_tuple = _records_sequence(records)
    dependencies, base_issues = _dependency_edges(active, record_tuple)
    ordered, cycles = _stable_sort_graph(active, dependencies)
    cycle_issues = tuple(
        DependencyIssue(
            kind=DependencyIssueKind.CYCLE,
            dependent=cycle[0],
            dependency=cycle[1] if len(cycle) > 1 else cycle[0],
            message="检测到循环依赖：" + " -> ".join(str(ref) for ref in cycle),
            cycle=cycle,
        )
        for cycle in cycles
    )
    return DependencyAnalysis(
        active=active,
        issues=base_issues + cycle_issues,
        sorted_refs=ordered,
    )


def stable_topological_sort(
    active_refs: Sequence[ModRef],
    records: Sequence[ModRecord] | Mapping[ModRef, ModRecord],
) -> tuple[ModRef, ...]:
    """在依赖前置约束下最大程度保留用户原顺序。"""
    analysis = analyze_dependencies(active_refs, records)
    if analysis.sorted_refs is None:
        cycles = tuple(tuple(str(ref) for ref in issue.cycle) for issue in analysis.cycles)
        raise DependencyCycleError(cycles)
    return analysis.sorted_refs


class OptionsAtomicWriter:
    """Only commit a root mods replacement, after validating the protected backup."""

    def __init__(self, service: OptionsService) -> None:
        self.service = service

    def apply(
        self, tokens: Sequence[str], reason: str, source: tuple[Path, bytes] | None = None
    ) -> OptionsWriteResult:
        service = self.service
        path = service.options_path
        service.guard.ensure_stopped()
        assert_no_link_components(path)
        if path.name.casefold() != "options.set" or path.is_symlink() or path.stat().st_nlink != 1:
            raise OptionsServiceError("只允许写入独立的 options.set 文件。")
        original = path.read_bytes()
        replacement = replace_options_mods(original, tuple(tokens))
        changed = replacement.data != original
        snapshot = None
        if changed or source is not None:
            snapshot = service._create_snapshot(reason=reason)
            if snapshot is None or snapshot.sha256 != sha256_bytes(original):
                raise StaleOptionsError("保护快照与读取基线不一致。")

            def verify() -> None:
                assert_no_link_components(path)
                if path.stat().st_nlink != 1 or path.read_bytes() != original:
                    raise StaleOptionsError("备份期间 options.set 被其他程序修改。")
                if source is not None and service._validate_snapshot(source[0]) != source[1]:
                    raise StaleOptionsError("待恢复快照在备份期间被修改。")
                service.guard.ensure_stopped()

            verify()
            if changed:
                atomic_write_bytes(path, replacement.data, before_replace=verify)
        return OptionsWriteResult(
            options_path=path,
            changed=changed,
            snapshot=snapshot,
            normalized_tokens=replacement.normalized_tokens,
            duplicate_tokens=replacement.duplicate_tokens,
        )


class SnapshotStore:
    """工作台快照仓库。离线操作不持有游戏配置文件路径。"""

    def __init__(
        self, profile_id: str, snapshots_root: Path, *, guard: WriteGuard | None = None
    ) -> None:
        from goh_mm.core.fs_utils import validate_archive_member

        if len(validate_archive_member(profile_id).parts) != 1:
            raise SnapshotValidationError("Profile ID 必须是单一目录名。")
        self._profile_id = profile_id
        self.snapshots_root = Path(snapshots_root)
        self.guard = guard or ProcessGuard()
        self._write_lock = threading.RLock()

    @property
    def profile_id(self) -> str:
        return self._profile_id

    def export_snapshot(self, snapshot_id: str) -> Path:
        """导出经校验的完整原始字节到独立目录，禁止传入任意输出路径。"""
        with self._write_lock:
            self.guard.ensure_stopped()
            matches = [item for item in self.list_snapshots() if item.snapshot_id == snapshot_id]
            if len(matches) != 1:
                raise SnapshotValidationError("快照 ID 不存在或存在歧义。")
            data = self._validate_snapshot(matches[0].path)
            folder = self.snapshots_root / "offline-exports"
            if (
                folder.is_symlink()
                or folder.is_junction()
                or folder.resolve().parent != self.snapshots_root.resolve()
            ):
                raise SnapshotValidationError("离线目录不可重定向。")
            self.guard.ensure_stopped()
            folder.mkdir(exist_ok=True)
            target = Path(tempfile.mkdtemp(dir=folder, prefix="export-")) / "options.set.backup"
            atomic_write_bytes(target, data, before_replace=self.guard.ensure_stopped)
            return target

    def list_snapshots(self) -> tuple[OptionsSnapshot, ...]:
        """按时间倒序列出当前 Profile 快照。"""
        profile_dir = self.snapshots_root / self.profile_id
        assert_no_link_components(profile_dir)
        if not profile_dir.is_dir():
            return ()
        snapshots: list[OptionsSnapshot] = []
        for path in profile_dir.glob("options-*.set"):
            metadata_path = path.with_suffix(path.suffix + ".json")
            assert_no_link_components(path)
            assert_no_link_components(metadata_path)
            reason = ""
            created_at = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
            mod_count = 0
            notes = ""
            if metadata_path.is_file():
                try:
                    raw = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = {}
                if isinstance(raw, Mapping):
                    reason_value = raw.get("reason", "")
                    created_value = raw.get("created_at", created_at)
                    count_value = raw.get("mod_count", 0)
                    notes_value = raw.get("notes", "")
                    if not isinstance(reason_value, str):
                        raise SnapshotValidationError("快照 reason 字段必须是字符串。")
                    if not isinstance(created_value, str):
                        raise SnapshotValidationError("快照 created_at 字段必须是字符串。")
                    if (
                        not isinstance(count_value, int)
                        or isinstance(count_value, bool)
                        or count_value < 0
                    ):
                        raise SnapshotValidationError("快照 mod_count 字段必须是非负整数。")
                    if not isinstance(notes_value, str):
                        raise SnapshotValidationError("快照 notes 字段必须是字符串。")
                    reason = reason_value
                    created_at = created_value
                    mod_count = count_value
                    notes = notes_value
            snapshots.append(
                OptionsSnapshot(
                    snapshot_id=path.stem,
                    path=path,
                    metadata_path=metadata_path,
                    profile_id=self.profile_id,
                    created_at=created_at,
                    reason=reason,
                    mod_count=mod_count,
                    sha256=sha256_file(path),
                    notes=notes,
                )
            )
        return tuple(
            sorted(
                snapshots,
                key=lambda item: (item.created_at, _snapshot_sequence(item.snapshot_id)),
                reverse=True,
            )
        )

    def preview_snapshot(self, snapshot_id: str) -> OptionsSnapshotPreview:
        """严格校验已列快照后，只读返回其根 mods 列表。"""
        if not isinstance(snapshot_id, str) or not snapshot_id:
            raise SnapshotValidationError("快照 ID 必须是非空字符串。")
        profile_dir = self.snapshots_root / self.profile_id
        assert_no_link_components(profile_dir)
        candidates = tuple(
            path for path in profile_dir.glob("options-*.set") if path.stem == snapshot_id
        )
        if len(candidates) != 1:
            raise SnapshotValidationError(f"未找到当前 Profile 的快照：{snapshot_id}")
        with self._write_lock:
            snapshot, snapshot_bytes = self._load_validated_snapshot(candidates[0])
        document = parse_gem_bytes(snapshot_bytes)
        mod_tokens, duplicate_tokens = read_mod_tokens(document)
        return OptionsSnapshotPreview(
            snapshot=snapshot,
            mod_tokens=mod_tokens,
            duplicate_tokens=duplicate_tokens,
        )

    def _validate_snapshot(self, source: Path) -> bytes:
        """校验快照归属、旁车元数据和 options 语法。"""
        _snapshot, restored_bytes = self._load_validated_snapshot(source)
        return restored_bytes

    def _load_validated_snapshot(self, source: Path) -> tuple[OptionsSnapshot, bytes]:
        """完整校验一个快照，并构造可信的只读元数据。"""
        if not source.is_file():
            raise SnapshotValidationError(f"快照文件不存在：{source}")
        assert_no_link_components(self.snapshots_root / self.profile_id)
        expected_dir = (self.snapshots_root / self.profile_id).resolve()
        try:
            source.resolve().relative_to(expected_dir)
        except ValueError as exc:
            raise SnapshotValidationError("快照不属于当前 Profile 的快照目录。") from exc
        if source.resolve().parent != expected_dir:
            raise SnapshotValidationError("快照路径层级非法。")
        if source.is_symlink():
            raise SnapshotValidationError("快照文件不能是符号链接。")
        metadata_path = source.with_suffix(source.suffix + ".json")
        if not metadata_path.is_file():
            raise SnapshotValidationError("快照缺少旁车元数据，无法验证完整性。")
        if metadata_path.is_symlink() or metadata_path.resolve().parent != expected_dir:
            raise SnapshotValidationError("快照旁车元数据路径非法。")
        try:
            raw_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SnapshotValidationError(f"快照元数据损坏：{exc}") from exc
        if not isinstance(raw_metadata, Mapping):
            raise SnapshotValidationError("快照元数据根节点必须是对象。")
        profile_value = raw_metadata.get("profile_id")
        if not isinstance(profile_value, str):
            raise SnapshotValidationError("快照 profile_id 字段必须是字符串。")
        profile_id = profile_value
        if profile_id != self.profile_id:
            raise SnapshotValidationError(
                f"快照属于 Profile {profile_id!r}，不能恢复到 {self.profile_id!r}。"
            )
        snapshot_value = raw_metadata.get("snapshot_id")
        if not isinstance(snapshot_value, str):
            raise SnapshotValidationError("快照 snapshot_id 字段必须是字符串。")
        snapshot_id = snapshot_value
        if not snapshot_id or source.stem != snapshot_id:
            raise SnapshotValidationError("快照 ID 与旁车元数据不一致。")
        created_value = raw_metadata.get("created_at")
        reason_value = raw_metadata.get("reason")
        count_value = raw_metadata.get("mod_count")
        notes_value = raw_metadata.get("notes", "")
        if not isinstance(created_value, str):
            raise SnapshotValidationError("快照 created_at 字段必须是字符串。")
        if not isinstance(reason_value, str):
            raise SnapshotValidationError("快照 reason 字段必须是字符串。")
        if not isinstance(count_value, int) or isinstance(count_value, bool) or count_value < 0:
            raise SnapshotValidationError("快照 mod_count 字段必须是非负整数。")
        if not isinstance(notes_value, str):
            raise SnapshotValidationError("快照 notes 字段必须是字符串。")
        restored_bytes = source.read_bytes()
        hash_value = raw_metadata.get("sha256")
        if not isinstance(hash_value, str):
            raise SnapshotValidationError("快照 sha256 字段必须是字符串。")
        metadata_hash = hash_value.casefold()
        actual_hash = sha256_bytes(restored_bytes)
        if not metadata_hash or actual_hash != metadata_hash:
            raise SnapshotValidationError("快照内容 SHA-256 与旁车元数据不一致。")
        try:
            document = parse_gem_bytes(restored_bytes)
        except Exception as exc:
            raise SnapshotValidationError(f"快照不是有效的 options 数据：{exc}") from exc
        if document.root.key.casefold() != "options":
            raise SnapshotValidationError("快照根块不是 options。")
        snapshot = OptionsSnapshot(
            snapshot_id=snapshot_id,
            path=source,
            metadata_path=metadata_path,
            profile_id=profile_id,
            created_at=created_value,
            reason=reason_value,
            mod_count=count_value,
            sha256=actual_hash,
            notes=notes_value,
        )
        return snapshot, restored_bytes


class OptionsService(SnapshotStore):
    """所有 options.set 写入均受进程锁与写前快照保护。"""

    def __init__(
        self,
        options_path: Path,
        snapshots_root: Path,
        *,
        guard: WriteGuard | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.on_snapshot: Callable[[str, tuple[str, ...]], None] | None = None
        self.options_path = Path(options_path)
        super().__init__(self.options_path.parent.name, snapshots_root, guard=guard)
        self.clock = clock or (lambda: datetime.now().astimezone())

    def read_mod_tokens(self) -> tuple[str, ...]:
        """读取并规范化当前 mods 列表。"""
        document = parse_gem_bytes(self.options_path.read_bytes())
        tokens, _ = read_mod_tokens(document)
        return tokens

    def read_duplicate_tokens(self) -> tuple[str, ...]:
        """返回读取时被折叠的重复 Mod 条目。"""
        document = parse_gem_bytes(self.options_path.read_bytes())
        _, duplicates = read_mod_tokens(document)
        return duplicates

    def write_mod_tokens(
        self,
        tokens: Sequence[str],
        *,
        reason: str = "应用 options.set 前自动备份",
    ) -> OptionsWriteResult:
        """在进程锁与写前快照保护下仅替换根 mods 块。"""
        with self._write_lock:
            return OptionsAtomicWriter(self).apply(tokens, reason)

    def restore_snapshot(
        self,
        snapshot_path: Path,
        *,
        reason: str = "恢复 options.set 前保护备份",
    ) -> OptionsRestoreResult:
        """保留当前画质、按键和编码，仅恢复快照中的模组顺序。"""
        source = Path(snapshot_path)
        with self._write_lock:
            self.guard.ensure_stopped()
            data = self._validate_snapshot(source)
            tokens, _ = read_mod_tokens(parse_gem_bytes(data))
            result = OptionsAtomicWriter(self).apply(tokens, reason, (source, data))
            return OptionsRestoreResult(
                options_path=self.options_path,
                restored_from=source,
                protection_snapshot=result.snapshot,
            )

    def create_snapshot(
        self,
        *,
        reason: str = "手动快照",
        notes: str = "",
    ) -> OptionsSnapshot | None:
        """用户主动创建带可选备注的快照。"""
        if not isinstance(notes, str):
            raise OptionsServiceError("快照备注必须是字符串。")
        with self._write_lock:
            return self._create_snapshot(reason=reason, notes=notes)

    def create_manual_snapshot(
        self,
        *,
        reason: str = "手动快照",
        notes: str = "",
    ) -> OptionsSnapshot | None:
        """兼容既有调用名的主动快照入口。"""
        return self.create_snapshot(reason=reason, notes=notes)

    def _create_snapshot(
        self,
        *,
        reason: str,
        notes: str = "",
    ) -> OptionsSnapshot | None:
        if not isinstance(notes, str):
            raise OptionsServiceError("快照备注必须是字符串。")
        if not self.options_path.is_file():
            return None
        moment = self.clock()
        snapshot_source = self.options_path.read_bytes()
        try:
            document = parse_gem_bytes(snapshot_source)
            mod_tokens, _ = read_mod_tokens(document)
            mod_count = len(mod_tokens)
        except GohMMError:
            mod_count = 0
            mod_tokens = ()
        profile_dir = self.snapshots_root / self.profile_id
        assert_no_link_components(profile_dir)
        digest = sha256_bytes(snapshot_source)
        self.guard.ensure_stopped()
        snapshot_path = create_full_backup(
            self.options_path,
            profile_dir,
            prefix="options",
            moment=moment,
        )
        if sha256_file(snapshot_path) != digest:
            snapshot_path.unlink(missing_ok=True)
            raise BackupError("写前备份内容与读取基线不一致，已中止操作。")
        metadata_path = snapshot_path.with_suffix(snapshot_path.suffix + ".json")
        try:
            atomic_write_json(
                metadata_path,
                {
                    "snapshot_id": snapshot_path.stem,
                    "profile_id": self.profile_id,
                    "created_at": moment.isoformat(),
                    "reason": reason,
                    "mod_count": mod_count,
                    "sha256": digest,
                    "notes": notes,
                },
            )
        except Exception:
            snapshot_path.unlink(missing_ok=True)
            raise
        if self.on_snapshot:
            self.on_snapshot(snapshot_path.stem, mod_tokens)
        return OptionsSnapshot(
            snapshot_id=snapshot_path.stem,
            path=snapshot_path,
            metadata_path=metadata_path,
            profile_id=self.profile_id,
            created_at=moment.isoformat(),
            reason=reason,
            mod_count=mod_count,
            sha256=digest,
            notes=notes,
        )


def read_game_version_from_settings(settings_data: bytes) -> str | None:
    """从 `settings.set` 读取 `lastGameVersion`。"""
    return extract_first_value(
        parse_gem_bytes(settings_data),
        "settings",
        "lastGameVersion",
    )


def update_snapshot_schema_version(value: Literal[1]) -> Literal[1]:
    """固定当前快照元数据 Schema 版本，留给后续迁移入口。"""
    return value


def _snapshot_sequence(snapshot_id: str) -> int:
    """从秒级重名后缀提取单调序号，供同秒快照倒序排列。"""
    if snapshot_id.count("_") < 2:
        return 0
    _, separator, raw_sequence = snapshot_id.rpartition("_")
    if separator and raw_sequence.isdigit():
        return int(raw_sequence)
    return 0
