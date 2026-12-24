"""不可变领域模型及 JSON 序列化工具。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from goh_mm.core.gem_parser import GemBlock


class ModSource(StrEnum):
    """模组来源。"""

    LOCAL = "local"
    WORKSHOP = "workshop"


class VersionCompat(StrEnum):
    """模组与当前游戏版本的兼容状态。"""

    COMPATIBLE = "compatible"
    ANY = "any"
    OUTDATED = "outdated"
    FUTURE = "future"
    UNKNOWN = "unknown"


class ConflictSeverity(StrEnum):
    """VFS 冲突严重度。"""

    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class DependencyIssueKind(StrEnum):
    """依赖检查问题类型。"""

    MISSING = "missing"
    INVERTED = "inverted"
    CYCLE = "cycle"


@dataclass(frozen=True, slots=True)
class ModRef:
    """可稳定序列化的模组引用。"""

    source: ModSource
    mod_id: str

    def __post_init__(self) -> None:
        normalized_id = self.mod_id.strip()
        if not normalized_id:
            raise ValueError("模组 ID 不能为空。")
        if "::" in normalized_id:
            raise ValueError("模组 ID 不能包含来源分隔符 '::'。")
        object.__setattr__(self, "mod_id", normalized_id)

    @classmethod
    def from_string(cls, value: str) -> ModRef:
        """解析 `source::mod_id` 引用；裸数字按 Workshop 处理。"""
        text = value.strip()
        if "::" in text:
            source_text, mod_id = text.split("::", maxsplit=1)
            try:
                source = ModSource(source_text.casefold())
            except ValueError as exc:
                raise ValueError(f"未知模组来源：{source_text}") from exc
            return cls(source, mod_id)
        if text.isdigit():
            return cls(ModSource.WORKSHOP, text)
        if not text:
            raise ValueError("模组引用不能为空。")
        return cls(ModSource.LOCAL, text)

    def options_token(self, patch_id: int = 0) -> str:
        """生成 `options.set` 使用的规范条目。"""
        if patch_id < 0:
            raise ValueError("补丁 ID 不能为负数。")
        if self.source is ModSource.WORKSHOP:
            return f"mod_{self.mod_id}:0"
        return f"{self.mod_id.casefold()}:{patch_id}"

    def __str__(self) -> str:
        return f"{self.source.value}::{self.mod_id}"

    def to_dict(self) -> dict[str, str]:
        return {"source": self.source.value, "mod_id": self.mod_id}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ModRef:
        return cls(ModSource(str(data["source"])), str(data["mod_id"]))


@dataclass(frozen=True, slots=True)
class WorkshopChange:
    workshop_id: str
    baseline: str
    previous_manifest: str
    manifest: str
    latest_manifest: str
    previous_time: int
    time_updated: int
    changed: bool
    pending: bool


@dataclass(frozen=True, slots=True)
class WorkshopMeta:
    """Steam ACF 中的工坊离线元数据。"""

    workshop_id: str
    size_bytes: int = 0
    time_updated: int = 0
    latest_time_updated: int = 0
    manifest: str = ""
    latest_manifest: str = ""
    subscribed_by: int = 0
    update_requested: bool = False

    @property
    def needs_update(self) -> bool:
        """安装清单与最新清单不同时标记为待更新。"""
        return self.update_requested or bool(
            self.latest_manifest and self.manifest != self.latest_manifest
        )


@dataclass(frozen=True, slots=True)
class ModInfo:
    """从 `mod.info` 解析出的原始声明。"""

    name: str
    desc: str = ""
    tags: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    min_game_version: str | None = None
    max_game_version: str | None = None
    file_id: str | None = None
    reserved_fields: tuple[tuple[str, tuple[str, ...]], ...] = ()
    reserved_blocks: tuple[GemBlock, ...] = ()
    delete_paths: tuple[str, ...] = ()
    image: str | None = None
    parse_warnings: tuple[str, ...] = ()

    @property
    def reserved_ast(self) -> tuple[GemBlock, ...]:
        """保留字段的完整不可变 AST 兼容别名。"""
        return self.reserved_blocks


@dataclass(frozen=True, slots=True)
class ModRecord:
    """模组库中的一条完整记录。"""

    ref: ModRef
    folder_path: Path
    display_name: str
    raw_name: str
    raw_desc: str
    tags: tuple[str, ...]
    requires: tuple[str, ...]
    min_game_version: str | None
    max_game_version: str | None
    version_compat: VersionCompat
    preview_image: Path | None = None
    patch_ids: tuple[int, ...] = ()
    folder_name_valid: bool = True
    folder_name_issue: str | None = None
    workshop_meta: WorkshopMeta | None = None
    file_id: str | None = None
    delete_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PoLocation:
    ref: ModRef
    path: str
    line: int


@dataclass(frozen=True, slots=True)
class PoConflict:
    locale: str
    context: str
    msgid: str
    locations: tuple[PoLocation, ...]


@dataclass(frozen=True, slots=True)
class VfsConflict:
    """两个或更多模组对同一逻辑 VFS 路径的覆盖关系。"""

    vfs_path: str
    severity: ConflictSeverity
    category: str
    reason: str
    winner: ModRef
    losers: tuple[ModRef, ...]
    overrides_vanilla: bool
    vanilla_source: str | None = None


@dataclass(frozen=True, slots=True)
class VfsDeleteConflict:
    """后加载模组的 `{delete}` 指令对前置模组或原版域造成的抹除冲突。"""

    deleter: ModRef
    delete_rule: str
    normalized_prefix: str
    severity: ConflictSeverity
    affected_mod: ModRef | None
    affected_count: int
    sample_paths: tuple[str, ...]
    overrides_vanilla: bool
    reason: str


@dataclass(frozen=True, slots=True)
class VfsEntry:
    """SQLite 中一条唯一逻辑 VFS 路径记录。"""

    source_key: str
    vfs_path: str
    container_relpath: str
    member_name: str | None
    is_archive: bool
    file_size: int


@dataclass(frozen=True, slots=True)
class IndexSourceSummary:
    """已索引源的持久化统计摘要。"""

    source_key: str
    root_path: Path
    fingerprint: str
    entry_count: int
    archive_count: int
    raw_entry_count: int
    mount_order: tuple[str, ...]
    vanilla: bool
    indexed_at: int

    @property
    def unique_entry_count(self) -> int:
        """去重后的唯一 VFS 路径数量。"""
        return self.entry_count


@dataclass(frozen=True, slots=True)
class IndexResult:
    """一次 VFS 源索引操作结果。"""

    source_key: str
    root_path: Path
    fingerprint: str
    entry_count: int
    archive_count: int
    raw_entry_count: int
    mount_order: tuple[str, ...]
    vanilla: bool
    changed: bool
    removed: bool
    indexed_at: int
    elapsed_ms: float

    @property
    def unique_entry_count(self) -> int:
        """去重后的唯一 VFS 路径数量。"""
        return self.entry_count


@dataclass(frozen=True, slots=True)
class OverlapPair:
    """两个激活 Mod 的 VFS 路径重叠统计。"""

    first: ModRef
    second: ModRef
    overlap_count: int
    smaller_source_size: int
    overlap_ratio: float
    critical: bool


@dataclass(frozen=True, slots=True)
class DiffHunk:
    """两个文本序列之间的单段行级差异。"""

    tag: Literal["equal", "replace", "delete", "insert"]
    left_start: int
    left_end: int
    right_start: int
    right_end: int
    left_lines: tuple[str, ...]
    right_lines: tuple[str, ...]
    coarse: bool = False


@dataclass(frozen=True, slots=True)
class VfsDiffSide:
    """三方 Diff 中单侧文件或原版基线的只读内容。"""

    source_key: str
    ref: ModRef | None
    vfs_path: str
    present: bool
    is_binary: bool
    file_size: int | None
    container_relpath: str | None
    member_name: str | None
    text: str | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class VfsDiff:
    """冲突文件的三方内容摘要和行级 Diff。"""

    vfs_path: str
    ignore_whitespace: bool
    winner: VfsDiffSide
    loser: VfsDiffSide
    vanilla: VfsDiffSide
    winner_vs_loser: tuple[DiffHunk, ...]
    winner_vs_vanilla: tuple[DiffHunk, ...]
    loser_vs_vanilla: tuple[DiffHunk, ...]


@dataclass(frozen=True, slots=True)
class SaveModItemStatus:
    """存档中单个 Mod 标识与当前模组库的对照状态。"""

    token: str
    status: Literal["ready", "order_diff", "inactive", "missing_or_mismatch"]
    resolved_ref: ModRef | None = None
    expected_position: int | None = None
    current_position: int | None = None


@dataclass(frozen=True, slots=True)
class SaveModReport:
    """单个 `.sav` 的只读解析与 Mod 绑定结果。"""

    save_path: Path
    save_kind: Literal["campaign", "save"]
    save_name: str
    game_version: str
    timestamp: int
    army: str
    enemy_army: str
    region: str
    difficulty: str
    played_games: int
    required_tokens: tuple[str, ...]
    item_statuses: tuple[SaveModItemStatus, ...]
    overall_status: Literal["ready", "order_diff", "inactive", "missing_or_mismatch"]
    saveinfo_version: int | None = None


@dataclass(frozen=True, slots=True)
class LogFinding:
    """日志或崩溃转储中的单条诊断发现。"""

    level: Literal["critical", "warning", "noise"]
    rule_id: str
    title: str
    detail: str
    source_file: str
    line_number: int
    suspected_mods: tuple[ModRef, ...]
    suggestion: str


@dataclass(frozen=True, slots=True)
class CatalogueDiagnostic:
    """扫描单个模组时产生的隔离告警。"""

    path: Path
    code: str
    message: str
    ref: ModRef | None = None


@dataclass(frozen=True, slots=True)
class CatalogueSnapshot:
    """一次模组库扫描的不可变结果。"""

    records: tuple[ModRecord, ...]
    diagnostics: tuple[CatalogueDiagnostic, ...]
    scanned_at: int


@dataclass(frozen=True, slots=True)
class ProfileInfo:
    """GoH 用户档案。"""

    profile_id: str
    options_path: Path
    nickname: str | None
    online: bool
    modified_at: float
    game_version: str | None


@dataclass(frozen=True, slots=True)
class SteamManifestInfo:
    """GoH 的 appmanifest ACF 摘要。"""

    install_dir: Path
    build_id: str
    language: str
    game_directory_name: str


@dataclass(frozen=True, slots=True)
class SteamDiscoveryResult:
    """Steam 与 GoH 的完整探测结果。"""

    steam_root: Path
    library_root: Path
    game_root: Path
    docs_root: Path
    workshop_path: Path
    manifest: SteamManifestInfo
    profiles: tuple[ProfileInfo, ...]
    active_profile_id: str | None
    game_version: str | None
    game_language_directory: str
    workshop_items: tuple[WorkshopMeta, ...]

    @property
    def logs_dir(self) -> Path:
        """GoH 用户文档日志目录。"""
        return self.docs_root / "log"

    @property
    def game_log_path(self) -> Path:
        """最新 `game.log` 路径。"""
        return self.logs_dir / "game.log"

    @property
    def minidumps_dir(self) -> Path:
        """崩溃转储日志目录。"""
        return self.logs_dir / "minidumps"

    @property
    def shader_cache_dir(self) -> Path:
        """GoH 着色器缓存目录。"""
        return self.docs_root / "shader_cache"

    @property
    def resource_dir(self) -> Path:
        """原版资源目录。"""
        return self.game_root / "resource"

    @property
    def localizations_dir(self) -> Path:
        """原版本地化归档目录。"""
        return self.game_root / "localizations"

    @property
    def mods_dir(self) -> Path:
        """本地 Mod 安装目录。"""
        return self.game_root / "mods"

    @property
    def binaries_dir(self) -> Path:
        """游戏二进制根目录。"""
        return self.game_root / "binaries"

    @property
    def x64_binaries_dir(self) -> Path:
        """x64 游戏二进制目录。"""
        return self.binaries_dir / "x64"

    @property
    def game_executable_path(self) -> Path:
        """游戏主程序路径。"""
        return self.x64_binaries_dir / "call_to_arms.exe"

    @property
    def editor_executable_path(self) -> Path:
        """游戏编辑器路径。"""
        return self.x64_binaries_dir / "call_to_arms_ed.exe"

    @property
    def server_executable_path(self) -> Path:
        """游戏服务端程序路径。"""
        return self.x64_binaries_dir / "call_to_arms_server.exe"

    @property
    def workshop_uploader_executable_path(self) -> Path:
        """Steam Workshop 上传器路径。"""
        return self.x64_binaries_dir / "call_to_arms_workshop.exe"


@dataclass(frozen=True, slots=True)
class ProcessStatus:
    """游戏进程检测结果。"""

    running: bool
    process_name: str | None = None
    pid: int | None = None

    @property
    def blocks_writes(self) -> bool:
        return self.running


@dataclass(frozen=True, slots=True)
class PresetRecord:
    """可持久化预设。"""

    name: str
    mods: tuple[ModRef, ...]
    notes: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.updated_at:
            return
        normalized = (
            self.updated_at[:-1] + "+00:00" if self.updated_at.endswith("Z") else self.updated_at
        )
        try:
            datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError("预设 updated_at 必须为空或有效的 ISO 8601 时间字符串。") from exc


@dataclass(frozen=True, slots=True)
class ConfigPaths:
    """用户配置中的路径段。"""

    game_path: Path | None = None
    local_mods_path: Path | None = None
    workshop_path: Path | None = None
    docs_path: Path | None = None
    active_profile_id: str | None = None


@dataclass(frozen=True, slots=True)
class UiSettings:
    """用户配置中的界面段。"""

    language: str = "zh_CN"
    theme: str = "tactical_dark"
    show_thumbnails: bool = True
    mods_view_mode: Literal["grid", "list"] = "grid"
    detail_drawer_expanded: bool = True
    window_geometry: tuple[int, int, int, int] | None = None
    splitter_sizes: tuple[int, ...] = (420, 420, 220)
    onboarding_seen: bool = False
    font_family: str | None = None
    accent_color: str | None = None
    background_image: Path | None = None
    background_opacity: int = 78
    background_blur: int = 4
    show_developer_tools: bool = False


@dataclass(frozen=True, slots=True)
class LauncherSettings:
    """启动偏好。"""

    mode: Literal["steam", "exe"] = "steam"
    extra_args: tuple[str, ...] = ()
    safe_no_mods: bool = False
    safe_reset_cfg: bool = False


@dataclass(frozen=True, slots=True)
class SafetySettings:
    """安全写入偏好。"""

    max_snapshots_per_profile: int = 30
    block_write_while_running: bool = False


@dataclass(frozen=True, slots=True)
class UpdateSettings:
    """软件更新检查偏好。"""

    auto_check_on_startup: bool = False
    ignored_version: str | None = None


@dataclass(frozen=True, slots=True)
class AppConfig:
    """应用配置根模型。"""

    schema_version: int
    paths: ConfigPaths
    ui: UiSettings
    launcher: LauncherSettings
    safety: SafetySettings
    presets: tuple[PresetRecord, ...] = ()
    update: UpdateSettings = UpdateSettings()

    @classmethod
    def default(cls) -> AppConfig:
        """创建可安全落盘的全新配置。"""
        return cls(
            schema_version=1,
            paths=ConfigPaths(),
            ui=UiSettings(),
            launcher=LauncherSettings(),
            safety=SafetySettings(),
            update=UpdateSettings(),
        )


@dataclass(frozen=True, slots=True)
class LegacyImportReport:
    """旧版配置迁移摘要。"""

    imported_paths: tuple[str, ...]
    imported_presets: tuple[str, ...]
    renamed_presets: tuple[tuple[str, str], ...]
    ignored_fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OptionsSnapshot:
    """options.set 写前快照元数据。"""

    snapshot_id: str
    path: Path
    metadata_path: Path
    profile_id: str
    created_at: str
    reason: str
    mod_count: int
    sha256: str
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.notes, str):
            raise ValueError("快照备注必须是字符串。")


@dataclass(frozen=True, slots=True)
class OptionsSnapshotPreview:
    """只读校验后的快照元数据与根 mods 列表。"""

    snapshot: OptionsSnapshot
    mod_tokens: tuple[str, ...]
    duplicate_tokens: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OptionsWriteResult:
    """options.set 局部写入结果。"""

    options_path: Path
    changed: bool
    snapshot: OptionsSnapshot | None
    normalized_tokens: tuple[str, ...]
    duplicate_tokens: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OptionsRestoreResult:
    """options.set 恢复结果。"""

    options_path: Path
    restored_from: Path
    protection_snapshot: OptionsSnapshot | None


@dataclass(frozen=True, slots=True)
class DependencyIssue:
    """单个依赖问题。"""

    kind: DependencyIssueKind
    dependent: ModRef | None
    dependency: ModRef | None
    message: str
    positions: tuple[int, ...] = ()
    cycle: tuple[ModRef, ...] = ()


@dataclass(frozen=True, slots=True)
class DependencyAnalysis:
    """加载顺序依赖分析。"""

    active: tuple[ModRef, ...]
    issues: tuple[DependencyIssue, ...]
    sorted_refs: tuple[ModRef, ...] | None

    @property
    def missing(self) -> tuple[DependencyIssue, ...]:
        return tuple(i for i in self.issues if i.kind is DependencyIssueKind.MISSING)

    @property
    def inverted(self) -> tuple[DependencyIssue, ...]:
        return tuple(i for i in self.issues if i.kind is DependencyIssueKind.INVERTED)

    @property
    def cycles(self) -> tuple[DependencyIssue, ...]:
        return tuple(i for i in self.issues if i.kind is DependencyIssueKind.CYCLE)


@dataclass(frozen=True, slots=True)
class ShareCodeEntry:
    """分享码中的单条模组声明。"""

    mod_id: str
    name: str = ""
    source: ModSource | None = None


@dataclass(frozen=True, slots=True)
class ShareCodePayload:
    """标准或旧版分享码解码结果。"""

    format: Literal["gohmw1", "legacy-m", "legacy-mods"]
    name: str
    entries: tuple[ShareCodeEntry, ...]
    game_version: str | None = None


@dataclass(frozen=True, slots=True)
class ShareCodeImportResult:
    """分享码与当前模组库匹配结果。"""

    payload: ShareCodePayload
    resolved: tuple[ModRef, ...]
    missing: tuple[ShareCodeEntry, ...]


_T = TypeVar("_T")


def _serialize_value(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _serialize_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _serialize_value(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_serialize_value(item) for item in value]
    return value


def model_to_dict(model: Any) -> dict[str, Any]:
    """把不可变 dataclass 模型递归转换为 JSON 兼容字典。"""
    if not is_dataclass(model) or isinstance(model, type):
        raise TypeError("model_to_dict 仅接受 dataclass 实例。")
    return cast(dict[str, Any], _serialize_value(model))


def config_to_dict(config: AppConfig) -> dict[str, Any]:
    """把应用配置转换为规范 Schema。"""
    data = model_to_dict(config)
    data["presets"] = {
        preset["name"]: {
            "name": preset["name"],
            "mods": [str(ModRef.from_dict(item)) for item in preset["mods"]],
            "notes": preset["notes"],
            "updated_at": preset["updated_at"],
        }
        for preset in data["presets"]
    }
    return data


def _optional_string(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"配置字段 {field_name} 必须是字符串或 null。")
    return value or None


def _optional_path(value: Any, field_name: str) -> Path | None:
    path_text = _optional_string(value, field_name)
    return Path(path_text) if path_text is not None else None


def _mapping_section(
    data: Mapping[str, Any],
    key: str,
    *,
    default: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    raw = data.get(key, {} if default is None else default)
    if not isinstance(raw, Mapping):
        raise TypeError(f"配置段 {key} 必须是 JSON 对象。")
    return cast(Mapping[str, Any], raw)


def _sequence_values(value: Any, field_name: str) -> Sequence[Any]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return value
    raise TypeError(f"配置字段 {field_name} 必须是数组。")


def _boolean_value(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"配置字段 {field_name} 必须是布尔值。")
    return value


def _integer_value(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"配置字段 {field_name} 必须是整数。")
    return value


def _string_value(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"配置字段 {field_name} 必须是字符串。")
    return value


def _parse_preset(name: str, raw: Mapping[str, Any]) -> PresetRecord:
    mods_raw = _sequence_values(raw.get("mods", []), f"presets.{name}.mods")
    if not all(isinstance(item, str) for item in mods_raw):
        raise TypeError(f"配置字段 presets.{name}.mods 只能包含字符串。")
    return PresetRecord(
        name=_string_value(raw.get("name", name), f"presets.{name}.name"),
        mods=tuple(ModRef.from_string(str(item)) for item in mods_raw),
        notes=_string_value(raw.get("notes", ""), f"presets.{name}.notes"),
        updated_at=_string_value(
            raw.get("updated_at", ""),
            f"presets.{name}.updated_at",
        ),
    )


def app_config_from_dict(data: Mapping[str, Any]) -> AppConfig:
    """从 JSON 字典构造应用配置，并补齐新增字段默认值。"""
    raw_schema_version = data.get("schema_version", 1)
    if isinstance(raw_schema_version, bool) or not isinstance(raw_schema_version, int):
        raise TypeError("配置字段 schema_version 必须是整数。")
    if raw_schema_version != 1:
        raise ValueError(f"不支持的配置 Schema 版本：{raw_schema_version}")

    paths_raw = _mapping_section(data, "paths")
    ui_raw = _mapping_section(data, "ui")
    launcher_raw = _mapping_section(data, "launcher")
    safety_raw = _mapping_section(data, "safety")
    update_raw = _mapping_section(data, "update")

    geometry_raw = ui_raw.get("window_geometry")
    if geometry_raw is None:
        geometry = None
    else:
        geometry_values = _sequence_values(geometry_raw, "ui.window_geometry")
        if len(geometry_values) != 4:
            raise ValueError("配置字段 ui.window_geometry 必须包含 4 个整数。")
        geometry = tuple(_integer_value(item, "ui.window_geometry") for item in geometry_values)
    splitter_raw = ui_raw.get("splitter_sizes", (420, 420, 220))
    splitter_values = _sequence_values(splitter_raw, "ui.splitter_sizes")
    splitter_sizes = tuple(_integer_value(item, "ui.splitter_sizes") for item in splitter_values)

    presets_raw = _mapping_section(data, "presets")
    parsed_presets: list[PresetRecord] = []
    for raw_name, raw_preset in presets_raw.items():
        if not isinstance(raw_preset, Mapping):
            raise TypeError(f"预设 {raw_name} 必须是 JSON 对象。")
        parsed_presets.append(_parse_preset(str(raw_name), cast(Mapping[str, Any], raw_preset)))

    launcher_mode = _string_value(launcher_raw.get("mode", "steam"), "launcher.mode")
    if launcher_mode not in {"steam", "exe"}:
        launcher_mode = "steam"
    extra_args = _sequence_values(launcher_raw.get("extra_args", ()), "launcher.extra_args")
    active_profile_id = _optional_string(
        paths_raw.get("active_profile_id"),
        "paths.active_profile_id",
    )
    font_family = _optional_string(ui_raw.get("font_family"), "ui.font_family")
    raw_accent = _optional_string(ui_raw.get("accent_color"), "ui.accent_color")
    accent_color = (
        raw_accent.upper()
        if raw_accent is not None and re.fullmatch(r"#[0-9A-Fa-f]{6}", raw_accent.strip())
        else None
    )
    background_image = _optional_path(
        ui_raw.get("background_image"),
        "ui.background_image",
    )
    raw_opacity = _integer_value(ui_raw.get("background_opacity", 78), "ui.background_opacity")
    background_opacity = max(30, min(95, raw_opacity))
    raw_blur = _integer_value(ui_raw.get("background_blur", 4), "ui.background_blur")
    background_blur = max(0, min(24, raw_blur))
    raw_view_mode = _string_value(ui_raw.get("mods_view_mode", "grid"), "ui.mods_view_mode")
    mods_view_mode: Literal["grid", "list"] = (
        raw_view_mode if raw_view_mode in {"grid", "list"} else "grid"
    )
    max_snapshots = _integer_value(
        safety_raw.get("max_snapshots_per_profile", 30),
        "safety.max_snapshots_per_profile",
    )
    if max_snapshots < 1:
        raise ValueError("配置字段 safety.max_snapshots_per_profile 必须大于 0。")

    return AppConfig(
        schema_version=raw_schema_version,
        paths=ConfigPaths(
            game_path=_optional_path(paths_raw.get("game_path"), "paths.game_path"),
            local_mods_path=_optional_path(
                paths_raw.get("local_mods_path"),
                "paths.local_mods_path",
            ),
            workshop_path=_optional_path(
                paths_raw.get("workshop_path"),
                "paths.workshop_path",
            ),
            docs_path=_optional_path(paths_raw.get("docs_path"), "paths.docs_path"),
            active_profile_id=active_profile_id,
        ),
        ui=UiSettings(
            language=_string_value(ui_raw.get("language", "zh_CN"), "ui.language"),
            theme=_string_value(ui_raw.get("theme", "tactical_dark"), "ui.theme"),
            show_thumbnails=_boolean_value(
                ui_raw.get("show_thumbnails", True),
                "ui.show_thumbnails",
            ),
            mods_view_mode=mods_view_mode,
            detail_drawer_expanded=_boolean_value(
                ui_raw.get("detail_drawer_expanded", True),
                "ui.detail_drawer_expanded",
            ),
            window_geometry=cast(tuple[int, int, int, int] | None, geometry),
            splitter_sizes=splitter_sizes,
            show_developer_tools=_boolean_value(
                ui_raw.get("show_developer_tools", False), "ui.show_developer_tools"
            ),
            onboarding_seen=_boolean_value(
                ui_raw.get("onboarding_seen", False),
                "ui.onboarding_seen",
            ),
            font_family=font_family,
            accent_color=accent_color,
            background_image=background_image,
            background_opacity=background_opacity,
            background_blur=background_blur,
        ),
        launcher=LauncherSettings(
            mode=launcher_mode,
            extra_args=tuple(_string_value(item, "launcher.extra_args") for item in extra_args),
            safe_no_mods=_boolean_value(
                launcher_raw.get("safe_no_mods", False),
                "launcher.safe_no_mods",
            ),
            safe_reset_cfg=_boolean_value(
                launcher_raw.get("safe_reset_cfg", False),
                "launcher.safe_reset_cfg",
            ),
        ),
        safety=SafetySettings(
            max_snapshots_per_profile=max_snapshots,
            block_write_while_running=_boolean_value(
                safety_raw.get("block_write_while_running", False),
                "safety.block_write_while_running",
            ),
        ),
        presets=tuple(parsed_presets),
        update=UpdateSettings(
            auto_check_on_startup=_boolean_value(
                update_raw.get("auto_check_on_startup", False),
                "update.auto_check_on_startup",
            ),
            ignored_version=_optional_string(
                update_raw.get("ignored_version"),
                "update.ignored_version",
            ),
        ),
    )


def dataclass_to_json_dict(model: Any) -> dict[str, Any]:
    """兼容工具：对普通 dataclass 使用标准 asdict 后规范化枚举与路径。"""
    return cast(dict[str, Any], _serialize_value(asdict(model)))
