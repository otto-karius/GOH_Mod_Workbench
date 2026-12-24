"""Backend contracts without starting third party executables."""

import io
import tarfile
import zipfile
from types import SimpleNamespace

import pytest

from goh_mm.core.exceptions import GohMMError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services import mod_import_service as m


@pytest.fixture
def svc(tmp_path):
    return m.ModImportService(
        tmp_path / "game", tmp_path / "backup", guard=ProcessGuard(process_probe=lambda: ())
    )


@pytest.mark.parametrize(
    "body",
    [
        "echo",
        "x %*",
        '"bad %*',
        "a & b %*",
        '"%VAR%.exe" %*',
        "a" * 17000,
        "missing",
        "dir",
        "absent",
    ],
)
def test_reject_bad_backend(tmp_path, body):
    shim = tmp_path / "shim.cmd"
    exe = tmp_path / "missing.exe"
    if body == "dir":
        exe.mkdir()
    if body != "missing":
        shim.write_text(f'"{exe}" %*' if body in ["dir", "absent"] else body)
    with pytest.raises(m.UnsupportedArchiveError):
        m._resolve_backend_executable(shim)


def test_backend_detection(tmp_path, svc, monkeypatch):
    exe = tmp_path / "unrar.exe"
    with pytest.raises(m.UnsupportedArchiveError):
        m._resolve_backend_executable(exe)
    with pytest.raises(m.UnsupportedArchiveError):
        m._resolve_backend_executable(tmp_path / "tool.txt")
    with pytest.raises(m.UnsupportedArchiveError):
        m._RarBackend("7z", tmp_path / "tool.txt")
    exe.mkdir()
    with pytest.raises(m.UnsupportedArchiveError):
        m._resolve_backend_executable(exe)
    exe.rmdir()
    monkeypatch.setattr(m, "_RAR_COMMON_UNRAR_PATHS", [exe])
    monkeypatch.setattr(m, "_RAR_COMMON_7Z_PATHS", [])
    monkeypatch.setattr(m.shutil, "which", lambda _: None)
    assert svc._detect_rar_backend() is None
    exe.touch()
    assert svc._detect_rar_backend().kind == "unrar"
    monkeypatch.setattr(m.shutil, "which", lambda x: str(exe) if x == "unrar" else None)
    assert svc._detect_rar_backend().kind == "unrar"
    monkeypatch.setattr(m, "_RAR_COMMON_7Z_PATHS", [exe])
    assert svc._detect_rar_backend().kind == "7z"


@pytest.mark.parametrize(
    "body", ["Type: Symbolic Link", "Attributes: L", "Size: bad", "Type: Directory", "Size: 3"]
)
def test_unrar_listing(tmp_path, svc, body, monkeypatch):
    monkeypatch.setattr(svc, "_run_listing_command", lambda _: ("Name: nested\n" + body).encode())
    if body in ["Type: Directory", "Size: 3"]:
        assert svc._list_rar_with_unrar(tmp_path, tmp_path) == (
            ("nested", body == "Type: Directory", 3 if body == "Size: 3" else 0),
        )
    else:
        with pytest.raises(GohMMError):
            svc._list_rar_with_unrar(tmp_path, tmp_path)


@pytest.mark.parametrize("body", [b"Encrypted = +", b"Size = unknown"])
def test_7z_listing(tmp_path, svc, body, monkeypatch):
    monkeypatch.setattr(svc, "_run_listing_command", lambda _: b"Path = name\n" + body)
    with pytest.raises(GohMMError):
        svc._list_rar_with_7z(tmp_path, tmp_path)


@pytest.mark.parametrize("fault", ["error", "missing", "short", "cancel"])
def test_backend_error_cleanup(tmp_path, svc, monkeypatch, fault):
    killed = []

    def fake(*args, **kwargs):
        if fault == "missing":
            raise FileNotFoundError
        return SimpleNamespace(
            returncode=1,
            stdout=io.BytesIO(b"a"),
            wait=lambda timeout: int(fault == "error"),
            kill=lambda: killed.append(True),
            poll=lambda: None,
        )

    monkeypatch.setattr(m, "popen_external", fake)
    monkeypatch.setattr(m, "run_external", fake)
    with pytest.raises(GohMMError):
        svc._run_listing_command(["fixture"])
    backend = m._RarBackend("unrar", tmp_path / "unrar.exe")
    budget = m._WriteBudget(2, 2, cancel=lambda: fault == "cancel")
    with (tmp_path / "output").open("xb") as stream, pytest.raises(GohMMError):
        svc._stream_rar_member(tmp_path, "member", backend, stream, budget, expected_size=2)
    assert bool(killed) == (fault != "missing")


