"""语义状态 Pill Badge。"""

from __future__ import annotations

from typing import Literal, cast

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QWidget

Severity = Literal["neutral", "ok", "info", "warning", "high", "critical", "duplicate"]
_SEVERITIES = frozenset({"neutral", "ok", "info", "warning", "high", "critical", "duplicate"})


class Badge(QLabel):
    """通过 Qt 动态属性映射 ThemeTokens 语义色的胶囊徽章。"""

    def __init__(
        self,
        text: str = "",
        severity: str = "neutral",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self.setObjectName("Badge")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAccessibleName(text)
        self.set_severity(severity)

    @property
    def severity(self) -> Severity:
        """返回当前语义等级。"""
        return cast(Severity, self.property("severity"))

    def set_severity(self, value: str) -> None:
        """更新语义等级并立即触发样式重算。"""
        normalized = value.strip().casefold()
        if normalized not in _SEVERITIES:
            raise ValueError(f"未知徽章语义：{value}")
        self.setProperty("severity", normalized)
        self.setAccessibleDescription(normalized)
        style = self.style()
        style.unpolish(self)
        style.polish(self)
        self.update()

    def setText(self, text: str) -> None:
        """同时更新可访问名称。"""
        super().setText(text)
        self.setAccessibleName(text)
