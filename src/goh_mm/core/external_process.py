"""PyInstaller 冻结环境下的外部进程启动防护。"""

from __future__ import annotations

import contextlib
import ctypes
import os
import subprocess
import sys
import threading
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

_PROCESS_ENVIRONMENT_LOCK = threading.RLock()


class DllDirectoryController(Protocol):
    """Windows 进程 DLL 目录的测试注入接口。"""

    def get(self) -> str | None:
        """读取当前显式 DLL 搜索目录。"""

    def set(self, path: str | None) -> None:
        """设置或清除显式 DLL 搜索目录。"""


class WindowsDllDirectoryController:
    """通过 kernel32 保存和恢复当前进程的 DLL 搜索目录。"""

    def __init__(self) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._get = kernel32.GetDllDirectoryW
        self._get.argtypes = [ctypes.c_uint, ctypes.c_wchar_p]
        self._get.restype = ctypes.c_uint
        self._set = kernel32.SetDllDirectoryW
        self._set.argtypes = [ctypes.c_wchar_p]
        self._set.restype = ctypes.c_int

    def get(self) -> str | None:
        length = int(self._get(0, None))
        if length <= 0:
            return None
        buffer = ctypes.create_unicode_buffer(length)
        written = int(self._get(length, buffer))
        return buffer.value or None if written > 0 else None

    def set(self, path: str | None) -> None:
        if not self._set(path):
            raise ctypes.WinError(ctypes.get_last_error())


def is_frozen_application() -> bool:
    """返回当前进程是否由 PyInstaller 等冻结器启动。"""
    return bool(getattr(sys, "frozen", False))


def _path_under_anchor(path: str, anchor: str) -> bool:
    candidate = os.path.normcase(os.path.abspath(path.strip().strip('"')))
    normalized_anchor = os.path.normcase(os.path.abspath(anchor))
    return candidate == normalized_anchor or candidate.startswith(normalized_anchor + os.sep)


def _without_meipass_path(
    environment: dict[str, str],
    meipass: str | Path | None,
) -> dict[str, str]:
    anchor = os.fspath(meipass) if meipass is not None else getattr(sys, "_MEIPASS", None)
    if not anchor:
        return environment
    path_key = next(
        (key for key in environment if key.casefold() == "path"),
        None,
    )
    if path_key is None:
        return environment
    entries = environment[path_key].split(os.pathsep)
    environment[path_key] = os.pathsep.join(
        entry for entry in entries if not entry or not _path_under_anchor(entry, os.fspath(anchor))
    )
    return environment


def child_process_environment(
    environment: Mapping[str, str] | None = None,
    *,
    frozen: bool | None = None,
    meipass: str | Path | None = None,
) -> Mapping[str, str] | None:
    """构造冻结子进程环境；普通运行不复制或修改调用方环境。"""
    active = is_frozen_application() if frozen is None else frozen
    if not active:
        return environment
    child = dict(os.environ if environment is None else environment)
    return _without_meipass_path(child, meipass)


@contextmanager
def external_launch_environment(
    environment: Mapping[str, str] | None = None,
    *,
    frozen: bool | None = None,
    meipass: str | Path | None = None,
    dll_controller: DllDirectoryController | None = None,
    windows: bool | None = None,
) -> Generator[Mapping[str, str] | None]:
    """在外部程序的短创建窗口内隔离 PyInstaller DLL 搜索路径。"""
    active = is_frozen_application() if frozen is None else frozen
    child_environment = child_process_environment(
        environment,
        frozen=active,
        meipass=meipass,
    )
    on_windows = os.name == "nt" if windows is None else windows
    if not active or not on_windows:
        yield child_environment
        return

    controller = dll_controller or WindowsDllDirectoryController()
    with _PROCESS_ENVIRONMENT_LOCK:
        original = controller.get()
        controller.set(None)
        body_error: BaseException | None = None
        try:
            yield child_environment
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            restore_error: BaseException | None = None
            try:
                controller.set(original)
            except BaseException as exc:
                restore_error = exc
            if restore_error is not None:
                if body_error is None:
                    raise restore_error
                body_error.add_note(f"恢复 DLL 搜索目录失败：{restore_error}")


def popen_external(
    args: str | Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    shell: bool = False,
    **kwargs: Any,
) -> subprocess.Popen[Any]:
    """仅在 Popen 创建阶段重置 DLL 路径，随后立即恢复。"""
    if shell:
        raise ValueError("外部工具调用禁止 shell=True。")
    with external_launch_environment(env) as child_environment:
        if child_environment is not None:
            kwargs["env"] = child_environment
        return subprocess.Popen(args, shell=False, **kwargs)


def run_external(
    args: str | Sequence[str],
    *,
    input: bytes | str | None = None,
    capture_output: bool = False,
    timeout: float | None = None,
    check: bool = False,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """启动外部工具并在 DLL 环境恢复后等待结果。"""
    if input is not None:
        if "stdin" in kwargs:
            raise ValueError("input 不能与显式 stdin 同时使用。")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("capture_output 不能与显式 stdout/stderr 同时使用。")
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    process = popen_external(args, **kwargs)
    try:
        stdout, stderr = process.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        stdout, stderr = process.communicate()
        assert timeout is not None
        raise subprocess.TimeoutExpired(
            args,
            timeout,
            output=stdout if stdout is not None else exc.output,
            stderr=stderr if stderr is not None else exc.stderr,
        ) from exc
    except BaseException:
        process.kill()
        with contextlib.suppress(OSError):
            process.wait(timeout=5)
        raise
    completed = subprocess.CompletedProcess(
        args,
        process.returncode,
        stdout,
        stderr,
    )
    if check and process.returncode:
        raise subprocess.CalledProcessError(
            process.returncode,
            args,
            output=stdout,
            stderr=stderr,
        )
    return completed


def startfile_external(
    path: str | os.PathLike[str],
    *,
    operation: str | None = None,
    arguments: str | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> None:
    """在短 DLL 隔离窗口中执行 Windows ShellExecute。"""
    if os.name != "nt":
        raise OSError("ShellExecute 仅支持 Windows。")
    with external_launch_environment():
        startfile = os.startfile  # type: ignore[attr-defined]
        if operation is None and arguments is None and cwd is None:
            startfile(os.fspath(path))
        else:
            startfile(
                os.fspath(path),
                operation or "open",
                arguments or "",
                cwd,
            )


__all__ = [
    "DllDirectoryController",
    "WindowsDllDirectoryController",
    "child_process_environment",
    "external_launch_environment",
    "is_frozen_application",
    "popen_external",
    "run_external",
    "startfile_external",
]
