"""Only the active mod block belongs to the restore operation."""

import os
from pathlib import Path

import pytest

from goh_mm.core.exceptions import GohMMError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.options_service import OptionsService, StaleOptionsError


def service_at(root: Path) -> OptionsService:
    profile = root / "profile"
    profile.mkdir()
    return OptionsService(
        profile / "options.set", root / "snapshots", guard=ProcessGuard(process_probe=lambda: ())
    )


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
@pytest.mark.parametrize("active", [True, False])
def test_restore_scope_and_export(tmp_path: Path, bom: bytes, active: bool):
    s = service_at(tmp_path)
    path = s.options_path
    mods = b'\t{mods\r\n\t\t"two:0"\r\n\t\t"one:0"\r\n\t}\r\n' if active else b""
    old = b'\xef\xbb\xbf{options\r\n\t{video "8x"}\r\n' + mods + b"}"
    path.write_bytes(old)
    snapshot = s.create_snapshot()
    assert snapshot
    prefix = bom + '{options\r\n\t{video "2x"}\r\n\t{key "测试"}\r\n'.encode()
    suffix = b"\t{audio 1}\r\n}\r\n"
    current = prefix + b'\t{mods "now:0"}\r\n' + suffix
    path.write_bytes(current)
    restored = s.restore_snapshot(snapshot.path)
    assert restored.protection_snapshot
    assert restored.protection_snapshot.path.read_bytes() == current
    assert path.read_bytes() == prefix + mods + suffix
    first = s.export_snapshot(snapshot.snapshot_id)
    second = s.export_snapshot(snapshot.snapshot_id)
    assert first != second
    assert first.read_bytes() == second.read_bytes() == old
    assert first.is_relative_to(s.snapshots_root / "offline-exports")
    assert path.read_bytes() == prefix + mods + suffix
    with pytest.raises(GohMMError, match="ID"):
        s.export_snapshot("../bad")
    snapshot.path.write_bytes(b"{options}")
    with pytest.raises(GohMMError, match="SHA-256"):
        s.export_snapshot(snapshot.snapshot_id)


def test_late_update_during_flush(tmp_path, monkeypatch):
    s = service_at(tmp_path)
    s.options_path.write_bytes(b"{options}")
    sync = os.fsync

    def update(fd):
        sync(fd)
        if list(s.options_path.parent.glob(".options.set.*.tmp")):
            s.options_path.write_bytes(b"{options {audio 2}}")

    monkeypatch.setattr(os, "fsync", update)
    with pytest.raises(StaleOptionsError):
        s.write_mod_tokens(["new"])
    assert s.options_path.read_bytes() == b"{options {audio 2}}"
    assert not list(s.options_path.parent.glob("*.tmp"))
