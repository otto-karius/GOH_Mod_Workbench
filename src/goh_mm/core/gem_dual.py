"""GEM script syntax and static references. Options retain their strict reader."""

from __future__ import annotations

import importlib
import re
from typing import NamedTuple, Protocol, cast

Node = tuple[int, int, int, int, int]
Tree = list[Node]
Parsed = tuple[Tree, tuple[int, str] | None]
_TOKEN = re.compile(rb'\s+|;[^\n]*|"(?:\\[\s\S]|[^"\\])*"|["{}()]|[^\s;{}()"]+')


class NativeGem(Protocol):
    def parse_gem_batch(
        self, documents: list[bytes], cancel_token: object | None = None
    ) -> list[Parsed]: ...


def reference(data: bytes) -> Parsed:
    """Independent byte lexer for differential checks and non-native installations."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return [], (1, "utf8")
    stack: list[int] = []
    tree: Tree = []
    line = 1
    for item in _TOKEN.finditer(data, 3 if data.startswith(b"\xef\xbb\xbf") else 0):
        word = item[0]
        first = line
        line += word.count(b"\n")
        if word.isspace() or word.startswith(b";"):
            continue
        parent = stack[-1] + 1 if stack else 0
        if word == b'"':
            return [], (first, "string")
        if word in (b"{", b"("):
            if len(stack) == 256:
                return [], (first, "depth")
            stack.append(len(tree))
            tree.append((parent, word[0], item.start(), 0, first))
        elif word in (b"}", b")"):
            if not stack:
                return [], (first, "extra")
            idx = stack.pop()
            owner, kind, start, _, lineno = tree[idx]
            if kind != {b"}": 123, b")": 40}[word]:
                return [], (first, "mismatch")
            tree[idx] = (owner, kind, start, item.end(), lineno)
        else:
            tree.append(
                (parent, 34 if word.startswith(b'"') else 0, item.start(), item.end(), first)
            )
    if stack:
        return [], (tree[stack[-1]][4], "unclosed")
    return tree, None


def parse_batch(documents: list[bytes], cancel_token: object | None = None) -> list[Parsed]:
    try:
        native = cast(NativeGem, importlib.import_module("goh_mm_native"))
    except ModuleNotFoundError:
        return [reference(data) for data in documents]
    return native.parse_gem_batch(documents, cancel_token)


class Directive(NamedTuple):
    kind: str
    value: str
    line: int


def directives(data: bytes, tree: Tree) -> list[Directive]:
    result = []
    for i, (_, kind, _, _, line) in enumerate(tree):
        if kind != 40 or i + 1 >= len(tree):
            continue
        owner, tag, start, end, _ = tree[i + 1]
        if owner != i + 1:
            continue
        if tag == 34:
            result.append(Directive("call", data[start + 1 : end - 1].decode(), line))
            continue
        if tag != 0 or i + 2 >= len(tree):
            continue
        key = data[start:end].lower()
        if key not in (b"include", b"define"):
            continue
        owner, tag, start, end, _ = tree[i + 2]
        if owner != i + 1 or tag != 34:
            continue
        result.append(Directive(key.decode(), data[start + 1 : end - 1].decode(), line))
    return result
