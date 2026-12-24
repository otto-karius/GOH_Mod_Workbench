"""Recoverable cleanup of explicit log files or one selected save."""

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.archive_support import assert_no_link_components


@dataclass(frozen=True)
class Candidate:
    path: Path
    identity: tuple[int, ...]


def identify(path: Path) -> Candidate:
    assert_no_link_components(path)
    s = path.stat()
    if not path.is_file() or s.st_nlink != 1:
        raise ValueError("Unsafe file")
    return Candidate(path, (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns))


@dataclass(frozen=True)
class Cleanup:
    root: Path
    files: tuple[Candidate, ...]
    save: Path | None


def plan(root: Path, save: Path | None = None) -> Cleanup:
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Invalid root")
    assert_no_link_components(root)
    if save is not None:
        if (
            save.parent not in (root / "save", root / "campaign")
            or save.suffix.lower() != ".sav"
            or ":" in save.name
        ):
            raise ValueError("Select an active profile save")
        paths = [save]
    else:
        logs = root / "log"
        dumps = logs / "minidumps"
        assert_no_link_components(dumps)
        paths = sorted([*logs.glob("*.log"), *dumps.glob("*.crash.mdmp.log")])
    return Cleanup(root, tuple(identify(p) for p in paths), save)


def digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


class CleanupInterrupted(RuntimeError):
    def __init__(self, request: Cleanup, backup: Path, count: int, cause: Exception):
        self.removed = tuple(item.path for item in request.files[:count])
        self.pending = tuple(item.path for item in request.files[count:])
        self.backup = backup
        super().__init__(f"{cause} — {count}/{len(request.files)} — {backup}")


def recoverable_remove(
    request: Cleanup, current_root: Path, storage: Path, guard: ProcessGuard
) -> Path:
    guard.ensure_stopped()
    assert_no_link_components(storage)
    if (
        not request.files
        or request != plan(current_root, request.save)
        or storage.resolve().is_relative_to(current_root.resolve())
    ):
        raise ValueError("Selection changed or invalid recovery location")
    storage.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="save-" if request.save else "logs-", dir=storage))
    removed = 0
    try:
        copies = {}
        for entry in request.files:
            target = backup / entry.path.relative_to(current_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            with entry.path.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
            copies[entry] = digest(target)
        for entry, checksum in copies.items():
            if identify(entry.path) != entry or digest(entry.path) != checksum:
                raise ValueError("File changed")
        for entry in request.files:
            guard.ensure_stopped()
            if identify(entry.path) != entry or digest(entry.path) != copies[entry]:
                raise ValueError("File changed")
            entry.path.unlink()
            removed += 1
    except Exception as exc:
        raise CleanupInterrupted(request, backup, removed, exc) from exc
    return backup
