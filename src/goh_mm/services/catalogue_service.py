"""本地与 Workshop 模组扫描、版本判定和高级搜索。"""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Mapping
from pathlib import Path

from goh_mm.core.constants import (
    IGNORED_LOCAL_SYSTEM_DIRS,
    LOCAL_MOD_DIRECTORY_ALLOWED_ASCII,
)
from goh_mm.core.exceptions import GemParseError
from goh_mm.core.gem_markup import strip_gem_markup
from goh_mm.core.gem_parser import (
    GemBlock,
    GemValue,
    parse_gem_nodes_text,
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
_PREVIEW_NAMES = (
    "preview.jpg",
    "preview.jpeg",
    "preview.png",
    "logo.jpg",
    "logo.jpeg",
    "logo.png",
)
_PREVIEW_SUFFIXES = frozenset({".jpg", ".jpeg", ".png"})
_KNOWN_MOD_FIELD_KEYS = frozenset(
    {
        "name",
        "desc",
        "tags",
        "require",
        "mingameversion",
        "maxgameversion",
        "fileid",
        "image",
    }
)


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


def is_version_wildcard(value: str | None) -> bool:
    return (value or "").strip().casefold() == "any"


def check_version_compatibility(
    current_version: str | None,
    min_version: str | None,
    max_version: str | None,
) -> VersionCompat:
    """按 GEM 的 `any`、最小版本和最大版本规则判定兼容性。"""
    minimum = (min_version or "").strip()
    maximum = (max_version or "").strip()
    if is_version_wildcard(minimum) or is_version_wildcard(maximum):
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


def _decode_mod_info(data: bytes) -> tuple[str, str | None]:
    """按 UTF-8(BOM) -> GB18030 -> CP1251/CP1252 -> UTF-8(replace) 顺序宽容解码 mod.info。"""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding), None
        except UnicodeDecodeError:
            continue
    for encoding in ("cp1251", "cp1252"):
        try:
            text = data.decode(encoding)
            return text, f"mod.info 使用非 UTF-8 编码（{encoding}），已自动兼容解码。"
        except UnicodeDecodeError:
            continue
    return (
        data.decode("utf-8", errors="replace"),
        "mod.info 包含无法识别的字节序列，已使用替换字符降级解析。",
    )


def _field_values_from_blocks(blocks: tuple[GemBlock, ...], key: str) -> tuple[str, ...]:
    folded = key.casefold()
    return tuple(
        value.value for block in blocks if block.key.casefold() == folded for value in block.values
    )


def parse_mod_info(data: bytes) -> ModInfo:
    """解析 `mod.info`，支持多顶层块（如 `{delete}`）、多编码回退与 `{image}` 字段。"""
    text, decode_warning = _decode_mod_info(data)
    document = parse_gem_nodes_text(text)
    warnings: list[str] = [decode_warning] if decode_warning else []

    mod_blocks = tuple(block for block in document.blocks if block.key.casefold() == "mod")
    if mod_blocks:
        primary_block = mod_blocks[0]
        field_blocks = primary_block.children
        extra_top_blocks = tuple(block for block in document.blocks if block is not primary_block)
        anchor_token = primary_block.key_token
        anchor_byte = primary_block.start_byte
    elif document.blocks:
        field_blocks = document.blocks
        extra_top_blocks = ()
        anchor_token = document.blocks[0].key_token
        anchor_byte = document.blocks[0].start_byte
        warnings.append("mod.info 缺少外层 {mod ...} 块，已按顶层平铺字段兼容解析。")
    else:
        raise GemParseError(1, 1, "mod.info 缺少有效的 GEM 块结构。")

    names = _field_values_from_blocks(field_blocks, "name")
    if not names or not names[0].strip():
        raise GemParseError(
            anchor_token.line,
            anchor_token.column,
            "mod.info 缺少非空 name 字段。",
            byte_offset=anchor_byte,
        )
    descriptions = _field_values_from_blocks(field_blocks, "desc")
    tags_raw = _field_values_from_blocks(field_blocks, "tags")
    tags = tuple(
        dict.fromkeys(tag.strip() for value in tags_raw for tag in value.split(",") if tag.strip())
    )
    requires = tuple(
        dict.fromkeys(
            stripped
            for value in _field_values_from_blocks(field_blocks, "require")
            if (stripped := value.strip())
        )
    )
    minimum_values = _field_values_from_blocks(field_blocks, "minGameVersion")
    maximum_values = _field_values_from_blocks(field_blocks, "maxGameVersion")
    file_id_values = _field_values_from_blocks(field_blocks, "fileId")
    image_values = _field_values_from_blocks(field_blocks, "image")
    image = next((stripped for val in image_values if (stripped := val.strip())), None)

    all_delete_blocks = tuple(
        block for block in (*field_blocks, *extra_top_blocks) if block.key.casefold() == "delete"
    )
    delete_paths = tuple(
        dict.fromkeys(
            stripped
            for block in all_delete_blocks
            for value in block.values
            if (stripped := value.value.strip())
        )
    )

    reserved_children = tuple(
        child
        for child in (*field_blocks, *extra_top_blocks)
        if child.key.casefold() not in _KNOWN_MOD_FIELD_KEYS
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
        delete_paths=delete_paths,
        image=image,
        parse_warnings=tuple(warnings),
    )


