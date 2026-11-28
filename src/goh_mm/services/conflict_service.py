"""Last Mounted Wins 冲突分析与三方只读 Diff。"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Sequence
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import PurePosixPath
from typing import Literal

from goh_mm.core.constants import VFS_SEVERITY_RULES, VFS_TEXT_PREVIEW_LIMIT, VFS_TEXT_SUFFIXES
from goh_mm.core.exceptions import ConflictServiceError, VfsContentError
from goh_mm.core.fs_utils import decode_bytes_safely
from goh_mm.core.models import (
    ConflictSeverity,
    DiffHunk,
    ModRef,
    OverlapPair,
    VfsConflict,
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
        diff_budget = _DiffBudget()
        return VfsDiff(
            vfs_path=conflict.vfs_path,
            ignore_whitespace=ignore_whitespace,
            winner=winner_side,
            loser=loser_side,
            vanilla=vanilla_side,
            winner_vs_loser=self._make_hunks(
                winner_side.text,
                loser_side.text,
                ignore_whitespace,
                budget=diff_budget,
            ),
            winner_vs_vanilla=self._make_hunks(
                winner_side.text,
                vanilla_side.text,
                ignore_whitespace,
                budget=diff_budget,
            ),
            loser_vs_vanilla=self._make_hunks(
                loser_side.text,
                vanilla_side.text,
                ignore_whitespace,
                budget=diff_budget,
            ),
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
