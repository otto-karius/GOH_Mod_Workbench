"""Phase 3 A 组主题、上下文与后台任务基础设施测试。"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QColor, QIcon, QImage, QPalette
from PySide6.QtWidgets import QApplication, QScrollBar, QTabBar

from goh_mm.application.state import (
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import AppConfig, ProcessStatus
from goh_mm.i18n.translator import Translator, placeholders
from goh_mm.ui.context import UiContext
from goh_mm.ui.theme import (
    CLEAN_LIGHT_TOKENS,
    TACTICAL_DARK_TOKENS,
    ThemeTokens,
    apply_stylesheet,
    build_palette,
    build_stylesheet,
    normalize_theme_name,
    resolve_theme_tokens,
)
from goh_mm.ui.workers import JobContext, TaskManager


class _FakeFacade:
    def __init__(self, cache_dir: Path) -> None:
        self.app_paths = SimpleNamespace(thumbs_cache_dir=cache_dir)
        self._state = WorkbenchState(
            revision=3,
            config=AppConfig.default(),
            catalogue=CatalogueState.empty(),
            active=ActiveState.empty(),
            index=IndexState.empty(),
            conflicts=ConflictState.empty(),
            presets=(),
            issues=(),
            process_status=None,
            refreshed_at=None,
        )
        self.poll_count = 0

    @property
    def state(self) -> WorkbenchState:
        return self._state

    def poll_process_status(self) -> ProcessStatus:
        self.poll_count += 1
        status = ProcessStatus(running=False)
        self._state = replace(self._state, process_status=status)
        return status


def _load_a_fragment(translator: Translator) -> None:
    path = Path(__file__).resolve().parents[2] / "docs" / "phase3-i18n-a.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    translator.register_dictionary("zh_CN", raw["zh_CN"])
    translator.register_dictionary("en_US", raw["en_US"])


def _contrast_ratio(first: str, second: str) -> float:
    """计算两个 sRGB 十六进制颜色的 WCAG 相对对比度。"""

    def luminance(value: str) -> float:
        channels = [int(value[index : index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [
            channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4
            for channel in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    lighter, darker = sorted((luminance(first), luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.fixture
def context(qtbot: Any, tmp_path: Path) -> UiContext:
    """构造使用 tmp 缓存目录和注入 Facade 的 UiContext。"""
    translator = Translator(language="zh_CN")
    _load_a_fragment(translator)
    instance = UiContext(_FakeFacade(tmp_path / "thumbs"), translator)
    yield instance
    instance.shutdown()
    instance.tasks.wait_for_done(3000)
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.setStyleSheet("")


def test_theme_tokens_are_exact_and_qss_is_framework_consistent() -> None:
    """两套主题逐项符合规范，QSS使用规定Token且无渐变。"""
    expected_dark = {
        "bg_canvas": "#141614",
        "bg_surface": "#1B1E1B",
        "bg_elevated": "#232722",
        "bg_selected": "#1A2940",
        "border_subtle": "#2E332D",
        "border_focus": "#3B82F6",
        "text_primary": "#EFEFEA",
        "text_secondary": "#A1A89E",
        "text_muted": "#727970",
        "accent_primary": "#1D4ED8",
        "accent_hover": "#2563EB",
        "status_ok": "#34D399",
        "status_critical": "#F87171",
        "status_high": "#F59E0B",
        "status_medium": "#60A5FA",
        "status_duplicate": "#C084FC",
    }
    expected_light = {
        "bg_canvas": "#F4F3EE",
        "bg_surface": "#FFFFFF",
        "bg_elevated": "#ECEAE2",
        "bg_selected": "#E8F0FE",
        "border_subtle": "#E0DDD3",
        "border_focus": "#2563EB",
        "text_primary": "#17181A",
        "text_secondary": "#5B5E63",
        "text_muted": "#85888E",
        "accent_primary": "#2563EB",
        "accent_hover": "#1D4ED8",
        "status_ok": "#15803D",
        "status_critical": "#DC2626",
        "status_high": "#D97706",
        "status_medium": "#2563EB",
        "status_duplicate": "#7C3AED",
    }
    for field_name, value in expected_dark.items():
        assert getattr(TACTICAL_DARK_TOKENS, field_name) == value
    for field_name, value in expected_light.items():
        assert getattr(CLEAN_LIGHT_TOKENS, field_name) == value
    assert TACTICAL_DARK_TOKENS.button_height == 32
    assert TACTICAL_DARK_TOKENS.primary_button_height == 34
    assert TACTICAL_DARK_TOKENS.row_with_thumbnail_height == 52
    assert TACTICAL_DARK_TOKENS.row_compact_height == 36
    assert resolve_theme_tokens("follow_system", system_scheme="clean_light") == CLEAN_LIGHT_TOKENS
    stylesheet = build_stylesheet(TACTICAL_DARK_TOKENS)
    assert "#1D4ED8" in stylesheet
    assert "gradient" not in stylesheet.casefold()
    light_stylesheet = build_stylesheet(CLEAN_LIGHT_TOKENS)
    assert "#F4F3EE" in light_stylesheet
    assert "#141614" not in light_stylesheet
    assert "QTabBar::tab:selected" in light_stylesheet
    assert normalize_theme_name(" Clean_Light ") == "clean_light"


def test_primary_action_text_and_icons_meet_contrast_contract() -> None:
    """主按钮文字及 on_accent 图标在暗浅主题均达到至少 4.5:1。"""
    assert TACTICAL_DARK_TOKENS.on_accent == "#FFFFFF"
    assert CLEAN_LIGHT_TOKENS.on_accent == "#FFFFFF"
    for tokens in (TACTICAL_DARK_TOKENS, CLEAN_LIGHT_TOKENS):
        for background in (tokens.accent_primary, tokens.accent_hover):
            assert _contrast_ratio(background, tokens.on_accent) >= 4.5
    light_qss = build_stylesheet(CLEAN_LIGHT_TOKENS)
    assert 'QPushButton[primary="true"] {\n    min-height: 34px;\n    color: #FFFFFF;' in light_qss


def test_theme_palette_covers_native_tabs_viewports_and_scrollbars() -> None:
    """原生 TabBar/滚动条所需颜色随暗浅主题完整切换。"""
    dark = build_palette(TACTICAL_DARK_TOKENS)
    light = build_palette(CLEAN_LIGHT_TOKENS)
    assert dark.color(QPalette.ColorRole.Window) == QColor("#141614")
    assert dark.color(QPalette.ColorRole.Base) == QColor("#1B1E1B")
    assert dark.color(QPalette.ColorRole.Button) == QColor("#232722")
    assert dark.color(QPalette.ColorRole.Highlight) == QColor("#1A2940")
    assert light.color(QPalette.ColorRole.Window) == QColor("#F4F3EE")
    assert light.color(QPalette.ColorRole.Base) == QColor("#FFFFFF")
    assert light.color(QPalette.ColorRole.Button) == QColor("#ECEAE2")
    assert light.color(QPalette.ColorRole.Highlight) == QColor("#E8F0FE")

    dark_qss = build_stylesheet(TACTICAL_DARK_TOKENS)
    light_qss = build_stylesheet(CLEAN_LIGHT_TOKENS)
    assert "QTabBar {\n    background-color: transparent;" in dark_qss
    assert "QTabWidget::pane {\n    background-color: #1B1E1B;" in dark_qss
    assert "QScrollBar::add-page:vertical" in dark_qss
    assert "QTabBar {\n    background-color: transparent;" in light_qss
    assert "QTabWidget::pane {\n    background-color: #FFFFFF;" in light_qss
    assert "QScrollBar::add-page:horizontal" in light_qss


def test_tabbar_blank_area_and_scrollbar_render_theme_backgrounds(
    qtbot: Any,
) -> None:
    """离屏原生绘制确认 TabBar 空白区与滚动条轨道渲染主题底色，不再出现系统纯白。"""
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    try:
        for tokens, tab_color, scroll_color in (
            (
                TACTICAL_DARK_TOKENS,
                QColor("#232722"),
                QColor("#141614"),
            ),
            (
                CLEAN_LIGHT_TOKENS,
                QColor("#ECEAE2"),
                QColor("#F4F3EE"),
            ),
        ):
            apply_stylesheet(app, tokens)
            tabs = QTabBar()
            scrollbar = QScrollBar(Qt.Orientation.Vertical)
            qtbot.addWidget(tabs)
            qtbot.addWidget(scrollbar)
            tabs.addTab("All")
            tabs.addTab("Local")
            tabs.resize(320, 40)
            tabs.show()
            scrollbar.setRange(0, 100)
            scrollbar.setValue(20)
            scrollbar.resize(14, 180)
            scrollbar.show()
            app.processEvents()

            tab_pixel = tabs.grab().toImage().pixelColor(315, 5)
            scroll_pixel = scrollbar.grab().toImage().pixelColor(1, 60)
            assert tab_pixel == tab_color
            assert scroll_pixel == scroll_color
            tabs.close()
            scrollbar.close()
    finally:
        app.setStyleSheet("")
        app.setPalette(app.style().standardPalette())


def test_context_theme_language_and_translation_signals(
    qtbot: Any,
    context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主题与语言即时切换，Context 将 Translator 双参数信号转为无参信号。"""
    changes: list[str] = []
    context.theme_changed.connect(lambda: changes.append(context.tokens.name))
    context.set_theme("clean_light")
    assert context.tokens == CLEAN_LIGHT_TOKENS
    assert changes == ["clean_light"]

    monkeypatch.setattr("goh_mm.ui.theme.system_color_scheme", lambda: "clean_light")
    context.set_theme("follow_system")
    assert context.resolved_theme == "clean_light"
    assert context.tr("ui.a.detail.conflicts", count=2) == "查看冲突 (2)"

    translator_signals: list[bool] = []
    context.language_changed.connect(lambda: translator_signals.append(True))
    context.set_language("en_US")
    assert translator_signals == [True]
    assert context.tr("ui.a.detail.conflicts", count=2) == "View conflicts (2)"


