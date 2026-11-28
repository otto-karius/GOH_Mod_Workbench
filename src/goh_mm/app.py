"""GOH Mod Workbench GUI 入口。"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable, Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QtMsgType, qInstallMessageHandler
from PySide6.QtGui import QGuiApplication, QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from goh_mm.cli.main import main as cli_main
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GohMMError
from goh_mm.core.resource_paths import resource_path
from goh_mm.core.stdio import configure_standard_streams as _configure_standard_streams
from goh_mm.core.windows_security import build_icacls_fix_command, get_process_integrity_level
from goh_mm.services.config_service import ConfigService
from goh_mm.ui.main_window import MainWindow

AppFactory = Callable[[Sequence[str]], QApplication]
FacadeFactory = Callable[[AppPaths], Any]
ContextFactory = Callable[[Any, Any, Any], Any]
WindowFactory = Callable[[Any], MainWindow]
TranslatorFactory = Callable[..., Any]
ErrorHandler = Callable[[str], int]


def _application_icon() -> QIcon:
    icons = resource_path("assets", "icons")
    icon = QIcon()
    for name in ("app.svg", "app.ico", "app.png"):
        path = icons / name
        if path.is_file():
            icon.addFile(str(path))
    return icon


def _configure_logging(paths: AppPaths) -> None:
    """为应用日志配置单文件轮转，不修改游戏目录。"""
    logger = logging.getLogger("goh_mm")
    logger.setLevel(logging.INFO)
    if any(
        isinstance(handler, RotatingFileHandler)
        and Path(handler.baseFilename) == (paths.logs_dir / "goh_mm.log").resolve()
        for handler in logger.handlers
    ):
        return
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        paths.logs_dir / "goh_mm.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(handler)
    _install_runtime_log_hooks(logger)


def _install_runtime_log_hooks(logger: logging.Logger) -> None:
    """挂接全局异常与 Qt 运行时警告捕获，确保问题可追溯到 goh_mm.log。"""
    qt_logger = logging.getLogger("goh_mm.qt")
    crash_logger = logging.getLogger("goh_mm.crash")

    def excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_traceback: Any,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        crash_logger.critical(
            "主线程未捕获异常",
            exc_info=(exc_type, exc_value, exc_traceback),
        )
        sys.__excepthook__(exc_type, exc_value, exc_traceback)

    def thread_excepthook(args: threading.ExceptHookArgs) -> None:
        exc_tuple = (
            (args.exc_type, args.exc_value, args.exc_traceback)
            if args.exc_value is not None
            else None
        )
        crash_logger.error(
            "后台线程未捕获异常 (%s)",
            getattr(args.thread, "name", "unknown"),
            exc_info=exc_tuple,
        )

    def qt_message_handler(msg_type: QtMsgType, _context: Any, message: str) -> None:
        if msg_type == QtMsgType.QtWarningMsg:
            qt_logger.warning("%s", message)
        elif msg_type == QtMsgType.QtCriticalMsg:
            qt_logger.error("%s", message)
        elif msg_type == QtMsgType.QtFatalMsg:
            qt_logger.critical("%s", message)

    sys.excepthook = excepthook
    threading.excepthook = thread_excepthook
    qInstallMessageHandler(qt_message_handler)
    logger.debug("已挂接全局异常与 Qt 日志捕获钩子。")


def _default_translator(language: str):
    from goh_mm.i18n.translator import Translator

    return Translator(language=language)


def _default_facade(paths: AppPaths):
    from goh_mm.application.facade import WorkbenchFacade

    return WorkbenchFacade(paths)


def _default_context(facade: Any, translator: Any, parent: Any):
    from goh_mm.ui.context import UiContext

    return UiContext(facade, translator, parent)


def _default_window(context: Any) -> MainWindow:
    return MainWindow(context)


def _default_application_factory(argv: Sequence[str]) -> QApplication:
    instance = QApplication.instance()
    if isinstance(instance, QApplication):
        return instance
    return QApplication(list(argv))


def _show_startup_error(translator: Any, message: str) -> int:
    """用用户选择的界面语言显示启动错误，不静默迁移数据。"""
    box = QMessageBox()
    box.setIcon(QMessageBox.Icon.Critical)
    box.setWindowTitle(translator.text("ui.d.app.startup_error_title"))
    box.setText(message)
    close_button = box.addButton(
        translator.text("common.close"),
        QMessageBox.ButtonRole.AcceptRole,
    )
    box.setDefaultButton(close_button)
    box.exec()
    return 1


def main(
    argv: Sequence[str] | None = None,
    *,
    app_factory: AppFactory | None = None,
    paths_factory: Callable[[], AppPaths] | None = None,
    facade_factory: FacadeFactory | None = None,
    context_factory: ContextFactory | None = None,
    window_factory: WindowFactory | None = None,
    translator_factory: TranslatorFactory | None = None,
    error_handler: ErrorHandler | None = None,
    cli_runner: Callable[[Sequence[str]], int] | None = None,
) -> int:
    """无参数启动 GUI；`--cli` 直接分派 CLI 且不创建 QApplication。"""
    _configure_standard_streams()
    actual_argv = list(sys.argv if argv is None else argv)
    if "--cli" in actual_argv:
        marker = actual_argv.index("--cli")
        return (cli_runner or cli_main)(actual_argv[marker + 1 :])

    if QGuiApplication.instance() is None:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    factory = app_factory or _default_application_factory
    app = factory(actual_argv)
    app.setApplicationName("GOH Mod Workbench")
    app.setOrganizationName("GOH Mod Workbench")
    app.setWindowIcon(_application_icon())

    translator = (translator_factory or _default_translator)("zh_CN")
    paths = (paths_factory or AppPaths.discover)()
    show_error = error_handler or (lambda message: _show_startup_error(translator, message))
    try:
        paths.ensure_directories()
        _configure_logging(paths)
    except OSError as exc:
        return show_error(
            translator.text(
                "ui.d.app.data_root_error",
                path=str(paths.data_dir),
                detail=str(exc),
            )
        )

    app_logger = logging.getLogger("goh_mm")
    proc_integrity = get_process_integrity_level()
    app_logger.info(
        "工作台启动（便携模式=%s，进程完整性=%s）",
        paths.portable,
        proc_integrity.level,
    )
    if proc_integrity.is_low:
        app_logger.warning(
            "当前工作台运行于 Windows 低完整性模式（%s），打开目录/Steam/写入配置可能被拒绝访问；"
            "修复命令：%s",
            proc_integrity.level,
            build_icacls_fix_command(paths.data_dir.parent if paths.portable else paths.data_dir),
        )

    try:
        config = ConfigService(paths.config_file).load()
    except GohMMError as exc:
        app_logger.error("配置加载失败：%s", exc)
        return show_error(translator.text("ui.d.app.config_error", detail=str(exc)))

    app_logger.info("配置就绪：language=%s theme=%s", config.ui.language, config.ui.theme)
    translator = (translator_factory or _default_translator)(config.ui.language)
    facade = (facade_factory or _default_facade)(paths)
    context = (context_factory or _default_context)(facade, translator, None)
    context.set_theme(config.ui.theme)
    window = (window_factory or _default_window)(context)
    app.aboutToQuit.connect(context.shutdown)
    window.show()
    result = app.exec()
    app_logger.info("工作台退出（exit_code=%s）", int(result or 0))
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
