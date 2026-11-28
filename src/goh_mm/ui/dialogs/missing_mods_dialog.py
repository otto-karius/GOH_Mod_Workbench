"""缺失 Mod 来源定位、工坊跳转与清单复制对话框。"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from goh_mm.application.state import ActiveEntry
from goh_mm.core.models import ModRef, ModSource, ShareCodeEntry

if TYPE_CHECKING:
    from goh_mm.ui.context import UiContext


@dataclass(frozen=True, slots=True)
class _MissingItem:
    """弹窗内部使用的冻结展示条目。"""

    display_name: str
    token: str
    ref: ModRef | None
    source: ModSource | None
    workshop_id: str | None


class MissingModsDialog(QDialog):
    """展示分享码或存档流程中缺失的完整来源引用。"""

    def __init__(
        self,
        context: UiContext,
        missing: Sequence[ShareCodeEntry | ModRef | ActiveEntry | str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self._items = tuple(self._normalize_item(item) for item in missing)
        self._row_buttons: list[tuple[QToolButton, QToolButton, _MissingItem]] = []
        self.setObjectName("missingModsDialog")
        self.setModal(False)
        self.setMinimumSize(760, 420)
        self._build_ui()
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._apply_theme)
        self.finished.connect(self._disconnect_context)
        self.retranslate_ui()

    @property
    def missing_items(self) -> tuple[_MissingItem, ...]:
        """返回稳定的内部展示条目，供无头测试和父流程检查。"""
        return self._items

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self.summary_label = QLabel(self)
        self.summary_label.setObjectName("missingSummary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(self)
        self.table.setObjectName("missingTable")
        self.table.setColumnCount(4)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

        footer = QHBoxLayout()
        self.copy_button = QToolButton(self)
        self.copy_button.setObjectName("copyMissingButton")
        self.copy_button.setIcon(self.context.icon("fa5s.copy"))
        self.copy_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.copy_button.clicked.connect(self.copy_all)
        footer.addWidget(self.copy_button)
        footer.addStretch(1)

        self.button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        self.button_box.rejected.connect(self.reject)
        footer.addWidget(self.button_box)
        layout.addLayout(footer)

    def _normalize_item(
        self,
        value: ShareCodeEntry | ModRef | ActiveEntry | str,
    ) -> _MissingItem:
        if isinstance(value, ActiveEntry):
            ref = value.ref
            return self._from_ref_and_token(
                ref=ref,
                token=value.token,
                display_name=(value.record.display_name if value.record is not None else ""),
            )
        if isinstance(value, ShareCodeEntry):
            source = value.source
            if source is None and value.mod_id.isdigit():
                source = ModSource.WORKSHOP
            ref = ModRef(source, value.mod_id) if source is not None else None
            token = ref.options_token(0) if ref is not None else value.mod_id
            return self._from_ref_and_token(
                ref=ref,
                token=token,
                display_name=value.name,
            )
        if isinstance(value, ModRef):
            return self._from_ref_and_token(
                ref=value,
                token=value.options_token(0),
                display_name="",
            )
        return self._from_token(str(value))

    def _from_token(self, token: str) -> _MissingItem:
        stripped = token.strip()
        ref: ModRef | None = None
        try:
            if "::" in stripped:
                ref = ModRef.from_string(stripped)
            elif stripped.casefold().startswith("mod_") and ":" in stripped:
                base, _, patch = stripped.rpartition(":")
                if patch.isdigit() and base[4:].isdigit():
                    ref = ModRef(ModSource.WORKSHOP, base[4:])
            elif ":" in stripped:
                base, _, patch = stripped.rpartition(":")
                if base and patch.isdigit():
                    ref = ModRef(ModSource.LOCAL, base)
            elif stripped.isdigit():
                ref = ModRef(ModSource.WORKSHOP, stripped)
        except ValueError:
            ref = None
        return self._from_ref_and_token(ref=ref, token=stripped, display_name="")

    def _from_ref_and_token(
        self,
        *,
        ref: ModRef | None,
        token: str,
        display_name: str,
    ) -> _MissingItem:
        resolved_name = display_name.strip()
        if not resolved_name and ref is not None:
            resolved_name = next(
                (
                    record.display_name
                    for record in self.context.state.catalogue.records
                    if record.ref == ref
                ),
                "",
            )
        resolved_name = resolved_name or (ref.mod_id if ref is not None else token)
        source = ref.source if ref is not None else None
        workshop_id = (
            ref.mod_id
            if ref is not None and source is ModSource.WORKSHOP and ref.mod_id.isdigit()
            else None
        )
        return _MissingItem(
            display_name=resolved_name,
            token=token,
            ref=ref,
            source=source,
            workshop_id=workshop_id,
        )

    def retranslate_ui(self) -> None:
        """刷新标题、摘要、表头、按钮和已存在数据。"""
        tr = self.context.tr
        self.setWindowTitle(tr("ui.b.missing.title"))
        self.summary_label.setText(
            tr("ui.b.missing.summary", count=len(self._items))
            if self._items
            else tr("ui.b.missing.empty")
        )
        self.table.setHorizontalHeaderLabels(
            (
                tr("ui.b.missing.col_name"),
                tr("ui.b.missing.col_source"),
                tr("ui.b.missing.col_id"),
                tr("ui.b.missing.col_actions"),
            )
        )
        self.copy_button.setText(tr("ui.b.missing.copy_all"))
        close_button = self.button_box.button(QDialogButtonBox.StandardButton.Close)
        if close_button is not None:
            close_button.setText(tr("ui.b.common.close"))
        self._populate_rows()
        self._apply_theme()

    def _populate_rows(self) -> None:
        self._row_buttons.clear()
        self.table.setRowCount(len(self._items))
        for row, item in enumerate(self._items):
            name_cell = QTableWidgetItem(item.display_name)
            name_cell.setToolTip(item.display_name)
            source_cell = QTableWidgetItem(self._source_text(item.source))
            token_cell = QTableWidgetItem(item.token)
            token_cell.setToolTip(item.token)
            self.table.setItem(row, 0, name_cell)
            self.table.setItem(row, 1, source_cell)
            self.table.setItem(row, 2, token_cell)

            action_widget = QWidget(self.table)
            action_layout = QHBoxLayout(action_widget)
            action_layout.setContentsMargins(0, 0, 0, 0)
            action_layout.setSpacing(6)
            steam_button = QToolButton(action_widget)
            steam_button.setObjectName(f"steamButton_{row}")
            steam_button.setIcon(self.context.icon("fa5b.steam"))
            steam_button.setFixedSize(32, 32)
            steam_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            browser_button = QToolButton(action_widget)
            browser_button.setObjectName(f"browserButton_{row}")
            browser_button.setIcon(self.context.icon("fa5s.external-link-alt"))
            browser_button.setFixedSize(32, 32)
            browser_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            steam_button.setEnabled(item.workshop_id is not None)
            browser_button.setEnabled(item.workshop_id is not None)
            steam_button.clicked.connect(
                lambda _checked=False, selected=item: self._open_workshop(selected, steam=True)
            )
            browser_button.clicked.connect(
                lambda _checked=False, selected=item: self._open_workshop(selected, steam=False)
            )
            action_layout.addWidget(steam_button)
            action_layout.addWidget(browser_button)
            self.table.setCellWidget(row, 3, action_widget)
            self._row_buttons.append((steam_button, browser_button, item))
            self._retranslate_row_buttons(steam_button, browser_button)

    def _retranslate_row_buttons(
        self,
        steam_button: QToolButton,
        browser_button: QToolButton,
    ) -> None:
        tr = self.context.tr
        steam_button.setText(tr("ui.b.missing.steam"))
        steam_button.setToolTip(tr("ui.b.missing.steam_tip"))
        steam_button.setAccessibleName(tr("ui.b.missing.steam"))
        steam_button.setAccessibleDescription(tr("ui.b.missing.steam_tip"))
        browser_button.setText(tr("ui.b.missing.browser"))
        browser_button.setToolTip(tr("ui.b.missing.browser_tip"))
        browser_button.setAccessibleName(tr("ui.b.missing.browser"))
        browser_button.setAccessibleDescription(tr("ui.b.missing.browser_tip"))

    def _apply_theme(self) -> None:
        tokens = self.context.tokens
        self.copy_button.setIcon(self.context.icon("fa5s.copy"))
        for steam_button, browser_button, _item in self._row_buttons:
            steam_button.setIcon(self.context.icon("fa5b.steam"))
            browser_button.setIcon(self.context.icon("fa5s.external-link-alt"))
        self.table.setStyleSheet(
            "QTableWidget {"
            f"background: {tokens.bg_surface}; color: {tokens.text_primary};"
            f"gridline-color: {tokens.border_subtle};"
            "}"
            "QHeaderView::section {"
            f"background: {tokens.bg_elevated}; color: {tokens.text_secondary};"
            f"border: none; border-bottom: 1px solid {tokens.border_subtle};"
            "padding: 7px;"
            "}"
        )
        button_style = (
            "QToolButton {"
            f"background: {tokens.bg_elevated}; color: {tokens.text_primary};"
            f"border: 1px solid {tokens.border_subtle};"
            f"border-radius: {tokens.control_radius}px; padding: 4px 8px;"
            "}"
            "QToolButton:disabled {"
            f"color: {tokens.text_muted};"
            "}"
        )
        self.copy_button.setStyleSheet(button_style)
        for steam_button, browser_button, _item in self._row_buttons:
            steam_button.setStyleSheet(button_style)
            browser_button.setStyleSheet(button_style)

    def _source_text(self, source: ModSource | None) -> str:
        if source is ModSource.WORKSHOP:
            return self.context.tr("ui.b.missing.source_workshop")
        if source is ModSource.LOCAL:
            return self.context.tr("ui.b.missing.source_local")
        return self.context.tr("ui.b.missing.source_unknown")

    def copy_all(self) -> None:
        """按稳定顺序复制全部展示名称与完整来源 token。"""
        text = "\n".join(f"{item.display_name}\t{item.token}" for item in self._items)
        QApplication.clipboard().setText(text)
        self.context.notice.emit(self.context.tr("ui.b.missing.copied", count=len(self._items)))

    def _open_workshop(self, item: _MissingItem, *, steam: bool) -> None:
        if item.workshop_id is None:
            return
        self.context.open_workshop(item.workshop_id, prefer_steam=steam)

    def _disconnect_context(self, _result: int) -> None:
        for signal, callback in (
            (self.context.language_changed, self.retranslate_ui),
            (self.context.theme_changed, self._apply_theme),
        ):
            with contextlib.suppress(RuntimeError, TypeError):
                signal.disconnect(callback)
