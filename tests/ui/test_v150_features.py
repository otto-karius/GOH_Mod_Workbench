"""v1.5.0 拓扑排序/优先级/全站功能修复、顶栏分享码、设置关于页与导入菜单回归测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from PySide6.QtCore import QModelIndex, QRect, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMessageBox,
    QStyleOptionViewItem,
    QWidget,
)

import goh_mm
from goh_mm.application.facade import WorkbenchFacade
from goh_mm.application.state import (
    ConflictState,
    ConflictSummary,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.gem_parser import parse_gem_bytes, read_mod_tokens
from goh_mm.core.models import (
    ModRef,
    ModSource,
    ProcessStatus,
    ProfileInfo,
    SteamDiscoveryResult,
    SteamManifestInfo,
)
from goh_mm.i18n.translator import Translator
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.main_window import MainWindow
from goh_mm.ui.pages.mods_page import ModsPage
from goh_mm.ui.widgets.mod_list_view import ModListDelegate


class _StoppedGuard:
    def status(self) -> ProcessStatus:
        return ProcessStatus(running=False)

    def ensure_stopped(self) -> None:
        return None


class _Discovery:
    def __init__(self, result: SteamDiscoveryResult) -> None:
        self._result = result

    def discover(self) -> SteamDiscoveryResult:
        return self._result


def _setup_sandbox(
    tmp_path: Path,
) -> tuple[AppPaths, WorkbenchFacade, Path, ModRef, ModRef, ModRef]:
    data_dir = tmp_path / "app_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    paths = AppPaths(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        vfs_index_file=data_dir / "vfs_index.sqlite3",
        snapshots_dir=data_dir / "snapshots",
        thumbs_cache_dir=data_dir / "thumbs",
        logs_dir=data_dir / "logs",
        portable=True,
    )
    paths.ensure_directories()

    game_root = tmp_path / "game"
    mods_root = game_root / "mods"
    workshop_root = tmp_path / "workshop"
    docs_root = tmp_path / "docs"
    profile_dir = docs_root / "profiles" / "1000000001"
    profile_dir.mkdir(parents=True, exist_ok=True)
    options_path = profile_dir / "options.set"
    options_path.write_bytes(b"{options\r\n\t{mods\r\n\t}\r\n}\r\n")
    workshop_root.mkdir(parents=True, exist_ok=True)

    # base_mod 无依赖，child_mod 依赖 base_mod:0 与 mod_777888（对应 local_parent）
    base_dir = mods_root / "base_mod"
    base_dir.mkdir(parents=True, exist_ok=True)
    (base_dir / "mod.info").write_text('{mod\n\t{name "Base Mod"}\n}\n', encoding="utf-8")

    local_parent_dir = mods_root / "local_parent"
    local_parent_dir.mkdir(parents=True, exist_ok=True)
    (local_parent_dir / "mod.info").write_text(
        '{mod\n\t{name "Local Parent"}\n\t{fileId "777888"}\n}\n',
        encoding="utf-8",
    )

    child_dir = mods_root / "child_mod"
    child_dir.mkdir(parents=True, exist_ok=True)
    (child_dir / "mod.info").write_text(
        '{mod\n\t{name "Child Mod"}\n\t{require "base_mod:0"}\n\t{require "mod_777888"}\n}\n',
        encoding="utf-8",
    )

    discovery_result = SteamDiscoveryResult(
        steam_root=tmp_path / "steam",
        library_root=tmp_path,
        game_root=game_root,
        docs_root=docs_root,
        workshop_path=workshop_root,
        manifest=SteamManifestInfo(
            install_dir=game_root,
            build_id="123456",
            language="schinese",
            game_directory_name="ch",
        ),
        profiles=(
            ProfileInfo(
                profile_id="1000000001",
                options_path=options_path,
                nickname="Otto Karius",
                online=True,
                modified_at=1.0,
                game_version="1.069.0",
            ),
        ),
        active_profile_id="1000000001",
        game_version="1.069.0",
        game_language_directory="ch",
        workshop_items=(),
    )
    facade = WorkbenchFacade(
        paths,
        guard=_StoppedGuard(),
        discovery=_Discovery(discovery_result),
    )
    facade.refresh()
    base_ref = ModRef(ModSource.LOCAL, "base_mod")
    parent_ref = ModRef(ModSource.LOCAL, "local_parent")
    child_ref = ModRef(ModSource.LOCAL, "child_mod")
    return paths, facade, options_path, base_ref, parent_ref, child_ref


def test_v150_version_and_locales_have_new_keys() -> None:
    """版本号保持有效且三处一致，中英文词典包含全部新增键。"""
    assert goh_mm.__version__ in {"1.5.0", "1.6.0"}
    zh = Translator(language="zh_CN")
    en = Translator(language="en_US")
    for key in (
        "ui.b.mods.sort_unchanged",
        "ui.b.mods.sort_reordered",
        "ui.b.mods.apply_unchanged",
        "ui.b.mods.import_mod",
        "ui.b.mods.import_from_archive",
        "ui.b.mods.import_from_folder",
        "ui.d.main.share_code",
        "ui.d.main.share_code_tip",
        "ui.d.settings.tab_about",
        "ui.d.settings.about_version",
        "ui.d.settings.about_author",
        "ui.d.settings.about_description",
        "ui.d.settings.block_write_enforced",
    ):
        assert zh.has_key(key), f"zh_CN missing {key}"
        assert en.has_key(key), f"en_US missing {key}"


def test_sort_draft_no_change_preserves_conflicts_and_notifies_unchanged(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """无依赖或顺序已满足时点击拓扑排序不得标脏冲突，且需诚实提示无需调整。"""
    _paths, facade, _opt, base_ref, parent_ref, _child = _setup_sandbox(tmp_path)
    facade.set_draft_refs((base_ref, parent_ref))
    facade._state = replace(
        facade._state,
        conflicts=ConflictState(
            status="ready",
            profile_id="1000000001",
            revision=facade.state.revision,
            conflicts=(),
            summary=ConflictSummary(total=0, critical=0, high=0, medium=0, low=0),
            severity_filter=None,
            analyzed_at=1,
            stale=False,
        ),
    )
    rev_before = facade.state.revision

    context = UiContext(facade, Translator(language="zh_CN"))
    notices: list[str] = []
    context.notice.connect(notices.append)
    page = ModsPage(context)
    qtbot.addWidget(page)

    page.sort_draft_button.click()

    assert facade.state.revision == rev_before
    assert facade.state.conflicts.stale is False
    assert facade.state.active.draft_refs == (base_ref, parent_ref)
    assert notices
    assert notices[-1] == "当前激活模组无依赖关系或顺序已满足要求，无需调整。"
    context.shutdown()


def test_sort_draft_reorders_colon_and_file_id_deps_and_writes_options(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """带冒号后缀与 fileId 的倒置依赖能真实拓扑重排，且应用后严格按顺序写入 options.set。"""
    _paths, facade, options_path, base_ref, parent_ref, child_ref = _setup_sandbox(tmp_path)
    facade.set_draft_refs((child_ref, base_ref, parent_ref))

    context = UiContext(facade, Translator(language="zh_CN"))
    notices: list[str] = []
    context.notice.connect(notices.append)
    page = ModsPage(context)
    qtbot.addWidget(page)

    page.sort_draft_button.click()

    assert facade.state.active.draft_refs == (base_ref, parent_ref, child_ref)
    assert notices
    assert "已按依赖关系调整加载顺序" in notices[-1]

    # 应用到游戏并验证 options.set 严格写入（越靠下优先级越高）
    page.apply_button.click()
    qtbot.waitUntil(lambda: not context.busy and facade.state.active.dirty is False, timeout=3000)
    tokens, _ = read_mod_tokens(parse_gem_bytes(options_path.read_bytes()))
    assert tokens == ("base_mod:0", "local_parent:0", "child_mod:0")

    # 移动顺序后再次应用，确认上移/下移对 options.set 顺序生效
    page._move_rows(0, 1)
    assert facade.state.active.draft_refs == (parent_ref, base_ref, child_ref)
    page.apply_button.click()
    qtbot.waitUntil(lambda: not context.busy and facade.state.active.dirty is False, timeout=3000)
    tokens_after, _ = read_mod_tokens(parse_gem_bytes(options_path.read_bytes()))
    assert tokens_after == ("local_parent:0", "base_mod:0", "child_mod:0")

    # 无变化再次点击应用，应提示无需重复写入
    notices.clear()
    page.apply_button.click()
    qtbot.waitUntil(lambda: bool(notices), timeout=3000)
    assert notices[-1] == "当前加载顺序与游戏一致，无需重复写入。"
    context.shutdown()


def test_sort_draft_cycle_writes_back_dependencies_and_shows_banner(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """循环依赖时 sort_draft 写回 dependencies 到 state，UI 显示循环横幅并报错。"""
    _paths, facade, _opt, base_ref, parent_ref, _child = _setup_sandbox(tmp_path)
    mod_a = facade.state.catalogue.records[0]
    mod_b = facade.state.catalogue.records[1]
    cyc_records = (
        replace(mod_a, ref=base_ref, display_name="Base", requires=("local_parent",)),
        replace(mod_b, ref=parent_ref, display_name="Parent", requires=("base_mod",)),
    )
    facade._state = replace(
        facade._state,
        catalogue=replace(facade._state.catalogue, records=cyc_records),
    )
    facade.set_draft_refs((base_ref, parent_ref))

    context = UiContext(facade, Translator(language="zh_CN"))
    errors: list[str] = []
    context.error.connect(errors.append)
    page = ModsPage(context)
    qtbot.addWidget(page)
    page.show()

    page.sort_draft_button.click()

    assert facade.state.active.dependencies is not None
    assert facade.state.active.dependencies.cycles
    assert not page.cycle_banner.isHidden()
    assert errors
    context.shutdown()


def test_overwrite_preset_confirm_formats_name_without_error(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖保存已有预设与另存为同名预设传入 name 参数，不因占位符缺失报错崩溃。"""
    _paths, facade, _opt, base_ref, _parent_ref, _child_ref = _setup_sandbox(tmp_path)
    facade.set_draft_refs((base_ref,))
    facade.apply_active()
    facade.save_current_preset("主力整合")

    context = UiContext(facade, Translator(language="zh_CN"))
    page = ModsPage(context)
    qtbot.addWidget(page)
    page.preset_combo.setCurrentIndex(page.preset_combo.findData("主力整合"))
    qtbot.waitUntil(lambda: not context.busy, timeout=3000)

    asked_texts: list[str] = []

    def accept_active_modal() -> None:
        modal = QApplication.activeModalWidget()
        if isinstance(modal, QMessageBox):
            asked_texts.append(modal.text())
            for button in modal.buttons():
                if modal.buttonRole(button) == QMessageBox.ButtonRole.AcceptRole:
                    button.click()
                    return

    QTimer.singleShot(20, accept_active_modal)
    page._save_selected_preset()
    qtbot.waitUntil(lambda: not context.busy, timeout=3000)

    monkeypatch.setattr(page, "_get_text", lambda *_args, **_kwargs: "主力整合")
    QTimer.singleShot(20, accept_active_modal)
    page._save_preset_as()
    qtbot.waitUntil(lambda: not context.busy, timeout=3000)

    assert len(asked_texts) == 2
    assert all("主力整合" in text for text in asked_texts)
    context.shutdown()


