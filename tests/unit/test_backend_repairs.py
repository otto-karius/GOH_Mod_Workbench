import os
import zipfile

import pytest

from goh_mm.core.exceptions import VfsExportError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.po_service import _keys, reference_keys
from goh_mm.services.project_pack import package
from goh_mm.services.recovery import CleanupInterrupted, plan, recoverable_remove
from goh_mm.services.vfs_index_service import VfsIndexService


@pytest.mark.parametrize("ext", ["resource/base.pak", "1.pat"])
def test_same_metadata_change(tmp_path, ext):
    idx = VfsIndexService(tmp_path / "idx")
    root = tmp_path / "mod"
    archive = root / ext
    archive.parent.mkdir(parents=True)
    for name in ("a", "b"):
        with zipfile.ZipFile(archive, "w") as z:
            if ext.endswith(".pat"):
                z.writestr(".patch", "{Patch {id 1}}")
            z.writestr("resource/set/" + name + ".set", "test")
        if name == "a":
            stamp = archive.stat()
        else:
            assert stamp.st_size == archive.stat().st_size
            os.utime(archive, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert idx.index_source("local::Demo", root).changed
        assert [e.vfs_path for e in idx.search("local::Demo", "set/")] == ["set/" + name + ".set"]
        assert not idx.index_source("local::Demo", root).changed


def test_export_no_replace(tmp_path):
    idx = VfsIndexService(tmp_path / "idx")
    root = tmp_path / "mod"
    (root / "resource/set").mkdir(parents=True)
    (root / "resource/set/a.set").write_bytes(b"new")
    idx.index_source("local::Demo", root)
    out = tmp_path / "export.set"

    def competing_writer():
        if not out.exists():
            out.write_bytes(b"other")

    with pytest.raises(VfsExportError):
        idx.export_entry("local::Demo", "set/a.set", out, overwrite=False, guard=competing_writer)
    assert out.read_bytes() == b"other"
    assert not list(tmp_path.glob("*.tmp"))
    idx.export_entry("local::Demo", "set/a.set", out, overwrite=True)
    assert out.read_bytes() == b"new"


@pytest.mark.parametrize(
    ("lo", "hi"), [("any", "2.0"), ("1", "ANY"), ("Any", "any"), ("any", "invalid")]
)
@pytest.mark.parametrize("patch", [0, 1])
def test_pack_mixed_case(tmp_path, lo, hi, patch):
    root = tmp_path / "project"
    paths = ("Resource/set/a.set", "Localizations/default/a.po")
    for p in paths:
        (root / p).parent.mkdir(parents=True)
        (root / p).write_bytes(b"data")
    (root / "mod.info").write_text(
        f'{{mod {{name "Demo"}} {{minGameVersion "{lo}"}} {{maxGameVersion "{hi}"}}}}'
    )
    args = root, tmp_path / "out", "Demo", ProcessGuard(process_probe=lambda: ()), patch
    if hi == "invalid":
        with pytest.raises(ValueError, match="version"):
            package(*args)
        return
    dest = package(*args)
    with zipfile.ZipFile(dest / ("1.pat" if patch else "resource/Demo.pak")) as z:
        for p in paths:
            assert z.read(p) == b"data"
            assert not (dest / p).exists()


def test_interrupted_cleanup(tmp_path):
    root = tmp_path / "docs"
    (root / "log").mkdir(parents=True)
    files = [root / "log" / n for n in ("a.log", "b.log")]
    for f in files:
        f.write_bytes(b"copy")

    class Stop:
        calls = 0

        def ensure_stopped(self):
            self.calls += 1
            if self.calls == 3:
                raise RuntimeError("editor")

    with pytest.raises(CleanupInterrupted, match="editor") as result:
        recoverable_remove(plan(root), root, tmp_path / "backup", Stop())
    error = result.value
    assert error.removed == (files[0],)
    assert error.pending == (files[1],)
    assert not files[0].exists()
    assert files[1].exists()
    for f in files:
        assert (error.backup / "log" / f.name).read_bytes() == b"copy"


@pytest.mark.parametrize("first", [b'msgctxt "a"', b'msgctxt ""', b'msgid "x"'])
def test_po_malformed_context(first):
    bad = first + b'\nmsgctxt "b"\nmsgid "key"\nmsgstr "ok"'
    good = b'msgctxt "a"\n"b"\nmsgid "key"\nmsgstr "ok"'
    with pytest.raises(ValueError, match="2"):
        reference_keys(bad)
    issues = []
    assert _keys({"good": good, "bad": bad}, issues) == {"good": [("ab", "key", 3)]}
    assert issues == ["bad"]


def test_late_shortcut_conflict(tmp_path, monkeypatch):
    from pathlib import Path

    from goh_mm.services.launcher_service import LauncherService, ShortcutConflictError

    app = tmp_path / "app.exe"
    app.write_bytes(b"fixture")
    output = tmp_path / "user.lnk"
    service = LauncherService(tmp_path, guard=ProcessGuard(process_probe=lambda: ()))

    def compete(env):
        Path(env["GOHMM_SHORTCUT_OUTPUT"]).write_bytes(b"new")
        output.write_bytes(b"keep")

    monkeypatch.setattr(service, "_run_powershell_shortcut", compete)
    with pytest.raises(ShortcutConflictError):
        service.create_shortcut("Preset", output, app)
    assert output.read_bytes() == b"keep"
    assert list(tmp_path.glob("*.lnk")) == [output]


def test_exclusive_link_commit(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from goh_mm.core import fs_utils

    # Model POSIX exclusive creation. Sandbox prohibits unlinking multi-link files.
    def link(source, target):
        with target.open("xb") as stream:
            stream.write(source.read_bytes())

    monkeypatch.setattr(fs_utils, "os", SimpleNamespace(name="posix", link=link))
    source = tmp_path / "tmp"
    target = tmp_path / "user"
    source.write_bytes(b"test")
    fs_utils.commit_temp_file(source, target, overwrite=False)
    assert target.read_bytes() == b"test"
    assert not source.exists()
    source.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        fs_utils.commit_temp_file(source, target, overwrite=False)
    assert target.read_bytes() == b"test"
    assert source.read_bytes() == b"other"


def test_zip64_directory(tmp_path, monkeypatch):
    from goh_mm.services.vfs_index_service import _archive_directory_digest

    archive = tmp_path / "zip64.pak"
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 1)
    for key in ["a", "b"]:
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("padding", b"x" * 80000)
            z.writestr("set/" + key + ".set", b"x")
        digest = _archive_directory_digest(archive, archive.stat().st_size)
        if key == "a":
            before = digest
        else:
            assert digest != before
