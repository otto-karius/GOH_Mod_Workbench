"""为无封面模组生成稳定、高质感的战术几何程序化底图（含 LRU 缓存）。"""

from __future__ import annotations

import hashlib
from collections import OrderedDict

import qtawesome as qta
from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap

from goh_mm.core.models import ModSource
from goh_mm.ui.theme import ThemeTokens

_COVER_CACHE: OrderedDict[tuple[str, str, int, int, float, str], QPixmap] = OrderedDict()
_COVER_CACHE_LIMIT = 256


def clear_tactical_cover_cache() -> None:
    """清空战术几何程序化封面缓存。"""
    _COVER_CACHE.clear()


def render_tactical_cover(
    ref_key: str,
    title: str,
    source: ModSource | None,
    size: QSize,
    tokens: ThemeTokens,
    ratio: float = 1.0,
) -> QPixmap:
    """绘制带主题配色、几何战术底纹、矢量徽标与来源角标的程序化封面。"""
    width = max(48, size.width())
    height = max(32, size.height())
    rounded_ratio = round(max(1.0, ratio), 2)
    cache_key = (
        ref_key,
        title[:24],
        width,
        height,
        rounded_ratio,
        f"{tokens.name}:{tokens.accent_primary}",
    )
    cached = _COVER_CACHE.get(cache_key)
    if cached is not None:
        _COVER_CACHE.move_to_end(cache_key)
        return cached

    pixel_w = max(48, round(width * rounded_ratio))
    pixel_h = max(32, round(height * rounded_ratio))
    pixmap = QPixmap(pixel_w, pixel_h)
    pixmap.fill(Qt.GlobalColor.transparent)

    digest = hashlib.sha256(ref_key.encode("utf-8", errors="ignore")).digest()
    pattern_kind = digest[0] % 4
    accent_seed = digest[1] % 3

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(rounded_ratio, rounded_ratio)

    is_dark = tokens.name == "tactical_dark"
    base_top = QColor(tokens.bg_elevated)
    base_bottom = QColor(tokens.bg_canvas)
    if is_dark:
        tint_colors = (
            QColor(tokens.accent_soft),
            QColor("#1A2622"),
            QColor("#20242E"),
        )
    else:
        tint_colors = (
            QColor("#E3E7EE"),
            QColor("#E5E7E1"),
            QColor("#E9E5DB"),
        )
    base_top = tint_colors[accent_seed]

    grad = QLinearGradient(0, 0, width, height)
    grad.setColorAt(0.0, base_top)
    grad.setColorAt(1.0, base_bottom)
    painter.fillRect(0, 0, width, height, grad)

    line_color = QColor(tokens.border_strong)
    line_color.setAlpha(110 if is_dark else 135)
    accent_line = QColor(tokens.border_focus)
    accent_line.setAlpha(95 if is_dark else 75)

    painter.setPen(QPen(line_color, 1.0))
    if pattern_kind == 0:
        # 1. 等高线地形弧线
        for step in range(1, 7):
            offset = step * 18.0
            path = QPainterPath(QPointF(-10, height * 0.25 + offset * 0.6))
            path.cubicTo(
                QPointF(width * 0.35, height * 0.05 + offset * 0.35),
                QPointF(width * 0.65, height * 0.85 - offset * 0.25),
                QPointF(width + 10, height * 0.35 + offset * 0.45),
            )
            painter.setPen(
                QPen(accent_line if step == 3 else line_color, 1.1 if step == 3 else 0.9)
            )
            painter.drawPath(path)
    elif pattern_kind == 1:
        # 2. 同心雷达坐标扫描
        center = QPointF(width * 0.56, height * 0.54)
        for radius in (18, 34, 52, 72, 96):
            painter.setPen(QPen(accent_line if radius == 52 else line_color, 1.0))
            painter.drawEllipse(center, radius, radius)
        painter.setPen(QPen(line_color, 0.8, Qt.PenStyle.DashLine))
        painter.drawLine(
            QPointF(center.x() - 105, center.y()), QPointF(center.x() + 105, center.y())
        )
        painter.drawLine(QPointF(center.x(), center.y() - 80), QPointF(center.x(), center.y() + 80))
    elif pattern_kind == 2:
        # 3. 正交军工测绘格栅与十字标尺
        step = 22
        for gx in range(step, width, step):
            painter.drawLine(gx, 0, gx, height)
        for gy in range(step, height, step):
            painter.drawLine(0, gy, width, gy)
        painter.setPen(QPen(accent_line, 1.4))
        cx, cy = width * 0.5, height * 0.5
        painter.drawLine(QPointF(cx - 18, cy), QPointF(cx + 18, cy))
        painter.drawLine(QPointF(cx, cy - 18), QPointF(cx, cy + 18))
    else:
        # 4. 信号波形与标线
        mid_y = height * 0.58
        painter.setPen(QPen(accent_line, 1.4))
        painter.drawLine(QPointF(0, mid_y), QPointF(width, mid_y))
        wave = QPainterPath(QPointF(0, mid_y))
        for step in range(1, 18):
            px = (width / 17.0) * step
            amp = ((digest[step % len(digest)] % 34) - 17) * 0.95
            wave.lineTo(QPointF(px, mid_y + amp))
        painter.setPen(QPen(line_color, 1.1))
        painter.drawPath(wave)

    # 右下微弱字母水印，增强大尺寸下辨识度（超小缩略图不绘制）
    clean_initial = ""
    for ch in title.strip():
        if ch.isalnum():
            clean_initial = ch.upper()
            break
    if width >= 140 and clean_initial:
        wm_font = QFont()
        wm_font.setFamily("Cascadia Mono")
        wm_font.setPixelSize(round(height * 0.34))
        wm_font.setBold(True)
        painter.setFont(wm_font)
        wm_color = QColor(tokens.text_primary)
        wm_color.setAlpha(20 if is_dark else 26)
        painter.setPen(wm_color)
        painter.drawText(
            QRectF(width - 68, height - 48, 56, 42),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
            clean_initial,
        )

    # 居中精致矢量图标圆章
    if width >= 90:
        badge_r = min(19.0, height * 0.17)
        cx, cy = width * 0.5, height * 0.5
        circle_bg = QColor(tokens.bg_surface)
        circle_bg.setAlpha(215 if is_dark else 230)
        painter.setBrush(circle_bg)
        painter.setPen(QPen(QColor(tokens.border_strong), 1.0))
        painter.drawEllipse(QPointF(cx, cy), badge_r, badge_r)

        icon_name = (
            "fa5s.globe"
            if source is ModSource.WORKSHOP
            else ("fa5s.cube" if source is ModSource.LOCAL else "fa5s.layer-group")
        )
        icon_size = max(12, round(badge_r * 0.95))
        icon = qta.icon(icon_name, color=tokens.border_focus)
        icon_px = icon.pixmap(QSize(icon_size, icon_size))
        painter.drawPixmap(
            round(cx - icon_size / 2),
            round(cy - icon_size / 2),
            icon_px,
        )

    painter.end()
    pixmap.setDevicePixelRatio(rounded_ratio)
    _COVER_CACHE[cache_key] = pixmap
    while len(_COVER_CACHE) > _COVER_CACHE_LIMIT:
        _COVER_CACHE.popitem(last=False)
    return pixmap


__all__ = ["clear_tactical_cover_cache", "render_tactical_cover"]
