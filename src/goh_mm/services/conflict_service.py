"""Last Mounted Wins 冲突分析与三方只读 Diff。"""

from __future__ import annotations

import importlib
import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import PurePosixPath
from typing import Literal, Protocol, cast

from goh_mm.core.constants import VFS_SEVERITY_RULES, VFS_TEXT_PREVIEW_LIMIT, VFS_TEXT_SUFFIXES
from goh_mm.core.exceptions import ConflictServiceError, VfsContentError
from goh_mm.core.fs_utils import decode_bytes_safely
from goh_mm.core.models import (
    ConflictSeverity,
    DiffHunk,
    ModRef,
    OverlapPair,
    VfsConflict,
    VfsDeleteConflict,
    VfsDiff,
    VfsDiffSide,
)
from goh_mm.services.vfs_index_service import VfsIndexService

_SEVERITY_RANK = {
    ConflictSeverity.LOW: 0,
    ConflictSeverity.MEDIUM: 1,
    ConflictSeverity.HIGH: 2,
    ConflictSeverity.CRITICAL: 3,
}
_CATEGORY_BY_SEVERITY = {
    ConflictSeverity.CRITICAL: ("critical_global", "命中高危全局文件或高重叠双份"),
    ConflictSeverity.HIGH: ("conquest_core", "命中征服或核心玩法热点"),
    ConflictSeverity.MEDIUM: ("map_interface", "覆盖地图、界面或实体定义"),
    ConflictSeverity.LOW: ("resource_text", "覆盖资源或本地化文本"),
}
_SMALL_DIFF_CELL_LIMIT = 250_000
_GLOBAL_DIFF_CELL_BUDGET = 600_000
_DiffTag = Literal["equal", "replace", "delete", "insert"]
_DiffOpcode = tuple[_DiffTag, int, int, int, int, bool]


class _NativeDiff(Protocol):
    def diff_three_way(
        self, winner: list[int], loser: list[int], base: list[int]
    ) -> list[list[tuple[_DiffTag, int, int, int, int]]]: ...


def _compare_three(
    winner: str | None, loser: str | None, base: str | None, ignore: bool
) -> list[tuple[DiffHunk, ...]]:
    texts = (winner, loser, base)
    pairs = ((0, 1), (0, 2), (1, 2))
    try:
        native = cast(_NativeDiff, importlib.import_module("goh_mm_native"))
    except ModuleNotFoundError:
        budget = _DiffBudget()
        return [
            ConflictService._make_hunks(texts[i], texts[j], ignore, budget=budget) for i, j in pairs
        ]
    lines = [(text or "").splitlines(keepends=True) for text in texts]
    symbols: dict[str, int] = {}
    encoded = [
        [
            symbols.setdefault(" ".join(line.split()) if ignore else line, len(symbols))
            for line in side
        ]
        for side in lines
    ]
    operations = native.diff_three_way(encoded[0], encoded[1], encoded[2])
    return [
        tuple(
            DiffHunk(tag, a, b, c, d, tuple(lines[i][a:b]), tuple(lines[j][c:d]))
            for tag, a, b, c, d in ops
        )
        if texts[i] is not None and texts[j] is not None
        else ()
        for (i, j), ops in zip(pairs, operations, strict=True)
    ]


class _DiffBudget:
    """一次三方 read_diff 内共享、按剩余比较公平分配的工作预算。"""

    def __init__(
        self,
        total_cells: int = _GLOBAL_DIFF_CELL_BUDGET,
        comparisons: int = 3,
    ) -> None:
        if total_cells < 0 or comparisons <= 0:
            raise ValueError("Diff 预算和比较次数必须为正数。")
        self._total_limit = total_cells
        self._remaining_total = total_cells
        self._remaining_comparisons = comparisons
        self._comparison_limit = 0
        self._comparison_remaining = 0
        self._active = False

    def begin_comparison(self) -> None:
        """为该组比较分配当前剩余预算的公平份额。"""
        if self._active:
            raise RuntimeError("上一组 Diff 预算尚未结束。")
        self._comparison_limit = self._remaining_total // self._remaining_comparisons
        self._comparison_remaining = self._comparison_limit
        self._active = True

    def reserve(self, cells: int) -> bool:
        """仅当本组与全局剩余预算都足够时批准一次有界比较。"""
        if cells < 0:
            raise ValueError("Diff 工作量不能为负数。")
        if not self._active or cells > self._comparison_remaining or cells > self._remaining_total:
            return False
        self._comparison_remaining -= cells
        return True

    def finish_comparison(self) -> None:
        """结算本组实际消耗，并把未用额度留给后续比较。"""
        if not self._active:
            raise RuntimeError("没有正在进行的 Diff 预算。")
        spent = self._comparison_limit - self._comparison_remaining
        self._remaining_total -= spent
        self._remaining_comparisons -= 1
        self._comparison_limit = 0
        self._comparison_remaining = 0
        self._active = False


