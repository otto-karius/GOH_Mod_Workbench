"""重复行高差异文本的有界三方 Diff 语义与性能回归。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.gem_parser import parse_gem_bytes
from goh_mm.core.models import ModRef, ModSource
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.vfs_index_service import VfsIndexService

_HUNK_TAG = ("equal", "replace", "delete", "insert")


def _performance_fixture(payload_lines: int, last_value: str) -> bytes:
    lines = ["{performance_fixture\n"]
    lines.extend('{item "same_value"}\n' for _ in range(payload_lines - 1))
    lines.append(f'{{item "{last_value}"}}\n')
    lines.append("}\n")
    return "".join(lines).encode()


@pytest.mark.parametrize("payload_lines", [4000, 8000])
def test_public_read_diff_bounds_large_repeated_lines(
    tmp_path: Path,
    payload_lines: int,
) -> None:
    """公开三方路径对 4000/8000 重复行应在 1 秒内返回真实单行差异。"""
    index = VfsIndexService(tmp_path / f"repeated-{payload_lines}.sqlite3")
    refs: dict[str, ModRef] = {}
    for name in ("vanilla", "loser", "winner"):
        source = _performance_fixture(payload_lines, f"{name}_value")
        parse_gem_bytes(source)
        root = tmp_path / f"{payload_lines}-{name}"
        target = root / "resource" / "set" / "diff_perf_fixture.set"
        target.parent.mkdir(parents=True)
        target.write_bytes(source)
        source_key = "vanilla" if name == "vanilla" else f"local::{name}"
        index.index_source(source_key, root, vanilla=name == "vanilla")
        refs[name] = ModRef(ModSource.LOCAL, name)

    service = ConflictService(index)
    conflict = service.analyze((refs["loser"], refs["winner"]))[0]
    started = time.perf_counter()
    diff = service.read_diff(conflict, refs["loser"], ignore_whitespace=False)
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0
    for hunks in (
        diff.winner_vs_loser,
        diff.winner_vs_vanilla,
        diff.loser_vs_vanilla,
    ):
        assert tuple(hunk.tag for hunk in hunks) == ("equal", "replace", "equal")
        changed = hunks[1]
        assert changed.left_start == payload_lines
        assert changed.left_end == payload_lines + 1
        assert changed.right_start == payload_lines
        assert changed.right_end == payload_lines + 1
        assert changed.left_lines != changed.right_lines
        assert not any(hunk.coarse for hunk in hunks)


def test_repeated_middle_insert_and_delete_keep_exact_line_numbers() -> None:
    """高频重复块中间的单行增删由公共边缘隔离并保留正确零基行号。"""
    base_lines = ('{item "same_value"}\n',) * 4000
    left = "head\n" + "".join(base_lines) + "tail\n"
    inserted = (
        "head\n"
        + "".join(base_lines[:2000])
        + '{item "inserted"}\n'
        + "".join(base_lines[2000:])
        + "tail\n"
    )
    inserted_hunks = ConflictService._make_hunks(left, inserted, False)
    insertion = next(hunk for hunk in inserted_hunks if hunk.tag == "insert")
    assert insertion.left_start == insertion.left_end == 2001
    assert insertion.right_start == 2001
    assert insertion.right_end == 2002
    assert insertion.right_lines == ('{item "inserted"}\n',)
    assert not insertion.coarse

    deleted_hunks = ConflictService._make_hunks(inserted, left, False)
    deletion = next(hunk for hunk in deleted_hunks if hunk.tag == "delete")
    assert deletion.left_start == 2001
    assert deletion.left_end == 2002
    assert deletion.right_start == deletion.right_end == 2001
    assert deletion.left_lines == ('{item "inserted"}\n',)
    assert not deletion.coarse


def test_large_unique_anchor_block_preserves_real_equal_region() -> None:
    """无公共首尾的大段仍可用有序唯一锚点保留真实 equal 主体。"""
    common = "".join(f"line-{index}\n" for index in range(1000))
    left = "left-head\n" + common + "left-tail\n"
    right = "right-head\n" + common + "right-tail\n"
    hunks = ConflictService._make_hunks(left, right, ignore_whitespace=False)

    assert tuple(hunk.tag for hunk in hunks) == ("replace", "equal", "replace")
    equal = hunks[1]
    assert equal.left_start == equal.right_start == 1
    assert equal.left_end == equal.right_end == 1001
    assert "".join(equal.left_lines) == common
    assert "".join(equal.right_lines) == common


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (
            "".join(("left\n",) * 8000),
            "".join(("right\n",) * 8000),
        ),
        (
            "".join(("A\n", "B\n") * 4000),
            "".join(("B\n", "A\n") * 4000),
        ),
    ],
)
def test_large_no_unique_anchor_segments_degrade_only_to_replace(
    left: str,
    right: str,
) -> None:
    """无唯一锚点的大段不猜 equal，而用覆盖完整区间的 replace 明确降级。"""
    hunks = ConflictService._make_hunks(left, right, ignore_whitespace=False)
    assert len(hunks) == 1
    assert hunks[0].tag == "replace"
    assert hunks[0].coarse
    assert hunks[0].left_start == hunks[0].right_start == 0
    assert hunks[0].left_end == len(left.splitlines())
    assert hunks[0].right_end == len(right.splitlines())


def test_shared_budget_exhaustion_marks_only_real_coarse_replaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三组比较共享预算，耗尽后的高重复块显式 coarse，先前小块仍保留细粒度。"""
    index = VfsIndexService(tmp_path / "segmented.sqlite3")
    refs: dict[str, ModRef] = {}
    for name, letters in (
        ("winner", ("a", "b")),
        ("loser", ("b", "a")),
        ("vanilla", ("c", "b")),
    ):
        lines = ["{review\n"]
        for number in range(20):
            lines.append(f'{{anchor "{number}"}}\n')
            lines.extend(f"{{item {letters[0]}}}\n" for _ in range(120))
            lines.extend(f"{{item {letters[1]}}}\n" for _ in range(120))
            lines.append(f'{{changed "{name}_{number}"}}\n')
        lines.append("}\n")
        source = "".join(lines).encode()
        parse_gem_bytes(source)
        root = tmp_path / f"segmented-{name}"
        target = root / "resource" / "set" / "segmented.set"
        target.parent.mkdir(parents=True)
        target.write_bytes(source)
        source_key = "vanilla" if name == "vanilla" else f"local::{name}"
        index.index_source(source_key, root, vanilla=name == "vanilla")
        refs[name] = ModRef(ModSource.LOCAL, name)

    service = ConflictService(index)
    conflict = service.analyze((refs["loser"], refs["winner"]))[0]
    exact = service.read_diff(conflict, refs["loser"], ignore_whitespace=False)
    for view in (exact.winner_vs_loser, exact.winner_vs_vanilla, exact.loser_vs_vanilla):
        assert not any(h.coarse for h in view)
        assert any(h.tag == "equal" for h in view)
    # Keep the historical bounded fallback contract when the extension is absent.
    import sys

    monkeypatch.setitem(sys.modules, "goh_mm_native", None)
    started = time.perf_counter()
    diff = service.read_diff(conflict, refs["loser"], ignore_whitespace=False)
    assert time.perf_counter() - started < 1.0

    for hunks in (
        diff.winner_vs_loser,
        diff.winner_vs_vanilla,
        diff.loser_vs_vanilla,
    ):
        assert any(hunk.coarse for hunk in hunks)
        assert any(hunk.tag == "replace" and not hunk.coarse for hunk in hunks)


