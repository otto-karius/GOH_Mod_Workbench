"""基于 GoH 引擎实证规则的分层异步只读 Mod 静态检查服务。"""

from __future__ import annotations

import re
import shutil
import struct
import time
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

from goh_mm.core.constants import VANILLA_SOURCE_KEY
from goh_mm.core.gem_dual import Directive, directives, parse_batch
from goh_mm.core.models import ModRecord, ModRef, VersionCompat, VfsEntry
from goh_mm.services.catalogue_service import compare_versions, parse_version_tuple
from goh_mm.services.vfs_index_service import VfsIndexService

StaticAuditLevel = Literal["critical", "warning", "info"]
StaticAuditDepth = Literal["quick", "deep"]
StaticAuditLayer = Literal["L1", "L2", "L3"]

MAX_SINGLE_TEXT_BYTES = 2 * 1024 * 1024
QUICK_MAX_FILE_BYTES = 256 * 1024
QUICK_MAX_FILES = 800
QUICK_MAX_BYTES = 64 * 1024 * 1024
_BATCH_BYTES = 2 * 1024 * 1024

_SCRIPT_SUFFIXES = frozenset({".set", ".inc", ".presets", ".pattern"})
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_INCLUDE_RE = re.compile(r'\(\s*include\s+"([^"]+)"\s*\)', re.IGNORECASE)
_SIXTH_ARMY_RE = re.compile(r"(?:\{\s*army\s+|\barmy\s*\(\s*)(\d+)\b", re.IGNORECASE)
_SQUAD_MACRO_RE = re.compile(r'"squad_with(\d+)types_conquest"', re.IGNORECASE)
_SLOT_PARAM_RE = re.compile(r"\bc(\d+)\s*\(", re.IGNORECASE)
_NAME_PARAM_RE = re.compile(r"\bname\s*\(\s*([^)\s]+)\s*\)", re.IGNORECASE)
_SIDE_PARAM_RE = re.compile(r"\bside\s*\(\s*([^)\s]+)\s*\)", re.IGNORECASE)
_INF_TIER_RE = re.compile(r'"inf_tier[^"]*"', re.IGNORECASE)
_R_PARAM_RE = re.compile(r"\br\s*\(\s*[^)\s]+\s*\)", re.IGNORECASE)
_RM_PARAM_RE = re.compile(r"\brm\s*\(\s*[^)\s]+\s*\)", re.IGNORECASE)
_RESEARCH_POS_RE = re.compile(r'\{\s*"([^"]+)"\s+(-?\d+)\s+(-?\d+)\s*\}')
_VET_LEVEL_RE = re.compile(r"\blvl_(\d+)\b", re.IGNORECASE)
_EBM_FRAME_RE = re.compile(r'\{\s*frame\s+"([^"]+)"', re.IGNORECASE)
_PO_KEYWORD_RE = re.compile(r'^(msgctxt|msgid_plural|msgid|msgstr(?:\[\d+\])?)(?:\s+|(?="))')

ProgressCallback = Callable[[int, int], None]
CancelCheck = Callable[[], bool]


@dataclass(frozen=True, slots=True)
class StaticAuditFinding:
    """单条 Mod 静态检查问题。"""

    mod_ref: ModRef
    level: StaticAuditLevel
    layer: StaticAuditLayer
    rule_id: str
    title: str
    vfs_path: str
    line_number: int | None
    detail: str
    suggestion: str


@dataclass(frozen=True, slots=True)
class StaticAuditReport:
    """一次静态检查的完整只读报告。"""

    scope_refs: tuple[ModRef, ...]
    depth: StaticAuditDepth
    findings: tuple[StaticAuditFinding, ...]
    scanned_files: int
    skipped_large_files: int
    budget_reached: bool
    cancelled: bool
    elapsed_ms: float
    msgfmt_available: bool


@dataclass(frozen=True, slots=True)
class _ReadBudget:
    max_files: int
    max_bytes: int


def _strip_gem_comments(text: str) -> str:
    """去除 `;` 行注释但保留字符串内的 `;`，同时保留行号结构。"""
    out: list[str] = []
    in_string = False
    escaped = False
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ";":
            while i < length and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def audit_gem_delimiters(text: str) -> tuple[int, str] | None:
    """校验 `{}`、`()` 括号配对与双引号闭合，兼容 `(include ...)` 圆括号宏。"""
    stack: list[tuple[str, int]] = []
    in_string = False
    escaped = False
    string_start_line = 1
    line = 1
    i = 0
    length = len(text)
    pairs = {"{": "}", "(": ")"}
    closing_to_open = {"}": "{", ")": "("}

    while i < length:
        ch = text[i]
        if ch == "\n":
            if in_string:
                # GEM 脚本支持字符串内换行仅作记录，不直接阻断；但未闭合直到 EOF 必报错
                pass
            line += 1
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == ";":
            while i < length and text[i] != "\n":
                i += 1
            continue
        if ch == '"':
            in_string = True
            string_start_line = line
            i += 1
            continue
        if ch in pairs:
            stack.append((ch, line))
        elif ch in closing_to_open:
            expected_open = closing_to_open[ch]
            if not stack:
                return line, f"第 {line} 行存在多余的右括号 '{ch}'。"
            top_open, top_line = stack.pop()
            if top_open != expected_open:
                return (
                    line,
                    f"第 {line} 行右括号 '{ch}' 与第 {top_line} 行的 '{top_open}' 不匹配。",
                )
        i += 1

    if in_string:
        return string_start_line, f"第 {string_start_line} 行开始的字符串缺少闭合双引号。"
    if stack:
        top_open, top_line = stack[-1]
        return top_line, f"第 {top_line} 行的 '{top_open}' 缺少对应的闭合括号 '{pairs[top_open]}'。"
    return None


