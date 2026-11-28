"""国际化、配置迁移、分享码、应用路径与 Steam 探测兼容测试。"""

from __future__ import annotations

import base64
import json
import zlib
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from goh_mm.core.app_paths import AppPaths
from goh_mm.core.constants import (
    LOG_DIAGNOSTIC_RULES,
    NO_BREED_WARNING_THRESHOLD,
    SHADER_CACHE_AGE_WARNING_DAYS,
    SHADER_CACHE_SIZE_WARNING_BYTES,
)
from goh_mm.core.exceptions import (
    ConfigError,
    PresetConflictError,
    PresetNotFoundError,
    ShareCodeError,
)
from goh_mm.core.fs_utils import iter_decoded_lines, read_text_safely
from goh_mm.core.models import (
    AppConfig,
    ConfigPaths,
    LauncherSettings,
    ModRecord,
    ModRef,
    ModSource,
    PresetRecord,
    SafetySettings,
    ShareCodeEntry,
    ShareCodePayload,
    UiSettings,
    VersionCompat,
    app_config_from_dict,
    config_to_dict,
)
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.i18n.translator import Translator, placeholders
from goh_mm.services.config_service import ConfigService
from goh_mm.services.preset_share_service import PresetShareService


def _dictionary_path(language: str) -> Path:
    return (
        Path(__file__).resolve().parents[2]
        / "src"
        / "goh_mm"
        / "i18n"
        / "locales"
        / f"{language}.json"
    )


def _share_record(source: ModSource, mod_id: str, name: str) -> ModRecord:
    ref = ModRef(source, mod_id)
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixtures") / mod_id,
        display_name=name,
        raw_name=name,
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )


def _encode_json_payload(payload: dict[str, object]) -> str:
    compressed = zlib.compress(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    )
    return base64.b64encode(compressed).decode("ascii")


def test_chinese_and_english_dictionaries_have_identical_keys_and_placeholders() -> None:
    """两种内置词典的键、命名占位符必须逐一一致。"""
    chinese = json.loads(_dictionary_path("zh_CN").read_text(encoding="utf-8"))
    english = json.loads(_dictionary_path("en_US").read_text(encoding="utf-8"))

    assert set(chinese) == set(english)
    assert len(chinese) >= 150
    for key in chinese:
        assert placeholders(chinese[key]) == placeholders(english[key]), key


def test_log_rules_include_no_breed_threshold_and_shader_cache_policy() -> None:
    """Phase 2 规则库显式包含 10 次阈值及 512 MiB/30 天环境提醒阈值。"""
    rule = next(item for item in LOG_DIAGNOSTIC_RULES if item.rule_id == "no-breed-cleanup-chain")

    assert rule.min_occurrences == NO_BREED_WARNING_THRESHOLD == 10
    assert SHADER_CACHE_SIZE_WARNING_BYTES == 512 * 1024**2
    assert SHADER_CACHE_AGE_WARNING_DAYS == 30


def test_immutable_model_serialization_roundtrip(tmp_path: Path) -> None:
    """配置模型经 JSON 兼容字典往返后保持全部领域字段。"""
    config = AppConfig(
        schema_version=1,
        paths=ConfigPaths(
            game_path=tmp_path / "game",
            workshop_path=tmp_path / "workshop",
            docs_path=tmp_path / "docs",
            active_profile_id="offline",
        ),
        ui=UiSettings(
            language="en_US",
            theme="clean_light",
            font_family="Inter",
            window_geometry=(1, 2, 800, 600),
        ),
        launcher=LauncherSettings(mode="exe", extra_args=("-safe",)),
        safety=SafetySettings(max_snapshots_per_profile=12),
        presets=(
            PresetRecord(
                name="Roundtrip",
                mods=(ModRef(ModSource.WORKSHOP, "3843004374"),),
                notes="keep",
                updated_at="2026-11-26T00:00:00+08:00",
            ),
        ),
    )

    serialized = config_to_dict(config)
    restored = app_config_from_dict(serialized)

    assert restored == config
    assert serialized["presets"]["Roundtrip"]["mods"] == ["workshop::3843004374"]