def _unique_active(active_refs: Sequence[ModRef]) -> tuple[ModRef, ...]:
    seen: set[ModRef] = set()
    result: list[ModRef] = []
    for ref in active_refs:
        if ref in seen:
            continue
        seen.add(ref)
        result.append(ref)
    return tuple(result)


def _path_severity(vfs_path: str) -> ConflictSeverity:
    for rule in VFS_SEVERITY_RULES:
        if any(re.search(pattern, vfs_path, re.IGNORECASE) for pattern in rule.patterns):
            return rule.severity
    return ConflictSeverity.LOW


def normalize_delete_prefix(raw_rule: str) -> str:
    """将 mod.info 的 `{delete "..."}` 路径归一化为 VFS 逻辑前缀，折叠 `.` / `..` / 多余斜杠。"""
    cleaned = raw_rule.strip().replace("\\", "/")
    trailing_slash = cleaned.endswith("/")
    parts: list[str] = []
    for part in cleaned.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part.casefold())
    if parts and parts[0] == "resource":
        parts = parts[1:]
    if not parts:
        return ""
    joined = "/".join(parts)
    return f"{joined}/" if trailing_slash else joined


def _matches_delete_prefix(vfs_path: str, prefix: str) -> bool:
    if not prefix:
        return False
    if prefix.endswith("/"):
        return vfs_path.startswith(prefix)
    return vfs_path == prefix or vfs_path.startswith(f"{prefix}/")


def _subsystem_for_path(vfs_path: str) -> tuple[str, str]:
    lowered = vfs_path.casefold()
    if lowered.startswith("set/breed/presets/perks/"):
        return "兵种全局属性宏", "覆写全局血量/技能/专精定义，可能引发 civilian 等全局宏丢失。"
    if lowered in {
        "set/ballistics.set",
        "set/small_firearms_accuracy.inc",
        "set/entitymanager.set",
        "set/difficulty/difficulty_generic.inc",
        "set/stuff/.presets",
    }:
        return (
            "核心弹道与全局规则",
            "修改底层弹道、射击精度、实体管理器或全局预设，多 Mod 同时改动易致数值异常或报错。",
        )
    if "roster_conquest.set" in lowered or lowered.startswith("set/multiplayer/units/conquest/"):
        return (
            "征服模式花名册",
            "修改征服兵种/班组花名册，后加载者会覆盖前者的新增单位，导致买兵菜单缺失。",
        )
    if lowered.startswith("set/dynamic_campaign/unit_research_"):
        return (
            "动态征服科研树",
            "修改科研树节点与位置，覆盖后会导致前置 Mod 新增班组无法解锁或坐标错乱。",
        )
    if lowered.startswith("script/multiplayer/"):
        return (
            "多人与模式脚本",
            "覆写游戏模式或 AI 行为脚本，同时修改同一逻辑文件时只有最后挂载方生效。",
        )
    if lowered.startswith("set/ability/veterancy"):
        return "老兵等级与加成", "调整单位经验等级属性曲线，后挂载 Mod 的数值表将完全取代前者。"
    if lowered.startswith("set/breed/"):
        return "兵种属性定义", "修改单兵生命、装备背包、技能与皮肤引用，覆盖后仅保留后挂载方设定。"
    if lowered.startswith("set/stuff/"):
        return "武器与物品属性", "修改武器射程、穿深、弹药或消耗品参数，后挂载方完全接管该条目。"
    if lowered.startswith("entity/"):
        return "载具与建筑实体", "覆盖单位模型、装甲组件、乘员位或碰撞体积定义。"
    if lowered.startswith("map/"):
        return "地图与任务场景", "覆写地图或任务逻辑文件。"
    if lowered.startswith("interface/") or lowered.endswith("video_bkg.dds"):
        return "界面布局与视觉资源", "覆盖菜单界面、兵牌图标或主界面背景。"
    if lowered.startswith("localizations") or lowered.endswith((".po", ".pot")):
        return "文本与本地化词典", "覆盖文本翻译文件；一般仅影响界面显示文案。"
    if lowered.endswith((".dds", ".tga", ".png")):
        return "贴图与图标资源", "覆盖材质贴图或图标，后加载方决定最终显示效果。"
    if lowered.endswith((".wav", ".ogg")):
        return "音效与语音资源", "覆盖音频资源，通常风险较低。"
    return "通用游戏资源", "同一 VFS 路径被多个激活模组同时提供，遵循 Last Mounted Wins 规则。"


