"""Create an offline mod distribution from a read-only source tree."""

import hashlib
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.archive_support import assert_no_link_components
from goh_mm.services.catalogue_service import (
    compare_versions,
    is_version_wildcard,
    parse_mod_info,
    parse_version_tuple,
)
from goh_mm.services.developer_service import inventory


def _packed(path: str) -> bool:
    return path.casefold().startswith(("resource/", "localizations/"))


def package(source: Path, output: Path, name: str, guard: ProcessGuard, patch: int = 0) -> Path:
    guard.ensure_stopped()
    assert_no_link_components(output)
    if (
        not re.fullmatch("[a-zA-Z_]+", name)
        or name.upper() in {"CON", "PRN", "AUX", "NUL"}
        or name.lower() == "zz_workbench_patch"
        or not 0 <= patch <= 9999
        or not source.is_absolute()
        or output.resolve().is_relative_to(source.resolve())
    ):
        raise ValueError("Invalid output or project name")
    files = inventory(source)
    info = parse_mod_info((source / "mod.info").read_bytes())
    lo, hi = (
        None if is_version_wildcard(v) else v
        for v in (info.min_game_version, info.max_game_version)
    )
    if any(v is not None and parse_version_tuple(v) is None for v in (lo, hi)) or (
        lo and hi and compare_versions(lo, hi) > 0
    ):
        raise ValueError("Invalid mod.info version range")
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        folder = Path(temp) / name
        folder.mkdir()
        archive = folder / f"{patch}.pat" if patch else folder / "resource" / (name + ".pak")
        archive.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as z:
            if patch:
                z.writestr(".patch", "{Patch {id " + str(patch) + "}}")
            for f in files:
                path = f.relative_path
                if _packed(path):
                    z.write(source / path, path)
                else:
                    dest = folder / path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with (source / path).open("rb") as src, dest.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
        with zipfile.ZipFile(archive) as z:
            for f in files:
                path = f.relative_path
                with z.open(path) if _packed(path) else (folder / path).open("rb") as stream:
                    content = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        content.update(chunk)
                    if content.hexdigest() != f.sha256:
                        raise ValueError("Archive content mismatch")
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        with Path(str(archive) + ".sha256").open("x", encoding="ascii") as checksum:
            checksum.write(f"{digest}  {archive.name}\n")
        if inventory(source) != files:
            raise ValueError("Source changed during packaging")
        guard.ensure_stopped()
        target = output / (name + ("-" + str(patch) if patch else "-pak"))
        if target.exists():
            raise FileExistsError(target)
        Path(temp).rename(target)
        return target / name
