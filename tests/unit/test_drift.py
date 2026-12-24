"""Workshop and save evidence from synthetic inputs only."""

from dataclasses import replace
from zipfile import ZipFile

import pytest

from goh_mm.core.exceptions import ProcessRunningError
from goh_mm.core.models import WorkshopMeta
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.workshop_history import capture, changes, dlc_status, screenshot


def test_missing_offline_and_change(tmp_path):
    db = tmp_path / "data" / "history"
    guard = ProcessGuard(process_probe=lambda: ())
    m = WorkshopMeta("123", manifest="a", time_updated=10)
    capture(db, guard, "offline", "snapshot", set(), [m])
    assert not db.exists()
    assert not changes(db, "offline", [m])
    capture(db, guard, "offline", "snapshot", {"123"}, [m])
    assert not changes(db, "offline", [m])
    assert not changes(db, "other", [replace(m, manifest="b")])
    assert changes(db, "offline", [replace(m, time_updated=20)])[0].changed
    assert changes(db, "offline", [replace(m, latest_manifest="b")])[0].pending
    assert changes(db, "offline", [replace(m, update_requested=True)])[0].pending

    class Busy:
        def ensure_stopped(self):
            raise ProcessRunningError("call_to_arms_ed.exe", 42)

    with pytest.raises(ProcessRunningError):
        capture(db, Busy(), "offline", "test", {"123"}, [m])


def test_dlc_section(tmp_path):
    log = tmp_path / "game.log"
    assert dlc_status(log) == {}
    log.write_text(
        'Found DLC 1 "ignored" (state=1, owned=1, installed=1)\n'
        "Steam DLC Scan: 2 total\n"
        'Found DLC 2 "x" (state=1, owned=1, installed=1)\n'
        'Found DLC 3 "y" (state=0, owned=1, installed=0)'
    )
    assert dlc_status(log) == {"2": True, "3": False}


def test_invalid_preview(tmp_path):
    path = tmp_path / "game.sav"
    assert screenshot(path) is None
    path.write_bytes(b"broken")
    assert screenshot(path) is None
    for name, content in [
        ("x/screenshot.jpg", b"\xff\xd8"),
        ("screenshot.jpg", b"x"),
        ("screenshot.jpg", b"\xff\xd8xyz"),
    ]:
        with ZipFile(path, "w") as archive:
            archive.writestr(name, content)
        raw = path.read_bytes()
        before = path.stat().st_mtime_ns
        assert screenshot(path) == (content if len(content) == 5 else None)
        assert raw == path.read_bytes()
        assert before == path.stat().st_mtime_ns
