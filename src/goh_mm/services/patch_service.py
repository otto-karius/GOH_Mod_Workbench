"""Read-only merge planning. Only the managed transaction can install a plan."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from goh_mm.core.exceptions import GohMMError
from goh_mm.core.fs_utils import sha256_bytes, validate_archive_member
from goh_mm.core.gem_dual import directives, parse_batch
from goh_mm.core.models import PoConflict, VfsConflict
from goh_mm.services.conflict_service import _compare_three
from goh_mm.services.mod_import_service import ManagedModTransactionPipeline as Pipeline
from goh_mm.services.po_service import reference_keys
from goh_mm.services.static_audit_service import audit_po_text
from goh_mm.services.vfs_index_service import VfsIndexService


class PatchError(GohMMError):
    """An incomplete or stale synthesis request."""


@dataclass(frozen=True)
class Block:
    winner: str
    loser: str


@dataclass(frozen=True)
class Source:
    owner: str
    path: str
    digest: str


@dataclass(frozen=True)
class Output:
    path: str
    kind: str
    parts: tuple[str | Block, ...]
    sources: tuple[Source, ...]

    def render(self, choices: Mapping[int, str]) -> bytes:
        result = []
        for i, part in enumerate(self.parts):
            if isinstance(part, str):
                result.append(part)
            elif choices.get(i) in ("winner", "loser"):
                result.append(part.winner if choices[i] == "winner" else part.loser)
            else:
                raise PatchError(f"未解决的冲突块 {i + 1}")
        return "".join(result).encode()


def merge(base: str, winner: str, loser: str) -> tuple[str | Block, ...]:
    """Group intersecting edits in base coordinates, preserving untouched bytes."""
    _, left, right = _compare_three(winner, loser, base, False)
    edits = sorted(
        (h.right_start, h.right_end, side, "".join(h.left_lines))
        for side, view in enumerate((left, right))
        for h in view
        if h.tag != "equal"
    )
    lines = base.splitlines(keepends=True)
    parts: list[str | Block] = []
    cursor = 0
    i = 0
    while i < len(edits):
        start, end = edits[i][:2]
        j = i + 1
        while j < len(edits) and (edits[j][0] < end or edits[j][0] == start):
            end = max(end, edits[j][1])
            j += 1
        parts.append("".join(lines[cursor:start]))
        original = "".join(lines[start:end])
        results = []
        for side in (0, 1):
            offset = start
            chunks = []
            for a, b, n, replacement in edits[i:j]:
                if n == side:
                    chunks.extend(("".join(lines[offset:a]), replacement))
                    offset = b
            chunks.append("".join(lines[offset:end]))
            results.append("".join(chunks))
        x, y = results
        parts.append(y if x == original else x if y == original or x == y else Block(x, y))
        cursor = end
        i = j
    parts.append("".join(lines[cursor:]))
    return tuple(parts)


def _read(index: VfsIndexService, owner: str, path: str) -> tuple[str, Source]:
    data = index.read_bytes(owner, path, max_bytes=5242880)
    return data.decode("utf-8"), Source(owner, path, sha256_bytes(data))


def plan_merge(index: VfsIndexService, conflict: VfsConflict, loser_index: int = -1) -> Output:
    path = conflict.vfs_path
    a, sa = _read(index, str(conflict.winner), path)
    b, sb = _read(index, str(conflict.losers[loser_index]), path)
    if index.entries("vanilla", (path,)):
        base, sc = _read(index, "vanilla", path)
        return Output(path, "merge", merge(base, a, b), (sa, sb, sc))
    return Output(path, "merge", (a if a == b else Block(a, b),), (sa, sb))


def plan_po(index: VfsIndexService, hit: PoConflict, choice: int = -1) -> Output:
    loc = hit.locations[choice]
    text, source = _read(index, str(loc.ref), loc.path)
    lines = text.lstrip("\ufeff").splitlines(keepends=True)
    start = loc.line - 1
    if start and lines[start - 1].lstrip().startswith("msgctxt"):
        start -= 1
    end = loc.line
    while end < len(lines) and lines[end].lstrip().startswith(('"', "msgstr", "msgid_plural")):
        end += 1
    fragment = "".join(lines[start:end]).rstrip("\r\n") + "\n"
    keys = reference_keys(fragment.encode())
    if len(keys) != 1 or keys[0][:2] != (hit.context, hit.msgid):
        raise PatchError("翻译条目已变化，请重新分析。")
    folder = f"{hit.locale}/" if hit.locale else ""
    return Output(f"localizations/{folder}zz_workbench.po", "po", (fragment,), (source,))


def plan_fix(index: VfsIndexService, owner: str, path: str, rule: str) -> Output:
    text, src = _read(index, owner, path)
    inputs = (src,)
    if rule == "roster-conquest-missing-vanilla-include":
        base, vanilla = _read(index, "vanilla", path)
        inputs += (vanilla,)
        data = [s.encode() for s in (base, text)]
        sets = []
        for raw, (tree, error) in zip(data, parse_batch(data), strict=True):
            if error:
                raise PatchError("无法安全分析 include。")
            sets.append([d.value for d in directives(raw, tree) if d.kind == "include"])
        text += "".join(f'\n(include "{key}")' for key in sets[0] if key not in sets[1])
    elif rule == "conquest-inf-tier-missing-r-rm":

        def repair(m: re.Match[str]) -> str:
            body = m[0][:-1]
            for key, value in (("r", 1), ("rm", 99)):
                if not re.search(rf"\b{key}\s*\(", body):
                    body += f" {key}({value})"
            return body + ")"

        text = re.sub(r'\("inf_tier[^"]*"(?:[^();"\\]|\([^()";]*\))*\)', repair, text)
    elif rule == "po-format-invalid":
        text = re.sub(r'(?m)^"([\w-]+:[^"\r\n]*)\r?\n"$', lambda m: '"' + m[1] + r'\n"', text)
    else:
        raise PatchError("该问题不能自动修正。")
    if sha256_bytes(text.encode()) == src.digest:
        raise PatchError("没有可确定修正的内容。")
    return Output(path, "fix", (text,), inputs)


def plan_rule(index: VfsIndexService, path: str, old: int, new: int) -> Output:
    if not path.startswith("set/multiplayer/units/") or not 0 <= new <= 1_000_000:
        raise PatchError("购买规则路径或数值非法。")
    text, src = _read(index, "vanilla", path)
    raw = text.encode()
    tree, error = parse_batch([raw])[0]
    if error:
        raise PatchError("无法读取购买规则。")
    edits = []
    for i, (_, kind, start, end, _) in enumerate(tree):
        if (
            kind == 40
            and i
            and raw[tree[i - 1][2] : tree[i - 1][3]] == b"cost"
            and raw[start + 1 : end - 1].strip() == str(old).encode()
        ):
            edits.append((start + 1, end - 1))
    if not edits:
        raise PatchError("未找到对应购买费用。")
    for start, end in reversed(edits):
        raw = raw[:start] + str(new).encode() + raw[end:]
    return Output(path, "rule", (raw.decode(),), (src,))


def materialize(
    index: VfsIndexService, profile: str, plans: list[tuple[Output, dict[int, str]]]
) -> dict[str, bytes]:
    if not plans or not profile:
        raise PatchError("请选择档案和补丁内容。")
    files = {"mod.info": b'{mod {name "Workbench Patch"} {desc "Managed by GOH Mod Workbench"}}\n'}
    entries = []
    sources = []
    scripts = []
    for plan, choices in plans:
        path = plan.path
        validate_archive_member(path)
        if not path.endswith((".set", ".presets", ".inc", ".pattern", ".po")):
            raise PatchError("补丁仅支持脚本与翻译文本。")
        target = path if path.startswith("localizations/") else "resource/" + path
        if target in files:
            raise PatchError("同一补丁输出路径不能重复。")
        data = plan.render(choices)
        if path.endswith(".po"):
            keys = (
                [(context, key) for context, key, _ in reference_keys(data)]
                if not audit_po_text(data.decode())
                else []
            )
            if not keys or len(keys) != len(set(keys)):
                raise PatchError("PO 语法检查失败。")
        else:
            scripts.append(data)
        for src in plan.sources:
            if _read(index, src.owner, src.path)[1] != src:
                raise PatchError("预览后源文件已变化。")
        files[target] = data
        inputs = [vars(src) for src in plan.sources]
        sources.extend(inputs)
        entries.append(
            dict(
                vfs_path=path,
                origin_kind=plan.kind,
                inputs=inputs,
                output_sha256=sha256_bytes(data),
            )
        )
    if any(error for _, error in parse_batch([files["mod.info"], *scripts])):
        raise PatchError("GEM 语法检查失败。")
    marker = dict(
        managed_by="GOH_Mod_Workbench",
        schema_version=1,
        patch_id=Pipeline.PATCH,
        profile_id=profile,
        generated_at=datetime.now(UTC).isoformat(),
        source_snapshot_sha256=sha256_bytes(json.dumps(sources, sort_keys=True).encode()),
        entries=entries,
    )
    files[Pipeline.MARKER] = json.dumps(marker, ensure_ascii=False, indent=2).encode()
    return files
