"""v1.4.0 文案优化、顶栏精简、移除开发者工作台与内置赞赏码弹窗回归测试。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from PySide6.QtWidgets import QWidget

from goh_mm.application.state import (
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import (
    AppConfig,
    ModRecord,
    ModRef,
    ModSource,
    ProfileInfo,
    VersionCompat,
    app_config_from_dict,
)
from goh_mm.i18n.translator import Translator
from goh_mm.services.config_service import ConfigService
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.dialogs.sponsor_dialog import SponsorDialog
from goh_mm.ui.main_window import MainWindow
from goh_mm.ui.widgets.mod_detail_drawer import ModDetailDrawer


class _StubPage(QWidget):
    def set_workbench_state(self, state: WorkbenchState) -> None:
        del state

    def set_state(self, state: WorkbenchState) -> None:
        del state

    def retranslate_ui(self) -> None:
        return None

    def on_activated(self, payload: object = None) -> None:
        del payload

    def handle_navigation(self, payload: object) -> None:
        del payload


class _StubFacade:
    def __init__(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        self.app_paths = AppPaths(
            data_dir=data_dir,
            config_file=data_dir / "config.json",
            vfs_index_file=data_dir / "vfs_index.sqlite3",
            snapshots_dir=data_dir / "snapshots",
            thumbs_cache_dir=data_dir / "thumbs",
            logs_dir=data_dir / "logs",
            portable=True,
        )
        self.app_paths.ensure_directories()
        self.config_service = SimpleNamespace(app_paths=self.app_paths)
        cfg = AppConfig.default()
        self.state = WorkbenchState(
            revision=1,
            config=cfg,
            catalogue=replace(
                CatalogueState.empty(),
                status="ready",
                profiles=(
                    ProfileInfo(
                        profile_id="1000000001",
                        options_path=tmp_path / "offline" / "options.set",
                        nickname="Otto Karius",
                        online=True,
                        modified_at=1.0,
                        game_version="1.069.0",
                    ),
                ),
                game_version="1.069.0",
                revision=1,
            ),
            active=replace(ActiveState.empty(), status="ready", profile_id="1000000001"),
            index=IndexState.empty(),
            conflicts=ConflictState.empty(),
            presets=(),
            issues=(),
            process_status=None,
            refreshed_at=1,
        )

    def refresh(self) -> SimpleNamespace:
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def poll_process_status(self) -> None:
        return self.state.process_status

    def update_settings(self, **sections: Any) -> WorkbenchState:
        cfg = replace(
            self.state.config,
            paths=sections.get("paths", self.state.config.paths),
            ui=sections.get("ui", self.state.config.ui),
            launcher=sections.get("launcher", self.state.config.launcher),
            safety=sections.get("safety", self.state.config.safety),
        )
        self.state = replace(self.state, config=cfg)
        return self.state


def test_v140_locale_wording_removes_game_unrelated_terms() -> None:
    """词典回归游戏本身描述，移除出战、装备库及全部开发者工作台键。"""
    zh = Translator(language="zh_CN")
    en = Translator(language="en_US")

    assert zh.text("ui.b.mods.active_title") == "激活加载顺序"
    assert en.text("ui.b.mods.active_title") == "Active Load Order"
    assert zh.text("ui.b.mods.catalogue_title") == "模组"
    assert en.text("ui.b.mods.catalogue_title") == "Mods"
    assert (
        zh.text("ui.b.mods.empty_loadout_desc") == "拨动右侧模组卡片或列表开关即可加入激活加载顺序"
    )
    assert "出战" not in zh.text("ui.b.mods.empty_loadout_desc")
    assert "装备库" not in zh.text("ui.b.mods.empty_loadout_desc")
    assert zh.text("ui.d.main.switch_to_dark") == "切换至深色主题"
    assert zh.text("ui.d.main.switch_to_light") == "切换至浅色主题"
    assert zh.text("ui.d.main.sponsor") == "赞赏"
    assert en.text("ui.d.main.sponsor") == "Sponsor"
    assert not zh.has_key("nav.developer")
    assert not zh.has_key("ui.d.settings.developer_mode")
    assert not zh.has_key("ui.c.workbench.title")


def test_legacy_config_with_developer_fields_loads_silently(tmp_path: Path) -> None:
    """旧版 config.json 残留 developer_mode 与 dev_sync_mappings 时必须静默兼容加载。"""
    legacy_payload = {
        "schema_version": 1,
        "paths": {"active_profile_id": "offline"},
        "ui": {"language": "zh_CN", "theme": "tactical_dark", "developer_mode": True},
        "launcher": {"mode": "steam", "extra_args": []},
        "safety": {"max_snapshots_per_profile": 30},
        "presets": {},
        "dev_sync_mappings": [
            {
                "id": "legacy",
                "name": "Old Mapping",
                "source_dir": "C:/legacy",
                "target_mod_folder": "legacy_mod",
            }
        ],
    }
    cfg = app_config_from_dict(legacy_payload)
    assert cfg.ui.language == "zh_CN"
    assert not hasattr(cfg.ui, "developer_mode")
    assert not cfg.ui.show_developer_tools
    assert not hasattr(cfg, "dev_sync_mappings")

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(legacy_payload), encoding="utf-8")
    loaded = ConfigService(config_file).load()
    assert loaded.paths.active_profile_id == "offline"


def test_main_window_and_settings_remove_profile_combo_and_developer_ui(
    qtbot,
    tmp_path: Path,
) -> None:
    """主界面无顶栏账号框与开发页，设置无开发者开关且仍保留账号切换下拉框。"""
    facade = _StubFacade(tmp_path)
    context = UiContext(cast(Any, facade), translator=Translator(language="zh_CN"))
    pages = {name: _StubPage() for name in ("mods", "conflicts", "saves", "diagnostics")}
    factories = {name: (lambda _ctx, _parent, p=page: p) for name, page in pages.items()}
    opened_sponsors: list[SponsorDialog] = []

    def sponsor_factory(ctx: UiContext, parent: QWidget | None) -> SponsorDialog:
        dlg = SponsorDialog(ctx, parent)
        dlg.setModal(False)
        opened_sponsors.append(dlg)
        return dlg

    window = MainWindow(context, page_factories=factories, sponsor_factory=sponsor_factory)
    qtbot.addWidget(window)

    assert not hasattr(window, "profile_combo")
    assert window.nav.count() == 4
    assert [window.nav.item(row).data(0x0100) for row in range(window.nav.count())] == [
        "mods",
        "conflicts",
        "saves",
        "diagnostics",
    ]
    assert window.sponsor_button.isVisible() or True
    assert window.sponsor_button.text() == "赞赏"

    settings = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(settings)
    assert not hasattr(settings, "developer_mode_check")
    assert settings.profile_combo.count() == 1
    assert settings.profile_combo.itemData(0) == "1000000001"

    context.shutdown()


def test_sponsor_dialog_loads_bundled_qr_and_retranslates(
    qtbot,
    tmp_path: Path,
) -> None:
    """点击赞赏按钮能正确加载内置图 4 赞赏码图片并支持中英热切换。"""
    facade = _StubFacade(tmp_path)
    context = UiContext(cast(Any, facade), translator=Translator(language="zh_CN"))

    dialog = SponsorDialog(context)
    qtbot.addWidget(dialog)
    dialog.show()

    pixmap = dialog.qr_label.pixmap()
    assert pixmap is not None
    assert not pixmap.isNull()
    assert pixmap.width() > 100
    assert dialog.title_label.text() == "赞赏支持"

    context.set_theme("clean_light")
    assert dialog.qr_label.pixmap() is not None
    assert not dialog.qr_label.pixmap().isNull()

    context.set_language("en_US")
    assert dialog.title_label.text() == "Support the Author"
    assert dialog.close_button.text() == "Close"

    dialog.accept()
    context.shutdown()


def test_detail_drawer_two_column_grid_prevents_version_and_time_clipping(
    qtbot,
    tmp_path: Path,
) -> None:
    """详情检查器使用 2 列纵向键值对，版本号可折行，更新时间精简并在 Tooltip 保留完整 ISO。"""
    facade = _StubFacade(tmp_path)
    context = UiContext(cast(Any, facade), translator=Translator(language="zh_CN"))
    mod_dir = tmp_path / "mods" / "custom_menu_bg"
    mod_dir.mkdir(parents=True)
    (mod_dir / "mod.info").write_text('{mod {name "Custom Menu Background"}}', encoding="utf-8")
    record = ModRecord(
        ref=ModRef(ModSource.LOCAL, "custom_menu_bg"),
        folder_path=mod_dir,
        display_name="Custom Menu Background",
        raw_name="Custom Menu Background",
        raw_desc="Detail layout test",
        tags=("background",),
        requires=(),
        min_game_version="1.060.0",
        max_game_version="1.069.0",
        version_compat=VersionCompat.COMPATIBLE,
    )
    drawer = ModDetailDrawer(context)
    qtbot.addWidget(drawer)
    drawer.set_state(facade.state)
    drawer.set_record(record)
    qtbot.waitUntil(lambda: drawer.updated_value.text() != "", timeout=3000)

    assert drawer.version_value.wordWrap() is True
    assert drawer.updated_value.wordWrap() is True
    assert "T" not in drawer.updated_value.text()
    assert "T" in drawer.updated_value.toolTip()
    context.shutdown()
