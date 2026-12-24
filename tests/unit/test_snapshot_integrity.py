"""Corrupt, stale and foreign snapshot inputs must never change an active profile."""

import json
from pathlib import Path

import pytest

from goh_mm.core.exceptions import GohMMError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services import options_service as service


@pytest.fixture
def profile(tmp_path: Path):
    root = tmp_path / "profile"
    root.mkdir()
    p = root / "options.set"
    p.write_bytes(b"{options}")
    return service.OptionsService(
        p, tmp_path / "snapshots", guard=ProcessGuard(process_probe=lambda: ())
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("profile_id", 0),
        ("snapshot_id", None),
        ("snapshot_id", "wrong"),
        ("created_at", 1),
        ("reason", False),
        ("mod_count", -1),
        ("sha256", False),
        ("notes", True),
    ],
)
def test_invalid_sidecar(profile, key, value):
    snap = profile.create_snapshot()
    raw = json.loads(snap.metadata_path.read_bytes())
    raw[key] = value
    snap.metadata_path.write_text(json.dumps(raw))
    with pytest.raises(service.SnapshotValidationError):
        profile.restore_snapshot(snap.path)
    if key in {"created_at", "reason", "mod_count", "notes"}:
        with pytest.raises(service.SnapshotValidationError):
            profile.list_snapshots()
    assert profile.options_path.read_bytes() == b"{options}"


@pytest.mark.parametrize("bad", [None, b"!", b"[]"])
def test_legacy_listing_is_not_restore_permission(profile, bad):
    snap = profile.create_snapshot()
    if bad is None:
        snap.metadata_path.unlink()
    else:
        snap.metadata_path.write_bytes(bad)
    assert profile.list_snapshots()[0].snapshot_id == snap.snapshot_id
    with pytest.raises(service.SnapshotValidationError):
        profile.restore_snapshot(snap.path)


def test_invalid_source_locations(profile, tmp_path):
    snap = profile.create_snapshot()
    nested = snap.path.parent / "child"
    nested.mkdir()
    for path in (tmp_path / "foreign.set", nested / "nested.set"):
        path.write_bytes(b"{options}")
        with pytest.raises(service.SnapshotValidationError):
            profile.restore_snapshot(path)
    with pytest.raises(service.SnapshotValidationError):
        profile.restore_snapshot(tmp_path / "missing")
    with pytest.raises(service.SnapshotValidationError):
        profile.preview_snapshot("")
    with pytest.raises(service.OptionsServiceError):
        profile.create_snapshot(notes=42)
    profile.options_path.write_bytes(b"{")
    broken = profile.create_snapshot()
    with pytest.raises(service.SnapshotValidationError):
        profile.restore_snapshot(broken.path)
    profile.options_path.unlink()
    assert profile.create_snapshot() is None


@pytest.mark.parametrize("fault", ["hash", "sidecar"])
def test_backup_failure_cleans_copy(profile, monkeypatch, fault):
    if fault == "hash":
        monkeypatch.setattr(service, "sha256_file", lambda _p: "bad")
    else:

        def fail(*_args):
            raise OSError("disk full")

        monkeypatch.setattr(service, "atomic_write_json", fail)
    with pytest.raises((GohMMError, OSError)):
        profile.write_mod_tokens(["test"])
    assert not profile.list_snapshots()
    assert profile.options_path.read_bytes() == b"{options}"


def test_noop_and_wrong_target(profile):
    assert not profile.write_mod_tokens([]).changed
    assert not profile.list_snapshots()
    profile.options_path = profile.options_path.with_name("settings.set")
    with pytest.raises(service.OptionsServiceError):
        profile.write_mod_tokens(["anything"])
    assert not profile.options_path.exists()


def test_snapshot_changed_during_backup(profile, monkeypatch):
    snap = profile.create_snapshot()
    profile.options_path.write_bytes(b'{options {mods "z"}}')
    original = profile._create_snapshot

    def swap(**kwargs):
        result = original(**kwargs)
        snap.path.write_bytes(b'{options {mods "y"}}')
        data = json.loads(snap.metadata_path.read_bytes())
        data["sha256"] = service.sha256_file(snap.path)
        snap.metadata_path.write_text(json.dumps(data))
        return result

    monkeypatch.setattr(profile, "_create_snapshot", swap)
    with pytest.raises(service.StaleOptionsError):
        profile.restore_snapshot(snap.path)
    assert profile.options_path.read_bytes() == b'{options {mods "z"}}'
