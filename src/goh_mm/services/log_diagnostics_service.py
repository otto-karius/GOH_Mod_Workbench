"""GoH 日志诊断、渲染环境体检与着色器缓存安全清理。"""

from __future__ import annotations

import contextlib
import itertools
import os
import re
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Protocol

from goh_mm.core.constants import (
    LOG_DIAGNOSTIC_RULES,
    SHADER_CACHE_AGE_WARNING_DAYS,
    SHADER_CACHE_SIZE_WARNING_BYTES,
    VFS_SEVERITY_RULES,
    LogDiagnosticRule,
)
from goh_mm.core.exceptions import GemParseError, GohMMError, ProcessRunningError
from goh_mm.core.fs_utils import atomic_write_json, iter_decoded_lines, sha256_file, timestamp_token
from goh_mm.core.gem_parser import (
    GemBlock,
    direct_children,
    normalize_mod_tokens,
    parse_gem_bytes,
    read_mod_tokens,
)
from goh_mm.core.models import (
    ConflictSeverity,
    LogFinding,
    ModRecord,
    ModRef,
    ModSource,
    SaveModReport,
    VersionCompat,
)
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.windows_security import (
    DirectorySecurityStatus,
    ProcessIntegrity,
    build_icacls_fix_command,
    get_process_integrity_level,
    inspect_path_security,
)
from goh_mm.services.diagnostics_models import (
    CacheClearResult,
    CacheInfo,
    CrashEvidence,
    CrashEvidenceKind,
    CrashEvidenceLine,
    CrashSaveAssociation,
    DependencyDiagnosticEvidence,
    DiagnosticFinding,
    DiagnosticsIssue,
    DiagnosticsReport,
    MountedModsComparison,
    RenderSettings,
    SaveBaselineSource,
    SaveBindingDifference,
    ThirdPartyFile,
)
from goh_mm.services.options_service import analyze_dependencies

DEFAULT_CONTEXT_LINES = 200
DEFAULT_MAX_CRASH_LOGS = 5
MAX_DIAGNOSTIC_EXCERPT_CHARS = 16_000

_LEVEL_ORDER: dict[str, int] = {"critical": 0, "warning": 1, "noise": 2}
_REFERENCE_PATTERNS = (
    re.compile(
        r"(?:pattern not found|define not found|Unknown curve|Unknown bitmap|"
        r"Unknown texture|Can't load texture|Unknown mesh|File not found|Can't open file)"
        r"\s*[:=]?\s*[\"']?([^\s\"']+)",
        re.IGNORECASE,
    ),
    re.compile(
        r'["\']([^"\']+\.(?:inc|set|pattern|presets|curve|dds|tga|png|ply|mdl|def|ebm))["\']',
        re.IGNORECASE,
    ),
)
_COMMON_INJECTOR_NAMES = frozenset(
    {
        "d3d9.dll",
        "d3d10.dll",
        "d3d11.dll",
        "d3d12.dll",
        "dxgi.dll",
        "dinput8.dll",
        "dsound.dll",
        "version.dll",
        "winmm.dll",
        "xinput1_3.dll",
        "xinput1_4.dll",
        "opengl32.dll",
    }
)
_COMMON_INJECTOR_PREFIXES = ("reshade", "enbseries", "enb", "specialk")
_CONFIG_SUFFIXES = frozenset({".ini", ".cfg", ".asi"})
_OFFICIAL_BINARIES_RELATIVE_PATHS = frozenset({"mss/mss64mp3.asi"})
_WINDOWS_USER_PATH = re.compile(r"(?i)([a-z]:[\\/]+Users[\\/]+)([^\\/\s\"']+)")
_UNIX_USER_PATH = re.compile(r"(?i)(/home/)([^/\s\"']+)")
_DIAGNOSTIC_BOUNDARY = re.compile(
    r"^\s*(?:"
    r"\*+\s*Exception\s*\*+"
    r"|(?:\[\d{2}:\d{2}:\d{2}\]\s*)?(?:Product:\s*)?CALL TO ARMS"
    r"(?:\s*-\s*GATES OF HELL)?(?:\s*-\s*v[^\r\n]+)?"
    r"|(?:\[\d{2}:\d{2}:\d{2}\]\s*)?(?:Steam initialization\.\.\.|Launch information:)"
    r")\s*$",
    re.IGNORECASE,
)
_EXCEPTION_MARKER = re.compile(r"^\s*\*+\s*Exception\s*\*+\s*$", re.IGNORECASE)
_CRASH_TERMINATION = re.compile(r"\bProgram will be terminated\.?", re.IGNORECASE)
_CRASH_ACCESS_VIOLATION = re.compile(
    r"\bEXCEPTION_ACCESS_VIOLATION(?:\s+(?:read|write|execute) at 0x[0-9a-f]+)?",
    re.IGNORECASE,
)
_CRASH_GUI_STACK = re.compile(
    r"^\s*>?\s*(?:gui|ui|interface)(?::|\.)\S+",
    re.IGNORECASE,
)
_CRASH_VERSION_HEADER = re.compile(
    r"(?:Product:\s*)?CALL TO ARMS\s*-\s*GATES OF HELL\s*-\s*v\d+(?:\.\d+)+",
    re.IGNORECASE,
)
_CRASH_CALL_STACK = re.compile(r"^\s*>+\s*(.+)$")
_LOG_MOD_APPLIED = re.compile(r"Mod\s+['\"]([^'\"]+)['\"]\s+applied", re.IGNORECASE)
_LOG_MOD_ACTIVATE = re.compile(r"Mod:\s*activate\s+mod\s+([^\s(]+)", re.IGNORECASE)
_LOG_MOUNT_WORKSHOP = re.compile(
    r"Mount\s+package\s+.*?workshop[\\/]content[\\/]400750[\\/](\d+)[\\/]",
    re.IGNORECASE,
)
_VFS_LOOKUP_RULE_IDS = frozenset(
    {
        "missing-civilian-define",
        "missing-reference",
        "entity-or-bitmap-error",
        "missing-file-or-include",
        "gem-script-syntax-error",
    }
)
_DEPENDENCY_RULE_IDS = frozenset(
    {
        "dependency-cycle",
        "disabled-missing-mod",
        "disabled-version-mismatch",
    }
)


class DiagnosticsServiceError(GohMMError):
    """日志诊断或缓存清理无法安全完成。"""


class CacheSafetyError(DiagnosticsServiceError):
    """着色器缓存布局不符合安全边界。"""


class DiagnosticsIndex(Protocol):
    """日志反查所需的 VFS 索引最小接口。"""

    def paths_for_source(self, source_key: str) -> frozenset[str]:
        """返回指定来源的全部逻辑路径。"""


class WriteGuard(Protocol):
    """缓存清理使用的游戏进程锁。"""

    def ensure_stopped(self) -> None:
        """游戏运行时抛出异常。"""


CacheProgress = Callable[[int, int], None]


@dataclass(frozen=True, slots=True)
class _FileState:
    relative_path: str
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True, slots=True)
class _TreeManifest:
    directories: tuple[str, ...]
    files: tuple[_FileState, ...]
    total_bytes: int
    last_modified: float | None


def _read_log_lines(path: Path) -> tuple[str, ...]:
    return tuple(iter_decoded_lines(path))


def _line_matches(line: str, pattern: re.Pattern[str]) -> bool:
    return pattern.search(line) is not None


def _compile_rule(rule: LogDiagnosticRule) -> tuple[re.Pattern[str], ...]:
    flags = re.IGNORECASE if rule.ignore_case else 0
    return tuple(re.compile(pattern, flags) for pattern in rule.patterns)


