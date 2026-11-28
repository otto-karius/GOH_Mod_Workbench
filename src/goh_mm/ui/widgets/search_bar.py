"""支持结构化前缀提示的高级搜索框。"""

from __future__ import annotations

import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLineEdit, QWidget

from goh_mm.ui.context import UiContext

_PREFIX_PATTERN = re.compile(
    r"(?:^|\s)(id|tag|dep|source|conflict|ver|outdated):",
    re.IGNORECASE,
)


class SearchBar(QLineEdit):
    """标准 `textChanged` 继续供主页过滤，同时提供结构化前缀提示。"""

    prefix_changed = Signal(object)

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self._language_callback = self.retranslate_ui
        self.textChanged.connect(self._update_prefix_hint)
        self.context.language_changed.connect(self._language_callback)
        self.retranslate_ui()

    @staticmethod
    def structured_prefixes(text: str) -> tuple[str, ...]:
        """按出现顺序返回查询中的结构化前缀。"""
        return tuple(match.group(1).casefold() for match in _PREFIX_PATTERN.finditer(text))

    def focus_and_select(self) -> None:
        """聚焦搜索框并提供便于替换的既有文本选择。"""
        self.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.selectAll()

    def retranslate_ui(self) -> None:
        """刷新占位文本和当前提示。"""
        self.setPlaceholderText(self.context.tr("ui.a.search.placeholder"))
        self._update_prefix_hint(self.text())

    def _update_prefix_hint(self, text: str) -> None:
        prefixes = self.structured_prefixes(text)
        self.prefix_changed.emit(prefixes)
        if prefixes:
            self.setToolTip(
                self.context.tr(
                    "ui.a.search.recognized",
                    prefixes=", ".join(dict.fromkeys(prefixes)),
                )
            )
        else:
            self.setToolTip(self.context.tr("ui.a.search.hint"))