@settings(max_examples=200, deadline=None)
@given(
    left_lines=st.lists(
        st.sampled_from(("A\n", "B\n", " A \n", "X\n", "Y Z\n")),
        min_size=0,
        max_size=30,
    ),
    right_lines=st.lists(
        st.sampled_from(("A\n", "B\n", " A \n", "X\n", "Y Z\n")),
        min_size=0,
        max_size=30,
    ),
    ignore_whitespace=st.booleans(),
)
def test_bounded_hunks_cover_both_sides_and_never_fake_equal(
    left_lines: list[str],
    right_lines: list[str],
    ignore_whitespace: bool,
) -> None:
    """任意小序列的所有 hunk 连续覆盖完整文本，equal 必须真实相等。"""
    left = "".join(left_lines)
    right = "".join(right_lines)
    hunks = ConflictService._make_hunks(left, right, ignore_whitespace)
    left_cursor = 0
    right_cursor = 0
    reconstructed_left: list[str] = []
    reconstructed_right: list[str] = []

    for hunk in hunks:
        assert hunk.tag in _HUNK_TAG
        assert hunk.left_start == left_cursor
        assert hunk.right_start == right_cursor
        assert hunk.left_end >= hunk.left_start
        assert hunk.right_end >= hunk.right_start
        assert not (hunk.left_start == hunk.left_end and hunk.right_start == hunk.right_end)
        if hunk.tag == "equal":
            assert len(hunk.left_lines) == len(hunk.right_lines)
            for left_line, right_line in zip(
                hunk.left_lines,
                hunk.right_lines,
                strict=True,
            ):
                if ignore_whitespace:
                    assert " ".join(left_line.split()) == " ".join(right_line.split())
                else:
                    assert left_line == right_line
        elif hunk.tag == "replace":
            assert hunk.left_lines
            assert hunk.right_lines
        elif hunk.tag == "delete":
            assert hunk.left_lines
            assert not hunk.right_lines
        else:
            assert not hunk.left_lines
            assert hunk.right_lines
        if hunk.coarse:
            assert hunk.tag == "replace"
        reconstructed_left.extend(hunk.left_lines)
        reconstructed_right.extend(hunk.right_lines)
        left_cursor = hunk.left_end
        right_cursor = hunk.right_end

    assert left_cursor == len(left_lines)
    assert right_cursor == len(right_lines)
    assert "".join(reconstructed_left) == left
    assert "".join(reconstructed_right) == right
