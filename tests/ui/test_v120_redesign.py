"""v1.2.0 现代战地工坊重设计专属 UI 与组件回归测试。"""

from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QRect, QSize, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListView, QStyleOptionViewItem, QWidget

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ModRecord,
    ModRef,
    ModSource,
    PresetRecord,
    ProcessStatus,
    ProfileInfo,
    UiSettings,
    VersionCompat,
)
from goh_mm.i18n.translator import Translator
from goh_mm.services.options_service import analyze_dependencies
from goh_mm.ui.context import UiContext
from goh_mm.ui.main_window import MainWindow
from goh_mm.ui.pages.mods_page import ModsPage
from goh_mm.ui.theme import (
    CLEAN_LIGHT_TOKENS,
    TACTICAL_DARK_TOKENS,
    resolve_theme_tokens,
)
from goh_mm.ui.widgets.tactical_cover import clear_tactical_cover_cache, render_tactical_cover


def _make_record(mod_id: str, source: ModSource = ModSource.LOCAL) -> ModRecord:
    return ModRecord(
        ref=ModRef(source, mod_id),
        folder_path=Path("C:/fixture") / mod_id,
        display_name=mod_id.replace("_", " "),
        raw_name=mod_id,
        raw_desc="Fixture mod for v1.2.0 UI test",
        tags=("Conquest",),
        requires=(),
        min_game_version="1.069.0",
        max_game_version="1.069.0",
        version_compat=VersionCompat.COMPATIBLE,
    )


