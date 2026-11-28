"""源码与 PyInstaller 冻结环境共用的只读资源路径。"""

from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    """判断当前是否运行在 PyInstaller 冻结环境中。"""
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """返回包含 assets 等只读资源的稳定根目录。"""
    if is_frozen():
        bundle_root = getattr(sys, "_MEIPASS", None)
        if bundle_root:
            return Path(bundle_root).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def resource_path(*parts: str) -> Path:
    """拼接只读资源路径，不创建或修改任何文件。"""
    return resource_root().joinpath(*parts)


def assets_dir() -> Path:
    """返回应用图标等随包资源目录。"""
    return resource_path("assets")


def executable_dir() -> Path:
    """返回源码运行根或冻结 EXE 所在目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return resource_root()
