"""Exact line edit scripts and cross-file translation key resolution."""

import json
import sqlite3
from contextlib import closing

import goh_mm_native as native
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.models import ModRef, ModSource
from goh_mm.services.po_service import po_conflicts, reference_keys
from goh_mm.services.vfs_index_service import VfsIndexService


def _length(a, b):
    prev = [0] * (len(b) + 1)
    for x in a:
        curr = [0]
        for i, y in enumerate(b):
            curr.append(prev[i] + 1 if x == y else max(curr[-1], prev[i + 1]))
        prev = curr
    return prev[-1]


@settings(max_examples=1000, deadline=None, database=None, derandomize=True)
@given(st.lists(st.lists(st.integers(0, 5), max_size=45), min_size=3, max_size=3))
def test_exact_diff(inputs):
    for ops, (a, b) in zip(native.diff_three_way(*inputs), [(0, 1), (0, 2), (1, 2)], strict=True):
        left, right = inputs[a], inputs[b]
        x = y = common = 0
        for tag, i, j, k, end in ops:
            assert (i, k) == (x, y)
            if tag == "equal":
                assert left[i:j] == right[k:end]
                common += j - i
            else:
                assert not set(left[i:j]).intersection(right[k:end])
            x, y = j, end
        assert (x, y) == (len(left), len(right))
        assert common == _length(left, right)


@settings(max_examples=1000, deadline=None, database=None, derandomize=True)
@given(
    st.lists(
        st.text(alphabet='a中文ß_0123\\\n\t"', min_size=1, max_size=28), min_size=1, max_size=12
    )
)
def test_po_index(keys):
    body = ['\ufeffmsgid ""', 'msgstr ""']
    for key in keys:
        body.extend(
            [
                "; note",
                'msgctxt "ui"',
                "msgid " + json.dumps(key[:1], ensure_ascii=False),
                json.dumps(key[1:], ensure_ascii=False),
                'msgstr "val"',
            ]
        )
    data = "\n".join(body).encode()
    assert native.po_keys([data]) == [reference_keys(data)]


@pytest.mark.parametrize(
    "bad",
    [b'"orphan"', b'msgstr "X"', b'msgid "X"', b'msgid "X"\nmsgid "Y"', b"bare", b'unknown "bad"'],
)
def test_po_errors(bad):
    with pytest.raises(ValueError, match=r"1|2"):
        reference_keys(bad)
    with pytest.raises(ValueError, match=r"1|2"):
        native.po_keys([bad])


def test_cross_file(tmp_path):
    index = VfsIndexService(tmp_path / "db")
    refs = tuple(ModRef(ModSource.LOCAL, name) for name in ("a", "b"))
    for name in ("a", "b", "vanilla"):
        folder = tmp_path / name / "localizations" / "en"
        folder.mkdir(parents=True)
        (folder / f"{name}.po").write_text(
            'msgid "same"\nmsgstr "abc"\nmsgctxt "' + name + '"\nmsgid "ctx"\nmsgstr "abc"',
            encoding="utf-8",
        )
        if name == "b":
            (folder / "broken.po").write_bytes(b"bad")
        if name == "vanilla":
            (folder / "cu5.po").write_bytes(b'msgid "same"\nmsgstr "internal"')
        index.index_source(
            "vanilla" if name == "vanilla" else "local::" + name, folder.parent.parent
        )
    hits, issues = po_conflicts(index, refs)
    assert issues == ("localizations/en/broken.po",)
    assert len(hits) == 1
    assert hits[0].msgid == "same"
    assert [loc.ref for loc in hits[0].locations] == list(refs)
    assert po_conflicts(index, (refs[0],)) == ((), ())
    with closing(sqlite3.connect(index.db_path)) as c:
        assert c.execute("select count(*) from po_key_entries where msgid='same'").fetchone() == (
            2,
        )
    assert po_conflicts(index, (ModRef(ModSource.LOCAL, "absent"),)) == ((), ())
    from goh_mm.services.po_service import find_msgid

    assert find_msgid(index, "vanilla", "same") == (
        ["localizations/en/cu5.po", "localizations/en/vanilla.po"],
        [],
    )