def test_translator_hot_switch_signal_and_runtime_extension() -> None:
    """语言切换发出信号，扩展词典可实时覆盖，未知键回退原键。"""
    translator = Translator()
    changes: list[tuple[str, str]] = []
    translator.language_changed.connect(lambda old, new: changes.append((old, new)))
    translator.register_dictionary("en_US", {"test.runtime": "Runtime {value}"})

    assert translator.text("messages.options_applied", count=3) == "已应用 3 个模组。"
    translator.set_language("en_US")
    assert translator.text("test.runtime", value="ok") == "Runtime ok"
    assert translator.text("missing.key") == "missing.key"
    assert changes == [("zh_CN", "en_US")]


def test_language_signal_uses_bound_method_equality_and_rejects_duplicates() -> None:
    """同一实例和函数的绑定方法可重复连接去重，并可用新属性引用断开。"""
    calls: list[tuple[str, str]] = []

    class Listener:
        def changed(self, old_language: str, new_language: str) -> None:
            calls.append((old_language, new_language))

    listener = Listener()
    signal = Translator().language_changed
    signal.connect(listener.changed)
    signal.connect(listener.changed)
    signal.emit("zh_CN", "en_US")
    assert calls == [("zh_CN", "en_US")]

    signal.disconnect(listener.changed)
    signal.emit("en_US", "zh_CN")
    assert calls == [("zh_CN", "en_US")]


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": "broken"},
        {"schema_version": 1, "paths": []},
        {"schema_version": 1, "ui": None},
        {"schema_version": 1, "launcher": "steam"},
        {"schema_version": 1, "safety": []},
        {"schema_version": 1, "presets": []},
    ],
)
def test_malformed_config_is_not_overwritten(
    tmp_path: Path,
    payload: dict[str, object],
) -> None:
    """错误 Schema 段必须转成 ConfigError，且原文件保持不变。"""
    config_path = tmp_path / "config.json"
    original = json.dumps(payload).encode()
    config_path.write_bytes(original)

    with pytest.raises(ConfigError):
        ConfigService(config_path).load()

    assert config_path.read_bytes() == original


