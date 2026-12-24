"""Pure boundary checks used by launch, conflict and diagnostics use cases."""

import struct
import subprocess

import pytest

from goh_mm.services import conflict_service as conflict
from goh_mm.services import static_audit_service as audit
from goh_mm.services.launcher_service import _fallback_windows_parse, parse_windows_arguments


@pytest.mark.parametrize(
    "args", [(), ("",), ("中文", "two words", "x\\", r"\""), ("a b\\", 'x"y', r"c:\mod")]
)
def test_arguments_roundtrip(args):
    assert _fallback_windows_parse("  " + subprocess.list2cmdline(args) + "\t") == args


def test_invalid_arguments():
    assert _fallback_windows_parse('"a""b"') == ('a"b',)
    with pytest.raises(ValueError, match="未闭合"):
        _fallback_windows_parse('"unfinished')
    with pytest.raises(ValueError, match="NUL"):
        parse_windows_arguments("a\0b")


def test_diff_allocation():
    for args in [(-1, 1), (1, 0)]:
        with pytest.raises(ValueError, match="必须为正数"):
            conflict._DiffBudget(*args)
    budget = conflict._DiffBudget(11, 2)
    assert not budget.reserve(1)
    with pytest.raises(RuntimeError):
        budget.finish_comparison()
    budget.begin_comparison()
    with pytest.raises(RuntimeError):
        budget.begin_comparison()
    with pytest.raises(ValueError, match="不能为负数"):
        budget.reserve(-1)
    assert not budget.reserve(6)
    assert budget.reserve(2)
    budget.finish_comparison()
    budget.begin_comparison()
    assert budget.reserve(9)
    assert not budget.reserve(1)
    budget.finish_comparison()


def test_delete_boundary():
    assert conflict.normalize_delete_prefix("../resource//x/.././Y/") == "y/"
    assert conflict.normalize_delete_prefix("resource/..") == ""
    assert not conflict._matches_delete_prefix("y", "")
    assert conflict._matches_delete_prefix("y/a", "y/")
    assert not conflict._matches_delete_prefix("yes", "y")
    assert conflict._matches_delete_prefix("y", "y")


@pytest.mark.parametrize(
    ("path", "label"),
    [
        ("set/breed/presets/perks/a.inc", "兵种全局属性宏"),
        ("SET/ballistics.set", "核心弹道与全局规则"),
        ("x/roster_conquest.set", "征服模式花名册"),
        ("set/dynamic_campaign/unit_research_x.set", "动态征服科研树"),
        ("script/multiplayer/a", "多人与模式脚本"),
        ("set/ability/veterancy.inc", "老兵等级与加成"),
        ("set/breed/a", "兵种属性定义"),
        ("set/stuff/x", "武器与物品属性"),
        ("entity/a", "载具与建筑实体"),
        ("map/a", "地图与任务场景"),
        ("x/video_bkg.dds", "界面布局与视觉资源"),
        ("x.PO", "文本与本地化词典"),
        ("x.tga", "贴图与图标资源"),
        ("x.ogg", "音效与语音资源"),
        ("x.txt", "通用游戏资源"),
    ],
)
def test_conflict_label(path, label):
    assert conflict._subsystem_for_path(path)[0] == label


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("", 1),
        ('msgid "a"\nmsgid "b"', 2),
        ('msgstr "a"', 1),
        ('msgid "a"', 1),
        ('"x"', 1),
        ('msgid "a"\n"x', 2),
        ('msgid "a"b"', 1),
        ('msgid "x"\nhello', 2),
    ],
)
def test_po_diagnostics(text, line):
    result = audit.audit_po_text(text)
    assert result
    assert result[0] == line


def test_po_escaped():
    assert (
        audit.audit_po_text('; note\n# 1\nmsgctxt "menu"\nmsgid "a"\n"b"\nmsgstr "a\\"b"') is None
    )


