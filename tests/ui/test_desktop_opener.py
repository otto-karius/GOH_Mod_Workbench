"""DesktopOpener 外部目录与 Steam 创意工坊打开防回归测试。"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QThread, QUrl

from goh_mm.application.state import (
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ModRecord,
    ModRef,
    ModSource,
    ProcessStatus,
    VersionCompat,
    WorkshopMeta,
)
from goh_mm.i18n.translator import Translator
from goh_mm.ui.context import UiContext
from goh_mm.ui.desktop_opener import DesktopOpener, resolve_workshop_id


def _make_record(
    mod_id: str,
    *,
    source: ModSource = ModSource.LOCAL,
    file_id: str | None = None,
    workshop_meta: WorkshopMeta | None = None,
    folder_path: Path = Path("C:/fixture/mod"),
) -> ModRecord:
    return ModRecord(
        ref=ModRef(source, mod_id),
        folder_path=folder_path,
        display_name=mod_id,
        raw_name=mod_id,
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
        workshop_meta=workshop_meta,
        file_id=file_id,
    )


def test_resolve_workshop_id_covers_workshop_and_local_file_id() -> None:
    """工坊条目、含纯数字 fileId 本地 Mod 均可识别；无纯数字返回 None。"""
    workshop = _make_record("3843004374", source=ModSource.WORKSHOP)
    local_with_file_id = _make_record("local_repack", file_id=" 2911122333 ")
    local_with_meta = _make_record(
        "local_meta",
        workshop_meta=WorkshopMeta(workshop_id="1234567890"),
    )
    local_plain = _make_record("custom_mod", file_id="not-numeric")

    assert resolve_workshop_id(None) is None
    assert resolve_workshop_id(workshop) == "3843004374"
    assert resolve_workshop_id(local_with_file_id) == "2911122333"
    assert resolve_workshop_id(local_with_meta) == "1234567890"
    assert resolve_workshop_id(local_plain) is None


def test_open_local_directory_uses_native_chinese_path_not_uri(
    qtbot,
    tmp_path: Path,
) -> None:
    """中文路径目录在 Windows 原生路径下走 startfile，不转换为 URI 编码格式。"""
    del qtbot
    target_dir = tmp_path / "中文 Mod 目录 (测试)"
    target_dir.mkdir(parents=True)
    started: list[str] = []
    opener = DesktopOpener(
        startfile_fn=started.append,
        qt_open_fn=lambda _url: False,
        is_windows=True,
    )

    result = opener.open_local_directory(target_dir)

    assert result.ok is True
    assert Path(result.target) == target_dir.resolve()
    assert started == [str(target_dir.resolve())]
    assert not started[0].startswith("file:")


def test_open_workshop_page_prefers_steam_and_falls_back_to_browser(qtbot) -> None:
    """默认优先 steam:// 协议；当协议启动失败时自动回退系统浏览器并标记 used_fallback。"""
    del qtbot
    calls: list[str] = []

    def flaky_startfile(target: str) -> None:
        calls.append(target)
        if target.startswith("steam://"):
            raise OSError("未注册 steam:// 协议")

    opener = DesktopOpener(
        startfile_fn=flaky_startfile,
        qt_open_fn=lambda _url: False,
        is_windows=True,
    )

    fallback = opener.open_workshop_page("3843004374", prefer_steam=True)
    assert fallback.ok is True
    assert fallback.used_fallback is True
    assert fallback.target == "https://steamcommunity.com/sharedfiles/filedetails/?id=3843004374"
    assert calls == [
        "steam://url/CommunityFilePage/3843004374",
        "https://steamcommunity.com/sharedfiles/filedetails/?id=3843004374",
    ]

    calls.clear()
    direct_browser = opener.open_workshop_page("3843004374", prefer_steam=False)
    assert direct_browser.ok is True
    assert direct_browser.used_fallback is False
    assert calls == ["https://steamcommunity.com/sharedfiles/filedetails/?id=3843004374"]


def test_missing_directory_and_context_opener_emit_error_and_log(
    qtbot,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """不存在目录和失败回退均通过 UiContext.error 反馈用户并记录日志。"""
    del qtbot
    caplog.set_level(logging.WARNING, logger="goh_mm.ui.desktop_opener")
    state = WorkbenchState(
        revision=1,
        config=AppConfig.default(),
        catalogue=CatalogueState.empty(),
        active=ActiveState.empty(),
        index=IndexState.empty(),
        conflicts=ConflictState.empty(),
        presets=(),
        issues=(),
        process_status=ProcessStatus(running=False),
        refreshed_at=1,
    )
    facade = SimpleNamespace(
        state=state,
        app_paths=SimpleNamespace(thumbs_cache_dir=tmp_path / "thumbs"),
    )
    context = UiContext(facade, Translator(language="zh_CN"))  # type: ignore[arg-type]
    errors: list[str] = []
    context.error.connect(errors.append)
    try:
        missing = tmp_path / "nonexistent_mod_dir"
        result = context.open_directory(missing)
        assert result.ok is False
        assert errors
        assert any("打开本地文件夹失败" in rec.message for rec in caplog.records)
    finally:
        context.shutdown()
        context.tasks.wait_for_done(3000)


def test_desktop_opener_rejects_background_thread_calls(qtbot, tmp_path: Path) -> None:
    """在后台工作线程直接调用外部打开必须立刻抛出 RuntimeError（防止 OLE STA 错误）。"""
    del qtbot
    target = tmp_path / "ok_dir"
    target.mkdir()
    opener = DesktopOpener(
        startfile_fn=lambda _target: None,
        qt_open_fn=lambda _url: True,
        is_windows=True,
    )
    captured_errors: list[BaseException] = []

    class _Worker(QThread):
        def run(self) -> None:
            try:
                opener.open_local_directory(target)
            except BaseException as exc:
                captured_errors.append(exc)

    thread = _Worker()
    thread.start()
    assert thread.wait(3000)
    assert len(captured_errors) == 1
    assert isinstance(captured_errors[0], RuntimeError)
    assert "GUI 主线程" in str(captured_errors[0])

    # open_workshop_page 同样禁止在后台线程执行
    captured_errors.clear()
    url_calls: list[QUrl] = []

    class _WorkshopWorker(QThread):
        def run(self) -> None:
            try:
                opener.open_workshop_page("3843004374")
            except BaseException as exc:
                captured_errors.append(exc)

    workshop_thread = _WorkshopWorker()
    workshop_thread.start()
    assert workshop_thread.wait(3000)
    assert not url_calls
    assert isinstance(captured_errors[0], RuntimeError)
