"""预设分享码编码、有限解压与双旧版格式兼容。"""

from __future__ import annotations

import base64
import binascii
import json
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Literal, cast

from goh_mm.core.constants import (
    MAX_SHARE_CODE_COMPRESSED_BYTES,
    MAX_SHARE_CODE_ENTRIES,
    MAX_SHARE_CODE_JSON_BYTES,
)
from goh_mm.core.exceptions import (
    PresetConflictError,
    PresetError,
    PresetNotFoundError,
    ShareCodeError,
)
from goh_mm.core.models import (
    ModRecord,
    ModRef,
    ModSource,
    PresetRecord,
    ShareCodeEntry,
    ShareCodeImportResult,
    ShareCodePayload,
)
from goh_mm.services.config_service import ConfigService

_STANDARD_PREFIX = "GOHMW1:"


def _compact_base64(value: str) -> str:
    return "".join(value.split())


def _decode_base64(value: str, *, urlsafe: bool) -> bytes:
    compact = _compact_base64(value)
    if len(compact) > MAX_SHARE_CODE_COMPRESSED_BYTES:
        raise ShareCodeError("分享码压缩数据超过安全大小上限。")
    padded = compact + "=" * (-len(compact) % 4)
    try:
        if urlsafe:
            return base64.b64decode(padded, altchars=b"-_", validate=True)
        return base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ShareCodeError("分享码不是有效的 Base64 数据。") from exc


def _bounded_decompress(data: bytes) -> bytes:
    decompressor = zlib.decompressobj()
    try:
        output = decompressor.decompress(data, MAX_SHARE_CODE_JSON_BYTES + 1)
    except zlib.error as exc:
        raise ShareCodeError("分享码 zlib 数据损坏。") from exc
    if len(output) > MAX_SHARE_CODE_JSON_BYTES or decompressor.unconsumed_tail:
        raise ShareCodeError("分享码解压结果超过安全大小上限。")
    try:
        output += decompressor.flush(MAX_SHARE_CODE_JSON_BYTES + 1 - len(output))
    except zlib.error as exc:
        raise ShareCodeError("分享码 zlib 尾部数据损坏。") from exc
    if len(output) > MAX_SHARE_CODE_JSON_BYTES:
        raise ShareCodeError("分享码解压结果超过安全大小上限。")
    if not decompressor.eof or decompressor.unused_data:
        raise ShareCodeError("分享码包含不完整或多余的压缩数据。")
    return output


def _decode_payload_json(data: bytes) -> Mapping[str, Any]:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ShareCodeError("分享码解压后不是有效的 UTF-8 JSON。") from exc
    if not isinstance(parsed, Mapping):
        raise ShareCodeError("分享码 JSON 根节点必须是对象。")
    return cast(Mapping[str, Any], parsed)


def _entry_from_mapping(raw: Mapping[str, Any], *, standard: bool) -> ShareCodeEntry:
    source: ModSource | None = None
    reference_text = str(raw.get("r", "")).strip()
    if reference_text:
        try:
            reference = ModRef.from_string(reference_text)
        except ValueError as exc:
            raise ShareCodeError(f"分享码中的模组来源非法：{reference_text}") from exc
        source = reference.source
        reference_id = reference.mod_id
    else:
        reference_id = str(raw.get("i", raw.get("id", ""))).strip()
    if not reference_id:
        raise ShareCodeError("分享码模组条目缺少 ID。")
    name = str(raw.get("n", raw.get("name", "")))
    if standard and source is None and reference_id.isdigit():
        source = ModSource.WORKSHOP
    return ShareCodeEntry(mod_id=reference_id, name=name, source=source)