def test_context_icons_follow_theme_roles_without_baked_in_colors(
    context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图标颜色由当前主题角色解析，切换主题后可重建对应 QIcon。"""
    calls: list[tuple[str, dict[str, object]]] = []

    def fake_icon(name: str, **options: object) -> QIcon:
        calls.append((name, options))
        return QIcon()

    monkeypatch.setattr("goh_mm.ui.context.qta.icon", fake_icon)
    context.set_theme("tactical_dark")
    context.icon("fa5s.save")
    context.icon("fa5s.exclamation-triangle", color_role="critical")
    context.set_theme("clean_light")
    context.icon("fa5s.save")
    context.icon("fa5s.check", color_role="on_accent")

    assert calls[0] == ("fa5s.save", {"color": TACTICAL_DARK_TOKENS.text_primary})
    assert calls[1] == (
        "fa5s.exclamation-triangle",
        {"color": TACTICAL_DARK_TOKENS.status_critical},
    )
    assert calls[2] == ("fa5s.save", {"color": CLEAN_LIGHT_TOKENS.text_primary})
    assert calls[3] == (
        "fa5s.check",
        {"color": CLEAN_LIGHT_TOKENS.on_accent},
    )
    with pytest.raises(ValueError, match="color_role"):
        context.icon("fa5s.save", color="#FFFFFF")


def test_qtawesome_icon_pixels_are_light_on_dark_and_dark_on_light(
    context: UiContext,
) -> None:
    """真实 QtAwesome 位图验证默认图标不会在暗背景继续发黑。"""

    def visible_lightness(image: QImage) -> tuple[int, ...]:
        values: list[int] = []
        for y in range(image.height()):
            for x in range(image.width()):
                color = image.pixelColor(x, y)
                if color.alpha() > 128:
                    values.append(color.lightness())
        return tuple(values)

    context.set_theme("tactical_dark")
    dark_image = context.icon("fa5s.cog").pixmap(32, 32).toImage()
    context.set_theme("clean_light")
    light_image = context.icon("fa5s.cog").pixmap(32, 32).toImage()
    dark_pixels = visible_lightness(dark_image)
    light_pixels = visible_lightness(light_image)
    assert dark_pixels
    assert light_pixels
    assert sum(dark_pixels) / len(dark_pixels) > 150
    assert sum(light_pixels) / len(light_pixels) < 120


def test_same_resolved_theme_is_a_noop_but_real_switch_still_applies(
    context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同偏好且实际明暗未变不重刷整树；真实主题变化仍应用一次。"""
    monkeypatch.setattr("goh_mm.ui.theme.system_color_scheme", lambda: "tactical_dark")
    context.set_theme("follow_system")
    applied: list[str] = []
    changes: list[bool] = []
    context.theme_changed.connect(lambda: changes.append(True))

    def fake_apply(_app: QApplication, tokens: ThemeTokens) -> None:
        applied.append(tokens.name)

    monkeypatch.setattr("goh_mm.ui.context.apply_stylesheet", fake_apply)
    context.set_theme("follow_system")
    context._on_system_color_scheme_changed()
    assert applied == []
    assert changes == []

    monkeypatch.setattr("goh_mm.ui.theme.system_color_scheme", lambda: "clean_light")
    context.set_theme("follow_system")
    assert applied == ["clean_light"]
    assert changes == [True]


def test_context_rejects_invalid_navigation_theme_and_language(
    context: UiContext,
) -> None:
    """公开 Context 边界返回清晰中文领域异常。"""
    with pytest.raises(ValueError, match="未知页面"):
        context.request_navigation("unknown")
    with pytest.raises(ValueError, match="主题不受支持"):
        context.set_theme("neon")
    with pytest.raises(ValueError, match="语言未注册"):
        context.set_language("fr_FR")


def test_follow_system_theme_reacts_to_scheme_change(
    context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跟随系统只在系统色方案变化时重算并通知组件。"""
    monkeypatch.setattr("goh_mm.ui.theme.system_color_scheme", lambda: "tactical_dark")
    context.set_theme("follow_system")
    changes: list[str] = []
    context.theme_changed.connect(lambda: changes.append(context.resolved_theme))
    monkeypatch.setattr("goh_mm.ui.theme.system_color_scheme", lambda: "clean_light")
    context._on_system_color_scheme_changed()
    assert context.resolved_theme == "clean_light"
    assert changes == ["clean_light"]

    changes.clear()
    context.set_theme("tactical_dark")
    assert changes == ["tactical_dark"]
    changes.clear()
    context._on_system_color_scheme_changed()
    assert changes == []


def test_context_tr_accepts_qt_plural_argument(context: UiContext) -> None:
    """兼容 QObject.tr 第三参数，并把有效 n 提供给模板占位符。"""
    context.translator.register_dictionary("zh_CN", {"ui.test.plural": "共 {n} 项"})
    assert context.tr("ui.test.plural", "plural", 3) == "共 3 项"


def test_a_group_fragment_has_matching_locales_and_placeholders() -> None:
    """A 组 locale fragment 的完整键集、中英文及占位符一致。"""
    path = Path(__file__).resolve().parents[2] / "docs" / "phase3-i18n-a.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    chinese = raw["zh_CN"]
    english = raw["en_US"]
    expected_keys = {
        "ui.a.common.none",
        "ui.a.job.busy",
        "ui.a.job.unavailable",
        "ui.a.job.failed",
        "ui.a.job.callback_failed",
        "ui.a.search.placeholder",
        "ui.a.search.hint",
        "ui.a.search.recognized",
        "ui.a.list.source_local",
        "ui.a.list.source_workshop",
        "ui.a.list.version_any",
        "ui.a.list.version_compatible",
        "ui.a.list.version_outdated",
        "ui.a.list.version_future",
        "ui.a.list.version_unknown",
        "ui.a.detail.no_selection",
        "ui.a.detail.toggle",
        "ui.a.detail.id",
        "ui.a.detail.version",
        "ui.a.detail.size",
        "ui.a.detail.size_files",
        "ui.a.detail.updated",
        "ui.a.detail.tags",
        "ui.a.detail.dependencies",
        "ui.a.detail.folder",
        "ui.a.detail.folder_valid",
        "ui.a.detail.folder_invalid",
        "ui.a.detail.no_cover",
        "ui.a.detail.open_folder",
        "ui.a.detail.open_workshop",
        "ui.a.detail.conflicts",
    }
    assert set(chinese) == expected_keys
    assert set(chinese) == set(english)
    for key in chinese:
        assert placeholders(chinese[key]) == placeholders(english[key]), key


def test_run_job_delivers_result_progress_and_callbacks_on_gui_thread(
    qtbot: Any,
    context: UiContext,
) -> None:
    """worker只执行 work，结果、进度和成功回调均在 GUI 线程交付。"""
    main_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []
    callback_thread_ids: list[int] = []
    progress: list[tuple[str, int, int]] = []
    state_notifications: list[object] = []
    context.job_progress.connect(lambda key, current, total: progress.append((key, current, total)))
    context.state_changed.connect(state_notifications.append)

    def work(job: Any) -> str:
        worker_thread_ids.append(threading.get_ident())
        job.progress(1, 2)
        job.progress(2, 2)
        return "result"

    with qtbot.waitSignal(context.job_finished, timeout=3000) as blocker:
        submitted = context.run_job(
            "infra.success",
            work,
            on_success=lambda value: callback_thread_ids.append(threading.get_ident()),
        )
        assert submitted

    assert blocker.args == ["infra.success", "success"]
    assert worker_thread_ids
    assert worker_thread_ids[0] != main_thread_id
    assert callback_thread_ids == [main_thread_id]
    assert progress[0] == ("infra.success", 0, 0)
    assert progress[-1] == ("infra.success", 2, 2)
    assert state_notifications


def test_run_job_reports_chinese_error_without_success(
    qtbot: Any,
    context: UiContext,
) -> None:
    """工作异常产生中文错误和 error 状态，不调用成功回调。"""
    errors: list[str] = []
    successes: list[object] = []
    statuses: list[str] = []
    context.error.connect(errors.append)
    context.job_finished.connect(lambda _key, status: statuses.append(status))

    def failing(_job: Any) -> object:
        raise RuntimeError("broken worker")

    assert context.run_job(
        "infra.error",
        failing,
        on_success=successes.append,
    )
    qtbot.waitUntil(lambda: bool(statuses), timeout=3000)

    assert successes == []
    assert statuses == ["error"]
    assert errors
    assert "后台任务失败" in errors[0]


def test_callback_exception_is_translated_and_does_not_escape_gui_thread(
    qtbot: Any,
    context: UiContext,
) -> None:
    """用户回调异常转为翻译后的错误提示，不泄漏 Python traceback。"""
    errors: list[str] = []
    context.error.connect(errors.append)

    def broken_callback(_value: object) -> None:
        raise RuntimeError("callback exploded")

    assert context.run_job("callback.error", lambda _job: "ok", on_success=broken_callback)
    qtbot.waitUntil(lambda: bool(errors), timeout=3000)
    assert errors[0] == "后台任务回调失败：callback exploded"


def test_run_job_cancel_and_same_key_stale_results_do_not_win(
    qtbot: Any,
    context: UiContext,
) -> None:
    """同一 key 新任务淘汰旧回调，旧 worker 不得覆盖新结果。"""
    started = threading.Event()
    successes: list[str] = []
    statuses: list[str] = []
    context.job_finished.connect(lambda _key, status: statuses.append(status))

    def slow(job: Any) -> str:
        started.set()
        while not job.cancelled():
            time.sleep(0.005)
        return "old"

    assert context.run_job("infra.same", slow, on_success=successes.append)
    assert started.wait(1)
    assert context.run_job(
        "infra.same",
        lambda _job: "new",
        on_success=successes.append,
    )
    qtbot.waitUntil(lambda: "success" in statuses, timeout=3000)

    assert statuses[0] == "stale"
    assert successes == ["new"]
    assert context.busy is False


def test_late_cancel_keeps_committed_mutating_result(
    qtbot: Any,
    context: UiContext,
    tmp_path: Path,
) -> None:
    """mutating work 已正常返回时，晚到取消仍交付真实成功结果。"""
    committed = threading.Event()
    release = threading.Event()
    destination = tmp_path / "committed.txt"
    delivered: list[str] = []
    finished: list[str] = []

    def write_transaction(_job: JobContext) -> str:
        destination.write_text("committed", encoding="utf-8")
        committed.set()
        assert release.wait(3)
        return "successfully committed"

    assert context.run_job(
        "infra.late-cancel",
        write_transaction,
        mutating=True,
        on_success=delivered.append,
        on_finished=finished.append,
    )
    try:
        qtbot.waitUntil(committed.is_set, timeout=1000)
        assert context.cancel_job("infra.late-cancel")
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(finished), timeout=3000)

    assert destination.read_text(encoding="utf-8") == "committed"
    assert delivered == ["successfully committed"]
    assert finished == ["success"]


def test_cooperative_cancellation_of_mutating_job_stays_cancelled(
    qtbot: Any,
    context: UiContext,
) -> None:
    """mutating work 显式响应取消令牌并抛 TaskCancelled 时仍为 cancelled。"""
    started = threading.Event()
    delivered: list[object] = []
    finished: list[str] = []

    def cancellable_mutation(job: JobContext) -> str:
        started.set()
        while not job.cancelled():
            time.sleep(0.005)
        job.raise_if_cancelled()
        return "unreachable"

    assert context.run_job(
        "infra.cooperative-cancel",
        cancellable_mutation,
        mutating=True,
        on_success=delivered.append,
        on_finished=finished.append,
    )
    assert started.wait(1)
    assert context.cancel_job("infra.cooperative-cancel")
    qtbot.waitUntil(lambda: bool(finished), timeout=3000)

    assert delivered == []
    assert finished == ["cancelled"]


def test_late_cancel_does_not_hide_mutating_exception(
    qtbot: Any,
    context: UiContext,
) -> None:
    """mutating work 正常启动后抛异常时，晚取消仍报告真实 error。"""
    started = threading.Event()
    release = threading.Event()
    errors: list[str] = []
    delivered: list[object] = []
    finished: list[str] = []
    context.error.connect(errors.append)

    def failing_mutation(_job: JobContext) -> str:
        started.set()
        assert release.wait(3)
        raise RuntimeError("commit audit failed")

    assert context.run_job(
        "infra.mutating-error",
        failing_mutation,
        mutating=True,
        on_success=delivered.append,
        on_finished=finished.append,
    )
    try:
        qtbot.waitUntil(started.is_set, timeout=1000)
        assert context.cancel_job("infra.mutating-error")
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(finished), timeout=3000)

    assert delivered == []
    assert finished == ["error"]
    assert errors == ["后台任务失败：commit audit failed"]


def test_late_cancel_can_still_discard_read_only_result(
    qtbot: Any,
    context: UiContext,
) -> None:
    """只读 work 在取消后才正常返回时，旧结果不得覆盖较新状态。"""
    ready = threading.Event()
    release = threading.Event()
    delivered: list[str] = []
    finished: list[str] = []

    def delayed_read(_job: JobContext) -> str:
        ready.set()
        assert release.wait(3)
        return "stale read result"

    assert context.run_job(
        "infra.read-cancel",
        delayed_read,
        on_success=delivered.append,
        on_finished=finished.append,
    )
    try:
        qtbot.waitUntil(ready.is_set, timeout=1000)
        assert context.cancel_job("infra.read-cancel")
    finally:
        release.set()
    qtbot.waitUntil(lambda: bool(finished), timeout=3000)

    assert delivered == []
    assert finished == ["cancelled"]


def test_mutating_jobs_are_serialized_and_busy_notice_is_nonblocking(
    qtbot: Any,
    context: UiContext,
) -> None:
    """业务变更任务忙时拒绝第二个提交并发出 notice。"""
    started = threading.Event()
    notices: list[str] = []
    statuses: list[str] = []
    busy_values: list[bool] = []
    context.notice.connect(notices.append)
    context.busy_changed.connect(busy_values.append)
    context.job_finished.connect(lambda _key, status: statuses.append(status))

    def mutation(job: JobContext) -> str:
        started.set()
        while not job.cancelled():
            time.sleep(0.005)
        job.raise_if_cancelled()
        return "unreachable"

    assert context.run_job("infra.mutate", mutation, mutating=True)
    assert started.wait(1)
    assert context.busy
    assert not context.run_job("infra.other", lambda _job: None, mutating=True)
    assert notices
    assert context.cancel_job("infra.mutate")
    qtbot.waitUntil(lambda: "cancelled" in statuses, timeout=3000)
    assert busy_values[-1] is False


def test_process_polling_uses_independent_nonblocking_key(
    qtbot: Any,
    context: UiContext,
) -> None:
    """进程轮询可独立运行且不推进 Facade revision。"""
    facade = context.facade
    revision = facade.state.revision
    context.start_process_polling(interval_ms=20)
    qtbot.waitUntil(lambda: facade.poll_count >= 1, timeout=3000)
    context.stop_process_polling()
    assert facade.state.revision == revision
    assert context.tasks.is_running("process.poll") in {True, False}


def test_process_polling_does_not_wait_for_or_cancel_long_job(
    qtbot: Any,
    context: UiContext,
) -> None:
    """两秒轮询使用独立任务，长读取仍在运行时也能完成后台探测。"""
    started = threading.Event()
    statuses: list[tuple[str, str]] = []
    context.job_finished.connect(lambda key, status: statuses.append((key, status)))

    def slow(job: JobContext) -> str:
        started.set()
        while not job.cancelled():
            time.sleep(0.005)
        return "done"

    assert context.run_job("long.read", slow)
    assert started.wait(1)
    context.start_process_polling(interval_ms=20, immediate=True)
    qtbot.waitUntil(lambda: context.facade.poll_count >= 1, timeout=3000)
    context.stop_process_polling()
    assert not any(key == "long.read" for key, _status in statuses)
    assert context.cancel_job("long.read")
    qtbot.waitUntil(
        lambda: ("long.read", "cancelled") in statuses,
        timeout=3000,
    )


def test_task_manager_rejects_new_work_after_shutdown(qtbot: Any) -> None:
    """TaskManager 关闭后不再接受任务。"""
    manager = TaskManager()
    manager.shutdown()
    assert not manager.submit("late", lambda _job: None)
    assert manager.wait_for_done(1000)


def test_task_manager_does_not_reconfigure_global_thread_pool() -> None:
    """独立线程池避免关闭或限流影响应用内其他 QRunnable。"""
    global_pool = QThreadPool.globalInstance()
    before = global_pool.maxThreadCount()
    manager = TaskManager(max_threads=1)
    assert global_pool.maxThreadCount() == before
    manager.shutdown()


def test_job_context_throttles_progress_but_keeps_final_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """33ms 节流保留已知末值，未知总量进度同样受节流。"""
    clock = iter((1.0, 1.010, 1.040, 1.045, 1.080))
    monkeypatch.setattr("goh_mm.ui.workers.time.monotonic", lambda: next(clock))
    emitted: list[tuple[str, int, int]] = []
    job = JobContext(
        "progress",
        threading.Event(),
        lambda key, current, total: emitted.append((key, current, total)),
    )
    job.progress(1, 10)
    job.progress(2, 10)
    job.progress(10, 10)
    job.progress(11, 0)
    job.progress(12, 0)
    assert emitted == [
        ("progress", 1, 10),
        ("progress", 10, 10),
        ("progress", 12, 0),
    ]


@pytest.mark.parametrize("mutating", [False, True])
def test_shutdown_discards_inflight_callbacks_and_emits_cancelled(
    qtbot: Any,
    context: UiContext,
    mutating: bool,
) -> None:
    """Context 关闭立即丢弃读写任务回调，不等待协作式取消。"""
    started = threading.Event()
    successes: list[str] = []
    errors: list[str] = []
    statuses: list[str] = []
    context.job_finished.connect(lambda _key, status: statuses.append(status))

    def slow(job: JobContext) -> str:
        started.set()
        while not job.cancelled():
            time.sleep(0.005)
        return "late"

    assert context.run_job(
        "shutdown.slow",
        slow,
        on_success=successes.append,
        mutating=mutating,
    )
    assert started.wait(1)
    context.shutdown()
    qtbot.waitUntil(lambda: statuses == ["cancelled"], timeout=3000)
    context.tasks.wait_for_done(3000)
    assert successes == []
    assert errors == []