@pytest.mark.parametrize(
    ("kind", "width", "depth", "valid"),
    [(10, 144, 32, True), (2, 0, 24, False), (1, 144, 7, False), (0, 144, 16, False)],
)
def test_tga(kind, width, depth, valid):
    data = struct.pack("<2xB9xHHBx", kind, width, 72, depth)
    assert audit._inspect_image_header(data) == (("tga", 144, 72) if valid else None)
    assert audit._inspect_image_header(data[:15]) is None


@pytest.mark.parametrize(
    ("target", "expected"),
    [("/RESOURCE/a", "a"), ("/SET/X", "set/x"), ("../../x", "x"), ("abc\\DEF", "set/abc/def")],
)
def test_include(target, expected):
    assert audit._resolve_include_vfs_path("set/file.inc", target) == expected


@pytest.mark.parametrize(
    ("path", "rank"),
    [
        ("set/breed/presets/perks/a.inc", 0),
        ("set/multiplayer/units/x.set", 1),
        ("set/dynamic_campaign/unit_research_x.set", 2),
        ("set/ability/veterancy.inc", 3),
        ("localizations/en.po", 4),
        ("set/a.inc", 5),
    ],
)
def test_fast_audit(path, rank):
    assert audit._is_quick_candidate(path, 32)
    assert audit._quick_priority(path) == (rank, path)


def test_semver_order():
    from goh_mm.services.update_service import compare_semver

    versions = [
        "1.0.0-" + suffix
        for suffix in ("alpha", "alpha.1", "alpha.beta", "beta", "beta.2", "beta.11", "rc.1")
    ] + ["1.0.0"]
    for i, x in enumerate(versions):
        for j, y in enumerate(versions):
            assert compare_semver(x, y) == (i > j) - (i < j)
    with pytest.raises(ValueError, match="SemVer"):
        compare_semver("broken", "1.0.0")


@pytest.mark.parametrize(("status", "error"), [(403, "受限"), (404, "暂无"), (502, "502")])
def test_update_offline_errors(status, error):
    from urllib.error import HTTPError

    from goh_mm.services.update_service import UpdateService

    def offline(url, *args):
        raise HTTPError(url, status, "offline", {}, None)

    assert error in UpdateService(fetch_fn=offline).check_latest().error_message


@pytest.mark.parametrize("raw", [b"[]", b'{"tag_name":"invalid"}'])
def test_invalid_update_metadata(raw):
    from goh_mm.services.update_service import UpdateService

    assert UpdateService(fetch_fn=lambda *args: raw).check_latest().status == "error"


def test_unsafe_release_links():
    from goh_mm.services.update_service import UpdateService

    raw = b'{"tag_name":"2.0.0","html_url":"https://bad host/","assets":[null,{"name":"a","browser_download_url":"file:///bad"}]}'
    service = UpdateService(fetch_fn=lambda *args: raw)
    result = service.check_latest()
    assert result.release_url == service.releases_page_url
    assert not result.assets


def test_gem_walk():
    from goh_mm.core import gem_parser as gem

    doc = gem.parse_gem_bytes(b'{options {sound {level "12"}}}')
    assert gem.extract_first_value(doc, "OPTIONS", "sound", "level") == "12"
    assert gem.extract_first_value(doc, "missing", "level") is None
    assert gem.extract_first_value(doc, "sound", "missing") is None
    assert gem.extract_first_value(doc) is None
    with pytest.raises(gem.GemParseError):
        gem.normalize_mod_tokens([" "])
    assert gem.normalize_mod_tokens(["mod_local:3"])[0] == ("mod_local:3",)


@pytest.mark.parametrize("raw", [b"{wrong}", b"{options {mods} {mods}}"])
def test_ambiguous_options(raw):
    from goh_mm.core import gem_parser as gem

    doc = gem.parse_gem_bytes(raw)
    with pytest.raises(gem.GemParseError):
        gem.read_mod_tokens(doc)
    with pytest.raises(gem.GemParseError):
        gem.replace_options_mods(raw, [])
