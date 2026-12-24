import hashlib
import zipfile

import pytest

from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.project_pack import package
from goh_mm.services.vfs_index_service import VfsIndexService


@pytest.mark.parametrize("patch", [0, 1, 2])
def test_package(tmp_path, patch):
    source = tmp_path / "src"
    (source / "resource/set").mkdir(parents=True)
    (source / "resource/set/a.set").write_bytes(b"{x}")
    info = source / "mod.info"
    info.write_bytes(b'{mod {name "Demo"} {minGameVersion "1.001"} {maxGameVersion "2.000"}}')
    guard = ProcessGuard(process_probe=lambda: ())
    output = tmp_path / "out"
    folder = package(source, output, "Demo", guard, patch)
    archive = folder / f"{patch}.pat" if patch else folder / "resource/Demo.pak"
    assert (
        (archive.parent / (archive.name + ".sha256"))
        .read_text()
        .startswith(hashlib.sha256(archive.read_bytes()).hexdigest())
    )
    if patch:
        with zipfile.ZipFile(archive) as z:
            assert z.read(".patch") == b"{Patch {id %d}}" % patch
    index = VfsIndexService(tmp_path / "index")
    index.index_source("local::Demo", folder)
    assert index.read_bytes("local::Demo", "set/a.set") == b"{x}"
    with pytest.raises(FileExistsError):
        package(source, output, "Demo", guard, patch)
    with pytest.raises(ValueError, match="Invalid"):
        package(source, output, "123", guard)
    info.write_bytes(b'{mod {name "Demo"} {minGameVersion "2.0"} {maxGameVersion "1.0"}}')
    with pytest.raises(ValueError, match="version"):
        package(source, output, "Demo", guard)
