"""Synthesis must operate on copies and reject unresolved or modified input."""

from dataclasses import replace
from pathlib import Path

import pytest

from goh_mm.core.models import ModRef, ModSource
from goh_mm.services import patch_service as patch
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.po_service import po_conflicts
from goh_mm.services.vfs_index_service import VfsIndexService


def write(root, path, text):
    f = root / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(text.encode())


@pytest.fixture
def sample(tmp_path: Path):
    index = VfsIndexService(tmp_path / "index")
    for name in ("vanilla", "a", "b"):
        key = "vanilla" if name == "vanilla" else "local::" + name
        root = tmp_path / name
        write(root, "resource/set/common.set", '{file\n{name "' + name + '"}\n}\n')
        write(
            root,
            f"localizations/en/{name}.po",
            'msgctxt "ui"\nmsgid "key"\nmsgstr "' + name + '"\n',
        )
        write(root, "resource/set/multiplayer/units/inf_ger.set", '("inf_tier1" cost(16) r(2))')
        write(root, "resource/set/fix.inc", '(include "base.inc")' if name == "vanilla" else "")
        write(root, "resource/set/broken.inc", "{broken")
        write(
            root,
            "localizations/en/fix.po",
            'msgid ""\nmsgstr ""\n"Language: en\n"\nmsgid "hello"\nmsgstr "ok"\n',
        )
        if name != "vanilla":
            write(root, "resource/set/extra.set", "{x}")
            write(root, "resource/set/other.set", "{" + name + "}")
        index.index_source(key, root, vanilla=name == "vanilla")
    refs = (ModRef(ModSource.LOCAL, "a"), ModRef(ModSource.LOCAL, "b"))
    conflicts = {item.vfs_path: item for item in ConflictService(index).analyze(refs)}
    return index, refs, conflicts


def test_merge():
    assert patch.merge("a\nb\n", "x\nb\n", "a\ny\n") == ("", "x\n", "", "y\n", "")
    assert "".join(patch.merge("a\n", "a\n", "b\n")) == "b\n"
    assert "".join(patch.merge("a\n", "b\n", "b\n")) == "b\n"
    assert "".join(patch.merge("a\n", "a\n", "a\n")) == "a\n"


def test_outputs(sample, tmp_path):
    index, refs, conflicts = sample
    m = patch.plan_merge(index, conflicts["set/common.set"])
    with pytest.raises(patch.PatchError):
        patch.materialize(index, "offline", [(m, {})])
    assert b'"a"' in m.render({1: "loser"})
    assert patch.plan_merge(index, conflicts["set/extra.set"]).render({}) == b"{x}"
    assert patch.plan_merge(index, conflicts["set/other.set"]).render({0: "winner"}) == b"{b}"
    po = next(hit for hit in po_conflicts(index, refs)[0] if hit.msgid == "key")
    plan = patch.plan_po(index, po)
    files = patch.materialize(index, "offline", [(m, {1: "winner"}), (plan, {})])
    assert b'"b"' in files["resource/set/common.set"]
    assert b'msgstr "b"' in files["localizations/en/zz_workbench.po"]
    with pytest.raises(patch.PatchError):
        patch.plan_po(index, replace(po, msgid="changed"))
    for invalid in (
        replace(plan, path="x.exe"),
        replace(plan, parts=("bad",)),
        replace(plan, path="a.set", parts=("{",)),
    ):
        with pytest.raises(patch.PatchError):
            patch.materialize(index, "offline", [(invalid, {})])
    with pytest.raises(patch.PatchError):
        patch.materialize(index, "offline", [(plan, {}), (plan, {})])
    with pytest.raises(patch.PatchError):
        patch.materialize(index, "offline", [])
    write(tmp_path / "b", "resource/set/common.set", "{new}")
    with pytest.raises(patch.PatchError):
        patch.materialize(index, "offline", [(m, {1: "winner"})])


def test_rules(sample):
    index, refs, _ = sample
    owner = str(refs[0])
    unit = "set/multiplayer/units/inf_ger.set"
    assert b"cost(17)" in patch.plan_rule(index, unit, 16, 17).render({})
    for path in ("set/a.inc", unit):
        with pytest.raises(patch.PatchError):
            patch.plan_rule(index, path, 25, 4)
    assert (
        patch.plan_fix(index, owner, unit, "conquest-inf-tier-missing-r-rm").render({})
        == b'("inf_tier1" cost(16) r(2) rm(99))'
    )
    roster = "roster-conquest-missing-vanilla-include"
    assert b"base.inc" in patch.plan_fix(index, owner, "set/fix.inc", roster).render({})
    fixed = patch.plan_fix(index, owner, "localizations/en/fix.po", "po-format-invalid")
    assert patch.materialize(index, "offline", [(fixed, {})])
    for path, rule in (("set/broken.inc", roster), ("set/fix.inc", "unknown"), (unit, roster)):
        with pytest.raises(patch.PatchError):
            patch.plan_fix(index, owner, path, rule)