@dataclass(frozen=True, slots=True)
class ConflictExplanation:
    """面向用户决策参考的结构化冲突解读。"""

    subsystem: str
    impact_summary: str
    winner_effect: str
    vanilla_impact: str
    reorder_advice: str


def explain_conflict(conflict: VfsConflict) -> ConflictExplanation:
    """生成可直接展示在 UI 详情卡中的结构化冲突解读。"""
    subsystem, impact_summary = _subsystem_for_path(conflict.vfs_path)
    if conflict.category == "critical_global" and "高重叠" in conflict.reason:
        impact_summary = (
            f"{impact_summary}（检测到双模组高比例重叠，"
            "疑似同一模组的本地副本与创意工坊订阅同时启用）"
        )
    losers_text = "、".join(str(item) for item in conflict.losers)
    winner_effect = f"当前由后加载的 {conflict.winner} 完全生效，覆盖前置模组：{losers_text}。"
    if conflict.overrides_vanilla:
        source_hint = f"（原版来源：{conflict.vanilla_source}）" if conflict.vanilla_source else ""
        vanilla_impact = f"该路径同时覆盖了游戏原版文件{source_hint}。"
    else:
        vanilla_impact = "该路径为模组新增文件，未覆盖游戏原版资源。"
    if conflict.losers:
        reorder_advice = (
            f"若希望保留 {conflict.losers[-1]} 的改动，可点击下方「反转顺序」"
            f"将其移到 {conflict.winner} 下方（越靠下优先级越高）；"
            "若两者改动互补（如花名册/科研树），建议使用三方 Diff 人工合并或只保留其一。"
        )
    else:
        reorder_advice = "可通过三方 Diff 核对具体差异行数。"
    return ConflictExplanation(
        subsystem=subsystem,
        impact_summary=impact_summary,
        winner_effect=winner_effect,
        vanilla_impact=vanilla_impact,
        reorder_advice=reorder_advice,
    )


