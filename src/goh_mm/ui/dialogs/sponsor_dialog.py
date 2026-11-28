"""内置微信赞赏码展示弹窗。"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from goh_mm.core.resource_paths import resource_path
from goh_mm.ui.context import UiContext


class SponsorDialog(QDialog):
    """居中展示内置微信赞赏码的轻量弹窗，适配亮/暗双主题。"""

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self._qr_path = resource_path("assets", "images", "sponsor_qr.jpg")
        self.setObjectName("sponsorDialog")
        self.setModal(True)
        self.setFixedWidth(404)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)

        self.title_label = QLabel(self)
        self.title_label.setObjectName("SectionTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.title_label)

        self.subtitle_label = QLabel(self)
        self.subtitle_label.setObjectName("Secondary")
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.subtitle_label)

        self.qr_card = QFrame(self)
        self.qr_card.setObjectName("sponsorQrCard")
        card_layout = QVBoxLayout(self.qr_card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.qr_label = QLabel(self.qr_card)
        self.qr_label.setObjectName("sponsorQrImage")
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setFixedSize(316, 316)
        card_layout.addWidget(self.qr_label)
        root.addWidget(self.qr_card, 0, Qt.AlignmentFlag.AlignCenter)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.close_button = QPushButton(self)
        self.close_button.setObjectName("sponsorCloseButton")
        self.close_button.setProperty("primary", True)
        self.close_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_button.clicked.connect(self.accept)
        button_row.addWidget(self.close_button)
        button_row.addStretch(1)
        root.addLayout(button_row)

        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._refresh_theme_styles)
        self.finished.connect(self._disconnect_context)

        self._refresh_theme_styles()
        self.retranslate_ui()

    def _disconnect_context(self) -> None:
        self.context.language_changed.disconnect(self.retranslate_ui)
        self.context.theme_changed.disconnect(self._refresh_theme_styles)

    def _refresh_theme_styles(self) -> None:
        tokens = self.context.tokens
        self.qr_card.setStyleSheet(
            "QFrame#sponsorQrCard {"
            " background-color: #FFFFFF;"
            f" border: 1px solid {tokens.border_subtle};"
            f" border-radius: {tokens.card_radius}px;"
            "}"
        )
        self._load_qr_pixmap()

    def _load_qr_pixmap(self) -> None:
        if not self._qr_path.is_file():
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setWordWrap(True)
            self.qr_label.setText(self.context.tr("ui.d.sponsor.image_missing"))
            return
        source = QPixmap(str(self._qr_path))
        if source.isNull():
            self.qr_label.setPixmap(QPixmap())
            self.qr_label.setWordWrap(True)
            self.qr_label.setText(self.context.tr("ui.d.sponsor.image_missing"))
            return
        ratio = max(1.0, float(self.devicePixelRatioF()))
        target = QSize(round(316 * ratio), round(316 * ratio))
        scaled = source.scaled(
            target,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(ratio)
        self.qr_label.setText("")
        self.qr_label.setPixmap(scaled)

    def retranslate_ui(self) -> None:
        """热切换界面语言时更新弹窗文案。"""
        tr = self.context.tr
        title = tr("ui.d.sponsor.title")
        if title == "ui.d.sponsor.title":
            title = "赞赏支持"
        subtitle = tr("ui.d.sponsor.subtitle")
        if subtitle == "ui.d.sponsor.subtitle":
            subtitle = "如果这个工具帮到了你，欢迎微信扫码赞赏支持作者继续维护～"
        close_text = tr("ui.d.sponsor.close")
        if close_text == "ui.d.sponsor.close":
            close_text = tr("common.close")
        self.setWindowTitle(title)
        self.title_label.setText(title)
        self.subtitle_label.setText(subtitle)
        self.close_button.setText(close_text)
        if not self._qr_path.is_file():
            self.qr_label.setText(tr("ui.d.sponsor.image_missing"))
