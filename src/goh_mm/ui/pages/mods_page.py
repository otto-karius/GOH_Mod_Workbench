"""模组管理主页：左侧出战加载顺序、双视图装备库、极简摘要条与右侧按需检查器。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import (
    ActiveEntry,
    DependencyAnalysis,
    WorkbenchState,
)
from goh_mm.core.models import (
    CatalogueDiagnostic,
    ConflictSeverity,
    ModRecord,
    ModRef,
    ModSource,
    PresetRecord,
)
from goh_mm.services.catalogue_service import (
    CatalogueService,
    suggest_valid_mod_folder_name,
)
from goh_mm.ui.desktop_opener import resolve_workshop_id
from goh_mm.ui.dialogs.import_dialog import ImportDialog
from goh_mm.ui.dialogs.shortcut_dialog import ShortcutDialog
from goh_mm.ui.widgets.mod_detail_drawer import ModDetailDrawer
from goh_mm.ui.widgets.mod_list_view import ModListRole, ModListView
from goh_mm.ui.widgets.search_bar import SearchBar

if TYPE_CHECKING:
    from goh_mm.ui.context import UiContext
    from goh_mm.ui.theme import IconColorRole


_SOURCE_ALL = "all"
_SORT_NAME = "name"
_SORT_SOURCE = "source"
_SORT_ID = "id"
_SORT_UPDATED = "updated"
_SORT_SIZE = "size"


class ModsPage(QWidget):
    """页面 1；构造不扫描，全部持久化操作通过 UiContext 后台任务提交。"""

    def __init__(
        self,
        context: UiContext,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self._state = context.state
        self._records: tuple[ModRecord, ...] = ()
        self._busy = context.busy
        self._last_preset_name: str | None = None
        self._selected_record: ModRecord | None = None
        self._detail_ref: ModRef | None = None
        self._selection_source: str | None = None
        self._state_refreshing = False
        self._setting_thumbnails = False
        self._icon_buttons: list[
            tuple[QPushButton | QToolButton | QAction | QMenu, str, IconColorRole]
        ] = []
        self._import_dialogs: list[QDialog] = []
        self._shortcut_dialogs: list[ShortcutDialog] = []
        self._diag_expanded = False
        self.setObjectName("modsPage")
        self._build_ui()
        self._connect_context()
        self.set_state(self.context.state)
        self.retranslate_ui()
        self._restyle_banners()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.process_banner = self._make_banner("processBanner", "critical")
        self.duplicate_banner = self._make_banner("duplicateBanner", "warning")
        self.invalid_folder_banner = self._make_banner("invalidFolderBanner", "critical")
        self.overlap_banner = self._make_banner("overlapBanner", "duplicate")
        self.cycle_banner = self._make_banner("cycleBanner", "critical")
        for banner in (
            self.process_banner,
            self.duplicate_banner,
            self.invalid_folder_banner,
            self.overlap_banner,
            self.cycle_banner,
        ):
            root.addWidget(banner)

        self.work_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.work_splitter.setObjectName("modsWorkSplitter")
        root.addWidget(self.work_splitter, 1)

        # ── 1. 左侧固定 300px：出战加载顺序栏 ────────────────────────────────
        self.active_panel = QFrame(self.work_splitter)
        self.active_panel.setObjectName("LoadoutSidebar")
        self.active_panel.setMinimumWidth(276)
        self.active_panel.setMaximumWidth(400)
        active_layout = QVBoxLayout(self.active_panel)
        active_layout.setContentsMargins(14, 14, 14, 14)
        active_layout.setSpacing(10)

        active_header = QHBoxLayout()
        active_header.setSpacing(8)
        self.active_title = QLabel(self.active_panel)
        self.active_title.setObjectName("SectionTitle")
        self.active_title.setWordWrap(True)
        self.dirty_badge = QLabel(self.active_panel)
        self.dirty_badge.setObjectName("Badge")
        self.dirty_badge.setProperty("severity", "neutral")
        active_header.addWidget(self.active_title, 1)
        active_header.addWidget(self.dirty_badge)
        active_layout.addLayout(active_header)

        self.preset_row = QHBoxLayout()
        self.preset_row.setSpacing(6)
        self.preset_combo = QComboBox(self.active_panel)
        self.preset_combo.setObjectName("presetCombo")
        self.preset_combo.currentIndexChanged.connect(self._preset_selected)
        self.preset_row.addWidget(self.preset_combo, 1)

        self.save_preset_button = self._make_icon_tool(
            "savePresetButton", "fa5s.save", self._save_selected_preset
        )
        self.sort_draft_button = self._make_icon_tool(
            "sortDraftButton", "fa5s.sort-amount-down", self._sort_draft
        )
        self.more_actions_button = QToolButton(self.active_panel)
        self.more_actions_button.setObjectName("moreActionsButton")
        self.more_actions_button.setIconSize(QSize(14, 14))
        self.more_actions_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._track_icon_target(self.more_actions_button, "fa5s.ellipsis-h", "secondary")

        self.more_actions_menu = QMenu(self.more_actions_button)
        self.more_actions_menu.setObjectName("loadoutMoreMenu")
        self.save_as_action = self._add_menu_action("fa5s.copy", self._save_preset_as)
        self.delete_preset_action = self._add_menu_action(
            "fa5s.trash-alt", self._delete_selected_preset
        )
        self.more_actions_menu.addSeparator()
        self.import_mod_menu = QMenu(self.more_actions_menu)
        self.import_mod_menu.setObjectName("importModSubmenu")
        self._track_icon_target(self.import_mod_menu, "fa5s.file-import", "primary")
        self.import_archive_action = self._add_menu_action(
            "fa5s.file-archive",
            self._import_mod_from_archive,
            menu=self.import_mod_menu,
        )
        self.import_archive_action.setObjectName("importArchiveAction")
        self.import_folder_action = self._add_menu_action(
            "fa5s.folder-plus",
            self._import_mod_from_folder,
            menu=self.import_mod_menu,
        )
        self.import_folder_action.setObjectName("importFolderAction")
        self.more_actions_menu.addMenu(self.import_mod_menu)
        self.shortcut_action = self._add_menu_action("fa5s.link", self._open_shortcut_dialog)
        self.conflicts_action = self._add_menu_action(
            "fa5s.exclamation-triangle", self._open_conflicts
        )
        self.more_actions_menu.addSeparator()
        self.clear_action = self._add_menu_action(
            "fa5s.eraser", self.clear_active, color_role="critical"
        )
        self.more_actions_button.setMenu(self.more_actions_menu)

        self.preset_row.addWidget(self.save_preset_button)
        self.preset_row.addWidget(self.sort_draft_button)
        self.preset_row.addWidget(self.more_actions_button)
        active_layout.addLayout(self.preset_row)

        self.priority_hint = QLabel(self.active_panel)
        self.priority_hint.setObjectName("Muted")
        active_layout.addWidget(self.priority_hint)
        self.drift = QLabel()
        self.drift.setWordWrap(True)
        self.drift.setTextFormat(Qt.TextFormat.PlainText)
        active_layout.addWidget(self.drift)

        self.active_view = ModListView(self.context, active=True, parent=self.active_panel)
        self.active_view.setObjectName("activeModView")
        self.active_view.selection_changed.connect(self._active_selection_changed)
        self.active_view.remove_requested.connect(self._remove_ref)
        self.active_view.move_requested.connect(self._move_rows)
        self.active_view.order_changed.connect(self._order_changed)
        self.active_view.conflicts_requested.connect(self._navigate_conflicts)
        active_layout.addWidget(self.active_view, 1)

        self.empty_loadout_card = QFrame(self.active_panel)
        self.empty_loadout_card.setObjectName("EmptyLoadoutCard")
        empty_layout = QVBoxLayout(self.empty_loadout_card)
        empty_layout.setContentsMargins(16, 24, 16, 24)
        empty_layout.setSpacing(6)
        empty_layout.addStretch(1)
        self.empty_loadout_title = QLabel(self.empty_loadout_card)
        self.empty_loadout_title.setObjectName("SectionTitle")
        self.empty_loadout_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_loadout_desc = QLabel(self.empty_loadout_card)
        self.empty_loadout_desc.setObjectName("Secondary")
        self.empty_loadout_desc.setWordWrap(True)
        self.empty_loadout_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_loadout_title)
        empty_layout.addWidget(self.empty_loadout_desc)
        empty_layout.addStretch(1)
        self.empty_loadout_card.setVisible(False)
        active_layout.addWidget(self.empty_loadout_card, 1)

        self.loadout_summary_label = QLabel(self.active_panel)
        self.loadout_summary_label.setObjectName("MonoValue")
        active_layout.addWidget(self.loadout_summary_label)

        self.apply_button = QPushButton(self.active_panel)
        self.apply_button.setObjectName("applyButton")
        self.apply_button.setProperty("primary", True)
        self._track_icon_target(self.apply_button, "fa5s.check", "on_accent")
        self.apply_button.clicked.connect(self.apply_active)
        active_layout.addWidget(self.apply_button)

        # ── 2. 中间宽广区：模组装备库（画廊 / 列表双视图 + 底部 38px 摘要条） ───────
        self.catalogue_panel = QFrame(self.work_splitter)
        self.catalogue_panel.setObjectName("cataloguePanel")
        catalogue_outer = QVBoxLayout(self.catalogue_panel)
        catalogue_outer.setContentsMargins(0, 0, 0, 0)
        catalogue_outer.setSpacing(0)

        catalogue_body = QWidget(self.catalogue_panel)
        catalogue_layout = QVBoxLayout(catalogue_body)
        catalogue_layout.setContentsMargins(16, 14, 16, 10)
        catalogue_layout.setSpacing(10)

        toolbar_row = QHBoxLayout()
        toolbar_row.setSpacing(8)
        self.catalogue_title = QLabel(catalogue_body)
        self.catalogue_title.setObjectName("SectionTitle")
        self.catalogue_count = QLabel(catalogue_body)
        self.catalogue_count.setObjectName("MonoValue")
        toolbar_row.addWidget(self.catalogue_title)
        toolbar_row.addWidget(self.catalogue_count)

        self.search_bar = SearchBar(self.context, catalogue_body)
        self.search_bar.setObjectName("catalogueSearch")
        self.search_bar.setMinimumWidth(180)
        self.search_bar.textChanged.connect(self._apply_filter)
        toolbar_row.addWidget(self.search_bar, 1)

        self.grid_view_button = QToolButton(catalogue_body)
        self.grid_view_button.setObjectName("viewGridButton")
        self.grid_view_button.setCheckable(True)
        self.grid_view_button.setIconSize(QSize(14, 14))
        self.grid_view_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.grid_view_button.clicked.connect(lambda: self._switch_view_mode("grid"))

        self.list_view_button = QToolButton(catalogue_body)
        self.list_view_button.setObjectName("viewListButton")
        self.list_view_button.setCheckable(True)
        self.list_view_button.setIconSize(QSize(14, 14))
        self.list_view_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.list_view_button.clicked.connect(lambda: self._switch_view_mode("list"))

        self._track_icon_target(self.grid_view_button, "fa5s.th-large", "secondary")
        self._track_icon_target(self.list_view_button, "fa5s.list", "secondary")

        toolbar_row.addWidget(self.grid_view_button)
        toolbar_row.addWidget(self.list_view_button)

        self.thumbnail_checkbox = QCheckBox(catalogue_body)
        self.thumbnail_checkbox.setObjectName("thumbnailCheckbox")
        self.thumbnail_checkbox.toggled.connect(self._thumbnail_toggled)
        toolbar_row.addWidget(self.thumbnail_checkbox)
        catalogue_layout.addLayout(toolbar_row)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self.source_tabs = QTabBar(catalogue_body)
        self.source_tabs.setObjectName("catalogueSourceTabs")
        self.source_tabs.setExpanding(False)
        self.source_tabs.currentChanged.connect(self._apply_filter)
        filter_row.addWidget(self.source_tabs)
        filter_row.addStretch(1)

        self.sort_combo = QComboBox(catalogue_body)
        self.sort_combo.setObjectName("catalogueSort")
        self.sort_combo.currentIndexChanged.connect(self._apply_filter)
        filter_row.addWidget(self.sort_combo)
        catalogue_layout.addLayout(filter_row)

        self.catalogue_diag_container = QFrame(catalogue_body)
        self.catalogue_diag_container.setObjectName("catalogueDiagBanner")
        diag_layout = QVBoxLayout(self.catalogue_diag_container)
        diag_layout.setContentsMargins(10, 6, 10, 6)
        diag_layout.setSpacing(6)
        diag_header = QHBoxLayout()
        diag_header.setContentsMargins(0, 0, 0, 0)
        diag_header.setSpacing(8)
        self.catalogue_diag_toggle = QPushButton(self.catalogue_diag_container)
        self.catalogue_diag_toggle.setObjectName("catalogueDiagToggle")
        self.catalogue_diag_toggle.setFlat(True)
        self.catalogue_diag_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.catalogue_diag_toggle.clicked.connect(self._toggle_catalogue_diag)
        diag_header.addWidget(self.catalogue_diag_toggle, 1, Qt.AlignmentFlag.AlignLeft)
        diag_layout.addLayout(diag_header)
        self.catalogue_diag_list = QListWidget(self.catalogue_diag_container)
        self.catalogue_diag_list.setObjectName("catalogueDiagList")
        self.catalogue_diag_list.setMaximumHeight(168)
        self.catalogue_diag_list.setVisible(False)
        diag_layout.addWidget(self.catalogue_diag_list)
        self.catalogue_diag_container.hide()
        catalogue_layout.addWidget(self.catalogue_diag_container)

        self.catalogue_view = ModListView(self.context, active=False, parent=catalogue_body)
        self.catalogue_view.setObjectName("catalogueView")
        self.catalogue_view.record_activated.connect(self._on_record_double_clicked)
        self.catalogue_view.selection_changed.connect(self._catalogue_selection_changed)
        self.catalogue_view.conflicts_requested.connect(self._navigate_conflicts)
        self.catalogue_view.toggle_requested.connect(self._toggle_record)
        self.catalogue_view.open_dir_requested.connect(self._open_record_folder)
        self.catalogue_view.open_workshop_requested.connect(self._open_record_workshop)
        catalogue_layout.addWidget(self.catalogue_view, 1)

        for view in (self.catalogue_view, self.active_view):
            view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            view.customContextMenuRequested.connect(
                lambda position, source=view: self._show_context_menu(source, position)
            )
        catalogue_outer.addWidget(catalogue_body, 1)

        # 底部 38px 极简摘要条
        self.summary_strip = QFrame(self.catalogue_panel)
        self.summary_strip.setObjectName("SummaryStrip")
        self.summary_strip.setFixedHeight(38)
        strip_layout = QHBoxLayout(self.summary_strip)
        strip_layout.setContentsMargins(16, 4, 16, 4)
        strip_layout.setSpacing(10)
        self.summary_name_label = QLabel(self.summary_strip)
        self.summary_name_label.setObjectName("SectionTitle")
        self.summary_meta_label = QLabel(self.summary_strip)
        self.summary_meta_label.setObjectName("MonoValue")
        self.inspect_toggle_button = QPushButton(self.summary_strip)
        self.inspect_toggle_button.setObjectName("inspectToggleButton")
        self._track_icon_target(self.inspect_toggle_button, "fa5s.sliders-h", "primary")
        self.inspect_toggle_button.clicked.connect(self._toggle_inspector)
        strip_layout.addWidget(self.summary_name_label)
        strip_layout.addWidget(self.summary_meta_label, 1)
        strip_layout.addWidget(self.inspect_toggle_button)
        catalogue_outer.addWidget(self.summary_strip)

        # ── 3. 最右侧按需滑出 340px 详情检查器 ────────────────────────────────
        self.detail_drawer = ModDetailDrawer(self.context, self.work_splitter)
        self.detail_drawer.setObjectName("modDetailDrawer")
        self.detail_drawer.conflicts_requested.connect(self._navigate_conflicts)
        self.detail_drawer.collapse_changed.connect(self._on_inspector_collapse_changed)

        self.work_splitter.addWidget(self.active_panel)
        self.work_splitter.addWidget(self.catalogue_panel)
        self.work_splitter.addWidget(self.detail_drawer)
        self.work_splitter.setStretchFactor(0, 0)
        self.work_splitter.setStretchFactor(1, 1)
        self.work_splitter.setStretchFactor(2, 0)
        self.work_splitter.setSizes([300, 744, 356])

    def _make_icon_tool(
        self,
        name: str,
        icon_name: str,
        callback: Any,
        *,
        color_role: IconColorRole = "secondary",
    ) -> QToolButton:
        button = QToolButton(self.active_panel)
        button.setObjectName(name)
        button.setIconSize(QSize(14, 14))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._track_icon_target(button, icon_name, color_role)
        button.clicked.connect(callback)
        return button

    def _add_menu_action(
        self,
        icon_name: str,
        callback: Any,
        *,
        color_role: IconColorRole = "primary",
        menu: QMenu | None = None,
    ) -> QAction:
        target_menu = menu or self.more_actions_menu
        action = QAction(self.context.icon(icon_name, color_role=color_role), "", target_menu)
        action.triggered.connect(callback)
        self._icon_buttons.append((action, icon_name, color_role))
        target_menu.addAction(action)
        return action

    def _track_icon_target(
        self,
        target: QPushButton | QToolButton | QAction | QMenu,
        icon_name: str,
        color_role: IconColorRole = "primary",
    ) -> None:
        self._icon_buttons.append((target, icon_name, color_role))
        target.setIcon(self.context.icon(icon_name, color_role=color_role))

    def _refresh_icons(self) -> None:
        for target, icon_name, color_role in self._icon_buttons:
            target.setIcon(self.context.icon(icon_name, color_role=color_role))
        self._sync_view_mode_buttons()

    def _make_banner(self, name: str, severity: str) -> QLabel:
        banner = QLabel(self)
        banner.setObjectName(name)
        banner.setProperty("severity", severity)
        banner.setWordWrap(True)
        banner.setVisible(False)
        self._style_banner(banner, severity)
        return banner

    def _style_banner(self, banner: QLabel, severity: str) -> None:
        color = self.context.tokens.status_color(severity)
        background = self.context.tokens.bg_elevated
        banner.setStyleSheet(
            f"QLabel#{banner.objectName()} {{"
            f"color: {color}; background: {background};"
            f"border-left: 3px solid {color}; border-radius: 6px;"
            "padding: 8px 10px; margin: 6px 12px 0px 12px;"
            "}"
        )

    def _connect_context(self) -> None:
        self.context.state_changed.connect(self.set_state)
        self.context.busy_changed.connect(self._busy_changed)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._restyle_banners)
        self.context.theme_changed.connect(self._refresh_icons)

    def set_state(self, state: WorkbenchState) -> None:
        """整体替换冻结状态；筛选、选择和语言相关数据均从内存重建。"""
        self._state = state
        self._records = state.catalogue.records
        self._show_drift()
        selected_ref = self._selected_ref()
        selection_source = self._selection_source
        self._state_refreshing = True
        try:
            self._setting_thumbnails = True
            self.thumbnail_checkbox.setChecked(state.config.ui.show_thumbnails)
            self._setting_thumbnails = False
            self.catalogue_view.set_view_mode(state.config.ui.mods_view_mode)
            self._sync_view_mode_buttons()
            self._update_preset_combo(state.presets)
            self._update_catalogue_tabs()
            self.catalogue_view.set_state(state)
            self.active_view.set_state(state)
            self._apply_filter()
            if selected_ref is not None:
                self.active_view.select_ref(selected_ref)
                self.catalogue_view.select_ref(selected_ref)
        finally:
            self._state_refreshing = False
        self._selection_source = selection_source
        self.detail_drawer.set_state(state)
        self.detail_drawer.setVisible(state.config.ui.detail_drawer_expanded)
        self._set_detail_record(self._record_for_ref(self._selected_ref()))
        self._sync_loadout_empty_state()
        self._update_banners()
        self._update_controls()
        self._refresh_summary_strip()

    def _sync_loadout_empty_state(self) -> None:
        has_active = bool(self._state.active.draft_entries)
        self.active_view.setVisible(has_active)
        self.empty_loadout_card.setVisible(not has_active)
        tr = self.context.tr
        count = len(self._state.active.draft_entries)
        conflict_count = 0
        if self._state.conflicts.status == "ready" and not self._state.conflicts.stale:
            summary = self._state.conflicts.summary
            if summary is not None:
                conflict_count = summary.critical + summary.high + summary.medium + summary.low
        text = tr("ui.b.mods.loadout_summary", count=count, conflicts=conflict_count)
        if text == "ui.b.mods.loadout_summary":
            text = f"已激活 {count} 个模组 · {conflict_count} 冲突"
        self.loadout_summary_label.setText(text)

    def _sync_view_mode_buttons(self) -> None:
        mode = self.catalogue_view.view_mode
        self.grid_view_button.setChecked(mode == "grid")
        self.list_view_button.setChecked(mode == "list")
        self.grid_view_button.setIcon(
            self.context.icon(
                "fa5s.th-large",
                color_role="on_accent" if mode == "grid" else "secondary",
            )
        )
        self.list_view_button.setIcon(
            self.context.icon(
                "fa5s.list",
                color_role="on_accent" if mode == "list" else "secondary",
            )
        )

    def _switch_view_mode(self, mode: Literal["grid", "list"]) -> None:
        self.catalogue_view.set_view_mode(mode)
        self._sync_view_mode_buttons()
        if self._busy or self._state.config.ui.mods_view_mode == mode:
            return
        facade = self.context.facade
        expected_revision = self._state.revision
        current_ui = self._state.config.ui
        self.context.run_job(
            "ui.mods.view_mode",
            lambda _job: facade.update_settings(
                ui=replace(current_ui, mods_view_mode=mode),
                expected_revision=expected_revision,
            ),
            mutating=True,
        )

    def _toggle_inspector(self) -> None:
        target = not self.detail_drawer.isVisible()
        self.detail_drawer.setVisible(target)
        self.detail_drawer._set_expanded(target, emit_signal=True)
        self._refresh_summary_strip()

    def _on_inspector_collapse_changed(self, expanded: bool) -> None:
        self.detail_drawer.setVisible(expanded)
        if expanded:
            total = max(900, self.width())
            self.work_splitter.setSizes([300, max(400, total - 656), 356])
        self._refresh_summary_strip()

    def _refresh_summary_strip(self) -> None:
        tr = self.context.tr
        record = self._selected_record
        if record is None:
            hint = tr("ui.b.mods.summary_empty")
            if hint == "ui.b.mods.summary_empty":
                hint = "点击模组查看摘要 · 拨动开关直接启用/停用"
            self.summary_name_label.setText(hint)
            self.summary_meta_label.clear()
        else:
            deps_count = len(record.requires)
            self.summary_name_label.setText(record.display_name)
            self.summary_meta_label.setText(f"{record.ref} · 依赖 {deps_count}")
        expanded = self.detail_drawer.isVisible()
        key = "ui.b.mods.hide_details" if expanded else "ui.b.mods.show_details"
        label = tr(key)
        if label == key:
            label = "收起详情" if expanded else "查看详情"
        self.inspect_toggle_button.setText(label)

    def _on_record_double_clicked(self, value: object) -> None:
        if not isinstance(value, ModRecord):
            return
        self._set_detail_record(value)
        if not self.detail_drawer.isVisible():
            self._toggle_inspector()

    def _toggle_record(self, value: object) -> None:
        if not isinstance(value, ModRecord):
            return
        try:
            active_refs = self._state.active.all_draft_refs
        except ValueError:
            active_refs = self._state.active.draft_refs
        if value.ref in active_refs:
            self._remove_ref(value.ref)
        else:
            self._activate_record(value)

    def _open_record_workshop(self, value: object) -> None:
        if not isinstance(value, ModRecord):
            return
        wid = resolve_workshop_id(value)
        if wid is not None:
            self._open_workshop(wid, steam=True)

    def _show_drift(self) -> None:
        rows = []
        for change in self._state.catalogue.workshop_changes:
            if change.changed:
                rows.append(
                    self.context.tr(
                        "ui.b.mods.changed_manifest",
                        item=change.workshop_id,
                        old=change.previous_manifest,
                        new=change.manifest,
                    )
                )
            if change.pending:
                rows.append(self.context.tr("ui.b.mods.pending_manifest", item=change.workshop_id))
        self.drift.setText("\n".join(rows))
        self.drift.setVisible(bool(rows))

    def retranslate_ui(self) -> None:
        self._show_drift()
        """刷新所有静态文案并保留筛选、选择、预设和输入文本。"""
        tr = self.context.tr
        self.catalogue_title.setText(tr("ui.b.mods.catalogue_title"))
        self.thumbnail_checkbox.setText(tr("ui.b.mods.thumbnails"))
        current_sort = self.sort_combo.currentData()
        self.sort_combo.blockSignals(True)
        self.sort_combo.clear()
        self.sort_combo.addItem(tr("ui.b.mods.sort_name"), _SORT_NAME)
        self.sort_combo.addItem(tr("ui.b.mods.sort_source"), _SORT_SOURCE)
        self.sort_combo.addItem(tr("ui.b.mods.sort_id"), _SORT_ID)
        self.sort_combo.addItem(tr("mods.sort_updated"), _SORT_UPDATED)
        self.sort_combo.addItem(tr("mods.sort_size"), _SORT_SIZE)
        index = self.sort_combo.findData(current_sort)
        self.sort_combo.setCurrentIndex(index if index >= 0 else 0)
        self.sort_combo.blockSignals(False)

        active_title = tr("ui.b.mods.active_title")
        self.active_title.setText(active_title)
        self.active_title.setToolTip(active_title)
        self.priority_hint.setText(tr("ui.b.mods.priority_hint"))
        self.empty_loadout_title.setText(
            tr("ui.b.mods.empty_loadout_title")
            if tr("ui.b.mods.empty_loadout_title") != "ui.b.mods.empty_loadout_title"
            else "暂未激活任何模组"
        )
        self.empty_loadout_desc.setText(
            tr("ui.b.mods.empty_loadout_desc")
            if tr("ui.b.mods.empty_loadout_desc") != "ui.b.mods.empty_loadout_desc"
            else "拨动右侧装备库卡片或列表开关即可加入出战顺序"
        )

        self.save_as_action.setText(tr("ui.b.mods.save_as"))
        self.delete_preset_action.setText(tr("ui.b.mods.delete"))
        self.import_mod_menu.setTitle(self._tr_fallback("ui.b.mods.import_mod", "导入模组"))
        self.import_archive_action.setText(
            self._tr_fallback("ui.b.mods.import_from_archive", "从压缩包导入…")
        )
        self.import_folder_action.setText(
            self._tr_fallback("ui.b.mods.import_from_folder", "从文件夹导入…")
        )
        self.shortcut_action.setText(tr("ui.b.mods.shortcut"))
        self.conflicts_action.setText(tr("ui.b.mods.conflicts"))
        self.clear_action.setText(tr("ui.b.mods.clear"))
        self.apply_button.setText(tr("ui.b.mods.apply"))

        self.save_preset_button.setToolTip(tr("ui.b.mods.save_tip"))
        self.sort_draft_button.setToolTip(tr("ui.b.mods.sort_draft_tip"))
        self.more_actions_button.setToolTip(
            tr("ui.b.mods.more_actions_tip")
            if tr("ui.b.mods.more_actions_tip") != "ui.b.mods.more_actions_tip"
            else "更多预设与高级操作"
        )
        self.grid_view_button.setToolTip(
            tr("ui.b.mods.view_grid_tip")
            if tr("ui.b.mods.view_grid_tip") != "ui.b.mods.view_grid_tip"
            else "大封面卡片画廊视图"
        )
        self.list_view_button.setToolTip(
            tr("ui.b.mods.view_list_tip")
            if tr("ui.b.mods.view_list_tip") != "ui.b.mods.view_list_tip"
            else "紧凑列表视图"
        )
        self.apply_button.setToolTip(tr("ui.b.mods.apply_tip"))

        self.detail_drawer.retranslate_ui()
        self._update_catalogue_tabs()
        self._update_preset_combo(self._state.presets)
        self._sync_loadout_empty_state()
        self._update_banners()
        self._update_controls()
        self._refresh_summary_strip()

    def on_activated(self) -> None:
        """切到页面只刷新内存展示，不隐式扫描。"""
        self._apply_filter()
        self._update_banners()

    def handle_navigation(self, payload: object) -> None:
        """处理来自冲突页或存档页的 ModRef 定位。"""
        if isinstance(payload, ModRef):
            self._select_ref(payload)
        elif isinstance(payload, str):
            self.search_bar.setText(payload)

    def focus_search(self) -> None:
        self.search_bar.focus_and_select()

    def focus_active(self) -> None:
        self.active_view.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def apply_active(self) -> bool:
        """后台显式写 options；运行中或 busy 时按钮和入口均禁止。"""
        if not self._can_apply():
            if self._process_running():
                self.context.notice.emit(self.context.tr("ui.b.mods.apply_locked"))
            return False
        facade = self.context.facade
        expected_revision = self._state.revision

        def work(_job: object):
            return facade.apply_active(expected_revision=expected_revision)

        def on_apply_success(result: object) -> None:
            changed = bool(getattr(result, "changed", True))
            if changed:
                message = self.context.tr("ui.b.mods.apply_success")
            else:
                message = self._tr_fallback(
                    "ui.b.mods.apply_unchanged",
                    "当前加载顺序与游戏一致，无需重复写入。",
                )
            self.context.notice.emit(message)

        return self.context.run_job(
            "ui.mods.apply",
            work,
            on_success=on_apply_success,
            mutating=True,
        )

    def clear_active(self) -> None:
        """经确认后清空纯内存 draft，不写 options。"""
        if not self._state.active.draft_entries:
            return
        if not self._confirm(
            "ui.b.mods.clear_title",
            "ui.b.mods.clear_body",
            "ui.b.mods.clear_confirm",
        ):
            return
        try:
            self.context.facade.set_draft_tokens(
                (),
                expected_revision=self._state.revision,
            )
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()
        self.context.notice.emit(self.context.tr("ui.b.mods.clear_success"))

    def _update_catalogue_tabs(self) -> None:
        current_index = self.source_tabs.currentIndex()
        current = (
            self.source_tabs.tabData(current_index) if current_index >= 0 else _SOURCE_ALL
        ) or _SOURCE_ALL
        self.source_tabs.blockSignals(True)
        while self.source_tabs.count():
            self.source_tabs.removeTab(0)
        counts = {
            _SOURCE_ALL: len(self._records),
            ModSource.LOCAL.value: sum(
                record.ref.source is ModSource.LOCAL for record in self._records
            ),
            ModSource.WORKSHOP.value: sum(
                record.ref.source is ModSource.WORKSHOP for record in self._records
            ),
        }
        tr = self.context.tr
        self.source_tabs.addTab(tr("ui.b.mods.tab_all", count=counts[_SOURCE_ALL]))
        self.source_tabs.setTabData(0, _SOURCE_ALL)
        self.source_tabs.addTab(tr("ui.b.mods.tab_local", count=counts[ModSource.LOCAL.value]))
        self.source_tabs.setTabData(1, ModSource.LOCAL.value)
        self.source_tabs.addTab(
            tr("ui.b.mods.tab_workshop", count=counts[ModSource.WORKSHOP.value])
        )
        self.source_tabs.setTabData(2, ModSource.WORKSHOP.value)
        for index in range(self.source_tabs.count()):
            if self.source_tabs.tabData(index) == current:
                self.source_tabs.setCurrentIndex(index)
                break
        self.source_tabs.blockSignals(False)
        self.catalogue_count.setText(tr("ui.b.mods.loaded_count", count=len(self._records)))

    def _apply_filter(self, *_args: object) -> None:
        selected = self.catalogue_view.selected_ref()
        tab_data = self.source_tabs.tabData(self.source_tabs.currentIndex())
        source_filter = str(tab_data) if tab_data is not None else _SOURCE_ALL
        records = self._records
        if source_filter != _SOURCE_ALL:
            records = tuple(
                record for record in records if record.ref.source.value == source_filter
            )
        records = CatalogueService.search(
            records,
            self.search_bar.text(),
            conflict_severities=self._conflict_severity_map(),
        )
        sort_key = str(self.sort_combo.currentData() or _SORT_NAME)
        size_lookup = {
            record.ref: self.catalogue_view.model_impl.data(
                self.catalogue_view.model_impl.index(
                    self.catalogue_view.model_impl.row_for_ref(record.ref), 0
                ),
                ModListRole.SIZE_BYTES,
            )
            for record in records
        }
        records = self._sort_records(records, sort_key, size_lookup=size_lookup)
        self.catalogue_view.set_records(records)
        if selected is not None:
            self.catalogue_view.select_ref(selected)

    @staticmethod
    def _sort_records(
        records: Sequence[ModRecord],
        sort_key: str,
        *,
        size_lookup: dict[ModRef, object] | None = None,
    ) -> tuple[ModRecord, ...]:
        if sort_key == _SORT_SOURCE:
            return tuple(
                sorted(
                    records,
                    key=lambda record: (
                        record.ref.source.value,
                        record.display_name.casefold(),
                        record.ref.mod_id.casefold(),
                    ),
                )
            )
        if sort_key == _SORT_ID:
            return tuple(
                sorted(
                    records,
                    key=lambda record: (
                        record.ref.mod_id.casefold(),
                        record.display_name.casefold(),
                    ),
                )
            )
        if sort_key == _SORT_UPDATED:
            return tuple(
                sorted(
                    records,
                    key=lambda record: (
                        -(
                            record.workshop_meta.time_updated
                            if record.workshop_meta is not None
                            else 0
                        ),
                        record.display_name.casefold(),
                    ),
                )
            )
        if sort_key == _SORT_SIZE:
            lookup = size_lookup or {}

            def size_of(rec: ModRecord) -> int:
                val = lookup.get(rec.ref)
                if isinstance(val, int) and not isinstance(val, bool):
                    return val
                if rec.workshop_meta is not None and rec.workshop_meta.size_bytes > 0:
                    return rec.workshop_meta.size_bytes
                return -1

            return tuple(
                sorted(
                    records,
                    key=lambda record: (-size_of(record), record.display_name.casefold()),
                )
            )
        return tuple(
            sorted(
                records,
                key=lambda record: (
                    record.display_name.casefold(),
                    record.ref.mod_id.casefold(),
                ),
            )
        )

    def _conflict_severity_map(self) -> dict[ModRef, ConflictSeverity]:
        state = self._state.conflicts
        if state.status != "ready" or state.stale:
            return {}
        rank = {
            ConflictSeverity.LOW: 0,
            ConflictSeverity.MEDIUM: 1,
            ConflictSeverity.HIGH: 2,
            ConflictSeverity.CRITICAL: 3,
        }
        result: dict[ModRef, ConflictSeverity] = {}
        for conflict in state.conflicts:
            for ref in (conflict.winner, *conflict.losers):
                current = result.get(ref)
                if current is None or rank[conflict.severity] > rank[current]:
                    result[ref] = conflict.severity
        return result

    def _activate_record(self, value: object) -> None:
        if not isinstance(value, ModRecord):
            return
        try:
            active_refs = self._state.active.all_draft_refs
        except ValueError:
            active_refs = self._state.active.draft_refs
        if value.ref in active_refs:
            self.context.notice.emit(self.context.tr("ui.b.mods.already_active"))
            return
        plan = self.context.facade.plan_dependencies((*active_refs, value.ref))
        if plan.added_refs and not self._confirm(
            "ui.b.mods.dependency_title",
            "ui.b.mods.dependency_body",
            "ui.b.mods.dependency_confirm",
            refs=", ".join(str(ref) for ref in plan.added_refs),
        ):
            return
        try:
            self.context.facade.activate_with_dependencies(
                value.ref,
                expected_revision=self._state.revision,
            )
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()
        self.active_view.select_ref(value.ref)

    def _add_selected_catalogue_record(self) -> None:
        selected = self.catalogue_view.selected_ref()
        record = self._record_for_ref(selected)
        if record is not None:
            self._activate_record(record)

    def _remove_selected_active_ref(self) -> None:
        selected = self.active_view.selected_ref()
        if selected is not None:
            self._remove_ref(selected)

    def on_process_status_changed(self, _status: object) -> None:
        """进程状态变更后只轻量刷新写锁按钮，不重载整个列表。"""
        self._state = self.context.state
        self._update_banners()
        self._update_controls()

    def _catalogue_selection_changed(self, value: object) -> None:
        if isinstance(value, ModRecord):
            if not self._state_refreshing:
                self._selection_source = "catalogue"
            self._set_detail_record(value)
        elif value is None:
            if not self._state_refreshing:
                self._selection_source = None
            self._set_detail_record(None)
        self._update_banners()
        self._update_controls()
        self._refresh_summary_strip()

    def _active_selection_changed(self, value: object) -> None:
        if isinstance(value, ActiveEntry):
            record = value.record
        elif isinstance(value, ModRecord):
            record = value
        else:
            record = None
        if not self._state_refreshing:
            self._selection_source = "active" if record is not None else None
        self._set_detail_record(record)
        self._update_banners()
        self._update_controls()
        self._refresh_summary_strip()

    def _remove_ref(self, value: object) -> None:
        if not isinstance(value, ModRef):
            return
        try:
            self.context.facade.remove_mod(
                value,
                expected_revision=self._state.revision,
            )
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()

    def _move_rows(self, source_row: int, destination_row: int) -> None:
        try:
            refs = list(self._state.active.all_draft_refs)
        except ValueError as exc:
            self.context.error.emit(str(exc))
            return
        if source_row == destination_row:
            return
        ref = refs.pop(source_row)
        refs.insert(max(0, min(destination_row, len(refs))), ref)
        self._replace_order(tuple(refs))

    def _order_changed(self, value: object) -> None:
        refs = tuple(item for item in cast(Sequence[object], value) if isinstance(item, ModRef))
        self._replace_order(refs)

    def _replace_order(self, refs: tuple[ModRef, ...]) -> None:
        try:
            self.context.facade.reorder_draft(
                refs,
                expected_revision=self._state.revision,
            )
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()

    def _sort_draft(self) -> None:
        before_refs = tuple(entry.ref for entry in self._state.active.draft_entries)
        try:
            state = self.context.facade.sort_draft(
                expected_revision=self._state.revision,
            )
        except Exception as exc:
            self.context.error.emit(str(exc))
            return
        self.context.sync_state()
        analysis = state.active.dependencies
        if state.active.missing_entries or (
            analysis is not None and (analysis.missing or analysis.cycles)
        ):
            self.context.error.emit(self.context.tr("ui.b.mods.sort_blocked"))
            if analysis is not None and analysis.cycles:
                first_cycle = analysis.cycles[0].cycle
                if first_cycle:
                    self.active_view.select_ref(first_cycle[0])
            return
        after_refs = tuple(entry.ref for entry in state.active.draft_entries)
        if after_refs == before_refs:
            self.context.notice.emit(
                self._tr_fallback(
                    "ui.b.mods.sort_unchanged",
                    "当前激活模组无依赖关系或顺序已满足要求，无需调整。",
                )
            )
            return
        moved_count = sum(
            1 for before, after in zip(before_refs, after_refs, strict=False) if before != after
        )
        reordered = self.context.tr("ui.b.mods.sort_reordered", count=moved_count)
        if reordered == "ui.b.mods.sort_reordered":
            reordered = f"已按依赖关系调整加载顺序（共变动 {moved_count} 项）。"
        self.context.notice.emit(reordered)

    def _open_conflicts(self) -> None:
        self.context.request_navigation("conflicts")

    def _navigate_conflicts(self, ref: object) -> None:
        if isinstance(ref, ModRef):
            self.context.request_navigation("conflicts", ref)

    def _show_context_menu(self, source_view: ModListView, position: QPoint) -> None:
        index = source_view.indexAt(position)
        if not index.isValid():
            return
        source_view.setCurrentIndex(index)
        ref = source_view.selected_ref()
        if ref is None:
            return
        menu = self.create_context_menu(ref)
        menu.exec(source_view.viewport().mapToGlobal(position))

    def create_context_menu(self, ref: ModRef) -> QMenu:
        """构造当前来源可用的右键菜单，供页面交互和无头测试复用。"""
        record = self._record_for_ref(ref)
        menu = QMenu(self)
        menu.setObjectName("modContextMenu")
        tr = self.context.tr

        open_folder = QAction(
            self.context.icon("fa5s.folder-open"),
            tr("ui.b.mods.open_folder"),
            menu,
        )
        open_folder.setObjectName("openModFolderAction")
        open_folder.setEnabled(record is not None)
        open_folder.triggered.connect(
            lambda _checked=False, value=record: self._open_record_folder(value)
        )
        menu.addAction(open_folder)

        workshop_id = resolve_workshop_id(record)
        if workshop_id is None and ref.source is ModSource.WORKSHOP and ref.mod_id.isdigit():
            workshop_id = ref.mod_id
        steam = QAction(
            self.context.icon("fa5b.steam"),
            tr("ui.b.mods.open_steam"),
            menu,
        )
        steam.setObjectName("openWorkshopSteamAction")
        browser = QAction(
            self.context.icon("fa5s.external-link-alt"),
            tr("ui.b.mods.open_browser"),
            menu,
        )
        browser.setObjectName("openWorkshopBrowserAction")
        steam.setEnabled(workshop_id is not None)
        browser.setEnabled(workshop_id is not None)
        steam.triggered.connect(
            lambda _checked=False, value=workshop_id: self._open_workshop(
                value,
                steam=True,
            )
        )
        browser.triggered.connect(
            lambda _checked=False, value=workshop_id: self._open_workshop(
                value,
                steam=False,
            )
        )
        menu.addAction(steam)
        menu.addAction(browser)
        menu.addSeparator()

        copy_id = QAction(tr("ui.b.mods.copy_id"), menu)
        copy_id.setObjectName("copyModIdAction")
        copy_token = QAction(tr("ui.b.mods.copy_token"), menu)
        copy_token.setObjectName("copyModTokenAction")
        copy_id.triggered.connect(lambda _checked=False: self._copy_text(ref.mod_id))
        copy_token.triggered.connect(
            lambda _checked=False: self._copy_text(self._options_token_for_ref(ref))
        )
        menu.addAction(copy_id)
        menu.addAction(copy_token)
        menu.addSeparator()

        view_files = QAction(tr("ui.b.mods.view_files"), menu)
        view_files.setObjectName("viewModFilesAction")
        view_files.setEnabled(record is not None)
        view_files.triggered.connect(
            lambda _checked=False, value=record: self._open_record_folder(value)
        )
        conflicts = QAction(tr("ui.b.mods.view_conflicts"), menu)
        conflicts.setObjectName("viewModConflictsAction")
        conflicts.triggered.connect(lambda _checked=False: self._navigate_conflicts(ref))
        menu.addAction(view_files)
        menu.addAction(conflicts)
        return menu

    def _update_preset_combo(self, presets: tuple[PresetRecord, ...]) -> None:
        current = self._last_preset_name or self.preset_combo.currentData()
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()
        self.preset_combo.addItem(self.context.tr("ui.b.mods.select_preset"), None)
        for preset in presets:
            self.preset_combo.addItem(preset.name, preset.name)
        if current is not None:
            index = self.preset_combo.findData(current)
            if index >= 0:
                self.preset_combo.setCurrentIndex(index)
        self.preset_combo.blockSignals(False)

    def selected_preset_name(self) -> str | None:
        """返回当前激活栏选中的预设名称，未选中时为 None。"""
        return self._selected_preset_name()

    def _selected_preset_name(self) -> str | None:
        value = self.preset_combo.currentData()
        return str(value) if value is not None else None

    def _preset_selected(self, _index: int) -> None:
        name = self._selected_preset_name()
        if name is None:
            self._last_preset_name = None
            self._update_controls()
            return
        if self._state.active.dirty and not self._confirm(
            "ui.b.mods.replace_title",
            "ui.b.mods.replace_body",
            "ui.b.mods.replace_confirm",
        ):
            self._restore_preset_combo()
            return
        previous = self._last_preset_name
        facade = self.context.facade
        expected_revision = self._state.revision

        def success(_state: WorkbenchState) -> None:
            self._last_preset_name = name
            self._update_controls()
            self.context.notice.emit(self.context.tr("ui.b.mods.preset_loaded", name=name))

        def failure(message: str) -> None:
            del message
            self._last_preset_name = previous
            self._restore_preset_combo()

        accepted = self.context.run_job(
            "ui.mods.preset.load",
            lambda _job: facade.load_preset_draft(
                name,
                expected_revision=expected_revision,
            ),
            on_success=success,
            on_error=failure,
        )
        if not accepted:
            self._restore_preset_combo()

    def _restore_preset_combo(self) -> None:
        self.preset_combo.blockSignals(True)
        index = (
            self.preset_combo.findData(self._last_preset_name)
            if self._last_preset_name is not None
            else 0
        )
        self.preset_combo.setCurrentIndex(index if index >= 0 else 0)
        self.preset_combo.blockSignals(False)

    def _save_selected_preset(self) -> None:
        name = self._selected_preset_name()
        if name is None:
            self._save_preset_as()
            return
        if not self._confirm(
            "ui.b.mods.overwrite_preset_title",
            "ui.b.mods.overwrite_preset_body",
            "ui.b.mods.overwrite_preset_confirm",
            name=name,
        ):
            return
        self._submit_save_preset(name, overwrite=True)

    def _save_preset_as(self) -> None:
        suggested = self._selected_preset_name() or self.context.tr("ui.b.mods.new_preset_default")
        name = self._get_text("ui.b.mods.save_as_title", "ui.b.mods.name_label", suggested)
        if name is None:
            return
        name = name.strip()
        if not name:
            self.context.notice.emit(self.context.tr("ui.b.mods.name_required"))
            return
        overwrite = any(preset.name.casefold() == name.casefold() for preset in self._state.presets)
        if overwrite and not self._confirm(
            "ui.b.mods.overwrite_preset_title",
            "ui.b.mods.overwrite_preset_body",
            "ui.b.mods.overwrite_preset_confirm",
            name=name,
        ):
            return
        self._submit_save_preset(name, overwrite=overwrite)

    def _submit_save_preset(self, name: str, *, overwrite: bool) -> None:
        facade = self.context.facade
        expected_revision = self._state.revision

        def work(_job: object) -> PresetRecord:
            return facade.save_current_preset(
                name,
                overwrite=overwrite,
                expected_revision=expected_revision,
            )

        accepted = self.context.run_job(
            "ui.mods.preset.save",
            work,
            on_success=lambda preset: self._preset_saved(preset.name),
            mutating=True,
        )
        if accepted:
            self._update_controls()

    def _preset_saved(self, name: str) -> None:
        self._last_preset_name = name
        self._update_preset_combo(self._state.presets)
        self.context.notice.emit(self.context.tr("ui.b.mods.preset_saved", name=name))

    def _delete_selected_preset(self) -> None:
        name = self._selected_preset_name()
        if name is None:
            return
        if not self._confirm(
            "ui.b.mods.delete_preset_title",
            "ui.b.mods.delete_preset_body",
            "ui.b.mods.delete_preset_confirm",
            name=name,
        ):
            return
        facade = self.context.facade
        expected_revision = self._state.revision
        accepted = self.context.run_job(
            "ui.mods.preset.delete",
            lambda _job: facade.delete_preset(
                name,
                expected_revision=expected_revision,
            ),
            on_success=lambda _preset: self._preset_deleted(name),
            mutating=True,
        )
        if accepted:
            self._update_controls()

    def _preset_deleted(self, name: str) -> None:
        self._last_preset_name = None
        self._update_preset_combo(self._state.presets)
        self.context.notice.emit(self.context.tr("ui.b.mods.preset_deleted", name=name))

    def _import_mod_from_archive(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            self._tr_fallback("ui.b.mods.import_archive_title", "选择模组压缩包"),
            str(Path.home()),
            self._tr_fallback(
                "ui.b.mods.import_archive_filter",
                "模组压缩包 (*.zip *.7z *.rar *.tar *.tar.gz *.tgz);;所有文件 (*.*)",
            ),
        )
        if selected:
            self._open_import_path(Path(selected))

    def _import_mod_from_folder(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self,
            self._tr_fallback("ui.b.mods.import_folder_title", "选择本地模组文件夹"),
            str(Path.home()),
        )
        if selected:
            self._open_import_path(Path(selected))

    def _open_import_path(self, source: Path) -> QDialog | None:
        window = self.window()
        open_import = getattr(window, "open_import", None)
        if window is not self and callable(open_import):
            return cast(QDialog, open_import(source))
        dialog = ImportDialog(self.context, source, self)
        dialog.setModal(False)
        dialog.finished.connect(lambda _result, current=dialog: self._discard_import(current))
        self._import_dialogs.append(dialog)
        dialog.show()
        return dialog

    def _discard_import(self, dialog: QDialog) -> None:
        if dialog in self._import_dialogs:
            self._import_dialogs.remove(dialog)

    def _open_shortcut_dialog(self) -> None:
        name = self._selected_preset_name()
        if name is None:
            self.context.notice.emit(self.context.tr("ui.b.mods.select_preset_first"))
            return
        dialog = ShortcutDialog(self.context, name, self)
        dialog.finished.connect(lambda _result, current=dialog: self._discard_shortcut(current))
        self._shortcut_dialogs.append(dialog)
        dialog.show()

    def _discard_shortcut(self, dialog: ShortcutDialog) -> None:
        if dialog in self._shortcut_dialogs:
            self._shortcut_dialogs.remove(dialog)

    def _update_controls(self) -> None:
        ready = self._state.active.status == "ready"
        has_draft = bool(self._state.active.draft_entries)
        preset = self._selected_preset_name()
        can_import = not self._busy and not self._process_running()
        self.save_preset_button.setEnabled(ready and has_draft and not self._busy)
        self.save_as_action.setEnabled(ready and not self._busy)
        self.import_mod_menu.setEnabled(can_import)
        self.import_archive_action.setEnabled(can_import)
        self.import_folder_action.setEnabled(can_import)
        self.delete_preset_action.setEnabled(preset is not None and not self._busy)
        self.shortcut_action.setEnabled(preset is not None and not self._busy)
        self.sort_draft_button.setEnabled(has_draft and not self._busy)
        self.clear_action.setEnabled(has_draft and not self._busy)
        self.apply_button.setEnabled(self._can_apply())
        self.thumbnail_checkbox.setEnabled(not self._busy)
        self.grid_view_button.setEnabled(not self._busy)
        self.list_view_button.setEnabled(not self._busy)

    def _thumbnail_toggled(self, checked: bool) -> None:
        if self._setting_thumbnails or self._busy:
            return
        facade = self.context.facade
        expected_revision = self._state.revision
        current_ui = self._state.config.ui

        def work(_job: object) -> WorkbenchState:
            return facade.update_settings(
                ui=replace(current_ui, show_thumbnails=checked),
                expected_revision=expected_revision,
            )

        accepted = self.context.run_job(
            "ui.mods.thumbnails",
            work,
            on_error=lambda _message: self._restore_thumbnail_checkbox(),
            mutating=True,
        )
        if not accepted:
            self._restore_thumbnail_checkbox()

    def _restore_thumbnail_checkbox(self) -> None:
        self._setting_thumbnails = True
        self.thumbnail_checkbox.setChecked(self._state.config.ui.show_thumbnails)
        self._setting_thumbnails = False

    def _busy_changed(self, busy: bool) -> None:
        self._busy = busy
        self._update_controls()

    def _can_apply(self) -> bool:
        return (
            self._state.active.status == "ready" and not self._busy and not self._process_running()
        )

    def _process_running(self) -> bool:
        status = self._state.process_status
        return bool(status is not None and status.blocks_writes)

    def _update_banners(self) -> None:
        tr = self.context.tr
        duplicates = tuple(
            dict.fromkeys(
                (
                    *self._state.active.duplicate_saved_tokens,
                    *self._state.active.duplicate_draft_tokens,
                )
            )
        )
        self._set_banner(
            self.duplicate_banner,
            tr("ui.b.mods.duplicate_warning", tokens=", ".join(duplicates)),
            bool(duplicates),
        )

        invalid = self._selected_record is not None and not self._selected_record.folder_name_valid
        invalid_text = ""
        if invalid and self._selected_record is not None:
            suggestion = suggest_valid_mod_folder_name(self._selected_record.display_name)
            invalid_text = tr(
                "ui.b.mods.invalid_folder_warning",
                folder=self._selected_record.folder_path.name,
                suggestion=suggestion,
            )
        self._set_banner(self.invalid_folder_banner, invalid_text, invalid)

        overlap = self._has_overlap_pair()
        self._set_banner(
            self.overlap_banner,
            tr("ui.b.mods.overlap_warning"),
            overlap,
        )
        analysis = self._state.active.dependencies
        cycle_text = ""
        if analysis is not None and analysis.cycles:
            refs = ", ".join(str(ref) for issue in analysis.cycles for ref in issue.cycle)
            cycle_text = tr("ui.b.mods.cycle_warning", refs=refs)
        self._set_banner(self.cycle_banner, cycle_text, bool(cycle_text))

        # 写锁提示统一由主窗口顶部单一条幅显示，页面内不再重复弹出
        self._set_banner(self.process_banner, "", False)
        dirty = self._state.active.dirty
        self.dirty_badge.setText(tr("ui.b.mods.dirty" if dirty else "ui.b.mods.saved"))
        self.dirty_badge.setProperty("severity", "warning" if dirty else "ok")
        style = self.dirty_badge.style()
        style.unpolish(self.dirty_badge)
        style.polish(self.dirty_badge)
        self.dirty_badge.setVisible(True)
        self._refresh_catalogue_diagnostics()

    def _toggle_catalogue_diag(self) -> None:
        self._diag_expanded = not self._diag_expanded
        self.catalogue_diag_list.setVisible(self._diag_expanded)
        self._refresh_catalogue_diagnostics()

    def _diag_code_label(self, code: str) -> str:
        mapping = {
            "invalid-mod-info": "ui.b.mods.diag_code_invalid_info",
            "missing-mod-info": "ui.b.mods.diag_code_missing_info",
            "nested-mod-folder": "ui.b.mods.diag_code_nested",
            "workshop-orphaned-folder": "ui.b.mods.diag_code_orphaned",
            "invalid-local-folder-name": "ui.b.mods.diag_code_invalid_dir",
            "invalid-workshop-folder-name": "ui.b.mods.diag_code_invalid_dir",
            "mod-info-warning": "ui.b.mods.diag_code_warning",
            "shadowed-by-workshop": "ui.b.mods.diag_code_shadowed",
            "duplicate-engine-id": "ui.b.mods.diag_code_duplicate",
        }
        key = mapping.get(code)
        if key is not None:
            translated = self.context.tr(key)
            if translated != key:
                return translated
        return code

    def _refresh_catalogue_diagnostics(self) -> None:
        diagnostics: tuple[CatalogueDiagnostic, ...] = self._state.catalogue.diagnostics
        if not diagnostics:
            self.catalogue_diag_container.hide()
            self.catalogue_diag_list.clear()
            return
        self.catalogue_diag_container.show()
        arrow = "▼" if self._diag_expanded else "▶"
        text = self.context.tr("ui.b.mods.diag_banner_title", count=len(diagnostics))
        if text == "ui.b.mods.diag_banner_title":
            text = f"异常/跳过目录 ({len(diagnostics)})"
        self.catalogue_diag_toggle.setText(f"{arrow} {text}")
        self.catalogue_diag_list.setVisible(self._diag_expanded)
        self.catalogue_diag_list.clear()
        if not self._diag_expanded:
            return
        open_label = self._tr_fallback("ui.b.mods.open_dir", "打开目录")
        for diag in diagnostics:
            item = QListWidgetItem()
            row_widget = QWidget(self.catalogue_diag_list)
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(6, 4, 6, 4)
            row_layout.setSpacing(8)
            tag_label = QLabel(self._diag_code_label(diag.code), row_widget)
            tag_label.setObjectName("Badge")
            tag_label.setProperty("severity", "warning")
            folder_name = diag.path.name if diag.path.name else str(diag.path)
            msg_label = QLabel(f"[{folder_name}] {diag.message}", row_widget)
            msg_label.setWordWrap(True)
            open_btn = QPushButton(open_label, row_widget)
            open_btn.setObjectName("catalogueDiagOpenButton")
            target_dir = diag.path if diag.path.is_dir() else diag.path.parent
            open_btn.clicked.connect(
                lambda _checked=False, target=target_dir: self.context.open_directory(target)
            )
            row_layout.addWidget(tag_label)
            row_layout.addWidget(msg_label, 1)
            row_layout.addWidget(open_btn)
            row_widget.adjustSize()
            hint = row_widget.sizeHint()
            hint.setHeight(max(hint.height(), 36))
            item.setSizeHint(hint)
            self.catalogue_diag_list.addItem(item)
            self.catalogue_diag_list.setItemWidget(item, row_widget)

    def _has_overlap_pair(self) -> bool:
        conflict_state = self._state.conflicts
        if conflict_state.status != "ready" or conflict_state.stale:
            return False
        for conflict in conflict_state.conflicts:
            if "高重叠双份" not in conflict.reason and "高重叠" not in conflict.reason:
                continue
            refs = (conflict.winner, *conflict.losers)
            sources = {ref.source for ref in refs}
            if ModSource.LOCAL in sources and ModSource.WORKSHOP in sources:
                return True
        return False

    @staticmethod
    def _has_dependency_problem(analysis: DependencyAnalysis | None) -> bool:
        return bool(
            analysis is not None and (analysis.missing or analysis.inverted or analysis.cycles)
        )

    def _set_banner(self, banner: QLabel, text: str, visible: bool) -> None:
        banner.setText(text)
        banner.setVisible(visible)

    def _restyle_banners(self) -> None:
        for banner in (
            self.process_banner,
            self.duplicate_banner,
            self.invalid_folder_banner,
            self.overlap_banner,
            self.cycle_banner,
        ):
            severity = str(banner.property("severity"))
            self._style_banner(banner, severity)
        tokens = self.context.tokens
        self.catalogue_diag_container.setStyleSheet(
            "QFrame#catalogueDiagBanner {"
            f"background: {tokens.high_soft};"
            f"border-left: 3px solid {tokens.status_high};"
            "border-radius: 6px;"
            "}"
        )
        self.catalogue_diag_toggle.setStyleSheet(
            "QPushButton#catalogueDiagToggle {"
            f"color: {tokens.status_high}; font-weight: 600; text-align: left;"
            "border: none; background: transparent;"
            "}"
        )
        self._update_banners()

    def _record_for_ref(self, ref: ModRef | None) -> ModRecord | None:
        if ref is None:
            return None
        return next((record for record in self._records if record.ref == ref), None)

    def _options_token_for_ref(self, ref: ModRef) -> str:
        active_entry = next(
            (entry for entry in self._state.active.draft_entries if entry.ref == ref),
            None,
        )
        if active_entry is not None:
            return active_entry.token
        record = self._record_for_ref(ref)
        patch_id = record.patch_ids[-1] if record is not None and record.patch_ids else 0
        return ref.options_token(patch_id)

    def _open_record_folder(self, record: ModRecord | None) -> None:
        if record is None:
            return
        self.context.open_directory(record.folder_path)

    def _open_workshop(self, workshop_id: str | None, *, steam: bool) -> None:
        if workshop_id is None:
            return
        self.context.open_workshop(workshop_id, prefer_steam=steam)

    def _copy_text(self, text: str) -> None:
        QApplication.clipboard().setText(text)
        self.context.notice.emit(self.context.tr("ui.b.mods.copied"))

    def _selected_ref(self) -> ModRef | None:
        if self._selection_source == "active":
            return self.active_view.selected_ref()
        if self._selection_source == "catalogue":
            return self.catalogue_view.selected_ref()
        return None

    def _select_ref(self, ref: ModRef) -> None:
        if self.active_view.select_ref(ref):
            self._selection_source = "active"
        elif self.catalogue_view.select_ref(ref):
            self._selection_source = "catalogue"
        record = self._record_for_ref(ref)
        self._set_detail_record(record)
        self._update_banners()
        self._refresh_summary_strip()

    def _set_detail_record(self, record: ModRecord | None) -> None:
        if self._state_refreshing:
            self._selected_record = record
            return
        ref = record.ref if record is not None else None
        if self._detail_ref == ref and self._selected_record == record:
            return
        self._detail_ref = ref
        self._selected_record = record
        self.detail_drawer.set_record(record)
        self._refresh_summary_strip()

    def _tr_fallback(self, key: str, fallback: str) -> str:
        text = self.context.tr(key)
        return fallback if text == key else text

    def _confirm(
        self,
        title_key: str,
        body_key: str,
        confirm_key: str,
        **values: Any,
    ) -> bool:
        tr = self.context.tr
        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr(title_key),
            tr(body_key, **values),
            parent=self,
        )
        accept = box.addButton(tr(confirm_key), QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(tr("ui.b.common.cancel"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is accept

    def _get_text(self, title_key: str, label_key: str, value: str) -> str | None:
        dialog = QInputDialog(self)
        dialog.setWindowTitle(self.context.tr(title_key))
        dialog.setLabelText(self.context.tr(label_key))
        dialog.setTextValue(value)
        dialog.setOkButtonText(self.context.tr("ui.b.common.ok"))
        dialog.setCancelButtonText(self.context.tr("ui.b.common.cancel"))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.textValue()