class ConflictService:
    """在已完成的 VFS 索引上计算激活顺序冲突和只读 Diff。"""

    def __init__(self, index: VfsIndexService) -> None:
        self.index = index

    def overlap_pairs(self, active_refs: Sequence[ModRef]) -> tuple[OverlapPair, ...]:
        """统计激活 Mod 两两重叠；至少 5 个且比例达 0.80 标记 critical。"""
        active = _unique_active(active_refs)
        paths = {ref: self.index.paths_for_source(str(ref)) for ref in active}
        pairs: list[OverlapPair] = []
        for first, second in combinations(active, 2):
            first_paths = paths[first]
            second_paths = paths[second]
            overlap = len(first_paths & second_paths)
            if overlap == 0:
                continue
            smaller = min(len(first_paths), len(second_paths))
            ratio = overlap / smaller if smaller else 0.0
            pairs.append(
                OverlapPair(
                    first=first,
                    second=second,
                    overlap_count=overlap,
                    smaller_source_size=smaller,
                    overlap_ratio=ratio,
                    critical=overlap >= 5 and ratio >= 0.80,
                )
            )
        return tuple(pairs)

    def analyze(self, active_refs: Sequence[ModRef]) -> tuple[VfsConflict, ...]:
        """按激活列表顺序计算冲突，列表末项始终为 Winner。"""
        active = _unique_active(active_refs)
        paths_by_ref = {ref: self.index.paths_for_source(str(ref)) for ref in active}
        path_to_refs: dict[str, list[ModRef]] = {}
        for ref in active:
            for vfs_path in paths_by_ref[ref]:
                path_to_refs.setdefault(vfs_path, []).append(ref)
        conflicts_basic = {path: refs for path, refs in path_to_refs.items() if len(refs) >= 2}
        if not conflicts_basic:
            return ()

        critical_pairs = {
            frozenset((pair.first, pair.second))
            for pair in self.overlap_pairs(active)
            if pair.critical
        }
        vanilla_paths = self.index.paths_for_source("vanilla")
        vanilla_entries = {
            entry.vfs_path: entry for entry in self.index.entries("vanilla", conflicts_basic)
        }
        conflicts: list[VfsConflict] = []
        for vfs_path, mods in conflicts_basic.items():
            path_severity = _path_severity(vfs_path)
            pair_escalated = any(
                frozenset(pair) in critical_pairs for pair in combinations(mods, 2)
            )
            severity = ConflictSeverity.CRITICAL if pair_escalated else path_severity
            category, base_reason = _CATEGORY_BY_SEVERITY[severity]
            winner = mods[-1]
            losers = tuple(mods[:-1])
            vanilla_entry = vanilla_entries.get(vfs_path)
            reason = f"{base_reason}；{winner} 最后挂载并覆盖 " + "、".join(
                str(loser) for loser in losers
            )
            conflicts.append(
                VfsConflict(
                    vfs_path=vfs_path,
                    severity=severity,
                    category=category,
                    reason=reason,
                    winner=winner,
                    losers=losers,
                    overrides_vanilla=(vfs_path in vanilla_paths and vanilla_entry is not None),
                    vanilla_source=(
                        vanilla_entry.container_relpath if vanilla_entry is not None else None
                    ),
                )
            )
        return tuple(
            sorted(
                conflicts,
                key=lambda item: (
                    -_SEVERITY_RANK[item.severity],
                    item.vfs_path,
                ),
            )
        )

    def analyze_deletes(
        self,
        active_refs: Sequence[ModRef],
        delete_rules_by_ref: Mapping[ModRef, Sequence[str]],
    ) -> tuple[VfsDeleteConflict, ...]:
        """分析后加载 Mod 的 `{delete}` 前缀对前置 Mod 及原版目录的抹除影响。"""
        active = _unique_active(active_refs)
        if not active:
            return ()
        paths_by_ref = {ref: self.index.paths_for_source(str(ref)) for ref in active}
        vanilla_paths = self.index.paths_for_source("vanilla")
        results: list[VfsDeleteConflict] = []

        for position, deleter in enumerate(active):
            raw_rules = delete_rules_by_ref.get(deleter, ())
            if not raw_rules:
                continue
            preceding = active[:position]
            seen_prefixes: set[str] = set()
            for raw_rule in raw_rules:
                prefix = normalize_delete_prefix(raw_rule)
                if not prefix or prefix in seen_prefixes:
                    continue
                seen_prefixes.add(prefix)
                vanilla_matched = [
                    path for path in vanilla_paths if _matches_delete_prefix(path, prefix)
                ]
                vanilla_hits = len(vanilla_matched)
                overrides_vanilla = vanilla_hits > 0
                raw_sev = _path_severity(prefix)
                dir_sev = _path_severity(prefix if prefix.endswith("/") else f"{prefix}/")
                base_severity = (
                    dir_sev if _SEVERITY_RANK[dir_sev] > _SEVERITY_RANK[raw_sev] else raw_sev
                )
                for path in vanilla_matched:
                    path_sev = _path_severity(path)
                    if _SEVERITY_RANK[path_sev] > _SEVERITY_RANK[base_severity]:
                        base_severity = path_sev
                any_mod_hit = False

                for prior_ref in preceding:
                    matched = sorted(
                        path
                        for path in paths_by_ref[prior_ref]
                        if _matches_delete_prefix(path, prefix)
                    )
                    if not matched:
                        continue
                    any_mod_hit = True
                    hit_critical = base_severity is ConflictSeverity.CRITICAL or any(
                        _path_severity(path) is ConflictSeverity.CRITICAL for path in matched
                    )
                    severity = ConflictSeverity.CRITICAL if hit_critical else ConflictSeverity.HIGH
                    results.append(
                        VfsDeleteConflict(
                            deleter=deleter,
                            delete_rule=raw_rule,
                            normalized_prefix=prefix,
                            severity=severity,
                            affected_mod=prior_ref,
                            affected_count=len(matched),
                            sample_paths=tuple(matched[:5]),
                            overrides_vanilla=overrides_vanilla,
                            reason=(
                                f'{deleter} 声明 {{delete "{raw_rule}"}}，'
                                f"在加载顺序上位于 {prior_ref} 之后，"
                                f"将抹除其 {len(matched)} 个前置文件。"
                            ),
                        )
                    )

                if not any_mod_hit and overrides_vanilla:
                    results.append(
                        VfsDeleteConflict(
                            deleter=deleter,
                            delete_rule=raw_rule,
                            normalized_prefix=prefix,
                            severity=ConflictSeverity.LOW,
                            affected_mod=None,
                            affected_count=vanilla_hits,
                            sample_paths=(),
                            overrides_vanilla=True,
                            reason=(
                                f'{deleter} 声明 {{delete "{raw_rule}"}}，'
                                f"将从游戏虚拟文件系统中清空 {vanilla_hits} 个原版条目"
                                "（如全换代模组屏蔽原版单位）。"
                            ),
                        )
                    )

        return tuple(
            sorted(
                results,
                key=lambda item: (
                    -_SEVERITY_RANK[item.severity],
                    item.affected_mod is None,
                    item.normalized_prefix,
                    str(item.deleter),
                ),
            )
        )

    def read_diff(
        self,
        conflict: VfsConflict,
        loser: ModRef | None = None,
        ignore_whitespace: bool = False,
    ) -> VfsDiff:
        """读取 Winner、指定 Loser 和原版基线，生成冻结的三方 Diff。"""
        selected_loser = loser or (conflict.losers[-1] if conflict.losers else None)
        if selected_loser is None:
            raise ConflictServiceError("冲突没有可读取的 Loser。")
        if selected_loser not in conflict.losers:
            raise ConflictServiceError(f"{selected_loser} 不是该冲突记录的 Loser。")

        winner_side = self._load_side(
            str(conflict.winner),
            conflict.winner,
            conflict.vfs_path,
        )
        loser_side = self._load_side(
            str(selected_loser),
            selected_loser,
            conflict.vfs_path,
        )
        vanilla_side = self._load_side(
            "vanilla",
            None,
            conflict.vfs_path,
        )
        wl, wb, lb = _compare_three(
            winner_side.text, loser_side.text, vanilla_side.text, ignore_whitespace
        )
        return VfsDiff(
            vfs_path=conflict.vfs_path,
            ignore_whitespace=ignore_whitespace,
            winner=winner_side,
            loser=loser_side,
            vanilla=vanilla_side,
            winner_vs_loser=wl,
            winner_vs_vanilla=wb,
            loser_vs_vanilla=lb,
        )

    def _load_side(
        self,
        source_key: str,
        ref: ModRef | None,
        vfs_path: str,
    ) -> VfsDiffSide:
        entries = self.index.entries(source_key, (vfs_path,))
        if not entries:
            return VfsDiffSide(
                source_key=source_key,
                ref=ref,
                vfs_path=vfs_path,
                present=False,
                is_binary=False,
                file_size=None,
                container_relpath=None,
                member_name=None,
                text=None,
                error=None,
            )
        entry = entries[0]
        is_binary = PurePosixPath(vfs_path).suffix.casefold() not in VFS_TEXT_SUFFIXES
        text: str | None = None
        error: str | None = None
        if not is_binary:
            if entry.file_size > VFS_TEXT_PREVIEW_LIMIT:
                error = f"文本超过 {VFS_TEXT_PREVIEW_LIMIT} 字节预览上限。"
            else:
                try:
                    text = decode_bytes_safely(
                        self.index.read_bytes(
                            source_key,
                            vfs_path,
                            max_bytes=VFS_TEXT_PREVIEW_LIMIT,
                        )
                    )
                except VfsContentError as exc:
                    error = str(exc)
        return VfsDiffSide(
            source_key=source_key,
            ref=ref,
            vfs_path=vfs_path,
            present=True,
            is_binary=is_binary,
            file_size=entry.file_size,
            container_relpath=entry.container_relpath,
            member_name=entry.member_name,
            text=text,
            error=error,
        )

    @staticmethod
    def _make_hunks(
        left: str | None,
        right: str | None,
        ignore_whitespace: bool,
        *,
        budget: _DiffBudget | None = None,
    ) -> tuple[DiffHunk, ...]:
        if left is None or right is None:
            return ()
        active_budget = budget or _DiffBudget(comparisons=1)
        left_lines = left.splitlines(keepends=True)
        right_lines = right.splitlines(keepends=True)
        left_compare = (
            [" ".join(line.split()) for line in left_lines] if ignore_whitespace else left_lines
        )
        right_compare = (
            [" ".join(line.split()) for line in right_lines] if ignore_whitespace else right_lines
        )
        active_budget.begin_comparison()
        try:
            opcodes = ConflictService._bounded_opcodes(
                left_compare,
                right_compare,
                active_budget,
            )
        finally:
            active_budget.finish_comparison()
        return tuple(
            DiffHunk(
                tag=tag,
                left_start=left_start,
                left_end=left_end,
                right_start=right_start,
                right_end=right_end,
                left_lines=tuple(left_lines[left_start:left_end]),
                right_lines=tuple(right_lines[right_start:right_end]),
                coarse=coarse,
            )
            for tag, left_start, left_end, right_start, right_end, coarse in opcodes
        )

    @staticmethod
    def _bounded_opcodes(
        left: Sequence[str],
        right: Sequence[str],
        budget: _DiffBudget,
    ) -> tuple[_DiffOpcode, ...]:
        """用公共边缘、唯一锚点和有界小块生成完整且不伪造相等的 opcode。"""
        opcodes: list[_DiffOpcode] = []

        def walk(
            left_start: int,
            left_end: int,
            right_start: int,
            right_end: int,
            *,
            allow_anchors: bool,
        ) -> None:
            original_left = left_start
            original_right = right_start
            prefix = 0
            while (
                left_start + prefix < left_end
                and right_start + prefix < right_end
                and left[left_start + prefix] == right[right_start + prefix]
            ):
                prefix += 1
            if prefix:
                ConflictService._append_opcode(
                    opcodes,
                    "equal",
                    original_left,
                    original_left + prefix,
                    original_right,
                    original_right + prefix,
                )
                left_start += prefix
                right_start += prefix

            suffix = 0
            while (
                left_start < left_end - suffix
                and right_start < right_end - suffix
                and left[left_end - suffix - 1] == right[right_end - suffix - 1]
            ):
                suffix += 1
            left_middle_end = left_end - suffix
            right_middle_end = right_end - suffix

            if left_start == left_middle_end:
                if right_start < right_middle_end:
                    ConflictService._append_opcode(
                        opcodes,
                        "insert",
                        left_start,
                        left_start,
                        right_start,
                        right_middle_end,
                    )
            elif right_start == right_middle_end:
                ConflictService._append_opcode(
                    opcodes,
                    "delete",
                    left_start,
                    left_middle_end,
                    right_start,
                    right_start,
                )
            elif (
                comparison_cells := (left_middle_end - left_start)
                * (right_middle_end - right_start)
            ) <= _SMALL_DIFF_CELL_LIMIT and budget.reserve(comparison_cells):
                matcher = SequenceMatcher(
                    None,
                    left[left_start:left_middle_end],
                    right[right_start:right_middle_end],
                    autojunk=False,
                )
                for (
                    tag,
                    local_left_start,
                    local_left_end,
                    local_right_start,
                    local_right_end,
                ) in matcher.get_opcodes():
                    ConflictService._append_opcode(
                        opcodes,
                        tag,
                        left_start + local_left_start,
                        left_start + local_left_end,
                        right_start + local_right_start,
                        right_start + local_right_end,
                    )
            else:
                anchors = (
                    ConflictService._unique_anchors(
                        left,
                        right,
                        left_start,
                        left_middle_end,
                        right_start,
                        right_middle_end,
                    )
                    if allow_anchors
                    else ()
                )
                if not anchors:
                    ConflictService._append_opcode(
                        opcodes,
                        "replace",
                        left_start,
                        left_middle_end,
                        right_start,
                        right_middle_end,
                        True,
                    )
                else:
                    previous_left = left_start
                    previous_right = right_start
                    for left_anchor, right_anchor in anchors:
                        walk(
                            previous_left,
                            left_anchor,
                            previous_right,
                            right_anchor,
                            allow_anchors=False,
                        )
                        ConflictService._append_opcode(
                            opcodes,
                            "equal",
                            left_anchor,
                            left_anchor + 1,
                            right_anchor,
                            right_anchor + 1,
                        )
                        previous_left = left_anchor + 1
                        previous_right = right_anchor + 1
                    walk(
                        previous_left,
                        left_middle_end,
                        previous_right,
                        right_middle_end,
                        allow_anchors=False,
                    )

            if suffix:
                ConflictService._append_opcode(
                    opcodes,
                    "equal",
                    left_middle_end,
                    left_end,
                    right_middle_end,
                    right_end,
                )

        walk(0, len(left), 0, len(right), allow_anchors=True)
        return tuple(opcodes)

    @staticmethod
    def _append_opcode(
        opcodes: list[_DiffOpcode],
        tag: _DiffTag,
        left_start: int,
        left_end: int,
        right_start: int,
        right_end: int,
        coarse: bool = False,
    ) -> None:
        if left_start == left_end and right_start == right_end:
            return
        if opcodes:
            (
                previous_tag,
                previous_left_start,
                previous_left_end,
                previous_right_start,
                previous_right_end,
                previous_coarse,
            ) = opcodes[-1]
            if (
                previous_tag == tag
                and previous_left_end == left_start
                and previous_right_end == right_start
                and previous_coarse == coarse
            ):
                opcodes[-1] = (
                    tag,
                    previous_left_start,
                    left_end,
                    previous_right_start,
                    right_end,
                    coarse,
                )
                return
        opcodes.append((tag, left_start, left_end, right_start, right_end, coarse))

    @staticmethod
    def _unique_anchors(
        left: Sequence[str],
        right: Sequence[str],
        left_start: int,
        left_end: int,
        right_start: int,
        right_end: int,
    ) -> tuple[tuple[int, int], ...]:
        """寻找双边唯一且按左右顺序可组成最长递增链的行锚点。"""
        left_positions: dict[str, int] = {}
        left_duplicates: set[str] = set()
        for index in range(left_start, left_end):
            value = left[index]
            if value in left_positions:
                left_duplicates.add(value)
            else:
                left_positions[value] = index

        right_positions: dict[str, int] = {}
        right_duplicates: set[str] = set()
        for index in range(right_start, right_end):
            value = right[index]
            if value in right_positions:
                right_duplicates.add(value)
            else:
                right_positions[value] = index

        candidates = tuple(
            (left_index, right_positions[value])
            for value, left_index in left_positions.items()
            if value in right_positions
            and value not in left_duplicates
            and value not in right_duplicates
        )
        if not candidates:
            return ()
        ordered = tuple(sorted(candidates))
        tails: list[int] = []
        tail_indices: list[int] = []
        previous = [-1] * len(ordered)
        for index, (_left_index, right_index) in enumerate(ordered):
            position = bisect_left(tails, right_index)
            if position == len(tails):
                tails.append(right_index)
                tail_indices.append(index)
            else:
                tails[position] = right_index
                tail_indices[position] = index
            if position > 0:
                previous[index] = tail_indices[position - 1]

        chain: list[tuple[int, int]] = []
        index = tail_indices[-1]
        while index >= 0:
            chain.append(ordered[index])
            index = previous[index]
        chain.reverse()
        return tuple(chain)
