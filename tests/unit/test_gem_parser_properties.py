"""GEM 状态机、字节区间与 options 无损替换测试。"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.gem_parser import (
    parse_gem_bytes,
    read_mod_tokens,
    replace_options_mods,
)

_STRING_CHARACTERS = st.characters(
    blacklist_categories=("Cs",),
    blacklist_characters="\r",
    max_codepoint=0x2FFF,
)
_STRING_VALUES = st.text(alphabet=_STRING_CHARACTERS, max_size=64)
_TOKEN_VALUES = st.lists(
    st.sampled_from(
        (
            "super_menu",
            "Super_Menu:0",
            "mod_3837938886",
            "mod_3838344354:0",
            "goh_fps_max:2",
            "本地模组:1",
        )
    ),
    max_size=8,
)


def _escape_gem_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def test_named_and_anonymous_nested_groups_are_preserved() -> None:
    """真实存档式匿名记录组与空组均应保留在 AST 中。"""
    data = (
        b"{saveinfo\r\n"
        b"\t{mapPoints\r\n"
        b"\t\t{\r\n"
        b"\t\t\t{name hq_a}\r\n"
        b"\t\t\t{nested {value 1}}\r\n"
        b"\t\t}\r\n"
        b"\t\t{}\r\n"
        b"\t}\r\n"
        b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n'
        b"}\r\n"
    )

    document = parse_gem_bytes(data)
    map_points = next(child for child in document.root.children if child.key == "mapPoints")

    assert len(map_points.children) == 2
    anonymous, empty = map_points.children
    assert anonymous.key == ""
    assert tuple(child.key for child in anonymous.children) == ("name", "nested")
    assert empty.key == ""
    assert empty.children == ()
    assert empty.values == ()
    assert data[anonymous.start_byte : anonymous.end_byte].startswith(b"{\r\n")
    assert data[empty.start_byte : empty.end_byte] == b"{}"


@settings(max_examples=250, deadline=None)
@given(value=_STRING_VALUES)
def test_semicolons_quotes_and_escapes_are_string_content(value: str) -> None:
    """注释符、分号、引号和反斜杠位于字符串中时不得改变值。"""
    encoded = _escape_gem_string(value)
    data = f'{{mod\r\n\t{{desc "{encoded}"}}\r\n}}\r\n'.encode()

    document = parse_gem_bytes(data)
    desc = document.root.children[0]
    token = desc.values[0].token

    assert token.value == value
    assert data[token.start_byte : token.end_byte] == f'"{encoded}"'.encode()


@settings(max_examples=250, deadline=None)
@given(value=_STRING_VALUES, new_tokens=_TOKEN_VALUES)
def test_mods_replacement_preserves_all_other_bytes(
    value: str,
    new_tokens: list[str],
) -> None:
    """替换已有 mods 块时，独立比较替换区间前后的全部字节。"""
    encoded = _escape_gem_string(value)
    original = (
        b"{options\r\n"
        b"\t{video\r\n"
        + f'\t\t{{label "{encoded}"}}\r\n'.encode()
        + b"\t}\r\n"
        + "\t; 用户注释必须保留\r\n".encode()
        + b'\t{mods\r\n\t\t"Super_Menu"\r\n\t}\r\n'
        + b"}\r\n"
    )

    replacement = replace_options_mods(original, new_tokens)
    updated = replacement.data

    assert updated[: replacement.new_start_byte] == original[: replacement.old_start_byte]
    assert updated[replacement.new_end_byte :] == original[replacement.old_end_byte :]
    assert read_mod_tokens(parse_gem_bytes(updated))[0] == replacement.normalized_tokens


@settings(max_examples=250, deadline=None)
@given(value=_STRING_VALUES, new_tokens=_TOKEN_VALUES)
def test_missing_mods_insertion_preserves_all_original_bytes(
    value: str,
    new_tokens: list[str],
) -> None:
    """向无 mods 块的 options 插入时，原文件仅增加一个连续块。"""
    encoded = _escape_gem_string(value)
    original = (
        b"{options\r\n"
        + f'\t{{input\r\n\t\t{{binding "{encoded}"}}\r\n\t}}\r\n'.encode()
        + b"}\r\n"
    )

    replacement = replace_options_mods(original, new_tokens)
    updated = replacement.data

    assert updated[: replacement.new_start_byte] == original[: replacement.old_start_byte]
    assert updated[replacement.new_end_byte :] == original[replacement.old_end_byte :]
    assert read_mod_tokens(parse_gem_bytes(updated))[0] == replacement.normalized_tokens


def test_only_direct_options_mods_block_is_replaced() -> None:
    """嵌套匿名组或子块中的同名节点不得被根级局部替换触及。"""
    original = (
        b'{options\r\n\t{custom {mods "nested:0"}}\r\n\t{mods\r\n\t\t"top_level:0"\r\n\t}\r\n}\r\n'
    )
    replacement = replace_options_mods(original, ["replacement:0"])

    assert b'{custom {mods "nested:0"}}' in replacement.data
    assert read_mod_tokens(parse_gem_bytes(replacement.data))[0] == ("replacement:0",)


def test_mod_token_normalization_and_stable_deduplication() -> None:
    """读取时兼容缺失补丁段、大小写差异及工坊 :0。"""
    data = (
        b"{options\r\n"
        b"\t{mods\r\n"
        b'\t\t"Super_Menu"\r\n'
        b'\t\t"super_menu:0"\r\n'
        b'\t\t"mod_3837938886"\r\n'
        b'\t\t"mod_3837938886:99"\r\n'
        b"\t}\r\n"
        b"}\r\n"
    )
    tokens, duplicates = read_mod_tokens(parse_gem_bytes(data))

    assert tokens == ("super_menu:0", "mod_3837938886:0")
    assert duplicates == ("super_menu:0", "mod_3837938886:0")