def _excerpt(lines: Sequence[str], indexes: Iterable[int]) -> str:
    selected = [lines[index].rstrip("\r\n") for index in indexes if 0 <= index < len(lines)]
    return "\n".join(selected)[:MAX_DIAGNOSTIC_EXCERPT_CHARS]


def _single_line_matches(
    lines: Sequence[str],
    patterns: tuple[re.Pattern[str], ...],
    index: int,
) -> bool:
    return any(_line_matches(lines[index], pattern) for pattern in patterns)


def _context_match_indexes(
    lines: Sequence[str],
    patterns: tuple[re.Pattern[str], ...],
    context_lines: int,
) -> list[tuple[int, ...]]:
    matches: list[tuple[int, ...]] = []
    index = 0
    while index < len(lines):
        if not _single_line_matches(lines, patterns, index):
            index += 1
            continue
        end = min(len(lines), index + context_lines + 1)
        matched_indexes = tuple(
            line_index
            for line_index in range(index, end)
            if _single_line_matches(lines, patterns, line_index)
        )
        if {
            pattern_index
            for line_index in matched_indexes
            for pattern_index, pattern in enumerate(patterns)
            if pattern.search(lines[line_index])
        } == set(range(len(patterns))):
            matches.append(matched_indexes)
            index = end
        else:
            index += 1
    return matches


def _crash_segments(lines: Sequence[str]) -> tuple[tuple[int, Sequence[str]], ...]:
    """按异常或新启动标记切分上下文，避免跨崩溃或跨启动拼凑规则。"""
    starts = [index for index, line in enumerate(lines) if _DIAGNOSTIC_BOUNDARY.match(line)]
    if not starts:
        return ((0, lines),)
    segments: list[tuple[int, Sequence[str]]] = []
    if starts[0] > 0:
        segments.append((0, lines[: starts[0]]))
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        segments.append((start, lines[start:end]))
    return tuple(segments)


def _extract_crash_evidence(path: Path, lines: Sequence[str]) -> tuple[CrashEvidence, ...]:
    """从每个异常/启动段提取通用崩溃证据、调用栈与核心错误上下文。"""
    evidence: list[CrashEvidence] = []
    for start, segment in _crash_segments(lines):
        matched: list[CrashEvidenceLine] = []
        matched_line_numbers: set[int] = set()
        termination_offsets: list[int] = []
        has_crash_anchor = False
        for offset, line in enumerate(segment):
            kind: CrashEvidenceKind | None = None
            if _EXCEPTION_MARKER.match(line):
                kind = "exception_marker"
                has_crash_anchor = True
            elif _CRASH_TERMINATION.search(line):
                kind = "termination"
                has_crash_anchor = True
                termination_offsets.append(offset)
            elif _CRASH_ACCESS_VIOLATION.search(line):
                kind = "access_violation"
                has_crash_anchor = True
            elif _CRASH_GUI_STACK.match(line):
                kind = "gui_stack"
            elif _CRASH_CALL_STACK.match(line):
                kind = "call_stack"
            elif _CRASH_VERSION_HEADER.search(line):
                kind = "version_header"
            if kind is not None:
                phys_line = start + offset + 1
                matched.append(
                    CrashEvidenceLine(
                        kind=kind,
                        line_number=phys_line,
                        raw_text=line.rstrip("\r\n"),
                    )
                )
                matched_line_numbers.add(phys_line)
        if has_crash_anchor and termination_offsets:
            for term_offset in termination_offsets:
                ctx_start = max(0, term_offset - 2)
                ctx_end = min(len(segment), term_offset + 5)
                for ctx_offset in range(ctx_start, ctx_end):
                    raw_ctx = segment[ctx_offset].rstrip("\r\n")
                    phys_line = start + ctx_offset + 1
                    if not raw_ctx.strip() or phys_line in matched_line_numbers:
                        continue
                    matched.append(
                        CrashEvidenceLine(
                            kind="error_context",
                            line_number=phys_line,
                            raw_text=raw_ctx,
                        )
                    )
                    matched_line_numbers.add(phys_line)
            matched.sort(key=lambda item: item.line_number)
        if not has_crash_anchor:
            if (
                matched
                and all(line.kind == "version_header" for line in matched)
                and all(
                    not line.strip() or _CRASH_VERSION_HEADER.search(line) is not None
                    for line in segment
                )
                and evidence
                and evidence[-1].end_line == start
            ):
                previous = evidence[-1]
                evidence[-1] = CrashEvidence(
                    source_file=previous.source_file,
                    start_line=previous.start_line,
                    end_line=start + len(segment),
                    lines=(*previous.lines, *matched),
                    raw_excerpt=_excerpt(
                        lines,
                        range(previous.start_line - 1, start + len(segment)),
                    ),
                )
            continue
        if not matched:
            continue
        evidence.append(
            CrashEvidence(
                source_file=str(path),
                start_line=start + 1,
                end_line=start + len(segment),
                lines=tuple(matched),
                raw_excerpt=_excerpt(segment, range(len(segment))),
            )
        )
    return tuple(evidence)


def _canonical_token(token: str) -> str:
    try:
        normalized, _ = normalize_mod_tokens((token,))
    except (GemParseError, ValueError):
        return token.strip().casefold()
    return normalized[0]


def _canonical_tokens(tokens: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_canonical_token(token) for token in tokens))


def _record_for_runtime_token(
    token: str,
    records: Sequence[ModRecord],
) -> tuple[ModRecord, str] | None:
    canonical = _canonical_token(token)
    local_base, _, patch_text = canonical.rpartition(":")
    patch_id = int(patch_text) if patch_text.isdigit() else 0
    candidates: list[ModRecord] = []
    for record in records:
        record_token = record.ref.options_token(0).casefold()
        if record.ref.source is ModSource.WORKSHOP:
            if record_token == canonical:
                candidates.append(record)
            continue
        record_base, _, _ = record_token.rpartition(":")
        if record_base != local_base:
            continue
        if patch_id != 0 and patch_id not in record.patch_ids:
            continue
        candidates.append(record)
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (
            0 if item.ref.source is ModSource.WORKSHOP else 1,
            str(item.ref).casefold(),
        )
    )
    return candidates[0], canonical


def _binding_token_state(
    report: SaveModReport,
    active_tokens: tuple[str, ...],
    available_records: Sequence[ModRecord],
) -> tuple[dict[str, tuple[str, ...]], tuple[ModRef, ...]]:
    canonical_active = _canonical_tokens(active_tokens)
    active_positions = {token: index for index, token in enumerate(canonical_active)}
    resolved_required: list[tuple[str, str, ModRecord | None]] = []
    for raw_token in report.required_tokens:
        resolved = _record_for_runtime_token(raw_token, available_records)
        if resolved is None:
            resolved_required.append((raw_token, _canonical_token(raw_token), None))
        else:
            record, canonical = resolved
            resolved_required.append((raw_token, canonical, record))

    active_required_positions = [
        active_positions[canonical]
        for _, canonical, _ in resolved_required
        if canonical in active_positions
    ]
    order_mismatch = any(
        left >= right for left, right in itertools.pairwise(active_required_positions)
    )
    required_set = {canonical for _, canonical, _ in resolved_required}
    order_mismatch = order_mismatch or any(token not in required_set for token in canonical_active)

    states: dict[str, list[str]] = {
        "ready": [],
        "order_diff": [],
        "inactive": [],
        "missing_or_mismatch": [],
    }
    changed_refs: list[ModRef] = []
    for raw_token, canonical, record in resolved_required:
        if record is None:
            state = "missing_or_mismatch"
        elif canonical not in active_positions:
            state = "inactive"
        elif order_mismatch:
            state = "order_diff"
        else:
            state = "ready"
        states[state].append(raw_token)
        if state != "ready" and record is not None:
            changed_refs.append(record.ref)
    return (
        {key: tuple(dict.fromkeys(value)) for key, value in states.items()},
        tuple(dict.fromkeys(changed_refs)),
    )


