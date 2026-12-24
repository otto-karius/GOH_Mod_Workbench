"""单趟状态机 GEM 词法、语法解析与 `options.set` 无损局部替换。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from goh_mm.core.exceptions import GemEncodingError, GemParseError


class GemTokenKind(StrEnum):
    """GEM 词法单元类型。"""

    LBRACE = "lbrace"
    RBRACE = "rbrace"
    STRING = "string"
    ATOM = "atom"


@dataclass(frozen=True, slots=True)
class GemToken:
    """带字符与 UTF-8 字节区间的词法单元。"""

    kind: GemTokenKind
    value: str
    start: int
    end: int
    start_byte: int
    end_byte: int
    line: int
    column: int

    @property
    def start_offset(self) -> int:
        """字符起始偏移兼容别名。"""
        return self.start

    @property
    def end_offset(self) -> int:
        """字符结束偏移兼容别名。"""
        return self.end

    @property
    def start_byte_offset(self) -> int:
        """UTF-8 字节起始偏移显式别名。"""
        return self.start_byte

    @property
    def end_byte_offset(self) -> int:
        """UTF-8 字节结束偏移显式别名。"""
        return self.end_byte


@dataclass(frozen=True, slots=True)
class GemValue:
    """块中的值节点。"""

    token: GemToken

    @property
    def value(self) -> str:
        return self.token.value


@dataclass(frozen=True, slots=True)
class GemBlock:
    """GEM 块节点。"""

    key: str
    children: tuple[GemBlock, ...]
    values: tuple[GemValue, ...]
    start: int
    end: int
    start_byte: int
    end_byte: int
    open_token: GemToken
    key_token: GemToken
    close_token: GemToken


type GemNode = GemBlock | GemValue


@dataclass(frozen=True, slots=True)
class GemDocument:
    """完整解析结果（严格单根块）。"""

    root: GemBlock
    nodes: tuple[GemNode, ...]
    tokens: tuple[GemToken, ...]
    text: str
    source_bytes: bytes
    byte_offsets: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class GemNodesDocument:
    """允许顶层并列多块的完整解析结果（适用于 `mod.info` 等）。"""

    blocks: tuple[GemBlock, ...]
    nodes: tuple[GemNode, ...]
    tokens: tuple[GemToken, ...]
    text: str
    source_bytes: bytes
    byte_offsets: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ModsReplacementResult:
    """局部替换结果与可审计区间。"""

    data: bytes
    old_start_byte: int
    old_end_byte: int
    new_start_byte: int
    new_end_byte: int
    normalized_tokens: tuple[str, ...]
    duplicate_tokens: tuple[str, ...]


def _byte_offsets(text: str) -> tuple[int, ...]:
    offsets = [0]
    total = 0
    for character in text:
        total += len(character.encode("utf-8"))
        offsets.append(total)
    return tuple(offsets)


class _Lexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.offsets = _byte_offsets(text)
        self.position = int(text.startswith("\ufeff"))
        self.line = 1
        self.column = 1

    def _advance(self, count: int = 1) -> None:
        for _ in range(count):
            if self.position >= len(self.text):
                return
            character = self.text[self.position]
            self.position += 1
            if character == "\n":
                self.line += 1
                self.column = 1
            else:
                self.column += 1

    def _token(
        self,
        kind: GemTokenKind,
        value: str,
        start: int,
        line: int,
        column: int,
    ) -> GemToken:
        return GemToken(
            kind=kind,
            value=value,
            start=start,
            end=self.position,
            start_byte=self.offsets[start],
            end_byte=self.offsets[self.position],
            line=line,
            column=column,
        )

    def scan(self) -> tuple[GemToken, ...]:
        tokens: list[GemToken] = []
        while self.position < len(self.text):
            character = self.text[self.position]
            if character.isspace():
                self._advance()
                continue
            if character == ";":
                while self.position < len(self.text) and self.text[self.position] != "\n":
                    self._advance()
                continue

            start = self.position
            line = self.line
            column = self.column
            if character == "{":
                self._advance()
                tokens.append(self._token(GemTokenKind.LBRACE, "{", start, line, column))
                continue
            if character == "}":
                self._advance()
                tokens.append(self._token(GemTokenKind.RBRACE, "}", start, line, column))
                continue
            if character == '"':
                self._advance()
                value_parts: list[str] = []
                while self.position < len(self.text):
                    current = self.text[self.position]
                    if current == '"':
                        self._advance()
                        tokens.append(
                            self._token(
                                GemTokenKind.STRING,
                                "".join(value_parts),
                                start,
                                line,
                                column,
                            )
                        )
                        break
                    if current == "\\":
                        self._advance()
                        if self.position >= len(self.text):
                            raise GemParseError(
                                line,
                                column,
                                "字符串末尾存在未完成转义。",
                                byte_offset=self.offsets[start],
                            )
                        escaped = self.text[self.position]
                        if escaped in {'"', "\\"}:
                            value_parts.append(escaped)
                        else:
                            value_parts.extend(("\\", escaped))
                        self._advance()
                        continue
                    value_parts.append(current)
                    self._advance()
                else:
                    raise GemParseError(
                        line,
                        column,
                        "字符串缺少结束引号。",
                        byte_offset=self.offsets[start],
                    )
                continue

            value_start = self.position
            while self.position < len(self.text):
                current = self.text[self.position]
                if current.isspace() or current in '{}";':
                    break
                self._advance()
            if self.position == value_start:
                raise GemParseError(
                    self.line,
                    self.column,
                    f"无法识别的字符 {self.text[self.position]!r}。",
                    byte_offset=self.offsets[self.position],
                )
            tokens.append(
                self._token(
                    GemTokenKind.ATOM,
                    self.text[value_start : self.position],
                    start,
                    line,
                    column,
                )
            )
        return tuple(tokens)


class _Parser:
    def __init__(self, tokens: tuple[GemToken, ...]) -> None:
        self.tokens = tokens
        self.position = 0

    def parse(self) -> tuple[GemNode, ...]:
        nodes: list[GemNode] = []
        while self.position < len(self.tokens):
            if self.tokens[self.position].kind is GemTokenKind.RBRACE:
                token = self.tokens[self.position]
                raise GemParseError(
                    token.line,
                    token.column,
                    "出现没有对应左花括号的右花括号。",
                    byte_offset=token.start_byte,
                )
            nodes.append(self._parse_node())
        return tuple(nodes)

    def _parse_node(self) -> GemNode:
        token = self.tokens[self.position]
        if token.kind is GemTokenKind.LBRACE:
            return self._parse_block()
        if token.kind is GemTokenKind.RBRACE:
            raise GemParseError(
                token.line,
                token.column,
                "意外出现右花括号。",
                byte_offset=token.start_byte,
            )
        self.position += 1
        return GemValue(token)

    def _parse_block(self) -> GemBlock:
        open_token = self.tokens[self.position]
        self.position += 1
        if self.position >= len(self.tokens):
            raise GemParseError(
                open_token.line,
                open_token.column,
                "块缺少键名和右花括号。",
                byte_offset=open_token.start_byte,
            )
        key = ""
        key_token = open_token
        candidate_key = self.tokens[self.position]
        if candidate_key.kind in {GemTokenKind.ATOM, GemTokenKind.STRING}:
            key = candidate_key.value
            key_token = candidate_key
            self.position += 1

        children: list[GemBlock] = []
        values: list[GemValue] = []
        while self.position < len(self.tokens):
            token = self.tokens[self.position]
            if token.kind is GemTokenKind.RBRACE:
                self.position += 1
                return GemBlock(
                    key=key,
                    children=tuple(children),
                    values=tuple(values),
                    start=open_token.start,
                    end=token.end,
                    start_byte=open_token.start_byte,
                    end_byte=token.end_byte,
                    open_token=open_token,
                    key_token=key_token,
                    close_token=token,
                )
            node = self._parse_node()
            if isinstance(node, GemBlock):
                children.append(node)
            else:
                values.append(node)

        raise GemParseError(
            open_token.line,
            open_token.column,
            f"块 {key!r} 缺少右花括号。" if key else "匿名块缺少右花括号。",
            byte_offset=open_token.start_byte,
        )


def parse_gem_bytes(data: bytes) -> GemDocument:
    """严格按 UTF-8 解码并解析单个 GEM 根块。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GemEncodingError(f"GEM 文件必须为 UTF-8；无效字节位于偏移 {exc.start}。") from exc
    lexer = _Lexer(text)
    tokens = lexer.scan()
    nodes = _Parser(tokens).parse()
    blocks = [node for node in nodes if isinstance(node, GemBlock)]
    if len(blocks) != 1 or len(nodes) != 1:
        first = nodes[0] if nodes else None
        line = first.key_token.line if isinstance(first, GemBlock) else 1
        column = first.key_token.column if isinstance(first, GemBlock) else 1
        raise GemParseError(line, column, "GEM 文件必须包含且仅包含一个根块。")
    if not blocks[0].key:
        raise GemParseError(
            blocks[0].open_token.line,
            blocks[0].open_token.column,
            "GEM 根块必须具有键名。",
            byte_offset=blocks[0].start_byte,
        )
    return GemDocument(
        root=blocks[0],
        nodes=nodes,
        tokens=tokens,
        text=text,
        source_bytes=data,
        byte_offsets=lexer.offsets,
    )


