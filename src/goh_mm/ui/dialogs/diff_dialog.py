"""三方只读差异对话框，支持文本行号/高亮与二进制元数据。"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QPainter,
    QPaintEvent,
    QResizeEvent,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from goh_mm.core.models import DiffHunk, ModRef, VfsConflict, VfsDiff, VfsDiffSide
from goh_mm.ui.context import UiContext


def _named[T: QWidget](widget: T, object_name: str) -> T:
    """设置控件 objectName 并返回同一对象。"""
    widget.setObjectName(object_name)
    return widget


class _LineNumberArea(QWidget):
    """为代码编辑区绘制只读行号。"""

    def __init__(self, editor: _DiffTextEdit) -> None:
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self._editor.line_number_area_width(), 0)

    def paintEvent(self, event: QPaintEvent) -> None:
        self._editor.paint_line_numbers(event)


class _DiffTextEdit(QPlainTextEdit):
    """等宽只读文本区，带行号和 Diff 高亮。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Code")
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._line_numbers = _LineNumberArea(self)
        self.blockCountChanged.connect(self._update_line_number_width)
        self.updateRequest.connect(self._update_line_number_area)
        self.cursorPositionChanged.connect(self._highlight_current_line)
        self._update_line_number_width()
        self._highlight_current_line()

    def line_number_area_width(self) -> int:
        digits = max(3, len(str(max(1, self.blockCount()))))
        return 12 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_line_number_width(self, _count: int = 0) -> None:
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)

    def _update_line_number_area(self, rect: QRect, dy: int) -> None:
        if dy:
            self._line_numbers.scroll(0, dy)
        else:
            self._line_numbers.update(0, rect.y(), self._line_numbers.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_line_number_width()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        area = self.contentsRect()
        self._line_numbers.setGeometry(
            QRect(area.left(), area.top(), self.line_number_area_width(), area.height())
        )

    def paint_line_numbers(self, event: QPaintEvent) -> None:
        painter = QPainter(self._line_numbers)
        painter.fillRect(event.rect(), QColor(self.palette().window().color()))
        block = self.firstVisibleBlock()
        block_number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.setPen(self.palette().text().color())
                painter.drawText(
                    0,
                    top,
                    self._line_numbers.width() - 6,
                    self.fontMetrics().height(),
                    Qt.AlignmentFlag.AlignRight,
                    str(block_number + 1),
                )
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_number += 1

    def _highlight_current_line(self) -> None:
        if self.isReadOnly():
            return
        selection = QTextEditExtraSelection()
        selection.format.setBackground(self.palette().alternateBase())
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selection.cursor = self.textCursor()
        selection.cursor.clearSelection()
        self.setExtraSelections([selection])

    def set_diff_highlights(
        self,
        hunks: tuple[DiffHunk, ...],
        *,
        side: str,
        color: str,
    ) -> None:
        highlight = QColor(color)
        highlight.setAlpha(56)
        selections: list[Any] = []
        for hunk in hunks:
            if side == "left":
                eligible = hunk.tag in {"delete", "replace"}
                start, end = hunk.left_start, hunk.left_end
            else:
                eligible = hunk.tag in {"insert", "replace"}
                start, end = hunk.right_start, hunk.right_end
            if not eligible:
                continue
            for line_number in range(start, end):
                block = self.document().findBlockByNumber(line_number)
                if not block.isValid():
                    continue
                selection = QTextEditExtraSelection()
                selection.cursor = QTextCursor(block)
                selection.cursor.select(QTextCursor.SelectionType.LineUnderCursor)
                selection.format = QTextCharFormat()
                selection.format.setBackground(highlight)
                selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
                selections.append(selection)
        self.setExtraSelections(selections)


def QTextEditExtraSelection() -> Any:
    """延迟取得 Qt 的 ExtraSelection 构造器，避免长表达式混淆。"""
    from PySide6.QtWidgets import QTextEdit

    return QTextEdit.ExtraSelection()


class _DiffPairView(QWidget):
    """左右同步滚动的一对 Diff 文本区。"""

    def __init__(self, context: UiContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.context = context
        self.left_title = _named(QLabel(), "SectionTitle")
        self.right_title = _named(QLabel(), "SectionTitle")
        self.left = _DiffTextEdit()
        self.right = _DiffTextEdit()
        splitter = QSplitter(Qt.Orientation.Horizontal)
        for title, editor in ((self.left_title, self.left), (self.right_title, self.right)):
            pane = QWidget()
            layout = QVBoxLayout(pane)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(context.tokens.grid_step)
            layout.addWidget(title)
            layout.addWidget(editor, 1)
            splitter.addWidget(pane)
        splitter.setChildrenCollapsible(False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(splitter)
        self.left.verticalScrollBar().valueChanged.connect(self.right.verticalScrollBar().setValue)
        self.right.verticalScrollBar().valueChanged.connect(self.left.verticalScrollBar().setValue)

    def set_titles(self, left: str, right: str) -> None:
        self.left_title.setText(left)
        self.right_title.setText(right)

    def set_diff(
        self,
        left_side: VfsDiffSide,
        right_side: VfsDiffSide,
        hunks: tuple[DiffHunk, ...],
    ) -> None:
        self.left.setPlainText(self._side_text(left_side))
        self.right.setPlainText(self._side_text(right_side))
        tokens = self.context.tokens
        self.left.set_diff_highlights(
            hunks,
            side="left",
            color=tokens.status_critical,
        )
        self.right.set_diff_highlights(
            hunks,
            side="right",
            color=tokens.status_ok,
        )

    def _side_text(self, side: VfsDiffSide) -> str:
        if not side.present:
            return self.context.tr("ui.c.diff.missing_side")
        if side.error:
            return self.context.tr("ui.c.diff.side_error", error=side.error)
        if side.text is None:
            return self.context.tr("ui.c.common.unavailable")
        return side.text

    def clear_content(self) -> None:
        """清空上一模式的内容与高亮，避免二进制元数据残留文本。"""
        self.left.setPlainText("")
        self.right.setPlainText("")
        self.left.setExtraSelections([])
        self.right.setExtraSelections([])

    def apply_theme(self, tokens: Any) -> None:
        self.left.setStyleSheet(
            f"QPlainTextEdit {{ font-family: {tokens.mono_font_stack}; "
            f"font-size: {tokens.mono_px:g}px; }}"
        )
        self.right.setStyleSheet(self.left.styleSheet())


class DiffDialog(QDialog):
    """读取并展示 Winner、Loser 与 Vanilla 的只读三方差异。"""

    def __init__(
        self,
        context: UiContext,
        conflict: VfsConflict,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.context = context
        self.conflict = conflict
        self._diff: VfsDiff | None = None
        self._loaded = False
        self._load_generation = 0
        self._load_profile = self.context.state.active.profile_id
        self._load_revision = self.context.state.revision
        self._closing = False
        self._job_key = f"ui.c.diff.{id(self)}"
        self.setObjectName("DiffDialog")
        self.resize(1080, 720)
        self.setModal(True)

        self.title_label = _named(QLabel(), "PageTitle")
        self.path_label = _named(QLabel(), "Secondary")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.loser_label = _named(QLabel(), "Secondary")
        self.loser_combo = _named(QComboBox(), "DiffLoserCombo")
        self.ignore_whitespace = _named(QCheckBox(), "IgnoreWhitespace")
        self.status_label = _named(QLabel(), "Muted")
        self.status_label.setWordWrap(True)
        self.coarse_notice = _named(QLabel(), "DiffCoarseNotice")
        self.coarse_notice.setWordWrap(True)
        self.coarse_notice.hide()
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.hide()

        controls = QHBoxLayout()
        controls.addWidget(self.loser_label)
        controls.addWidget(self.loser_combo)
        controls.addWidget(self.ignore_whitespace)
        controls.addStretch(1)
        controls.addWidget(self.status_label, 2)

        self.compares = _named(QTabWidget(), "DiffViews")
        self.winner_loser_view = _DiffPairView(context)
        self.winner_vanilla_view = _DiffPairView(context)
        self.loser_vanilla_view = _DiffPairView(context)
        self.compares.addTab(self.winner_loser_view, "")
        self.compares.addTab(self.winner_vanilla_view, "")
        self.compares.addTab(self.loser_vanilla_view, "")

        self.binary_panel = QWidget()
        binary_layout = QVBoxLayout(self.binary_panel)
        self.binary_notice = _named(QLabel(), "Secondary")
        self.binary_notice.setWordWrap(True)
        self.binary_tree = QTreeWidget()
        self.binary_tree.setRootIsDecorated(False)
        self.binary_tree.setAlternatingRowColors(True)
        binary_layout.addWidget(self.binary_notice)
        binary_layout.addWidget(self.binary_tree, 1)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.compares)
        self.stack.addWidget(self.binary_panel)

        self.copy_path_button = QPushButton()
        self.open_directory_button = QPushButton()
        self.reload_button = QPushButton()
        self.close_button = QPushButton()
        button_row = QHBoxLayout()
        button_row.addWidget(self.copy_path_button)
        button_row.addWidget(self.open_directory_button)
        button_row.addStretch(1)
        button_row.addWidget(self.reload_button)
        button_row.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
            context.tokens.page_padding,
        )
        layout.setSpacing(context.tokens.panel_spacing)
        layout.addWidget(self.title_label)
        layout.addWidget(self.path_label)
        layout.addLayout(controls)
        layout.addWidget(self.coarse_notice)
        layout.addWidget(self.progress)
        layout.addWidget(self.stack, 1)
        layout.addLayout(button_row)

        self._populate_losers()
        self._connect()
        self.retranslate_ui()
        self._apply_theme()
        self._set_loading(False)

    def _connect(self) -> None:
        self.loser_combo.currentIndexChanged.connect(self._reload)
        self.ignore_whitespace.toggled.connect(self._reload)
        self.reload_button.clicked.connect(self._reload)
        self.copy_path_button.clicked.connect(self._copy_path)
        self.open_directory_button.clicked.connect(self._open_container_directory)
        self.close_button.clicked.connect(self.close)
        self.context.language_changed.connect(self.retranslate_ui)
        self.context.theme_changed.connect(self._apply_theme)
        self.context.state_changed.connect(self._state_changed)
        self.context.job_progress.connect(self._on_progress)

    def _populate_losers(self) -> None:
        self.loser_combo.blockSignals(True)
        self.loser_combo.clear()
        for loser in self.conflict.losers:
            self.loser_combo.addItem(str(loser), loser)
        self.loser_combo.blockSignals(False)
        has_multiple_losers = len(self.conflict.losers) > 1
        self.loser_label.setVisible(has_multiple_losers)
        self.loser_combo.setVisible(has_multiple_losers)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if not self._loaded:
            self._reload()

    def _selected_loser(self) -> ModRef | None:
        data = self.loser_combo.currentData()
        return data if isinstance(data, ModRef) else None

    def _reload(self, *_args: object) -> None:
        if self._closing:
            return
        self._load_generation += 1
        generation = self._load_generation
        facade = self.context.facade
        path = self.conflict.vfs_path
        loser = self._selected_loser()
        ignore_whitespace = self.ignore_whitespace.isChecked()
        profile_id, revision = self._capture_state()
        self._diff = None
        self._clear_views()
        self._set_loading(True)

        def work(job: Any) -> VfsDiff:
            job.raise_if_cancelled()
            return facade.read_diff(
                path,
                loser=loser,
                ignore_whitespace=ignore_whitespace,
            )

        def success(diff: object) -> None:
            if (
                generation != self._load_generation
                or not isinstance(diff, VfsDiff)
                or self._capture_state() != (profile_id, revision)
            ):
                return
            self._diff = diff
            self._loaded = True
            self._render_diff(diff)
            self.status_label.clear()

        def failure(message: str) -> None:
            if generation == self._load_generation:
                self._diff = None
                self._clear_views()
                self.status_label.setText(message)

        def finished(status: str) -> None:
            if generation == self._load_generation:
                self._set_loading(False)
                if status == "stale":
                    self.status_label.setText(self.context.tr("ui.c.diff.stale"))

        if not self.context.run_job(
            self._job_key,
            work,
            on_success=success,
            on_error=failure,
            on_finished=finished,
        ):
            self._set_loading(False)
            self.status_label.setText(self.context.tr("ui.c.diff.load_unavailable"))

    def _capture_state(self) -> tuple[str | None, int]:
        """捕获当前 Profile 与 revision，阻止旧任务覆盖新状态。"""
        state = self.context.state
        return state.active.profile_id, state.revision

    def _state_changed(self, state: Any) -> None:
        """应用状态变化后，丢弃旧差异并明确标记为过期。"""
        current = (state.active.profile_id, state.revision)
        loaded = (self._load_profile, self._load_revision)
        if current == loaded:
            return
        self._load_generation += 1
        self.context.cancel_job(self._job_key)
        self._load_profile, self._load_revision = current
        self._loaded = False
        self._diff = None
        self._clear_views()
        self.status_label.setText(self.context.tr("ui.c.diff.stale"))
        self._set_loading(False)

    def _clear_views(self) -> None:
        """清空文本和二进制区域，避免展示过期或失败结果。"""
        self.winner_loser_view.clear_content()
        self.winner_vanilla_view.clear_content()
        self.loser_vanilla_view.clear_content()
        self.binary_tree.clear()
        self.coarse_notice.hide()
        self.stack.setCurrentWidget(self.compares)

    def _render_diff(self, diff: VfsDiff) -> None:
        winner = self._side_label(diff.winner)
        loser = self._side_label(diff.loser)
        vanilla = self.context.tr("ui.c.diff.vanilla")
        self.winner_loser_view.set_titles(winner, loser)
        self.winner_vanilla_view.set_titles(winner, vanilla)
        self.loser_vanilla_view.set_titles(loser, vanilla)
        binary_mode = any(
            side.present and side.is_binary for side in (diff.winner, diff.loser, diff.vanilla)
        )
        coarse_hunks = (
            *diff.winner_vs_loser,
            *diff.winner_vs_vanilla,
            *diff.loser_vs_vanilla,
        )
        has_coarse_hunk = any(getattr(hunk, "coarse", False) for hunk in coarse_hunks)
        if binary_mode:
            self.winner_loser_view.clear_content()
            self.winner_vanilla_view.clear_content()
            self.loser_vanilla_view.clear_content()
        else:
            self.winner_loser_view.set_diff(diff.winner, diff.loser, diff.winner_vs_loser)
            self.winner_vanilla_view.set_diff(diff.winner, diff.vanilla, diff.winner_vs_vanilla)
            self.loser_vanilla_view.set_diff(diff.loser, diff.vanilla, diff.loser_vs_vanilla)
        self.coarse_notice.setVisible(has_coarse_hunk and not binary_mode)
        self._retranslate_tabs()
        self.stack.setCurrentWidget(self.binary_panel if binary_mode else self.compares)
        self.ignore_whitespace.setEnabled(not binary_mode)
        if binary_mode:
            self._render_binary(diff)

    def _render_binary(self, diff: VfsDiff) -> None:
        self.binary_notice.setText(self.context.tr("ui.c.diff.binary_notice"))
        self.binary_tree.clear()
        for role, side in (
            (self.context.tr("ui.c.diff.winner"), diff.winner),
            (self.context.tr("ui.c.diff.loser"), diff.loser),
            (self.context.tr("ui.c.diff.vanilla"), diff.vanilla),
        ):
            item = QTreeWidgetItem(
                [
                    role,
                    self._side_label(side),
                    self.context.tr("ui.c.diff.present")
                    if side.present
                    else self.context.tr("ui.c.diff.absent"),
                    self._format_size(side.file_size),
                    side.container_relpath or self.context.tr("ui.c.diff.unavailable"),
                    side.member_name or self.context.tr("ui.c.diff.unavailable"),
                ]
            )
            item.setTextAlignment(
                3,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            self.binary_tree.addTopLevelItem(item)

    def _side_label(self, side: VfsDiffSide) -> str:
        if side.ref is not None:
            return str(side.ref)
        return self.context.tr("ui.c.diff.vanilla")

    def _format_size(self, value: int | None) -> str:
        if value is None:
            return self.context.tr("ui.c.diff.unavailable")
        if value < 1024:
            return self.context.tr("ui.c.unit.bytes", value=value)
        if value < 1024**2:
            return self.context.tr("ui.c.unit.kib", value=value / 1024)
        return self.context.tr("ui.c.unit.mib", value=value / 1024**2)

    def _copy_path(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.conflict.vfs_path)
        self.context.notice.emit(self.context.tr("ui.c.diff.path_copied"))

    def _open_container_directory(self) -> None:
        side = self._diff.winner if self._diff is not None else None
        if side is None or side.container_relpath is None:
            self.context.error.emit(self.context.tr("ui.c.diff.container_unavailable"))
            return
        state = self.context.state
        if side.ref is None:
            root = state.catalogue.game_root
        else:
            record = next(
                (item for item in state.catalogue.records if item.ref == side.ref),
                None,
            )
            root = record.folder_path if record is not None else None
        if root is None:
            self.context.error.emit(self.context.tr("ui.c.diff.container_unavailable"))
            return
        container = Path(root) / Path(*PurePosixPath(side.container_relpath).parts)
        directory = container.parent
        root_path = Path(root)
        target = directory if directory.is_dir() else root_path
        result = self.context.open_directory(target)
        if not result.ok:
            self.status_label.setText(self.context.tr("ui.c.diff.container_unavailable"))

    def _set_loading(self, loading: bool) -> None:
        self.progress.setVisible(loading)
        self.progress.setRange(0, 0 if loading else 1)
        self.reload_button.setEnabled(not loading)
        self.copy_path_button.setEnabled(not loading)
        self.close_button.setEnabled(True)
        if loading:
            self.status_label.setText(self.context.tr("ui.c.diff.loading"))

    def _on_progress(self, key: str, current: int, total: int) -> None:
        if key != self._job_key:
            return
        if total <= 0:
            self.progress.setRange(0, 0)
            return
        self.progress.setRange(0, total)
        self.progress.setValue(current)

    def _retranslate_tabs(self) -> None:
        self.compares.setTabText(0, self.context.tr("ui.c.diff.winner_loser"))
        self.compares.setTabText(1, self.context.tr("ui.c.diff.winner_vanilla"))
        self.compares.setTabText(2, self.context.tr("ui.c.diff.loser_vanilla"))

    def retranslate_ui(self) -> None:
        scroll_positions = {
            "winner_loser_left": self.winner_loser_view.left.verticalScrollBar().value(),
            "winner_loser_right": self.winner_loser_view.right.verticalScrollBar().value(),
            "winner_vanilla_left": self.winner_vanilla_view.left.verticalScrollBar().value(),
            "winner_vanilla_right": self.winner_vanilla_view.right.verticalScrollBar().value(),
            "loser_vanilla_left": self.loser_vanilla_view.left.verticalScrollBar().value(),
            "loser_vanilla_right": self.loser_vanilla_view.right.verticalScrollBar().value(),
        }
        current_tab = self.compares.currentIndex()
        self.setWindowTitle(self.context.tr("ui.c.diff.title"))
        self.title_label.setText(self.context.tr("ui.c.diff.title"))
        self.path_label.setText(
            self.context.tr("ui.c.diff.path_value", path=self.conflict.vfs_path)
        )
        self.loser_label.setText(self.context.tr("ui.c.diff.loser_label"))
        self.ignore_whitespace.setText(self.context.tr("ui.c.diff.ignore_whitespace"))
        self.copy_path_button.setText(self.context.tr("ui.c.diff.copy_path"))
        self.open_directory_button.setText(self.context.tr("ui.c.diff.open_directory"))
        self.reload_button.setText(self.context.tr("ui.c.diff.reload"))
        self.close_button.setText(self.context.tr("ui.c.common.close"))
        self.binary_notice.setText(self.context.tr("ui.c.diff.binary_notice"))
        self.coarse_notice.setText(self.context.tr("ui.c.diff.coarse_notice"))
        self.binary_tree.setHeaderLabels(
            [
                self.context.tr("ui.c.diff.role"),
                self.context.tr("ui.c.diff.source"),
                self.context.tr("ui.c.diff.presence"),
                self.context.tr("ui.c.diff.size"),
                self.context.tr("ui.c.diff.container"),
                self.context.tr("ui.c.diff.member"),
            ]
        )
        self._retranslate_tabs()
        if self._diff is not None:
            self._render_diff(self._diff)
        self.compares.setCurrentIndex(current_tab)
        self.winner_loser_view.left.verticalScrollBar().setValue(
            scroll_positions["winner_loser_left"]
        )
        self.winner_loser_view.right.verticalScrollBar().setValue(
            scroll_positions["winner_loser_right"]
        )
        self.winner_vanilla_view.left.verticalScrollBar().setValue(
            scroll_positions["winner_vanilla_left"]
        )
        self.winner_vanilla_view.right.verticalScrollBar().setValue(
            scroll_positions["winner_vanilla_right"]
        )
        self.loser_vanilla_view.left.verticalScrollBar().setValue(
            scroll_positions["loser_vanilla_left"]
        )
        self.loser_vanilla_view.right.verticalScrollBar().setValue(
            scroll_positions["loser_vanilla_right"]
        )

    def _apply_theme(self) -> None:
        tokens = self.context.tokens
        self.path_label.setStyleSheet(
            f"color: {tokens.text_secondary}; font-family: {tokens.mono_font_stack};"
        )
        self.status_label.setStyleSheet(f"color: {tokens.text_muted};")
        self.coarse_notice.setStyleSheet(
            "QLabel#DiffCoarseNotice {"
            f" color: {tokens.text_primary};"
            f" background-color: {tokens.bg_elevated};"
            f" border: 1px solid {tokens.border_subtle};"
            f" border-left: 4px solid {tokens.status_high};"
            " padding: 8px 12px;"
            "}"
        )
        self.winner_loser_view.apply_theme(tokens)
        self.winner_vanilla_view.apply_theme(tokens)
        self.loser_vanilla_view.apply_theme(tokens)
        if self._diff is not None:
            highlight_groups = (
                (self.winner_loser_view, self._diff.winner_vs_loser),
                (self.winner_vanilla_view, self._diff.winner_vs_vanilla),
                (self.loser_vanilla_view, self._diff.loser_vs_vanilla),
            )
            for view, hunks in highlight_groups:
                view.left.set_diff_highlights(
                    hunks,
                    side="left",
                    color=tokens.status_critical,
                )
                view.right.set_diff_highlights(
                    hunks,
                    side="right",
                    color=tokens.status_ok,
                )
        self.binary_tree.setStyleSheet(
            "QTreeWidget {"
            f"font-family: {tokens.mono_font_stack}; "
            f"font-size: {tokens.secondary_px:g}px;"
            "}"
        )

    def closeEvent(self, event: QCloseEvent) -> None:
        self._closing = True
        self._load_generation += 1
        self.context.cancel_job(self._job_key)
        self.context.cancel_job(f"{self._job_key}.open")
        try:
            self.context.language_changed.disconnect(self.retranslate_ui)
            self.context.theme_changed.disconnect(self._apply_theme)
            self.context.state_changed.disconnect(self._state_changed)
            self.context.job_progress.disconnect(self._on_progress)
        except (RuntimeError, TypeError):
            pass
        super().closeEvent(event)


__all__ = ["DiffDialog"]
