"""Interactive, memory-only patch draft and preview."""

from __future__ import annotations

from dataclasses import replace

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from goh_mm.core.exceptions import GohMMError
from goh_mm.core.models import ModRef, ModSource
from goh_mm.services import patch_service as patch
from goh_mm.services.vfs_index_service import VfsIndexService
from goh_mm.ui.context import UiContext


class PatchDialog(QDialog):
    def __init__(self, context: UiContext, parent: QWidget | None = None, *, finding=None):
        super().__init__(parent)
        self.context = context
        self.revision = context.state.revision
        self.index = VfsIndexService(context.facade.app_paths.vfs_index_file)
        self.draft: dict[str, tuple[patch.Output, dict[int, str]]] = {}
        self.resize(850, 600)
        self.setWindowTitle(self.t("title"))
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(self.t("hint")))
        self.source = QComboBox()
        self.source.setMinimumContentsLength(40)
        self.source.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        state = context.state.conflicts
        if finding:
            self.source.addItem(self.t("fix") + " · " + finding.vfs_path, ("fix", finding, 0))
        if state.status == "ready" and not state.stale:
            for hit in state.conflicts:
                if hit.vfs_path.endswith((".inc", ".set", ".presets", ".pattern")):
                    for i, ref in enumerate(hit.losers):
                        self.source.addItem(
                            f"{hit.vfs_path} · {hit.winner} ↔ {ref}", ("merge", hit, i)
                        )
            for po in state.po_conflicts:
                for i, loc in enumerate(po.locations):
                    self.source.addItem(f"PO · {po.msgid} · {loc.ref} · {loc.path}", ("po", po, i))
        layout.addWidget(self.source)
        self.units = QComboBox()
        self.units.setEditable(True)
        self.units.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.units.addItems(
            [
                v.vfs_path
                for v in self.index.search("vanilla", "set/multiplayer/units/", limit=10000)
                if v.vfs_path.endswith(".set")
            ]
        )
        self.old = QSpinBox()
        self.new = QSpinBox()
        row = QHBoxLayout()
        row.addWidget(self.units, 1)
        for box in (self.old, self.new):
            box.setRange(0, 1_000_000)
            row.addWidget(box)
        layout.addLayout(row)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.files = QListWidget()
        self.files.setMaximumHeight(110)
        layout.addWidget(self.files)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        layout.addWidget(self.text, 1)
        self.files.currentTextChanged.connect(self.preview)
        from goh_mm.ui.file_actions import tutorial

        for key, callback in (
            ("guide", lambda: tutorial(self, self.context, "patch")),
            ("add", self.add),
            ("cost", self.rule),
            ("drop", self.drop),
            ("disable", self.disable),
            ("remove", lambda: self.submit(True)),
            ("install", lambda: self.submit(False)),
        ):
            button = QPushButton(self.t(key))
            button.clicked.connect(callback)
            actions.addWidget(button)
            if key == "install":
                self.install = button
                button.setProperty("primary", True)
                button.setEnabled(False)

    def t(self, key: str) -> str:
        return self.context.tr("ui.c.patch." + key)

    def preview(self, path):
        if path in self.draft:
            plan, choices = self.draft[path]
            self.text.setPlainText(plan.render(choices).decode())
        else:
            self.text.clear()

    def drop(self):
        item = self.files.currentItem()
        if item:
            self.draft.pop(item.text())
            self.files.takeItem(self.files.currentRow())
            self.install.setEnabled(bool(self.draft))

    def rule(self):
        try:
            self.queue(
                patch.plan_rule(
                    self.index, self.units.currentText(), self.old.value(), self.new.value()
                )
            )
        except (GohMMError, ValueError, OSError) as e:
            QMessageBox.warning(self, self.windowTitle(), str(e))

    def add(self):
        selected = self.source.currentData()
        if not selected:
            return
        kind, hit, i = selected
        try:
            if kind == "fix":
                plan = patch.plan_fix(self.index, str(hit.mod_ref), hit.vfs_path, hit.rule_id)
            elif kind == "po":
                plan = patch.plan_po(self.index, hit, i)
                if plan.path in self.draft:
                    prior = self.draft[plan.path][0]
                    plan = replace(
                        plan,
                        parts=(*prior.parts, "\n", *plan.parts),
                        sources=prior.sources + plan.sources,
                    )
            else:
                plan = patch.plan_merge(self.index, hit, i)
            self.queue(plan)
        except (GohMMError, ValueError, OSError) as e:
            QMessageBox.warning(self, self.windowTitle(), str(e))

    def queue(self, plan):
        choices = {}
        for i, part in enumerate(plan.parts):
            if not isinstance(part, patch.Block):
                continue
            dialog = QDialog(self)
            dialog.setWindowTitle(self.t("choose"))
            view = QVBoxLayout(dialog)
            sides = QHBoxLayout()
            view.addLayout(sides)
            for side in ("winner", "loser"):
                col = QVBoxLayout()
                sides.addLayout(col)
                content = QPlainTextEdit(getattr(part, side))
                content.setReadOnly(True)
                col.addWidget(content)
                pick = QPushButton(self.t(side))
                pick.clicked.connect(
                    lambda _checked=False, name=side, box=dialog: box.done(
                        1 if name == "winner" else 2
                    )
                )
                col.addWidget(pick)
            result = dialog.exec()
            if not result:
                return
            choices[i] = "winner" if result == 1 else "loser"
        trial = dict(self.draft)
        trial[plan.path] = (plan, choices)
        patch.materialize(
            self.index, self.context.state.active.profile_id or "", list(trial.values())
        )
        self.draft = trial
        self.files.clear()
        self.files.addItems(list(trial))
        self.files.setCurrentRow(list(trial).index(plan.path))
        self.install.setEnabled(True)

    def disable(self):
        try:
            self.context.facade.remove_mod(
                ModRef(ModSource.LOCAL, "zz_workbench_patch"), expected_revision=self.revision
            )
            self.context.sync_state()
            self.accept()
        except GohMMError as e:
            QMessageBox.warning(self, self.windowTitle(), str(e))

    def submit(self, remove):
        prompt = self.t("removeConfirm" if remove else "installConfirm")
        if (
            QMessageBox.question(
                self,
                self.windowTitle(),
                prompt,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        plans = None if remove else list(self.draft.values())
        ctx = self.context
        revision = self.revision
        done = self.t("done")
        if ctx.run_job(
            "patch.install",
            lambda _: ctx.facade.update_patch(plans, expected_revision=revision),
            mutating=True,
            on_success=lambda warnings: ctx.notice.emit("\n".join([done, *warnings])),
        ):
            self.accept()
