"""Read-only project inventory and receipt-bound synchronization."""

import shutil
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from goh_mm.services.archive_support import (
    assert_no_link_components,
    copy_directory_contents,
    directory_path_manifest,
    manifest_hash,
    normalized_member_path,
    validate_member_set,
)
from goh_mm.services.catalogue_service import parse_mod_info, validate_local_mod_directory_name
from goh_mm.services.mod_import_service import ManagedModTransactionPipeline
from goh_mm.services.workbench_models import FileDigest


@dataclass(frozen=True)
class SyncPlan:
    source: Path
    target: Path
    files: tuple[FileDigest, ...]
    previous: str | None


def inventory(source: Path) -> tuple[FileDigest, ...]:
    assert_no_link_components(source)
    directory_path_manifest(source)
    paths = sorted(p for p in source.rglob("*") if p.is_file())
    members = validate_member_set(
        ((p.relative_to(source).as_posix(), False, p.stat().st_size) for p in paths),
        max_total_bytes=64 << 30,
        max_members=500000,
    )
    if (
        (source / ManagedModTransactionPipeline.MARKER).exists()
        or not (source / "mod.info").is_file()
        or not parse_mod_info((source / "mod.info").read_bytes()).name
    ):
        raise ValueError("Invalid project or reserved patch marker")
    native: Any = import_module("goh_mm_native")
    hashes = native.sha256_batch(paths)
    return tuple(
        FileDigest(name, size, digest)
        for (name, _, size), digest in zip(members, hashes, strict=True)
    )


def preview(pipe: ManagedModTransactionPipeline, source: Path, name: str) -> SyncPlan:
    pipe._check_roots()
    if (
        not source.is_absolute()
        or not validate_local_mod_directory_name(name)[0]
        or name.casefold() == pipe.PATCH
    ):
        raise ValueError("Invalid project path or target name")
    target = pipe.mods / normalized_member_path(name)
    assert_no_link_components(target)
    root = source.resolve()
    if (
        root.is_relative_to(pipe.mods.resolve())
        or target.resolve().is_relative_to(root)
        or pipe.backups.resolve().is_relative_to(root)
    ):
        raise ValueError("Overlapping source and managed paths")
    old = str(pipe._owned(target)["manifest"]) if target.exists() else None
    return SyncPlan(source, target, inventory(source), old)


def synchronize(pipe: ManagedModTransactionPipeline, plan: SyncPlan) -> Path:
    pipe.guard.ensure_stopped()
    with pipe._lock:
        if preview(pipe, plan.source, plan.target.name) != plan:
            raise ValueError("Stale sync preview")
        stage = pipe.stage()
        try:
            payload = stage / "payload"
            copy_directory_contents(plan.source, payload)
            if preview(pipe, plan.source, plan.target.name) != plan:
                raise ValueError("Source or target changed during staging")
            pipe.commit(
                payload,
                plan.target.name,
                overwrite=plan.previous is not None,
                expected=manifest_hash(plan.files),
                stage=stage,
            )
            return plan.target
        finally:
            shutil.rmtree(stage)
