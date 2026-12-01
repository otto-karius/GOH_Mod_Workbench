"""v1.6.0 Mod 检测强化、多顶层块 mod.info 解析与异常告警条测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GemParseError
from goh_mm.core.gem_parser import parse_gem_bytes, parse_gem_nodes_text
from goh_mm.core.models import AppConfig, ConfigPaths, WorkshopMeta
from goh_mm.i18n.translator import Translator
from goh_mm.services.catalogue_service import (
    CatalogueService,
    find_preview_image,
    parse_mod_info,
)
from goh_mm.services.config_service import ConfigService
from goh_mm.ui.context import UiContext
from goh_mm.ui.pages.mods_page import ModsPage

WEST81_MOD_INFO = """{mod
\t{name "West-81"}
\t{tags "West-81"}
\t{desc "West-81 release date 02/11 2026"}
\t{minGameVersion "1.066.0"}
\t{maxGameVersion "1.069.0"}
}
{delete "resource/entity/-vehicle/germany/"}
{delete "resource/entity/-vehicle/finland/"}
{delete "resource/entity/-vehicle/eng/"}
{delete "resource/entity/-vehicle/finland/"}
{delete "resource/entity/-vehicle/usa/"}
{delete "resource/entity/-vehicle/ussr/"}
{delete "resource/set/breed/mp/fin/"}
{delete "resource/set/breed/mp/ger/"}
{delete "resource/set/breed/mp/rus/"}
{delete "resource/set/breed/mp/usa/"}
{delete "resource/set/breed/single/"}
"""


def test_multi_root_gem_parser_keeps_options_strict() -> None:
    """多顶层块仅由 parse_gem_nodes_text 接纳，parse_gem_bytes 仍严格单根块。"""
    doc = parse_gem_nodes_text(WEST81_MOD_INFO)
    assert len(doc.blocks) == 12
    assert doc.blocks[0].key == "mod"
    with pytest.raises(GemParseError):
        parse_gem_bytes(WEST81_MOD_INFO.encode("utf-8"))


def test_parse_west81_mod_info_and_delete_paths() -> None:
    """West-81 多顶层 {delete} 可完整解析并去重，同时保留编码/image 兼容。"""
    info = parse_mod_info(WEST81_MOD_INFO.encode("utf-8"))
    assert info.name == "West-81"
    assert info.min_game_version == "1.066.0"
    assert info.max_game_version == "1.069.0"
    assert len(info.delete_paths) == 10
    assert "resource/entity/-vehicle/germany/" in info.delete_paths
    assert "resource/set/breed/single/" in info.delete_paths


def test_parse_mod_info_cp1251_and_image_traversal_guard(tmp_path: Path) -> None:
    """CP1251 俄文 mod.info 兼容解码并附带告警；{image} 严防路径穿越。"""
    raw = '{mod\n\t{name "Тест Мод"}\n\t{image "../secret.png"}\n}'.encode("cp1251")
    info = parse_mod_info(raw)
    assert info.name == "Тест Мод"
    assert info.parse_warnings

    mod_dir = tmp_path / "sample_mod"
    mod_dir.mkdir()
    (tmp_path / "secret.png").write_bytes(b"outside")
    custom_img = mod_dir / "cover.jpeg"
    custom_img.write_bytes(b"jpeg")
    assert find_preview_image(mod_dir, declared_image="../secret.png") == custom_img
    assert find_preview_image(mod_dir, declared_image="cover.jpeg") == custom_img


def test_catalogue_ignores_tools_and_flags_nested_or_orphaned(tmp_path: Path) -> None:
    """mods/tools 静默忽略；套娃目录和 ACF 外工坊残留目录给出清晰诊断。"""
    local_root = tmp_path / "mods"
    ws_root = tmp_path / "workshop"
    local_root.mkdir()
    ws_root.mkdir()

    # 1. 官方 tools 目录无 mod.info -> 静默忽略
    (local_root / "tools" / "plug-ins").mkdir(parents=True)

    # 2. 套娃目录
    nested = local_root / "my_pack" / "inner_mod"
    nested.mkdir(parents=True)
    (nested / "mod.info").write_text('{mod {name "Inner"}}', encoding="utf-8")

    # 3. 工坊残留目录（ACF 仅记录 111）
    (ws_root / "3305895491" / "resource").mkdir(parents=True)
    ws_ok = ws_root / "2897299509"
    ws_ok.mkdir()
    (ws_ok / "mod.info").write_text(WEST81_MOD_INFO, encoding="utf-8")
    (ws_ok / "logo.jpg").write_bytes(b"jpg")

    snap = CatalogueService(current_game_version="1.069.0").scan(
        local_mods_path=local_root,
        workshop_path=ws_root,
        workshop_metadata={"2897299509": WorkshopMeta(workshop_id="2897299509")},
    )
    assert [r.display_name for r in snap.records] == ["West-81"]
    assert snap.records[0].preview_image == ws_ok / "logo.jpg"
    codes = {d.code for d in snap.diagnostics}
    assert "nested-mod-folder" in codes
    assert "workshop-orphaned-folder" in codes
    assert all(d.path.name != "tools" for d in snap.diagnostics)


def test_mods_page_diag_banner_expands_and_hides(qtbot, tmp_path: Path) -> None:
    """ModsPage 异常/跳过目录警告条在有诊断时显示并可点击展开。"""
    game_root = tmp_path / "game"
    local_root = game_root / "mods"
    ws_root = tmp_path / "ws"
    docs_root = tmp_path / "docs"
    profile_dir = docs_root / "profiles" / "offline"
    for p in (local_root / "broken_mod", ws_root, profile_dir):
        p.mkdir(parents=True)
    (profile_dir / "options.set").write_text("{options\n}\n", encoding="utf-8")
    (profile_dir / "settings.set").write_text(
        '{settings\n\t{lastGameVersion "1.069.0"}\n}\n',
        encoding="utf-8",
    )
    (local_root / "broken_mod" / "mod.info").write_text("{broken", encoding="utf-8")

    app_paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    cfg_service = ConfigService(app_paths.config_file)
    cfg = AppConfig.default()
    cfg = AppConfig(
        schema_version=cfg.schema_version,
        paths=ConfigPaths(
            game_path=game_root,
            local_mods_path=local_root,
            workshop_path=ws_root,
            docs_path=docs_root,
            active_profile_id="offline",
        ),
        ui=cfg.ui,
        launcher=cfg.launcher,
        safety=cfg.safety,
        presets=cfg.presets,
        update=cfg.update,
    )
    cfg_service.save(cfg)
    facade = WorkbenchFacade(app_paths)
    facade.refresh()

    context = UiContext(facade, Translator(language="zh_CN"))
    page = ModsPage(context)
    qtbot.addWidget(page)
    page.show()

    assert page.catalogue_diag_container.isVisible() is True
    assert "(1)" in page.catalogue_diag_toggle.text()
    assert page.catalogue_diag_list.isVisible() is False

    page.catalogue_diag_toggle.click()
    assert page.catalogue_diag_list.isVisible() is True
    assert page.catalogue_diag_list.count() == 1
    context.shutdown()