def parse_gem_text(text: str) -> GemDocument:
    """把文本编码为 UTF-8 后解析（严格单根块）。"""
    return parse_gem_bytes(text.encode("utf-8"))


def parse_gem_nodes_bytes(data: bytes) -> GemNodesDocument:
    """按 UTF-8 解码并解析允许顶层并列多块的 GEM 文档。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GemEncodingError(f"GEM 文件必须为 UTF-8；无效字节位于偏移 {exc.start}。") from exc
    lexer = _Lexer(text)
    tokens = lexer.scan()
    nodes = _Parser(tokens).parse()
    blocks = tuple(node for node in nodes if isinstance(node, GemBlock))
    if not nodes:
        raise GemParseError(1, 1, "GEM 文件为空，缺少任何有效节点。")
    return GemNodesDocument(
        blocks=blocks,
        nodes=nodes,
        tokens=tokens,
        text=text,
        source_bytes=data,
        byte_offsets=lexer.offsets,
    )


def parse_gem_nodes_text(text: str) -> GemNodesDocument:
    """把文本编码为 UTF-8 后解析多顶层块 GEM 文档。"""
    return parse_gem_nodes_bytes(text.encode("utf-8"))


def direct_children(block: GemBlock, key: str) -> tuple[GemBlock, ...]:
    """按大小写不敏感方式查找直接子块。"""
    folded = key.casefold()
    return tuple(child for child in block.children if child.key.casefold() == folded)


def first_direct_child(block: GemBlock, key: str) -> GemBlock | None:
    """返回首个大小写不敏感匹配的直接子块。"""
    children = direct_children(block, key)
    return children[0] if children else None


def extract_first_value(document: GemDocument, *path: str) -> str | None:
    """按块路径提取首个值。"""
    block = document.root
    if path and path[0].casefold() == block.key.casefold():
        path = path[1:]
    for key in path[:-1]:
        child = first_direct_child(block, key)
        if child is None:
            return None
        block = child
    if not path:
        return block.values[0].value if block.values else None
    child = first_direct_child(block, path[-1])
    if child is None:
        return None
    return child.values[0].value if child.values else None


def _normalize_single_mod_token(value: str) -> str:
    token = value.strip()
    if not token:
        raise GemParseError(1, 1, "模组条目不能为空。")
    if token.casefold().startswith("mod_") and token[4:].isdigit():
        return f"mod_{token[4:]}:0"
    if token.casefold().startswith("mod_") and ":" in token:
        workshop_id, _, patch = token[4:].partition(":")
        if workshop_id.isdigit() and patch.isdigit():
            return f"mod_{workshop_id}:0"
    base, separator, patch = token.rpartition(":")
    if separator and base and patch.isdigit():
        return f"{base.casefold()}:{int(patch)}"
    return f"{token.casefold()}:0"


def normalize_mod_tokens(
    values: tuple[str, ...] | list[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """规范化大小写、缺失 `:0` 和工坊补丁并稳定去重。"""
    normalized: list[str] = []
    duplicates: list[str] = []
    seen: set[str] = set()
    for value in values:
        token = _normalize_single_mod_token(value)
        folded = token.casefold()
        if folded in seen:
            duplicates.append(token)
            continue
        seen.add(folded)
        normalized.append(token)
    return tuple(normalized), tuple(duplicates)


def read_mod_tokens(document: GemDocument) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """读取根 `options` 的一层 `mods` 值并规范化。"""
    if document.root.key.casefold() != "options":
        raise GemParseError(
            document.root.key_token.line,
            document.root.key_token.column,
            "根块必须是 options。",
            byte_offset=document.root.start_byte,
        )
    mods_blocks = direct_children(document.root, "mods")
    if len(mods_blocks) > 1:
        second = mods_blocks[1]
        raise GemParseError(
            second.key_token.line,
            second.key_token.column,
            "根 options 下存在多个 mods 块，拒绝有歧义的修改。",
            byte_offset=second.start_byte,
        )
    if not mods_blocks:
        return (), ()
    raw_values = tuple(value.value for value in mods_blocks[0].values)
    return normalize_mod_tokens(raw_values)


def _escape_gem_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def format_mods_block(tokens: tuple[str, ...], *, newline: bytes = b"\r\n") -> bytes:
    """按 GEM2 的 Tab 缩进格式生成 mods 块。"""
    lines = [b"\t{mods"]
    for token in tokens:
        encoded = _escape_gem_string(token).encode("utf-8")
        lines.append(b'\t\t"' + encoded + b'"')
    lines.append(b"\t}")
    return newline.join(lines) + newline


def _expanded_block_span(data: bytes, block: GemBlock) -> tuple[int, int]:
    start = block.start_byte
    line_start = data.rfind(b"\n", 0, start) + 1
    if data[line_start:start].strip(b" \t") == b"":
        start = line_start

    end = block.end_byte
    line_end = data.find(b"\n", end)
    if line_end >= 0 and data[end:line_end].strip(b" \t\r") == b"":
        return start, line_end + 1
    if data[end : end + 2] == b"\r\n":
        return start, end + 2
    if data[end : end + 1] in {b"\r", b"\n"}:
        return start, end + 1
    return start, end


def replace_options_mods(
    data: bytes,
    tokens: tuple[str, ...] | list[str],
    *,
    newline: bytes = b"\r\n",
) -> ModsReplacementResult:
    """仅修改根 `options` 的一层 `mods` 块，其余字节保持原样。"""
    document = parse_gem_bytes(data)
    if document.root.key.casefold() != "options":
        raise GemParseError(
            document.root.key_token.line,
            document.root.key_token.column,
            "根块必须是 options。",
            byte_offset=document.root.start_byte,
        )
    mods_blocks = direct_children(document.root, "mods")
    if len(mods_blocks) > 1:
        second = mods_blocks[1]
        raise GemParseError(
            second.key_token.line,
            second.key_token.column,
            "根 options 下存在多个 mods 块，拒绝有歧义的修改。",
            byte_offset=second.start_byte,
        )
    normalized, duplicates = normalize_mod_tokens(tokens)

    if mods_blocks:
        old_start, old_end = _expanded_block_span(data, mods_blocks[0])
        replacement = format_mods_block(normalized, newline=newline) if normalized else b""
        updated = data[:old_start] + replacement + data[old_end:]
        return ModsReplacementResult(
            data=updated,
            old_start_byte=old_start,
            old_end_byte=old_end,
            new_start_byte=old_start,
            new_end_byte=old_start + len(replacement),
            normalized_tokens=normalized,
            duplicate_tokens=duplicates,
        )

    if not normalized:
        return ModsReplacementResult(
            data=data,
            old_start_byte=document.root.close_token.start_byte,
            old_end_byte=document.root.close_token.start_byte,
            new_start_byte=document.root.close_token.start_byte,
            new_end_byte=document.root.close_token.start_byte,
            normalized_tokens=(),
            duplicate_tokens=(),
        )

    insertion = format_mods_block(normalized, newline=newline)
    insertion_byte = document.root.close_token.start_byte
    updated = data[:insertion_byte] + insertion + data[insertion_byte:]
    return ModsReplacementResult(
        data=updated,
        old_start_byte=insertion_byte,
        old_end_byte=insertion_byte,
        new_start_byte=insertion_byte,
        new_end_byte=insertion_byte + len(insertion),
        normalized_tokens=normalized,
        duplicate_tokens=duplicates,
    )


def parse_settings_game_version(data: bytes) -> str | None:
    """从 `settings.set` 提取 `lastGameVersion`。"""
    document = parse_gem_bytes(data)
    return extract_first_value(document, "settings", "lastGameVersion")
