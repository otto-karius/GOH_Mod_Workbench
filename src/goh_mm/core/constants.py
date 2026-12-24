"""项目全局常量。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from goh_mm.core.models import ConflictSeverity

APP_NAME: Final = "GOH Mod Workbench"
APP_DIR_NAME: Final = "GOHModWorkbench"
STEAM_APP_ID: Final = "400750"
STEAM_APP_ID_INT: Final = 400750
STEAM_WORKSHOP_URL: Final = "https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
GITHUB_REPO_OWNER: Final = "otto-karius"
GITHUB_REPO_NAME: Final = "GOH_Mod_Workbench"
GITHUB_REPO: Final = f"{GITHUB_REPO_OWNER}/{GITHUB_REPO_NAME}"
GITHUB_RELEASES_API_URL: Final = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_PAGE_URL: Final = f"https://github.com/{GITHUB_REPO}/releases"
UPDATE_REQUEST_TIMEOUT_SECONDS: Final = 10.0
IGNORED_LOCAL_SYSTEM_DIRS: Final[frozenset[str]] = frozenset({"tools"})

GAME_PROCESS_NAMES: Final[tuple[str, ...]] = (
    "call_to_arms.exe",
    "call_to_arms_ed.exe",
)

MOD_DIRECTORY_INVALID_CHARACTERS: Final = frozenset("<>+()[]{}!@#$%^&*-+=;:|'\" ")
LOCAL_MOD_DIRECTORY_ALLOWED_ASCII: Final = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_."
)

STEAM_LANGUAGE_TO_GAME_DIRECTORY: Final[dict[str, str]] = {
    "english": "default",
    "schinese": "ch",
    "tchinese": "ch",
}

VFS_ROOTS: Final[frozenset[str]] = frozenset(
    {
        "set",
        "script",
        "entity",
        "interface",
        "map",
        "sound",
        "texture",
        "properties",
        "animation",
        "shader",
        "music",
        "video",
    }
)
VANILLA_SOURCE_KEY: Final = "vanilla"
VFS_TEXT_PREVIEW_LIMIT: Final = 5 * 1024 * 1024
VFS_EXPORT_LIMIT: Final = 20 * 1024**3
VFS_TEXT_SUFFIXES: Final[frozenset[str]] = frozenset(
    {
        ".set",
        ".inc",
        ".ext",
        ".presets",
        ".pattern",
        ".lua",
        ".mi",
        ".po",
        ".pot",
        ".xml",
        ".info",
        ".txt",
    }
)
DLC_ARCHIVE_PATTERN: Final[str] = r"_dlc([0-9]+)\.pak"

DLC_BY_PACK: Final[dict[str, str]] = {
    "dlc1.pak": "1911520",
    "dlc2.pak": "2123890",
    "dlc3.pak": "2447590",
    "dlc4.pak": "2904660",
    "dlc5.pak": "3588030",
    "_dlc7.pak": "3691330",
}

_VFS_CRITICAL_PATTERNS: Final[tuple[str, ...]] = (
    r"^set/breed/presets/perks/(health|skills|specialties)\.inc$",
    r"^set/ballistics\.set$",
    r"^set/small_firearms_accuracy\.inc$",
    r"^set/entitymanager\.set$",
    r"^set/difficulty/difficulty_generic\.inc$",
    r"^set/stuff/\.presets$",
)
_VFS_HIGH_PATTERNS: Final[tuple[str, ...]] = (
    r"^set/multiplayer/units/roster_conquest\.set$",
    r"^set/multiplayer/units/conquest/",
    r"^set/dynamic_campaign/unit_research_",
    r"^script/multiplayer/modes/conquest\.lua$",
    r"^script/multiplayer/bot\.main\.lua$",
    r"^set/ability/veterancy\.set$",
)
_VFS_MEDIUM_PATTERNS: Final[tuple[str, ...]] = (
    r"^map/.*\.mi$",
    r"^interface/pages/",
    r"video_bkg\.dds$",
    r"^set/stuff/",
    r"^set/breed/",
    r"^entity/",
)
_VFS_LOW_PATTERNS: Final[tuple[str, ...]] = (
    r"\.(dds|tga|png)$",
    r"\.(wav|ogg)$",
    r"(^|/)localizations?/.*\.(po|pot)$",
)


@dataclass(frozen=True, slots=True)
class VfsSeverityRule:
    """按归一化逻辑路径匹配的 VFS 冲突分级规则。"""

    severity: ConflictSeverity
    patterns: tuple[str, ...]


VFS_OVERLAP_RATIO_THRESHOLD: Final = 0.80
VFS_OVERLAP_MIN_FILES: Final = 5
VFS_SEVERITY_RULES: Final[tuple[VfsSeverityRule, ...]] = (
    VfsSeverityRule(ConflictSeverity.CRITICAL, _VFS_CRITICAL_PATTERNS),
    VfsSeverityRule(ConflictSeverity.HIGH, _VFS_HIGH_PATTERNS),
    VfsSeverityRule(ConflictSeverity.MEDIUM, _VFS_MEDIUM_PATTERNS),
    VfsSeverityRule(ConflictSeverity.LOW, _VFS_LOW_PATTERNS),
)


@dataclass(frozen=True, slots=True)
class LogDiagnosticRule:
    """日志规则库中的可匹配诊断规则。"""

    rule_id: str
    level: Literal["critical", "warning", "noise"]
    patterns: tuple[str, ...]
    title: str
    detail: str
    suggestion: str
    match_all: bool = False
    ignore_case: bool = True
    min_occurrences: int = 1


NO_BREED_WARNING_THRESHOLD: Final = 10
SHADER_CACHE_SIZE_WARNING_BYTES: Final = 512 * 1024**2
SHADER_CACHE_AGE_WARNING_DAYS: Final = 30
LOG_DIAGNOSTIC_RULES: Final[tuple[LogDiagnosticRule, ...]] = (
    LogDiagnosticRule(
        rule_id="missing-civilian-define",
        level="critical",
        patterns=(r"define not found.*civilian",),
        title="原版 civilian 宏缺失",
        detail="全局定义文件可能被 Mod 整文件覆盖，导致原版宏丢失。",
        suggestion="检查 health.inc、skills.inc、specialties.inc 的高危覆盖。",
    ),
    LogDiagnosticRule(
        rule_id="conquest-integer-expected",
        level="critical",
        patterns=(r"Integer expected", r"inf_tier"),
        title="征服花名册参数错误",
        detail="花名册条目可能缺少 r(1) 或 rm(99) 参数。",
        suggestion="检查 inf_*.set 中的 tier 参数。",
        match_all=True,
    ),
    LogDiagnosticRule(
        rule_id="number-expected",
        level="critical",
        patterns=(r"Number expected",),
        title="数值参数格式错误",
        detail="武器预设或 Mod 参数包含非数值内容。",
        suggestion="定位对应预设并核对数值字段。",
    ),
    LogDiagnosticRule(
        rule_id="missing-reference",
        level="critical",
        patterns=(r"pattern not found", r"define not found", r"Unknown curve"),
        title="缺失定义或资源引用",
        detail="Mod 引用了不存在的 pattern、define 或 curve。",
        suggestion="提取缺失符号名并通过 VFS 反查来源。",
    ),
    LogDiagnosticRule(
        rule_id="entity-or-bitmap-error",
        level="critical",
        patterns=(
            r"Unknown bitmap",
            r"Unknown texture",
            r"Can't load texture",
            r"Unknown mesh",
            r"Can't put armor",
            r"register:entity",
            r"Link failed",
        ),
        title="实体、兵牌或资源链接错误",
        detail="兵牌路径、贴图/模型格式、护甲定义或地图实体 OID 可能不合法。",
        suggestion="核对 TGA 兵牌、贴图/模型路径、护甲定义与实体注册。",
    ),
    LogDiagnosticRule(
        rule_id="dynamic-campaign-crash",
        level="critical",
        patterns=(r"gui:dialog:ku\(load_dynamic_campaign\)", r"EXCEPTION_ACCESS_VIOLATION"),
        title="征服读档访问冲突线索",
        detail="崩溃位置与动态征服读档相关，需结合存档 Mod 绑定继续排查。",
        suggestion="核对存档绑定的 Mod ID 和当前加载顺序。",
        match_all=True,
    ),
    LogDiagnosticRule(
        rule_id="army-selection-crash",
        level="critical",
        patterns=(r"gui:dialog:ku\(btn_army_prev\)", r"EXCEPTION_ACCESS_VIOLATION"),
        title="阵营选择访问冲突线索",
        detail="可能涉及非法第六阵营或越界阵营索引。",
        suggestion="检查自定义 army 槽位，合法范围仅为 0–4。",
        match_all=True,
    ),
    LogDiagnosticRule(
        rule_id="dependency-cycle",
        level="critical",
        patterns=(r"Possible cyclic dependency",),
        title="模组依赖环候选",
        detail="日志报告可能的循环依赖；需结合当前依赖图确认闭环。",
        suggestion="运行依赖分析并移除循环前置关系。",
    ),
    LogDiagnosticRule(
        rule_id="disabled-missing-mod",
        level="critical",
        patterns=(
            r"模组.*已关闭：未安装",
            r"Mod\s+.*disabled.*not\s+installed",
            r"options/mods/unknown_warning",
        ),
        title="模组因未安装而停用候选",
        detail="日志报告某模组未安装并已关闭；需连接完整 engine token 与安装记录。",
        suggestion="核对存档/列表引用和当前安装目录中的精确 Mod 来源。",
    ),
    LogDiagnosticRule(
        rule_id="gpu-dxgi-device-error",
        level="critical",
        patterns=(
            r"DXGI_ERROR_DEVICE_REMOVED",
            r"DXGI_ERROR_DEVICE_HUNG",
            r"DXGI_ERROR_DEVICE_RESET",
            r"D3D11.*device\s+removed",
        ),
        title="显卡驱动或 DirectX 设备丢失",
        detail="日志出现 DXGI/D3D11 设备移除或挂起，通常关联显卡超频、驱动 TDR 或显存耗尽。",
        suggestion="建议降低抗锯齿/阴影、关闭第三方覆盖层、清理 shader_cache 并排查显卡驱动。",
    ),
    LogDiagnosticRule(
        rule_id="out-of-memory",
        level="critical",
        patterns=(
            r"E_OUTOFMEMORY",
            r"Out of memory",
            r"Not enough memory",
            r"std::bad_alloc",
        ),
        title="内存或显存耗尽",
        detail="引擎申请内存或显存失败，大型模组高画质并发加载时高发。",
        suggestion="降低贴图质量或关闭高占用后台程序，检查虚拟内存与显卡显存。",
    ),
    LogDiagnosticRule(
        rule_id="gem-script-syntax-error",
        level="critical",
        patterns=(
            r"Unexpected EOF",
            r"Expected ['\"]?\}",
            r"Syntax error",
            r"Unknown token",
        ),
        title="GEM 脚本语法解析错误",
        detail="模组 .set/.inc 文件存在括号不匹配、引号未闭合或非法词法标记。",
        suggestion="前往「冲突 → 静态检查」对激活模组执行脚本语法体检。",
    ),
    LogDiagnosticRule(
        rule_id="missing-file-or-include",
        level="critical",
        patterns=(
            r"File not found",
            r"Can't open file",
            r"include.*not found",
        ),
        title="缺失脚本、资源文件或 include 目标",
        detail="引擎无法找到指定路径的文件，可能因模组文件损坏、缺少前置或大小写/路径拼写错误。",
        suggestion="核对报错文件名并检查前置依赖是否齐全且排在前方。",
    ),
    LogDiagnosticRule(
        rule_id="disabled-version-mismatch",
        level="critical",
        patterns=(r"disabled_warning",),
        title="模组因版本不兼容而停用候选",
        detail="日志出现自动停用信号；需结合 Mod 声明版本与当前游戏版本。",
        suggestion="运行版本兼容检查并核对具体 min/max game version。",
    ),
    LogDiagnosticRule(
        rule_id="high-antialiasing",
        level="warning",
        patterns=(r'antialiasing\s+"8x"',),
        title="8x 抗锯齿环境风险",
        detail="小显存显卡可能在加载时遇到更高风险。",
        suggestion="可尝试降至 4x 或 2x 后复测。",
    ),
    LogDiagnosticRule(
        rule_id="no-breed-cleanup-chain",
        level="warning",
        patterns=(r"no breed found for the human",),
        title="no breed found 退场连锁候选",
        detail="连续出现该日志可能关联渲染器卡死或显存不足后的退场清理。",
        suggestion="先备份并清理 shader_cache，再复测；不要把该关键词当作单位丢失的已证明原因。",
        min_occurrences=NO_BREED_WARNING_THRESHOLD,
    ),
    LogDiagnosticRule(
        rule_id="third-party-binary",
        level="warning",
        patterns=(
            r"binaries[\\/]x64[\\/](?:dxgi|d3d9|d3d10|d3d11|d3d12|dinput8|reshade\w*|specialk\w*)\.dll\b",
        ),
        title="binaries\\x64 第三方文件风险",
        detail="游戏可执行目录中的非官方文件可能干扰启动。",
        suggestion="核对 binaries\\x64 内非原版 DLL 与配置文件。",
    ),
    LogDiagnosticRule(
        rule_id="enumerator-noise",
        level="noise",
        patterns=(r'Enumerator\s*:\s*can\'t find "enumerator" bones',),
        title="Enumerator 骨骼噪点",
        detail="原版与正常 Mod 均可能出现的常见日志噪点。",
        suggestion="默认折叠，无需优先处理。",
    ),
    LogDiagnosticRule(
        rule_id="no-doctrines-noise",
        level="noise",
        patterns=(r"No doctrines found for all",),
        title="Doctrine 常见噪点",
        detail="原版环境中可能出现的常见日志噪点。",
        suggestion="默认折叠，无需优先处理。",
    ),
    LogDiagnosticRule(
        rule_id="xml-insets-noise",
        level="noise",
        patterns=(r"XML: Error: element 'Insets'",),
        title="XML Insets 常见噪点",
        detail="原版界面文件中可能出现的常见日志噪点。",
        suggestion="默认折叠，无需优先处理。",
    ),
    LogDiagnosticRule(
        rule_id="localization-redefinition-noise",
        level="noise",
        patterns=(r"Localization key redefinition",),
        title="本地化重复定义噪点",
        detail="Mod 与原版词典重叠时常见的日志噪点。",
        suggestion="默认折叠，除非伴随后续加载失败。",
    ),
)

DEFAULT_SNAPSHOT_LIMIT: Final = 30
THUMBNAIL_DEFAULT_WIDTH: Final = 96
THUMBNAIL_DEFAULT_HEIGHT: Final = 96
THUMBNAIL_MEMORY_LIMIT: Final = 256
MAX_SHARE_CODE_COMPRESSED_BYTES: Final = 2 * 1024 * 1024
MAX_SHARE_CODE_JSON_BYTES: Final = 4 * 1024 * 1024
MAX_SHARE_CODE_ENTRIES: Final = 500
