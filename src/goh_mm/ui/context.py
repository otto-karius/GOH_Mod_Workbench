"""GUI 组件共享上下文、主题切换与后台任务门面。"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

import qtawesome as qta
from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QIcon, QStyleHints
from PySide6.QtWidgets import QApplication

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.application.state import WorkbenchState
from goh_mm.i18n.translator import Translator
from goh_mm.services.thumbnail_service import ThumbnailResult, ThumbnailService
from goh_mm.ui.desktop_opener import DesktopOpener, OpenResult
from goh_mm.ui.theme import (
    IconColorRole,
    ResolvedThemeName,
    ThemeName,
    ThemeTokens,
    apply_stylesheet,
    customize_theme_tokens,
    normalize_accent_color,
    normalize_theme_name,
    resolve_theme_tokens,
)
from goh_mm.ui.workers import (
    ErrorCallback,
    FinishedCallback,
    JobCallback,
    JobContext,
    TaskManager,
)

logger = logging.getLogger(__name__)
NavigationPage = Literal["mods", "conflicts", "saves", "diagnostics"]
_NAVIGATION_PAGES = frozenset({"mods", "conflicts", "saves", "diagnostics"})
_JobResult = TypeVar("_JobResult")
_UNSET = object()


class UiContext(QObject):
    """连接冻结 Facade、翻译器、QThreadPool 与全部页面的单例上下文。"""

    state_changed = Signal(object)
    process_status_changed = Signal(object)
    busy_changed = Signal(bool)
    notice = Signal(str)
    error = Signal(str)
    navigate = Signal(str, object)
    language_changed = Signal()
    theme_changed = Signal()
    job_progress = Signal(str, int, int)
    job_finished = Signal(str, str)

    def __init__(
        self,
        facade: WorkbenchFacade,
        translator: Translator,
        parent: QObject | None = None,
        *,
        opener: DesktopOpener | None = None,
    ) -> None:
        super().__init__(parent)
        self.facade = facade
        self.translator = translator
        self.tasks = TaskManager(self)
        self.opener = opener or DesktopOpener()
        self._thumbnail_service = ThumbnailService(facade.app_paths.thumbs_cache_dir)
        ui_cfg = facade.state.config.ui
        self._theme_preference = normalize_theme_name(ui_cfg.theme)
        self._accent_color: str | None = normalize_accent_color(ui_cfg.accent_color)
        self._background_image: Path | None = ui_cfg.background_image
        self._background_opacity: int = max(30, min(95, int(ui_cfg.background_opacity)))
        self._background_blur: int = max(0, min(24, int(ui_cfg.background_blur)))
        self._applied_theme = resolve_theme_tokens(self._theme_preference).name
        self._applied_signature: tuple[object, ...] = ()
        self._closed = False
        self._translator_callback = self._on_translator_language_changed
        self._style_hints: QStyleHints | None = None

        self.tasks.job_progress.connect(self.job_progress.emit)
        self.tasks.job_finished.connect(self.job_finished.emit)
        self.tasks.busy_changed.connect(self.busy_changed.emit)
        self.tasks.callback_error.connect(self._on_task_callback_error)
        self.translator.language_changed.connect(self._translator_callback)

        app = QApplication.instance()
        if isinstance(app, QApplication):
            self._style_hints = app.styleHints()
            self._style_hints.colorSchemeChanged.connect(self._on_system_color_scheme_changed)
        self._apply_current_theme()

        self._process_timer = QTimer(self)
        self._process_timer.setInterval(2000)
        self._process_timer.timeout.connect(self.poll_process_now)

    @property
    def state(self) -> WorkbenchState:
        """返回 Facade 当前冻结状态。"""
        return self.facade.state

    @property
    def busy(self) -> bool:
        """是否有业务变更任务仍在进行。"""
        return self.tasks.busy

    @property
    def tokens(self) -> ThemeTokens:
        """返回当前实际解析并叠加自定义强调色的 ThemeTokens。"""
        base = resolve_theme_tokens(self._theme_preference)
        return customize_theme_tokens(base, accent_color=self._accent_color)

    @property
    def accent_color(self) -> str | None:
        """返回用户自定义按钮强调色，未设置时为 None。"""
        return self._accent_color

    @property
    def background_image(self) -> Path | None:
        """返回自定义背景图片路径。"""
        return self._background_image

    @property
    def background_opacity(self) -> int:
        """返回背景遮罩浓度百分比（30–95）。"""
        return self._background_opacity

    @property
    def background_blur(self) -> int:
        """返回背景模糊像素半径（0–24）。"""
        return self._background_blur

    @property
    def has_background_image(self) -> bool:
        """当前是否已设置且存在有效的自定义背景图。"""
        return self._background_image is not None and self._background_image.is_file()

    @property
    def theme_preference(self) -> ThemeName:
        """返回用户当前主题偏好。"""
        return self._theme_preference

    @property
    def resolved_theme(self) -> ResolvedThemeName:
        """返回实际生效的暗色或浅色主题名。"""
        return self._applied_theme

    def tr(
        self,
        key: str,
        disambiguation: str | None = None,
        n: int | None = None,
        **values: Any,
    ) -> str:
        """使用共享 Translator 获取 UI 文本。"""
        del disambiguation
        if n is not None and n >= 0:
            values.setdefault("n", n)
        return self.translator.text(key, **values)

    def icon(
        self,
        name: str,
        *,
        color_role: IconColorRole = "primary",
        **options: Any,
    ) -> QIcon:
        """在 GUI 线程按当前主题创建矢量图标。"""
        if QThread.currentThread() != self.thread():
            raise RuntimeError("QtAwesome 图标只能在 GUI 线程创建。")
        if "color" in options:
            raise ValueError("主题图标颜色必须通过 color_role 指定。")
        return qta.icon(
            name,
            color=self.tokens.icon_color(color_role),
            **options,
        )

    def run_job(
        self,
        key: str,
        work: Callable[[JobContext], _JobResult],
        *,
        on_success: Callable[[_JobResult], None] | None = None,
        on_error: ErrorCallback | None = None,
        on_finished: FinishedCallback | None = None,
        mutating: bool = False,
    ) -> bool:
        """提交后台任务；成功回调前同步 Facade 冻结状态。"""
        if self._closed:
            self.notice.emit(self.tr("ui.a.job.unavailable"))
            return False
        if mutating and self.busy:
            self.notice.emit(self.tr("ui.a.job.busy"))
            return False

        def success_callback(result: _JobResult) -> None:
            self.sync_state()
            if on_success is not None:
                on_success(result)

        def error_callback(raw_message: str) -> None:
            message = self.tr("ui.a.job.failed", detail=raw_message)
            self.error.emit(message)
            if on_error is not None:
                on_error(message)

        def finished_callback(status: str) -> None:
            if status != "success":
                self.sync_state()
            if on_finished is not None:
                on_finished(status)

        submitted = self.tasks.submit(
            key,
            work,
            on_success=cast(JobCallback, success_callback),
            on_error=error_callback,
            on_finished=finished_callback,
            mutating=mutating,
        )
        if not submitted and not self._closed:
            self.notice.emit(self.tr("ui.a.job.busy"))
        return submitted

    def cancel_job(self, key: str) -> bool:
        """设置指定后台任务的取消令牌。"""
        return self.tasks.cancel_job(key)

    def sync_state(self) -> WorkbenchState:
        """从 Facade 读取最新不可变快照并通知 GUI。"""
        state = self.facade.state
        self.state_changed.emit(state)
        return state

    def request_navigation(self, page: str, payload: object | None = None) -> None:
        """请求 MainWindow 切换页面，并携带明确 payload。"""
        normalized = page.strip().casefold()
        if normalized not in _NAVIGATION_PAGES:
            raise ValueError(f"未知页面：{page}")
        self.navigate.emit(normalized, payload)

    def set_language(self, language: str) -> None:
        """即时切换翻译器语言；持久化由 SettingsDialog 后台执行。"""
        self.translator.set_language(language)

    def set_theme(self, theme: str) -> None:
        """即时切换界面主题；持久化由调用方经 update_settings 提交。"""
        self.set_appearance(theme=theme)

    def set_appearance(
        self,
        *,
        theme: Any = _UNSET,
        accent_color: Any = _UNSET,
        background_image: Any = _UNSET,
        background_opacity: Any = _UNSET,
        background_blur: Any = _UNSET,
    ) -> None:
        """统一预览或切换主题、按钮强调色与自定义背景参数，并刷新样式表。"""
        if theme is not _UNSET:
            self._theme_preference = normalize_theme_name(str(theme))
        if accent_color is not _UNSET:
            self._accent_color = normalize_accent_color(cast(str | None, accent_color))
        if background_image is not _UNSET:
            raw_bg = cast(Path | str | None, background_image)
            self._background_image = Path(raw_bg) if raw_bg else None
        if background_opacity is not _UNSET:
            self._background_opacity = max(30, min(95, int(background_opacity)))
        if background_blur is not _UNSET:
            self._background_blur = max(0, min(24, int(background_blur)))

        target_tokens = self.tokens
        signature = (
            target_tokens,
            self.has_background_image,
            self._background_opacity,
            self._background_blur,
            str(self._background_image) if self._background_image is not None else "",
        )
        if signature == self._applied_signature:
            return
        self._apply_theme_tokens(target_tokens)
        self._applied_signature = signature
        self.theme_changed.emit()

    def load_thumbnail(
        self,
        key: str,
        source_path: Path,
        *,
        on_success: Callable[[ThumbnailResult], None],
        on_finished: FinishedCallback | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> bool:
        """在 worker 中读取图片元数据、解码和缓存，再回 GUI 交付 QImage。"""
        source = Path(source_path)
        service = self._thumbnail_service

        def work(job: JobContext) -> ThumbnailResult:
            return service.load(
                source,
                width=width,
                height=height,
                cancel=job.cancelled,
                progress=lambda percent: job.progress(percent, 100),
            )

        return self.run_job(
            key,
            work,
            on_success=cast(JobCallback, on_success),
            on_finished=on_finished,
        )

    def start_process_polling(self, *, interval_ms: int = 2000, immediate: bool = True) -> None:
        """启动独立的非阻断进程状态轮询。"""
        if self._closed:
            return
        if interval_ms <= 0:
            raise ValueError("进程轮询间隔必须大于 0。")
        self._process_timer.setInterval(interval_ms)
        self._process_timer.start()
        if immediate:
            QTimer.singleShot(0, self.poll_process_now)

    def stop_process_polling(self) -> None:
        """停止进程状态轮询。"""
        self._process_timer.stop()

    def poll_process_now(self) -> bool:
        """提交一次轻量进程状态查询；仅状态真实变化时发射专用信号，不触发全站重绘。"""
        if self._closed or self.tasks.is_running("process.poll"):
            return False
        facade = self.facade
        previous = self.state.process_status

        def on_polled(result: object) -> None:
            if result != previous:
                self.process_status_changed.emit(result)

        def on_poll_error(detail: str) -> None:
            logger.warning("进程轮询失败：%s", detail)

        return self.tasks.submit(
            "process.poll",
            lambda _job: facade.poll_process_status(),
            on_success=on_polled,
            on_error=on_poll_error,
        )

    def open_directory(self, path: Path | str) -> OpenResult:
        """在 GUI 主线程安全打开本地文件夹，失败时统一弹出错误并记录日志。"""
        result = self.opener.open_local_directory(path)
        if not result.ok:
            message = self.tr("ui.d.open.folder_failed", detail=result.error or result.target)
            if message == "ui.d.open.folder_failed":
                message = f"打开文件夹失败：{result.error or result.target}"
            self.error.emit(message)
        return result

    def open_workshop(
        self,
        workshop_id: str,
        *,
        prefer_steam: bool = True,
        allow_browser_fallback: bool = True,
    ) -> OpenResult:
        """在 GUI 主线程安全打开 Steam 创意工坊，失败自动回退浏览器并反馈用户。"""
        result = self.opener.open_workshop_page(
            workshop_id,
            prefer_steam=prefer_steam,
            allow_browser_fallback=allow_browser_fallback,
        )
        if result.ok and result.used_fallback:
            fallback_key = (
                "ui.d.open.workshop_low_integrity_fallback"
                if result.error == "low_integrity_blocked_steam"
                else "ui.d.open.workshop_fallback"
            )
            message = self.tr(fallback_key, id=workshop_id)
            if message == fallback_key:
                message = (
                    "工作台处于低完整性权限受限模式，"
                    f"已自动改用默认浏览器打开创意工坊 ({workshop_id})。"
                    if result.error == "low_integrity_blocked_steam"
                    else f"Steam 客户端打开失败，已改用默认浏览器打开创意工坊 ({workshop_id})。"
                )
            self.notice.emit(message)
        elif not result.ok:
            message = self.tr("ui.d.open.workshop_failed", detail=result.error or result.target)
            if message == "ui.d.open.workshop_failed":
                message = f"打开 Steam 创意工坊失败：{result.error or result.target}"
            self.error.emit(message)
        return result

    def shutdown(self) -> None:
        """停止新任务、取消旧回调并释放 Context 连接，不阻塞 GUI。"""
        if self._closed:
            return
        self._closed = True
        self._process_timer.stop()
        self.tasks.shutdown()
        self.translator.language_changed.disconnect(self._translator_callback)
        if self._style_hints is not None:
            with contextlib.suppress(RuntimeError, TypeError):
                self._style_hints.colorSchemeChanged.disconnect(
                    self._on_system_color_scheme_changed
                )
        self._thumbnail_service.clear_memory_cache()

    def _apply_current_theme(self) -> None:
        tokens = self.tokens
        self._apply_theme_tokens(tokens)
        self._applied_signature = (
            tokens,
            self.has_background_image,
            self._background_opacity,
            self._background_blur,
            str(self._background_image) if self._background_image is not None else "",
        )

    def _apply_theme_tokens(self, tokens: ThemeTokens) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            if self.has_background_image:
                apply_stylesheet(
                    app,
                    tokens,
                    has_background_image=True,
                    background_opacity=self._background_opacity,
                )
            else:
                apply_stylesheet(app, tokens)
            self._applied_theme = tokens.name

    @Slot(str, str)
    def _on_translator_language_changed(self, _old: str, _new: str) -> None:
        self.language_changed.emit()

    @Slot(str)
    def _on_task_callback_error(self, detail: str) -> None:
        self.error.emit(self.tr("ui.a.job.callback_failed", detail=detail))

    def _on_system_color_scheme_changed(self, *_args: object) -> None:
        if self._theme_preference != "follow_system":
            return
        self.set_appearance()