def test_seven_writer_boundaries(tmp_path):
    steps = []
    budget = m._WriteBudget(2, 2, progress=lambda x, y: steps.append((x, y)))
    factory = m._SafeSevenZipWriterFactory(tmp_path, [("a", False, 2)], budget)
    with pytest.raises(GohMMError):
        factory.create(str(tmp_path / "other"))
    stream = factory.create(str(tmp_path / "a"))
    assert stream.write(b"xy") == 2
    stream.flush()
    assert stream.size() == 2
    with pytest.raises(OSError, match="7z"):
        stream.read(1)
    with pytest.raises(GohMMError):
        stream.write(b"xyz")
    stream.close()
    stream.close()
    with pytest.raises(GohMMError):
        stream.write(b"x")
    with pytest.raises(GohMMError):
        budget.add(1)
    assert steps == [(2, 2)]


@pytest.mark.parametrize("ext", [".tgz", ".zip", ".7z", ".unknown"])
def test_invalid_file_formats(tmp_path, svc, ext):
    p = tmp_path / ("input" + ext)
    p.write_bytes(b"bad")
    with pytest.raises(GohMMError):
        svc.inspect_source(p)


@pytest.mark.parametrize("ext", [".zip", ".tgz"])
def test_progress_and_cancel(tmp_path, svc, ext):
    path = tmp_path / ("pack" + ext)
    content = b'{mod {name "sample"}}'
    if ext == ".zip":
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("mod.info", content)
    else:
        with tarfile.open(path, "w:gz") as t:
            info = tarfile.TarInfo("mod.info")
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    steps = []
    result = svc.import_mod(path, "fixture", progress=lambda x, y: steps.append((x, y)))
    assert steps[-1] == (len(content), len(content))
    assert result.target_path.exists()
    assert svc.import_mod(path, "fixture2", cancel=lambda: True).cancelled


def test_invalid_settings_and_payload(tmp_path, svc):
    with pytest.raises(ValueError, match="负数"):
        m.ModImportService(tmp_path, tmp_path, max_members=-1)
    with pytest.raises(GohMMError):
        svc.import_mod(tmp_path, "test")
    source = tmp_path / "source"
    source.mkdir()
    (source / "mod.info").write_bytes(b"{broken")
    with pytest.raises(GohMMError):
        svc.inspect_source(source)
    with pytest.raises(GohMMError):
        svc._locate_mod_root(tmp_path / "missing")


def test_unrar_folder_listing(tmp_path, svc, monkeypatch):
    exe = tmp_path / "unrar.exe"
    monkeypatch.setattr(svc, "_detect_rar_backend", lambda: m._RarBackend("unrar", exe))
    monkeypatch.setattr(
        svc,
        "_run_listing_command",
        lambda _: b"heading\nOther: foo\n\nName: folder\nType: Directory\n\n",
    )
    dest = tmp_path / "out"
    dest.mkdir()
    progress = []
    svc._extract_rar(
        tmp_path / "fake.rar", dest, progress=lambda a, b: progress.append((a, b)), cancel=None
    )
    assert (dest / "folder").is_dir()
    assert progress == [(0, 0)]


def test_folder_member_failures(tmp_path, svc, monkeypatch):
    with pytest.raises(GohMMError):
        svc._folder_members(tmp_path / "gone")
    (tmp_path / "file").touch()
    svc.max_members = 0
    with pytest.raises(GohMMError):
        svc._folder_members(tmp_path)

    def deny(*args):
        raise PermissionError

    monkeypatch.setattr(m.os, "scandir", deny)
    with pytest.raises(GohMMError):
        svc._folder_members(tmp_path)


@pytest.mark.parametrize("path", ["mod.info", "child", "child/mod.info"])
def test_disallow_linked_mod_info(tmp_path, svc, path, monkeypatch):
    (tmp_path / "child").mkdir()
    monkeypatch.setattr(m, "is_link_or_reparse", lambda f: f == tmp_path / path)
    with pytest.raises(GohMMError):
        svc._locate_mod_root(tmp_path)


def test_tar_with_dot_and_directory(tmp_path, svc):
    archive = tmp_path / "sample.tar"
    with tarfile.open(archive, "w") as tar:
        for name in [".", "dir"]:
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            tar.addfile(entry)
        data = b'{mod {name "a"}}'
        entry = tarfile.TarInfo("dir/mod.info")
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))
    assert svc.inspect_source(archive, "sample").file_count == 1


def test_seven_directory_progress(tmp_path, svc):
    source = tmp_path / "source"
    source.mkdir()
    (source / "mod.info").write_bytes(b'{mod {name "a"}}')
    target = tmp_path / "sample.7z"
    with m.py7zr.SevenZipFile(target, "w") as z:
        z.writeall(source, "wrapper")
    seen = []
    assert svc.import_mod(target, "new", progress=lambda a, b: seen.append(a)).target_path
    assert seen[-1] > 0
    assert svc.import_mod(target, "next", cancel=lambda: True).cancelled


def test_claimed_folder_size_change(tmp_path, svc, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()
    (source / "mod.info").write_bytes(b'{mod {name "a"}}')
    copy = m.copy_stream_limited

    def changed(*args, **kwargs):
        return copy(*args, **kwargs) + 1

    monkeypatch.setattr(m, "copy_stream_limited", changed)
    with pytest.raises(GohMMError):
        svc.inspect_source(source)
