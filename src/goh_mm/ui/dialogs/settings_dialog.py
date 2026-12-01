"""五页应用设置对话框。"""

from __future__ import annotations

import contextlib
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from goh_mm import __version__ as APP_VERSION
from goh_mm.application.state import WorkbenchState
from goh_mm.core.models import (
    ConfigPaths,
    LauncherSettings,
    SafetySettings,
    UiSettings,
    UpdateSettings,
)
from goh_mm.core.resource_paths import resource_path
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services.update_service import UpdateCheckResult
from goh_mm.ui.theme import PRESET_ACCENT_COLORS, normalize_accent_color

if TYPE_CHECKING:
    from goh_mm.ui.context import UiContext

PathDetector = Callable[[], Any]
PathValidator = Callable[[ConfigPaths], tuple[str, ...]]
LegacyImporter = Callable[[Path], Any]
UnsavedChoice = Callable[[], str]


@dataclass(frozen=True, slots=True)
class _PathFill:
    game_path: str
    workshop_path: str
    docs_path: str
    active_profile_id: str | None


PathCheckState = Literal["checking", "valid", "invalid", "error"]


@dataclass(frozen=True, slots=True)
class _PathCheckItem:
    key: str
    state: PathCheckState
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class _PathCheckBatch:
    generation: int
    items: tuple[_PathCheckItem, ...]


_PATH_KEYS = ("game", "local_mods", "workshop", "docs")


def _default_path_detector() -> Any:
    """在 worker 中执行只读 Steam 自动探测。"""
    return SteamDiscovery().discover()


def _default_path_validator(paths: ConfigPaths) -> tuple[str, ...]:
    """执行轻量目录存在性校验，不递归扫描。"""
    issues: list[str] = []
    for label, path in (
        ("game_path", paths.game_path),
        ("local_mods_path", paths.local_mods_path),
        ("workshop_path", paths.workshop_path),
        ("docs_path", paths.docs_path),
    ):
        if path is not None and not path.is_dir():
            issues.append(f"{label}: {path}")
    return tuple(issues)


