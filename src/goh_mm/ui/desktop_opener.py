"""GUI 主线程安全的本地文件夹与 Steam 创意工坊打开器。"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from PySide6.QtCore import QThread, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication

from goh_mm.core.external_process import popen_external, startfile_external
from goh_mm.core.models import ModRecord, ModSource
from goh_mm.core.windows_security import (
    ProcessIntegrity,
    explain_permission_error,
    get_process_integrity_level,
)

logger = logging.getLogger(__name__)

StartFileFn = Callable[[str], None]
QtOpenUrlFn = Callable[[QUrl], bool]
ExplorerFn = Callable[[str], None]
IntegrityFn = Callable[[], ProcessIntegrity]


@dataclass(frozen=True, slots=True)
class OpenResult:
    """外部打开调用结果。"""

    ok: bool
    target: str
    used_fallback: bool = False
    error: str | None = None


def resolve_workshop_id(record: ModRecord | None) -> str | None:
    """从工坊记录或本地 mod.info 的 fileId 解析纯数字创意工坊 ID。"""
    if record is None:
        return None
    if record.ref.source is ModSource.WORKSHOP:
        mod_id = record.ref.mod_id.strip()
        if mod_id.isdigit():
            return mod_id
    file_id = record.file_id
    if isinstance(file_id, str):
        candidate = file_id.strip()
        if candidate.isdigit():
            return candidate
    if record.workshop_meta is not None:
        meta_id = record.workshop_meta.workshop_id.strip()
        if meta_id.isdigit():
            return meta_id
    return None


def _default_startfile(target: str) -> None:
    startfile_external(target)


def _default_qt_open(url: QUrl) -> bool:
    return bool(QDesktopServices.openUrl(url))


def _default_explorer_open(target: str) -> None:
    popen_external(["explorer.exe", target])


class DesktopOpener:
    """强制在 GUI 主线程并通过冻结态 DLL 隔离与完整性检查打开目录与链接。"""

    def __init__(
        self,
        *,
        startfile_fn: StartFileFn | None = None,
        qt_open_fn: QtOpenUrlFn | None = None,
        explorer_fn: ExplorerFn | None = None,
        integrity_fn: IntegrityFn | None = None,
        is_windows: bool | None = None,
    ) -> None:
        self._startfile = startfile_fn or _default_startfile
        self._qt_open = qt_open_fn or _default_qt_open
        self._explorer = explorer_fn or _default_explorer_open
        self._integrity = integrity_fn or get_process_integrity_level
        self._is_windows = (os.name == "nt") if is_windows is None else is_windows

    @staticmethod
    def ensure_gui_thread() -> None:
        """强制外部壳层打开只能在 Qt GUI 主线程（STA）触发。"""
        app = QApplication.instance()
        if app is not None and QThread.currentThread() != app.thread():
            logger.error("拒绝在后台线程执行外部打开操作。")
            raise RuntimeError("外部打开操作必须在 GUI 主线程执行。")

    def _dispatch_target(self, target: str, *, as_local_file: bool) -> str | None:
        """执行平台打开调用，返回 None 表示成功，否则返回清晰中文错误详情。"""
        if self._is_windows:
            last_exc: OSError | None = None
            try:
                self._startfile(target)
                return None
            except (OSError, ValueError) as exc:
                last_exc = exc if isinstance(exc, OSError) else OSError(str(exc))
                if as_local_file:
                    # 当原生 ShellExecute 关联或上下文异常时尝试直接启动 explorer.exe
                    try:
                        self._explorer(target)
                        return None
                    except OSError as exp_exc:
                        last_exc = exp_exc
                # 仅在网页/目录回退时留给 Qt，steam:// 协议失败留给上层做浏览器回退
                if as_local_file or target.startswith(("http://", "https://")):
                    url = QUrl.fromLocalFile(target) if as_local_file else QUrl(target)
                    try:
                        if self._qt_open(url):
                            return None
                    except Exception as qt_exc:
                        explained = explain_permission_error(
                            last_exc,
                            target,
                            integrity=self._integrity(),
                        )
                        return f"{explained}; {qt_exc}"
                return explain_permission_error(last_exc, target, integrity=self._integrity())
        url = QUrl.fromLocalFile(target) if as_local_file else QUrl(target)
        try:
            if self._qt_open(url):
                return None
        except Exception as exc:
            return str(exc) or exc.__class__.__name__
        return "QDesktopServices.openUrl returned False"

    def open_local_directory(self, path: Path | str) -> OpenResult:
        """在 GUI 主线程打开本地目录，使用原生路径避免 URI 编码问题。"""
        self.ensure_gui_thread()
        target_path = Path(path)
        if not target_path.exists() or not target_path.is_dir():
            detail = f"目标目录不存在：{target_path}"
            logger.warning("打开本地文件夹失败：%s", detail)
            return OpenResult(ok=False, target=str(target_path), error=detail)
        resolved = str(target_path.resolve())
        error = self._dispatch_target(resolved, as_local_file=True)
        if error is not None:
            logger.error("打开本地文件夹失败 %s：%s", resolved, error)
            return OpenResult(ok=False, target=resolved, error=error)
        logger.info("已打开本地文件夹：%s", resolved)
        return OpenResult(ok=True, target=resolved)

    def open_workshop_page(
        self,
        workshop_id: str,
        *,
        prefer_steam: bool = True,
        allow_browser_fallback: bool = True,
    ) -> OpenResult:
        """打开 Steam 创意工坊页面，低完整性与 Steam 协议失败时自动回退浏览器。"""
        self.ensure_gui_thread()
        wid = workshop_id.strip()
        if not wid.isdigit():
            detail = f"无效的创意工坊 ID：{workshop_id!r}"
            logger.warning("打开创意工坊失败：%s", detail)
            return OpenResult(ok=False, target=workshop_id, error=detail)

        steam_url = f"steam://url/CommunityFilePage/{wid}"
        web_url = f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}"

        if prefer_steam:
            proc_integrity = self._integrity()
            if self._is_windows and proc_integrity.is_low:
                logger.warning(
                    "检测到当前进程处于 Windows 低完整性模式（%s），"
                    "主动跳过 steam:// 防止触发 Steam 致命写入错误（id=%s）。",
                    proc_integrity.level,
                    wid,
                )
                if not allow_browser_fallback:
                    return OpenResult(
                        ok=False,
                        target=steam_url,
                        error=(
                            "当前工作台处于低完整性模式，已拦截 Steam 客户端拉起，"
                            "请修复目录权限后重试。"
                        ),
                    )
                web_err = self._dispatch_target(web_url, as_local_file=False)
                if web_err is None:
                    return OpenResult(
                        ok=True,
                        target=web_url,
                        used_fallback=True,
                        error="low_integrity_blocked_steam",
                    )
                return OpenResult(
                    ok=False,
                    target=web_url,
                    error=f"low_integrity_blocked_steam; Browser: {web_err}",
                )

            steam_err = self._dispatch_target(steam_url, as_local_file=False)
            if steam_err is None:
                logger.info("已通过 Steam 客户端打开创意工坊条目：%s", wid)
                return OpenResult(ok=True, target=steam_url)
            if not allow_browser_fallback:
                logger.error("Steam 客户端打开创意工坊失败 %s：%s", wid, steam_err)
                return OpenResult(ok=False, target=steam_url, error=steam_err)
            logger.warning(
                "Steam 协议打开创意工坊失败（%s），自动回退浏览器打开：%s",
                steam_err,
                wid,
            )
            web_err = self._dispatch_target(web_url, as_local_file=False)
            if web_err is None:
                return OpenResult(
                    ok=True,
                    target=web_url,
                    used_fallback=True,
                    error=steam_err,
                )
            combined = f"Steam: {steam_err}; Browser: {web_err}"
            logger.error("浏览器回退打开创意工坊仍失败 %s：%s", wid, combined)
            return OpenResult(ok=False, target=web_url, error=combined)

        web_err = self._dispatch_target(web_url, as_local_file=False)
        if web_err is None:
            logger.info("已通过浏览器打开创意工坊条目：%s", wid)
            return OpenResult(ok=True, target=web_url)
        logger.error("浏览器打开创意工坊失败 %s：%s", wid, web_err)
        return OpenResult(ok=False, target=web_url, error=web_err)

    def open_web_url(self, url: str) -> OpenResult:
        """在 GUI 主线程通过默认浏览器打开受白名单保护的 HTTPS 链接。"""
        self.ensure_gui_thread()
        cleaned = url.strip()
        parsed = urlsplit(cleaned)
        has_bad_char = any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
        if parsed.scheme != "https" or not parsed.netloc or has_bad_char:
            detail = f"仅允许打开安全的 https:// 网页链接：{url!r}"
            logger.warning("拒绝打开非 HTTPS 外部链接：%s", detail)
            return OpenResult(ok=False, target=url, error=detail)
        error = self._dispatch_target(cleaned, as_local_file=False)
        if error is None:
            logger.info("已通过浏览器打开外部链接：%s", cleaned)
            return OpenResult(ok=True, target=cleaned)
        logger.error("浏览器打开外部链接失败 %s：%s", cleaned, error)
        return OpenResult(ok=False, target=cleaned, error=error)


__all__ = ["DesktopOpener", "OpenResult", "resolve_workshop_id"]
