import hashlib
import tempfile
from pathlib import Path

import goh_mm_native as native
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.exceptions import GohMMError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.developer_service import inventory, preview, synchronize
from goh_mm.services.mod_import_service import ManagedModTransactionPipeline


@given(st.binary(min_size=8, max_size=1024))
@settings(max_examples=1000, deadline=None, database=None)
def test_native_hash(data):
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "测试"
        f.write_bytes(data)
        assert native.sha256_batch([f]) == [hashlib.sha256(data).hexdigest()]


@pytest.fixture
def project(tmp_path):
    game = tmp_path / "game"
    src = tmp_path / "source"
    src.mkdir()
    (src / "mod.info").write_bytes(b'{mod {name "Test"}}')
    return ManagedModTransactionPipeline(
        game, game / "mods", tmp_path / "backup", ProcessGuard(process_probe=lambda: ())
    ), src


def test_sync(project):
    pipe, src = project
    plan = preview(pipe, src, "Demo")
    target = synchronize(pipe, plan)
    assert inventory(target) == inventory(src) == plan.files
    (src / "x").write_bytes(b"x")
    with pytest.raises(ValueError, match="Stale"):
        synchronize(pipe, plan)
    synchronize(pipe, preview(pipe, src, "Demo"))
    assert inventory(target) == inventory(src)
    (target / "x").write_bytes(b"foreign")
    with pytest.raises(GohMMError):
        preview(pipe, src, "Demo")
    assert (target / "x").read_bytes() == b"foreign"


def test_invalid(project):
    pipe, src = project
    for folder, name in [
        (src, "zz_workbench_patch"),
        (src, "../a"),
        (pipe.game, "Demo"),
        (pipe.mods / "Demo", "Demo"),
        (pipe.mods / "Demo/a", "Demo"),
    ]:
        with pytest.raises(ValueError, match=r"Invalid|Overlapping"):
            preview(pipe, folder, name)
    (src / pipe.MARKER).touch()
    with pytest.raises(ValueError, match="Invalid"):
        preview(pipe, src, "Demo")
    token = native.CancelToken()
    token.cancel()
    with pytest.raises(InterruptedError):
        native.sha256_batch([src / "mod.info"], token)
    with pytest.raises(FileNotFoundError):
        native.sha256_batch([src / "missing"])


def test_changed_during_copy(project, monkeypatch):
    from goh_mm.services import developer_service

    pipe, src = project
    original = developer_service.copy_directory_contents

    def change(source, destination):
        original(source, destination)
        (source / "extra").touch()

    monkeypatch.setattr(developer_service, "copy_directory_contents", change)
    plan = preview(pipe, src, "Demo")
    with pytest.raises(ValueError, match="changed"):
        synchronize(pipe, plan)
    assert not plan.target.exists()