def _binding_difference(
    report: SaveModReport,
    active_tokens: tuple[str, ...],
    available_records: Sequence[ModRecord],
) -> SaveBindingDifference | None:
    states, changed_refs = _binding_token_state(
        report,
        active_tokens,
        available_records,
    )
    canonical_active = _canonical_tokens(active_tokens)
    canonical_saved = _canonical_tokens(report.required_tokens)
    active_set = set(canonical_active)
    saved_set = set(canonical_saved)
    missing_saved = tuple(token for token in canonical_saved if token not in active_set)
    extra_active = tuple(token for token in canonical_active if token not in saved_set)
    order_diff = bool(states["order_diff"]) or bool(extra_active and not missing_saved)
    changed = any(
        states[state] for state in ("order_diff", "inactive", "missing_or_mismatch")
    ) or bool(missing_saved or extra_active)
    if not changed:
        return None
    extra_active_refs: list[ModRef] = []
    for token in extra_active:
        match = _record_for_runtime_token(token, available_records)
        if match is not None:
            extra_active_refs.append(match[0].ref)
    return SaveBindingDifference(
        save_path=report.save_path,
        save_name=report.save_name,
        save_kind=report.save_kind,
        saveinfo_version=report.saveinfo_version,
        required_tokens=tuple(report.required_tokens),
        active_tokens=canonical_active,
        ready_tokens=states["ready"],
        order_diff_tokens=states["order_diff"],
        inactive_tokens=states["inactive"],
        missing_or_mismatch_tokens=states["missing_or_mismatch"],
        missing_saved_tokens=missing_saved,
        extra_active_tokens=extra_active,
        order_diff=order_diff,
        changed_refs=tuple(dict.fromkeys((*changed_refs, *extra_active_refs))),
    )


def _read_saved_options_tokens(options_path: Path | None) -> tuple[str, ...] | None:
    if options_path is None or not options_path.is_file():
        return None
    try:
        document = parse_gem_bytes(options_path.read_bytes())
        tokens, _ = read_mod_tokens(document)
    except (OSError, GemParseError, UnicodeError, ValueError):
        return None
    return tokens


def _records_for_active_tokens(
    active_tokens: Sequence[str],
    available_records: Sequence[ModRecord],
) -> tuple[ModRecord, ...]:
    """把显式 engine token 基准解析为完整 catalogue 中的真实活动记录。"""
    records: list[ModRecord] = []
    for token in _canonical_tokens(active_tokens):
        match = _record_for_runtime_token(token, available_records)
        if match is not None:
            records.append(match[0])
    return tuple(dict.fromkeys(records))


def _build_crash_save_association(
    save_reports: Sequence[SaveModReport],
    *,
    active_tokens: tuple[str, ...] | None,
    available_records: Sequence[ModRecord] | None,
    baseline_source: SaveBaselineSource,
) -> CrashSaveAssociation:
    campaign_reports = tuple(report for report in save_reports if report.save_kind == "campaign")
    baseline_note = "对照基准是当前 options/传入 token，不是崩溃发生时的历史 Mod 状态。"
    if not campaign_reports:
        return CrashSaveAssociation(
            status="no_save_reports",
            specific_save_identified=False,
            candidates=(),
            message=("未提供 campaign 存档报告；日志未指定具体 .sav，存档绑定与因果证据不足。"),
            baseline_source="unavailable",
            baseline_note=baseline_note,
        )
    if active_tokens is None or available_records is None:
        return CrashSaveAssociation(
            status="baseline_unavailable",
            specific_save_identified=False,
            candidates=(),
            message=(
                "已有 campaign 存档报告，但缺少完整 installed catalogue 或当前保存的 "
                "options token 基准；不会根据 draft 或日志关键词宣称未安装或因果，"
                "当前证据不足。"
            ),
            baseline_source="unavailable",
            baseline_note=baseline_note,
        )
    candidates = tuple(
        difference
        for report in campaign_reports
        if (
            difference := _binding_difference(
                report,
                active_tokens,
                available_records,
            )
        )
        is not None
    )
    if not candidates:
        return CrashSaveAssociation(
            status="no_binding_difference",
            specific_save_identified=False,
            candidates=(),
            message=(
                "已扫描 campaign 存档与当前/安装状态无绑定差异；日志未指定具体 .sav，"
                "没有明确 Mod 切换证据，因果关系证据不足。"
            ),
            baseline_source=baseline_source,
            baseline_note=baseline_note,
        )
    rendered = "；".join(
        f"{candidate.save_name}: "
        + "、".join(
            dict.fromkeys(
                (
                    *candidate.missing_saved_tokens,
                    *candidate.extra_active_tokens,
                    *candidate.inactive_tokens,
                    *candidate.missing_or_mismatch_tokens,
                )
            )
        )
        for candidate in candidates
    )
    return CrashSaveAssociation(
        status="candidate_differences",
        specific_save_identified=False,
        candidates=candidates,
        message=(
            "日志未指定具体 .sav。下列仅是当前扫描存档与当前保存配置的绑定差异候选，"
            f"不能证明崩溃源：{rendered}"
        ),
        baseline_source=baseline_source,
        baseline_note=baseline_note,
    )


def _dependency_evidence(
    rule_id: str,
    *,
    active_tokens: tuple[str, ...] | None,
    available_records: Sequence[ModRecord] | None,
) -> DependencyDiagnosticEvidence:
    category: Literal["cycle", "missing", "version_mismatch"] = (
        "cycle"
        if rule_id == "dependency-cycle"
        else "missing"
        if rule_id == "disabled-missing-mod"
        else "version_mismatch"
    )
    if available_records is None:
        return DependencyDiagnosticEvidence(
            category=category,
            status="insufficient",
            refs=(),
            tokens=(),
            messages=("未提供完整 installed catalogue，无法连接依赖或版本证据。",),
        )

    if category == "version_mismatch":
        mismatched = tuple(
            record
            for record in available_records
            if record.version_compat in {VersionCompat.OUTDATED, VersionCompat.FUTURE}
        )
        if mismatched:
            return DependencyDiagnosticEvidence(
                category=category,
                status="linked",
                refs=tuple(record.ref for record in mismatched),
                tokens=tuple(record.ref.options_token(0) for record in mismatched),
                messages=tuple(
                    f"{record.ref} 的版本兼容状态为 {record.version_compat.value}。"
                    for record in mismatched
                ),
            )
        return DependencyDiagnosticEvidence(
            category=category,
            status="insufficient",
            refs=(),
            tokens=(),
            messages=("完整 catalogue 中没有可复核的过期或未来版本记录，证据不足。",),
        )

    if active_tokens is None:
        return DependencyDiagnosticEvidence(
            category=category,
            status="insufficient",
            refs=(),
            tokens=(),
            messages=("缺少当前保存的 options token 基准，不能使用 draft 推断依赖状态。",),
        )

    resolved: list[ModRecord] = []
    unresolved_tokens: list[str] = []
    for token in _canonical_tokens(active_tokens):
        match = _record_for_runtime_token(token, available_records)
        if match is None:
            unresolved_tokens.append(token)
        else:
            resolved.append(match[0])
    active_refs = tuple(dict.fromkeys(record.ref for record in resolved))
    analysis = analyze_dependencies(active_refs, available_records)
    if category == "cycle" and analysis.cycles:
        refs = tuple(dict.fromkeys(ref for issue in analysis.cycles for ref in issue.cycle))
        return DependencyDiagnosticEvidence(
            category=category,
            status="linked",
            refs=refs,
            tokens=tuple(ref.options_token(0) for ref in refs),
            messages=tuple(issue.message for issue in analysis.cycles),
        )
    if category == "missing" and (analysis.missing or unresolved_tokens):
        refs = tuple(
            dict.fromkeys(
                ref
                for issue in analysis.missing
                for ref in (issue.dependent, issue.dependency)
                if ref is not None
            )
        )
        return DependencyDiagnosticEvidence(
            category=category,
            status="linked",
            refs=refs,
            tokens=tuple(
                dict.fromkeys((*unresolved_tokens, *(ref.options_token(0) for ref in refs)))
            ),
            messages=(
                *(issue.message for issue in analysis.missing),
                *(
                    f"当前 options 中的 token {token!r} 未匹配完整 catalogue。"
                    for token in unresolved_tokens
                ),
            ),
        )
    return DependencyDiagnosticEvidence(
        category=category,
        status="insufficient",
        refs=(),
        tokens=(),
        messages=(
            "日志命中依赖/停用关键词，但当前配置没有可复核的"
            + ("依赖环证据。" if category == "cycle" else "缺失依赖证据。"),
        ),
    )


