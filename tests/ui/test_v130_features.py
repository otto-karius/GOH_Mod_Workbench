"""v1.3.0 新增特性与修复的专项 UI 与集成回归测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QFileDialog, QWidget

from goh_mm.application.facade import WorkbenchFacade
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
    ConfigPaths,
    ModSource,
    ProfileInfo,
    UiSettings,
)
from goh_mm.i18n.translator import Translator
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.main_window import MainWindow
from goh_mm.ui.theme import (
    CLEAN_LIGHT_TOKENS,
    TACTICAL_DARK_TOKENS,
    customize_theme_tokens,
)


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """按 WCAG 2.1 公式计算前景色与背景色的相对对比度。"""

    def _channel(value: float) -> float:
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    def _luminance(color_hex: str) -> float:
        color = QColor(color_hex)
        return (
            0.2126 * _channel(color.redF())
            + 0.7152 * _channel(color.greenF())
            + 0.0722 * _channel(color.blueF())
        )

    l1 = _luminance(fg_hex)
    l2 = _luminance(bg_hex)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


class _StubPage(QWidget):
    """用于 MainWindow 装配测试的轻量占位页。"""

    def set_workbench_state(self, state: WorkbenchState) -> None:
        del state

    def retranslate_ui(self) -> None:
        return None

    def on_activated(self, payload: object = None) -> None:
        del payload


class _MemoryFacade:
    """支持外观配置与目录打开跟踪的内存 Facade 替身。"""

    def __init__(self, tmp_path: Path, config: AppConfig | None = None) -> None:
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
        cfg = config or AppConfig.default()
        self.config_service = SimpleNamespace(app_paths=self.app_paths)
        self.opened_directories: list[Path] = []
        self.update_calls: list[dict[str, Any]] = []
        self.state = WorkbenchState(
            revision=1,
            config=cfg,
            catalogue=replace(
                CatalogueState.empty(),
                status="ready",
                profiles=(
                    ProfileInfo(
                        profile_id="1000000001",
                        options_path=tmp_path / "docs" / "profiles" / "1000000001" / "options.set",
                        nickname="Otto Karius",
                        online=True,
                        modified_at=2.0,
                        game_version="1.069.0",
                    ),
                    ProfileInfo(
                        profile_id="offline",
                        options_path=tmp_path / "docs" / "profiles" / "offline" / "options.set",
                        nickname="offline",
                        online=False,
                        modified_at=1.0,
                        game_version="1.069.0",
                    ),
                ),
                game_root=cfg.paths.game_path,
                workshop_root=cfg.paths.workshop_path,
                docs_root=cfg.paths.docs_path,
                game_version="1.069.0",
                scanned_at=1,
                revision=1,
            ),
            active=replace(
                ActiveState.empty(),
                status="ready",
                profile_id="1000000001",
                options_path=tmp_path / "docs" / "profiles" / "1000000001" / "options.set",
                loaded_at=1,
                revision=1,
            ),
            index=IndexState.empty(),
            conflicts=ConflictState.empty(),
            presets=cfg.presets,
            issues=(),
            process_status=None,
            refreshed_at=1,
        )

    def refresh(self) -> SimpleNamespace:
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def poll_process_status(self) -> None:
        return self.state.process_status

    def update_settings(self, **sections: Any) -> WorkbenchState:
        self.update_calls.append(sections)
        cfg = self.state.config
        cfg = replace(
            cfg,
            paths=sections.get("paths", cfg.paths),
            ui=sections.get("ui", cfg.ui),
            launcher=sections.get("launcher", cfg.launcher),
            safety=sections.get("safety", cfg.safety),
        )
        self.state = replace(self.state, config=cfg)
        return self.state

    def select_profile(self, profile_id: str) -> SimpleNamespace:
        self.state = replace(
            self.state,
            active=replace(self.state.active, profile_id=profile_id),
        )
        return SimpleNamespace(applied=True, stale=False, state=self.state)

    def open_directory(self, path: Path) -> SimpleNamespace:
        self.opened_directories.append(path)
        return SimpleNamespace(opened=True, target=str(path), method="explorer", error=None)

    def open_workshop(self, _mod_id: str) -> SimpleNamespace:
        return SimpleNamespace(opened=True, target="", method="steam", error=None)


def test_narrow_window_keeps_all_nav_sponsor_and_settings_visible(
    qtbot,
    tmp_path: Path,
) -> None:
    """1180px 最小窄宽下，4 项导航、赞赏钮与齿轮设置按钮全数可见且无横向滚动丢失。"""
    base = AppConfig.default()
    cfg = replace(base, ui=replace(base.ui, language="zh_CN"))
    facade = _MemoryFacade(tmp_path, cfg)
    translator = Translator(language="zh_CN")
    context = UiContext(cast(Any, facade), translator=translator)
    pages = {name: _StubPage() for name in ("mods", "conflicts", "saves", "diagnostics")}
    factories = {name: (lambda _ctx, _parent, p=page: p) for name, page in pages.items()}
    window = MainWindow(context, page_factories=factories)
    qtbot.addWidget(window)
    window.resize(1180, 740)
    window.show()
    qtbot.wait(30)

    assert window.nav.count() == 4
    for row in range(window.nav.count()):
        item = window.nav.item(row)
        assert not item.isHidden()
        rect = window.nav.visualItemRect(item)
        assert rect.width() > 0
        assert rect.right() <= window.nav.viewport().width() + 2
    assert window.nav.horizontalScrollBar().value() == 0
    assert window.sponsor_button.isVisible()
    assert window.settings_button.isVisible()
    assert window.settings_button.isEnabled()
    assert window.settings_button.width() > 0

    context.shutdown()


def test_custom_accent_color_contrast_preview_and_cancel_rollback(
    qtbot,
    tmp_path: Path,
) -> None:
    """强调色派生满足 WCAG 对比度自适应反色，且设置页预览支持无痕取消。"""
    yellow_tokens = customize_theme_tokens(TACTICAL_DARK_TOKENS, accent_color="#facc15")
    assert yellow_tokens.accent_primary == "#FACC15"
    assert yellow_tokens.on_accent == "#141614"
    assert _contrast_ratio(yellow_tokens.on_accent, yellow_tokens.accent_primary) >= 4.5

    blue_tokens = customize_theme_tokens(CLEAN_LIGHT_TOKENS, accent_color="#1d4ed8")
    assert blue_tokens.accent_primary == "#1D4ED8"
    assert blue_tokens.on_accent == "#FFFFFF"
    assert _contrast_ratio(blue_tokens.on_accent, blue_tokens.accent_primary) >= 4.5

    facade = _MemoryFacade(tmp_path)
    context = UiContext(cast(Any, facade), translator=Translator(language="zh_CN"))
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)

    assert len(dialog.accent_preset_buttons) >= 8
    dialog.accent_preset_buttons[0][0].click()
    assert context.accent_color is not None

    dialog.reject()
    assert context.accent_color is None
    assert facade.update_calls == []
    context.shutdown()


def test_background_upload_persists_copy_preserves_view_mode_and_clears(
    qtbot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """上传背景图复制到专属目录并更新设置、不覆写 mods_view_mode，主窗可正常绘制后可清除。"""
    base = AppConfig.default()
    cfg = replace(base, ui=replace(base.ui, mods_view_mode="list"))
    facade = _MemoryFacade(tmp_path, cfg)
    context = UiContext(cast(Any, facade), translator=Translator(language="zh_CN"))

    src_png = tmp_path / "external_wallpaper.png"
    img = QImage(48, 48, QImage.Format.Format_ARGB32)
    img.fill(QColor("#284B63"))
    assert img.save(str(src_png), "PNG")

    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_kw: (str(src_png), ""))

    dialog.background_upload_button.click()
    dialog.opacity_slider.setValue(64)
    dialog.blur_slider.setValue(10)
    assert context.background_image == src_png

    dialog.save()
    qtbot.waitUntil(lambda: len(facade.update_calls) == 1, timeout=3000)
    saved_ui: UiSettings = facade.update_calls[-1]["ui"]
    assert saved_ui.mods_view_mode == "list"
    assert saved_ui.background_opacity == 64
    assert saved_ui.background_blur == 10
    assert saved_ui.background_image is not None
    assert saved_ui.background_image.parent == facade.app_paths.data_dir / "backgrounds"
    assert saved_ui.background_image.is_file()

    # MainWindow 带自定义背景渲染与重绘不应异常
    pages = {name: _StubPage() for name in ("mods", "conflicts", "saves", "diagnostics")}
    factories = {name: (lambda _ctx, _parent, p=page: p) for name, page in pages.items()}
    window = MainWindow(context, page_factories=factories)
    qtbot.addWidget(window)
    window.resize(1220, 760)
    window.show()
    window.repaint()
    qtbot.wait(20)

    # 清除背景图
    dialog2 = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog2)
    dialog2.background_clear_button.click()
    dialog2.save()
    qtbot.waitUntil(lambda: len(facade.update_calls) == 2, timeout=3000)
    cleared_ui: UiSettings = facade.update_calls[-1]["ui"]
    assert cleared_ui.background_image is None
    assert context.background_image is None
    context.shutdown()


def test_local_mods_path_sync_open_override_and_facade_scan(
    qtbot,
    tmp_path: Path,
    monkeypatch,
) -> None:
    """本地 Mods 目录默认联动游戏目录，可浏览/打开/覆写，且 Facade 按覆盖路径真实扫描模组。"""
    game_dir = tmp_path / "game"
    (game_dir / "mods").mkdir(parents=True)
    custom_mods = tmp_path / "custom_mods_pool"
    mod_folder = custom_mods / "Sample_Overhaul"
    mod_folder.mkdir(parents=True)
    (mod_folder / "mod.info").write_text('{mod {name "Sample Overhaul"}}', encoding="utf-8")
    workshop_dir = tmp_path / "workshop"
    workshop_dir.mkdir(parents=True)
    docs_dir = tmp_path / "docs"
    (docs_dir / "profiles" / "offline").mkdir(parents=True)
    (docs_dir / "profiles" / "offline" / "options.set").write_text(
        "{options\n}\n", encoding="utf-8"
    )

    # 1. UI 联动与覆盖提示检查
    base = AppConfig.default()
    cfg = replace(
        base,
        paths=ConfigPaths(game_path=game_dir, workshop_path=workshop_dir, docs_path=docs_dir),
    )
    mem_facade = _MemoryFacade(tmp_path, cfg)
    context = UiContext(cast(Any, mem_facade), translator=Translator(language="zh_CN"))
    opened_paths: list[Path] = []
    monkeypatch.setattr(context, "open_directory", lambda target: opened_paths.append(Path(target)))
    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)

    assert Path(dialog.local_mods_path_edit.text()) == game_dir / "mods"
    assert not dialog.local_mods_override_hint.isVisible()

    new_game = tmp_path / "game2"
    dialog.game_path_edit.setText(str(new_game))
    assert Path(dialog.local_mods_path_edit.text()) == new_game / "mods"

    dialog.local_mods_path_edit.setText(str(custom_mods))
    dialog.show()
    qtbot.wait(10)
    assert dialog.local_mods_override_hint.isVisible()

    dialog.open_local_mods_button.click()
    assert opened_paths == [custom_mods]
    context.shutdown()

    # 2. 真实 WorkbenchFacade 扫描自定义 local_mods_path
    data_dir = tmp_path / "real_data"
    app_paths = AppPaths(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        vfs_index_file=data_dir / "vfs_index.sqlite3",
        snapshots_dir=data_dir / "snapshots",
        thumbs_cache_dir=data_dir / "thumbs",
        logs_dir=data_dir / "logs",
        portable=True,
    )
    app_paths.ensure_directories()
    facade = WorkbenchFacade(app_paths=app_paths)
    facade.update_settings(
        paths=ConfigPaths(
            game_path=game_dir,
            local_mods_path=custom_mods,
            workshop_path=workshop_dir,
            docs_path=docs_dir,
            active_profile_id="offline",
        )
    )
    refreshed = facade.refresh()
    local_ids = {
        rec.ref.mod_id
        for rec in refreshed.state.catalogue.records
        if rec.ref.source == ModSource.LOCAL
    }
    assert "sample_overhaul" in local_ids
