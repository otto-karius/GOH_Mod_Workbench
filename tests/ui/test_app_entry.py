"""GUI 入口分支、启动错误与图标资源测试。"""

from __future__ import annotations

import base64
import hashlib
import struct
import sys
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImageReader

from goh_mm.app import _application_icon, _configure_standard_streams, main
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import AppConfig


class _FakeApp(QObject):
    aboutToQuit = Signal()

    def __init__(self, result: int = 0) -> None:
        super().__init__()
        self.result = result
        self.names: list[str] = []
        self.icons: list[object] = []

    def setApplicationName(self, value: str) -> None:
        self.names.append(value)

    def setApplicationDisplayName(self, value: str) -> None:
        self.names.append(value)

    def setOrganizationName(self, value: str) -> None:
        self.names.append(value)

    def setWindowIcon(self, icon: object) -> None:
        self.icons.append(icon)

    def exec(self) -> int:
        return self.result


class _Translator:
    def __init__(self, language: str = "zh_CN") -> None:
        self.language = language

    def text(self, key: str, **values: object) -> str:
        if key == "ui.d.app.data_root_error":
            return (
                f"数据目录不可写：{values.get('path')}；"
                "请使用 portable.flag 便携模式或选择可写环境。"
            )
        if key == "ui.d.app.config_error":
            return f"配置错误：{values.get('detail')}"
        return key