def test_legacy_config_import_preserves_existing_presets_and_appearance(
    tmp_path: Path,
) -> None:
    """旧版导入规范化语言、保留主题/字体，并对重名预设追加导入后缀。"""
    config_path = tmp_path / "config.json"
    existing_preset = PresetRecord(
        name="征服",
        mods=(ModRef(ModSource.LOCAL, "super_menu"),),
        notes="用户现有配置",
        updated_at="2026-11-01T00:00:00+08:00",
    )
    service = ConfigService(config_path)
    service.save(replace(AppConfig.default(), presets=(existing_preset,)))

    docs_root = tmp_path / "迁移文档" / "my games" / "gates of hell"
    profile_path = docs_root / "profiles" / "1000000001" / "options.set"
    profile_path.parent.mkdir(parents=True)
    profile_path.write_bytes(b"{options}\r\n")
    legacy_path = tmp_path / "legacy-config.json"
    legacy_path.write_text(
        json.dumps(
            {
                "game_path": str(tmp_path / "game"),
                "workshop_path": str(tmp_path / "workshop"),
                "profile_path": str(profile_path),
                "language": "zh_Hans",
                "theme": "auto",
                "font": "Inter",
                "onboarding_seen": True,
                "presets": {
                    "征服": ["super_menu"],
                    "工坊套": ["3843004374", "local::goh_fps_max"],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    report = service.import_legacy(legacy_path)
    loaded = service.load()

    assert loaded.presets[0] == existing_preset
    assert tuple(preset.name for preset in loaded.presets[1:]) == ("征服 (导入)", "工坊套")
    assert loaded.ui.language == "zh_CN"
    assert loaded.ui.theme == "follow_system"
    assert loaded.ui.font_family == "Inter"
    assert loaded.ui.onboarding_seen
    assert loaded.paths.docs_path == docs_root
    assert loaded.paths.active_profile_id == "1000000001"
    assert report.renamed_presets == (("征服", "征服 (导入)"),)


def test_preset_crud_requires_explicit_overwrite_and_uses_atomic_config(
    tmp_path: Path,
) -> None:
    """预设 CRUD 以不可变 tuple 替换，且默认拒绝覆盖同名项。"""
    config = ConfigService(tmp_path / "config.json")
    config.save(AppConfig.default())
    presets = PresetShareService(config)
    original = PresetRecord(
        name="主力",
        mods=(ModRef(ModSource.LOCAL, "super_menu"),),
        notes="第一版",
        updated_at="2026-11-26T10:00:00+08:00",
    )

    created = presets.save(original)
    assert created == original
    assert presets.get("主力") == original
    with pytest.raises(PresetConflictError):
        presets.save(replace(original, notes="未明确覆盖"))

    updated = replace(
        original,
        mods=(
            ModRef(ModSource.LOCAL, "super_menu"),
            ModRef(ModSource.WORKSHOP, "3843004374"),
        ),
        notes="明确覆盖",
        updated_at="2026-11-26T11:00:00+08:00",
    )
    presets.save(updated, overwrite=True)
    assert presets.get("主力") == updated

    second = presets.save(replace(original, name="备用", notes="第二套"))
    assert tuple(item.name for item in presets.list()) == ("主力", "备用")
    with pytest.raises(PresetConflictError):
        presets.rename("备用", "主力")
    renamed = presets.rename("备用", "远征")
    assert second.name == "备用"
    assert renamed.name == "远征"
    assert presets.delete("远征").name == "远征"
    assert presets.get("远征") is None
    with pytest.raises(PresetNotFoundError):
        presets.delete("不存在")


def test_preset_updated_at_requires_iso8601_and_empty_new_value_is_filled(
    tmp_path: Path,
) -> None:
    """模型和配置读取拒绝坏时间，CRUD 为新建空时间自动赋合法 ISO 8601。"""
    with pytest.raises(ValueError, match="ISO 8601"):
        PresetRecord(
            name="坏时间",
            mods=(),
            updated_at="broken",
        )

    config_path = tmp_path / "config.json"
    original = json.dumps(
        {
            "schema_version": 1,
            "presets": {
                "坏时间": {
                    "name": "坏时间",
                    "mods": [],
                    "updated_at": "2026-13-40T25:61:00",
                }
            },
        }
    ).encode()
    config_path.write_bytes(original)
    with pytest.raises(ConfigError, match="ISO 8601"):
        ConfigService(config_path).load()
    assert config_path.read_bytes() == original

    clean_config = ConfigService(tmp_path / "clean-config.json")
    clean_config.save(AppConfig.default())
    service = PresetShareService(clean_config)
    saved = service.save(PresetRecord(name="自动时间", mods=(), updated_at=""))
    assert saved.updated_at
    assert datetime.fromisoformat(saved.updated_at)


def test_standard_and_two_legacy_share_formats_roundtrip(tmp_path: Path) -> None:
    """GOHMW1、旧版 m、旧版 mods 三种格式均按来源解析并匹配。"""
    workshop = _share_record(ModSource.WORKSHOP, "3843004374", "Workshop Mod")
    local = _share_record(ModSource.LOCAL, "super_menu", "Super Menu")
    available = (workshop, local)
    service = PresetShareService()

    standard_code = service.encode_standard(
        "标准套",
        available,
        game_version="1.069.0",
    )
    standard = service.import_share_code(standard_code, available)
    assert standard.payload.format == "gohmw1"
    assert standard.resolved == (workshop.ref, local.ref)
    assert standard.payload.game_version == "1.069.0"

    legacy_m_code = service.encode_legacy("旧版套", available)
    legacy_m = service.import_share_code(legacy_m_code, available)
    assert legacy_m.payload.format == "legacy-m"
    assert legacy_m.resolved == (workshop.ref, local.ref)

    legacy_mods_code = _encode_json_payload(
        {
            "name": "第二旧版",
            "mods": [
                {"id": "3843004374", "name": "Workshop Mod"},
                {"id": "super_menu", "name": "Super Menu"},
                {"id": "999", "name": "Missing"},
            ],
        }
    )
    legacy_mods = service.import_share_code(legacy_mods_code, available)
    assert legacy_mods.payload.format == "legacy-mods"
    assert legacy_mods.resolved == (workshop.ref, local.ref)
    assert tuple(entry.mod_id for entry in legacy_mods.missing) == ("999",)


def test_share_code_decompression_limit_rejects_zip_bomb() -> None:
    """即使压缩码字符串很小，超限解压也不得进入 JSON 解析。"""
    payload = {"name": "bomb", "m": [{"i": "1", "n": "x" * (4 * 1024 * 1024)}]}
    code = _encode_json_payload(payload)

    with pytest.raises(ShareCodeError, match="安全大小上限"):
        PresetShareService().decode_share_code(code)


def test_explicit_share_source_is_never_replaced_by_same_named_other_source() -> None:
    """GOHMW1 的显式来源必须精确匹配，显示名称不能跨越来源兜底。"""
    workshop = _share_record(ModSource.WORKSHOP, "3843004374", "Super_Menu")
    payload = ShareCodePayload(
        format="gohmw1",
        name="来源精确匹配",
        entries=(ShareCodeEntry("super_menu", "Super_Menu", ModSource.LOCAL),),
    )

    result = PresetShareService.resolve_payload(payload, (workshop,))

    assert result.resolved == ()
    assert result.missing == payload.entries


@pytest.mark.parametrize("invalid_version", [None, "broken", {}, [], True, 2])
def test_invalid_standard_share_versions_raise_domain_error(
    invalid_version: object,
) -> None:
    """标准分享码版本必须是整数 1，其他 JSON 类型不得泄漏内建异常。"""
    code = "GOHMW1:" + _encode_json_payload({"v": invalid_version, "mods": []})
    with pytest.raises(ShareCodeError):
        PresetShareService().decode_share_code(code)


def test_default_and_portable_app_paths(tmp_path: Path) -> None:
    """默认与便携模式只改变数据根目录，目录结构保持一致。"""
    appdata = tmp_path / "appdata"
    default_paths = AppPaths.discover(
        app_dir=tmp_path / "app",
        executable=tmp_path / "app" / "GOH.exe",
        environ={"APPDATA": str(appdata)},
    )
    assert default_paths.data_dir == appdata / "GOHModWorkbench"
    assert not default_paths.portable

    app_dir = tmp_path / "portable"
    app_dir.mkdir()
    (app_dir / "portable.flag").write_bytes(b"")
    portable_paths = AppPaths.discover(
        app_dir=app_dir,
        executable=app_dir / "GOH.exe",
        environ={"APPDATA": str(appdata)},
        create=True,
    )
    assert portable_paths.data_dir == app_dir / "data"
    assert portable_paths.portable
    assert portable_paths.config_file == app_dir / "data" / "config.json"
    assert portable_paths.snapshots_dir.is_dir()


def test_isolated_goh_fixture_uses_standard_layout(
    tmp_path: Path,
    isolated_goh_environment: SimpleNamespace,
) -> None:
    """隔离夹具的 Pak、存档、日志与 Workshop 层级应匹配真实环境。"""
    environment = isolated_goh_environment

    assert environment.root.is_relative_to(tmp_path)
    assert environment.game_root == (
        environment.library_root / "steamapps" / "common" / "Call to Arms - Gates of Hell"
    )
    assert environment.workshop_root == (
        environment.library_root / "steamapps" / "workshop" / "content" / "400750"
    )
    assert environment.workshop_mod.parent == environment.workshop_root
    assert environment.pak.parent == environment.game_root / "resource"
    assert environment.sav.parent == environment.profile / "campaign"
    assert environment.game_log.parent == environment.docs_root / "log"


class _FakeRegistry:
    def __init__(self, values: dict[tuple[str, str, str], str]) -> None:
        self.values = values

    def get_value(self, hive: str, subkey: str, value_name: str) -> str | None:
        return self.values.get((hive, subkey, value_name))


def test_steam_discovery_parses_migrated_docs_profiles_nickname_and_workshop(
    tmp_path: Path,
) -> None:
    """VDF/ACF 探测覆盖多 Profile、昵称、版本及工坊待更新元数据。"""
    steam_root = tmp_path / "steam"
    steamapps = steam_root / "steamapps"
    steamapps.mkdir(parents=True)
    (steamapps / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n'
        "{\n"
        '  "0"\n'
        "  {\n"
        f'    "path" "{steam_root.as_posix()}"\n'
        '    "apps"\n'
        "    {\n"
        '      "400750" "1234"\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (steamapps / "appmanifest_400750.acf").write_text(
        '"AppState"\n'
        "{\n"
        '  "installdir" "Call to Arms - Gates of Hell"\n'
        '  "buildid" "26734796"\n'
        '  "UserConfig"\n'
        "  {\n"
        '    "language" "schinese"\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (steamapps / "common" / "Call to Arms - Gates of Hell").mkdir(parents=True)
    workshop_root = steamapps / "workshop"
    workshop_root.mkdir()
    (workshop_root / "appworkshop_400750.acf").write_text(
        '"AppWorkshop"\n'
        "{\n"
        '  "WorkshopItemsInstalled"\n'
        "  {\n"
        '    "3843004374"\n'
        "    {\n"
        '      "size" "31"\n'
        '      "timeupdated" "100"\n'
        '      "manifest" "old"\n'
        "    }\n"
        "  }\n"
        '  "WorkshopItemDetails"\n'
        "  {\n"
        '    "3843004374"\n'
        "    {\n"
        '      "latest_timeupdated" "200"\n'
        '      "latest_manifest" "new"\n'
        '      "subscribedby" "1"\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    personal = tmp_path / "迁移后的文档"
    docs_root = personal / "my games" / "gates of hell"
    online = docs_root / "profiles" / "1000000001"
    offline = docs_root / "profiles" / "offline"
    online.mkdir(parents=True)
    offline.mkdir(parents=True)
    (online / "options.set").write_bytes(b"{options}\r\n")
    (offline / "options.set").write_bytes(b"{options}\r\n")
    (online / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')
    steam64 = str(76561197960265728 + 1000000001)
    config_dir = steam_root / "config"
    config_dir.mkdir()
    (config_dir / "loginusers.vdf").write_text(
        f'"users"\n{{\n  "{steam64}"\n  {{\n    "PersonaName" "Love Snow"\n  }}\n}}\n',
        encoding="utf-8",
    )
    registry = _FakeRegistry(
        {
            ("HKCU", r"Software\Valve\Steam", "SteamPath"): str(steam_root),
            (
                "HKCU",
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                "Personal",
            ): str(personal),
        }
    )

    result = SteamDiscovery(registry=registry, environ={}, home=tmp_path).discover()

    assert result.game_root.name == "Call to Arms - Gates of Hell"
    assert result.docs_root == docs_root
    assert result.manifest.build_id == "26734796"
    assert result.manifest.language == "schinese"
    assert result.game_language_directory == "ch"
    assert result.game_version == "1.069.0"
    assert {profile.profile_id for profile in result.profiles} == {"1000000001", "offline"}
    online_profile = next(item for item in result.profiles if item.profile_id == "1000000001")
    assert online_profile.nickname == "Love Snow"
    assert result.workshop_items[0].needs_update
    assert result.game_log_path == docs_root / "log" / "game.log"
    assert result.minidumps_dir == docs_root / "log" / "minidumps"
    assert result.shader_cache_dir == docs_root / "shader_cache"
    assert result.resource_dir == result.game_root / "resource"
    assert result.localizations_dir == result.game_root / "localizations"
    assert result.mods_dir == result.game_root / "mods"
    assert result.binaries_dir == result.game_root / "binaries"
    assert result.game_executable_path.name == "call_to_arms.exe"
    assert result.editor_executable_path.name == "call_to_arms_ed.exe"
    assert result.server_executable_path.name == "call_to_arms_server.exe"
    assert result.workshop_uploader_executable_path.name == "call_to_arms_workshop.exe"


def test_multi_library_prefers_explicit_manifest_with_existing_install(
    tmp_path: Path,
) -> None:
    """根库残留 ACF 时仍优先选择 VDF 明确登记且安装目录存在的库。"""
    steam_root = tmp_path / "steam"
    active_library = tmp_path / "active-library"
    for library in (steam_root, active_library):
        game_root = library / "steamapps" / "common" / "GOH"
        game_root.mkdir(parents=True)
        (library / "steamapps" / "appmanifest_400750.acf").write_text(
            '"AppState"\n{\n  "appid" "400750"\n  "installdir" "GOH"\n  "buildid" "1"\n}\n',
            encoding="utf-8",
        )
    (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n'
        "{\n"
        '  "0"\n'
        "  {\n"
        f'    "path" "{steam_root.as_posix()}"\n'
        '    "apps"\n'
        "    {\n"
        "    }\n"
        "  }\n"
        '  "ghost"\n'
        "  {\n"
        '    "apps"\n'
        "    {\n"
        '      "400750" "1"\n'
        "    }\n"
        "  }\n"
        '  "1"\n'
        "  {\n"
        f'    "path" "{active_library.as_posix()}"\n'
        '    "apps"\n'
        "    {\n"
        '      "400750" "1"\n'
        "    }\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    selected, manifest = SteamDiscovery().find_library_for_app(steam_root)

    assert selected == active_library.resolve()
    assert manifest == active_library / "steamapps" / "appmanifest_400750.acf"


def test_bad_settings_do_not_abort_profile_discovery(tmp_path: Path) -> None:
    """单个 Profile 的 settings 解析失败时保留档案并将版本留空。"""
    docs_root = tmp_path / "goh"
    profile = docs_root / "profiles" / "offline"
    profile.mkdir(parents=True)
    (profile / "options.set").write_bytes(b"{options}\r\n")
    (profile / "settings.set").write_text('{settings {lastGameVersion "1.069.0}}')

    profiles = SteamDiscovery().discover_profiles(docs_root)

    assert len(profiles) == 1
    assert profiles[0].profile_id == "offline"
    assert profiles[0].game_version is None


def test_game_log_version_fallback_reads_mixed_encoding_header(tmp_path: Path) -> None:
    """版本位于较大日志头部时仍可找到，且无需读取整份日志。"""
    game_root = tmp_path / "game"
    docs_root = tmp_path / "docs"
    log_dir = docs_root / "log"
    log_dir.mkdir(parents=True)
    prefix = (("初始化信息" + "x" * 60 + "\r\n") * 150).encode("gb18030")
    (log_dir / "game.log").write_bytes(
        prefix + b"CALL TO ARMS - GATES OF HELL - v1.069.0 - standard x64\r\n"
    )

    version = SteamDiscovery().discover_game_version(game_root, docs_root)

    assert version == "1.069.0"


def test_safe_line_decoder_handles_utf8_gb18030_and_replacement(tmp_path: Path) -> None:
    """逐行解码可在同一文件中混合 UTF-8、GB18030 与不可解码字节。"""
    path = tmp_path / "mixed.log"
    path.write_bytes("UTF-8 中文\r\n".encode() + "GB18030 中文\r\n".encode("gb18030") + b"\xff\r\n")

    lines = list(iter_decoded_lines(path))

    assert lines[0] == "UTF-8 中文\r\n"
    assert lines[1] == "GB18030 中文\r\n"
    assert lines[2] == "�\r\n"
    assert read_text_safely(path) == "".join(lines)
