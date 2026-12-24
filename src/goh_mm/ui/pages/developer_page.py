"""Optional developer tools."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtGui import QColor, QPixmap, QSyntaxHighlighter
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from goh_mm.services.archive_support import assert_no_link_components, normalized_member_path
from goh_mm.services.developer_service import SyncPlan, preview, synchronize
from goh_mm.services.po_service import find_msgid
from goh_mm.services.vfs_index_service import VfsIndexService
from goh_mm.ui.context import UiContext
from goh_mm.ui.file_actions import tutorial


class GemHighlight(QSyntaxHighlighter):
    def highlightBlock(self, text: str) -> None:
        for i, char in enumerate(text[:4096]):
            if char in "{}()":
                self.setFormat(i, 1, QColor("#369bd7"))


class DeveloperPage(QWidget):
    def __init__(self, context: UiContext, parent: QWidget):
        super().__init__(parent)
        self.context = context
        self.plan: SyncPlan | None = None
        self.facade = context.facade
        self.index = VfsIndexService(self.facade.app_paths.vfs_index_file)
        layout = QVBoxLayout(self)
        self.sources = QComboBox()
        self.query = QLineEdit()
        self.files = QListWidget()
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.highlighter = GemHighlight(self.output.document())
        self.image = QLabel()
        self.source = QLineEdit()
        self.name = QLineEdit()
        self.buttons = {}

        def row(*items: Any) -> None:
            line = QHBoxLayout()
            for item in items:
                if isinstance(item, str):
                    button = QPushButton()
                    button.clicked.connect(
                        getattr(self, "search_files" if item == "find" else item)
                    )
                    self.buttons[item] = button
                    line.addWidget(button)
                else:
                    line.addWidget(item)
            layout.addLayout(line)

        row("refresh", self.sources, self.query, "find", "msgid", "export", "audit")
        row(self.files, self.output, self.image)
        row(self.source, self.name, "inspect", "sync")
        self.patch_id = QSpinBox()
        self.patch_id.setRange(0, 9999)
        self.patch_id.setSpecialValueText(".pak")
        self.patch_id.setSuffix(".pat")
        row(self.patch_id, "pack", "guide")
        self.sources.currentIndexChanged.connect(self.files.clear)
        self.query.returnPressed.connect(self.search_files)
        self.files.itemActivated.connect(self.show_file)
        self.source.textChanged.connect(self.invalidate)
        self.name.textChanged.connect(self.invalidate)
        self.invalidate()
        context.language_changed.connect(self.retranslate_ui)
        self.retranslate_ui()

    def retranslate_ui(self) -> None:
        for key, button in self.buttons.items():
            button.setText(self.context.tr("ui.dev." + ("plan" if key == "inspect" else key)))
        self.source.setPlaceholderText(self.context.tr("ui.dev.source"))
        self.name.setPlaceholderText(self.context.tr("ui.dev.name"))

    def on_activated(self) -> None:
        self.sources.clear()
        self.sources.addItems(self.index.sources())

    def handle_navigation(self, payload: object) -> None:
        self.query.setFocus()

    def run(
        self,
        work: Callable[[], Any],
        done: Callable[[Any], None] | None = None,
        write: bool = False,
    ) -> None:
        def display(value: Any) -> None:
            if isValid(self):
                self.output.setPlainText(str(value))

        def success(value: Any) -> None:
            if isValid(self):
                if done:
                    done(value)
                else:
                    display(value)

        self.context.run_job(
            "developer", lambda job: work(), on_success=success, on_error=display, mutating=write
        )

    def refresh(self) -> None:
        self.run(self.facade.rebuild_vfs, lambda _: self.on_activated(), True)

    def search_files(self) -> None:
        key = self.sources.currentText()
        query = self.query.text()
        self.files.clear()
        if key:
            self.run(
                lambda: [e.vfs_path for e in self.index.search(key, query)],
                lambda paths: (
                    self.files.addItems(paths) if self.sources.currentText() == key else None
                ),
            )

    def audit(self) -> None:
        self.run(lambda: self.facade.run_static_audit(depth="deep"))

    def msgid(self) -> None:
        key = self.sources.currentText()
        text = self.query.text()
        self.files.clear()

        def display(result: tuple[list[str], list[str]]) -> None:
            if key == self.sources.currentText():
                self.files.addItems(result[0])
                self.output.setPlainText("\n".join("⚠ " + path for path in result[1]))

        if key and text:
            self.run(lambda: find_msgid(self.index, key, text), display)

    def show_file(self) -> None:
        path = self.files.currentItem().text()
        key = self.sources.currentText()

        def render(data: bytes) -> None:
            image = QPixmap()
            self.image.clear()
            if path.lower().endswith((".jpg", ".png", ".bmp", ".tga")) and image.loadFromData(data):
                self.image.setPixmap(image.scaledToWidth(280))
                self.output.setPlainText(path)
            else:
                self.output.setPlainText(data.decode("utf-8-sig", "replace"))

        self.run(lambda: self.index.read_bytes(key, path), render)

    def export(self) -> None:
        if self.files.currentItem() is None:
            return
        path = self.files.currentItem().text()
        key = self.sources.currentText()

        def work() -> Path:
            target = self.facade.app_paths.data_dir / "exports" / normalized_member_path(path)
            assert_no_link_components(target)
            return self.index.export_entry(
                key, path, target, guard=self.facade.guard.ensure_stopped
            )

        self.run(work, write=True)

    def invalidate(self) -> None:
        self.plan = None
        self.buttons["sync"].setEnabled(False)

    def inspect(self) -> None:
        self.invalidate()
        src, name = Path(self.source.text()), self.name.text()

        def display(plan: SyncPlan) -> None:
            if src == Path(self.source.text()) and name == self.name.text():
                self.plan = plan
                self.output.setPlainText(
                    self.context.tr("ui.dev.changes")
                    + "\n"
                    + str(plan.target)
                    + "\n"
                    + "\n".join(f.sha256 + " " + f.relative_path for f in plan.files)
                )
                self.buttons["sync"].setEnabled(True)

        self.run(lambda: preview(self.facade.sync_pipeline(), src, name), display)

    def guide(self) -> None:
        tutorial(self, self.context, "dev")

    def pack(self) -> None:
        from goh_mm.services.project_pack import package

        src, name = Path(self.source.text()), self.name.text()
        patch = self.patch_id.value()
        self.run(
            lambda: package(
                src, self.facade.app_paths.data_dir / "builds", name, self.facade.guard, patch
            ),
            write=True,
        )

    def sync(self) -> None:
        plan = self.plan
        self.invalidate()
        if plan is not None:
            self.run(lambda: synchronize(self.facade.sync_pipeline(), plan), write=True)