class _Context(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.themes: list[str] = []
        self.shutdown_calls = 0

    def set_theme(self, theme: str) -> None:
        self.themes.append(theme)

    def shutdown(self) -> None:
        self.shutdown_calls += 1


class _Window:
    def __init__(self, context: _Context) -> None:
        self.context = context
        self.shown = 0

    def show(self) -> None:
        self.shown += 1


class _ReconfigurableStream:
    def __init__(self) -> None:
        self.options: dict[str, object] = {}

    def reconfigure(self, **options: object) -> None:
        self.options = options


def _paths(tmp_path: Path, *, writable: bool = True) -> AppPaths:
    data = tmp_path / "appdata"
    paths = AppPaths(
        data_dir=data,
        config_file=data / "config.json",
        vfs_index_file=data / "vfs_index.sqlite3",
        snapshots_dir=data / "snapshots",
        thumbs_cache_dir=data / "thumbs_cache",
        logs_dir=data / "logs",
        portable=False,
    )
    if not writable:
        data.parent.mkdir(parents=True, exist_ok=True)
        data.write_bytes(b"not a directory")
    return paths


def test_cli_branch_never_creates_qapplication() -> None:
    calls: list[tuple[str, ...]] = []

    def app_factory(_args):
        raise AssertionError("CLI 分支不得创建 QApplication")

    exit_code = main(
        ["goh-mod-workbench", "--cli", "status", "--json"],
        app_factory=app_factory,
        cli_runner=lambda args: calls.append(tuple(args)) or 7,
    )

    assert exit_code == 7
    assert calls == [("status", "--json")]


def test_entry_forces_utf8_standard_streams_without_environment_overrides(
    monkeypatch,
) -> None:
    """冻结入口直接配置 stdout/stderr，不依赖 PYTHONUTF8。"""
    stdout = _ReconfigurableStream()
    stderr = _ReconfigurableStream()
    monkeypatch.setattr(sys, "platform", "fixture")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    _configure_standard_streams()

    for stream in (stdout, stderr):
        assert stream.options["encoding"] == "utf-8"
        assert stream.options["errors"] == "backslashreplace"
        assert stream.options["write_through"] is True


def test_unwritable_data_root_shows_explicit_portable_guidance(
    tmp_path: Path,
) -> None:
    errors: list[str] = []
    facade_called = False

    def facade_factory(_paths):
        nonlocal facade_called
        facade_called = True
        raise AssertionError("不可写数据根不得继续创建 Facade")

    result = main(
        ["goh-mod-workbench"],
        app_factory=lambda _args: _FakeApp(),
        paths_factory=lambda: _paths(tmp_path, writable=False),
        translator_factory=lambda language="zh_CN": _Translator(language),
        error_handler=lambda message: errors.append(message) or 1,
        facade_factory=facade_factory,
    )

    assert result == 1
    assert facade_called is False
    assert errors
    assert "portable.flag" in errors[0]
    assert "可写" in errors[0]


def test_gui_bootstrap_initializes_facade_context_theme_window_and_shutdown(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    app = _FakeApp(result=23)
    created: dict[str, object] = {}

    def facade_factory(arguments: AppPaths):
        created["paths"] = arguments
        return object()

    def context_factory(facade, translator, parent):
        context = _Context()
        created.update(
            facade=facade,
            translator=translator,
            parent=parent,
            context=context,
        )
        return context

    def window_factory(context):
        window = _Window(context)
        created["window"] = window
        return window

    result = main(
        ["goh-mod-workbench"],
        app_factory=lambda _args: app,
        paths_factory=lambda: paths,
        facade_factory=facade_factory,
        context_factory=context_factory,
        window_factory=window_factory,
        translator_factory=lambda language="zh_CN": _Translator(language),
    )

    context = created["context"]
    window = created["window"]
    assert result == 23
    assert created["paths"] == paths
    assert context.themes == [AppConfig.default().ui.theme]
    assert window.shown == 1
    app.aboutToQuit.emit()
    assert context.shutdown_calls == 1


def test_application_icons_exist_and_ico_contains_expected_sizes() -> None:
    project_root = Path(__file__).resolve().parents[2]
    svg = project_root / "assets" / "icons" / "app.svg"
    ico = project_root / "assets" / "icons" / "app.ico"
    png = project_root / "assets" / "icons" / "app.png"
    source = project_root / "assets" / "branding" / "otto_karius_1957.jpg"
    assert svg.is_file()
    assert ico.is_file()
    assert png.is_file()
    assert source.is_file()
    assert source.stat().st_size == 1_435_098
    assert hashlib.sha256(source.read_bytes()).hexdigest() == (
        "99900cec64266cd7c47906fe04c7212c03036642add8c177fa95d708f21b10eb"
    )
    source_reader = QImageReader(str(source))
    assert (source_reader.size().width(), source_reader.size().height()) == (1454, 1437)
    png_reader = QImageReader(str(png))
    assert (png_reader.size().width(), png_reader.size().height()) == (512, 512)
    png_image = png_reader.read()
    assert not png_image.isNull()
    assert png_image.pixelColor(0, 0).alpha() == 0
    assert png_image.pixelColor(511, 0).alpha() == 0
    assert png_image.pixelColor(0, 511).alpha() == 0
    assert png_image.pixelColor(511, 511).alpha() == 0

    svg_text = svg.read_text(encoding="utf-8")
    assert "<title>GOH Mod Workbench by Otto Karius</title>" in svg_text
    assert '<image width="512" height="512"' in svg_text
    marker = "data:image/png;base64,"
    assert marker in svg_text
    encoded = svg_text.split(marker, 1)[1].split('"', 1)[0]
    assert base64.b64decode(encoded) == png.read_bytes()
    svg_reader = QImageReader(str(svg))
    assert (svg_reader.size().width(), svg_reader.size().height()) == (512, 512)
    assert not svg_reader.read().isNull()
    assert not _application_icon().isNull()

    data = ico.read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind, count) == (0, 1, 7)
    sizes = tuple(
        (data[6 + 16 * index] or 256, data[7 + 16 * index] or 256) for index in range(count)
    )
    assert sizes == (
        (16, 16),
        (24, 24),
        (32, 32),
        (48, 48),
        (64, 64),
        (128, 128),
        (256, 256),
    )
    for index in range(count):
        entry = 6 + 16 * index
        payload_size = struct.unpack_from("<I", data, entry + 8)[0]
        payload_offset = struct.unpack_from("<I", data, entry + 12)[0]
        payload = data[payload_offset : payload_offset + payload_size]
        assert payload.startswith(b"\x89PNG\r\n\x1a\n")
