"""Archive and backup integrity failures on isolated files."""

import io
import os
from pathlib import Path

import pytest

from goh_mm.core.exceptions import ArchiveSecurityError, BackupError
from goh_mm.services import archive_support as a


@pytest.mark.parametrize(
    "items",
    [
        [("a", False, -1)],
        [("x", False, 1), ("X", False, 1)],
        [("x", False, 1), ("x/y", False, 1)],
        [("x", False, 101)],
        [("/", True, 0)],
        [("x", True, 0)] * 3,
    ],
)
def test_invalid_members(items):
    with pytest.raises(ArchiveSecurityError):
        a.validate_member_set(items, max_total_bytes=100, max_members=2)
    with pytest.raises(ArchiveSecurityError):
        a.validate_member_set(items, max_total_bytes=100, max_members=0)


def test_stream_budget(tmp_path):
    with (tmp_path / "out").open("xb") as f, pytest.raises(ArchiveSecurityError):
        a.copy_stream_limited(
            io.BytesIO(b"123"),
            f,
            total_state=[0],
            max_total_bytes=2,
            progress=None,
            declared_total=2,
        )


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "input"
    (root / "nested").mkdir(parents=True)
    (root / "nested" / "a").write_bytes(b"abc")
    return root


def test_manifest_copy(folder, tmp_path):
    records = a.directory_file_manifest(folder)
    assert a.manifest_map(records)["nested/a"].size_bytes == 3
    out = tmp_path / "out"
    out.mkdir()
    steps = []

    def report(x, y):
        return steps.append((x, y))

    a.copy_manifest_files(folder, out, records, directories=["nested"], progress=report)
    assert steps[-1] == (3, 3)
    assert a.directory_file_manifest(out) == records
    with pytest.raises(ArchiveSecurityError):
        a.copy_manifest_files(folder, out, records)
    for function in [a.directory_file_manifest, a.directory_path_manifest]:
        assert not function(folder, include=lambda _: False)
        assert not function(tmp_path / "gone")
        with pytest.raises(ArchiveSecurityError):
            function(folder / "nested/a")
    with pytest.raises(a.OperationCancelledError):
        a.copy_manifest_files(folder, out, records, cancel=lambda: True)
    with pytest.raises(a.OperationCancelledError):
        a.copy_directory_contents(folder, tmp_path / "cancel", cancel=lambda: True)
    with pytest.raises(ArchiveSecurityError):
        a.copy_directory_contents(folder, tmp_path / "gone", destination_exists=True)
    a.copy_directory_contents(folder, tmp_path / "other", progress=report)
    with pytest.raises(BackupError):
        a.materialize_backup(folder, out)
    assert a.materialize_backup(folder, tmp_path / "restore") == records


def test_hash_time_mutation(folder, monkeypatch):
    original = a.sha256_file

    def drift(path):
        result = original(path)
        path.write_bytes(b"external")
        return result

    monkeypatch.setattr(a, "sha256_file", drift)
    with pytest.raises(ArchiveSecurityError):
        a.directory_file_manifest(folder)


def test_link_and_access_errors(folder, monkeypatch):
    for f in (a.directory_file_manifest, a.directory_path_manifest):
        with monkeypatch.context() as ctx:
            ctx.setattr(a, "is_link_or_reparse", lambda x: x.name == "nested")
            with pytest.raises(ArchiveSecurityError):
                f(folder)
        with monkeypatch.context() as ctx:

            def denied(*args):
                raise PermissionError

            ctx.setattr(os, "scandir", denied)
            with pytest.raises(ArchiveSecurityError):
                f(folder)
    for method in ["is_symlink", "is_junction"]:
        with monkeypatch.context() as ctx:
            ctx.setattr(Path, method, lambda x: x == folder)
            with pytest.raises(ArchiveSecurityError):
                a.assert_no_link_components(folder)
    monkeypatch.setattr(Path, "is_symlink", denied)
    with pytest.raises(ArchiveSecurityError):
        a.is_link_or_reparse(folder)


@pytest.mark.parametrize("fault", ["copy", "digest", "mkdir"])
def test_bad_backup(folder, tmp_path, monkeypatch, fault):
    def fail(*args, **kwargs):
        raise PermissionError

    if fault == "copy":
        monkeypatch.setattr(a, "copy_directory_contents", fail)
    if fault == "digest":
        monkeypatch.setattr(a, "copy_directory_contents", lambda *args, **kwargs: ())
    if fault == "mkdir":
        orig = Path.mkdir

        def mkdir(p, *args, **kwargs):
            if p.name.startswith("test-"):
                raise PermissionError
            return orig(p, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", mkdir)
    with pytest.raises(BackupError):
        a.create_directory_backup(folder, tmp_path / "backup", category="x", label="test")
    assert (folder / "nested/a").read_bytes() == b"abc"


def test_manifest_changed_after_read(folder, tmp_path):
    records = a.directory_file_manifest(folder)
    (folder / "nested/a").write_bytes(b"def")
    out = tmp_path / "dest"
    out.mkdir()
    with pytest.raises(ArchiveSecurityError):
        a.copy_manifest_files(folder, out, records)


def test_copy_digest_error(folder, tmp_path, monkeypatch):
    original = a.sha256_file
    monkeypatch.setattr(
        a, "sha256_file", lambda x: original(x) if x.is_relative_to(folder) else "bad"
    )
    with pytest.raises(ArchiveSecurityError):
        a.copy_directory_contents(folder, tmp_path / "bad")
