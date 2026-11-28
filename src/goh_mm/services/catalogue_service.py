"""本地与 Workshop 模组扫描、版本判定和高级搜索。"""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Mapping
from pathlib import Path

from goh_mm.core.constants import LOCAL_MOD_DIRECTORY_ALLOWED_ASCII
from goh_mm.core.exceptions import GemParseError
from goh_mm.core.gem_markup import strip_gem_markup
from goh_mm.core.gem_parser import (
    GemBlock,
    GemValue,
    direct_children,
    parse_gem_text,
)
from goh_mm.core.models import (
    CatalogueDiagnostic,
    CatalogueSnapshot,
    ConflictSeverity,
    ModInfo,
    ModRecord,
    ModRef,
    ModSource,
    VersionCompat,
    WorkshopMeta,
)

_SEMVER_PATTERN = re.compile(r"^\d+(?:\.\d+){0,3}$")
_PREVIEW_NAMES = ("preview.jpg", "preview.png", "logo.jpg", "logo.png")
_PREVIEW_SUFFIXES = frozenset({".jpg", ".png"})


def parse_version_tuple(value: str) -> tuple[int, ...] | None:
    """把 `1.069.0` 等版本解析为整数元组。"""
    text = value.strip()
    if not _SEMVER_PATTERN.fullmatch(text):
        return None
    return tuple(int(part) for part in text.split("."))


def compare_versions(left: str, right: str) -> int:
    """比较两个版本；非法版本抛出 `ValueError`。"""
    left_parts = parse_version_tuple(left)
    right_parts = parse_version_tuple(right)
    if left_parts is None or right_parts is None:
        raise ValueError(f"无法比较版本：{left!r} 与 {right!r}")
    width = max(len(left_parts), len(right_parts))
    normalized_left = left_parts + (0,) * (width - len(left_parts))
    normalized_right = right_parts + (0,) * (width - len(right_parts))
    return (normalized_left > normalized_right) - (normalized_left < normalized_right)


def check_version_compatibility(
    current_version: str | None,
    min_version: str | None,
    max_version: str | None,
) -> VersionCompat:
    """按 GEM 的 `any`、最小版本和最大版本规则判定兼容性。"""
    minimum = (min_version or "").strip()
    maximum = (max_version or "").strip()
    if minimum.casefold() == "any" or maximum.casefold() == "any":
        return VersionCompat.ANY
    if not minimum and not maximum:
        return VersionCompat.ANY
    if current_version is None:
        return VersionCompat.UNKNOWN
    current_parts = parse_version_tuple(current_version)
    if current_parts is None:
        return VersionCompat.UNKNOWN
    min_parts = parse_version_tuple(minimum) if minimum else None
    max_parts = parse_version_tuple(maximum) if maximum else None
    if (minimum and min_parts is None) or (maximum and max_parts is None):
        return VersionCompat.UNKNOWN

    width = max(
        len(current_parts),
        len(min_parts or ()),
        len(max_parts or ()),
    )
    current_normalized = current_parts + (0,) * (width - len(current_parts))
    if min_parts is not None:
        minimum_normalized = min_parts + (0,) * (width - len(min_parts))
        if current_normalized < minimum_normalized:
            return VersionCompat.FUTURE
    if max_parts is not None:
        maximum_normalized = max_parts + (0,) * (width - len(max_parts))
        if current_normalized > maximum_normalized:
            return VersionCompat.OUTDATED
    return VersionCompat.COMPATIBLE


def validate_local_mod_directory_name(name: str) -> tuple[bool, str | None]:
    """按 GEM2 实测规则检查本地 Mod 目录名。"""
    if not name:
        return False, "目录名不能为空。"
    invalid = sorted(
        {character for character in name if character not in LOCAL_MOD_DIRECTORY_ALLOWED_ASCII}
    )
    if invalid:
        rendered = "、".join(repr(character) for character in invalid)
        return False, f"目录名包含 GEM2 禁用字符或非 ASCII 字符：{rendered}"
    if name in {".", ".."}:
        return False, "目录名不能是相对路径保留项。"
    return True, None


