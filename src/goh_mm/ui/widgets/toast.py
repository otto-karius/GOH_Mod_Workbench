"""非模态轻提示浮层。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtGui import QHideEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QWidget


class Toast(QFrame):
    """位于父窗口底部中央、不阻塞交互的短暂提示。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setProperty("error", False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        self.message_label = QLabel("", self)
        self.message_label.setWordWrap(True)
        layout.addWidget(self.message_label)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        if parent is not None:
            parent.installEventFilter(self)
        self.hide()

    def show_message(
        self,
        text: str,
        *,
        error: bool = False,
        duration_ms: int = 4000,
    ) -> None:
        """显示提示；`duration_ms <= 0` 时保持到显式隐藏。"""
        self.message_label.setText(text)
        self.setAccessibleName(text)
        self.setProperty("error", error)
        style = self.style()
        style.unpolish(self)
        style.polish(self)
        parent = self.parentWidget()
        if parent is not None:
            self.setMaximumWidth(max(1, parent.width() - 32))
        self.adjustSize()
        self._reposition()
        self.show()
        self.raise_()
        self._timer.stop()
        if duration_ms > 0:
            self._timer.start(duration_ms)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """父控件 resize 时保持浮层居中贴合底部。"""
        if event.type() == QEvent.Type.Resize and self.isVisible():
            parent = self.parentWidget()
            if parent is not None:
                self.setMaximumWidth(max(1, parent.width() - 32))
                self.adjustSize()
            self._reposition()
        return super().eventFilter(watched, event)

    def hideEvent(self, event: QHideEvent) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        margin = 16
        status_offset = 0
        status_bar_fn = getattr(parent, "statusBar", None)
        if callable(status_bar_fn):
            bar = status_bar_fn()
            if bar is not None and bar.isVisible():
                status_offset = bar.height()
        x = max(margin, parent.width() - self.width() - margin)
        y = max(margin, parent.height() - self.height() - status_offset - 12)
        self.move(x, y)