def audit_po_text(text: str) -> tuple[int | None, str] | None:
    """检查 GoH `.po` 本地化文件的常见致命错误（Header 真实换行断裂、未闭合引号、空键结构）。"""
    lines = text.splitlines()
    if not lines:
        return 1, "PO 文件为空。"
    in_entry_type: str | None = None
    saw_msgid = False
    saw_msgstr = False
    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        # 兼容 gettext `#` 注释以及 GoH 社区汉化包广泛采用的 `;` 分隔注释行
        if not stripped or stripped.startswith(("#", ";")):
            continue
        kw_match = _PO_KEYWORD_RE.match(stripped)
        if kw_match is not None:
            kw = kw_match.group(1)
            if kw == "msgid":
                if saw_msgid and not saw_msgstr:
                    return idx, f"第 {idx} 行开始新 msgid 前，上一条 msgid 缺少对应的 msgstr。"
                saw_msgid = True
                saw_msgstr = False
                in_entry_type = "msgid"
            elif kw.startswith("msgstr"):
                if not saw_msgid:
                    return idx, f"第 {idx} 行出现 {kw}，但前方缺少对应的 msgid。"
                saw_msgstr = True
                in_entry_type = "msgstr"
            else:
                in_entry_type = kw
            quote_pos = stripped.find('"')
            if quote_pos < 0 or not _has_balanced_po_quotes(stripped[quote_pos:]):
                return idx, f"第 {idx} 行 PO 字符串引号未闭合或格式非法。"
            continue
        if stripped.startswith('"'):
            if in_entry_type is None:
                return idx, f"第 {idx} 行出现孤立的续行字符串，缺少 msgid/msgstr 头。"
            if not _has_balanced_po_quotes(stripped):
                return idx, f"第 {idx} 行 PO 续行字符串引号未闭合。"
            continue
        return (
            idx,
            f"第 {idx} 行存在裸文本 {stripped[:40]!r}，疑似非 raw 字符串"
            "将 PO Header 中的 '\\n' 转成了真实换行。",
        )

    if saw_msgid and not saw_msgstr:
        return len(lines), "文件末尾存在 msgid 但缺少对应的 msgstr。"
    return None


def _has_balanced_po_quotes(fragment: str) -> bool:
    if len(fragment) < 2 or not fragment.startswith('"') or not fragment.endswith('"'):
        return False
    escaped = False
    for index in range(1, len(fragment) - 1):
        ch = fragment[index]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            return False
    return not escaped


def _inspect_image_header(data: bytes) -> tuple[str, int, int] | None:
    """识别 PNG 或 TGA 头部格式与分辨率。"""
    if len(data) >= 24 and data.startswith(_PNG_SIGNATURE) and data[12:16] == b"IHDR":
        width, height = struct.unpack(">II", data[16:24])
        return ("png", width, height)
    if len(data) >= 18:
        image_type = data[2]
        # 未压缩或 RLE 压缩的常见 TGA 图像类型（1,2,3,9,10,11）
        if image_type in {1, 2, 3, 9, 10, 11}:
            width, height = struct.unpack("<HH", data[12:16])
            pixel_depth = data[16]
            if width > 0 and height > 0 and pixel_depth in {8, 16, 24, 32}:
                return ("tga", width, height)
    return None


def _resolve_include_vfs_path(current_vfs_path: str, raw_target: str) -> str:
    cleaned = raw_target.strip().replace("\\", "/")
    if cleaned.startswith("/"):
        rel = cleaned.lstrip("/")
        if rel.casefold().startswith("resource/"):
            rel = rel[len("resource/") :]
        return PurePosixPath(rel).as_posix().casefold()
    parent = PurePosixPath(current_vfs_path).parent
    combined = (parent / cleaned).as_posix()
    # 折叠 .. 防止出现未归一化的相对路径
    parts: list[str] = []
    for part in combined.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts).casefold()


def _is_quick_candidate(vfs_path: str, file_size: int) -> bool:
    lowered = vfs_path.casefold()
    if lowered.startswith("set/breed/presets/perks/") and lowered.endswith(".inc"):
        return True
    if lowered.startswith("set/multiplayer/units/") and lowered.endswith(".set"):
        return True
    if lowered.startswith("set/dynamic_campaign/unit_research_") and lowered.endswith(".set"):
        return True
    if lowered.startswith("set/ability/veterancy") and lowered.endswith((".set", ".inc")):
        return True
    if lowered.startswith("localizations/") and lowered.endswith(".po"):
        return True
    return bool(
        lowered.startswith("set/")
        and lowered.endswith((".set", ".inc"))
        and file_size <= QUICK_MAX_FILE_BYTES
    )


def _quick_priority(vfs_path: str) -> tuple[int, str]:
    lowered = vfs_path.casefold()
    if lowered.startswith("set/breed/presets/perks/"):
        return (0, lowered)
    if lowered.startswith("set/multiplayer/units/"):
        return (1, lowered)
    if lowered.startswith("set/dynamic_campaign/unit_research_"):
        return (2, lowered)
    if lowered.startswith("set/ability/veterancy"):
        return (3, lowered)
    if lowered.startswith("localizations/") and lowered.endswith(".po"):
        return (4, lowered)
    return (5, lowered)


def _batches(entries: Sequence[VfsEntry]) -> Iterator[list[VfsEntry]]:
    chunk: list[VfsEntry] = []
    size = 0
    for entry in entries:
        if chunk and (len(chunk) >= 128 or size + entry.file_size > _BATCH_BYTES):
            yield chunk
            chunk = []
            size = 0
        chunk.append(entry)
        size += entry.file_size
    if chunk:
        yield chunk


