"""UI 测试的外部 URL 防线；禁止测试改变用户桌面或启动真实游戏。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtCore import QThread, QUrl
from PySide6.QtGui import QDesktopServices, QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

import goh_mm.core.external_process as external_process
import goh_mm.ui.desktop_opener as desktop_opener


@pytest.fixture(scope="session", autouse=True)
def installed_system_fonts_for_offscreen(qapp) -> None:
    """离屏插件不继承 Windows 原生字库；加载已安装字体以真实测量中英文布局。"""
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for name in ("msyh.ttc", "msyhbd.ttc", "msyhl.ttc", "segoeui.ttf", "consola.ttf"):
        path = fonts / name
        if path.is_file():
            QFontDatabase.addApplicationFont(str(path))
    qapp.setFont(QFont("Microsoft YaHei UI", 10))


@pytest.fixture(autouse=True)
def captured_external_urls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """用户点击对应的链接或打开目录只记录请求，强制在 GUI 主线程执行且绝不启动真实程序。"""
    captured: list[str] = []

    def _assert_gui_thread(action: str) -> None:
        app = QApplication.instance()
        if app is not None and QThread.currentThread() is not app.thread():
            raise AssertionError(f"{action} 必须在 GUI 主线程执行，禁止在工作线程调用。")

    def capture_url(url: QUrl) -> bool:
        _assert_gui_thread("QDesktopServices.openUrl")
        text = url.toString()
        if text.casefold().startswith(("steam://rungameid/", "steam://run/")):
            raise AssertionError("UI 自动化测试禁止通过游戏协议启动真实游戏。")
        captured.append(text)
        return True

    def capture_startfile(target: str) -> None:
        _assert_gui_thread("startfile_external")
        if target.casefold().startswith(("steam://rungameid/", "steam://run/")):
            raise AssertionError("UI 自动化测试禁止通过游戏协议启动真实游戏。")
        captured.append(target)

    monkeypatch.setattr(QDesktopServices, "openUrl", capture_url)
    monkeypatch.setattr(desktop_opener, "startfile_external", capture_startfile)
    monkeypatch.setattr(external_process, "startfile_external", capture_startfile)
    return captured
