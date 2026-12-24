"""Managed patch lifecycle with real file operations in isolated profiles."""

import json

import pytest

from goh_mm.core.exceptions import GohMMError, ProcessRunningError
from goh_mm.core.fs_utils import sha256_bytes
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.archive_support import directory_file_manifest, manifest_hash
from goh_mm.services.mod_import_service import ManagedModTransactionPipeline


@pytest.fixture
def pipeline(tmp_path):
    game = tmp_path / "game"
    return ManagedModTransactionPipeline(
        game, game / "mods", tmp_path / "backups", ProcessGuard(process_probe=lambda: ())
    )


def build(pipeline, data=b"patch"):
    stage = pipeline.stage()
    root = stage / "payload"
    (root / "resource/set").mkdir(parents=True)
    (root / "resource/set/a.set").write_bytes(data)
    (root / "mod.info").write_bytes(b'{mod {name "Patch"}}')
    marker = dict(
        managed_by="GOH_Mod_Workbench",
        patch_id=pipeline.PATCH,
        schema_version=1,
        profile_id="offline",
        generated_at="2026-12-22T12:00:00Z",
        source_snapshot_sha256="0" * 64,
        entries=[
            dict(
                vfs_path="set/a.set",
                origin_kind="merge",
                inputs=["vanilla"],
                output_sha256=sha256_bytes(data),
            )
        ],
    )
    (root / pipeline.MARKER).write_text(json.dumps(marker))
    return root


def install(pipeline, root):
    return pipeline.commit(
        root,
        pipeline.PATCH,
        overwrite=True,
        expected=manifest_hash(directory_file_manifest(root)),
        stage=root.parent,
        patch=True,
    )


def test_upgrade_and_remove(pipeline):
    install(pipeline, build(pipeline))
    backup, _ = install(pipeline, build(pipeline, b"updated"))
    assert (backup / "resource/set/a.set").read_bytes() == b"patch"
    retired = pipeline.remove_patch()
    assert (retired / "resource/set/a.set").read_bytes() == b"updated"
    assert not (pipeline.mods / pipeline.PATCH).exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("managed_by", "Other"),
        ("patch_id", "other"),
        ("profile_id", ""),
        ("schema_version", True),
        ("source_snapshot_sha256", "bad"),
        ("entries", []),
        ("generated_at", "broken"),
        (
            "entries",
            [
                {
                    "vfs_path": "set/a.set",
                    "origin_kind": "merge",
                    "inputs": ["x"],
                    "output_sha256": "bad",
                }
            ],
        ),
    ],
)
def test_invalid_marker(pipeline, key, value):
    root = build(pipeline)
    p = root / pipeline.MARKER
    marker = json.loads(p.read_bytes())
    marker[key] = value
    p.write_text(json.dumps(marker))
    with pytest.raises(GohMMError):
        install(pipeline, root)
    assert not (pipeline.mods / pipeline.PATCH).exists()


@pytest.mark.parametrize("fault", ["missing", "corrupt", "unlisted"])
def test_bad_payload(pipeline, fault):
    root = build(pipeline)
    if fault == "missing":
        (root / pipeline.MARKER).unlink()
    if fault == "corrupt":
        (root / pipeline.MARKER).write_bytes(b"{")
    if fault == "unlisted":
        (root / "other").touch()
    with pytest.raises(GohMMError):
        install(pipeline, root)


def test_drift_blocks_overwrite_and_removal(pipeline):
    install(pipeline, build(pipeline))
    target = pipeline.mods / pipeline.PATCH
    (target / pipeline.MARKER).unlink()
    with pytest.raises(GohMMError):
        pipeline.remove_patch()
    with pytest.raises(GohMMError):
        install(pipeline, build(pipeline, b"new"))
    assert (target / "resource/set/a.set").read_bytes() == b"patch"


@pytest.mark.parametrize("process", ["call_to_arms.exe", "call_to_arms_ed.exe"])
def test_lock(pipeline, process):
    install(pipeline, build(pipeline))
    pipeline.guard = ProcessGuard(process_probe=lambda: ((1, process),))
    with pytest.raises(ProcessRunningError):
        pipeline.remove_patch()
    with pytest.raises(ProcessRunningError):
        pipeline.stage()
    assert (pipeline.mods / pipeline.PATCH).exists()


def test_foreign_workspace(pipeline, tmp_path):
    pipeline.mods = tmp_path / "workshop"
    with pytest.raises(GohMMError):
        pipeline.stage()
    assert not pipeline.mods.exists()


def test_foreign_stage(pipeline, tmp_path):
    root = build(pipeline)
    with pytest.raises(GohMMError):
        pipeline.commit(root, "local", overwrite=False, expected="", stage=tmp_path)


def test_staged_bytes_change(pipeline):
    root = build(pipeline)
    with pytest.raises(GohMMError):
        pipeline.commit(
            root, pipeline.PATCH, overwrite=True, expected="stale", stage=root.parent, patch=True
        )
    assert not (pipeline.mods / pipeline.PATCH).exists()


def test_remove_interrupted_after_isolation(pipeline):
    install(pipeline, build(pipeline))
    target = pipeline.mods / pipeline.PATCH
    pipeline.guard = ProcessGuard(
        process_probe=lambda: () if target.exists() else ((5, "call_to_arms.exe"),)
    )
    with pytest.raises(ProcessRunningError):
        pipeline.remove_patch()
    assert (target / pipeline.MARKER).is_file()


def test_external_target_appears_before_install(pipeline):
    root = build(pipeline)
    target = pipeline.mods / pipeline.PATCH
    calls = []

    def external():
        calls.append(1)
        if len(calls) == 3:
            target.mkdir()
            (target / "user").write_bytes(b"unchanged")
        return ()

    pipeline.guard = ProcessGuard(process_probe=external)
    with pytest.raises(GohMMError):
        install(pipeline, root)
    assert (target / "user").read_bytes() == b"unchanged"


def test_retire_validation_failure_restores_owned_tree(pipeline, monkeypatch):
    install(pipeline, build(pipeline))
    real = pipeline._state

    def unstable(folder):
        if folder.name.startswith(".gohmm-old-"):
            return real(folder) | {"manifest": "unexpected"}
        return real(folder)

    with monkeypatch.context() as m:
        m.setattr(pipeline, "_state", unstable)
        with pytest.raises(GohMMError, match="隔离补丁"):
            pipeline.remove_patch()
    assert (pipeline.mods / pipeline.PATCH / "resource/set/a.set").read_bytes() == b"patch"
    assert pipeline.remove_patch().is_dir()
