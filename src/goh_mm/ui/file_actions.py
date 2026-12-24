"""Preview the exact selection and keep a recovery copy before removing files."""

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox, QWidget

from goh_mm.application.diagnostics import _assert_export_destination
from goh_mm.services.recovery import CleanupInterrupted, plan, recoverable_remove
from goh_mm.ui.context import UiContext


def tutorial(parent: QWidget, context: UiContext, topic: str) -> None:
    QMessageBox.information(
        parent, context.tr("guide." + topic), context.tr("guide." + topic + ".body")
    )


def cleanup(
    parent: QWidget, context: UiContext, refresh: Callable[[], None], save: Path | None = None
) -> None:
    facade = context.facade
    tr = context.tr
    title = tr("cleanup.save" if save else "cleanup.logs")

    def root() -> Path:
        state = facade.state
        docs = state.catalogue.docs_root
        if docs is None:
            raise ValueError(tr("cleanup.invalid"))
        if save is None:
            return docs
        active = state.active
        if (
            not active.profile_id
            or Path(active.profile_id).name != active.profile_id
            or active.profile_id == ".."
            or active.options_path is None
            or active.options_path.parent != docs / "profiles" / active.profile_id
        ):
            raise ValueError(tr("cleanup.invalid"))
        return active.options_path.parent

    try:
        request = plan(root(), save)
    except Exception as exc:
        context.error.emit(str(exc))
        return
    if not request.files:
        context.notice.emit(tr("cleanup.empty"))
        return
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(
        tr("cleanup.confirm", count=len(request.files))
        + "\n\n"
        + "\n".join(str(f.path) for f in request.files[:5])
    )
    box.setDetailedText("\n".join(str(f.path) for f in request.files))
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    if box.exec() != QMessageBox.StandardButton.Yes:
        return

    def work(_job: object) -> Path | CleanupInterrupted:
        backup = facade.app_paths.data_dir / "recovery"
        _assert_export_destination(facade, backup)
        try:
            return recoverable_remove(request, root(), backup, facade.guard)
        except CleanupInterrupted as exc:
            return exc

    def done(path: Path | CleanupInterrupted) -> None:
        if isinstance(path, CleanupInterrupted):
            box = QMessageBox(parent)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle(title)
            box.setText(
                tr(
                    "cleanup.interrupted",
                    removed=len(path.removed),
                    pending=len(path.pending),
                    path=str(path.backup),
                    reason=str(path.__cause__),
                )
            )
            box.setDetailedText(
                "\n".join([*(f"✓ {p}" for p in path.removed), *(f"– {p}" for p in path.pending)])
            )
            box.exec()
            return
        QMessageBox.information(parent, title, tr("cleanup.done", path=str(path)))

    context.run_job(
        "files.cleanup", work, on_success=done, on_finished=lambda _: refresh(), mutating=True
    )
