"""Offline, per-profile Workshop history and read-only save evidence."""

from __future__ import annotations

import re
import sqlite3
import time
import zipfile
import zlib
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from goh_mm.core.exceptions import ArchiveSecurityError
from goh_mm.core.models import WorkshopChange, WorkshopMeta
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.archive_support import assert_no_link_components


def capture(
    db: Path,
    guard: ProcessGuard,
    profile: str,
    label: str,
    ids: set[str],
    items: Sequence[WorkshopMeta],
) -> None:
    now = time.time_ns()
    rows = [
        (
            profile,
            label,
            m.workshop_id,
            m.manifest,
            m.latest_manifest,
            m.time_updated,
            m.size_bytes,
            now,
        )
        for m in items
        if m.workshop_id in ids
    ]
    if not rows:
        return
    assert_no_link_components(db)
    guard.ensure_stopped()
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db)) as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("""CREATE TABLE IF NOT EXISTS workshop_manifest_history (
        profile_id TEXT, snapshot_id TEXT, workshop_id TEXT, manifest TEXT,
        latest_manifest TEXT,timeupdated INTEGER,size INTEGER,captured_ns INTEGER,
        PRIMARY KEY(profile_id,captured_ns,workshop_id))""")
        c.executemany("INSERT INTO workshop_manifest_history VALUES(?,?,?,?,?,?,?,?)", rows)
        guard.ensure_stopped()
        c.commit()


def changes(db: Path, profile: str, items: Sequence[WorkshopMeta]) -> tuple[WorkshopChange, ...]:
    previous = {}
    if db.is_file():
        assert_no_link_components(db)
        with closing(sqlite3.connect(db)) as c:
            for row in c.execute(
                """SELECT workshop_id,snapshot_id,manifest,latest_manifest,timeupdated
                FROM workshop_manifest_history WHERE profile_id=? ORDER BY captured_ns""",
                (profile,),
            ):
                previous[row[0]] = row[1:]
    result = []
    for item in items:
        label, manifest, latest, updated = previous.get(item.workshop_id, ("", "", "", 0))
        changed = bool(
            label
            and (
                (manifest and item.manifest and manifest != item.manifest)
                or (updated and item.time_updated and updated != item.time_updated)
            )
        )
        pending = item.needs_update or bool(
            latest
            and item.latest_manifest
            and latest != item.latest_manifest
            and item.latest_manifest != item.manifest
        )
        if changed or pending:
            result.append(
                WorkshopChange(
                    item.workshop_id,
                    label,
                    manifest,
                    item.manifest,
                    item.latest_manifest,
                    updated,
                    item.time_updated,
                    changed,
                    pending,
                )
            )
    return tuple(result)


def dlc_status(log: Path) -> dict[str, bool]:
    try:
        with log.open("rb") as handle:
            lines = handle.read(256 * 1024).decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    result: dict[str, bool] = {}
    scanning = False
    for line in lines:
        if "Steam DLC Scan:" in line:
            result.clear()
            scanning = True
        elif scanning and (
            match := re.search(
                r'Found DLC (\d+) ".+" \(state=\d+, owned=([01]), installed=([01])\)', line
            )
        ):
            result[match[1]] = match[2] == match[3] == "1"
    return result


def screenshot(path: Path) -> bytes | None:
    """Read only one root JPEG, never extract archive paths."""
    if path.suffix.casefold() != ".sav" or not path.is_file() or path.is_symlink():
        return None
    try:
        assert_no_link_components(path)
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if m.filename.casefold() == "screenshot.jpg"]
            if len(members) != 1 or members[0].file_size > 4 * 1024 * 1024:
                return None
            with archive.open(members[0]) as stream:
                data = stream.read(4 * 1024 * 1024 + 1)
            return (
                data if data.startswith(b"\xff\xd8") and len(data) == members[0].file_size else None
            )
    except (
        OSError,
        zipfile.BadZipFile,
        RuntimeError,
        ValueError,
        ArchiveSecurityError,
        zlib.error,
    ):
        return None
