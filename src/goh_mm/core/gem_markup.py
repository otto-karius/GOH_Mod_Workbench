"""GEM 富文本颜色标记的安全 HTML 转换。"""

from __future__ import annotations

import html
import re

_COLOR_OPEN = re.compile(r"<c\(([0-9A-Fa-f]{6})\)>")
_COLOR_CLOSE = re.compile(r"</c>")
_VALID_COLOR_MARKUP = re.compile(r"</?c(?:\([0-9A-Fa-f]{6}\))?>")


def gem_markup_to_html(value: str) -> str:
    """仅放行合法 GEM 颜色标记，其余内容全部 HTML 转义。"""
    output: list[str] = []
    position = 0
    open_depth = 0
    while position < len(value):
        open_match = _COLOR_OPEN.match(value, position)
        if open_match:
            color = open_match.group(1).upper()
            output.append(f'<span style="color:#{color}">')
            open_depth += 1
            position = open_match.end()
            continue
        close_match = _COLOR_CLOSE.match(value, position)
        if close_match and open_depth:
            output.append("</span>")
            open_depth -= 1
            position = close_match.end()
            continue
        next_open = value.find("<", position)
        next_close = value.find("</c>", position)
        candidates = [index for index in (next_open, next_close) if index >= 0]
        end = min(candidates) if candidates else len(value)
        if end == position:
            end += 1
        output.append(html.escape(value[position:end], quote=True))
        position = end
    output.extend("</span>" for _ in range(open_depth))
    return "".join(output)


def strip_gem_markup(value: str) -> str:
    """移除合法 GEM 颜色标记并返回纯文本。"""
    return _VALID_COLOR_MARKUP.sub("", value)


def normalize_gem_color_markup(value: str) -> str:
    """把合法颜色标记的 RGB 十六进制字符统一为大写。"""
    return _COLOR_OPEN.sub(lambda match: f"<c({match.group(1).upper()})>", value)