def _consecutive_match_runs(
    lines: Sequence[str],
    patterns: tuple[re.Pattern[str], ...],
    minimum: int,
) -> list[tuple[int, ...]]:
    runs: list[tuple[int, ...]] = []
    start: int | None = None
    for index, _line in enumerate((*lines, "")):
        matched = index < len(lines) and _single_line_matches(lines, patterns, index)
        if matched and start is None:
            start = index
        elif not matched and start is not None:
            if index - start >= minimum:
                runs.append(tuple(range(start, index)))
            start = None
    return runs


def _extract_reference_terms(text: str) -> frozenset[str]:
    terms: set[str] = set()
    for pattern in _REFERENCE_PATTERNS:
        for match in pattern.finditer(text):
            term = match.group(1).strip().strip("\"'").replace("\\", "/").casefold()
            if term:
                terms.add(term)
    return frozenset(terms)


def _is_critical_path(path: str) -> bool:
    normalized = path.replace("\\", "/").casefold()
    critical = next(
        rule for rule in VFS_SEVERITY_RULES if rule.severity is ConflictSeverity.CRITICAL
    )
    return any(re.search(pattern, normalized) for pattern in critical.patterns)


def _lookup_suspects(
    text: str,
    rule: LogDiagnosticRule,
    active_records: Sequence[ModRecord],
    index: DiagnosticsIndex | None,
) -> tuple[
    tuple[ModRef, ...],
    Literal[
        "not_requested",
        "index_unavailable",
        "indexed_no_match",
        "indexed_match",
    ],
]:
    if index is None or rule.rule_id not in _VFS_LOOKUP_RULE_IDS:
        return (), "not_requested"
    terms = _extract_reference_terms(text)
    matched: list[ModRef] = []
    unavailable = False
    for record in active_records:
        try:
            source_key = str(record.ref)
            source_summary = getattr(index, "source_summary", None)
            if callable(source_summary) and source_summary(source_key) is None:
                unavailable = True
                continue
            paths = index.paths_for_source(source_key)
        except (GohMMError, OSError, ValueError):
            unavailable = True
            continue
        for path in paths:
            normalized = path.replace("\\", "/").casefold()
            basename = normalized.rsplit("/", maxsplit=1)[-1]
            stem = basename.rsplit(".", maxsplit=1)[0]
            term_match = any(
                term in (basename, stem)
                or term.endswith("/" + basename)
                or basename.endswith("/" + term)
                for term in terms
            )
            if term_match or _is_critical_path(normalized):
                matched.append(record.ref)
                break
    if unavailable:
        return tuple(dict.fromkeys(matched)), "index_unavailable"
    if matched:
        return tuple(dict.fromkeys(matched)), "indexed_match"
    return (), "indexed_no_match"


def _find_direct_child(block: GemBlock, key: str) -> GemBlock | None:
    return next(iter(direct_children(block, key)), None)


def _first_child_value(block: GemBlock | None, key: str) -> str | None:
    if block is None:
        return None
    child = _find_direct_child(block, key)
    if child is None or not child.values:
        return None
    return child.values[0].value


def _find_latest_options(docs_root: Path) -> Path | None:
    profiles_root = docs_root / "profiles"
    if not profiles_root.is_dir():
        return None
    candidates = [path for path in profiles_root.glob("*/options.set") if path.is_file()]
    return max(candidates, key=lambda path: path.stat().st_mtime, default=None)


def _render_settings(
    options_path: Path | None,
    findings: list[DiagnosticFinding],
    issues: list[DiagnosticsIssue],
) -> RenderSettings | None:
    if options_path is None:
        issues.append(DiagnosticsIssue(None, "options_missing", "未找到可读取的 options.set。"))
        return None
    try:
        document = parse_gem_bytes(options_path.read_bytes())
    except (OSError, GohMMError) as exc:
        issues.append(
            DiagnosticsIssue(options_path, "options_invalid", f"无法解析 options.set：{exc}")
        )
        return None
    video = _find_direct_child(document.root, "video")
    resolution_block = _find_direct_child(video, "resolution") if video else None
    resolution_mode = _first_child_value(resolution_block, "mode")
    custom_resolution = _first_child_value(resolution_block, "custom_mode")
    if resolution_mode and resolution_mode.casefold() == "custom":
        resolution = custom_resolution
    elif resolution_mode:
        resolution = resolution_mode
    else:
        resolution = custom_resolution
    settings = RenderSettings(
        adapter=_first_child_value(video, "adapter"),
        resolution=resolution,
        antialiasing=_first_child_value(video, "antialiasing"),
        window_mode=_first_child_value(video, "window_mode"),
    )
    if settings.antialiasing and settings.antialiasing.casefold() == "8x":
        antialiasing = _find_direct_child(video, "antialiasing") if video else None
        line_number = antialiasing.key_token.line if antialiasing is not None else 0
        rule = next(item for item in LOG_DIAGNOSTIC_RULES if item.rule_id == "high-antialiasing")
        findings.append(
            DiagnosticFinding(
                finding=LogFinding(
                    level=rule.level,
                    rule_id=rule.rule_id,
                    title=rule.title,
                    detail=rule.detail,
                    source_file=str(options_path),
                    line_number=line_number,
                    suspected_mods=(),
                    suggestion=rule.suggestion,
                ),
                raw_excerpt=f'{{antialiasing "{settings.antialiasing}"}}',
                certainty="candidate",
                vfs_lookup_status="not_requested",
            )
        )
    return settings


def _is_link_like(path: Path) -> bool:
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
        raise CacheSafetyError(f"无法验证路径链接状态：{path}") from exc
    attributes = getattr(metadata, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and attributes & reparse_flag)


