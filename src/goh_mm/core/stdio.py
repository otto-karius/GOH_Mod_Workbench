"""无 GUI 依赖的标准输入输出流 UTF-8 初始化工具。"""

from __future__ import annotations

import contextlib
import sys
from typing import Any, cast


def configure_standard_streams() -> None:
    """在冻结入口统一 UTF-8 输出，并兼容已有 Windows 控制台。"""
    if sys.platform == "win32":
        with contextlib.suppress(AttributeError, OSError):
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        with contextlib.suppress(AttributeError, OSError, ValueError):
            cast(Any, stream).reconfigure(
                encoding="utf-8",
                errors="backslashreplace",
                write_through=True,
            )
