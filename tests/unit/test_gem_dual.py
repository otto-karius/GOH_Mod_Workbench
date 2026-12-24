"""Differential syntax and deep graph checks."""

import sqlite3
import zipfile
from contextlib import closing

import goh_mm_native as native
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core import gem_dual
from goh_mm.core.exceptions import VfsIndexError
from goh_mm.core.models import ModRecord, ModRef, ModSource, VersionCompat
from goh_mm.services.static_audit_service import StaticAuditService
from goh_mm.services.vfs_index_service import VfsIndexService


@settings(max_examples=1000, deadline=None, database=None, derandomize=True)
@given(
    st.lists(
        st.sampled_from(
            [
                "{",
                "}",
                "(",
                ")",
                ';("x")\n',
                '"a\\"b"',
                '"',
                " ",
                "\n",
                "\\",
                "(* 1.0 %x)",
                '(define "火")',
                "a",
            ]
        ),
        min_size=1,
        max_size=48,
    )
)
def test_rust_dual(tokens):
    data = "".join(tokens).encode()
    assert native.parse_gem_batch([data]) == [gem_dual.reference(data)]


@pytest.mark.parametrize("data", [b"\xff", b"{" * 257, b'"\\', b")", b"(}", b"("])
def test_syntax_error(data):
    with pytest.raises(ValueError, match=r"depth|utf8|string|extra|mismatch|unclosed"):
        native.parse_gem_dual_syntax(data)
    assert native.parse_gem_batch([data]) == [gem_dual.reference(data)]


def test_directives(monkeypatch):
    raw = (
        b'\xef\xbb\xbf(define "x" (* 1.0 %x))\n(include\n"a.inc")'
        b' (other) () ("x") (define 5) ((x)) (include)'
    )
    tree = native.parse_gem_dual_syntax(raw)
    assert gem_dual.directives(raw, tree) == [
        ("define", "x", 1),
        ("include", "a.inc", 2),
        ("call", "x", 3),
    ]

    def missing(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(gem_dual.importlib, "import_module", missing)
    assert gem_dual.parse_batch([raw]) == [(tree, None)]


def test_deep_pages_and_graph(tmp_path):
    idx = VfsIndexService(tmp_path / "db")
    base = tmp_path / "game" / "resource" / "set"
    base.mkdir(parents=True)
    (base / "a.inc").write_bytes(b'(define "gone") (define "retained")')
    idx.index_vanilla(tmp_path / "game")
    root = tmp_path / "mod"
    (root / "resource").mkdir(parents=True)
    with zipfile.ZipFile(root / "resource" / "main.pak", "w") as z:
        z.writestr("set/a.inc", b'(include "b.inc")\n; (include "fake")')
        z.writestr("set/b.inc", b'(include "a.inc") (define "retained")')
        for i in range(3001):
            z.writestr(f"set/script{i}.set", b'{name "test"}')
        z.writestr("set/z.inc", b'(include\n"absent.inc")')
    record = ModRecord(
        ref=ModRef(ModSource.LOCAL, "mod"),
        folder_path=root,
        display_name="x",
        raw_name="x",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )
    idx.index_mod(record)
    service = StaticAuditService(idx)
    report = service.audit(records=[record], depth="deep")
    assert report.scanned_files == 3004
    assert not report.budget_reached
    rules = {x.rule_id: x for x in report.findings}
    assert rules["vanilla-define-removed"].detail == "gone"
    assert "include-cycle" in rules
    assert rules["broken-include-target"].vfs_path == "set/z.inc"
    assert service.audit(records=[record], depth="deep", cancel_check=lambda: True).cancelled
    with pytest.raises(VfsIndexError, match="索引"):
        idx.replace_includes(str(record.ref), "stale", set())
    with closing(sqlite3.connect(idx.db_path)) as c:
        assert c.execute("select count(*) from gem_includes").fetchone() == (3,)
        (root / "resource" / "new.set").write_bytes(b"{new}")
        idx.index_mod(record)
        assert c.execute("select count(*) from gem_includes").fetchone() == (0,)


def test_atomic_cancel(tmp_path):
    from goh_mm.ui.workers import JobContext, _JobEvent

    event = _JobEvent()
    job = JobContext("index", event, lambda *_: None)
    event.set()
    assert job.cancelled()
    with pytest.raises(InterruptedError, match="cancelled"):
        native.parse_gem_batch([b"{}"], job.native_token)
    with pytest.raises(InterruptedError, match="cancelled"):
        native.vanilla_pages([], [], [], job.native_token)
