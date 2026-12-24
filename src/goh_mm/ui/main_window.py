"""GOH Mod Workbench 主窗口与全局生命周期。"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

import qtawesome as qta
from PySide6.QtCore import QRect, QSize, Qt, QTimer
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QKeySequence,
    QMoveEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from goh_mm.application.state import WorkbenchState
from goh_mm.core.models import LauncherSettings, ModSource, ProcessStatus
from goh_mm.core.resource_paths import resource_path
from goh_mm.core.windows_security import (
    ProcessIntegrity,
    build_icacls_fix_command,
    get_process_integrity_level,
)
from goh_mm.ui.dialogs.import_dialog import ImportDialog
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.dialogs.share_code_dialog import ShareCodeDialog
from goh_mm.ui.dialogs.sponsor_dialog import SponsorDialog

if TYPE_CHECKING:
    from goh_mm.ui.context import UiContext

PAGE_KEYS = ("mods", "conflicts", "saves", "diagnostics")
UnsavedChoice = Callable[[], str]
LaunchChoice = Callable[[], str]


class PageProtocol(Protocol):
    def set_state(self, state: WorkbenchState) -> None: ...

    def retranslate_ui(self) -> None: ...

    def on_activated(self) -> None: ...

    def handle_navigation(self, payload: object) -> None: ...


class ModsPageProtocol(PageProtocol, Protocol):
    def focus_search(self) -> None: ...

    def focus_active(self) -> None: ...

    def apply_active(self) -> None: ...

    def clear_active(self) -> None: ...


class ToastProtocol(Protocol):
    def show_message(
        self,
        text: str,
        *,
        error: bool = False,
        duration_ms: int = 4000,
    ) -> None: ...


PageFactory = Callable[["UiContext", QWidget | None], QWidget]
SettingsFactory = Callable[["UiContext", QWidget | None], SettingsDialog]
ImportFactory = Callable[["UiContext", Path, QWidget | None], QDialog]
ShareFactory = Callable[["UiContext", str | None, QWidget | None], QDialog]
SponsorFactory = Callable[["UiContext", QWidget | None], QDialog]
ToastFactory = Callable[[QWidget | None], ToastProtocol]


def _brand_icon() -> QIcon:
    path = resource_path("assets", "icons", "app.svg")
    return QIcon(str(path)) if path.is_file() else QIcon()


def _default_page_factories() -> dict[str, PageFactory]:
    """延迟导入真实并行组件，避免构造时发生扫描或隐藏副作用。"""
    from goh_mm.ui.pages.conflicts_page import ConflictsPage
    from goh_mm.ui.pages.diagnostics_page import DiagnosticsPage
    from goh_mm.ui.pages.mods_page import ModsPage
    from goh_mm.ui.pages.saves_page import SavesPage

    return {
        "mods": lambda context, parent: ModsPage(context, parent),
        "conflicts": lambda context, parent: ConflictsPage(context, parent),
        "saves": lambda context, parent: SavesPage(context, parent),
        "diagnostics": lambda context, parent: DiagnosticsPage(context, parent),
    }


class MainWindow(QMainWindow):
    """全局顶栏、导航、页面栈、状态栏和两秒进程轮询。"""

    PROCESS_POLL_INTERVAL_MS = 2000

    def __init__(
        self,
        context: UiContext,
        parent: QWidget | None = None,
        *,
        page_factories: Mapping[str, PageFactory] | None = None,
        settings_factory: SettingsFactory | None = None,
        import_factory: ImportFactory | None = None,
        share_factory: ShareFactory | None = None,
        sponsor_factory: SponsorFactory | None = None,
        toast_factory: ToastFactory | None = None,
        unsaved_choice: UnsavedChoice | None = None,
        launch_dirty_choice: LaunchChoice | None = None,
        integrity_fn: Callable[[], ProcessIntegrity] | None = None,
        update_checker: Callable[[], object] | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.page_factories = dict(page_factories or _default_page_factories())
        self.settings_factory = settings_factory or self._default_settings_factory
        self.import_factory = import_factory or self._default_import_factory
        self.share_factory = share_factory or self._default_share_factory
        self.sponsor_factory = sponsor_factory or self._default_sponsor_factory
        self.toast_factory = toast_factory or self._default_toast_factory
        self.unsaved_choice = unsaved_choice or self._ask_unsaved
        self.launch_dirty_choice = launch_dirty_choice or self._ask_launch_dirty
        self._process_integrity = (integrity_fn or get_process_integrity_level)()
        self._update_checker = update_checker
        self._startup_update_checked = False
        self._pages: dict[str, PageProtocol] = {}
        self._page_indices: dict[str, int] = {}
        self._share_dialogs: list[QDialog] = []
        self._allow_close = False
        self._pending_close = False
        self._geometry_restored = False
        self._geometry_ready = False
        self._last_process: ProcessStatus | None = None
        self._last_launcher_settings: LauncherSettings | None = None
        self._drop_active = False
        self._last_page_row = 0
        self._bg_cache_key: tuple[object, ...] | None = None
        self._bg_cache_pixmap: QPixmap | None = None
        self.setObjectName("mainWindow")
        self.setAcceptDrops(True)
        self.setMinimumSize(1180, 740)
        self.resize(1380, 860)
        self._build_ui()
        self._connect_context()
        self._install_shortcuts()
        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setObjectName("geometrySaveTimer")
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(600)
        self._geometry_save_timer.timeout.connect(self._save_window_geometry)
        self.context.start_process_polling(
            interval_ms=self.PROCESS_POLL_INTERVAL_MS,
            immediate=True,
        )
        self.retranslate_ui()
        self.set_state(context.state)
        QTimer.singleShot(0, self._startup_refresh)

    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("mainCentral")
        central.setProperty("dropActive", False)
        self.main_central = central
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)

        central_layout.addWidget(self._build_top_bar())
        self.integrity_banner = QFrame(central)
        self.integrity_banner.setObjectName("integrityBanner")
        integrity_layout = QHBoxLayout(self.integrity_banner)
        integrity_layout.setContentsMargins(16, 8, 16, 8)
        integrity_layout.setSpacing(10)
        self.integrity_label = QLabel(self.integrity_banner)
        self.integrity_label.setObjectName("integrityBannerText")
        self.integrity_label.setWordWrap(True)
        self.integrity_copy_button = QPushButton(self.integrity_banner)
        self.integrity_copy_button.setObjectName("integrityCopyFixButton")
        self.integrity_copy_button.clicked.connect(self._copy_integrity_fix_command)
        self.integrity_diag_button = QPushButton(self.integrity_banner)
        self.integrity_diag_button.setObjectName("integrityOpenDiagButton")
        self.integrity_diag_button.clicked.connect(
            lambda: self.context.request_navigation("diagnostics")
        )
        integrity_layout.addWidget(self.integrity_label, 1)
        integrity_layout.addWidget(self.integrity_copy_button)
        integrity_layout.addWidget(self.integrity_diag_button)
        self.integrity_banner.setVisible(False)
        central_layout.addWidget(self.integrity_banner)

        self.write_lock_banner = QLabel(central)
        self.write_lock_banner.setObjectName("processWriteLockBanner")
        self.write_lock_banner.setWordWrap(True)
        self.write_lock_banner.setVisible(False)
        central_layout.addWidget(self.write_lock_banner)

        self.stack = QStackedWidget(central)
        self.stack.setObjectName("pageStack")
        central_layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        status = QStatusBar(self)
        status.setObjectName("mainStatusBar")
        self.status_label = QLabel(status)
        self.status_label.setObjectName("mainStatusLabel")
        status.addWidget(self.status_label, 1)
        self.setStatusBar(status)

        self.toast = self.toast_factory(self)

        labels = {
            "mods": "nav.mods",
            "conflicts": "nav.conflicts",
            "saves": "nav.saves",
            "diagnostics": "nav.diagnostics",
        }
        icons = {
            "mods": "fa5s.cubes",
            "conflicts": "fa5s.exclamation-triangle",
            "saves": "fa5s.save",
            "diagnostics": "fa5s.stethoscope",
        }
        for key in PAGE_KEYS:
            page = self.page_factories[key](self.context, self.stack)
            index = self.stack.addWidget(page)
            self._pages[key] = cast(PageProtocol, page)
            self._page_indices[key] = index
            item = QListWidgetItem(
                qta.icon(
                    icons[key],
                    color=self.context.tokens.text_secondary,
                ),
                "",
            )
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setData(Qt.ItemDataRole.UserRole + 1, labels[key])
            item.setData(Qt.ItemDataRole.UserRole + 2, icons[key])
            self.nav.addItem(item)
        self.nav.setCurrentRow(0)

    def _build_top_bar(self) -> QWidget:
        top = QFrame(self)
        top.setObjectName("TopHeaderBar")
        top.setFixedHeight(54)
        layout = QHBoxLayout(top)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(10)
        self.top_header_layout = layout

        brand_box = QWidget(top)
        brand_layout = QHBoxLayout(brand_box)
        brand_layout.setContentsMargins(0, 0, 8, 0)
        brand_layout.setSpacing(10)

        logo = QLabel(brand_box)
        logo.setObjectName("brandIcon")
        self.brand_icon = logo
        self._refresh_brand_icon()
        brand_layout.addWidget(logo)

        brand_copy = QVBoxLayout()
        brand_copy.setContentsMargins(0, 0, 0, 0)
        brand_copy.setSpacing(0)
        self.brand_label = QLabel(brand_box)
        self.brand_label.setObjectName("SectionTitle")
        self.brand_credit = QLabel(brand_box)
        self.brand_credit.setObjectName("Secondary")
        self.brand_credit.setContentsMargins(0, 0, 0, 0)
        brand_copy.addWidget(self.brand_label)
        brand_copy.addWidget(self.brand_credit)
        brand_layout.addLayout(brand_copy)
        layout.addWidget(brand_box)

        self.nav = QListWidget(top)
        self.nav.setObjectName("mainNavigation")
        self.nav.setFlow(QListWidget.Flow.LeftToRight)
        self.nav.setWrapping(False)
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.nav.setIconSize(QSize(14, 14))
        self.nav.setFixedHeight(36)
        self.nav.setSpacing(4)
        self.nav.currentRowChanged.connect(self._navigate_index)
        layout.addWidget(self.nav)

        self.share_button = QPushButton(top)
        self.share_button.setObjectName("shareCodeButton")
        self.share_button.setIconSize(QSize(13, 13))
        self.share_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.share_button.clicked.connect(self.open_share_dialog)
        layout.addWidget(self.share_button)
        layout.addStretch(1)

        self.version_label = QLabel(top)
        self.version_label.setObjectName("Badge")
        self.version_label.setProperty("severity", "neutral")
        layout.addWidget(self.version_label)

        self.process_label = QLabel(top)
        self.process_label.setObjectName("processStatus")
        self.process_label.setProperty("severity", "neutral")
        layout.addWidget(self.process_label)

        self.launch_flags_badge = QLabel(top)
        self.launch_flags_badge.setObjectName("Badge")
        self.launch_flags_badge.setProperty("severity", "warning")
        self.launch_flags_badge.setVisible(False)
        layout.addWidget(self.launch_flags_badge)

        self.sponsor_button = QPushButton(top)
        self.sponsor_button.setObjectName("sponsorButton")
        self.sponsor_button.setIconSize(QSize(13, 13))
        self.sponsor_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sponsor_button.clicked.connect(self.open_sponsor)
        layout.addWidget(self.sponsor_button)

        self.settings_button = QToolButton(top)
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setIconSize(QSize(15, 15))
        self.settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_button.clicked.connect(self.open_settings)
        layout.addWidget(self.settings_button)

        self.theme_toggle_button = QToolButton(top)
        self.theme_toggle_button.setObjectName("themeToggleButton")
        self.theme_toggle_button.setIconSize(QSize(15, 15))
        self.theme_toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.theme_toggle_button.clicked.connect(self._toggle_theme)
        layout.addWidget(self.theme_toggle_button)

        split_group = QWidget(top)
        split_layout = QHBoxLayout(split_group)
        split_layout.setContentsMargins(0, 0, 0, 0)
        split_layout.setSpacing(0)

        self.launch_button = QPushButton(split_group)
        self.launch_button.setObjectName("launchButton")
        self.launch_button.setProperty("primary", True)
        self.launch_button.clicked.connect(self.launch_game)

        self.launch_menu = QMenu(self)
        self.launch_menu.setObjectName("launchOptionsMenu")
        panel = QWidget(self.launch_menu)
        panel.setMinimumWidth(300)
        form = QFormLayout(panel)
        form.setContentsMargins(12, 10, 12, 10)
        form.setSpacing(8)
        self.launch_mode_label = QLabel(panel)
        self.launch_mode_label.setObjectName("Secondary")
        self.launch_mode_combo = QComboBox(panel)
        self.launch_mode_combo.setObjectName("launchModeCombo")
        self.launch_mode_combo.addItem("", "steam")
        self.launch_mode_combo.addItem("", "exe")
        form.addRow(self.launch_mode_label, self.launch_mode_combo)

        self.launch_args_label = QLabel(panel)
        self.launch_args_label.setObjectName("Secondary")
        self.extra_args_edit = QLineEdit(panel)
        self.extra_args_edit.setObjectName("launchArgsEdit")
        form.addRow(self.launch_args_label, self.extra_args_edit)

        self.no_mods_check = QCheckBox(panel)
        self.no_mods_check.setObjectName("launchNoMods")
        form.addRow("", self.no_mods_check)
        self.safe_check = QCheckBox(panel)
        self.safe_check.setObjectName("launchSafe")
        form.addRow("", self.safe_check)

        panel_action = QWidgetAction(self.launch_menu)
        panel_action.setDefaultWidget(panel)
        self.launch_menu.addAction(panel_action)

        self.launch_menu_button = QToolButton(split_group)
        self.launch_menu_button.setObjectName("launchMenuButton")
        self.launch_menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.launch_menu_button.setMenu(self.launch_menu)

        for signal in (
            self.launch_mode_combo.currentIndexChanged,
            self.no_mods_check.toggled,
            self.safe_check.toggled,
            self.extra_args_edit.textChanged,
        ):
            signal.connect(lambda *_args: self._update_launch_flags_badge())

        split_layout.addWidget(self.launch_button)
        split_layout.addWidget(self.launch_menu_button)
        layout.addWidget(split_group)
        return top

    def _connect_context(self) -> None:
        self.context.state_changed.connect(self.set_state)
        process_signal = getattr(self.context, "process_status_changed", None)
        if process_signal is not None:
            process_signal.connect(self._on_process_status_changed)
        self.context.busy_changed.connect(self._busy_changed)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._theme_changed)
        self.context.navigate.connect(self._requested_navigation)
        self.context.notice.connect(self._show_notice)
        self.context.error.connect(self._show_error)

    def _install_shortcuts(self) -> None:
        self.refresh_shortcut = QShortcut(QKeySequence("F5"), self)
        self.refresh_shortcut.activated.connect(self.refresh_catalogue)
        self.search_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        self.search_shortcut.activated.connect(self._focus_search)
        self.load_order_shortcut = QShortcut(QKeySequence("Ctrl+L"), self)
        self.load_order_shortcut.activated.connect(self._focus_active)
        self.apply_shortcut = QShortcut(QKeySequence("Ctrl+S"), self)
        self.apply_shortcut.activated.connect(self._apply_active)
        self.clear_shortcut = QShortcut(QKeySequence("Ctrl+Shift+C"), self)
        self.clear_shortcut.activated.connect(self._clear_active)
        self.settings_shortcut = QShortcut(QKeySequence("Ctrl+,"), self)
        self.settings_shortcut.activated.connect(self.open_settings)

    def _show_developer_tools(self, enabled: bool) -> None:
        if enabled == ("developer" in self._pages):
            return
        if enabled:
            from goh_mm.ui.pages.developer_page import DeveloperPage

            page = DeveloperPage(self.context, self.stack)
            self._pages["developer"] = cast(PageProtocol, page)
            self._page_indices["developer"] = self.stack.addWidget(page)
            item = QListWidgetItem(
                qta.icon("fa5s.code", color=self.context.tokens.text_secondary),
                self.context.tr("ui.dev.title"),
            )
            item.setData(Qt.ItemDataRole.UserRole, "developer")
            item.setData(Qt.ItemDataRole.UserRole + 1, "ui.dev.title")
            item.setData(Qt.ItemDataRole.UserRole + 2, "fa5s.code")
            self.nav.addItem(item)
        else:
            index = self._page_indices.pop("developer")
            if self.nav.currentRow() == index:
                self.nav.setCurrentRow(0)
            self.nav.takeItem(index)
            widget = cast(QWidget, self._pages.pop("developer"))
            self.stack.removeWidget(widget)
            widget.deleteLater()
        self._sync_nav_metrics()

    def set_state(self, state: WorkbenchState) -> None:
        """同步冻结状态到全局控件和现有页面。"""
        if not self._geometry_restored:
            geometry = state.config.ui.window_geometry
            if geometry is not None:
                self.setGeometry(*geometry)
            self._geometry_restored = True
        config = state.config
        self._show_developer_tools(config.ui.show_developer_tools)
        self._sync_launch_controls(config.launcher)
        self._update_version_controls(state)
        self._set_process_status(state.process_status)
        self._update_status_text(state)

    def _on_process_status_changed(self, status: ProcessStatus | None) -> None:
        """进程状态变更的轻量回调，不触发全站页面重绘。"""
        self._set_process_status(status)
        mods_page = self._pages.get("mods")
        if mods_page is not None:
            handler = getattr(mods_page, "on_process_status_changed", None)
            if callable(handler):
                handler(status)

    def _update_version_controls(self, state: WorkbenchState) -> None:
        """更新版本徽章及来源路径、BuildID tooltip。"""
        self.version_label.setText(
            self.context.tr(
                "ui.d.main.version",
                version=state.catalogue.game_version or self.context.tr("common.unknown"),
            )
        )
        game_root = (
            str(state.catalogue.game_root)
            if state.catalogue.game_root is not None
            else self.context.tr("common.unknown")
        )
        build_id = state.catalogue.build_id or self.context.tr("common.unknown")
        self.version_label.setToolTip(
            self.context.tr(
                "ui.d.main.version_source_detail",
                path=game_root,
                build_id=build_id,
            )
        )

    def _sync_launch_controls(self, launcher: LauncherSettings) -> None:
        if self._last_launcher_settings == launcher:
            return
        with self._block_signals(self.launch_mode_combo):
            index = self.launch_mode_combo.findData(launcher.mode)
            if index >= 0:
                self.launch_mode_combo.setCurrentIndex(index)
        self.extra_args_edit.setText(" ".join(launcher.extra_args))
        self.no_mods_check.setChecked(launcher.safe_no_mods)
        self.safe_check.setChecked(launcher.safe_reset_cfg)
        self._last_launcher_settings = launcher
        self._update_launch_flags_badge()

    def _update_launch_flags_badge(self) -> None:
        """在顶栏右侧仅以精简芯片展示非默认启动覆盖项。"""
        flags: list[str] = []
        if str(self.launch_mode_combo.currentData()) == "exe":
            flags.append("EXE")
        if self.no_mods_check.isChecked():
            flags.append("-no_mods")
        if self.safe_check.isChecked():
            flags.append("-safe")
        if self.extra_args_edit.text().strip():
            flags.append("+args")
        if flags:
            self.launch_flags_badge.setText(" · ".join(flags))
            self.launch_flags_badge.setToolTip(
                f"{self.launch_mode_combo.currentText()} | {self.extra_args_edit.text().strip()}"
            )
            self.launch_flags_badge.setVisible(True)
        else:
            self.launch_flags_badge.setVisible(False)

    def _refresh_launch_icons(self) -> None:
        role_color = self.context.tokens.on_accent
        self.launch_button.setIcon(qta.icon("fa5s.play", color=role_color))
        self.launch_menu_button.setIcon(qta.icon("fa5s.chevron-down", color=role_color))
        heart_color = "#FB7185" if self.context.tokens.name == "tactical_dark" else "#E11D48"
        self.share_button.setIcon(
            qta.icon("fa5s.share-alt", color=self.context.tokens.text_secondary)
        )
        self.sponsor_button.setIcon(qta.icon("fa5s.heart", color=heart_color))
        self.settings_button.setIcon(qta.icon("fa5s.cog", color=self.context.tokens.text_secondary))
        self._refresh_theme_toggle_icon()

    def _refresh_theme_toggle_icon(self) -> None:
        is_dark = self.context.tokens.name == "tactical_dark"
        icon_name = "fa5s.sun" if is_dark else "fa5s.moon"
        self.theme_toggle_button.setIcon(
            qta.icon(icon_name, color=self.context.tokens.text_secondary)
        )
        tip_key = "ui.d.main.switch_to_light" if is_dark else "ui.d.main.switch_to_dark"
        tip = self.context.tr(tip_key)
        if tip == tip_key:
            tip = "切换至浅色主题" if is_dark else "切换至深色主题"
        self.theme_toggle_button.setToolTip(tip)

    def _toggle_theme(self) -> None:
        """在顶栏一键热切换暗色/浅色主题并异步持久化。"""
        target = "clean_light" if self.context.tokens.name == "tactical_dark" else "tactical_dark"
        setter = getattr(self.context, "set_theme", None)
        if callable(setter):
            setter(target)
        facade = self.context.facade
        if not self.context.busy:
            self.context.run_job(
                "window.theme",
                lambda _job: facade.update_settings(
                    ui=replace(facade.state.config.ui, theme=target),
                    expected_revision=facade.state.revision,
                ),
                mutating=True,
            )

    def _sync_nav_metrics(self) -> None:
        """按当前翻译文案与可用宽度动态计算水平导航栏尺寸，避免胶囊文字被截断或横向滚出视野。"""
        visible_count = sum(
            1 for row in range(self.nav.count()) if not self.nav.item(row).isHidden()
        )
        compact = self.width() < 1260 and visible_count >= 5
        self.brand_credit.setVisible(not compact)
        if hasattr(self, "top_header_layout"):
            self.top_header_layout.setContentsMargins(
                12 if compact else 16, 8, 12 if compact else 16, 8
            )
            self.top_header_layout.setSpacing(6 if compact else 10)
        self.nav.setSpacing(2 if compact else 4)

        nav_font = QFont(self.nav.font())
        nav_font.setPixelSize(round(self.context.tokens.body_px))
        nav_font.setWeight(QFont.Weight.DemiBold)
        metrics = QFontMetrics(nav_font)
        total_width = 12
        padding_reserve = 54 if compact else 64
        min_item_width = 68 if compact else 76
        for row in range(self.nav.count()):
            item = self.nav.item(row)
            text_width = metrics.horizontalAdvance(item.text()) if item.text() else 0
            item_width = max(min_item_width, text_width + padding_reserve)
            item.setSizeHint(QSize(item_width, 32))
            if not item.isHidden():
                total_width += item_width + self.nav.spacing()
        self.nav.setFixedWidth(max(140, total_width + 4))
        self.nav.horizontalScrollBar().setValue(0)

    def retranslate_ui(self) -> None:
        """热切换时更新现有文案、按钮和数据标签。"""
        tr = self.context.tr
        title = tr("app.title")
        subtitle = tr("app.subtitle")
        if (
            subtitle
            and subtitle.casefold() != title.casefold()
            and title.casefold() not in subtitle.casefold()
        ):
            self.setWindowTitle(f"{title} · {subtitle}")
        else:
            self.setWindowTitle(title)
        self.brand_label.setText(title)
        self.brand_credit.setText(tr("branding.credit"))
        for row in range(self.nav.count()):
            item = self.nav.item(row)
            key = item.data(Qt.ItemDataRole.UserRole + 1)
            if isinstance(key, str):
                item.setText(tr(key))
        self._sync_nav_metrics()
        self.launch_mode_label.setText(tr("ui.d.settings.launch_mode"))
        self.launch_args_label.setText(tr("launcher.options"))
        self.launch_mode_combo.setItemText(0, tr("ui.d.main.launch_steam"))
        self.launch_mode_combo.setItemText(1, tr("ui.d.main.launch_exe"))
        self.extra_args_edit.setPlaceholderText(tr("ui.d.main.launch_args"))
        self.no_mods_check.setText(tr("launcher.no_mods"))
        self.safe_check.setText(tr("launcher.safe_mode"))
        self.launch_button.setText(tr("launcher.start"))
        self.launch_menu_button.setToolTip(tr("launcher.options"))
        share_text = tr("ui.d.main.share_code")
        if share_text == "ui.d.main.share_code":
            share_text = "分享码"
        self.share_button.setText(share_text)
        share_tip = tr("ui.d.main.share_code_tip")
        if share_tip == "ui.d.main.share_code_tip":
            share_tip = "导入或导出模组加载顺序分享码"
        self.share_button.setToolTip(share_tip)
        sponsor_text = tr("ui.d.main.sponsor")
        if sponsor_text == "ui.d.main.sponsor":
            sponsor_text = "赞赏"
        self.sponsor_button.setText(sponsor_text)
        sponsor_tip = tr("ui.d.main.sponsor_tip")
        if sponsor_tip == "ui.d.main.sponsor_tip":
            sponsor_tip = "赞赏支持作者"
        self.sponsor_button.setToolTip(sponsor_tip)
        settings_tip = tr("ui.d.main.settings_tip")
        if settings_tip == "ui.d.main.settings_tip":
            settings_tip = "设置 (Ctrl+,)"
        self.settings_button.setToolTip(settings_tip)
        self._refresh_launch_icons()
        self._update_launch_flags_badge()
        self._update_version_controls(self.context.state)
        self._set_process_status(self._last_process)
        self._refresh_integrity_banner()
        self._update_status_text(self.context.state)

    def refresh_catalogue(self) -> None:
        """F5 只提交后台刷新任务。"""
        facade = self.context.facade
        self.context.run_job(
            "window.refresh",
            lambda _job: facade.refresh(),
        )

    def _startup_refresh(self) -> None:
        self.refresh_catalogue()
        if (
            not self._startup_update_checked
            and self.context.state.config.update.auto_check_on_startup
        ):
            self._startup_update_checked = True
            QTimer.singleShot(2500, self._startup_check_update)

    def _startup_check_update(self) -> None:
        if not self.context.state.config.update.auto_check_on_startup:
            return
        checker = self._update_checker or self.context.facade.check_for_updates
        self.context.run_job(
            "window.startup_update_check",
            lambda _job: checker(),
            on_success=self._on_startup_update_checked,
            on_error=lambda _msg: None,
        )

    def _on_startup_update_checked(self, result: object) -> None:
        from goh_mm.services.update_service import UpdateCheckResult

        if not isinstance(result, UpdateCheckResult) or result.status != "update_available":
            return
        ignored = self.context.state.config.update.ignored_version
        if ignored and result.latest_version == ignored:
            return
        msg = self.context.tr(
            "ui.d.main.update_available_notice",
            latest=result.latest_version or "",
        )
        if msg == "ui.d.main.update_available_notice":
            msg = (
                f"发现 GOH Mod Workbench 新版本 v{result.latest_version}，"
                "可在“设置 → 关于”查看并下载。"
            )
        self.context.notice.emit(msg)

    def _set_process_status(self, status: ProcessStatus | None) -> None:
        self._last_process = status
        running = status is not None and status.running
        if running:
            text = self.context.tr(
                "process.editor_pid"
                if status and (status.process_name or "").lower() == "call_to_arms_ed.exe"
                else "process.running_pid",
                pid=status.pid if status.pid is not None else "",
            )
            severity = "critical"
        elif status is None:
            text = self.context.tr("common.unknown")
            severity = "neutral"
        else:
            text = self.context.tr("process.idle")
            severity = "ok"
        self.process_label.setText(text)
        self.process_label.setProperty("severity", severity)
        style = self.process_label.style()
        style.unpolish(self.process_label)
        style.polish(self.process_label)
        self.write_lock_banner.setVisible(running)
        if running:
            self.write_lock_banner.setText(
                self.context.tr(
                    "process.write_locked"
                    if status is None or status.blocks_writes
                    else "process.monitor"
                )
            )
            self.write_lock_banner.setStyleSheet(
                "QLabel#processWriteLockBanner {"
                f" color: {self.context.tokens.text_primary};"
                f" background-color: {self.context.tokens.critical_soft};"
                f" border-bottom: 1px solid {self.context.tokens.status_critical};"
                f" border-left: 4px solid {self.context.tokens.status_critical};"
                " padding: 8px 16px;"
                " font-weight: 600;"
                "}"
            )
        else:
            self.write_lock_banner.clear()
            self.write_lock_banner.setStyleSheet("")
        enabled = not running and not self.context.busy
        self.launch_button.setEnabled(enabled)
        self.launch_menu_button.setEnabled(enabled)

    def _update_status_text(self, state: WorkbenchState) -> None:
        records = state.catalogue.records
        local_count = sum(record.ref.source is ModSource.LOCAL for record in records)
        workshop_count = len(records) - local_count
        active_count = len(state.active.draft_entries)
        if state.conflicts.stale:
            conflict_text = self.context.tr("ui.d.main.conflicts_stale")
        elif state.conflicts.status == "failed":
            conflict_text = self.context.tr("ui.d.main.conflicts_failed")
        elif state.conflicts.status == "ready" and state.conflicts.summary is not None:
            summary = state.conflicts.summary
            conflict_text = self.context.tr(
                "ui.d.main.conflicts",
                critical=summary.critical,
                high=summary.high,
                medium=summary.medium,
                low=summary.low,
            )
        else:
            conflict_text = self.context.tr("ui.d.main.conflicts_unanalyzed")
        dirty = self.context.tr("ui.d.main.dirty" if state.active.dirty else "ui.d.main.clean")
        self.status_label.setText(
            self.context.tr(
                "ui.d.main.status_summary",
                total=len(records),
                local=local_count,
                workshop=workshop_count,
                active=active_count,
                conflicts=conflict_text,
                dirty=dirty,
            )
        )

    def _navigate_index(self, row: int) -> None:
        if row < 0:
            return
        item = self.nav.item(row)
        page_key = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(page_key, str):
            return
        if page_key == "settings":
            QTimer.singleShot(0, self.open_settings)
            return
        self._last_page_row = row
        index = self._page_indices[page_key]
        self.stack.setCurrentIndex(index)
        page = self._pages[page_key]
        activation = page.on_activated
        activation()

    def _requested_navigation(self, page: str, payload: object) -> None:
        if page not in self._page_indices:
            return
        for row in range(self.nav.count()):
            item = self.nav.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == page:
                self.nav.setCurrentRow(row)
                break
        self._pages[page].handle_navigation(payload)

    def _theme_changed(self) -> None:
        self._bg_cache_key = None
        self._bg_cache_pixmap = None
        self._refresh_brand_icon()
        self._refresh_nav_icons()
        self._refresh_launch_icons()
        self._set_process_status(self._last_process)
        self._refresh_integrity_banner()
        self._refresh_drop_target_style()
        self.update()

    def _ensure_background_pixmap(self) -> QPixmap | None:
        bg_path = getattr(self.context, "background_image", None)
        if not isinstance(bg_path, Path) or not bg_path.is_file():
            self._bg_cache_key = None
            self._bg_cache_pixmap = None
            return None
        width = max(1, self.width())
        height = max(1, self.height())
        ratio = max(1.0, float(self.devicePixelRatioF()))
        opacity = int(getattr(self.context, "background_opacity", 78))
        blur = int(getattr(self.context, "background_blur", 4))
        tokens = self.context.tokens
        try:
            mtime_ns = bg_path.stat().st_mtime_ns
        except OSError:
            return None
        key = (
            str(bg_path),
            mtime_ns,
            width,
            height,
            round(ratio, 2),
            opacity,
            blur,
            tokens.bg_canvas,
        )
        if key == self._bg_cache_key and self._bg_cache_pixmap is not None:
            return self._bg_cache_pixmap

        source = QImage(str(bg_path))
        if source.isNull():
            self._bg_cache_key = key
            self._bg_cache_pixmap = None
            return None
        pixel_w = max(1, round(width * ratio))
        pixel_h = max(1, round(height * ratio))
        scaled = source.scaled(
            QSize(pixel_w, pixel_h),
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        if scaled.width() > pixel_w or scaled.height() > pixel_h:
            cx = max(0, (scaled.width() - pixel_w) // 2)
            cy = max(0, (scaled.height() - pixel_h) // 2)
            scaled = scaled.copy(cx, cy, pixel_w, pixel_h)

        if blur > 0:
            divisor = 1.0 + blur * 0.45
            down_w = max(16, round(pixel_w / divisor))
            down_h = max(16, round(pixel_h / divisor))
            reduced = scaled.scaled(
                QSize(down_w, down_h),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            scaled = reduced.scaled(
                QSize(pixel_w, pixel_h),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        canvas_pixmap = QPixmap(pixel_w, pixel_h)
        canvas_pixmap.fill(QColor(tokens.bg_canvas))
        painter = QPainter(canvas_pixmap)
        painter.drawImage(0, 0, scaled)
        overlay = QColor(tokens.bg_canvas)
        overlay.setAlpha(round(max(30, min(95, opacity)) * 2.55))
        painter.fillRect(0, 0, pixel_w, pixel_h, overlay)
        painter.end()
        canvas_pixmap.setDevicePixelRatio(ratio)
        self._bg_cache_key = key
        self._bg_cache_pixmap = canvas_pixmap
        return canvas_pixmap

    def paintEvent(self, event: QPaintEvent) -> None:
        bg = self._ensure_background_pixmap()
        if bg is not None:
            painter = QPainter(self)
            painter.drawPixmap(QRect(0, 0, self.width(), self.height()), bg)
            painter.end()
        super().paintEvent(event)

    def _refresh_brand_icon(self) -> None:
        icon = _brand_icon()
        if icon.isNull():
            icon = qta.icon(
                "fa5s.crosshairs",
                color=self.context.tokens.accent_primary,
            )
        self.brand_icon.setPixmap(icon.pixmap(30, 30))

    def _refresh_nav_icons(self) -> None:
        color = self.context.tokens.text_secondary
        for row in range(self.nav.count()):
            item = self.nav.item(row)
            icon_name = item.data(Qt.ItemDataRole.UserRole + 2)
            if isinstance(icon_name, str):
                item.setIcon(qta.icon(icon_name, color=color))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._geometry_ready = True

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_nav_metrics()
        self._bg_cache_key = None
        self._schedule_geometry_save()

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        self._schedule_geometry_save()

    def _schedule_geometry_save(self) -> None:
        if not self._geometry_ready or not self.isVisible():
            return
        self._geometry_save_timer.start()

    def _save_window_geometry(self) -> None:
        if not self.isVisible() or self.context.busy:
            return
        geometry = self.geometry()
        current = self.context.state.config.ui.window_geometry
        new_geometry = (
            geometry.x(),
            geometry.y(),
            geometry.width(),
            geometry.height(),
        )
        if current == new_geometry:
            return
        facade = self.context.facade

        def work(_job):
            return facade.update_window_geometry(new_geometry)

        self.context.run_job(
            "window.geometry",
            work,
            mutating=True,
        )

    def _busy_changed(self, busy: bool) -> None:
        enabled = not busy and not (self._last_process is not None and self._last_process.running)
        self.share_button.setEnabled(not busy)
        self.launch_button.setEnabled(enabled)
        self.launch_menu_button.setEnabled(enabled)

    def _mods_page_is_active(self) -> bool:
        return self.stack.currentWidget() is self._pages.get("mods")

    def _focus_search(self) -> None:
        current = self.stack.currentWidget()
        if current is self._pages.get("mods"):
            cast(ModsPageProtocol, self._pages["mods"]).focus_search()
            return
        focus_search = getattr(current, "focus_search", None)
        if callable(focus_search):
            focus_search()

    def _focus_active(self) -> None:
        if not self._mods_page_is_active():
            return
        page = cast(ModsPageProtocol, self._pages["mods"])
        page.focus_active()

    def _apply_active(self) -> None:
        if not self._mods_page_is_active():
            return
        page = cast(ModsPageProtocol, self._pages["mods"])
        page.apply_active()

    def _clear_active(self) -> None:
        if not self._mods_page_is_active():
            return
        page = cast(ModsPageProtocol, self._pages["mods"])
        page.clear_active()

    def launch_game(self) -> None:
        """游戏仅由这个显式按钮触发。"""
        if self.context.busy:
            self.context.notice.emit(self.context.tr("ui.d.main.busy"))
            return
        mode = str(self.launch_mode_combo.currentData())
        no_mods = self.no_mods_check.isChecked()
        safe = self.safe_check.isChecked()
        args = self.extra_args_edit.text()
        choice = self.launch_dirty_choice() if self.context.state.active.dirty else "direct"
        if choice == "cancel":
            return
        facade = self.context.facade

        def work(_job):
            if choice == "save":
                facade.apply_active()
            return facade.launch(
                mode=mode,
                no_mods=no_mods,
                safe=safe,
                extra_args=args,
            )

        self.context.run_job(
            "window.launch",
            work,
            mutating=choice == "save",
        )

    def open_settings(self) -> None:
        """打开设置对话框。"""
        dialog = self.settings_factory(self.context, self)
        dialog.exec()
        with self._block_signals(self.nav):
            self.nav.setCurrentRow(self._last_page_row)
        self.context.sync_state()

    def open_sponsor(self) -> int:
        """打开内置微信赞赏码弹窗。"""
        dialog = self.sponsor_factory(self.context, self)
        return int(dialog.exec())

    def open_share_dialog(self) -> QDialog:
        """从顶栏打开分享码弹窗，若模组页已选预设则自动带入。"""
        mods_page = self._pages.get("mods")
        getter = getattr(mods_page, "selected_preset_name", None) if mods_page is not None else None
        preset_name = getter() if callable(getter) else None
        dialog = self.share_factory(
            self.context,
            str(preset_name) if preset_name is not None else None,
            self,
        )
        dialog.finished.connect(lambda _result, current=dialog: self._discard_share_dialog(current))
        self._share_dialogs.append(dialog)
        dialog.show()
        return dialog

    def _discard_share_dialog(self, dialog: QDialog) -> None:
        if dialog in self._share_dialogs:
            self._share_dialogs.remove(dialog)

    def open_import(self, source: Path) -> QDialog:
        """由拖放或页面入口打开真实 ImportDialog。"""
        dialog = self.import_factory(self.context, Path(source), self)
        dialog.setModal(False)
        dialog.show()
        return dialog

    def closeEvent(self, event: QCloseEvent) -> None:
        """关闭前处理未保存变更；运行中的任务不硬杀。"""
        if self._allow_close:
            event.accept()
            return
        if self.context.busy:
            self.context.notice.emit(self.context.tr("ui.d.main.close_busy"))
            self._pending_close = True
            self.hide()
            self.context.busy_changed.connect(self._pending_close_changed)
            event.ignore()
            return
        if not self.context.state.active.dirty:
            self._allow_close = True
            event.accept()
            return
        choice = self.unsaved_choice()
        if choice == "cancel":
            event.ignore()
            return
        if choice == "discard":
            self.context.facade.discard_draft()
            self.context.sync_state()
            self._allow_close = True
            event.accept()
            return
        event.ignore()
        facade = self.context.facade
        self.context.run_job(
            "window.close-save",
            lambda _job: facade.apply_active(),
            mutating=True,
            on_success=lambda _result: self._finish_async_close(),
        )

    def _finish_async_close(self) -> None:
        self.context.sync_state()
        self._allow_close = True
        QTimer.singleShot(0, self.close)

    def _pending_close_changed(self, busy: bool) -> None:
        if busy or not self._pending_close:
            return
        self._pending_close = False
        with contextlib.suppress(RuntimeError, TypeError):
            self.context.busy_changed.disconnect(self._pending_close_changed)
        self.show()
        QTimer.singleShot(0, self.close)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if self._drag_source(event) is not None:
            event.acceptProposedAction()
            self._set_drop_active(True)
        else:
            self._set_drop_active(False)
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if self._drag_source(event) is not None:
            event.acceptProposedAction()
            self._set_drop_active(True)
        else:
            self._set_drop_active(False)
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_drop_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_drop_active(False)
        source = self._drag_source(event)
        if source is None:
            event.ignore()
            return
        event.acceptProposedAction()
        self.open_import(source)

    def _set_drop_active(self, active: bool) -> None:
        self._drop_active = active
        self._refresh_drop_target_style()

    def _refresh_drop_target_style(self) -> None:
        self.main_central.setProperty("dropActive", self._drop_active)
        if self._drop_active:
            self.main_central.setStyleSheet(
                'QWidget#mainCentral[dropActive="true"] {'
                f" border: 2px solid {self.context.tokens.border_focus};"
                "}"
            )
        else:
            self.main_central.setStyleSheet("")
        style = self.main_central.style()
        style.unpolish(self.main_central)
        style.polish(self.main_central)
        self.main_central.update()

    def _drag_source(
        self,
        event: QDragEnterEvent | QDragMoveEvent | QDropEvent,
    ) -> Path | None:
        mime = event.mimeData()
        if not mime.hasUrls():
            return None
        urls = tuple(url for url in mime.urls() if url.isLocalFile())
        if len(urls) != 1:
            return None
        return Path(urls[0].toLocalFile())

    def _ask_unsaved(self) -> str:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(self.context.tr("dialogs.unsaved_title"))
        box.setText(self.context.tr("dialogs.unsaved_message"))
        save = box.addButton(
            self.context.tr("common.save"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        discard = box.addButton(
            self.context.tr("ui.d.main.discard"),
            QMessageBox.ButtonRole.DestructiveRole,
        )
        cancel = box.addButton(
            self.context.tr("common.cancel"),
            QMessageBox.ButtonRole.RejectRole,
        )
        box.exec()
        clicked = box.clickedButton()
        if clicked is save:
            return "save"
        if clicked is discard:
            return "discard"
        if clicked is cancel:
            return "cancel"
        return "cancel"

    def _ask_launch_dirty(self) -> str:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self.context.tr("ui.d.main.launch_dirty_title"))
        box.setText(self.context.tr("ui.d.main.launch_dirty_text"))
        save = box.addButton(
            self.context.tr("ui.d.main.apply_then_launch"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        direct = box.addButton(
            self.context.tr("ui.d.main.launch_direct"),
            QMessageBox.ButtonRole.ActionRole,
        )
        box.addButton(
            self.context.tr("common.cancel"),
            QMessageBox.ButtonRole.RejectRole,
        )
        box.exec()
        if box.clickedButton() is save:
            return "save"
        if box.clickedButton() is direct:
            return "direct"
        return "cancel"

    def _refresh_integrity_banner(self) -> None:
        is_low = self._process_integrity.is_low
        self.integrity_banner.setVisible(is_low)
        if not is_low:
            self.integrity_banner.setStyleSheet("")
            return
        self.integrity_label.setText(
            self.context.tr("ui.d.main.low_integrity_banner", level=self._process_integrity.level)
        )
        self.integrity_copy_button.setText(self.context.tr("ui.d.main.copy_fix_command"))
        self.integrity_diag_button.setText(self.context.tr("ui.d.main.open_diagnostics"))
        tokens = self.context.tokens
        self.integrity_banner.setStyleSheet(
            "QFrame#integrityBanner {"
            f" background-color: {tokens.high_soft};"
            f" border-bottom: 1px solid {tokens.status_high};"
            f" border-left: 4px solid {tokens.status_high};"
            "}"
            "QLabel#integrityBannerText {"
            f" color: {tokens.text_primary};"
            " font-weight: 600;"
            "}"
        )

    def _copy_integrity_fix_command(self) -> None:
        app_paths = getattr(self.context.facade, "app_paths", None)
        if app_paths is not None and getattr(app_paths, "portable", False):
            target = Path(app_paths.data_dir).parent
        else:
            target = Path.cwd()
        command = build_icacls_fix_command(target)
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(command)
        self.context.notice.emit(self.context.tr("ui.d.main.fix_command_copied"))

    def _show_notice(self, message: str) -> None:
        self.toast.show_message(message)

    def _show_error(self, message: str) -> None:
        self.toast.show_message(message, error=True)

    @staticmethod
    def _default_settings_factory(
        context: UiContext,
        parent: QWidget | None,
    ) -> SettingsDialog:
        return SettingsDialog(context, parent)

    @staticmethod
    def _default_import_factory(
        context: UiContext,
        source: Path,
        parent: QWidget | None,
    ) -> ImportDialog:
        return ImportDialog(context, source, parent)

    @staticmethod
    def _default_share_factory(
        context: UiContext,
        preset_name: str | None,
        parent: QWidget | None,
    ) -> ShareCodeDialog:
        return ShareCodeDialog(context, preset_name, parent)

    @staticmethod
    def _default_sponsor_factory(
        context: UiContext,
        parent: QWidget | None,
    ) -> QDialog:
        return SponsorDialog(context, parent)

    @staticmethod
    def _default_toast_factory(parent: QWidget | None) -> ToastProtocol:
        from goh_mm.ui.widgets.toast import Toast

        return Toast(parent)

    @staticmethod
    def _block_signals(widget: QWidget):
        from PySide6.QtCore import QSignalBlocker

        return QSignalBlocker(widget)