class PresetShareService:
    """标准 GOHMW1 与两种参考项目旧格式的编解码器。"""

    def __init__(self, config_service: ConfigService | None = None) -> None:
        self.config_service = config_service

    def _require_config(self) -> ConfigService:
        if self.config_service is None:
            raise PresetError("未注入 ConfigService，无法持久化预设。")
        return self.config_service

    @staticmethod
    def _find_preset(
        presets: Sequence[PresetRecord],
        name: str,
    ) -> tuple[int, PresetRecord] | None:
        folded = name.strip().casefold()
        return next(
            (
                (index, preset)
                for index, preset in enumerate(presets)
                if preset.name.casefold() == folded
            ),
            None,
        )

    def list(self) -> tuple[PresetRecord, ...]:
        """按配置顺序列出全部预设。"""
        return self._require_config().load().presets

    def get(self, name: str) -> PresetRecord | None:
        """按大小写不敏感名称获取预设。"""
        match = self._find_preset(self.list(), name)
        return match[1] if match else None

    def save(self, preset: PresetRecord, *, overwrite: bool = False) -> PresetRecord:
        """新建预设；仅在 `overwrite=True` 时明确替换同名预设。"""
        normalized_name = preset.name.strip()
        if not normalized_name:
            raise PresetError("预设名称不能为空。")
        service = self._require_config()
        config = service.load()
        match = self._find_preset(config.presets, normalized_name)
        if match is not None and not overwrite:
            raise PresetConflictError(f"预设已存在：{normalized_name}")
        timestamp = preset.updated_at or datetime.now().astimezone().isoformat()
        saved = replace(preset, name=normalized_name, updated_at=timestamp)
        if match is None:
            presets = (*config.presets, saved)
        else:
            index, _ = match
            presets = (*config.presets[:index], saved, *config.presets[index + 1 :])
        service.save(replace(config, presets=presets))
        return saved

    def delete(self, name: str) -> PresetRecord:
        """删除并返回指定的不可变预设记录。"""
        service = self._require_config()
        config = service.load()
        match = self._find_preset(config.presets, name)
        if match is None:
            raise PresetNotFoundError(f"预设不存在：{name}")
        index, preset = match
        service.save(
            replace(
                config,
                presets=config.presets[:index] + config.presets[index + 1 :],
            )
        )
        return preset

    def rename(
        self,
        old_name: str,
        new_name: str,
        *,
        overwrite: bool = False,
    ) -> PresetRecord:
        """重命名预设；仅明确覆盖时才允许替换另一条同名记录。"""
        normalized_name = new_name.strip()
        if not normalized_name:
            raise PresetError("新预设名称不能为空。")
        service = self._require_config()
        config = service.load()
        old_match = self._find_preset(config.presets, old_name)
        if old_match is None:
            raise PresetNotFoundError(f"预设不存在：{old_name}")
        old_index, old_preset = old_match
        new_match = self._find_preset(config.presets, normalized_name)
        presets = list(config.presets)
        if new_match is not None and new_match[0] != old_index:
            if not overwrite:
                raise PresetConflictError(f"预设已存在：{normalized_name}")
            del presets[new_match[0]]
            if new_match[0] < old_index:
                old_index -= 1
        renamed = replace(
            old_preset,
            name=normalized_name,
            updated_at=datetime.now().astimezone().isoformat(),
        )
        presets[old_index] = renamed
        service.save(replace(config, presets=tuple(presets)))
        return renamed

    def decode_share_code(self, code: str) -> ShareCodePayload:
        """自动识别标准格式、旧版 `m` 或旧版 `mods` 列表。"""
        compact = "".join(code.split())
        if not compact:
            raise ShareCodeError("分享码不能为空。")
        standard = compact.startswith(_STANDARD_PREFIX)
        encoded = compact[len(_STANDARD_PREFIX) :] if standard else compact
        compressed = _decode_base64(encoded, urlsafe=standard)
        try:
            raw = _decode_payload_json(_bounded_decompress(compressed))
        except ShareCodeError:
            if standard:
                raise
            alternative = _decode_base64(encoded, urlsafe=True)
            raw = _decode_payload_json(_bounded_decompress(alternative))

        if standard:
            version = raw.get("v", 0)
            if isinstance(version, bool) or not isinstance(version, int) or version != 1:
                raise ShareCodeError("GOHMW1 分享码版本不受支持。")
            raw_mods = raw.get("mods", ())
            code_format: Literal["gohmw1", "legacy-m", "legacy-mods"] = "gohmw1"
        elif "m" in raw:
            raw_mods = raw.get("m", ())
            code_format = "legacy-m"
        elif "mods" in raw:
            raw_mods = raw.get("mods", ())
            code_format = "legacy-mods"
        else:
            raise ShareCodeError("旧版分享码缺少 m 或 mods 列表。")
        if not isinstance(raw_mods, Sequence) or isinstance(raw_mods, (str, bytes)):
            raise ShareCodeError("分享码中的模组列表必须是数组。")
        if len(raw_mods) > MAX_SHARE_CODE_ENTRIES:
            raise ShareCodeError("分享码模组数量超过安全上限。")
        entries: list[ShareCodeEntry] = []
        for raw_entry in raw_mods:
            if isinstance(raw_entry, Mapping):
                entries.append(
                    _entry_from_mapping(
                        cast(Mapping[str, Any], raw_entry),
                        standard=standard,
                    )
                )
            elif isinstance(raw_entry, str) and raw_entry.strip():
                try:
                    reference = ModRef.from_string(raw_entry.strip())
                except ValueError as exc:
                    raise ShareCodeError("分享码中的模组引用非法。") from exc
                entries.append(
                    ShareCodeEntry(
                        mod_id=reference.mod_id,
                        source=reference.source,
                    )
                )
            else:
                raise ShareCodeError("分享码包含无法识别的模组条目。")
        return ShareCodePayload(
            format=code_format,
            name=str(raw.get("name", "")),
            entries=tuple(entries),
            game_version=(
                str(raw["game_version"]) if raw.get("game_version") not in (None, "") else None
            ),
        )

    def encode_standard(
        self,
        name: str,
        mods: Sequence[ModRecord],
        *,
        game_version: str | None,
    ) -> str:
        """导出含来源与游戏版本的 GOHMW1 URL-safe Base64 分享码。"""
        entries = tuple(
            ShareCodeEntry(
                mod_id=record.ref.mod_id,
                name=record.display_name,
                source=record.ref.source,
            )
            for record in mods
        )
        return self.encode_standard_entries(
            name,
            entries,
            game_version=game_version,
        )

    def encode_standard_entries(
        self,
        name: str,
        entries: Sequence[ShareCodeEntry],
        *,
        game_version: str | None,
    ) -> str:
        """按原始 entries 顺序导出标准格式，不要求模组当前已安装。"""
        normalized_entries = self._validate_entries(entries)
        payload = {
            "v": 1,
            "game_version": game_version,
            "name": name,
            "mods": [
                {
                    **(
                        {"r": str(ModRef(entry.source, entry.mod_id))}
                        if entry.source is not None
                        else {}
                    ),
                    "i": entry.mod_id,
                    "n": entry.name,
                }
                for entry in normalized_entries
            ],
        }
        compressed = zlib.compress(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            level=9,
        )
        encoded = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
        return f"{_STANDARD_PREFIX}{encoded}"

    def encode_legacy(self, name: str, mods: Sequence[ModRecord]) -> str:
        """导出旧版 m 格式；该协议字段不包含来源。"""
        entries = tuple(
            ShareCodeEntry(
                mod_id=record.ref.mod_id,
                name=record.display_name,
                source=record.ref.source,
            )
            for record in mods
        )
        return self.encode_legacy_entries(name, entries)

    def encode_legacy_entries(
        self,
        name: str,
        entries: Sequence[ShareCodeEntry],
    ) -> str:
        """按 entries 顺序导出旧版格式；来源在协议中不可表示。"""
        normalized_entries = self._validate_entries(entries)
        payload = {
            "name": name,
            "m": [
                {
                    "i": entry.mod_id,
                    "n": entry.name,
                }
                for entry in normalized_entries
            ],
        }
        compressed = zlib.compress(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            level=9,
        )
        return base64.b64encode(compressed).decode("ascii")

    @staticmethod
    def _validate_entries(entries: Sequence[ShareCodeEntry]) -> tuple[ShareCodeEntry, ...]:
        normalized: list[ShareCodeEntry] = []
        for entry in entries:
            mod_id = entry.mod_id.strip()
            if not mod_id:
                raise ShareCodeError("分享码模组条目缺少 ID。")
            if entry.source is not None:
                ModRef(entry.source, mod_id)
            normalized.append(
                ShareCodeEntry(
                    mod_id=mod_id,
                    name=entry.name,
                    source=entry.source,
                )
            )
        return tuple(normalized)

    @staticmethod
    def resolve_payload(
        payload: ShareCodePayload,
        available: Sequence[ModRecord],
    ) -> ShareCodeImportResult:
        """在已安装模组库中匹配分享条目，并保留未找到项。"""
        resolved: list[ModRef] = []
        missing: list[ShareCodeEntry] = []
        seen: set[ModRef] = set()
        by_source_id = {
            (record.ref.source, record.ref.mod_id.casefold()): record.ref for record in available
        }
        for entry in payload.entries:
            match: ModRef | None = None
            if entry.source is not None:
                match = by_source_id.get((entry.source, entry.mod_id.casefold()))
            elif entry.mod_id.isdigit():
                match = by_source_id.get((ModSource.WORKSHOP, entry.mod_id.casefold()))
            else:
                match = by_source_id.get((ModSource.LOCAL, entry.mod_id.casefold()))
            if match is None:
                missing.append(entry)
            elif match not in seen:
                seen.add(match)
                resolved.append(match)
        return ShareCodeImportResult(
            payload=payload,
            resolved=tuple(resolved),
            missing=tuple(missing),
        )

    def import_share_code(
        self,
        code: str,
        available: Sequence[ModRecord],
    ) -> ShareCodeImportResult:
        """解码并匹配分享码。"""
        return self.resolve_payload(self.decode_share_code(code), available)
