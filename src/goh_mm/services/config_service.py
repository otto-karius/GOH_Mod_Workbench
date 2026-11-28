"""应用配置读取、原子保存与旧版配置迁移。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from goh_mm.core.exceptions import ConfigError
from goh_mm.core.fs_utils import atomic_write_json
from goh_mm.core.models import (
    AppConfig,
    ConfigPaths,
    LegacyImportReport,
    ModRef,
    ModSource,
    PresetRecord,
    UiSettings,
    app_config_from_dict,
    config_to_dict,
)

_LANGUAGE_ALIASES = {
    "zh": "zh_CN",
    "zh-cn": "zh_CN",
    "zh_cn": "zh_CN",
    "zh-hans": "zh_CN",
    "zh_hans": "zh_CN",
    "schinese": "zh_CN",
    "en": "en_US",
    "en-us": "en_US",
    "en_us": "en_US",
    "english": "en_US",
}

_THEME_ALIASES = {
    "auto": "follow_system",
    "system": "follow_system",
    "follow_system": "follow_system",
    "dark": "tactical_dark",
    "tactical_dark": "tactical_dark",
    "light": "clean_light",
    "clean_light": "clean_light",
}


def normalize_language(value: str) -> str:
    """规范化旧版语言代码。"""
    return _LANGUAGE_ALIASES.get(value.strip().casefold(), "zh_CN")


def normalize_theme(value: str) -> str:
    """映射旧版 `auto` 并保留暗色、浅色、跟随系统偏好。"""
    return _THEME_ALIASES.get(value.strip().casefold(), "tactical_dark")


def legacy_mod_ref(value: str) -> ModRef:
    """把新版引用、纯数字 Workshop ID 或本地 ID 转为 `ModRef`。"""
    text = value.strip()
    if "::" in text:
        return ModRef.from_string(text)
    if text.isdigit():
        return ModRef(ModSource.WORKSHOP, text)
    return ModRef(ModSource.LOCAL, text)


class ConfigService:
    """配置文件的唯一读写入口。"""

    def __init__(self, config_path: Path) -> None:
        self.config_path = Path(config_path)

    def load(self) -> AppConfig:
        """读取配置；文件不存在时返回默认配置。"""
        if not self.config_path.exists():
            return AppConfig.default()
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"无法读取配置 {self.config_path}：{exc}") from exc
        if not isinstance(raw, Mapping):
            raise ConfigError("配置文件根节点必须是 JSON 对象。")
        mapping = cast(Mapping[str, Any], raw)
        try:
            return app_config_from_dict(mapping)
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"配置 Schema 非法：{exc}") from exc

    def save(self, config: AppConfig) -> None:
        """原子写入规范 JSON 配置。"""
        atomic_write_json(self.config_path, config_to_dict(config))

    def import_legacy(
        self,
        legacy_path: Path,
        *,
        now: datetime | None = None,
    ) -> LegacyImportReport:
        """导入旧版字段；同名预设改名追加，绝不覆盖已有预设。"""
        path = Path(legacy_path).expanduser()
        try:
            legacy_raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError(f"无法读取旧版配置 {path}：{exc}") from exc
        if not isinstance(legacy_raw, Mapping):
            raise ConfigError("旧版配置根节点必须是 JSON 对象。")
        legacy = cast(Mapping[str, Any], legacy_raw)
        current = self.load()

        imported_paths: list[str] = []
        paths = current.paths
        game_path = self._optional_import_path(legacy.get("game_path"))
        workshop_path = self._optional_import_path(legacy.get("workshop_path"))
        profile_path = self._optional_import_path(legacy.get("profile_path"))
        docs_path: Path | None = None
        active_profile_id: str | None = None
        if profile_path is not None:
            active_profile_id = profile_path.parent.name
            candidate_docs = profile_path.parent.parent.parent
            if candidate_docs.name.casefold() == "gates of hell":
                docs_path = candidate_docs
        if game_path is not None:
            paths = replace(paths, game_path=game_path)
            imported_paths.append("game_path")
        if workshop_path is not None:
            paths = replace(paths, workshop_path=workshop_path)
            imported_paths.append("workshop_path")
        if docs_path is not None:
            paths = replace(paths, docs_path=docs_path)
            imported_paths.append("docs_path")
        if active_profile_id is not None:
            paths = replace(paths, active_profile_id=active_profile_id)
            imported_paths.append("active_profile_id")

        ui = current.ui
        if isinstance(legacy.get("language"), str):
            ui = replace(ui, language=normalize_language(cast(str, legacy["language"])))
            imported_paths.append("ui.language")
        if isinstance(legacy.get("theme"), str):
            ui = replace(ui, theme=normalize_theme(cast(str, legacy["theme"])))
            imported_paths.append("ui.theme")
        if isinstance(legacy.get("font"), str) and cast(str, legacy["font"]).strip():
            ui = replace(ui, font_family=cast(str, legacy["font"]).strip())
            imported_paths.append("ui.font_family")
        if "onboarding_seen" in legacy:
            ui = replace(ui, onboarding_seen=bool(legacy["onboarding_seen"]))
            imported_paths.append("ui.onboarding_seen")

        existing_names = {preset.name for preset in current.presets}
        existing_names_folded = {name.casefold() for name in existing_names}
        imported_presets: list[str] = []
        renamed_presets: list[tuple[str, str]] = []
        appended_presets: list[PresetRecord] = []
        legacy_presets = legacy.get("presets", {})
        if isinstance(legacy_presets, Mapping):
            for raw_name, raw_mods in cast(Mapping[Any, Any], legacy_presets).items():
                original_name = str(raw_name).strip()
                if not original_name:
                    continue
                notes = ""
                if isinstance(raw_mods, Mapping):
                    mods_mapping = cast(Mapping[str, Any], raw_mods)
                    raw_values = mods_mapping.get("mods", ())
                    notes = str(mods_mapping.get("notes", ""))
                else:
                    raw_values = raw_mods
                if not isinstance(raw_values, (list, tuple)):
                    continue
                mods = tuple(legacy_mod_ref(str(item)) for item in raw_values)
                final_name = original_name
                if final_name.casefold() in existing_names_folded:
                    suffix_number = 1
                    while True:
                        suffix = " (导入)" if suffix_number == 1 else f" (导入 {suffix_number})"
                        candidate = f"{original_name}{suffix}"
                        if candidate.casefold() not in existing_names_folded:
                            final_name = candidate
                            break
                        suffix_number += 1
                    renamed_presets.append((original_name, final_name))
                timestamp = (now or datetime.now().astimezone()).isoformat()
                appended_presets.append(
                    PresetRecord(
                        name=final_name,
                        mods=mods,
                        notes=notes,
                        updated_at=timestamp,
                    )
                )
                existing_names_folded.add(final_name.casefold())
                imported_presets.append(final_name)

        updated = replace(
            current,
            paths=paths,
            ui=ui,
            presets=current.presets + tuple(appended_presets),
        )
        self.save(updated)

        known_keys = {
            "game_path",
            "workshop_path",
            "profile_path",
            "presets",
            "language",
            "theme",
            "font",
            "onboarding_seen",
        }
        ignored = tuple(sorted(str(key) for key in legacy if str(key) not in known_keys))
        return LegacyImportReport(
            imported_paths=tuple(imported_paths),
            imported_presets=tuple(imported_presets),
            renamed_presets=tuple(renamed_presets),
            ignored_fields=ignored,
        )

    @staticmethod
    def _optional_import_path(value: Any) -> Path | None:
        if value in (None, ""):
            return None
        return Path(str(value)).expanduser()


def default_config_path(default_data_dir: Path) -> Path:
    """返回默认配置路径。"""
    return Path(default_data_dir) / "config.json"


def config_with_paths(config: AppConfig, paths: ConfigPaths) -> AppConfig:
    """替换配置路径段，便于探测结果回填。"""
    return replace(config, paths=paths)


def config_with_ui(config: AppConfig, ui: UiSettings) -> AppConfig:
    """替换配置界面段。"""
    return replace(config, ui=ui)