class StaticAuditService:
    """面向 GoH 模组的分层、带体积预算的只读静态检查器。"""

    def __init__(self, index: VfsIndexService) -> None:
        self.index = index

    def audit(
        self,
        *,
        records: Sequence[ModRecord],
        all_catalogue_records: Sequence[ModRecord] | None = None,
        active_refs: Sequence[ModRef] = (),
        depth: StaticAuditDepth = "quick",
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> StaticAuditReport:
        """对指定 Mod 列表执行 L1 + L2（及可选 L3）只读静态审计。"""
        started = time.perf_counter()
        catalogue = tuple(all_catalogue_records if all_catalogue_records is not None else records)
        msgfmt_available = shutil.which("msgfmt") is not None
        budget = _ReadBudget(QUICK_MAX_FILES, QUICK_MAX_BYTES)

        # 建立全库已知引擎标识集合用于 {require} 校验
        known_tokens: set[str] = set()
        for item in catalogue:
            known_tokens.add(item.ref.mod_id.casefold())
            known_tokens.add(f"mod_{item.ref.mod_id}".casefold())
            known_tokens.add(item.ref.options_token(0).casefold())
            if item.file_id and item.file_id.strip():
                fid = item.file_id.strip().casefold()
                known_tokens.add(fid)
                known_tokens.add(f"mod_{fid}")
                known_tokens.add(f"{fid}:0")
                known_tokens.add(f"mod_{fid}:0")
            if item.raw_name.strip():
                known_tokens.add(item.raw_name.strip().casefold())
            if item.display_name.strip():
                known_tokens.add(item.display_name.strip().casefold())

        vanilla_paths = self.index.paths_for_source(VANILLA_SOURCE_KEY)
        has_vanilla = bool(vanilla_paths)
        combined_vfs: set[str] = set(vanilla_paths)
        for ref in active_refs:
            combined_vfs.update(self.index.paths_for_source(str(ref)))
        for item in records:
            combined_vfs.update(self.index.paths_for_source(str(item.ref)))

        findings: list[StaticAuditFinding] = []
        scanned_files = 0
        skipped_large = 0
        bytes_read = 0
        budget_reached = False
        cancelled = False

        total_mods = max(1, len(records))
        for mod_idx, record in enumerate(records):
            if cancel_check and cancel_check():
                cancelled = True
                break
            if progress_cb:
                progress_cb(mod_idx, total_mods)

            # L1：元数据与目录校验（零解压开销）
            self._audit_l1_metadata(record, known_tokens, findings)

            entries = self.index.entries(str(record.ref))
            mod_paths = {entry.vfs_path for entry in entries}
            combined_mod_vfs = combined_vfs | mod_paths
            summary = self.index.source_summary(str(record.ref))
            root_path = summary.root_path if summary is not None else record.folder_path

            # L1/L2 待读文本筛选
            candidate_entries: list[VfsEntry] = []
            for entry in entries:
                lowered = entry.vfs_path.casefold()
                is_po = lowered.endswith(".po")
                is_script = lowered.endswith(tuple(_SCRIPT_SUFFIXES))
                if not (is_po or is_script):
                    continue
                if depth == "quick" and not _is_quick_candidate(lowered, entry.file_size):
                    continue
                if entry.file_size > MAX_SINGLE_TEXT_BYTES:
                    skipped_large += 1
                    continue
                candidate_entries.append(entry)

            candidate_entries.sort(key=lambda item: _quick_priority(item.vfs_path))

            # 仅针对需要读取的条目按容器分组批量读取，防止大 .pak 反复打开
            selected_entries: list[VfsEntry] = []
            for entry in candidate_entries:
                if depth == "quick" and scanned_files + len(selected_entries) >= budget.max_files:
                    budget_reached = True
                    break
                if (
                    depth == "quick"
                    and bytes_read + entry.file_size > budget.max_bytes
                    and bytes_read > 0
                ):
                    budget_reached = True
                    break
                selected_entries.append(entry)
                bytes_read += entry.file_size

            units_contents: list[tuple[str, str]] = []
            inf_contents: list[tuple[str, str]] = []
            links: set[tuple[str, str, int]] = set()
            script_refs: dict[str, list[Directive]] = {}
            complete = True
            for chunk in _batches(selected_entries):
                texts = self._batch_read_entries(
                    root_path=root_path, entries=chunk, cancel_check=cancel_check
                )
                scripts = {
                    key: data for key, data in texts.items() if not key.casefold().endswith(".po")
                }
                token = getattr(getattr(cancel_check, "__self__", None), "native_token", None)
                try:
                    parsed = parse_batch(list(scripts.values()), token)
                except InterruptedError:
                    cancelled = True
                    break
                trees = dict(zip(scripts, parsed, strict=True))
                if cancel_check and cancel_check():
                    cancelled = True
                    break
                scanned_files += len(texts)
                for entry in chunk:
                    raw_bytes = texts.get(entry.vfs_path)
                    if raw_bytes is None:
                        complete = False
                        findings.append(
                            StaticAuditFinding(
                                record.ref,
                                "warning",
                                "L2",
                                "unreadable-entry",
                                "无法读取资源",
                                entry.vfs_path,
                                None,
                                "索引条目无法安全读取。",
                                "请刷新索引并检查文件完整性。",
                            )
                        )
                        continue
                    lowered = entry.vfs_path.casefold()
                    try:
                        text = raw_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError as exc:
                        findings.append(
                            StaticAuditFinding(
                                mod_ref=record.ref,
                                level="critical",
                                layer="L2",
                                rule_id="invalid-utf8-encoding",
                                title="脚本或本地化文件非 UTF-8 编码",
                                vfs_path=entry.vfs_path,
                                line_number=None,
                                detail=(f"偏移 {exc.start} 处存在非法 UTF-8 字节。"),
                                suggestion="请使用编辑器将文件另存为无 BOM 的 UTF-8 编码。",
                            )
                        )
                        continue

                    if lowered.endswith(".po"):
                        po_err = audit_po_text(text)
                        if po_err is not None:
                            err_line, err_msg = po_err
                            findings.append(
                                StaticAuditFinding(
                                    mod_ref=record.ref,
                                    level="critical",
                                    layer="L2",
                                    rule_id="po-format-invalid",
                                    title="PO 本地化文件格式错误",
                                    vfs_path=entry.vfs_path,
                                    line_number=err_line,
                                    detail=err_msg,
                                    suggestion=(
                                        "修复 Header 中的转义换行"
                                        "（使用 \\n 而非真实回车）或补全成对引号。"
                                    ),
                                )
                            )
                        continue

                    # 脚本层语法校验
                    tree, fault = trees[entry.vfs_path]
                    refs = directives(raw_bytes, tree)
                    script_refs[lowered] = refs
                    syntax_err = (
                        (fault[0], f"第 {fault[0]} 行 GEM 语法错误 ({fault[1]})") if fault else None
                    )
                    if syntax_err is not None:
                        err_line, err_msg = syntax_err
                        findings.append(
                            StaticAuditFinding(
                                mod_ref=record.ref,
                                level="critical",
                                layer="L2",
                                rule_id="gem-syntax-unbalanced",
                                title="GEM 脚本括号或引号不匹配",
                                vfs_path=entry.vfs_path,
                                line_number=err_line,
                                detail=err_msg,
                                suggestion="检查对应行附近的 `{}`、`()` 与双引号闭合情况。",
                            )
                        )

                    cleaned = _strip_gem_comments(text)
                    self._audit_high_risk_overrides(
                        record=record,
                        vfs_path=lowered,
                        cleaned_text=cleaned,
                        has_vanilla=has_vanilla,
                        findings=findings,
                    )
                    self._audit_sixth_army(record, lowered, cleaned, findings)
                    self._audit_includes(
                        record, lowered, refs, combined_mod_vfs, findings, links, has_vanilla
                    )
                    self._audit_veterancy(record, lowered, cleaned, findings)
                    self._audit_research(record, lowered, cleaned, findings)

                    if lowered.startswith("set/multiplayer/units/") and lowered.endswith(".set"):
                        file_name = PurePosixPath(lowered).name
                        if file_name.startswith("inf_") and lowered.startswith(
                            "set/multiplayer/units/conquest/"
                        ):
                            inf_contents.append((lowered, cleaned))
                        elif file_name.startswith("units_"):
                            units_contents.append((lowered, cleaned))

            if cancelled:
                break
            if depth == "deep" and summary is not None and complete:
                self.index.replace_includes(str(record.ref), summary.fingerprint, links)
                self._audit_graph(record, script_refs, links, vanilla_paths, findings)
            self._audit_conquest_rosters(record, inf_contents, units_contents, findings)

            if depth == "deep" and not cancelled:
                self._audit_l3_assets(
                    record=record,
                    entries=entries,
                    root_path=root_path,
                    units_contents=units_contents,
                    combined_vfs=combined_mod_vfs,
                    has_vanilla=has_vanilla,
                    findings=findings,
                    cancel_check=cancel_check,
                )

        if progress_cb:
            progress_cb(total_mods, total_mods)

        level_rank = {"critical": 0, "warning": 1, "info": 2}
        findings.sort(
            key=lambda item: (
                level_rank[item.level],
                str(item.mod_ref),
                item.vfs_path,
                item.line_number or 0,
            )
        )
        return StaticAuditReport(
            scope_refs=tuple(item.ref for item in records),
            depth=depth,
            findings=tuple(findings),
            scanned_files=scanned_files,
            skipped_large_files=skipped_large,
            budget_reached=budget_reached,
            cancelled=cancelled,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            msgfmt_available=msgfmt_available,
        )

    def _audit_l1_metadata(
        self,
        record: ModRecord,
        known_tokens: set[str],
        findings: list[StaticAuditFinding],
    ) -> None:
        if not record.folder_name_valid:
            findings.append(
                StaticAuditFinding(
                    mod_ref=record.ref,
                    level="critical",
                    layer="L1",
                    rule_id="local-folder-name-invalid",
                    title="本地模组目录名不合法",
                    vfs_path="mod.info",
                    line_number=None,
                    detail=record.folder_name_issue or "目录名包含 GEM2 禁用字符或非 ASCII 字符。",
                    suggestion="将本地目录重命名为纯 ASCII 字母/数字/下划线组合。",
                )
            )

        min_v = (record.min_game_version or "").strip()
        max_v = (record.max_game_version or "").strip()
        if min_v and min_v.casefold() != "any" and parse_version_tuple(min_v) is None:
            findings.append(
                StaticAuditFinding(
                    mod_ref=record.ref,
                    level="warning",
                    layer="L1",
                    rule_id="mod-info-version-range",
                    title="minGameVersion 格式异常",
                    vfs_path="mod.info",
                    line_number=None,
                    detail=f"minGameVersion={min_v!r} 不是标准 X.YYY 版本号或 'any'。",
                    suggestion='请修改为类似 "1.069.0" 或 "any"。',
                )
            )
        elif max_v and max_v.casefold() != "any" and parse_version_tuple(max_v) is None:
            findings.append(
                StaticAuditFinding(
                    mod_ref=record.ref,
                    level="warning",
                    layer="L1",
                    rule_id="mod-info-version-range",
                    title="maxGameVersion 格式异常",
                    vfs_path="mod.info",
                    line_number=None,
                    detail=f"maxGameVersion={max_v!r} 不是标准 X.YYY 版本号或 'any'。",
                    suggestion='请修改为类似 "1.069.0" 或 "any"。',
                )
            )
        elif (
            min_v
            and max_v
            and min_v.casefold() != "any"
            and max_v.casefold() != "any"
            and parse_version_tuple(min_v) is not None
            and parse_version_tuple(max_v) is not None
            and compare_versions(min_v, max_v) > 0
        ):
            findings.append(
                StaticAuditFinding(
                    mod_ref=record.ref,
                    level="warning",
                    layer="L1",
                    rule_id="mod-info-version-range",
                    title="mod.info 版本区间倒置",
                    vfs_path="mod.info",
                    line_number=None,
                    detail=(
                        f"minGameVersion ({min_v}) 大于 maxGameVersion ({max_v})，"
                        "引擎将判定不兼容。"
                    ),
                    suggestion="调整版本号确保 minGameVersion <= maxGameVersion。",
                )
            )

        if record.version_compat is VersionCompat.OUTDATED:
            findings.append(
                StaticAuditFinding(
                    mod_ref=record.ref,
                    level="info",
                    layer="L1",
                    rule_id="mod-info-version-outdated",
                    title="模组声明最大支持版本低于当前游戏版本",
                    vfs_path="mod.info",
                    line_number=None,
                    detail=f"声明上限为 {record.max_game_version}，可能触发游戏启动自动禁用警告。",
                    suggestion="核对是否需要更新模组或确认兼容性。",
                )
            )

        for req in record.requires:
            normalized_req = req.strip().casefold()
            if not normalized_req:
                continue
            head, sep, tail = normalized_req.rpartition(":")
            base_req = head if sep and tail.isdigit() else normalized_req
            token_candidates = {
                normalized_req,
                base_req,
                f"mod_{base_req}",
                f"{base_req}:0",
                f"mod_{base_req}:0",
            }
            if not (token_candidates & known_tokens):
                findings.append(
                    StaticAuditFinding(
                        mod_ref=record.ref,
                        level="critical",
                        layer="L1",
                        rule_id="mod-info-missing-require",
                        title="缺少前置依赖模组",
                        vfs_path="mod.info",
                        line_number=None,
                        detail=f"mod.info 声明前置依赖 {req!r}，但当前模组库中未找到匹配安装项。",
                        suggestion="请订阅/安装对应前置模组并确保它排在本模组之前。",
                    )
                )

    def _audit_high_risk_overrides(
        self,
        *,
        record: ModRecord,
        vfs_path: str,
        cleaned_text: str,
        has_vanilla: bool,
        findings: list[StaticAuditFinding],
    ) -> None:
        if (
            vfs_path
            in {
                "set/breed/presets/perks/health.inc",
                "set/breed/presets/perks/skills.inc",
                "set/breed/presets/perks/specialties.inc",
            }
            and "civilian" not in cleaned_text.casefold()
        ):
            findings.append(
                StaticAuditFinding(
                    mod_ref=record.ref,
                    level="critical",
                    layer="L1",
                    rule_id="global-perk-missing-civilian",
                    title="全局 Perk 文件覆盖且缺失 civilian 宏",
                    vfs_path=vfs_path,
                    line_number=1,
                    detail=(
                        "覆盖了原版全局 perks 文件，但未包含 `civilian` 定义，"
                        "加载原版地图时必发 `define not found: civilian` 崩溃。"
                    ),
                    suggestion=(
                        "删除整文件覆盖并在 breed 中改用内联 raw 属性块，或保留原版全部 define。"
                    ),
                )
            )

        if vfs_path == "set/multiplayer/units/roster_conquest.set" and has_vanilla:
            vanilla_entries = self.index.entries(VANILLA_SOURCE_KEY, (vfs_path,))
            if vanilla_entries and vanilla_entries[0].file_size <= MAX_SINGLE_TEXT_BYTES:
                try:
                    vanilla_text = self.index.read_bytes(
                        VANILLA_SOURCE_KEY, vfs_path, max_bytes=MAX_SINGLE_TEXT_BYTES
                    ).decode("utf-8", errors="replace")
                    vanilla_includes = {
                        inc.strip().casefold()
                        for inc in _INCLUDE_RE.findall(_strip_gem_comments(vanilla_text))
                    }
                    mod_includes = {
                        inc.strip().casefold() for inc in _INCLUDE_RE.findall(cleaned_text)
                    }
                    missing = sorted(vanilla_includes - mod_includes)
                    if missing:
                        sample = ", ".join(missing[:4])
                        findings.append(
                            StaticAuditFinding(
                                mod_ref=record.ref,
                                level="warning",
                                layer="L1",
                                rule_id="roster-conquest-missing-vanilla-include",
                                title="roster_conquest.set 缺少部分原版阵营引入",
                                vfs_path=vfs_path,
                                line_number=None,
                                detail=(
                                    f"相对原版共缺少 {len(missing)} 条 include（如 {sample}），"
                                    "除非刻意屏蔽原版，否则会导致其他阵营兵种消失。"
                                ),
                                suggestion=(
                                    "从原版 roster_conquest.set 复制完整列表"
                                    "并在末尾追加新增 include。"
                                ),
                            )
                        )
                except (OSError, ValueError):
                    return

    @staticmethod
    def _audit_sixth_army(
        record: ModRecord,
        vfs_path: str,
        cleaned_text: str,
        findings: list[StaticAuditFinding],
    ) -> None:
        if not vfs_path.startswith(
            ("set/multiplayer/armies", "set/multiplayer/games", "set/multiplayer/units")
        ):
            return
        for line_no, line in enumerate(cleaned_text.splitlines(), start=1):
            for match in _SIXTH_ARMY_RE.finditer(line):
                army_id = int(match.group(1))
                if army_id >= 5:
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="critical",
                            layer="L1",
                            rule_id="invalid-sixth-army",
                            title="检测到越界阵营槽位（army >= 5）",
                            vfs_path=vfs_path,
                            line_number=line_no,
                            detail=(
                                f"第 {line_no} 行使用了 army {army_id}；"
                                "GoH 引擎仅支持 0–4 号原版阵营槽位，第 6 阵营会导致选阵营界面崩溃。"
                            ),
                            suggestion="请并入 0–4 号既有阵营（如 side(ger)），避免新增 army 5。",
                        )
                    )

    @staticmethod
    def _audit_includes(
        record: ModRecord,
        vfs_path: str,
        refs: list[Directive],
        combined_vfs: set[str],
        findings: list[StaticAuditFinding],
        links: set[tuple[str, str, int]],
        has_vanilla: bool,
    ) -> None:
        reported: set[str] = set()
        for kind, raw, line in refs:
            if kind != "include" or "%" in raw or not raw.strip():
                continue
            target = _resolve_include_vfs_path(vfs_path, raw)
            links.add((vfs_path, target, line))
            if has_vanilla and target not in combined_vfs and target not in reported:
                reported.add(target)
                findings.append(
                    StaticAuditFinding(
                        record.ref,
                        "warning",
                        "L2",
                        "broken-include-target",
                        "include 引用的文件在 VFS 中不存在",
                        vfs_path,
                        line,
                        f"第 {line} 行引用 {raw}，解析为 {target}。",
                        "检查相对路径与前置模组。",
                    )
                )

    def _audit_graph(
        self,
        record: ModRecord,
        refs: dict[str, list[Directive]],
        links: set[tuple[str, str, int]],
        vanilla: frozenset[str],
        findings: list[StaticAuditFinding],
    ) -> None:
        from graphlib import CycleError, TopologicalSorter

        edges: dict[str, set[str]] = defaultdict(set)
        for src, target, _ in sorted(links):
            edges[src].add(target)
        try:
            TopologicalSorter(edges).prepare()
        except CycleError as exc:
            chain = exc.args[1][::-1]
            findings.append(
                StaticAuditFinding(
                    record.ref,
                    "warning",
                    "L3",
                    "include-cycle",
                    "循环引用",
                    chain[0],
                    None,
                    " → ".join(chain),
                    "移除重复引入的脚本。",
                )
            )
        candidates = [k for k in refs if k in vanilla and k.endswith((".inc", ".presets"))]
        if not candidates:
            return
        base = self.index.source_summary(VANILLA_SOURCE_KEY)
        if base is None:
            return
        entries = self.index.entries(VANILLA_SOURCE_KEY, candidates)
        for batch in _batches(entries):
            files = self._batch_read_entries(root_path=base.root_path, entries=batch)
            for path, (tree, error) in zip(files, parse_batch(list(files.values())), strict=True):
                if error:
                    continue
                before = {d.value for d in directives(files[path], tree) if d.kind == "define"}
                if not before:
                    continue
                seen = set()
                pending = [path]
                known = set()
                while pending:
                    origin = pending.pop()
                    if origin in seen:
                        continue
                    seen.add(origin)
                    known.update(d.value for d in refs.get(origin, []) if d.kind == "define")
                    pending.extend(edges.get(origin, ()))
                missing = sorted(before - known)
                if missing:
                    findings.append(
                        StaticAuditFinding(
                            record.ref,
                            "warning",
                            "L3",
                            "vanilla-define-removed",
                            "覆盖文件缺少原版宏",
                            path,
                            None,
                            "、".join(missing),
                            "核对其他来源是否补充了这些定义。",
                        )
                    )

    @staticmethod
    def _audit_veterancy(
        record: ModRecord,
        vfs_path: str,
        cleaned_text: str,
        findings: list[StaticAuditFinding],
    ) -> None:
        if not vfs_path.startswith("set/ability/veterancy"):
            return
        for line_no, line in enumerate(cleaned_text.splitlines(), start=1):
            for match in _VET_LEVEL_RE.finditer(line):
                level_num = int(match.group(1))
                if level_num >= 16:
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="warning",
                            layer="L2",
                            rule_id="veterancy-level-overflow",
                            title="老兵等级超出 4-bit 引擎上限",
                            vfs_path=vfs_path,
                            line_number=line_no,
                            detail=(
                                f"第 {line_no} 行定义了 `lvl_{level_num}`；"
                                "GEM2 仅用 4 bit 存储老兵等级（有效范围 0–15），16 及以上会溢出。"
                            ),
                            suggestion="将最高老兵等级限制在 lvl_15 以内。",
                        )
                    )
                    return

    @staticmethod
    def _audit_research(
        record: ModRecord,
        vfs_path: str,
        cleaned_text: str,
        findings: list[StaticAuditFinding],
    ) -> None:
        if not vfs_path.startswith("set/dynamic_campaign/unit_research_"):
            return
        coords: dict[tuple[int, int], tuple[str, int]] = {}
        for line_no, line in enumerate(cleaned_text.splitlines(), start=1):
            for match in _RESEARCH_POS_RE.finditer(line):
                node_id = match.group(1)
                x, y = int(match.group(2)), int(match.group(3))
                prev = coords.get((x, y))
                if prev is not None and prev[0].casefold() != node_id.casefold():
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="warning",
                            layer="L2",
                            rule_id="conquest-research-coord-collision",
                            title="动态征服科研树节点坐标重叠",
                            vfs_path=vfs_path,
                            line_number=line_no,
                            detail=(
                                f"坐标 ({x}, {y}) 被 `{prev[0]}`（第 {prev[1]} 行）"
                                f"与 `{node_id}`（第 {line_no} 行）重复占用。"
                            ),
                            suggestion="为其中一个科研节点分配空闲网格坐标。",
                        )
                    )
                else:
                    coords[(x, y)] = (node_id, line_no)

    @staticmethod
    def _collect_balanced_lines(lines: list[str], idx: int) -> tuple[str, int]:
        """从起始行按 `()` 括号平衡合并跨行宏调用，返回合并文本与末行索引。"""
        line = lines[idx]
        stmt_parts = [line]
        balance = line.count("(") - line.count(")")
        while balance > 0 and idx + 1 < len(lines):
            idx += 1
            next_line = lines[idx]
            stmt_parts.append(next_line)
            balance += next_line.count("(") - next_line.count(")")
        return " ".join(stmt_parts), idx

    @staticmethod
    def _extract_balanced_call(text: str, start: int) -> str:
        """从给定起点向前回溯最近左括号起提取完整括号平衡语句。"""
        open_pos = text.rfind("(", max(0, start - 16), start + 1)
        if open_pos < 0:
            return text[start : start + 600]
        depth = 0
        in_str = False
        escaped = False
        for pos in range(open_pos, min(len(text), open_pos + 4096)):
            ch = text[pos]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth <= 0:
                    return text[open_pos : pos + 1]
        return text[open_pos : open_pos + 1200]

    @classmethod
    def _audit_conquest_rosters(
        cls,
        record: ModRecord,
        inf_contents: list[tuple[str, str]],
        units_contents: list[tuple[str, str]],
        findings: list[StaticAuditFinding],
    ) -> None:
        for vfs_path, text in inf_contents:
            lines = text.splitlines()
            idx = 0
            while idx < len(lines):
                line = lines[idx]
                if not _INF_TIER_RE.search(line):
                    idx += 1
                    continue
                if re.search(r"\(\s*define\b", line, re.IGNORECASE):
                    idx += 1
                    continue
                start_line = idx + 1
                statement, idx = cls._collect_balanced_lines(lines, idx)
                if not (_R_PARAM_RE.search(statement) and _RM_PARAM_RE.search(statement)):
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="critical",
                            layer="L2",
                            rule_id="conquest-inf-tier-missing-r-rm",
                            title="征服步兵条目缺少 r() 或 rm() 参数",
                            vfs_path=vfs_path,
                            line_number=start_line,
                            detail=(
                                f"第 {start_line} 行使用 inf_tier 宏但缺少必需的 "
                                "r(...) 或 rm(...)，进游戏必报 `Integer expected`。"
                            ),
                            suggestion="补全例如 `r(1) rm(99)` 参数。",
                        )
                    )
                idx += 1

        for vfs_path, text in units_contents:
            # 合并跨行 squad_withNtypes_conquest 语句
            lines = text.splitlines()
            idx = 0
            while idx < len(lines):
                line = lines[idx]
                macro_match = _SQUAD_MACRO_RE.search(line)
                if macro_match is None:
                    idx += 1
                    continue
                expected_n = int(macro_match.group(1))
                start_line = idx + 1
                statement, idx = cls._collect_balanced_lines(lines, idx)
                slots = {int(m.group(1)) for m in _SLOT_PARAM_RE.finditer(statement)}
                if len(slots) != expected_n:
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="warning",
                            layer="L2",
                            rule_id="conquest-squad-arity-mismatch",
                            title="征服班组宏类型数与兵种槽位不一致",
                            vfs_path=vfs_path,
                            line_number=start_line,
                            detail=(
                                f"第 {start_line} 行声明 squad_with{expected_n}types_conquest，"
                                f"但实际解析到 {len(slots)} 个 c1..cN 槽位（{sorted(slots)}）。"
                            ),
                            suggestion=(
                                "保持 squad_withNtypes_conquest 中的 N 与不同兵种数 c1..cN 一致。"
                            ),
                        )
                    )
                idx += 1

    def _audit_l3_assets(
        self,
        *,
        record: ModRecord,
        entries: Sequence[VfsEntry],
        root_path: Path,
        units_contents: list[tuple[str, str]],
        combined_vfs: set[str],
        has_vanilla: bool,
        findings: list[StaticAuditFinding],
        cancel_check: CancelCheck | None,
    ) -> None:
        # 1. 买兵三套图标族存在性与头魔数校验
        declared_squads: list[tuple[str, str, str]] = []
        for vfs_path, text in units_contents:
            for macro_match in _SQUAD_MACRO_RE.finditer(text):
                snippet = self._extract_balanced_call(text, macro_match.start())
                side_m = _SIDE_PARAM_RE.search(snippet)
                name_m = _NAME_PARAM_RE.search(snippet)
                if side_m and name_m:
                    declared_squads.append((vfs_path, name_m.group(1), side_m.group(1)))

        entry_map = {entry.vfs_path: entry for entry in entries}
        icon_entries_to_inspect: list[tuple[VfsEntry, str, tuple[int, int]]] = []
        seen_squads: set[tuple[str, str]] = set()
        for src_path, squad_id, side in declared_squads:
            key = (squad_id.casefold(), side.casefold())
            if key in seen_squads:
                continue
            seen_squads.add(key)
            token = f"{squad_id.casefold()}({side.casefold()})"
            families = (
                (f"interface/scene/unit_icon/{token}_00.tga", "tga", (144, 72)),
                (f"interface/scene/unit_icon_small/{token}_00.tga", "tga", (112, 48)),
                (f"interface/scene/portrait_squad/{token}_00.png", "png", (112, 140)),
            )
            for icon_path, expected_fmt, expected_size in families:
                if icon_path in entry_map:
                    icon_entries_to_inspect.append(
                        (entry_map[icon_path], expected_fmt, expected_size)
                    )
                elif has_vanilla and icon_path not in combined_vfs:
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="warning",
                            layer="L3",
                            rule_id="buy-icon-missing",
                            title="买兵图标缺失",
                            vfs_path=icon_path,
                            line_number=None,
                            detail=(
                                f"班组 {squad_id}({side})（声明于 {src_path}）"
                                f"缺少图标 `{icon_path}`，买兵列表可能显示空白。"
                            ),
                            suggestion=(
                                "补齐 unit_icon (144x72 TGA)、unit_icon_small (112x48 TGA)"
                                " 与 portrait_squad (112x140 PNG)。"
                            ),
                        )
                    )

        if icon_entries_to_inspect:
            icon_bytes = self._batch_read_entries(
                root_path=root_path,
                entries=[item[0] for item in icon_entries_to_inspect],
                cancel_check=cancel_check,
                max_bytes_per_file=MAX_SINGLE_TEXT_BYTES,
            )
            for entry, expected_fmt, expected_size in icon_entries_to_inspect:
                raw = icon_bytes.get(entry.vfs_path)
                if raw is None:
                    continue
                inspected = _inspect_image_header(raw)
                if inspected is None:
                    continue
                actual_fmt, w, h = inspected
                if actual_fmt != expected_fmt:
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="critical",
                            layer="L3",
                            rule_id="buy-icon-format-mismatch",
                            title="买兵图标实际格式与扩展名不匹配",
                            vfs_path=entry.vfs_path,
                            line_number=None,
                            detail=(
                                f"预期 {expected_fmt.upper()}，但文件头实际为 "
                                f"{actual_fmt.upper()}（疑似将 PNG 直接改后缀为 .tga），"
                                "游戏中会显示黑框或空白。"
                            ),
                            suggestion="请使用图像转换工具导出真实格式，勿直接修改扩展名。",
                        )
                    )
                elif (w, h) != expected_size:
                    findings.append(
                        StaticAuditFinding(
                            mod_ref=record.ref,
                            level="info",
                            layer="L3",
                            rule_id="buy-icon-size-unusual",
                            title="买兵图标分辨率非标准尺寸",
                            vfs_path=entry.vfs_path,
                            line_number=None,
                            detail=(
                                f"检测到尺寸 {w}x{h}，"
                                f"原版标准推荐为 {expected_size[0]}x{expected_size[1]}。"
                            ),
                            suggestion="如 UI 裁剪异常请按标准尺寸重新缩放。",
                        )
                    )

        # 2. EBM 帧引用检查
        ebm_entries = [
            entry
            for entry in entries
            if entry.vfs_path.startswith("interface/scene/squad/")
            and entry.vfs_path.endswith(".ebm")
            and entry.file_size <= 64 * 1024
        ]
        if ebm_entries:
            ebm_bytes = self._batch_read_entries(
                root_path=root_path,
                entries=ebm_entries,
                cancel_check=cancel_check,
                max_bytes_per_file=64 * 1024,
            )
            for entry in ebm_entries:
                raw = ebm_bytes.get(entry.vfs_path)
                if raw is None:
                    continue
                text = _strip_gem_comments(raw.decode("utf-8", errors="replace"))
                for match in _EBM_FRAME_RE.finditer(text):
                    rel_frame = match.group(1).strip().replace("\\", "/").lstrip("/")
                    resolved = f"interface/scene/squad/{rel_frame}".casefold()
                    if has_vanilla and resolved not in combined_vfs:
                        findings.append(
                            StaticAuditFinding(
                                mod_ref=record.ref,
                                level="warning",
                                layer="L3",
                                rule_id="ebm-frame-missing",
                                title="EBM 兵牌引用的 TGA 帧文件缺失",
                                vfs_path=entry.vfs_path,
                                line_number=None,
                                detail=(
                                    f"引用帧 `{rel_frame}`（逻辑路径 `{resolved}`）"
                                    "未在 VFS 中找到。"
                                ),
                                suggestion="补齐对应帧的 `.tga` 文件或修正 EBM 路径。",
                            )
                        )

    @staticmethod
    def _batch_read_entries(
        *,
        root_path: Path,
        entries: Sequence[VfsEntry],
        cancel_check: CancelCheck | None = None,
        max_bytes_per_file: int = MAX_SINGLE_TEXT_BYTES,
    ) -> dict[str, bytes]:
        """按容器分组批量读取，避免对大型 `.pak` 重复打开/解析中央目录。"""
        results: dict[str, bytes] = {}
        if not entries:
            return results
        resolved_root = root_path.resolve()
        grouped: dict[str, list[VfsEntry]] = defaultdict(list)
        scatter: list[VfsEntry] = []
        for entry in entries:
            if entry.is_archive and entry.member_name is not None:
                grouped[entry.container_relpath].append(entry)
            else:
                scatter.append(entry)

        for entry in scatter:
            if cancel_check and cancel_check():
                return results
            try:
                candidate = (resolved_root / entry.container_relpath).resolve()
                candidate.relative_to(resolved_root)
                if not candidate.is_file() or candidate.stat().st_size > max_bytes_per_file:
                    continue
                with candidate.open("rb") as stream:
                    results[entry.vfs_path] = stream.read(max_bytes_per_file + 1)[
                        :max_bytes_per_file
                    ]
            except (OSError, ValueError):
                continue

        for rel_container, bucket in grouped.items():
            if cancel_check and cancel_check():
                return results
            try:
                container = (resolved_root / rel_container).resolve()
                container.relative_to(resolved_root)
                if not container.is_file():
                    continue
                with zipfile.ZipFile(container) as zf:
                    for entry in bucket:
                        if cancel_check and cancel_check():
                            return results
                        if entry.member_name is None:
                            continue
                        try:
                            info = zf.getinfo(entry.member_name)
                            if info.file_size > max_bytes_per_file:
                                continue
                            with zf.open(info) as stream:
                                results[entry.vfs_path] = stream.read(max_bytes_per_file)
                        except (KeyError, OSError, zipfile.BadZipFile):
                            continue
            except (OSError, ValueError, zipfile.BadZipFile):
                continue

        return results


__all__ = [
    "MAX_SINGLE_TEXT_BYTES",
    "QUICK_MAX_BYTES",
    "QUICK_MAX_FILES",
    "StaticAuditDepth",
    "StaticAuditFinding",
    "StaticAuditLayer",
    "StaticAuditLevel",
    "StaticAuditReport",
    "StaticAuditService",
    "audit_gem_delimiters",
    "audit_po_text",
]