def _cache_manifest(
    cache_path: Path,
    *,
    progress: CacheProgress | None = None,
) -> _TreeManifest:
    if _is_link_like(cache_path):
        raise CacheSafetyError("shader_cache 根目录不能是符号链接或 reparse point。")
    if not cache_path.is_dir():
        raise CacheSafetyError(f"shader_cache 不是目录：{cache_path}")

    directories: list[str] = []
    files: list[tuple[Path, str, os.stat_result]] = []
    for parent, dirnames, filenames in os.walk(cache_path, followlinks=False):
        parent_path = Path(parent)
        for name in dirnames:
            child = parent_path / name
            if _is_link_like(child):
                raise CacheSafetyError(f"shader_cache 内含链接或 reparse point：{child}")
            directories.append(child.relative_to(cache_path).as_posix())
        for name in filenames:
            child = parent_path / name
            if _is_link_like(child):
                raise CacheSafetyError(f"shader_cache 内含链接或 reparse point：{child}")
            metadata = child.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                raise CacheSafetyError(f"shader_cache 内含非常规文件：{child}")
            files.append((child, child.relative_to(cache_path).as_posix(), metadata))

    total_bytes = sum(metadata.st_size for _, _, metadata in files)
    processed = 0
    if progress is not None:
        progress(0, total_bytes)
    states: list[_FileState] = []
    for path, relative, metadata in sorted(files, key=lambda item: item[1].casefold()):
        digest = sha256_file(path)
        after = path.lstat()
        if _is_link_like(path) or (
            after.st_size != metadata.st_size or after.st_mtime_ns != metadata.st_mtime_ns
        ):
            raise CacheSafetyError(f"缓存文件在 SHA-256 校验期间发生变化：{path}")
        processed += metadata.st_size
        states.append(
            _FileState(
                relative_path=relative,
                size=metadata.st_size,
                mtime_ns=metadata.st_mtime_ns,
                sha256=digest,
            )
        )
        if progress is not None:
            progress(processed, total_bytes)
    last_modified = max(
        (metadata.st_mtime for _, _, metadata in files),
        default=None,
    )
    return _TreeManifest(
        directories=tuple(sorted(directories, key=str.casefold)),
        files=tuple(states),
        total_bytes=total_bytes,
        last_modified=last_modified,
    )


def _cache_info(
    cache_path: Path,
    *,
    size_threshold: int,
    age_days: int,
) -> tuple[CacheInfo, DiagnosticsIssue | None]:
    if not cache_path.exists():
        return CacheInfo(cache_path, False, 0, 0, None, False, False), None
    try:
        file_count = 0
        total_bytes = 0
        newest = 0.0
        for parent, dirnames, filenames in os.walk(cache_path, followlinks=False):
            parent_path = Path(parent)
            for name in dirnames:
                if _is_link_like(parent_path / name):
                    raise CacheSafetyError(
                        f"shader_cache 内含链接或 reparse point：{parent_path / name}"
                    )
            for name in filenames:
                path = parent_path / name
                if _is_link_like(path):
                    raise CacheSafetyError(f"shader_cache 内含链接或 reparse point：{path}")
                metadata = path.lstat()
                if not stat.S_ISREG(metadata.st_mode):
                    raise CacheSafetyError(f"shader_cache 内含非常规文件：{path}")
                file_count += 1
                total_bytes += metadata.st_size
                newest = max(newest, metadata.st_mtime)
        last_modified = newest or None
    except CacheSafetyError as exc:
        return CacheInfo(cache_path, True, 0, 0, None, False, False), DiagnosticsIssue(
            cache_path,
            "cache_layout",
            str(exc),
        )
    size_warning = total_bytes >= size_threshold
    age_warning = bool(
        last_modified is not None and time.time() - last_modified >= age_days * 86400
    )
    return (
        CacheInfo(
            path=cache_path,
            exists=True,
            file_count=file_count,
            total_bytes=total_bytes,
            last_modified=last_modified,
            size_warning=size_warning,
            age_warning=age_warning,
        ),
        None,
    )


def _third_party_files(game_root: Path | None) -> tuple[ThirdPartyFile, ...]:
    if game_root is None:
        return ()
    binaries = Path(game_root) / "binaries" / "x64"
    if not binaries.is_dir():
        return ()
    found: list[ThirdPartyFile] = []
    for path in sorted(binaries.rglob("*"), key=lambda item: str(item).casefold()):
        try:
            if _is_link_like(path) or not path.is_file():
                continue
        except CacheSafetyError:
            continue
        name = path.name.casefold()
        suffix = path.suffix.casefold()
        relative_posix = path.relative_to(binaries).as_posix()
        if relative_posix.casefold() in _OFFICIAL_BINARIES_RELATIVE_PATHS:
            continue
        reason: str | None = None
        if name in _COMMON_INJECTOR_NAMES or name.startswith(_COMMON_INJECTOR_PREFIXES):
            reason = "常见代理/注入器文件名，仅作第三方文件线索。"
        elif suffix in _CONFIG_SUFFIXES:
            reason = "binaries/x64 内配置文件或 ASI 插件，仅作排查线索。"
        if reason is not None:
            found.append(
                ThirdPartyFile(
                    path=path,
                    relative_path=relative_posix,
                    reason=reason,
                )
            )
    return tuple(found)


def _cache_warning_findings(
    cache_info: CacheInfo | None,
    third_party_files: Sequence[ThirdPartyFile],
) -> list[DiagnosticFinding]:
    results: list[DiagnosticFinding] = []
    if cache_info is not None:
        if cache_info.size_warning:
            results.append(
                DiagnosticFinding(
                    finding=LogFinding(
                        level="warning",
                        rule_id="shader-cache-size-warning",
                        title="着色器缓存体积较大",
                        detail="缓存体积达到提醒阈值；这不证明缓存损坏或导致崩溃。",
                        source_file=str(cache_info.path),
                        line_number=0,
                        suspected_mods=(),
                        suggestion="需要排查时先完整备份，再清理缓存并复测。",
                    ),
                    raw_excerpt=f"total_bytes={cache_info.total_bytes}",
                    certainty="candidate",
                    vfs_lookup_status="not_requested",
                )
            )
        if cache_info.age_warning:
            results.append(
                DiagnosticFinding(
                    finding=LogFinding(
                        level="warning",
                        rule_id="shader-cache-age-warning",
                        title="着色器缓存长期未更新",
                        detail="缓存年龄达到提醒阈值；这不证明缓存损坏或导致崩溃。",
                        source_file=str(cache_info.path),
                        line_number=0,
                        suspected_mods=(),
                        suggestion="需要排查时先完整备份，再清理缓存并复测。",
                    ),
                    raw_excerpt=f"last_modified={cache_info.last_modified}",
                    certainty="candidate",
                    vfs_lookup_status="not_requested",
                )
            )
    for item in third_party_files:
        results.append(
            DiagnosticFinding(
                finding=LogFinding(
                    level="warning",
                    rule_id="third-party-binary",
                    title="binaries\\x64 第三方文件线索",
                    detail=item.reason,
                    source_file=str(item.path),
                    line_number=0,
                    suspected_mods=(),
                    suggestion="核对文件来源；不要仅凭文件名判断本地 Mod ID 或根因。",
                ),
                raw_excerpt=item.relative_path,
                certainty="candidate",
                vfs_lookup_status="not_requested",
            )
        )
    return results


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _to_jsonable(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_to_jsonable(item) for item in value]
    return value


