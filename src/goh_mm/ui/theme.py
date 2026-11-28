"""Tactical Workbench 主题 Token 与 QSS 生成。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Literal

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

ThemeName = Literal["tactical_dark", "clean_light", "follow_system"]
ResolvedThemeName = Literal["tactical_dark", "clean_light"]
IconColorRole = Literal[
    "primary",
    "secondary",
    "muted",
    "accent",
    "accent_hover",
    "on_accent",
    "ok",
    "info",
    "warning",
    "high",
    "critical",
    "duplicate",
]


@dataclass(frozen=True, slots=True)
class ThemeTokens:
    """一套完整、不可变的界面颜色与尺寸。"""

    name: ResolvedThemeName
    bg_canvas: str
    bg_surface: str
    bg_elevated: str
    bg_selected: str
    border_subtle: str
    border_focus: str
    text_primary: str
    text_secondary: str
    text_muted: str
    accent_primary: str
    accent_hover: str
    status_ok: str
    status_critical: str
    status_high: str
    status_medium: str
    status_duplicate: str
    bg_hover: str = "#2A2F29"
    border_strong: str = "#3F463D"
    accent_soft: str = "#17253B"
    ok_soft: str = "#132D22"
    high_soft: str = "#362412"
    critical_soft: str = "#36191B"
    medium_soft: str = "#172A45"
    bg_header: str = ""
    bg_sidebar: str = ""
    ui_font_stack: str = '"Microsoft YaHei UI", "Segoe UI Variable", "Segoe UI", sans-serif'
    mono_font_stack: str = '"Cascadia Mono", "Consolas", "Microsoft YaHei UI", monospace'
    page_title_px: float = 17.0
    section_title_px: float = 13.5
    body_px: float = 13.0
    secondary_px: float = 11.5
    mono_px: float = 12.0
    grid_step: int = 4
    page_padding: int = 16
    panel_spacing: int = 12
    control_radius: int = 8
    card_radius: int = 10
    badge_radius: int = 10
    button_height: int = 32
    primary_button_height: int = 34
    row_with_thumbnail_height: int = 52
    row_compact_height: int = 36
    on_accent: str = "#FFFFFF"

    @property
    def header_bg(self) -> str:
        """顶部一体导航栏底色。"""
        return self.bg_header or self.bg_surface

    @property
    def sidebar_bg(self) -> str:
        """出战加载顺序侧栏底色。"""
        return self.bg_sidebar or self.bg_surface

    def status_color(self, severity: str) -> str:
        """把控件语义状态映射为规定颜色。"""
        return {
            "neutral": self.text_secondary,
            "ok": self.status_ok,
            "info": self.status_medium,
            "medium": self.status_medium,
            "warning": self.status_high,
            "high": self.status_high,
            "critical": self.status_critical,
            "duplicate": self.status_duplicate,
        }.get(severity, self.text_secondary)

    def icon_color(self, role: IconColorRole = "primary") -> str:
        """把图标语义角色映射到当前主题颜色。"""
        colors = {
            "primary": self.text_primary,
            "secondary": self.text_secondary,
            "muted": self.text_muted,
            "accent": self.accent_primary,
            "accent_hover": self.accent_hover,
            "on_accent": self.on_accent,
            "ok": self.status_ok,
            "info": self.status_medium,
            "warning": self.status_high,
            "high": self.status_high,
            "critical": self.status_critical,
            "duplicate": self.status_duplicate,
        }
        try:
            return colors[role]
        except KeyError as exc:
            raise ValueError(f"未知图标颜色角色：{role}") from exc


PRESET_ACCENT_COLORS: tuple[tuple[str, str], ...] = (
    ("默认钴蓝", "#2563EB"),
    ("战术琥珀", "#D97706"),
    ("装甲翠绿", "#059669"),
    ("铁血绯红", "#DC2626"),
    ("深空紫罗兰", "#7C3AED"),
    ("冷钢青", "#0891B2"),
    ("炽热玫瑰", "#E11D48"),
    ("石墨钢灰", "#475569"),
)

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def normalize_accent_color(value: str | None) -> str | None:
    """校验并规范化 `#RRGGBB` 自定义强调色，不合法时返回 None。"""
    if value is None:
        return None
    cleaned = value.strip()
    if not _HEX_COLOR_RE.fullmatch(cleaned):
        return None
    return cleaned.upper()


def _relative_luminance(hex_color: str) -> float:
    color = QColor(hex_color)
    channels: list[float] = []
    for comp in (color.redF(), color.greenF(), color.blueF()):
        channels.append(comp / 12.92 if comp <= 0.03928 else ((comp + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(first: str, second: str) -> float:
    lum_a = _relative_luminance(first)
    lum_b = _relative_luminance(second)
    high, low = max(lum_a, lum_b), min(lum_a, lum_b)
    return (high + 0.05) / (low + 0.05)


def _blend_hex(base_hex: str, overlay_hex: str, ratio: float) -> str:
    weight = max(0.0, min(1.0, ratio))
    a = QColor(base_hex)
    b = QColor(overlay_hex)
    r = round(a.red() * (1.0 - weight) + b.red() * weight)
    g = round(a.green() * (1.0 - weight) + b.green() * weight)
    bl = round(a.blue() * (1.0 - weight) + b.blue() * weight)
    return f"#{r:02X}{g:02X}{bl:02X}"


def _rgba_css(hex_color: str, alpha_0_to_255: int) -> str:
    color = QColor(hex_color)
    alpha = max(0, min(255, alpha_0_to_255))
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha})"


def customize_theme_tokens(
    base: ThemeTokens,
    *,
    accent_color: str | None = None,
) -> ThemeTokens:
    """根据用户自定义强调色自动派生悬停、柔和选中、焦点框与高对比前景文字色。"""
    normalized = normalize_accent_color(accent_color)
    if normalized is None:
        return base
    is_dark = base.name == "tactical_dark"
    hover = (
        _blend_hex(normalized, "#FFFFFF", 0.14)
        if is_dark
        else _blend_hex(normalized, "#000000", 0.12)
    )
    focus = _blend_hex(normalized, "#FFFFFF", 0.18) if is_dark else normalized
    accent_soft = _blend_hex(base.bg_surface, normalized, 0.22 if is_dark else 0.14)
    bg_selected = _blend_hex(base.bg_surface, normalized, 0.28 if is_dark else 0.18)
    on_accent = (
        "#FFFFFF"
        if _contrast_ratio(normalized, "#FFFFFF") >= _contrast_ratio(normalized, "#141614")
        else "#141614"
    )
    return replace(
        base,
        accent_primary=normalized,
        accent_hover=hover,
        border_focus=focus,
        accent_soft=accent_soft,
        bg_selected=bg_selected,
        on_accent=on_accent,
    )


TACTICAL_DARK_TOKENS = ThemeTokens(
    name="tactical_dark",
    bg_canvas="#141614",
    bg_surface="#1B1E1B",
    bg_elevated="#232722",
    bg_selected="#1A2940",
    border_subtle="#2E332D",
    border_focus="#3B82F6",
    text_primary="#EFEFEA",
    text_secondary="#A1A89E",
    text_muted="#727970",
    accent_primary="#1D4ED8",
    accent_hover="#2563EB",
    status_ok="#34D399",
    status_critical="#F87171",
    status_high="#F59E0B",
    status_medium="#60A5FA",
    status_duplicate="#C084FC",
    bg_hover="#2A2F29",
    border_strong="#3F463D",
    accent_soft="#17253B",
    ok_soft="#132D22",
    high_soft="#362412",
    critical_soft="#36191B",
    medium_soft="#172A45",
    bg_header="#181B18",
    bg_sidebar="#171A17",
)

CLEAN_LIGHT_TOKENS = ThemeTokens(
    name="clean_light",
    bg_canvas="#F4F3EE",
    bg_surface="#FFFFFF",
    bg_elevated="#ECEAE2",
    bg_selected="#E8F0FE",
    border_subtle="#E0DDD3",
    border_focus="#2563EB",
    text_primary="#17181A",
    text_secondary="#5B5E63",
    text_muted="#85888E",
    accent_primary="#2563EB",
    accent_hover="#1D4ED8",
    status_ok="#15803D",
    status_critical="#DC2626",
    status_high="#D97706",
    status_medium="#2563EB",
    status_duplicate="#7C3AED",
    bg_hover="#E4E1D6",
    border_strong="#C7C3B6",
    accent_soft="#DBEAFE",
    ok_soft="#E6F6ED",
    high_soft="#FDF1E4",
    critical_soft="#FDEAEB",
    medium_soft="#E8F1FD",
    bg_header="#ECEAE2",
    bg_sidebar="#EFECE5",
)

TOKENS_BY_THEME: dict[ResolvedThemeName, ThemeTokens] = {
    "tactical_dark": TACTICAL_DARK_TOKENS,
    "clean_light": CLEAN_LIGHT_TOKENS,
}


def normalize_theme_name(value: str) -> ThemeName:
    """校验并规范化主题偏好。"""
    normalized = value.strip().casefold()
    if normalized in {"tactical_dark", "clean_light", "follow_system"}:
        return normalized
    raise ValueError(f"主题不受支持：{value}")


def system_color_scheme() -> ResolvedThemeName:
    """读取当前系统明暗偏好，无法识别时使用 Tactical Dark。"""
    app = QGuiApplication.instance()
    if not isinstance(app, QApplication):
        return "tactical_dark"
    try:
        scheme = app.styleHints().colorScheme()
    except (AttributeError, RuntimeError):
        return "tactical_dark"
    return "clean_light" if scheme is Qt.ColorScheme.Light else "tactical_dark"


def resolve_theme_tokens(
    preference: str,
    *,
    system_scheme: ResolvedThemeName | None = None,
) -> ThemeTokens:
    """按配置偏好解析实际主题 Token。"""
    normalized = normalize_theme_name(preference)
    resolved: ResolvedThemeName
    if normalized == "follow_system":
        resolved = system_scheme or system_color_scheme()
    else:
        resolved = normalized
    return TOKENS_BY_THEME[resolved]


def build_palette(tokens: ThemeTokens) -> QPalette:
    """构建原生控件也使用的完整主题调色板。"""
    palette = QPalette()
    for group in (
        QPalette.ColorGroup.Active,
        QPalette.ColorGroup.Inactive,
    ):
        palette.setColor(group, QPalette.ColorRole.Window, QColor(tokens.bg_canvas))
        palette.setColor(group, QPalette.ColorRole.WindowText, QColor(tokens.text_primary))
        palette.setColor(group, QPalette.ColorRole.Base, QColor(tokens.bg_surface))
        palette.setColor(group, QPalette.ColorRole.AlternateBase, QColor(tokens.bg_elevated))
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, QColor(tokens.bg_elevated))
        palette.setColor(group, QPalette.ColorRole.ToolTipText, QColor(tokens.text_primary))
        palette.setColor(group, QPalette.ColorRole.Text, QColor(tokens.text_primary))
        palette.setColor(group, QPalette.ColorRole.Button, QColor(tokens.bg_elevated))
        palette.setColor(group, QPalette.ColorRole.ButtonText, QColor(tokens.text_primary))
        palette.setColor(group, QPalette.ColorRole.BrightText, QColor(tokens.status_critical))
        palette.setColor(group, QPalette.ColorRole.Highlight, QColor(tokens.bg_selected))
        palette.setColor(group, QPalette.ColorRole.HighlightedText, QColor(tokens.text_primary))
        palette.setColor(group, QPalette.ColorRole.Link, QColor(tokens.status_medium))
        palette.setColor(group, QPalette.ColorRole.LinkVisited, QColor(tokens.status_duplicate))
        palette.setColor(group, QPalette.ColorRole.PlaceholderText, QColor(tokens.text_muted))
        palette.setColor(group, QPalette.ColorRole.Light, QColor(tokens.bg_elevated))
        palette.setColor(group, QPalette.ColorRole.Midlight, QColor(tokens.border_subtle))
        palette.setColor(group, QPalette.ColorRole.Mid, QColor(tokens.border_subtle))
        palette.setColor(group, QPalette.ColorRole.Dark, QColor(tokens.bg_canvas))
        palette.setColor(group, QPalette.ColorRole.Shadow, QColor(tokens.bg_canvas))
    disabled = QPalette.ColorGroup.Disabled
    palette.setColor(disabled, QPalette.ColorRole.Window, QColor(tokens.bg_canvas))
    palette.setColor(disabled, QPalette.ColorRole.WindowText, QColor(tokens.text_muted))
    palette.setColor(disabled, QPalette.ColorRole.Base, QColor(tokens.bg_surface))
    palette.setColor(disabled, QPalette.ColorRole.Text, QColor(tokens.text_muted))
    palette.setColor(disabled, QPalette.ColorRole.Button, QColor(tokens.bg_elevated))
    palette.setColor(disabled, QPalette.ColorRole.ButtonText, QColor(tokens.text_muted))
    palette.setColor(disabled, QPalette.ColorRole.Highlight, QColor(tokens.bg_elevated))
    palette.setColor(disabled, QPalette.ColorRole.HighlightedText, QColor(tokens.text_muted))
    palette.setColor(disabled, QPalette.ColorRole.PlaceholderText, QColor(tokens.text_muted))
    return palette


def build_stylesheet(
    tokens: ThemeTokens,
    *,
    has_background_image: bool = False,
    background_opacity: int = 78,
) -> str:
    """生成覆盖共享控件的高信噪比 Tactical Workbench v2 QSS，支持磨砂透明壁纸层。"""
    opacity_pct = max(30, min(95, int(background_opacity)))
    panel_alpha = min(246, round(min(98, opacity_pct + 10) * 2.55))
    elevated_alpha = min(248, round(min(98, opacity_pct + 14) * 2.55))
    bar_alpha = min(245, round(min(97, opacity_pct + 12) * 2.55))

    main_bg = "transparent" if has_background_image else tokens.bg_canvas
    surface_bg = (
        _rgba_css(tokens.bg_surface, panel_alpha) if has_background_image else tokens.bg_surface
    )
    elevated_bg = (
        _rgba_css(tokens.bg_elevated, elevated_alpha)
        if has_background_image
        else tokens.bg_elevated
    )
    header_bg = _rgba_css(tokens.header_bg, bar_alpha) if has_background_image else tokens.header_bg
    sidebar_bg = (
        _rgba_css(tokens.sidebar_bg, panel_alpha) if has_background_image else tokens.sidebar_bg
    )
    pane_bg = (
        _rgba_css(tokens.bg_surface, panel_alpha) if has_background_image else tokens.bg_surface
    )

    transparent_containers = (
        """