def suggest_valid_mod_folder_name(name: str) -> str:
    """生成保留可读性的 ASCII 下划线目录名建议。"""
    suggestion_parts: list[str] = []
    for character in name:
        if character in LOCAL_MOD_DIRECTORY_ALLOWED_ASCII and character != ".":
            suggestion_parts.append(character)
        else:
            if not suggestion_parts or suggestion_parts[-1] != "_":
                suggestion_parts.append("_")
    suggestion = "".join(suggestion_parts).strip("_")
    if not suggestion:
        suggestion = "mod"
    if suggestion[0].isdigit():
        suggestion = f"mod_{suggestion}"
    return suggestion.casefold()


def _decode_mod_info(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise GemParseError(1, 1, "mod.info 既不是 UTF-8 也不是 GB18030。") from exc


def _field_values(block: GemBlock, key: str) -> tuple[str, ...]:
    return tuple(value.value for child in direct_children(block, key) for value in child.values)


def parse_mod_info(data: bytes) -> ModInfo:
    """解析 `mod.info`，兼容 BOM 与 GB18030 回退。"""
    document = parse_gem_text(_decode_mod_info(data))
    fields_block = document.root
    if document.root.key.casefold() == "mod":
        fields_block = document.root

    names = _field_values(fields_block, "name")
    if not names or not names[0].strip():
        raise GemParseError(
            document.root.key_token.line,
            document.root.key_token.column,
            "mod.info 缺少非空 name 字段。",
            byte_offset=document.root.start_byte,
        )
    descriptions = _field_values(fields_block, "desc")
    tags_raw = _field_values(fields_block, "tags")
    tags = tuple(
        dict.fromkeys(tag.strip() for value in tags_raw for tag in value.split(",") if tag.strip())
    )
    requires = tuple(
        dict.fromkeys(
            stripped
            for value in _field_values(fields_block, "require")
            if (stripped := value.strip())
        )
    )
    minimum_values = _field_values(fields_block, "minGameVersion")
    maximum_values = _field_values(fields_block, "maxGameVersion")
    file_id_values = _field_values(fields_block, "fileId")
    reserved_children = tuple(
        child
        for child in fields_block.children
        if child.key.casefold()
        not in {
            "name",
            "desc",
            "tags",
            "require",
            "mingameversion",
            "maxgameversion",
            "fileid",
        }
    )
    reserved = tuple(
        (
            child.key,
            tuple(value.value for value in child.values),
        )
        for child in reserved_children
    )
    return ModInfo(
        name=names[0],
        desc=descriptions[0] if descriptions else "",
        tags=tags,
        requires=requires,
        min_game_version=minimum_values[0] if minimum_values else None,
        max_game_version=maximum_values[0] if maximum_values else None,
        file_id=file_id_values[0] if file_id_values else None,
        reserved_fields=reserved,
        reserved_blocks=reserved_children,
    )


def find_preview_image(folder: Path) -> Path | None:
    """先查固定预览名，再按大小写无关文件名顺序选择根目录 JPG/PNG。"""
    for name in _PREVIEW_NAMES:
        candidate = folder / name
        if candidate.is_file():
            return candidate
    candidates = sorted(
        (
            path
            for path in folder.iterdir()
            if path.is_file() and path.suffix.casefold() in _PREVIEW_SUFFIXES
        ),
        key=lambda path: (path.name.casefold(), path.name),
    )
    return candidates[0] if candidates else None


class CatalogueService:
    """只读扫描模组库，并隔离单个损坏模组。"""

    def __init__(self, *, current_game_version: str | None = None) -> None:
        self.current_game_version = current_game_version

    def scan(
        self,
        *,
        local_mods_path: Path | None,
        workshop_path: Path | None,
        workshop_metadata: Mapping[str, WorkshopMeta] | None = None,
    ) -> CatalogueSnapshot:
        """扫描两个来源；单个 ACF/Mod 损坏只产生独立告警。"""
        records: list[ModRecord] = []
        diagnostics: list[CatalogueDiagnostic] = []
        if local_mods_path is not None and local_mods_path.is_dir():
            for folder in sorted(
                (item for item in local_mods_path.iterdir() if item.is_dir()),
                key=lambda item: item.name.casefold(),
            ):
                record, record_diagnostics = self._scan_local(folder)
                diagnostics.extend(record_diagnostics)
                if record is not None:
                    records.append(record)
        if workshop_path is not None and workshop_path.is_dir():
            metadata = workshop_metadata or {}
            for folder in sorted(
                (item for item in workshop_path.iterdir() if item.is_dir()),
                key=lambda item: item.name,
            ):
                record, record_diagnostics = self._scan_workshop(folder, metadata)
                diagnostics.extend(record_diagnostics)
                if record is not None:
                    records.append(record)

        engine_id_indexes: dict[str, int] = {}
        unique_records: list[ModRecord] = []
        for record in records:
            engine_id = record.ref.options_token(0).casefold()
            if engine_id in engine_id_indexes:
                previous_index = engine_id_indexes[engine_id]
                shadowed = unique_records[previous_index]
                is_workshop_shadow = (
                    shadowed.ref.source is ModSource.LOCAL
                    and record.ref.source is ModSource.WORKSHOP
                )
                diagnostics.append(
                    CatalogueDiagnostic(
                        path=shadowed.folder_path,
                        code=(
                            "shadowed-by-workshop" if is_workshop_shadow else "duplicate-engine-id"
                        ),
                        message=(
                            f"引擎 ID {engine_id!r} 重复；已忽略 {shadowed.ref}，"
                            f"保留后者 {record.ref}。"
                        ),
                        ref=shadowed.ref,
                    )
                )
                unique_records[previous_index] = record
                continue
            engine_id_indexes[engine_id] = len(unique_records)
            unique_records.append(record)
        unique_records.sort(
            key=lambda item: (item.display_name.casefold(), str(item.ref).casefold())
        )
        return CatalogueSnapshot(
            records=tuple(unique_records),
            diagnostics=tuple(diagnostics),
            scanned_at=int(time.time()),
        )

    def _scan_local(
        self,
        folder: Path,
    ) -> tuple[ModRecord | None, list[CatalogueDiagnostic]]:
        diagnostics: list[CatalogueDiagnostic] = []
        ref = ModRef(ModSource.LOCAL, folder.name.casefold())
        valid, issue = validate_local_mod_directory_name(folder.name)
        if not valid:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=folder,
                    code="invalid-local-folder-name",
                    message=f"目录名不合法，GEM2 将忽略：{issue}",
                    ref=ref,
                )
            )
        info_path = folder / "mod.info"
        try:
            info = parse_mod_info(info_path.read_bytes())
        except FileNotFoundError:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=folder,
                    code="missing-mod-info",
                    message="本地模组缺少 mod.info，已跳过。",
                    ref=ref,
                )
            )
            return None, diagnostics
        except (OSError, GemParseError, ValueError) as exc:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=info_path,
                    code="invalid-mod-info",
                    message=f"mod.info 损坏，已隔离该模组：{exc}",
                    ref=ref,
                )
            )
            return None, diagnostics
        return (
            self._build_record(ref, folder, info, version=None),
            diagnostics,
        )

    def _scan_workshop(
        self,
        folder: Path,
        metadata: Mapping[str, WorkshopMeta],
    ) -> tuple[ModRecord | None, list[CatalogueDiagnostic]]:
        diagnostics: list[CatalogueDiagnostic] = []
        ref = ModRef(ModSource.WORKSHOP, folder.name)
        valid, issue = validate_local_mod_directory_name(folder.name)
        if not valid:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=folder,
                    code="invalid-workshop-folder-name",
                    message=f"Workshop 目录名异常：{issue}",
                    ref=ref,
                )
            )
        info_path = folder / "mod.info"
        try:
            info = parse_mod_info(info_path.read_bytes())
        except FileNotFoundError:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=folder,
                    code="missing-mod-info",
                    message="Workshop 模组缺少 mod.info，已跳过。",
                    ref=ref,
                )
            )
            return None, diagnostics
        except (OSError, GemParseError, ValueError) as exc:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=info_path,
                    code="invalid-mod-info",
                    message=f"mod.info 损坏，已隔离该模组：{exc}",
                    ref=ref,
                )
            )
            return None, diagnostics
        return (
            self._build_record(ref, folder, info, version=metadata.get(folder.name)),
            diagnostics,
        )

    def _build_record(
        self,
        ref: ModRef,
        folder: Path,
        info: ModInfo,
        *,
        version: WorkshopMeta | None,
    ) -> ModRecord:
        valid, issue = validate_local_mod_directory_name(folder.name)
        patch_ids = tuple(
            sorted(
                int(path.stem)
                for path in folder.glob("*.pat")
                if path.stem.isdigit() and path.is_file()
            )
        )
        preview_image = find_preview_image(folder)
        return ModRecord(
            ref=ref,
            folder_path=folder,
            display_name=strip_gem_markup(info.name).strip(),
            raw_name=info.name,
            raw_desc=info.desc,
            tags=info.tags,
            requires=info.requires,
            min_game_version=info.min_game_version,
            max_game_version=info.max_game_version,
            version_compat=check_version_compatibility(
                self.current_game_version,
                info.min_game_version,
                info.max_game_version,
            ),
            preview_image=preview_image,
            patch_ids=patch_ids,
            folder_name_valid=valid,
            folder_name_issue=issue,
            workshop_meta=version,
            file_id=info.file_id,
        )

    @staticmethod
    def search(
        records: tuple[ModRecord, ...] | list[ModRecord],
        query: str,
        *,
        conflict_severities: Mapping[ModRef, ConflictSeverity] | None = None,
    ) -> tuple[ModRecord, ...]:
        """执行自由文本与 `id:`、`tag:`、`dep:` 等组合搜索。"""
        try:
            terms = shlex.split(query, posix=True)
        except ValueError:
            terms = query.split()
        conflicts = conflict_severities or {}
        filtered: list[ModRecord] = []
        for record in records:
            haystack = " ".join(
                (
                    record.display_name,
                    record.ref.mod_id,
                    record.raw_desc,
                    " ".join(record.tags),
                    " ".join(record.requires),
                )
            ).casefold()
            if all(
                CatalogueService._matches_search_term(record, haystack, term, conflicts)
                for term in terms
            ):
                filtered.append(record)
        return tuple(
            sorted(
                filtered,
                key=lambda item: (item.display_name.casefold(), str(item.ref).casefold()),
            )
        )

    @staticmethod
    def _matches_search_term(
        record: ModRecord,
        haystack: str,
        term: str,
        conflicts: Mapping[ModRef, ConflictSeverity],
    ) -> bool:
        if ":" not in term:
            return term.casefold() in haystack
        key, value = term.split(":", maxsplit=1)
        key_folded = key.casefold()
        value_folded = value.casefold()
        if key_folded == "id":
            return value_folded in record.ref.mod_id.casefold()
        if key_folded == "tag":
            return any(value_folded in tag.casefold() for tag in record.tags)
        if key_folded == "dep":
            return any(value_folded in dependency.casefold() for dependency in record.requires)
        if key_folded == "source":
            return record.ref.source.value in value_folded.split("|")
        if key_folded == "conflict":
            severity = conflicts.get(record.ref)
            alternatives = value_folded.split("|")
            if "any" in alternatives:
                return severity is not None
            return severity is not None and severity.value in alternatives
        if key_folded == "ver":
            return record.version_compat.value in value_folded.split("|")
        if key_folded == "outdated":
            expected = value_folded in {"true", "1", "yes"}
            needs_update = bool(record.workshop_meta and record.workshop_meta.needs_update)
            return needs_update is expected
        return term.casefold() in haystack


def record_by_ref(records: tuple[ModRecord, ...], ref: ModRef) -> ModRecord | None:
    """按完整引用查找记录。"""
    return next((record for record in records if record.ref == ref), None)


def mod_info_value_count(values: tuple[GemValue, ...]) -> int:
    """辅助测试与诊断：统计字段值数量。"""
    return len(values)