def _redact_text(value: str, *, username: str | None) -> str:
    text = _WINDOWS_USER_PATH.sub(r"\1<USER>", value)
    text = _UNIX_USER_PATH.sub(r"\1<USER>", text)
    text = re.sub(r"(?i)%USERPROFILE%", "<USERPROFILE>", text)
    if username:
        patterns = (
            rf"(?i)([a-z]:[\\/]+Users[\\/]+){re.escape(username)}",
            rf"(?i)(/home/){re.escape(username)}",
        )
        for pattern in patterns:
            text = re.sub(pattern, r"\1<USER>", text)
        text = re.sub(re.escape(username), "<USER>", text, flags=re.IGNORECASE)
    return text


def _redact_values(value: Any, *, username: str | None) -> Any:
    if isinstance(value, str):
        return _redact_text(value, username=username)
    if isinstance(value, list):
        return [_redact_values(item, username=username) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact_values(item, username=username) for key, item in value.items()}
    return value


def _preserve_current_directory(cache_path: Path, docs_root: Path) -> Path | None:
    """移除已确认的空目录，其他内容整体改名保留，绝不递归删除。"""
    if not cache_path.exists():
        return None
    if cache_path.is_dir() and not _is_link_like(cache_path) and not any(cache_path.iterdir()):
        cache_path.rmdir()
        return None
    preserved = docs_root / f".shader_cache.commit-failed-{uuid.uuid4().hex}"
    os.rename(cache_path, preserved)
    return preserved


def _restore_original_directory(
    retired_path: Path,
    cache_path: Path,
    docs_root: Path,
) -> tuple[bool, tuple[Path, ...]]:
    """优先恢复实际 retired 目录，并保留后来写入提交目录的数据。"""
    preserved: list[Path] = []
    try:
        current = _preserve_current_directory(cache_path, docs_root)
        if current is not None:
            preserved.append(current)
        os.rename(retired_path, cache_path)
    except OSError:
        return False, tuple(preserved)
    return True, tuple(preserved)


def _restore_verified_backup(
    backup_path: Path,
    cache_path: Path,
    docs_root: Path,
    expected: _TreeManifest,
) -> tuple[bool, tuple[Path, ...]]:
    preserved: list[Path] = []
    try:
        current = _preserve_current_directory(cache_path, docs_root)
        if current is not None:
            preserved.append(current)
        shutil.copytree(backup_path, cache_path, symlinks=True)
        restored = _cache_manifest(cache_path)
    except (OSError, CacheSafetyError):
        return False, tuple(preserved)
    return restored == expected, tuple(preserved)


def _extract_mounted_mods_from_log(lines: Sequence[str]) -> tuple[str, ...]:
    """从 game.log 最后一个启动段解析引擎实际加载/挂载的 Mod token 列表。"""
    if not lines:
        return ()
    # 反向定位最后一次非异常边界（即最近一次游戏启动段起点），避免被 *** Exception *** 截断
    session_start = 0
    for idx in range(len(lines) - 1, -1, -1):
        line = lines[idx]
        if _DIAGNOSTIC_BOUNDARY.match(line) and not _EXCEPTION_MARKER.match(line):
            session_start = idx
            break
    last_segment = lines[session_start:]
    tokens: list[str] = []
    for line in last_segment:
        for pattern in (_LOG_MOD_APPLIED, _LOG_MOD_ACTIVATE):
            match = pattern.search(line)
            if match:
                raw_token = match.group(1).strip()
                if raw_token:
                    canonical = _canonical_token(raw_token)
                    if canonical not in tokens:
                        tokens.append(canonical)
        mount_match = _LOG_MOUNT_WORKSHOP.search(line)
        if mount_match:
            canonical = f"mod_{mount_match.group(1)}:0"
            if canonical not in tokens:
                tokens.append(canonical)
    return tuple(tokens)


def _build_mounted_comparison(
    log_tokens: tuple[str, ...],
    baseline_tokens: tuple[str, ...] | None,
) -> MountedModsComparison | None:
    if not log_tokens or baseline_tokens is None:
        return None
    canonical_options = _canonical_tokens(baseline_tokens)
    log_set = set(log_tokens)
    opt_set = set(canonical_options)
    return MountedModsComparison(
        log_tokens=log_tokens,
        options_tokens=canonical_options,
        matches_current_options=(log_tokens == canonical_options),
        only_in_log=tuple(tok for tok in log_tokens if tok not in opt_set),
        only_in_options=tuple(tok for tok in canonical_options if tok not in log_set),
    )