QWidget#mainCentral, QStackedWidget, QWidget#modsPage,
QWidget#conflictsPage, QWidget#savesPage, QWidget#diagnosticsPage, QWidget#workbenchPage,
QFrame#cataloguePanel {
    background-color: transparent;
}
"""
        if has_background_image
        else ""
    )

    return f"""
QWidget {{
    color: {tokens.text_primary};
    font-family: {tokens.ui_font_stack};
    font-size: {tokens.body_px:g}px;
}}
QMainWindow {{
    background-color: {main_bg};
}}
QDialog {{
    background-color: {tokens.bg_canvas};
}}
QStackedWidget, QTabWidget {{
    background-color: {main_bg};
}}
{transparent_containers}QAbstractScrollArea {{
    background-color: {surface_bg};
    border: 1px solid {tokens.border_subtle};
}}
QAbstractScrollArea::corner {{
    background-color: {surface_bg};
}}
QScrollArea {{
    background: transparent;
    border: 0;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}
QFrame#Surface, QWidget#Surface {{
    background-color: {surface_bg};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.card_radius}px;
}}
QFrame#Elevated, QWidget#Elevated {{
    background-color: {elevated_bg};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
}}
QFrame#CommandBar, QFrame#TopHeaderBar {{
    background-color: {header_bg};
    border: 0;
    border-bottom: 1px solid {tokens.border_subtle};
    border-radius: 0px;
}}
QFrame#SidebarContainer, QFrame#LoadoutSidebar {{
    background-color: {sidebar_bg};
    border: 0;
    border-right: 1px solid {tokens.border_subtle};
    border-radius: 0px;
}}
QFrame#InspectorPanel {{
    background-color: {surface_bg};
    border: 0;
    border-left: 1px solid {tokens.border_subtle};
    border-radius: 0px;
}}
QFrame#SummaryStrip {{
    background-color: {elevated_bg};
    border: 0;
    border-top: 1px solid {tokens.border_subtle};
    border-radius: 0px;
}}
QFrame#EmptyLoadoutCard {{
    background-color: {surface_bg};
    border: 1px dashed {tokens.border_strong};
    border-radius: {tokens.card_radius}px;
}}
QFrame#SidebarDivider {{
    background-color: {tokens.border_subtle};
    border: 0;
    max-height: 1px;
    min-height: 1px;
}}
QFrame#MetricCard {{
    background-color: {surface_bg};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.card_radius}px;
}}
QFrame#MetricCard:hover {{
    background-color: {tokens.bg_hover};
    border-color: {tokens.border_strong};
}}
QFrame#MetricCard[active="true"] {{
    background-color: {tokens.bg_selected};
    border: 2px solid {tokens.border_focus};
}}
QLabel#PageTitle {{
    color: {tokens.text_primary};
    font-size: {tokens.page_title_px:g}px;
    font-weight: 700;
}}
QLabel#SectionTitle {{
    color: {tokens.text_primary};
    font-size: {tokens.section_title_px:g}px;
    font-weight: 600;
}}
QLabel#Secondary {{
    color: {tokens.text_secondary};
    font-size: {tokens.secondary_px:g}px;
    font-weight: 500;
}}
QLabel#Secondary[pathState="checking"] {{
    color: {tokens.text_muted};
}}
QLabel#Secondary[pathState="valid"] {{
    color: {tokens.status_ok};
    font-weight: 600;
}}
QLabel#Secondary[pathState="invalid"], QLabel#Secondary[pathState="error"] {{
    color: {tokens.status_critical};
    font-weight: 600;
}}
QLabel#Muted {{
    color: {tokens.text_muted};
    font-size: {tokens.secondary_px:g}px;
}}
QLabel#MonoValue {{
    color: {tokens.text_secondary};
    font-family: {tokens.mono_font_stack};
    font-size: {tokens.mono_px:g}px;
}}
QLabel#DetailValue[invalid="true"] {{
    color: {tokens.status_critical};
    font-weight: 600;
}}
QPushButton {{
    min-height: {tokens.button_height}px;
    padding: 0 14px;
    color: {tokens.text_primary};
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
}}
QPushButton:hover {{
    background-color: {tokens.bg_hover};
    border-color: {tokens.border_focus};
}}
QPushButton:pressed {{
    background-color: {tokens.bg_selected};
}}
QPushButton:disabled {{
    color: {tokens.text_muted};
    background-color: {tokens.bg_surface};
    border-color: {tokens.border_subtle};
}}
QPushButton[primary="true"] {{
    min-height: {tokens.primary_button_height}px;
    color: {tokens.on_accent};
    background-color: {tokens.accent_primary};
    border: 1px solid {tokens.accent_primary};
    font-weight: 600;
}}
QPushButton[primary="true"]:hover {{
    background-color: {tokens.accent_hover};
    border-color: {tokens.accent_hover};
}}
QPushButton[primary="true"]:disabled {{
    color: {tokens.text_muted};
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_subtle};
}}
QPushButton[danger="true"] {{
    color: {tokens.status_critical};
    background-color: {tokens.critical_soft};
    border: 1px solid {tokens.status_critical};
    font-weight: 600;
}}
QPushButton[danger="true"]:hover {{
    background-color: {tokens.status_critical};
    color: {tokens.text_primary};
}}
QPushButton#launchButton {{
    border-top-right-radius: 0px;
    border-bottom-right-radius: 0px;
    padding: 0 16px;
}}
QToolButton#launchMenuButton {{
    min-height: {tokens.primary_button_height}px;
    min-width: 28px;
    padding: 0 6px;
    color: {tokens.on_accent};
    background-color: {tokens.accent_primary};
    border: 1px solid {tokens.accent_primary};
    border-left: 1px solid rgba(255, 255, 255, 0.28);
    border-top-left-radius: 0px;
    border-bottom-left-radius: 0px;
    border-top-right-radius: {tokens.control_radius}px;
    border-bottom-right-radius: {tokens.control_radius}px;
}}
QToolButton#launchMenuButton:hover {{
    background-color: {tokens.accent_hover};
    border-color: {tokens.accent_hover};
}}
QToolButton#launchMenuButton:disabled {{
    color: {tokens.text_muted};
    background-color: {tokens.bg_elevated};
    border-color: {tokens.border_subtle};
}}
QToolButton#launchMenuButton::menu-indicator {{
    image: none;
    width: 0px;
}}
QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit, QTextBrowser {{
    background-color: {tokens.bg_surface};
    color: {tokens.text_primary};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
    padding: 5px 9px;
    selection-background-color: {tokens.bg_selected};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus,
QPlainTextEdit:focus, QTextEdit:focus, QTextBrowser:focus {{
    border: 2px solid {tokens.border_focus};
    padding: 4px 8px;
}}
QLineEdit[pathState="valid"] {{
    border-color: {tokens.status_ok};
}}
QLineEdit[pathState="invalid"], QLineEdit[pathState="error"] {{
    border-color: {tokens.status_critical};
}}
QComboBox {{
    min-height: 22px;
    padding-right: 28px;
}}
QComboBox::drop-down {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 24px;
    border-left: 1px solid {tokens.border_subtle};
    border-top-right-radius: {tokens.control_radius}px;
    border-bottom-right-radius: {tokens.control_radius}px;
    background-color: {tokens.bg_elevated};
}}
QComboBox::drop-down:hover {{
    background-color: {tokens.bg_hover};
}}
QComboBox::down-arrow {{
    width: 0px;
    height: 0px;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 5px solid {tokens.text_secondary};
}}
QSpinBox {{
    min-height: 22px;
    padding-right: 22px;
}}
QSpinBox::up-button, QSpinBox::down-button {{
    subcontrol-origin: border;
    width: 18px;
    border-left: 1px solid {tokens.border_subtle};
    background-color: {tokens.bg_elevated};
}}
QSpinBox::up-button {{
    subcontrol-position: top right;
    border-top-right-radius: {tokens.control_radius}px;
}}
QSpinBox::down-button {{
    subcontrol-position: bottom right;
    border-bottom-right-radius: {tokens.control_radius}px;
}}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {{
    background-color: {tokens.bg_hover};
}}
QSpinBox::up-arrow {{
    width: 0px;
    height: 0px;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-bottom: 4px solid {tokens.text_secondary};
}}
QSpinBox::down-arrow {{
    width: 0px;
    height: 0px;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 4px solid {tokens.text_secondary};
}}
QListView, QTreeView, QTableView {{
    background-color: {pane_bg};
    color: {tokens.text_primary};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
    outline: none;
}}
QListView::item:hover, QTreeView::item:hover, QTableView::item:hover {{
    background-color: {tokens.bg_hover};
}}
QListView::item:selected, QTreeView::item:selected, QTableView::item:selected {{
    background-color: {tokens.bg_selected};
}}
QListWidget#mainNavigation {{
    background-color: transparent;
    border: 0;
    border-radius: 0px;
    padding: 0px;
    outline: none;
}}
QListWidget#mainNavigation::item {{
    padding: 4px 10px;
    margin: 0px 2px;
    border: 1px solid transparent;
    border-radius: {tokens.control_radius}px;
    color: {tokens.text_secondary};
    font-weight: 500;
}}
QListWidget#mainNavigation::item:hover {{
    background-color: {tokens.bg_hover};
    color: {tokens.text_primary};
}}
QListWidget#mainNavigation::item:selected {{
    background-color: {tokens.accent_soft};
    border: 1px solid {tokens.border_focus};
    color: {tokens.text_primary};
    font-weight: 600;
}}
QHeaderView::section {{
    background-color: {tokens.bg_elevated};
    color: {tokens.text_secondary};
    border: 0;
    border-bottom: 1px solid {tokens.border_subtle};
    padding: 7px 8px;
    font-weight: 600;
}}
QMenu {{
    background-color: {tokens.bg_elevated};
    color: {tokens.text_primary};
    border: 1px solid {tokens.border_strong};
    border-radius: {tokens.control_radius}px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 20px 6px 12px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {tokens.bg_selected};
}}
QMenu::item:disabled {{
    color: {tokens.text_muted};
}}
QMenu::separator {{
    height: 1px;
    background-color: {tokens.border_subtle};
    margin: 4px 6px;
}}
QToolTip {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_focus};
    border-radius: 4px;
    padding: 5px 8px;
}}
QStatusBar {{
    background-color: {tokens.bg_surface};
    color: {tokens.text_secondary};
    border-top: 1px solid {tokens.border_subtle};
}}
QToolButton#settingsButton,
QToolButton#themeToggleButton,
QToolButton#moreActionsButton,
QToolButton#viewGridButton,
QToolButton#viewListButton {{
    color: {tokens.text_secondary};
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
    min-height: 28px;
    min-width: 28px;
    padding: 2px 8px;
}}
QToolButton#settingsButton:hover,
QToolButton#themeToggleButton:hover,
QToolButton#moreActionsButton:hover,
QToolButton#viewGridButton:hover,
QToolButton#viewListButton:hover {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_hover};
    border-color: {tokens.border_strong};
}}
QPushButton#shareCodeButton,
QPushButton#sponsorButton {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
    min-height: 28px;
    padding: 3px 12px;
    font-weight: 600;
}}
QPushButton#shareCodeButton:hover,
QPushButton#sponsorButton:hover {{
    background-color: {tokens.bg_hover};
    border-color: {tokens.border_strong};
}}
QPushButton#shareCodeButton:disabled {{
    color: {tokens.text_muted};
    background-color: {tokens.bg_surface};
    border-color: {tokens.border_subtle};
}}
QToolButton#viewGridButton:checked,
QToolButton#viewListButton:checked {{
    color: {tokens.on_accent};
    background-color: {tokens.accent_primary};
    border-color: {tokens.accent_primary};
}}
QToolButton {{
    color: {tokens.text_primary};
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: {tokens.control_radius}px;
    padding: 4px 8px;
}}
QToolButton:hover, QToolButton:checked {{
    background-color: {tokens.bg_hover};
    border-color: {tokens.border_subtle};
}}
QToolButton:disabled {{
    color: {tokens.text_muted};
}}
QCheckBox, QRadioButton {{
    color: {tokens.text_primary};
    spacing: 8px;
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {tokens.border_strong};
    border-radius: 4px;
    background-color: {tokens.bg_surface};
}}
QCheckBox::indicator:hover {{
    border-color: {tokens.border_focus};
}}
QCheckBox::indicator:checked {{
    background-color: {tokens.accent_primary};
    border-color: {tokens.accent_primary};
}}
QCheckBox::indicator:disabled {{
    background-color: {tokens.bg_elevated};
    border-color: {tokens.border_subtle};
}}
QRadioButton::indicator {{
    width: 15px;
    height: 15px;
    border: 1px solid {tokens.border_strong};
    border-radius: 8px;
    background-color: {tokens.bg_surface};
}}
QRadioButton::indicator:hover {{
    border-color: {tokens.border_focus};
}}
QRadioButton::indicator:checked {{
    background-color: {tokens.accent_primary};
    border: 3px solid {tokens.bg_surface};
}}
QGroupBox {{
    background-color: {tokens.bg_surface};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
    margin-top: 14px;
    padding: 12px 8px 8px;
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    left: 10px;
    color: {tokens.text_secondary};
    font-weight: 600;
    padding: 0 6px;
}}
QTabWidget::pane {{
    background-color: {tokens.bg_surface};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
}}
QTabBar {{
    background-color: transparent;
    color: {tokens.text_secondary};
    qproperty-drawBase: 0;
}}
QTabBar::tab {{
    background-color: {tokens.bg_elevated};
    color: {tokens.text_secondary};
    border: 1px solid {tokens.border_subtle};
    border-bottom: 0;
    border-top-left-radius: 4px;
    border-top-right-radius: 4px;
    padding: 7px 14px;
    margin-right: 2px;
}}
QTabBar::tab:hover {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_hover};
}}
QTabBar::tab:selected {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_surface};
    border-top: 2px solid {tokens.border_focus};
    font-weight: 600;
}}
QTabBar::scroller {{
    width: {tokens.button_height}px;
    background-color: {tokens.bg_elevated};
}}
QTabBar QToolButton {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_subtle};
}}
QComboBox QAbstractItemView {{
    background-color: {tokens.bg_elevated};
    color: {tokens.text_primary};
    selection-background-color: {tokens.bg_selected};
    border: 1px solid {tokens.border_strong};
    padding: 2px;
}}
QProgressBar {{
    color: {tokens.text_primary};
    background-color: {tokens.bg_surface};
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.control_radius}px;
    text-align: center;
    max-height: 6px;
}}
QProgressBar::chunk {{
    background-color: {tokens.accent_primary};
    border-radius: 3px;
}}
QSplitter::handle {{
    background-color: transparent;
}}
QSplitter::handle:horizontal {{
    width: 6px;
    border-left: 1px solid {tokens.border_subtle};
}}
QSplitter::handle:vertical {{
    height: 6px;
    border-top: 1px solid {tokens.border_subtle};
}}
QSplitter::handle:hover {{
    background-color: {tokens.accent_soft};
    border-color: {tokens.border_focus};
}}
QMenuBar {{
    background-color: {tokens.bg_elevated};
    color: {tokens.text_primary};
}}
QMenuBar::item:selected {{
    background-color: {tokens.bg_selected};
}}
QLabel#Badge[severity="neutral"] {{
    color: {tokens.text_secondary};
    background-color: {tokens.bg_elevated};
}}
QLabel#Badge[severity="ok"] {{
    color: {tokens.status_ok};
    background-color: {tokens.ok_soft};
    border-color: {tokens.status_ok};
}}
QLabel#Badge[severity="info"], QLabel#Badge[severity="medium"] {{
    color: {tokens.status_medium};
    background-color: {tokens.medium_soft};
    border-color: {tokens.status_medium};
}}
QLabel#Badge[severity="warning"], QLabel#Badge[severity="high"] {{
    color: {tokens.status_high};
    background-color: {tokens.high_soft};
    border-color: {tokens.status_high};
}}
QLabel#Badge[severity="critical"] {{
    color: {tokens.status_critical};
    background-color: {tokens.critical_soft};
    border-color: {tokens.status_critical};
}}
QLabel#Badge[severity="duplicate"] {{
    color: {tokens.status_duplicate};
    background-color: {tokens.bg_elevated};
    border-color: {tokens.status_duplicate};
}}
QLabel#Badge {{
    border: 1px solid {tokens.border_subtle};
    border-radius: {tokens.badge_radius}px;
    padding: 2px 8px;
    font-size: {tokens.secondary_px:g}px;
    font-weight: 600;
}}
QFrame#Toast {{
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_strong};
    border-left: 4px solid {tokens.status_ok};
    border-radius: {tokens.control_radius}px;
}}
QFrame#Toast[error="true"] {{
    border-left-color: {tokens.status_critical};
}}
QLabel#processStatus {{
    padding: 3px 10px;
    border-radius: {tokens.badge_radius}px;
    background-color: {tokens.bg_elevated};
    border: 1px solid {tokens.border_subtle};
    font-weight: 600;
    font-size: {tokens.secondary_px:g}px;
}}
QLabel#processStatus[severity="ok"] {{
    color: {tokens.status_ok};
    background-color: {tokens.ok_soft};
    border-color: {tokens.status_ok};
}}
QLabel#processStatus[severity="critical"] {{
    color: {tokens.status_critical};
    background-color: {tokens.critical_soft};
    border-color: {tokens.status_critical};
}}
QScrollBar:vertical {{
    background-color: {tokens.bg_canvas};
    width: 10px;
    margin: 0;
    border: 0;
}}
QScrollBar::handle:vertical {{
    background-color: {tokens.border_strong};
    border: 0;
    margin: 2px;
    min-height: 24px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{
    background-color: {tokens.border_focus};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
    background: transparent;
    border: 0;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background-color: transparent;
}}
QScrollBar::up-arrow:vertical, QScrollBar::down-arrow:vertical {{
    width: 0;
    height: 0;
    background: transparent;
}}
QScrollBar:horizontal {{
    background-color: {tokens.bg_canvas};
    height: 10px;
    margin: 0;
    border: 0;
}}
QScrollBar::handle:horizontal {{
    background-color: {tokens.border_strong};
    border: 0;
    margin: 2px;
    min-width: 24px;
    border-radius: 4px;
}}
QScrollBar::handle:horizontal:hover {{
    background-color: {tokens.border_focus};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
    background: transparent;
    border: 0;
}}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background-color: transparent;
}}
QScrollBar::left-arrow:horizontal, QScrollBar::right-arrow:horizontal {{
    width: 0;
    height: 0;
    background: transparent;
}}
QPlainTextEdit#Code, QTextEdit#Code, QTextBrowser#Code {{
    font-family: {tokens.mono_font_stack};
    font-size: {tokens.mono_px:g}px;
}}
""".strip()


def apply_stylesheet(
    app: QApplication,
    tokens: ThemeTokens,
    *,
    has_background_image: bool = False,
    background_opacity: int = 78,
) -> None:
    """把调色板与样式表一起应用到当前 QApplication。"""
    app.setPalette(build_palette(tokens))
    app.setStyleSheet(
        build_stylesheet(
            tokens,
            has_background_image=has_background_image,
            background_opacity=background_opacity,
        )
    )
