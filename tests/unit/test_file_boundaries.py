"""Failure paths for the filesystem primitives shared by snapshots and imports."""

import errno
import io
import json
import os
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from goh_mm.core import fs_utils as fs
from goh_mm.core.exceptions import ArchiveSecurityError, BackupError


@pytest.mark.parametrize("member", ["", "a//b", "x\x01", "a<b", "./a", "a/../b"])
def test_invalid_member(member):
    with pytest.raises(ArchiveSecurityError):
        fs.validate_archive_member(member)


def test_mixed_text_limits(tmp_path):
    p = tmp_path / "test"
    p.write_bytes(b"\xef\xbb\xbfA\nB\n")
    assert fs.read_text_safely(p, strip_utf8_bom=True) == "A\nB\n"
    assert list(fs.iter_decoded_lines(p, max_bytes=5)) == ["\ufeffA\n"]
    fs._fsync_file(p)


def test_backup_metadata_and_failures(tmp_path, monkeypatch):
    src = tmp_path / "options.set"
    root = tmp_path / "backup"
    with pytest.raises(BackupError):
        fs.create_full_backup(src, root)
    src.write_bytes(b"current")
    copy = fs.create_full_backup(src, root, metadata={"id": 1})
    assert json.loads(copy.with_suffix(".set.json").read_bytes()) == {"id": 1}
    with pytest.raises(TypeError):
        fs.create_full_backup(src, root, metadata={"bad": object()})
    assert list(root.glob("*.set")) == [copy]

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(fs, "_copy_to_new_file", fail)
    with pytest.raises(BackupError):
        fs.create_full_backup(src, root)


@pytest.mark.parametrize(
    "fault",
    [
        "directory",
        "parent",
        "target",
        "limit",
        "missing",
        "corrupt",
        "special",
        "race",
        "stream",
        "excess",
    ],
)
def test_reject_unsafe_extraction(tmp_path, monkeypatch, fault):
    archive = tmp_path / "a.zip"
    root = tmp_path / "out"
    root.mkdir()

    def seed():
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("first", b"x")
            if fault == "special":
                entry = zipfile.ZipInfo("device")
                entry.external_attr = stat.S_IFIFO << 16
                z.writestr(entry, b"")
            else:
                z.writestr("d/" if fault == "directory" else "d/file", b"y")

    seed()
    if fault in {"parent", "directory"}:
        (root / "d").write_bytes(b"keep")
    if fault == "target":
        root.rmdir()
        root.write_bytes(b"keep")
    if fault == "missing":
        archive.unlink()
    if fault == "corrupt":
        archive.write_bytes(b"notzip")
    if fault == "stream":

        def broken(*args):
            raise EOFError

        monkeypatch.setattr(zipfile.ZipFile, "open", broken)
    if fault == "excess":
        monkeypatch.setattr(zipfile.ZipFile, "open", lambda *args: io.BytesIO(b"123"))

    def progress(done, total):
        if fault == "race" and done == total:
            (root / "d").mkdir(exist_ok=True)
            (root / "d/file").write_bytes(b"external")

    with pytest.raises(ArchiveSecurityError):
        fs.safe_extract_zip(
            archive,
            root,
            max_members=1 if fault == "limit" else 8,
            max_total_bytes=2,
            progress=progress,
        )
    assert not (root / "first").exists()
    if fault == "race":
        assert (root / "d/file").read_bytes() == b"external"


def test_bad_limits_and_headers(tmp_path):
    with pytest.raises(ValueError, match="负数"):
        fs.safe_extract_zip(tmp_path / "a", tmp_path, max_members=-1)
    for flag, size in [(1, 1), (0, -1)]:
        item = zipfile.ZipInfo("path")
        item.flag_bits = flag
        item.file_size = size
        with pytest.raises(ArchiveSecurityError):
            fs._preflight_zip(
                SimpleNamespace(infolist=lambda item=item: [item]),
                tmp_path,
                max_total_bytes=100,
                max_members=1,
            )


@pytest.mark.parametrize(
    ("cross", "code"), [(False, errno.EIO), (True, errno.EACCES), (True, errno.EIO)]
)
def test_failed_move_retains_source(tmp_path, monkeypatch, cross, code):
    src = tmp_path / "src"
    src.mkdir()
    (src / "data").write_bytes(b"keep")
    target = tmp_path / "dest"

    def fail(a, b):
        error = errno.EXDEV if cross and Path(a) == src else code
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match=r".+"):
        fs.replace_directory_atomic(src, target)
    assert not target.exists()
    assert (src / "data").read_bytes() == b"keep"
    assert not list(tmp_path.glob(".gohmm-move-*"))


def test_reparse_probe_fails_closed(tmp_path, monkeypatch):
    target = tmp_path / "indirect"
    original = Path.is_symlink

    def probe(path):
        if path == target:
            return True
        return original(path)

    monkeypatch.setattr(Path, "is_symlink", probe)
    with pytest.raises(ArchiveSecurityError):
        fs.assert_no_link_components(target / "child")

    def deny(path):
        if path == target:
            raise PermissionError("metadata unavailable")
        return original(path)

    monkeypatch.setattr(Path, "is_symlink", deny)
    with pytest.raises(ArchiveSecurityError):
        fs.assert_no_link_components(target)


def test_failed_fdopen_removes_temporary_file(tmp_path, monkeypatch):
    target = tmp_path / "file"
    target.write_bytes(b"old")

    def fail(*args):
        raise OSError("cannot open descriptor")

    monkeypatch.setattr(os, "fdopen", fail)
    with pytest.raises(fs.AtomicWriteError):
        fs.atomic_write_bytes(target, b"new")
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"old"


def test_same_volume_move_preserves_tree(tmp_path):
    source = tmp_path / "stage"
    source.mkdir()
    (source / "payload").write_bytes(b"content")
    destination = tmp_path / "published"
    fs.replace_directory_atomic(source, destination)
    assert not source.exists()
    assert (destination / "payload").read_bytes() == b"content"