class _RedesignFacade:
    """支持视图模式、激活与主题设置持久化的轻量化内存 Facade 替身。"""

    def __init__(self, tmp_path: Path, records: tuple[ModRecord, ...]) -> None:
        self.app_paths = SimpleNamespace(thumbs_cache_dir=tmp_path / "thumbs")
        self.app_paths.thumbs_cache_dir.mkdir(parents=True, exist_ok=True)
        profiles = (
            ProfileInfo(
                profile_id="offline",
                options_path=tmp_path / "offline" / "options.set",
                nickname="Player",
                online=False,
                modified_at=1.0,
                game_version="1.069.0",
            ),
        )
        config = AppConfig.default()
        self.state = WorkbenchState(
            revision=1,
            config=config,
            catalogue=CatalogueState(
                status="ready",
                records=records,
                diagnostics=(),
                profiles=profiles,
                game_root=tmp_path / "game",
                workshop_root=tmp_path / "workshop",
                docs_root=tmp_path / "docs",
                game_version="1.069.0",
                scanned_at=1,
                revision=1,
            ),
            active=ActiveState(
                status="ready",
                profile_id="offline",
                options_path=tmp_path / "offline" / "options.set",
                saved_tokens=(),
                draft_entries=(),
                duplicate_saved_tokens=(),
                duplicate_draft_tokens=(),
                dependencies=None,
                dirty=False,
                loaded_at=1,
                revision=1,
            ),
            index=IndexState.empty(),
            conflicts=ConflictState.empty(),
            presets=(PresetRecord("Default", ()),),
            issues=(),
            process_status=ProcessStatus(running=False),
            refreshed_at=1,
        )

    def poll_process_status(self) -> ProcessStatus:
        return ProcessStatus(running=False)

    def refresh(self) -> WorkbenchState:
        return self.state

    def update_settings(
        self,
        *,
        ui: UiSettings | None = None,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        assert expected_revision in {None, self.state.revision}
        next_ui = ui if ui is not None else self.state.config.ui
        self.state = replace(
            self.state,
            revision=self.state.revision + 1,
            config=replace(self.state.config, ui=next_ui),
        )
        return self.state

    def update_window_geometry(self, geometry: tuple[int, int, int, int]) -> WorkbenchState:
        ui = replace(self.state.config.ui, window_geometry=geometry)
        return self.update_settings(ui=ui, expected_revision=self.state.revision)

    def plan_dependencies(self, refs: tuple[ModRef, ...] | None = None):
        requested = refs or self.state.active.all_draft_refs
        analysis = analyze_dependencies(requested, self.state.catalogue.records)
        return SimpleNamespace(
            requested_refs=requested,
            planned_refs=requested,
            added_refs=(),
            analysis=analysis,
        )

    def activate_with_dependencies(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        assert expected_revision in {None, self.state.revision}
        return self._set_refs((*self.state.active.all_draft_refs, ref))

    def remove_mod(
        self,
        ref: ModRef,
        *,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        assert expected_revision in {None, self.state.revision}
        return self._set_refs(
            tuple(item for item in self.state.active.all_draft_refs if item != ref)
        )

    def _set_refs(self, refs: tuple[ModRef, ...]) -> WorkbenchState:
        lookup = {record.ref: record for record in self.state.catalogue.records}
        entries = tuple(
            ActiveEntry(
                token=ref.options_token(0),
                ref=ref,
                record=lookup.get(ref),
                patch_id=0,
                missing=ref not in lookup,
            )
            for ref in refs
        )
        revision = self.state.revision + 1
        self.state = replace(
            self.state,
            revision=revision,
            active=replace(
                self.state.active,
                draft_entries=entries,
                dirty=True,
                revision=revision,
            ),
        )
        return self.state


class _HeaderWindowContext(QObject):
    """专用于验证 MainWindow 顶栏主题热切换与图标刷新的轻量上下文。"""

    state_changed = Signal(object)
    busy_changed = Signal(bool)
    notice = Signal(str)
    error = Signal(str)
    navigate = Signal(str, object)
    language_changed = Signal()
    theme_changed = Signal()
    job_progress = Signal(str, int, int)
    job_finished = Signal(str, str)

    def __init__(self, facade: _RedesignFacade, translator: Translator) -> None:
        super().__init__()
        self.facade = facade
        self.translator = translator
        self.busy = False
        self._tokens = TACTICAL_DARK_TOKENS

    @property
    def state(self) -> WorkbenchState:
        return self.facade.state

    @property
    def tokens(self):
        return self._tokens

    def tr(self, key: str, **values: Any) -> str:
        return self.translator.text(key, **values)

    def set_theme(self, theme: str) -> None:
        self._tokens = resolve_theme_tokens(theme)
        self.theme_changed.emit()

    def run_job(
        self,
        key: str,
        work: Any,
        *,
        on_success: Any = None,
        mutating: bool = False,
        **_kwargs: Any,
    ) -> bool:
        del key, mutating
        result = work(SimpleNamespace(progress=lambda *_a: None, cancelled=lambda: False))
        self.sync_state()
        if on_success is not None:
            on_success(result)
        return True

    def sync_state(self) -> WorkbenchState:
        self.state_changed.emit(self.facade.state)
        return self.facade.state

    def request_navigation(self, page: str, payload: object = None) -> None:
        self.navigate.emit(page, payload)

    def start_process_polling(self, **_kwargs: Any) -> None:
        return None


class _DummyPage(QWidget):
    def __init__(self, context: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context

    def set_state(self, _state: WorkbenchState) -> None:
        return None

    def retranslate_ui(self) -> None:
        return None

    def on_activated(self) -> None:
        return None

    def handle_navigation(self, _payload: object) -> None:
        return None


class _DummyToast(QWidget):
    def show_message(self, *_args: object, **_kwargs: object) -> None:
        return None


def _build_translator() -> Translator:
    return Translator(
        locale_dir=Path(__file__).resolve().parents[2] / "src" / "goh_mm" / "i18n" / "locales",
        language="zh_CN",
    )


def test_header_theme_toggle_switches_dark_and_light_and_persists(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """顶栏一键主题切换按钮应能双向热切暗/浅主题并持久化至 UiSettings。"""
    facade = _RedesignFacade(tmp_path, (_make_record("alpha_mod"),))
    context = _HeaderWindowContext(facade, _build_translator())
    factories = {
        key: (lambda ctx, parent: _DummyPage(ctx, parent))
        for key in ("mods", "conflicts", "saves", "diagnostics")
    }
    window = MainWindow(
        cast(UiContext, context),
        page_factories=factories,
        toast_factory=lambda parent: _DummyToast(parent),
    )
    qtbot.addWidget(window)
    window.show()
    QApplication.processEvents()

    assert context.tokens == TACTICAL_DARK_TOKENS
    assert "浅色" in window.theme_toggle_button.toolTip()

    window.theme_toggle_button.click()
    QApplication.processEvents()
    assert context.tokens == CLEAN_LIGHT_TOKENS
    assert facade.state.config.ui.theme == "clean_light"
    assert "深色" in window.theme_toggle_button.toolTip()

    window.theme_toggle_button.click()
    QApplication.processEvents()
    assert context.tokens == TACTICAL_DARK_TOKENS
    assert facade.state.config.ui.theme == "tactical_dark"


def test_mods_page_gallery_list_toggle_and_persistence(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """模组列表默认采用大封面画廊模式，双向切换列表/画廊时应持久化配置。"""
    facade = _RedesignFacade(
        tmp_path,
        (_make_record("alpha_mod"), _make_record("3843004374", ModSource.WORKSHOP)),
    )
    context = UiContext(cast(Any, facade), _build_translator())
    page = ModsPage(context)
    qtbot.addWidget(page)
    page.resize(1380, 840)
    page.show()
    try:
        QApplication.processEvents()
        assert page.catalogue_view.view_mode == "grid"
        assert page.catalogue_view.viewMode() == QListView.ViewMode.IconMode
        assert page.grid_view_button.isChecked() is True
        assert page.list_view_button.isChecked() is False
        assert not page.empty_loadout_card.isHidden()

        page.list_view_button.click()
        qtbot.waitUntil(lambda: facade.state.config.ui.mods_view_mode == "list", timeout=3000)
        assert page.catalogue_view.view_mode == "list"
        assert page.catalogue_view.viewMode() == QListView.ViewMode.ListMode
        assert page.list_view_button.isChecked() is True
        assert page.grid_view_button.isChecked() is False

        qtbot.waitUntil(lambda: not context.busy, timeout=3000)
        page.grid_view_button.click()
        qtbot.waitUntil(lambda: facade.state.config.ui.mods_view_mode == "grid", timeout=3000)
        assert page.catalogue_view.view_mode == "grid"
    finally:
        context.shutdown()


def test_inline_switch_activates_and_inspector_summary_toggles(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """画廊和列表行内开关均可直接启停模组，摘要条按钮按需展开/收起右侧检查器。"""
    first = _make_record("alpha_mod")
    second = _make_record("3843004374", ModSource.WORKSHOP)
    facade = _RedesignFacade(tmp_path, (first, second))
    context = UiContext(cast(Any, facade), _build_translator())
    page = ModsPage(context)
    qtbot.addWidget(page)
    page.resize(1380, 840)
    page.show()
    try:
        QApplication.processEvents()
        delegate = page.catalogue_view.itemDelegate()
        row = page.catalogue_view.model_impl.row_for_ref(first.ref)
        assert row >= 0
        index = page.catalogue_view.model_impl.index(row, 0)
        item_rect = page.catalogue_view.visualRect(index)
        assert item_rect.isValid()

        option = QStyleOptionViewItem()
        option.rect = QRect(item_rect)
        switch_rect = delegate.toggle_switch_rect(option, index)
        assert switch_rect.isValid()

        # 卡片画廊模式点击开关激活模组
        QTest.mouseClick(
            page.catalogue_view.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            switch_rect.center(),
        )
        qtbot.waitUntil(lambda: first.ref in facade.state.active.all_draft_refs, timeout=3000)
        qtbot.waitUntil(lambda: not context.busy, timeout=3000)
        assert page.empty_loadout_card.isHidden()
        assert "已激活 1 个模组" in page.loadout_summary_label.text()

        # 切到列表模式点击同一开关停用模组
        page.list_view_button.click()
        qtbot.waitUntil(lambda: not context.busy, timeout=3000)
        QApplication.processEvents()
        list_rect = page.catalogue_view.visualRect(index)
        list_option = QStyleOptionViewItem()
        list_option.rect = QRect(list_rect)
        list_switch = delegate.toggle_switch_rect(list_option, index)
        assert list_switch.isValid()
        QTest.mouseClick(
            page.catalogue_view.viewport(),
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
            list_switch.center(),
        )
        qtbot.waitUntil(lambda: first.ref not in facade.state.active.all_draft_refs, timeout=3000)
        assert not page.empty_loadout_card.isHidden()

        # 底部摘要条按钮控制右侧 340px 检查器展开/收起
        initially_visible = page.detail_drawer.isVisible()
        page.inspect_toggle_button.click()
        QApplication.processEvents()
        assert page.detail_drawer.isVisible() is (not initially_visible)
        qtbot.waitUntil(lambda: not context.busy, timeout=3000)
        page.inspect_toggle_button.click()
        QApplication.processEvents()
        assert page.detail_drawer.isVisible() is initially_visible
    finally:
        context.shutdown()


def test_tactical_cover_generates_all_four_patterns_and_hits_lru_cache() -> None:
    """4 种程序化战术底纹在双主题与高 DPI 下均可正常绘制并命中缓存。"""
    clear_tactical_cover_cache()
    samples: dict[int, str] = {}
    candidate = 0
    while len(samples) < 4:
        key = f"local::probe_{candidate}"
        pattern = hashlib.sha256(key.encode("utf-8")).digest()[0] % 4
        samples.setdefault(pattern, key)
        candidate += 1

    size = QSize(220, 124)
    for tokens in (TACTICAL_DARK_TOKENS, CLEAN_LIGHT_TOKENS):
        for pattern, key in sorted(samples.items()):
            first_px = render_tactical_cover(
                key,
                f"Mod {pattern}",
                ModSource.WORKSHOP if pattern % 2 else ModSource.LOCAL,
                size,
                tokens,
                ratio=1.5,
            )
            second_px = render_tactical_cover(
                key,
                f"Mod {pattern}",
                ModSource.WORKSHOP if pattern % 2 else ModSource.LOCAL,
                size,
                tokens,
                ratio=1.5,
            )
            assert not first_px.isNull()
            assert first_px.width() == round(220 * 1.5)
            assert first_px.height() == round(124 * 1.5)
            assert first_px.devicePixelRatio() == 1.5
            assert first_px.cacheKey() == second_px.cacheKey()
