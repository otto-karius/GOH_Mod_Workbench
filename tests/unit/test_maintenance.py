from pathlib import Path

import pytest

from goh_mm.core.exceptions import ProcessRunningError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.log_diagnostics_service import LogDiagnosticsService
from goh_mm.services.recovery import plan, recoverable_remove


def monitor():
    return ProcessGuard(monitor_game=True, process_probe=lambda: [(21, "CALL_TO_ARMS.EXE")])


def test_monitor_and_editor():
    guard = monitor()
    assert guard.status().running
    assert guard.status().pid == 21
    assert not guard.status().blocks_writes
    guard.ensure_stopped()
    both = ProcessGuard(
        monitor_game=True,
        process_probe=lambda: [(1, "call_to_arms.exe"), (2, "call_to_arms_ed.exe")],
    )
    with pytest.raises(ProcessRunningError):
        both.ensure_stopped()


def test_mss(tmp_path):
    game = tmp_path / "game"
    x64 = game / "binaries/x64"
    (x64 / "mss").mkdir(parents=True)
    (x64 / "mss/mss64mp3.asi").touch()
    (x64 / "settings.ini").touch()
    docs = tmp_path / "docs"
    (docs / "log").mkdir(parents=True)
    log = docs / "log/game.log"
    log.write_text(
        "[00:00:06] Load MSS modules from c:/steam/game/binaries/x64/mss\n"
        "Loaded binaries\\x64\\call_to_arms.exe\n"
    )
    report = LogDiagnosticsService().scan(docs, game_root=game)
    assert not report.third_party_files
    assert all(x.finding.rule_id != "third-party-binary" for x in report.findings)
    log.write_text("Load c:/steam/game/binaries/x64/dxgi.dll\n")
    assert any(
        x.finding.rule_id == "third-party-binary"
        for x in LogDiagnosticsService().scan(docs, game_root=game).findings
    )


def test_logs(tmp_path):
    docs = tmp_path / "docs"
    logs = docs / "log"
    (logs / "minidumps").mkdir(parents=True)
    for f in ("game.log", "minidumps/a.crash.mdmp.log", "minidumps/a.mdmp", "ignore.set"):
        (logs / f).write_bytes(b"test")
    backup = recoverable_remove(plan(docs), docs, tmp_path / "copies", monitor())
    assert (backup / "log/game.log").read_bytes() == b"test"
    assert (backup / "log/minidumps/a.crash.mdmp.log").read_bytes() == b"test"
    assert (logs / "minidumps/a.mdmp").exists()
    assert (logs / "ignore.set").exists()
    assert not plan(docs).files


@pytest.mark.parametrize("kind", ["save", "campaign"])
def test_single_save(tmp_path, kind):
    profile = tmp_path / "offline"
    folder = profile / kind
    folder.mkdir(parents=True)
    save = folder / "a.sav"
    other = folder / "b.sav"
    other.write_bytes(b"keep")
    save.write_bytes(b"first")
    request = plan(profile, save)
    save.write_bytes(b"second")
    with pytest.raises(ValueError, match="Selection"):
        recoverable_remove(request, profile, tmp_path / "copies", monitor())
    with pytest.raises(ValueError, match="Select"):
        plan(profile, profile / "a.sav")
    with pytest.raises(ValueError, match="Invalid"):
        plan(Path("relative"))
    backup = recoverable_remove(plan(profile, save), profile, tmp_path / "copies", monitor())
    assert not save.exists()
    assert (backup / kind / "a.sav").read_bytes() == b"second"
    assert other.read_bytes() == b"keep"


def test_copy_interference(tmp_path, monkeypatch):
    from goh_mm.services import recovery

    root = tmp_path / "docs"
    (root / "log").mkdir(parents=True)
    log = root / "log/game.log"
    log.write_bytes(b"initial")
    original = recovery.digest

    def update(path):
        log.write_bytes(b"updated")
        return original(path)

    monkeypatch.setattr(recovery, "digest", update)
    with pytest.raises(RuntimeError, match="changed"):
        recoverable_remove(plan(root), root, tmp_path / "backup", monitor())
    assert log.read_bytes() == b"updated"
    with pytest.raises(ValueError, match="Unsafe"):
        recovery.identify(root)


def test_monitor_still_blocks_launch(tmp_path):
    from goh_mm.services.launcher_service import LauncherService

    opened = []
    service = LauncherService(tmp_path, guard=monitor(), uri_opener=opened.append)
    with pytest.raises(ProcessRunningError):
        service.launch("steam")
    assert opened == []


def test_block_changed_before_unlink(tmp_path, monkeypatch):
    from goh_mm.services import recovery

    root = tmp_path / "docs"
    (root / "log").mkdir(parents=True)
    log = root / "log/game.log"
    log.write_bytes(b"first")
    original = recovery.identify
    calls = 0

    def change(path):
        nonlocal calls
        calls += 1
        if calls == 4:
            log.write_bytes(b"second")
        return original(path)

    monkeypatch.setattr(recovery, "identify", change)
    with pytest.raises(RuntimeError, match="changed"):
        recoverable_remove(plan(root), root, tmp_path / "recovery", monitor())
    assert log.read_bytes() == b"second"
