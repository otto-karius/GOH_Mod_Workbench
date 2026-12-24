"""Run explicitly against the installed extension inside an isolated directory."""

import zipfile
from pathlib import Path

import goh_mm_native as native
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st


def test_errors(tmp_path: Path):
    p = tmp_path / "broken.pak"
    p.write_bytes(b"broken")
    with pytest.raises(OSError, match="archive 0"):
        native.scan_archive_names([p])
    with pytest.raises(ValueError, match="positive batch"):
        native.scan_archive_names([]).take(0)


@settings(max_examples=1000, deadline=None, database=None, derandomize=True)
@given(
    st.lists(
        st.text(alphabet="abcXYZ_/文é.0123", min_size=1, max_size=28),
        unique=True,
        min_size=1,
        max_size=20,
    ),
    st.integers(1, 64),
)
def test_archive_names(names: list[str], size: int):
    p = Path("sample.pak")
    with zipfile.ZipFile(p, "w") as z:
        for name in names:
            z.writestr(name, b"x")
    with zipfile.ZipFile(p) as z:
        expected = [(i, row.filename) for i in range(2) for row in z.infolist() if not row.is_dir()]
    batch = native.scan_archive_names([p, p])
    found = []
    while len(batch):
        found.extend(batch.take(size))
    assert found == expected
    assert batch.take(size) == []


@settings(max_examples=1000, deadline=None, database=None, derandomize=True)
@given(
    st.lists(
        st.text(alphabet="aAB_2测/文é.", min_size=1, max_size=20),
        min_size=1,
        max_size=12,
        unique=True,
    ),
    st.booleans(),
)
def test_vanilla_pages(names, locale):
    path = Path("pages.pak")
    with zipfile.ZipFile(path, "w") as z:
        for index, name in enumerate(names):
            z.writestr(name, b"x" * index)
    expected = {}
    with zipfile.ZipFile(path) as z:
        for entry in z.infolist():
            if entry.is_dir():
                continue
            key = entry.filename.lstrip("/").lower().removeprefix("resource/")
            if not key:
                continue
            if not key.startswith("localizations/"):
                if locale:
                    key = "localizations/" + key
                elif key.split("/")[0] != "a":
                    key = "entity/" + key
            expected[key] = ("b", entry.filename, entry.file_size)
    count, total, pages = native.vanilla_pages(
        [(path, "a", "entity", locale), (path, "b", "entity", locale)], [], ["a"]
    )
    assert count == 2 * len(names)
    assert total == len(expected)
    actual = {}
    for first, last, body in pages:
        for line in body.splitlines():
            key, container, member, size = line.split("\t")
            assert first <= key <= last
            actual[key] = (container, member, int(size))
    assert list(actual) == sorted(expected)
    assert actual == expected