def find_preview_image(folder: Path, declared_image: str | None = None) -> Path | None:
    """优先使用 mod.info 声明的 `{image}`，再回退固定预览名与根目录 JPG/JPEG/PNG。"""
    if declared_image:
        cleaned = declared_image.strip().strip('"').lstrip("/\\")
        if cleaned:
            try:
                folder_root = folder.resolve()
                declared_path = (folder_root / cleaned).resolve()
                declared_path.relative_to(folder_root)
                if declared_path.is_file() and declared_path.suffix.casefold() in _PREVIEW_SUFFIXES:
                    return declared_path
            except (OSError, ValueError):
                pass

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

    @staticmethod
    def _has_nested_mod_info(folder: Path) -> Path | None:
        try:
            for child in sorted(folder.iterdir(), key=lambda p: p.name.casefold()):
                if child.is_dir() and (child / "mod.info").is_file():
                    return child
        except OSError:
            return None
        return None

    def _scan_local(
        self,
        folder: Path,
    ) -> tuple[ModRecord | None, list[CatalogueDiagnostic]]:
        diagnostics: list[CatalogueDiagnostic] = []
        ref = ModRef(ModSource.LOCAL, folder.name.casefold())
        info_path = folder / "mod.info"
        if not info_path.is_file() and folder.name.casefold() in IGNORED_LOCAL_SYSTEM_DIRS:
            # 游戏自带官方工具目录（如 mods/tools）默认静默忽略，不视作异常模组
            return None, diagnostics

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
        try:
            info = parse_mod_info(info_path.read_bytes())
        except FileNotFoundError:
            nested = self._has_nested_mod_info(folder)
            if nested is not None:
                diagnostics.append(
                    CatalogueDiagnostic(
                        path=folder,
                        code="nested-mod-folder",
                        message=(
                            f"根目录缺少 mod.info，但在子目录 {nested.name!r} 中发现 mod.info；"
                            "疑似解压多套了一层目录，请将内层目录移至上级。"
                        ),
                        ref=ref,
                    )
                )
            else:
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

        for warning in info.parse_warnings:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=info_path,
                    code="mod-info-warning",
                    message=warning,
                    ref=ref,
                )
            )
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
            nested = self._has_nested_mod_info(folder)
            if nested is not None:
                diagnostics.append(
                    CatalogueDiagnostic(
                        path=folder,
                        code="nested-mod-folder",
                        message=(
                            f"Workshop 根目录缺少 mod.info，但在子目录 {nested.name!r} 中发现 "
                            "mod.info，模组结构异常。"
                        ),
                        ref=ref,
                    )
                )
            elif metadata and folder.name not in metadata:
                diagnostics.append(
                    CatalogueDiagnostic(
                        path=folder,
                        code="workshop-orphaned-folder",
                        message=(
                            "Steam appworkshop_400750.acf 已无此工坊订阅记录且缺少 mod.info，"
                            "疑似取消订阅后的残留目录。"
                        ),
                        ref=ref,
                    )
                )
            else:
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

        for warning in info.parse_warnings:
            diagnostics.append(
                CatalogueDiagnostic(
                    path=info_path,
                    code="mod-info-warning",
                    message=warning,
                    ref=ref,
                )
            )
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
        preview_image = find_preview_image(folder, declared_image=info.image)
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
            delete_paths=info.delete_paths,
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
