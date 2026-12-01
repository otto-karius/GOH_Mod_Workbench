"""主 Agent 独立编写的真实 GoH 第一阶段只读验收。"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

from goh_mm.core.gem_parser import (
    parse_gem_bytes,
    parse_settings_game_version,
    read_mod_tokens,
    replace_options_mods,
)
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services.catalogue_service import CatalogueService
from goh_mm.services.config_service import ConfigService


def _real_options(real_environment: dict[str, Any], profile: str) -> Path:
    return Path(real_environment["docs_root"]) / "profiles" / profile / "options.set"


def _online_profile_id(real_environment: dict[str, Any]) -> str:
    return next(item["id"] for item in real_environment["profiles"] if item["id"].isdigit())


def _raw_mod_span(data: bytes) -> tuple[int, int]:
    """仅针对真实引擎生成的独占行格式建立字节观察器，与被测 AST 实现分离。"""
    start = data.index(b"\t{mods\r\n")
    end = data.index(b"\t}\r\n", start) + len(b"\t}\r\n")
    return start, end


def test_real_profiles_match_independent_baseline(real_environment: dict[str, Any]) -> None:
    """真实 options 内容、CRLF 和在线/离线档案均应与独立观察记录一致。"""
    assert "offline" in {item["id"] for item in real_environment["profiles"]}
    assert _online_profile_id(real_environment)
    for profile in real_environment["profiles"]:
        data = _real_options(real_environment, profile["id"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == profile["options_sha256"]
        assert data.count(b"\n") == data.count(b"\r\n")
        document = parse_gem_bytes(data)
        assert document.root.key == "options"
        tokens, _duplicates = read_mod_tokens(document)
        expected = tuple(f"{token}:0" if ":" not in token else token for token in profile["tokens"])
        assert tokens == expected


@pytest.mark.parametrize("new_tokens", [("Super_Menu:0", "mod_3843004374"), ()])
def test_real_online_copy_preserves_every_other_byte(
    real_environment: dict[str, Any], tmp_path: Path, new_tokens: tuple[str, ...]
) -> None:
    """修改临时副本后逐字节核验真实画质、按键与所有非 mods 区域。"""
    original_path = _real_options(real_environment, _online_profile_id(real_environment))
    original = original_path.read_bytes()
    start, end = _raw_mod_span(original)
    expected_block = (
        b'\t{mods\r\n\t\t"super_menu:0"\r\n\t\t"mod_3843004374:0"\r\n\t}\r\n' if new_tokens else b""
    )
    copy_path = tmp_path / "options.set"
    copy_path.write_bytes(original)
    replacement = replace_options_mods(copy_path.read_bytes(), new_tokens)
    copy_path.write_bytes(replacement.data)
    assert copy_path.read_bytes() == original[:start] + expected_block + original[end:]
    assert replacement.old_start_byte == start
    assert replacement.old_end_byte == end
    assert original_path.read_bytes() == original


def test_real_offline_copy_insert_clear_roundtrip(
    real_environment: dict[str, Any], tmp_path: Path
) -> None:
    """离线档案原本无 mods 块，添加后清空必须恢复原始每一字节。"""
    original_path = _real_options(real_environment, "offline")
    original = original_path.read_bytes()
    assert b"\t{mods\r\n" not in original
    copy_path = tmp_path / "offline-options.set"
    copy_path.write_bytes(original)
    inserted = replace_options_mods(copy_path.read_bytes(), ["Super_Menu:0"])
    copy_path.write_bytes(inserted.data)
    assert b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n' in copy_path.read_bytes()
    removed = replace_options_mods(copy_path.read_bytes(), [])
    assert removed.data == original
    assert original_path.read_bytes() == original


def test_real_settings_version_matches_independent_header(
    real_environment: dict[str, Any],
) -> None:
    """实际 settings 版本与直接观察到的头部字段一致。"""
    for profile in real_environment["profiles"]:
        path = _real_options(real_environment, profile["id"]).with_name("settings.set")
        data = path.read_bytes()
        match = re.search(rb'\{lastGameVersion\s+"([0-9.]+)"\}', data)
        assert match is not None
        assert parse_settings_game_version(data) == match.group(1).decode("ascii")


def test_real_sav_status_anonymous_groups_are_parseable(
    real_environment: dict[str, Any],
) -> None:
    """真实存档包含 mapPoints 匿名块，GEM 基座须读出根及绑定 ID。"""
    assert real_environment["saves"], "本机必须有真实存档样本，不能以跳过代替通过。"
    for save in real_environment["saves"]:
        path = Path(save["path"])
        with zipfile.ZipFile(path) as archive:
            raw = archive.read("status")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
        document = parse_gem_bytes(text.encode("utf-8"))
        assert document.root.key == "saveinfo"
        mods = [child for child in document.root.children if child.key == "mods"]
        assert len(mods) == 1
        observed_block = re.search(r"\{mods\s+(.*?)\}", save["status_excerpt"], flags=re.DOTALL)
        assert observed_block is not None
        expected_tokens = tuple(re.findall(r'"([^"]+)"', observed_block.group(1)))
        assert tuple(item.value for item in mods[0].values) == expected_tokens
    assert any('"super_menu:0"' in item["status_excerpt"] for item in real_environment["saves"])


def test_real_steam_discovery_and_catalogue_match_physical_sources(
    real_environment: dict[str, Any],
) -> None:
    """注册表、库 ACF、多档案和 mod.info 扫描应符合独立读取的实际目录。"""
    discovered = SteamDiscovery().discover()
    game = Path(real_environment["game_root"])
    workshop = Path(real_environment["workshop_root"])
    assert discovered.game_root.samefile(game)
    assert discovered.workshop_path.samefile(workshop)
    assert {item.profile_id for item in discovered.profiles} == {
        item["id"] for item in real_environment["profiles"]
    }
    newest = max(discovered.profiles, key=lambda profile: profile.options_path.stat().st_mtime)
    assert discovered.active_profile_id == newest.profile_id
    assert discovered.game_version == parse_settings_game_version(
        newest.options_path.with_name("settings.set").read_bytes()
    )
    assert discovered.manifest.build_id == "26734796"
    assert discovered.game_language_directory == "ch"
    physical_paths = {
        folder.resolve()
        for root in (game / "mods", workshop)
        for folder in root.iterdir()
        if folder.is_dir() and (folder / "mod.info").is_file()
    }
    catalogue = CatalogueService(current_game_version=discovered.game_version).scan(
        local_mods_path=game / "mods",
        workshop_path=workshop,
        workshop_metadata={item.workshop_id: item for item in discovered.workshop_items},
    )
    assert {item.folder_path.resolve() for item in catalogue.records} == physical_paths
    for diagnostic in catalogue.diagnostics:
        assert diagnostic.code in {
            "missing-mod-info",
            "workshop-orphaned-folder",
            "nested-mod-folder",
        }
        assert not (diagnostic.path / "mod.info").is_file()
    for record in catalogue.records:
        if record.ref.source.value == "workshop":
            assert record.workshop_meta is not None
            assert record.workshop_meta.size_bytes > 0


def test_real_legacy_config_migrates_into_temporary_destination(tmp_path: Path) -> None:
    """真实旧配置仅作读取，迁移目标限制在临时目录并保留语言与主题语义。"""
    legacy = Path.home() / ".goh-mod-manager" / "config.json"
    assert legacy.is_file(), "本机参考管理器配置样本缺失，不能跳过兼容验收。"
    original = legacy.read_bytes()
    raw = json.loads(original)
    service = ConfigService(tmp_path / "new-config.json")
    report = service.import_legacy(legacy)
    migrated = service.load()
    assert migrated.paths.game_path is not None
    assert migrated.paths.game_path.samefile(raw["game_path"])
    assert migrated.paths.workshop_path is not None
    assert migrated.paths.workshop_path.samefile(raw["workshop_path"])
    assert migrated.paths.active_profile_id == Path(raw["profile_path"]).parent.name
    assert migrated.ui.language == "zh_CN"
    assert migrated.ui.theme == "follow_system"
    assert migrated.ui.onboarding_seen == raw["onboarding_seen"]
    assert len(migrated.presets) == len(raw["presets"])
    assert "ui.language" in report.imported_paths
    assert legacy.read_bytes() == original
