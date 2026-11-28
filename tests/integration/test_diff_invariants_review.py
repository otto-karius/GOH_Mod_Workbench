"""从公开三方差异接口独立核验修补算法不会遗漏、伪造或错位文本。"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from goh_mm.core.models import DiffHunk, ModRef, ModSource
from goh_mm.services.conflict_service import ConflictService
from goh_mm.services.vfs_index_service import VfsIndexService


def _comparison(value: str, ignore_whitespace: bool) -> str:
    """独立定义用户可选的逐行空白比较语义。"""
    return " ".join(value.split()) if ignore_whitespace else value


def _assert_lossless(
    hunks: tuple[DiffHunk, ...], left: str, right: str, ignore_whitespace: bool
) -> None:
    """两侧必须连续覆盖全文；equal 绝不能包含实际不同的比较行。"""
    left_lines = left.splitlines(keepends=True)
    right_lines = right.splitlines(keepends=True)
    left_position = right_position = 0
    reconstructed_left: list[str] = []
    reconstructed_right: list[str] = []
    for hunk in hunks:
        assert (hunk.left_start, hunk.right_start) == (left_position, right_position)
        assert hunk.left_end >= hunk.left_start
        assert hunk.right_end >= hunk.right_start
        assert tuple(left_lines[hunk.left_start : hunk.left_end]) == hunk.left_lines
        assert tuple(right_lines[hunk.right_start : hunk.right_end]) == hunk.right_lines
        if hunk.tag == "equal":
            assert [_comparison(line, ignore_whitespace) for line in hunk.left_lines] == [
                _comparison(line, ignore_whitespace) for line in hunk.right_lines
            ]
        elif hunk.tag == "insert":
            assert not hunk.left_lines
            assert hunk.right_lines
        elif hunk.tag == "delete":
            assert hunk.left_lines
            assert not hunk.right_lines
        else:
            assert hunk.tag == "replace"
            assert hunk.left_lines
            assert hunk.right_lines
        reconstructed_left.extend(hunk.left_lines)
        reconstructed_right.extend(hunk.right_lines)
        left_position, right_position = hunk.left_end, hunk.right_end
    assert reconstructed_left == left_lines
    assert reconstructed_right == right_lines
    assert (left_position, right_position) == (len(left_lines), len(right_lines))
    if [_comparison(line, ignore_whitespace) for line in left_lines] == [
        _comparison(line, ignore_whitespace) for line in right_lines
    ]:
        assert all(hunk.tag == "equal" for hunk in hunks)


_lines = st.lists(
    st.sampled_from((' {item "甲"}\n', '{item "乙"}\r\n', "{item 0}\n", "{item 1}\n", "\n")),
    max_size=65,
)


@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    winner_lines=_lines, loser_lines=_lines, vanilla_lines=_lines, ignore_whitespace=st.booleans()
)
def test_public_three_way_diff_reconstructs_every_side_exactly(
    tmp_path: Path, winner_lines, loser_lines, vanilla_lines, ignore_whitespace: bool
):
    """200 组重复行/空白/混合换行三方文本都经真实 SQLite/VFS 公开路径。"""
    with TemporaryDirectory(dir=tmp_path) as directory:
        root = Path(directory)
        contents = {
            "winner": "{review\n" + "".join(winner_lines) + "}\n",
            "loser": "{review\n" + "".join(loser_lines) + "}\n",
            "vanilla": "{review\n" + "".join(vanilla_lines) + "}\n",
        }
        index = VfsIndexService(root / "index.sqlite3")
        for name, content in contents.items():
            source = root / name
            target = source / "resource/set/review.set"
            target.parent.mkdir(parents=True)
            target.write_bytes(content.encode("utf-8"))
            key = "vanilla" if name == "vanilla" else f"local::{name}"
            index.index_source(key, source, vanilla=name == "vanilla")
        refs = [ModRef(ModSource.LOCAL, name) for name in ("loser", "winner")]
        service = ConflictService(index)
        result = service.read_diff(service.analyze(refs)[0], ignore_whitespace=ignore_whitespace)
        for hunks, left, right in (
            (result.winner_vs_loser, contents["winner"], contents["loser"]),
            (result.winner_vs_vanilla, contents["winner"], contents["vanilla"]),
            (result.loser_vs_vanilla, contents["loser"], contents["vanilla"]),
        ):
            _assert_lossless(hunks, left, right, ignore_whitespace)