class SettingsDialog(QDialog):
    """路径、外观、启动安全和旧配置迁移设置。"""

    PATH_STATUS_DEBOUNCE_MS = 150

    settings_saved = Signal(object)

    def __init__(
        self,
        context: UiContext,
        parent: QWidget | None = None,
        *,
        path_detector: PathDetector | None = None,
        path_validator: PathValidator | None = None,
        legacy_importer: LegacyImporter | None = None,
        unsaved_choice: UnsavedChoice | None = None,
        update_checker: Callable[[], UpdateCheckResult] | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.path_detector = path_detector or _default_path_detector
        self.path_validator = path_validator or _default_path_validator
        config_service = context.facade.config_service
        self.legacy_importer = legacy_importer or (
            lambda source: config_service.import_legacy(source)
        )
        self.unsaved_choice = unsaved_choice or self._ask_unsaved
        self.update_checker = update_checker or (
            lambda: context.facade.check_for_updates(current_version=APP_VERSION)
        )
        self._last_update_result: UpdateCheckResult | None = None
        self._ignored_version: str | None = context.state.config.update.ignored_version
        self._checking_update = False
        self._closed = False
        self._loading = False
        self._saved = False
        self._saving = False
        self._legacy_import_running = False
        self._last_legacy_report: Any | None = None
        self._path_status_generation = 0
        self._path_status_job_key: str | None = None
        self._path_statuses: dict[str, PathCheckState] = {key: "checking" for key in _PATH_KEYS}
        self._path_status_errors: dict[str, str] = {}
        self._original_language = context.state.config.ui.language
        self._original_theme = context.state.config.ui.theme
        self._original_accent_color = normalize_accent_color(context.state.config.ui.accent_color)
        self._original_background_image = context.state.config.ui.background_image
        self._original_background_opacity = max(
            30, min(95, int(context.state.config.ui.background_opacity))
        )
        self._original_background_blur = max(
            0, min(24, int(context.state.config.ui.background_blur))
        )
        self._selected_accent_color: str | None = self._original_accent_color
        self._selected_background_image: Path | None = self._original_background_image
        self._local_mods_custom = context.state.config.paths.local_mods_path is not None
        self.setObjectName("settingsDialog")
        self.setModal(True)
        self.setMinimumSize(780, 620)
        self._path_status_timer = QTimer(self)
        self._path_status_timer.setSingleShot(True)
        self._path_status_timer.setInterval(self.PATH_STATUS_DEBOUNCE_MS)
        self._path_status_timer.timeout.connect(self._submit_path_status_check)
        self._build_ui()
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.busy_changed.connect(self._busy_changed)
        self.finished.connect(self._disconnect_context)
        self.set_state(context.state)
        self.retranslate_ui()
        self._busy_changed(context.busy)

    @property
    def state(self) -> WorkbenchState:
        return self.context.state

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("settingsTabs")
        layout.addWidget(self.tabs, 1)
        self._build_paths_tab()
        self._build_appearance_tab()
        self._build_launch_tab()
        self._build_migration_tab()
        self._build_about_tab()

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.button_box.setObjectName("settingsButtonBox")
        self.save_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.save_button.setProperty("primary", True)
        self.save_button.clicked.connect(self.save)
        self.cancel_button.clicked.connect(self.reject)
        layout.addWidget(self.button_box)

    def _build_paths_tab(self) -> None:
        page = QWidget(self.tabs)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        form = QFormLayout()
        self.path_labels: dict[str, QLabel] = {}
        self.path_name_labels: dict[str, QLabel] = {}
        self.game_path_edit = self._path_row(
            form,
            "game",
            self._browse_game,
        )
        self.local_mods_path_edit = self._path_row(
            form,
            "local_mods",
            self._browse_local_mods,
            extra_button_name="localModsOpenButton",
            extra_callback=self._open_local_mods,
        )
        self.open_local_mods_button = self.findChild(QPushButton, "localModsOpenButton")
        self.workshop_path_edit = self._path_row(
            form,
            "workshop",
            self._browse_workshop,
        )
        self.docs_path_edit = self._path_row(
            form,
            "docs",
            self._browse_docs,
        )
        self.path_edits = {
            "game": self.game_path_edit,
            "local_mods": self.local_mods_path_edit,
            "workshop": self.workshop_path_edit,
            "docs": self.docs_path_edit,
        }
        self.game_path_edit.textChanged.connect(self._on_game_path_changed)
        self.local_mods_path_edit.textChanged.connect(self._on_local_mods_text_changed)
        for edit in self.path_edits.values():
            edit.textChanged.connect(self._schedule_path_status_check)
        layout.addLayout(form)

        self.local_mods_override_hint = QLabel(page)
        self.local_mods_override_hint.setObjectName("Secondary")
        self.local_mods_override_hint.setWordWrap(True)
        self.local_mods_override_hint.setVisible(False)
        layout.addWidget(self.local_mods_override_hint)

        profile_row = QHBoxLayout()
        self.profile_combo = QComboBox(page)
        self.profile_combo.setObjectName("settingsProfileCombo")
        profile_row.addWidget(self.profile_combo, 1)
        layout.addLayout(profile_row)

        actions = QHBoxLayout()
        self.detect_paths_button = QPushButton(page)
        self.detect_paths_button.setObjectName("detectPathsButton")
        self.detect_paths_button.clicked.connect(self.detect_paths)
        actions.addWidget(self.detect_paths_button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self.path_status_label = QLabel(page)
        self.path_status_label.setObjectName("Secondary")
        self.path_status_label.setWordWrap(True)
        layout.addWidget(self.path_status_label)
        layout.addStretch(1)
        self.tabs.addTab(page, "")

    def _path_row(
        self,
        form: QFormLayout,
        key: str,
        browse: Callable[[], None],
        *,
        extra_button_name: str | None = None,
        extra_callback: Callable[[], None] | None = None,
    ) -> QLineEdit:
        container = QWidget(self.tabs)
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        edit = QLineEdit(container)
        edit.setObjectName(f"{key}PathEdit")
        button = QPushButton(container)
        button.setObjectName(f"{key}PathBrowse")
        button.clicked.connect(browse)
        row.addWidget(edit, 1)
        row.addWidget(button)
        if extra_button_name is not None and extra_callback is not None:
            extra_btn = QPushButton(container)
            extra_btn.setObjectName(extra_button_name)
            extra_btn.clicked.connect(extra_callback)
            row.addWidget(extra_btn)
        status = QLabel(container)
        status.setObjectName("Secondary")
        self.path_labels[key] = status
        row.addWidget(status)
        name_label = QLabel(container)
        self.path_name_labels[key] = name_label
        form.addRow(name_label, container)
        return edit

    def _build_appearance_tab(self) -> None:
        page = QWidget(self.tabs)
        layout = QFormLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self.language_combo = QComboBox(page)
        self.language_combo.setObjectName("languageCombo")
        self.language_combo.addItem("", "zh_CN")
        self.language_combo.addItem("", "en_US")
        self.language_combo.currentIndexChanged.connect(self._preview_language)
        self.language_label = QLabel(page)
        layout.addRow(self.language_label, self.language_combo)

        self.theme_combo = QComboBox(page)
        self.theme_combo.setObjectName("themeCombo")
        for value in ("tactical_dark", "clean_light", "follow_system"):
            self.theme_combo.addItem("", value)
        self.theme_combo.currentIndexChanged.connect(self._preview_theme)
        self.theme_label = QLabel(page)
        layout.addRow(self.theme_label, self.theme_combo)

        # 自定义按钮强调色
        accent_row_widget = QWidget(page)
        accent_row = QHBoxLayout(accent_row_widget)
        accent_row.setContentsMargins(0, 0, 0, 0)
        accent_row.setSpacing(6)
        self.accent_preset_buttons: list[tuple[QPushButton, str]] = []
        for name, color_hex in PRESET_ACCENT_COLORS:
            swatch = QPushButton(accent_row_widget)
            swatch.setObjectName("accentSwatchButton")
            swatch.setFixedSize(26, 26)
            swatch.setToolTip(f"{name} ({color_hex})")
            swatch.setCursor(Qt.CursorShape.PointingHandCursor)
            swatch.clicked.connect(lambda _c=False, c=color_hex: self._select_accent_color(c))
            self.accent_preset_buttons.append((swatch, color_hex))
            accent_row.addWidget(swatch)
        self.custom_accent_button = QPushButton(accent_row_widget)
        self.custom_accent_button.setObjectName("customAccentButton")
        self.custom_accent_button.clicked.connect(self._pick_custom_accent)
        self.reset_accent_button = QPushButton(accent_row_widget)
        self.reset_accent_button.setObjectName("resetAccentButton")
        self.reset_accent_button.clicked.connect(lambda: self._select_accent_color(None))
        self.accent_value_label = QLabel(accent_row_widget)
        self.accent_value_label.setObjectName("MonoValue")
        accent_row.addWidget(self.custom_accent_button)
        accent_row.addWidget(self.reset_accent_button)
        accent_row.addWidget(self.accent_value_label)
        accent_row.addStretch(1)
        self.accent_color_label = QLabel(page)
        layout.addRow(self.accent_color_label, accent_row_widget)

        # 自定义主题背景图
        bg_row_widget = QWidget(page)
        bg_row = QHBoxLayout(bg_row_widget)
        bg_row.setContentsMargins(0, 0, 0, 0)
        bg_row.setSpacing(8)
        self.background_upload_button = QPushButton(bg_row_widget)
        self.background_upload_button.setObjectName("backgroundUploadButton")
        self.background_upload_button.clicked.connect(self._upload_background_image)
        self.background_clear_button = QPushButton(bg_row_widget)
        self.background_clear_button.setObjectName("backgroundClearButton")
        self.background_clear_button.clicked.connect(self._clear_background_image)
        self.background_value_label = QLabel(bg_row_widget)
        self.background_value_label.setObjectName("Secondary")
        bg_row.addWidget(self.background_upload_button)
        bg_row.addWidget(self.background_clear_button)
        bg_row.addWidget(self.background_value_label, 1)
        self.background_image_label = QLabel(page)
        layout.addRow(self.background_image_label, bg_row_widget)

        opacity_widget = QWidget(page)
        opacity_row = QHBoxLayout(opacity_widget)
        opacity_row.setContentsMargins(0, 0, 0, 0)
        opacity_row.setSpacing(8)
        self.opacity_slider = QSlider(Qt.Orientation.Horizontal, opacity_widget)
        self.opacity_slider.setObjectName("backgroundOpacitySlider")
        self.opacity_slider.setRange(30, 95)
        self.opacity_slider.valueChanged.connect(self._preview_background_sliders)
        self.opacity_value_label = QLabel(opacity_widget)
        self.opacity_value_label.setObjectName("MonoValue")
        self.opacity_value_label.setMinimumWidth(46)
        opacity_row.addWidget(self.opacity_slider, 1)
        opacity_row.addWidget(self.opacity_value_label)
        self.background_opacity_label = QLabel(page)
        layout.addRow(self.background_opacity_label, opacity_widget)

        blur_widget = QWidget(page)
        blur_row = QHBoxLayout(blur_widget)
        blur_row.setContentsMargins(0, 0, 0, 0)
        blur_row.setSpacing(8)
        self.blur_slider = QSlider(Qt.Orientation.Horizontal, blur_widget)
        self.blur_slider.setObjectName("backgroundBlurSlider")
        self.blur_slider.setRange(0, 20)
        self.blur_slider.valueChanged.connect(self._preview_background_sliders)
        self.blur_value_label = QLabel(blur_widget)
        self.blur_value_label.setObjectName("MonoValue")
        self.blur_value_label.setMinimumWidth(46)
        blur_row.addWidget(self.blur_slider, 1)
        blur_row.addWidget(self.blur_value_label)
        self.background_blur_label = QLabel(page)
        layout.addRow(self.background_blur_label, blur_widget)
        self.tabs.addTab(page, "")

    def _build_launch_tab(self) -> None:
        page = QWidget(self.tabs)
        form = QFormLayout(page)
        form.setContentsMargins(16, 16, 16, 16)
        form.setSpacing(12)

        self.launch_mode_combo = QComboBox(page)
        self.launch_mode_combo.setObjectName("launchModeCombo")
        self.launch_mode_combo.addItem("", "steam")
        self.launch_mode_combo.addItem("", "exe")
        self.launch_mode_label = QLabel(page)
        form.addRow(self.launch_mode_label, self.launch_mode_combo)

        self.no_mods_check = QCheckBox(page)
        self.no_mods_check.setObjectName("safeNoModsCheck")
        form.addRow("", self.no_mods_check)
        self.safe_check = QCheckBox(page)
        self.safe_check.setObjectName("safeResetCheck")
        form.addRow("", self.safe_check)

        self.snapshot_limit_spin = QSpinBox(page)
        self.snapshot_limit_spin.setObjectName("snapshotLimitSpin")
        self.snapshot_limit_spin.setRange(1, 999)
        self.snapshot_limit_label = QLabel(page)
        form.addRow(self.snapshot_limit_label, self.snapshot_limit_spin)

        self.block_write_check = QCheckBox(page)
        self.block_write_check.setObjectName("blockWriteCheck")
        self.block_write_check.setChecked(True)
        self.block_write_check.setEnabled(False)
        self.block_write_check.setToolTip("")
        form.addRow("", self.block_write_check)
        self.block_write_hint = QLabel(page)
        self.block_write_hint.setObjectName("Secondary")
        self.block_write_hint.setWordWrap(True)
        form.addRow("", self.block_write_hint)
        self.tabs.addTab(page, "")

    def _build_migration_tab(self) -> None:
        page = QWidget(self.tabs)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        row = QHBoxLayout()
        self.legacy_path_edit = QLineEdit(page)
        self.legacy_path_edit.setObjectName("legacyPathEdit")
        self.legacy_path_edit.setText(str(Path.home() / ".goh-mod-manager" / "config.json"))
        self.legacy_browse_button = QPushButton(page)
        self.legacy_browse_button.setObjectName("legacyBrowseButton")
        self.legacy_browse_button.clicked.connect(self._browse_legacy)
        row.addWidget(self.legacy_path_edit, 1)
        row.addWidget(self.legacy_browse_button)
        layout.addLayout(row)
        self.legacy_import_button = QPushButton(page)
        self.legacy_import_button.setObjectName("legacyImportButton")
        self.legacy_import_button.clicked.connect(self.import_legacy)
        layout.addWidget(self.legacy_import_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.migration_status_label = QLabel(page)
        self.migration_status_label.setObjectName("Secondary")
        self.migration_status_label.setWordWrap(True)
        layout.addWidget(self.migration_status_label)
        layout.addStretch(1)
        self.tabs.addTab(page, "")

    def _build_about_tab(self) -> None:
        page = QWidget(self.tabs)
        page.setObjectName("aboutSettingsTab")
        outer = QVBoxLayout(page)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setSpacing(12)
        outer.addStretch(1)

        card = QFrame(page)
        card.setObjectName("Surface")
        card.setMinimumWidth(460)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(28, 26, 28, 26)
        card_layout.setSpacing(10)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        self.about_icon_label = QLabel(card)
        self.about_icon_label.setObjectName("aboutAppIcon")
        self.about_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.about_icon_label.setPixmap(self._load_about_icon_pixmap())
        card_layout.addWidget(self.about_icon_label, 0, Qt.AlignmentFlag.AlignCenter)

        self.about_title_label = QLabel(card)
        self.about_title_label.setObjectName("PageTitle")
        self.about_title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.about_title_label)

        self.about_subtitle_label = QLabel(card)
        self.about_subtitle_label.setObjectName("Secondary")
        self.about_subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.about_subtitle_label)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(8)
        meta_row.addStretch(1)
        self.about_version_badge = QLabel(card)
        self.about_version_badge.setObjectName("Badge")
        self.about_version_badge.setProperty("severity", "info")
        self.about_author_label = QLabel(card)
        self.about_author_label.setObjectName("Badge")
        self.about_author_label.setProperty("severity", "neutral")
        meta_row.addWidget(self.about_version_badge)
        meta_row.addWidget(self.about_author_label)
        meta_row.addStretch(1)
        card_layout.addLayout(meta_row)

        self.about_desc_label = QLabel(card)
        self.about_desc_label.setObjectName("aboutDescription")
        self.about_desc_label.setWordWrap(True)
        self.about_desc_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.about_desc_label.setMinimumWidth(400)
        self.about_desc_label.setMaximumWidth(480)
        self.about_desc_label.setMinimumHeight(46)
        self.about_desc_label.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.MinimumExpanding,
        )
        card_layout.addSpacing(4)
        card_layout.addWidget(self.about_desc_label, 0, Qt.AlignmentFlag.AlignHCenter)

        update_box = QFrame(card)
        update_box.setObjectName("aboutUpdatePanel")
        update_layout = QVBoxLayout(update_box)
        update_layout.setContentsMargins(14, 12, 14, 12)
        update_layout.setSpacing(8)

        update_header = QHBoxLayout()
        update_header.setSpacing(8)
        self.check_update_button = QPushButton(update_box)
        self.check_update_button.setObjectName("checkUpdateButton")
        self.check_update_button.setProperty("primary", True)
        self.check_update_button.clicked.connect(self.check_for_updates)
        self.auto_check_update_check = QCheckBox(update_box)
        self.auto_check_update_check.setObjectName("autoCheckUpdateCheck")
        update_header.addWidget(self.check_update_button)
        update_header.addWidget(self.auto_check_update_check, 1)
        update_layout.addLayout(update_header)

        self.update_status_label = QLabel(update_box)
        self.update_status_label.setObjectName("updateStatusLabel")
        self.update_status_label.setWordWrap(True)
        update_layout.addWidget(self.update_status_label)

        self.update_sha256_label = QLabel(update_box)
        self.update_sha256_label.setObjectName("MonoValue")
        self.update_sha256_label.setWordWrap(True)
        self.update_sha256_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.update_sha256_label.hide()
        update_layout.addWidget(self.update_sha256_label)

        self.update_notes_view = QPlainTextEdit(update_box)
        self.update_notes_view.setObjectName("updateNotesView")
        self.update_notes_view.setReadOnly(True)
        self.update_notes_view.setMaximumHeight(110)
        self.update_notes_view.hide()
        update_layout.addWidget(self.update_notes_view)

        update_actions = QHBoxLayout()
        update_actions.setSpacing(8)
        self.open_release_button = QPushButton(update_box)
        self.open_release_button.setObjectName("openReleasePageButton")
        self.open_release_button.clicked.connect(self._open_release_page)
        self.open_release_button.hide()
        self.ignore_update_button = QPushButton(update_box)
        self.ignore_update_button.setObjectName("ignoreUpdateButton")
        self.ignore_update_button.clicked.connect(self._ignore_latest_version)
        self.ignore_update_button.hide()
        update_actions.addWidget(self.open_release_button)
        update_actions.addWidget(self.ignore_update_button)
        update_actions.addStretch(1)
        update_layout.addLayout(update_actions)

        card_layout.addSpacing(8)
        card_layout.addWidget(update_box)

        outer.addWidget(card, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addStretch(1)
        self.tabs.addTab(page, "")

    @staticmethod
    def _load_about_icon_pixmap() -> QPixmap:
        for name in ("app.svg", "app.png", "app.ico"):
            path = resource_path("assets", "icons", name)
            if path.is_file():
                pixmap = QIcon(str(path)).pixmap(QSize(64, 64))
                if not pixmap.isNull():
                    return pixmap
        return QPixmap()

    def set_state(self, state: WorkbenchState) -> None:
        """载入当前配置和 Profile，不触发预览回调。"""
        self._loading = True
        try:
            config = state.config
            with QSignalBlocker(self.language_combo):
                self._set_combo_data(self.language_combo, config.ui.language)
            with QSignalBlocker(self.theme_combo):
                self._set_combo_data(self.theme_combo, config.ui.theme)
            with QSignalBlocker(self.launch_mode_combo):
                self._set_combo_data(self.launch_mode_combo, config.launcher.mode)
            self.no_mods_check.setChecked(config.launcher.safe_no_mods)
            self.safe_check.setChecked(config.launcher.safe_reset_cfg)
            self.snapshot_limit_spin.setValue(config.safety.max_snapshots_per_profile)
            self.block_write_check.setChecked(True)
            self.auto_check_update_check.setChecked(config.update.auto_check_on_startup)
            self._ignored_version = config.update.ignored_version
            self.game_path_edit.setText(
                str(config.paths.game_path) if config.paths.game_path else ""
            )
            self.game_path_edit.setCursorPosition(0)
            derived_local_mods = (
                config.paths.local_mods_path
                or (config.paths.game_path / "mods" if config.paths.game_path else None)
                or (state.catalogue.game_root / "mods" if state.catalogue.game_root else None)
            )
            self._local_mods_custom = config.paths.local_mods_path is not None
            self.local_mods_path_edit.setText(str(derived_local_mods) if derived_local_mods else "")
            self.local_mods_path_edit.setCursorPosition(0)
            self._refresh_local_mods_hint()
            self.workshop_path_edit.setText(
                str(config.paths.workshop_path) if config.paths.workshop_path else ""
            )
            self.workshop_path_edit.setCursorPosition(0)
            self.docs_path_edit.setText(
                str(config.paths.docs_path) if config.paths.docs_path else ""
            )
            self.docs_path_edit.setCursorPosition(0)
            self._selected_accent_color = normalize_accent_color(config.ui.accent_color)
            self._selected_background_image = config.ui.background_image
            with QSignalBlocker(self.opacity_slider):
                self.opacity_slider.setValue(max(30, min(95, int(config.ui.background_opacity))))
            with QSignalBlocker(self.blur_slider):
                self.blur_slider.setValue(max(0, min(20, int(config.ui.background_blur))))
            self._refresh_appearance_controls()
            self._populate_profiles(
                state,
                selected_id=(config.paths.active_profile_id or state.active.profile_id),
            )
        finally:
            self._loading = False
        self._schedule_path_status_check(delay_ms=0)

    def retranslate_ui(self) -> None:
        """更新全部现有控件文案，不重新加载配置或扫描。"""
        tr = self.context.tr
        self.setWindowTitle(tr("ui.d.settings.title"))
        self.tabs.setTabText(0, tr("ui.d.settings.tab_paths"))
        self.tabs.setTabText(1, tr("ui.d.settings.tab_appearance"))
        self.tabs.setTabText(2, tr("ui.d.settings.tab_launch"))
        self.tabs.setTabText(3, tr("ui.d.settings.tab_migration"))
        self.tabs.setTabText(4, self._tr_fallback("ui.d.settings.tab_about", "关于"))

        path_names = {
            "game": "game_path",
            "local_mods": "local_mods_path",
            "workshop": "workshop_path",
            "docs": "docs_path",
        }
        for key, name in path_names.items():
            edit = self.path_edits[key]
            edit.setPlaceholderText(self._tr_fallback(f"ui.d.settings.{name}", "本地 Mods 目录"))
            self.path_name_labels[key].setText(
                self._tr_fallback(f"ui.d.settings.{name}", "本地 Mods 目录")
            )
            button = self.findChild(QPushButton, f"{key}PathBrowse")
            if button is not None:
                button.setText(tr("ui.d.settings.browse"))
        if self.open_local_mods_button is not None:
            self.open_local_mods_button.setText(self._tr_fallback("common.open", "打开"))
        self.local_mods_override_hint.setText(
            self._tr_fallback(
                "ui.d.settings.local_mods_override_hint",
                "已指定自定义本地 Mods 目录；提示：游戏原版引擎默认只加载 <游戏目录>\\mods。",
            )
        )
        self.detect_paths_button.setText(tr("ui.d.settings.auto_detect"))
        self.path_status_label.setText(tr("ui.d.settings.paths_hint"))

        self.language_label.setText(tr("ui.d.settings.language"))
        self.theme_label.setText(tr("ui.d.settings.theme"))
        self.accent_color_label.setText(
            self._tr_fallback("ui.d.settings.accent_color", "按钮强调色")
        )
        self.custom_accent_button.setText(
            self._tr_fallback("ui.d.settings.accent_custom", "自定义颜色…")
        )
        self.reset_accent_button.setText(
            self._tr_fallback("ui.d.settings.accent_reset", "恢复默认")
        )
        self.background_image_label.setText(
            self._tr_fallback("ui.d.settings.background_image", "主题背景图片")
        )
        self.background_upload_button.setText(
            self._tr_fallback("ui.d.settings.background_upload", "上传背景图片…")
        )
        self.background_clear_button.setText(
            self._tr_fallback("ui.d.settings.background_clear", "清除背景")
        )
        self.background_opacity_label.setText(
            self._tr_fallback("ui.d.settings.background_opacity", "背景遮罩浓度")
        )
        self.background_blur_label.setText(
            self._tr_fallback("ui.d.settings.background_blur", "背景模糊度")
        )
        self._refresh_appearance_controls()
        self.language_combo.setItemText(0, tr("ui.d.settings.language_zh"))
        self.language_combo.setItemText(1, tr("ui.d.settings.language_en"))
        self.theme_combo.setItemText(0, tr("ui.d.settings.theme_dark"))
        self.theme_combo.setItemText(1, tr("ui.d.settings.theme_light"))
        self.theme_combo.setItemText(2, tr("ui.d.settings.theme_system"))
        self.launch_mode_combo.setItemText(0, tr("ui.d.settings.launch_steam"))
        self.launch_mode_combo.setItemText(1, tr("ui.d.settings.launch_exe"))
        self.launch_mode_label.setText(tr("ui.d.settings.launch_mode"))
        self.snapshot_limit_label.setText(tr("ui.d.settings.snapshot_limit"))
        self.no_mods_check.setText(tr("ui.d.settings.no_mods"))
        self.safe_check.setText(tr("ui.d.settings.safe"))
        self.block_write_check.setText(tr("ui.d.settings.block_write"))
        self.block_write_check.setToolTip(tr("ui.d.settings.block_write_tip"))
        self.block_write_hint.setText(
            self._tr_fallback(
                "ui.d.settings.block_write_enforced",
                "底层进程写锁始终强制启用，防止游戏运行时写入损坏 options.set。",
            )
        )
        self.legacy_path_edit.setPlaceholderText(tr("ui.d.settings.legacy_path"))
        self.legacy_browse_button.setText(tr("ui.d.settings.browse"))
        self.legacy_import_button.setText(tr("ui.d.settings.import_legacy"))
        self.about_title_label.setText(self._tr_fallback("app.title", "GOH Mod Workbench"))
        self.about_subtitle_label.setText(self._tr_fallback("app.subtitle", "地狱之门模组工作台"))
        version_text = tr("ui.d.settings.about_version", version=APP_VERSION)
        if version_text == "ui.d.settings.about_version":
            version_text = f"版本 v{APP_VERSION}"
        self.about_version_badge.setText(version_text)
        author_text = tr("ui.d.settings.about_author", author="Otto Karius")
        if author_text == "ui.d.settings.about_author":
            author_text = "作者：Otto Karius"
        self.about_author_label.setText(author_text)
        self.about_desc_label.setText(
            self._tr_fallback(
                "ui.d.settings.about_description",
                "《战争号令：地狱之门》一站式模组管理、冲突排查与存档诊断工具。",
            )
        )
        self.check_update_button.setText(
            self._tr_fallback("ui.d.settings.check_update", "检查更新")
        )
        self.auto_check_update_check.setText(
            self._tr_fallback("ui.d.settings.auto_check_update", "启动时自动静默检查更新")
        )
        self.open_release_button.setText(
            self._tr_fallback("ui.d.settings.open_release_page", "前往下载页")
        )
        self.ignore_update_button.setText(
            self._tr_fallback("ui.d.settings.ignore_update", "忽略此版本")
        )
        self._render_update_result()
        self.save_button.setText(tr("ui.d.settings.save"))
        self.cancel_button.setText(tr("ui.d.common.cancel"))
        self._render_path_statuses()
        self._retranslate_profile_items()
        self._render_migration_status()

    def detect_paths(self) -> None:
        """只读自动探测，结果在 GUI 线程写入字段。"""
        detector = self.path_detector

        def fill_values() -> _PathFill:
            result = detector()
            return _PathFill(
                game_path=str(result.game_root),
                workshop_path=str(result.workshop_path),
                docs_path=str(result.docs_root),
                active_profile_id=result.active_profile_id,
            )

        self.detect_paths_button.setEnabled(False)
        self.context.run_job(
            "settings.detect_paths",
            lambda _job: fill_values(),
            on_success=self._apply_detected_paths,
            on_finished=lambda _status: self.detect_paths_button.setEnabled(True),
        )

    def check_for_updates(self) -> None:
        """在后台查询 GitHub 最新 Release 并展示摘要（方案 A）。"""
        if self._checking_update:
            return
        self._checking_update = True
        self.check_update_button.setEnabled(False)
        self.update_status_label.setText(
            self._tr_fallback("ui.d.settings.update_checking", "正在连接 GitHub 检查更新…")
        )
        checker = self.update_checker
        accepted = self.context.run_job(
            "ui.d.settings.check_update",
            lambda _job: checker(),
            on_success=self._on_update_checked,
            on_error=self._on_update_error,
            on_finished=self._on_update_finished,
        )
        if not accepted:
            self._checking_update = False
            self.check_update_button.setEnabled(True)

    def _on_update_checked(self, result: object) -> None:
        if self._closed:
            return
        if isinstance(result, UpdateCheckResult):
            self._last_update_result = result
            self._render_update_result()

    def _on_update_error(self, message: str) -> None:
        if self._closed:
            return
        self._last_update_result = UpdateCheckResult(
            status="error",
            current_version=APP_VERSION,
            error_message=message,
        )
        self._render_update_result()

    def _on_update_finished(self, _status: str) -> None:
        if self._closed:
            return
        self._checking_update = False
        self.check_update_button.setEnabled(True)

    def _render_update_result(self) -> None:
        result = self._last_update_result
        if result is None:
            if not self._checking_update:
                self.update_status_label.setText(
                    self._tr_fallback(
                        "ui.d.settings.update_idle",
                        "点击“检查更新”可从 GitHub Releases 查询新版本。",
                    )
                )
            self.update_sha256_label.hide()
            self.update_notes_view.hide()
            self.open_release_button.hide()
            self.ignore_update_button.hide()
            return
        if result.status == "up_to_date":
            text = self.context.tr(
                "ui.d.settings.update_up_to_date",
                version=result.current_version,
            )
            if text == "ui.d.settings.update_up_to_date":
                text = f"当前已是最新版本（v{result.current_version}）。"
            self.update_status_label.setText(text)
            self.update_sha256_label.hide()
            self.update_notes_view.hide()
            self.open_release_button.setVisible(bool(result.release_url))
            self.ignore_update_button.hide()
            return
        if result.status == "update_available":
            text = self.context.tr(
                "ui.d.settings.update_available",
                latest=result.latest_version or "",
                current=result.current_version,
            )
            if text == "ui.d.settings.update_available":
                text = f"发现新版本 v{result.latest_version}（当前 v{result.current_version}）。"
            if self._ignored_version and result.latest_version == self._ignored_version:
                ignored_hint = self._tr_fallback(
                    "ui.d.settings.update_ignored_badge", "已忽略此版本提醒"
                )
                text = f"{text} [{ignored_hint}]"
            self.update_status_label.setText(text)
            if result.sha256_text:
                self.update_sha256_label.setText(f"SHA-256: {result.sha256_text}")
                self.update_sha256_label.show()
            else:
                self.update_sha256_label.hide()
            if result.notes:
                self.update_notes_view.setPlainText(result.notes)
                self.update_notes_view.show()
            else:
                self.update_notes_view.hide()
            self.open_release_button.setVisible(bool(result.release_url))
            self.ignore_update_button.setVisible(bool(result.latest_version))
            return

        err_text = self.context.tr(
            "ui.d.settings.update_failed",
            error=result.error_message or "",
        )
        if err_text == "ui.d.settings.update_failed":
            err_text = f"检查更新失败：{result.error_message or ''}"
        self.update_status_label.setText(err_text)
        self.update_sha256_label.hide()
        self.update_notes_view.hide()
        self.open_release_button.setVisible(bool(result.release_url))
        self.ignore_update_button.hide()

    def _open_release_page(self) -> None:
        url = (
            self._last_update_result.release_url
            if self._last_update_result and self._last_update_result.release_url
            else "https://github.com/otto-karius/GOH_Mod_Workbench/releases"
        )
        res = self.context.opener.open_web_url(url)
        if not res.ok and res.error:
            self.context.error.emit(res.error)

    def _ignore_latest_version(self) -> None:
        if self._last_update_result is None or not self._last_update_result.latest_version:
            return
        target_version = self._last_update_result.latest_version
        self._ignored_version = target_version
        self._render_update_result()
        if self.context.busy:
            return
        facade = self.context.facade
        expected_revision = facade.state.revision
        persisted_auto_check = facade.state.config.update.auto_check_on_startup
        self.context.run_job(
            "ui.d.settings.ignore_update",
            lambda _job: facade.update_settings(
                update=UpdateSettings(
                    auto_check_on_startup=persisted_auto_check,
                    ignored_version=target_version,
                ),
                expected_revision=expected_revision,
            ),
            mutating=True,
        )

    def _apply_detected_paths(self, values: _PathFill) -> None:
        self.game_path_edit.setText(values.game_path)
        self.game_path_edit.setCursorPosition(0)
        if not self._local_mods_custom:
            auto_mods = str(Path(values.game_path) / "mods") if values.game_path else ""
            self.local_mods_path_edit.setText(auto_mods)
            self.local_mods_path_edit.setCursorPosition(0)
        self._refresh_local_mods_hint()
        self.workshop_path_edit.setText(values.workshop_path)
        self.workshop_path_edit.setCursorPosition(0)
        self.docs_path_edit.setText(values.docs_path)
        self.docs_path_edit.setCursorPosition(0)
        if values.active_profile_id is not None:
            self._set_combo_data(self.profile_combo, values.active_profile_id)
        self._schedule_path_status_check(delay_ms=0)

    def import_legacy(self) -> None:
        """在 worker 中执行 ConfigService 的既有迁移流程。"""
        if self.context.busy:
            self.context.notice.emit(self.context.tr("ui.d.settings.busy"))
            return
        source = Path(self.legacy_path_edit.text()).expanduser()
        importer = self.legacy_importer
        facade = self.context.facade
        self._legacy_import_running = True
        self.legacy_import_button.setEnabled(False)

        def work(_job):
            report = importer(source)
            refreshed = facade.refresh()
            return report, refreshed

        accepted = self.context.run_job(
            "settings.import_legacy",
            work,
            mutating=True,
            on_success=self._legacy_imported,
            on_finished=self._legacy_import_finished,
        )
        if not accepted:
            self._legacy_import_running = False
            self._busy_changed(self.context.busy)

    def _legacy_imported(self, result: tuple[Any, Any]) -> None:
        report, _refreshed = result
        self._last_legacy_report = report
        self._render_migration_status()
        self.context.sync_state()
        self.set_state(self.context.state)

    def save(self) -> None:
        """捕获控件值后由唯一 mutating worker 保存设置。"""
        if self._saving:
            return
        if self.context.busy:
            self.context.notice.emit(self.context.tr("ui.d.settings.busy"))
            return
        game_path = self._optional_path(self.game_path_edit.text())
        entered_local_mods = self._optional_path(self.local_mods_path_edit.text())
        default_local_mods = game_path / "mods" if game_path is not None else None
        if (
            entered_local_mods is not None
            and default_local_mods is not None
            and self._normalized_path_key(entered_local_mods)
            == self._normalized_path_key(default_local_mods)
        ):
            custom_local_mods = None
        else:
            custom_local_mods = entered_local_mods

        paths = ConfigPaths(
            game_path=game_path,
            local_mods_path=custom_local_mods,
            workshop_path=self._optional_path(self.workshop_path_edit.text()),
            docs_path=self._optional_path(self.docs_path_edit.text()),
            active_profile_id=self.profile_combo.currentData(),
        )
        selected_bg = self._selected_background_image
        selected_opacity = self.opacity_slider.value()
        selected_blur = self.blur_slider.value()
        selected_accent = self._selected_accent_color
        selected_theme = str(self.theme_combo.currentData())
        validator = self.path_validator
        facade = self.context.facade
        invalid_paths_prefix = self.context.tr(
            "ui.d.settings.invalid_paths",
            detail="",
        )
        current_profile_id = self.state.active.profile_id
        target_profile_id = paths.active_profile_id
        switch_choice = (
            self.unsaved_choice()
            if (
                target_profile_id is not None
                and target_profile_id != current_profile_id
                and self.state.active.dirty
            )
            else "direct"
        )
        if switch_choice == "cancel":
            return

        launcher = LauncherSettings(
            mode=cast(
                Literal["steam", "exe"],
                str(self.launch_mode_combo.currentData()),
            ),
            extra_args=self.state.config.launcher.extra_args,
            safe_no_mods=self.no_mods_check.isChecked(),
            safe_reset_cfg=self.safe_check.isChecked(),
        )
        safety = SafetySettings(
            max_snapshots_per_profile=self.snapshot_limit_spin.value(),
            block_write_while_running=True,
        )

        def work(_job):
            issues = validator(paths)
            if issues:
                raise ValueError(f"{invalid_paths_prefix}{'; '.join(issues)}")
            persisted_bg = self._persist_background_file(facade, selected_bg)
            ui = UiSettings(
                language=str(self.language_combo.currentData()),
                theme=selected_theme,
                show_thumbnails=self.state.config.ui.show_thumbnails,
                mods_view_mode=self.state.config.ui.mods_view_mode,
                detail_drawer_expanded=self.state.config.ui.detail_drawer_expanded,
                window_geometry=self.state.config.ui.window_geometry,
                splitter_sizes=self.state.config.ui.splitter_sizes,
                onboarding_seen=self.state.config.ui.onboarding_seen,
                font_family=self.state.config.ui.font_family,
                accent_color=selected_accent,
                background_image=persisted_bg,
                background_opacity=selected_opacity,
                background_blur=selected_blur,
            )
            if switch_choice == "save":
                facade.apply_active()
            elif switch_choice == "discard":
                facade.discard_draft()
            facade.update_settings(
                paths=paths,
                ui=ui,
                launcher=launcher,
                safety=safety,
                update=UpdateSettings(
                    auto_check_on_startup=self.auto_check_update_check.isChecked(),
                    ignored_version=self._ignored_version,
                ),
                expected_revision=facade.state.revision,
            )
            if target_profile_id is not None and target_profile_id != current_profile_id:
                facade.select_profile(target_profile_id)
            return facade.state

        self.save_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self._saving = True
        accepted = self.context.run_job(
            "settings.save",
            work,
            mutating=True,
            on_success=self._save_succeeded,
            on_finished=self._save_finished,
        )
        if not accepted:
            self._saving = False
            self._busy_changed(self.context.busy)

    def _save_succeeded(self, state: WorkbenchState) -> None:
        self._saved = True
        setter = getattr(self.context, "set_appearance", None)
        if callable(setter):
            setter(
                theme=state.config.ui.theme,
                accent_color=state.config.ui.accent_color,
                background_image=state.config.ui.background_image,
                background_opacity=state.config.ui.background_opacity,
                background_blur=state.config.ui.background_blur,
            )
        self.context.sync_state()
        if any(issue.code == "refresh-required" for issue in state.issues):
            self.context.notice.emit(self.context.tr("ui.d.settings.refresh_required"))
        self.settings_saved.emit(state)
        self.accept()

    def _save_finished(self, _status: str) -> None:
        self._saving = False
        self._busy_changed(self.context.busy)
        self.cancel_button.setEnabled(True)

    def reject(self) -> None:
        """取消时恢复未保存的语言、主题、强调色与自定义背景预览。"""
        if self._saving:
            self.context.notice.emit(self.context.tr("ui.d.settings.saving"))
            return
        if not self._saved:
            self.context.set_language(self._original_language)
            setter = getattr(self.context, "set_appearance", None)
            if callable(setter):
                setter(
                    theme=self._original_theme,
                    accent_color=self._original_accent_color,
                    background_image=self._original_background_image,
                    background_opacity=self._original_background_opacity,
                    background_blur=self._original_background_blur,
                )
            else:
                self.context.set_theme(self._original_theme)
        super().reject()

    def _preview_language(self, _index: int) -> None:
        if not self._loading:
            self.context.set_language(str(self.language_combo.currentData()))

    def _preview_theme(self, _index: int) -> None:
        if not self._loading:
            self._preview_appearance()

    def _preview_background_sliders(self, _value: int) -> None:
        if not self._loading:
            self._refresh_appearance_controls()
            self._preview_appearance()

    def _preview_appearance(self) -> None:
        setter = getattr(self.context, "set_appearance", None)
        theme = str(self.theme_combo.currentData())
        if callable(setter):
            setter(
                theme=theme,
                accent_color=self._selected_accent_color,
                background_image=self._selected_background_image,
                background_opacity=self.opacity_slider.value(),
                background_blur=self.blur_slider.value(),
            )
        else:
            self.context.set_theme(theme)

    def _select_accent_color(self, color_hex: str | None) -> None:
        self._selected_accent_color = normalize_accent_color(color_hex)
        self._refresh_appearance_controls()
        if not self._loading:
            self._preview_appearance()

    def _pick_custom_accent(self) -> None:
        initial = QColor(self._selected_accent_color or self.context.tokens.accent_primary)
        chosen = QColorDialog.getColor(
            initial,
            self,
            self._tr_fallback("ui.d.settings.accent_custom", "选择自定义按钮颜色"),
        )
        if chosen.isValid():
            self._select_accent_color(chosen.name().upper())

    def _upload_background_image(self) -> None:
        start_dir = (
            str(self._selected_background_image.parent)
            if self._selected_background_image is not None
            else str(Path.home())
        )
        selected, _ = QFileDialog.getOpenFileName(
            self,
            self._tr_fallback("ui.d.settings.background_upload", "选择背景图片"),
            start_dir,
            "Images (*.png *.jpg *.jpeg *.webp *.bmp)",
        )
        if not selected:
            return
        reader = QImageReader(selected)
        if not reader.canRead():
            self.context.error.emit(
                self._tr_fallback(
                    "ui.d.settings.background_invalid",
                    "所选图片无法读取或格式不受支持。",
                )
            )
            return
        self._selected_background_image = Path(selected)
        self._refresh_appearance_controls()
        if not self._loading:
            self._preview_appearance()

    def _clear_background_image(self) -> None:
        self._selected_background_image = None
        self._refresh_appearance_controls()
        if not self._loading:
            self._preview_appearance()

    def _refresh_appearance_controls(self) -> None:
        selected_accent = self._selected_accent_color
        for swatch, color_hex in self.accent_preset_buttons:
            is_selected = selected_accent == color_hex
            ring = "#FFFFFF" if is_selected else "rgba(255, 255, 255, 0.25)"
            border_px = 2 if is_selected else 1
            swatch.setStyleSheet(
                f"QPushButton {{ background-color: {color_hex}; border: {border_px}px solid {ring};"
                " border-radius: 6px; padding: 0px; min-height: 24px; }"
            )
        self.accent_value_label.setText(
            selected_accent or self._tr_fallback("ui.d.settings.accent_default_badge", "默认主题蓝")
        )
        has_bg = self._selected_background_image is not None
        self.background_clear_button.setEnabled(has_bg)
        self.opacity_slider.setEnabled(has_bg)
        self.blur_slider.setEnabled(has_bg)
        self.background_value_label.setText(
            self._selected_background_image.name
            if self._selected_background_image is not None
            else self._tr_fallback("ui.d.settings.background_none", "未设置（使用主题纯色画布）")
        )
        self.background_value_label.setToolTip(
            str(self._selected_background_image) if self._selected_background_image else ""
        )
        self.opacity_value_label.setText(f"{self.opacity_slider.value()}%")
        self.blur_value_label.setText(f"{self.blur_slider.value()} px")

    @staticmethod
    def _persist_background_file(facade: Any, source: Path | None) -> Path | None:
        if source is None:
            return None
        resolved_source = Path(source).expanduser().resolve(strict=False)
        if not resolved_source.is_file():
            return None
        app_paths = getattr(facade, "app_paths", None)
        data_dir = getattr(app_paths, "data_dir", None)
        if data_dir is None:
            return resolved_source
        bg_dir = (Path(data_dir) / "backgrounds").resolve(strict=False)
        if resolved_source.is_relative_to(bg_dir):
            return resolved_source
        bg_dir.mkdir(parents=True, exist_ok=True)
        suffix = resolved_source.suffix.lower()
        if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".bmp"}:
            suffix = ".png"
        target = bg_dir / f"custom_bg{suffix}"
        for old in bg_dir.glob("custom_bg.*"):
            if old != target:
                with contextlib.suppress(OSError):
                    old.unlink()
        shutil.copy2(resolved_source, target)
        return target

    def _tr_fallback(self, key: str, fallback: str) -> str:
        text = self.context.tr(key)
        return fallback if text == key else text

    def _busy_changed(self, busy: bool) -> None:
        self.save_button.setEnabled(not busy and not self._saving)
        self.legacy_import_button.setEnabled(not busy and not self._legacy_import_running)

    def _legacy_import_finished(self, _status: str) -> None:
        self._legacy_import_running = False
        self._busy_changed(self.context.busy)

    def _populate_profiles(
        self,
        state: WorkbenchState,
        *,
        selected_id: str | None,
    ) -> None:
        with QSignalBlocker(self.profile_combo):
            self.profile_combo.clear()
            for profile in state.catalogue.profiles:
                self.profile_combo.addItem(
                    self._profile_item_text(profile),
                    profile.profile_id,
                )
            if selected_id is not None:
                self._set_combo_data(self.profile_combo, selected_id)

    def _retranslate_profile_items(self) -> None:
        profiles = {
            profile.profile_id: profile for profile in self.context.state.catalogue.profiles
        }
        for row in range(self.profile_combo.count()):
            profile_id = self.profile_combo.itemData(row)
            profile = profiles.get(profile_id)
            if profile is not None:
                self.profile_combo.setItemText(row, self._profile_item_text(profile))

    def _profile_item_text(self, profile: Any) -> str:
        kind = (
            self.context.tr("ui.d.settings.profile_online")
            if profile.online
            else self.context.tr("ui.d.settings.profile_offline")
        )
        suffix = f" - {profile.nickname}" if profile.nickname else ""
        return f"{profile.profile_id} ({kind}{suffix})"

    def _render_migration_status(self) -> None:
        report = self._last_legacy_report
        if report is None:
            return
        self.migration_status_label.setText(
            self.context.tr(
                "ui.d.settings.legacy_imported",
                presets=len(report.imported_presets),
                paths=len(report.imported_paths),
            )
        )

    def _schedule_path_status_check(
        self,
        _text: str = "",
        *,
        delay_ms: int | None = None,
    ) -> None:
        """只捕获路径输入并安排后台目录检查。"""
        if self._loading:
            return
        self._path_status_generation += 1
        if self._path_status_job_key is not None:
            self.context.cancel_job(self._path_status_job_key)
            self._path_status_job_key = None
        for key in _PATH_KEYS:
            self._path_statuses[key] = "checking"
            self._path_status_errors.pop(key, None)
        self._render_path_statuses()
        interval = self.PATH_STATUS_DEBOUNCE_MS if delay_ms is None else delay_ms
        if interval <= 0:
            self._path_status_timer.stop()
            self._submit_path_status_check()
        else:
            self._path_status_timer.start(interval)

    def _submit_path_status_check(self) -> None:
        """把不可变路径快照交给 worker，并绑定当前代次。"""
        generation = self._path_status_generation
        values = tuple(
            (
                key,
                self._optional_path(self.path_edits[key].text()),
            )
            for key in _PATH_KEYS
        )

        def work(_job: Any) -> _PathCheckBatch:
            items: list[_PathCheckItem] = []
            for key, path in values:
                if path is None:
                    items.append(_PathCheckItem(key=key, state="valid"))
                    continue
                try:
                    state: PathCheckState = "valid" if path.is_dir() else "invalid"
                    detail = None
                except Exception as exc:
                    state = "error"
                    detail = str(exc)
                items.append(_PathCheckItem(key=key, state=state, detail=detail))
            return _PathCheckBatch(generation=generation, items=tuple(items))

        key = f"settings.path-status.{id(self)}.{generation}"
        self._path_status_job_key = key
        accepted = self.context.run_job(
            key,
            work,
            on_success=self._path_status_ready,
            on_error=lambda message: self._path_status_failed(
                generation,
                message,
            ),
        )
        if not accepted and generation == self._path_status_generation:
            self._path_status_failed(
                generation,
                self.context.tr("ui.d.settings.path_check_unavailable"),
            )

    def _path_status_ready(self, result: _PathCheckBatch) -> None:
        if result.generation != self._path_status_generation:
            return
        self._path_status_job_key = None
        for item in result.items:
            self._path_statuses[item.key] = item.state
            if item.detail:
                self._path_status_errors[item.key] = item.detail
            else:
                self._path_status_errors.pop(item.key, None)
        self._render_path_statuses()

    def _path_status_failed(self, generation: int, detail: str) -> None:
        if generation != self._path_status_generation:
            return
        self._path_status_job_key = None
        for key in _PATH_KEYS:
            self._path_statuses[key] = "error"
            self._path_status_errors[key] = detail
        self._render_path_statuses()

    def _render_path_statuses(self) -> None:
        key_by_state = {
            "checking": "ui.d.settings.path_checking",
            "valid": "ui.d.settings.path_valid",
            "invalid": "ui.d.settings.path_invalid",
            "error": "ui.d.settings.path_error",
        }
        for key in _PATH_KEYS:
            state = self._path_statuses.get(key, "checking")
            label = self.path_labels.get(key)
            if label is not None:
                label.setText(self.context.tr(key_by_state[state]))
                label.setProperty("pathState", state)
                label.setToolTip(self._path_status_errors.get(key, ""))
                label_style = label.style()
                label_style.unpolish(label)
                label_style.polish(label)
            edit = self.path_edits.get(key)
            if edit is not None:
                edit.setProperty("pathState", state)
                edit_style = edit.style()
                edit_style.unpolish(edit)
                edit_style.polish(edit)

    def _on_game_path_changed(self, _text: str = "") -> None:
        if self._loading:
            return
        if not self._local_mods_custom:
            game_path = self._optional_path(self.game_path_edit.text())
            derived = str(game_path / "mods") if game_path is not None else ""
            with QSignalBlocker(self.local_mods_path_edit):
                self.local_mods_path_edit.setText(derived)
                self.local_mods_path_edit.setCursorPosition(0)
        self._refresh_local_mods_hint()

    def _on_local_mods_text_changed(self, _text: str = "") -> None:
        if self._loading:
            return
        entered = self._optional_path(self.local_mods_path_edit.text())
        game_path = self._optional_path(self.game_path_edit.text())
        default_dir = game_path / "mods" if game_path is not None else None
        if entered is None:
            self._local_mods_custom = False
        elif default_dir is not None:
            self._local_mods_custom = self._normalized_path_key(
                entered
            ) != self._normalized_path_key(default_dir)
        else:
            self._local_mods_custom = True
        self._refresh_local_mods_hint()

    def _refresh_local_mods_hint(self) -> None:
        entered = self._optional_path(self.local_mods_path_edit.text())
        game_path = self._optional_path(self.game_path_edit.text())
        default_dir = game_path / "mods" if game_path is not None else None
        is_override = (
            entered is not None
            and default_dir is not None
            and self._normalized_path_key(entered) != self._normalized_path_key(default_dir)
        )
        self.local_mods_override_hint.setVisible(is_override)

    @staticmethod
    def _normalized_path_key(path: Path) -> str:
        return str(path.expanduser().resolve(strict=False)).casefold()

    def _browse_game(self) -> None:
        self._browse_directory(self.game_path_edit)

    def _browse_local_mods(self) -> None:
        self._browse_directory(self.local_mods_path_edit)

    def _open_local_mods(self) -> None:
        target = self._optional_path(self.local_mods_path_edit.text())
        if target is None:
            game_path = self._optional_path(self.game_path_edit.text())
            target = game_path / "mods" if game_path is not None else None
        if target is not None:
            self.context.open_directory(target)

    def _browse_workshop(self) -> None:
        self._browse_directory(self.workshop_path_edit)

    def _browse_docs(self) -> None:
        self._browse_directory(self.docs_path_edit)

    def _browse_legacy(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            self.context.tr("ui.d.settings.legacy_path"),
            self.legacy_path_edit.text(),
            self.context.tr("ui.d.settings.json_filter"),
        )
        if selected:
            self.legacy_path_edit.setText(selected)

    def _browse_directory(self, target: QLineEdit) -> None:
        selected = QFileDialog.getExistingDirectory(
            self,
            self.context.tr("ui.d.settings.browse"),
            target.text(),
        )
        if selected:
            target.setText(selected)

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
        if box.clickedButton() is save:
            return "save"
        if box.clickedButton() is discard:
            return "discard"
        if box.clickedButton() is cancel:
            return "cancel"
        return "cancel"

    @staticmethod
    def _optional_path(value: str) -> Path | None:
        stripped = value.strip()
        return Path(stripped).expanduser() if stripped else None

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: object) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _disconnect_context(self, _result: int) -> None:
        self._closed = True
        self._path_status_timer.stop()
        if self._path_status_job_key is not None:
            self.context.cancel_job(self._path_status_job_key)
            self._path_status_job_key = None
        self.context.cancel_job("ui.d.settings.check_update")
        with contextlib.suppress(RuntimeError, TypeError):
            self.context.language_changed.disconnect(self.retranslate_ui)
        with contextlib.suppress(RuntimeError, TypeError):
            self.context.busy_changed.disconnect(self._busy_changed)