class LogDiagnosticsService:
    """按规则库扫描日志，并执行受保护的缓存备份清理。"""

    def __init__(
        self,
        *,
        rules: Sequence[LogDiagnosticRule] = LOG_DIAGNOSTIC_RULES,
        context_lines: int = DEFAULT_CONTEXT_LINES,
        max_crash_logs: int = DEFAULT_MAX_CRASH_LOGS,
        cache_size_warning_bytes: int = SHADER_CACHE_SIZE_WARNING_BYTES,
        cache_age_warning_days: int = SHADER_CACHE_AGE_WARNING_DAYS,
        integrity_fn: Callable[[], ProcessIntegrity] | None = None,
        path_security_inspector: Callable[[Path | str], DirectorySecurityStatus] | None = None,
    ) -> None:
        if context_lines < 0 or max_crash_logs < 0:
            raise ValueError("日志上下文和崩溃日志数量不能为负数。")
        if cache_size_warning_bytes < 0 or cache_age_warning_days < 0:
            raise ValueError("缓存告警阈值不能为负数。")
        self.rules = tuple(rules)
        self.context_lines = context_lines
        self.max_crash_logs = max_crash_logs
        self.cache_size_warning_bytes = cache_size_warning_bytes
        self.cache_age_warning_days = cache_age_warning_days
        self._integrity_fn = integrity_fn or get_process_integrity_level
        self._path_security_inspector = path_security_inspector or inspect_path_security

    def _security_findings(
        self,
        *,
        docs_root: Path,
        game_root: Path | None,
        workshop_root: Path | None,
        app_root: Path | None,
    ) -> list[DiagnosticFinding]:
        """只读检测进程完整性与关键目录 ACL 阻断项，产出结构化权限诊断。"""
        results: list[DiagnosticFinding] = []
        proc = self._integrity_fn()
        if proc.is_low:
            target = app_root or docs_root
            fix_cmd = build_icacls_fix_command(target)
            results.append(
                DiagnosticFinding(
                    finding=LogFinding(
                        level="critical",
                        rule_id="windows-low-integrity-process",
                        title="工作台运行在 Windows 低完整性模式",
                        detail=(
                            "EXE 或所在文件夹继承了 Low Mandatory Level，"
                            "Windows 会拒绝访问本地目录、使 Steam 启动提示无法写入目录，"
                            "并拒绝写入 options.set。"
                        ),
                        source_file=str(app_root or docs_root),
                        line_number=0,
                        suspected_mods=(),
                        suggestion=f"将便携包解压至普通文件夹，或运行修复命令：{fix_cmd}",
                    ),
                    raw_excerpt=(
                        f"process_integrity={proc.level} (rid={proc.rid})\nfix_command: {fix_cmd}"
                    ),
                    certainty="candidate",
                    vfs_lookup_status="not_requested",
                )
            )
        candidates: list[Path] = []
        if app_root is not None:
            candidates.append(Path(app_root))
        if game_root is not None:
            candidates.append(Path(game_root) / "mods")
        if workshop_root is not None:
            candidates.append(Path(workshop_root))
        candidates.append(docs_root / "profiles")
        candidates.append(docs_root / "shader_cache")
        seen_paths: set[str] = set()
        for candidate in candidates:
            key = str(candidate).casefold()
            if key in seen_paths or not candidate.exists():
                continue
            seen_paths.add(key)
            sec = self._path_security_inspector(candidate)
            if not sec.has_blocker:
                continue
            tags: list[str] = []
            if sec.low_integrity:
                tags.append("Low Mandatory Level")
            if sec.deny_delete_child:
                tags.append("Everyone:(DENY)(DC)")
            fix_cmd = build_icacls_fix_command(candidate)
            results.append(
                DiagnosticFinding(
                    finding=LogFinding(
                        level="warning",
                        rule_id="windows-directory-acl-blocker",
                        title="关键目录存在异常 Windows 权限标记",
                        detail=(
                            f"目录 {candidate} 命中 {' + '.join(tags)}，"
                            "可能导致打开、写入或替换 Mod 失败。"
                        ),
                        source_file=str(candidate),
                        line_number=0,
                        suspected_mods=(),
                        suggestion=f"请执行修复命令或移除异常权限：{fix_cmd}",
                    ),
                    raw_excerpt=(
                        f"path={candidate}\n"
                        f"flags={', '.join(tags)}\n"
                        f"sddl={sec.sddl or ''}\n"
                        f"fix_command: {fix_cmd}"
                    ),
                    certainty="candidate",
                    vfs_lookup_status="not_requested",
                )
            )
        return results

    def scan(
        self,
        docs_root: Path,
        *,
        options_path: Path | None = None,
        game_root: Path | None = None,
        workshop_root: Path | None = None,
        app_root: Path | None = None,
        active_records: Sequence[ModRecord] = (),
        available_records: Sequence[ModRecord] | None = None,
        active_tokens: Sequence[str] | None = None,
        save_reports: Sequence[SaveModReport] = (),
        index: DiagnosticsIndex | None = None,
        steam_shader_cache_dir: Path | None = None,
    ) -> DiagnosticsReport:
        """扫描日志，并以显式当前配置和完整 catalogue 关联可选存档报告。"""
        root = Path(docs_root)
        findings: list[DiagnosticFinding] = []
        issues: list[DiagnosticsIssue] = []
        seen_findings: set[tuple[str, int, str, str]] = set()
        crash_evidence: list[CrashEvidence] = []
        chosen_options = (
            Path(options_path) if options_path is not None else _find_latest_options(root)
        )
        baseline_tokens = (
            tuple(active_tokens)
            if active_tokens is not None
            else _read_saved_options_tokens(chosen_options)
        )
        baseline_source: SaveBaselineSource = (
            "explicit_active_tokens"
            if active_tokens is not None
            else "options_set"
            if baseline_tokens is not None
            else "unavailable"
        )
        installed_records = tuple(available_records) if available_records is not None else None
        lookup_records = (
            _records_for_active_tokens(baseline_tokens, installed_records)
            if baseline_tokens is not None and installed_records is not None
            else tuple(active_records)
        )
        crash_save_association = _build_crash_save_association(
            tuple(save_reports),
            active_tokens=baseline_tokens,
            available_records=installed_records,
            baseline_source=baseline_source,
        )
        dependency_cache: dict[str, DependencyDiagnosticEvidence] = {}
        mounted_log_tokens: tuple[str, ...] = ()
        game_log = root / "log" / "game.log"
        log_paths: list[Path] = []
        if game_log.is_file():
            log_paths.append(game_log)
        else:
            issues.append(DiagnosticsIssue(game_log, "game_log_missing", "未找到 game.log。"))

        minidumps = root / "log" / "minidumps"
        crash_logs = sorted(
            (path for path in minidumps.glob("*.crash.mdmp.log") if path.is_file()),
            key=lambda path: (path.stat().st_mtime_ns, path.name.casefold()),
            reverse=True,
        )[: self.max_crash_logs]
        log_paths.extend(crash_logs)

        for path in log_paths:
            try:
                lines = _read_log_lines(path)
            except OSError as exc:
                issues.append(DiagnosticsIssue(path, "log_unreadable", f"读取日志失败：{exc}"))
                continue
            if path == game_log:
                mounted_log_tokens = _extract_mounted_mods_from_log(lines)
            crash_evidence.extend(_extract_crash_evidence(path, lines))
            for rule in self.rules:
                patterns = _compile_rule(rule)
                if rule.match_all:
                    contexts = tuple(
                        tuple(offset + local_index for local_index in indexes)
                        for offset, segment in _crash_segments(lines)
                        for indexes in _context_match_indexes(
                            segment,
                            patterns,
                            self.context_lines,
                        )
                    )
                elif rule.min_occurrences > 1:
                    contexts = _consecutive_match_runs(lines, patterns, rule.min_occurrences)
                else:
                    contexts = tuple(
                        (index,)
                        for index in range(len(lines))
                        if _single_line_matches(lines, patterns, index)
                    )
                for indexes in contexts:
                    if not indexes:
                        continue
                    excerpt = _excerpt(lines, indexes)
                    finding_key = (
                        str(path).casefold(),
                        indexes[0] + 1,
                        rule.level,
                        excerpt.casefold(),
                    )
                    if finding_key in seen_findings:
                        continue
                    seen_findings.add(finding_key)
                    suspects, lookup_status = _lookup_suspects(
                        excerpt,
                        rule,
                        lookup_records,
                        index,
                    )
                    detail = (
                        rule.detail
                        if rule.level == "noise"
                        else f"{rule.detail}（日志候选线索，需结合其他证据。）"
                    )
                    suggestion = rule.suggestion
                    save_association = None
                    dependency_evidence: tuple[DependencyDiagnosticEvidence, ...] = ()
                    if rule.rule_id == "dynamic-campaign-crash":
                        save_association = crash_save_association
                        detail = f"{detail} {save_association.message}"
                        if save_association.status == "candidate_differences":
                            suggestion = (
                                f"{suggestion} 先比较候选存档的结构化 token 差异，"
                                "再复测；不能据此认定具体存档或 Mod 是根因。"
                            )
                            suspects = tuple(
                                dict.fromkeys(
                                    (
                                        *suspects,
                                        *(
                                            ref
                                            for candidate in save_association.candidates
                                            for ref in candidate.changed_refs
                                        ),
                                    )
                                )
                            )
                        else:
                            suggestion = f"{suggestion} 当前未建立明确存档/Mod 切换证据。"
                    elif rule.rule_id in _DEPENDENCY_RULE_IDS:
                        evidence = dependency_cache.setdefault(
                            rule.rule_id,
                            _dependency_evidence(
                                rule.rule_id,
                                active_tokens=baseline_tokens,
                                available_records=installed_records,
                            ),
                        )
                        dependency_evidence = (evidence,)
                        rendered_evidence = "；".join(evidence.messages)
                        detail = (
                            f"{detail} 已连接可复核结构证据：{rendered_evidence}"
                            if evidence.status == "linked"
                            else f"{detail} 证据不足：{rendered_evidence}"
                        )
                        if evidence.status == "linked":
                            suspects = tuple(dict.fromkeys((*suspects, *evidence.refs)))
                    findings.append(
                        DiagnosticFinding(
                            finding=LogFinding(
                                level=rule.level,
                                rule_id=rule.rule_id,
                                title=rule.title,
                                detail=detail,
                                source_file=str(path),
                                line_number=indexes[0] + 1,
                                suspected_mods=suspects,
                                suggestion=suggestion,
                            ),
                            raw_excerpt=excerpt,
                            certainty="noise" if rule.level == "noise" else "candidate",
                            vfs_lookup_status=lookup_status,
                            save_association=save_association,
                            dependency_evidence=dependency_evidence,
                        )
                    )

        render_settings = _render_settings(chosen_options, findings, issues)
        cache_path = root / "shader_cache"
        cache_info, cache_issue = _cache_info(
            cache_path,
            size_threshold=self.cache_size_warning_bytes,
            age_days=self.cache_age_warning_days,
        )
        if cache_issue is not None:
            issues.append(cache_issue)
        steam_cache_info: CacheInfo | None = None
        if steam_shader_cache_dir is not None:
            steam_cache_info, _steam_issue = _cache_info(
                Path(steam_shader_cache_dir),
                size_threshold=self.cache_size_warning_bytes,
                age_days=self.cache_age_warning_days,
            )
        mounted_comparison = _build_mounted_comparison(mounted_log_tokens, baseline_tokens)
        third_party = _third_party_files(game_root)
        findings.extend(_cache_warning_findings(cache_info, third_party))
        findings.extend(
            self._security_findings(
                docs_root=root,
                game_root=game_root,
                workshop_root=workshop_root,
                app_root=app_root,
            )
        )
        findings.sort(
            key=lambda item: (
                _LEVEL_ORDER[item.finding.level],
                item.finding.source_file.casefold(),
                item.finding.line_number,
                item.finding.rule_id,
            )
        )
        return DiagnosticsReport(
            findings=tuple(findings),
            render_settings=render_settings,
            cache_info=cache_info,
            third_party_files=third_party,
            scanned_files=tuple(log_paths),
            issues=tuple(issues),
            scanned_at=int(time.time()),
            crash_evidence=tuple(crash_evidence),
            mounted_comparison=mounted_comparison,
            steam_shader_cache=steam_cache_info,
        )

    @staticmethod
    def export_report(
        report: DiagnosticsReport,
        destination: Path,
        redact: bool = True,
    ) -> Path:
        """以 UTF-8 JSON 原子导出报告；默认脱敏用户名路径。"""
        target = Path(destination)
        payload = _to_jsonable(report)
        if redact:
            payload = _redact_values(payload, username=Path.home().name)
        atomic_write_json(target, payload)
        return target

    @staticmethod
    def clear_shader_cache(
        docs_root: Path,
        backup_root: Path,
        *,
        guard: WriteGuard | None = None,
        progress: CacheProgress | None = None,
    ) -> CacheClearResult:
        """完整备份并校验 shader_cache 后，以目录替换方式清空其内容。"""
        docs = Path(docs_root).resolve(strict=True)
        cache_path = docs / "shader_cache"
        if not cache_path.exists():
            return CacheClearResult(
                cache_path=cache_path,
                backup_path=None,
                preserved_paths=(),
                file_count=0,
                total_bytes=0,
                cleared=False,
            )
        if _is_link_like(cache_path) or not cache_path.is_dir():
            raise CacheSafetyError("shader_cache 必须是普通目录，且不能是链接或 reparse point。")

        backup_base = Path(backup_root).resolve(strict=False)
        if backup_base == cache_path or backup_base.is_relative_to(cache_path):
            raise CacheSafetyError("备份目录不能位于 shader_cache 内。")
        write_guard = guard or ProcessGuard()
        try:
            write_guard.ensure_stopped()
        except ProcessRunningError as exc:
            return CacheClearResult(
                cache_path=cache_path,
                backup_path=None,
                preserved_paths=(),
                file_count=0,
                total_bytes=0,
                cleared=False,
                failure_reason=str(exc),
            )
        backup_base.mkdir(parents=True, exist_ok=True)
        if _is_link_like(backup_base):
            raise CacheSafetyError("备份根目录不能是链接或 reparse point。")

        expected = _cache_manifest(cache_path, progress=progress)
        stamp = timestamp_token()
        backup_path = backup_base / f"shader_cache-{stamp}"
        sequence = 1
        while backup_path.exists():
            backup_path = backup_base / f"shader_cache-{stamp}_{sequence:03d}"
            sequence += 1
        try:
            shutil.copytree(cache_path, backup_path, symlinks=True)
            copied = _cache_manifest(backup_path)
            if copied != expected:
                raise CacheSafetyError("缓存备份逐文件 SHA-256 校验不一致。")
            write_guard.ensure_stopped()
            if _cache_manifest(cache_path) != expected:
                raise CacheSafetyError("备份期间 shader_cache 被外部修改，已中止。")
        except (OSError, ProcessRunningError, CacheSafetyError) as exc:
            if backup_path.exists():
                shutil.rmtree(backup_path, ignore_errors=True)
            return CacheClearResult(
                cache_path=cache_path,
                backup_path=None,
                preserved_paths=(),
                file_count=len(expected.files),
                total_bytes=expected.total_bytes,
                cleared=False,
                failure_reason=str(exc),
            )

        stage = docs / f".shader_cache.empty-{uuid.uuid4().hex}"
        retired = docs / f".shader_cache.retired-{uuid.uuid4().hex}"
        stage.mkdir()
        swapped = False
        commit_verified = False
        preserved_paths: tuple[Path, ...] = ()
        try:
            os.rename(cache_path, retired)
            swapped = True
            os.rename(stage, cache_path)
            write_guard.ensure_stopped()
            if _cache_manifest(retired) != expected:
                raise CacheSafetyError("提交期间缓存内容变化，已回滚。")
            commit_verified = True
            shutil.rmtree(retired)
        except (OSError, ProcessRunningError, CacheSafetyError) as exc:
            restored = True
            if swapped and retired.exists() and not commit_verified:
                restored, preserved_paths = _restore_original_directory(
                    retired,
                    cache_path,
                    docs,
                )
            elif swapped:
                restored, preserved_paths = _restore_verified_backup(
                    backup_path,
                    cache_path,
                    docs,
                    expected,
                )
            failure_reason = str(exc)
            if not restored:
                failure_reason = (
                    f"{failure_reason}；自动恢复失败，原目录与恢复副本均保留供人工处理："
                    f"retired={retired}，backup={backup_path}"
                )
            elif preserved_paths:
                failure_reason = f"{failure_reason}；提交期间新生成的数据已保留到：" + "、".join(
                    str(path) for path in preserved_paths
                )
            with contextlib.suppress(OSError):
                if stage.exists():
                    stage.rmdir()
            return CacheClearResult(
                cache_path=cache_path,
                backup_path=backup_path,
                preserved_paths=tuple(preserved_paths),
                file_count=len(expected.files),
                total_bytes=expected.total_bytes,
                cleared=False,
                failure_reason=failure_reason,
            )
        finally:
            with contextlib.suppress(OSError):
                if stage.exists():
                    stage.rmdir()
        return CacheClearResult(
            cache_path=cache_path,
            backup_path=backup_path,
            preserved_paths=(),
            file_count=len(expected.files),
            total_bytes=expected.total_bytes,
            cleared=True,
        )


__all__ = [
    "CacheClearResult",
    "CacheInfo",
    "CacheSafetyError",
    "CrashEvidence",
    "CrashEvidenceLine",
    "CrashSaveAssociation",
    "DependencyDiagnosticEvidence",
    "DiagnosticFinding",
    "DiagnosticsIndex",
    "DiagnosticsIssue",
    "DiagnosticsReport",
    "DiagnosticsServiceError",
    "LogDiagnosticsService",
    "RenderSettings",
    "SaveBaselineSource",
    "SaveBindingDifference",
    "ThirdPartyFile",
    "WriteGuard",
]