def test_narrow_list_view_preserves_toggle_switch(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """列表视图宽度缩窄到 300px 时仍保留启用开关矩形，不隐藏操作开关。"""
    _paths, facade, _opt, _base, _parent, _child = _setup_sandbox(tmp_path)
    context = UiContext(facade, Translator(language="zh_CN"))
    delegate = ModListDelegate(context, active=False)
    delegate.set_view_mode("list")

    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 290, 52)
    index = QModelIndex()

    switch_rect = delegate.toggle_switch_rect(option, index)
    dir_rect = delegate.open_dir_rect(option, index)
    assert switch_rect.isValid()
    assert switch_rect.width() == 36
    assert not dir_rect.isValid()
    context.shutdown()


def test_topbar_share_button_and_loadout_import_submenu(
    qtbot: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """顶栏诊断旁包含分享码按钮且弹窗带预设上下文；激活栏更多菜单包含导入模组二级子菜单。"""
    _paths, facade, _opt, base_ref, _parent, _child = _setup_sandbox(tmp_path)
    facade.set_draft_refs((base_ref,))
    facade.apply_active()
    facade.save_current_preset("预设Alpha")

    context = UiContext(facade, Translator(language="zh_CN"))
    opened_shares: list[tuple[str | None, QDialog]] = []
    opened_imports: list[Path] = []

    class _StubShare(QDialog):
        def __init__(self, ctx: UiContext, preset: str | None, parent: QWidget | None) -> None:
            super().__init__(parent)
            self.preset = preset

    class _StubImport(QDialog):
        def __init__(self, ctx: UiContext, source: Path, parent: QWidget | None) -> None:
            super().__init__(parent)
            self.source = source

    def share_factory(ctx: UiContext, preset: str | None, parent: QWidget | None) -> QDialog:
        dlg = _StubShare(ctx, preset, parent)
        opened_shares.append((preset, dlg))
        return dlg

    def import_factory(ctx: UiContext, source: Path, parent: QWidget | None) -> QDialog:
        opened_imports.append(source)
        return _StubImport(ctx, source, parent)

    window = MainWindow(
        context,
        share_factory=share_factory,
        import_factory=import_factory,
        unsaved_choice=lambda: "discard",
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitUntil(lambda: not context.busy, timeout=3000)

    # 顶栏按钮位于 nav 右侧紧邻诊断
    nav_index = window.top_header_layout.indexOf(window.nav)
    share_index = window.top_header_layout.indexOf(window.share_button)
    assert share_index == nav_index + 1
    assert window.share_button.text() == "分享码"

    mods_page = cast(ModsPage, window._pages["mods"])
    mods_page.preset_combo.setCurrentIndex(mods_page.preset_combo.findData("预设Alpha"))
    window.share_button.click()
    assert opened_shares
    assert opened_shares[-1][0] == "预设Alpha"

    assert not hasattr(mods_page, "share_action")
    assert mods_page.import_mod_menu.title() == "导入模组"
    assert mods_page.import_archive_action.text() == "从压缩包导入…"
    assert mods_page.import_folder_action.text() == "从文件夹导入…"

    archive_sample = tmp_path / "sample.zip"
    archive_sample.write_bytes(b"PK")
    folder_sample = tmp_path / "sample_folder"
    folder_sample.mkdir()

    monkeypatch.setattr(
        QFileDialog,
        "getOpenFileName",
        lambda *_args, **_kwargs: (str(archive_sample), ""),
    )
    mods_page.import_archive_action.trigger()
    assert opened_imports[-1] == archive_sample

    monkeypatch.setattr(
        QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: str(folder_sample),
    )
    mods_page.import_folder_action.trigger()
    assert opened_imports[-1] == folder_sample

    window.close()
    context.shutdown()


def test_settings_about_tab_and_enforced_block_write(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """设置弹窗包含第 5 页关于与强制写锁只读明示，并支持中英文热切换。"""
    _paths, facade, _opt, _base, _parent, _child = _setup_sandbox(tmp_path)
    context = UiContext(facade, Translator(language="zh_CN"))

    dialog = SettingsDialog(context, path_validator=lambda _paths: ())
    qtbot.addWidget(dialog)

    assert dialog.tabs.count() == 5
    assert dialog.tabs.tabText(4) == "关于"
    assert goh_mm.__version__ in dialog.about_version_badge.text()
    assert "Otto Karius" in dialog.about_author_label.text()
    assert (
        dialog.about_desc_label.text()
        == "《战争号令：地狱之门》一站式模组管理、冲突排查与存档诊断工具。"
    )
    assert dialog.block_write_check.isChecked() is True
    assert dialog.block_write_check.isEnabled() is False
    assert "强制启用" in dialog.block_write_hint.text()

    context.set_language("en_US")
    assert dialog.tabs.tabText(4) == "About"
    assert goh_mm.__version__ in dialog.about_version_badge.text()
    assert "Otto Karius" in dialog.about_author_label.text()
    assert "Gates of Hell" in dialog.about_desc_label.text()

    dialog.reject()
    context.shutdown()
