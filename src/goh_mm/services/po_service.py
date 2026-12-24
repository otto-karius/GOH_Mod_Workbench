"""Index gettext keys by logical file, context and language for active mods."""

from __future__ import annotations

import importlib
import json
import re
from collections import defaultdict
from typing import Protocol, cast

from goh_mm.core.exceptions import VfsIndexError
from goh_mm.core.models import ModRef, PoConflict, PoLocation
from goh_mm.services.static_audit_service import StaticAuditService, _batches
from goh_mm.services.vfs_index_service import VfsIndexService

Key = tuple[str, str, int]


class _NativePo(Protocol):
    def po_keys(self, documents: list[bytes]) -> list[list[Key]]: ...


def reference_keys(data: bytes) -> list[Key]:
    active = ""
    parts: dict[str, str] = {}
    line = 0
    result = []
    for i, raw in enumerate(data.decode("utf-8-sig").split("\n"), 1):
        raw = raw.strip()
        if not raw or raw.startswith(("#", ";")):
            continue
        match = re.fullmatch(r'(\w+(?:\[\d+\])?)?\s*(".*")', raw)
        if not match:
            raise ValueError(i)
        field, word = match.groups()
        if field:
            active = field
            if field == "msgid":
                if line:
                    raise ValueError(i)
                line = i
            elif field in ("msgstr", "msgstr[0]"):
                if not line:
                    raise ValueError(i)
                if parts.get("msgid"):
                    result.append((parts.get("msgctxt", ""), parts["msgid"], line))
                parts.clear()
                line = 0
            elif field == "msgctxt":
                if line or "msgctxt" in parts:
                    raise ValueError(i)
            elif field != "msgid_plural" and not field.startswith("msgstr["):
                raise ValueError(i)
        if not active:
            raise ValueError(i)
        if active in ("msgid", "msgctxt"):
            parts[active] = parts.get(active, "") + json.loads(word)
    if line:
        raise ValueError(line)
    return result


def _keys(files: dict[str, bytes], issues: list[str]) -> dict[str, list[Key]]:
    try:
        native = cast(_NativePo, importlib.import_module("goh_mm_native"))
        return dict(zip(files, native.po_keys(list(files.values())), strict=True))
    except (ModuleNotFoundError, ValueError):
        result = {}
        for path, data in files.items():
            try:
                result[path] = reference_keys(data)
            except ValueError:
                issues.append(path)
        return result


def _source(
    index: VfsIndexService, source: str, issues: list[str]
) -> list[tuple[str, str, str, int]]:
    summary = index.source_summary(source)
    if summary is None:
        return []
    entries = [entry for entry in index.entries(source) if entry.vfs_path.endswith(".po")]
    rows = []
    for batch in _batches(entries):
        data = StaticAuditService._batch_read_entries(
            root_path=summary.root_path, entries=batch, max_bytes_per_file=5 * 1024 * 1024
        )
        issues.extend(entry.vfs_path for entry in batch if entry.vfs_path not in data)
        for path, keys in _keys(data, issues).items():
            rows.extend((path, *key) for key in keys)
    with index._connection() as c:
        c.execute("BEGIN IMMEDIATE")
        current = c.execute(
            "SELECT fingerprint FROM index_sources WHERE source_key=?", (source,)
        ).fetchone()
        if current is None or current[0] != summary.fingerprint:
            raise VfsIndexError("索引已变更，请重新分析翻译键。")
        c.execute("DELETE FROM po_key_entries WHERE source_key=?", (source,))
        c.executemany(
            "INSERT INTO po_key_entries VALUES(?,?,?,?,?)", ((source, *row) for row in rows)
        )
        c.commit()
    return rows


def find_msgid(index: VfsIndexService, source: str, msgid: str) -> tuple[list[str], list[str]]:
    issues: list[str] = []
    rows = _source(index, source, issues)
    return sorted({path for path, _, key, _ in rows if key == msgid}), issues


def po_conflicts(
    index: VfsIndexService, refs: tuple[ModRef, ...]
) -> tuple[tuple[PoConflict, ...], tuple[str, ...]]:
    hits: dict[tuple[str, str, str], list[PoLocation]] = defaultdict(list)
    issues: list[str] = []
    for ref in dict.fromkeys(refs):
        for path, context, key, line in _source(index, str(ref), issues):
            parts = path.split("/")
            locale = parts[1] if parts[0] == "localizations" and len(parts) > 2 else ""
            hits[locale, context, key].append(PoLocation(ref, path, line))
    return tuple(
        PoConflict(locale, context, key, tuple(locations))
        for (locale, context, key), locations in sorted(hits.items())
        if len({loc.ref for loc in locations}) > 1
    ), tuple(issues)
