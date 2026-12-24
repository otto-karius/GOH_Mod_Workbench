"""显式游戏启动、严格 Windows 参数处理与预设快捷方式生成。"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal, Protocol, cast

from goh_mm.core.constants import STEAM_APP_ID
from goh_mm.core.exceptions import GohMMError, ProcessRunningError
from goh_mm.core.external_process import (
    popen_external,
    run_external,
    startfile_external,
)
from goh_mm.core.fs_utils import commit_temp_file
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.windows_security import (
    ProcessIntegrity,
    build_icacls_fix_command,
    get_process_integrity_level,
)
from goh_mm.services.archive_support import assert_no_link_components
from goh_mm.services.workbench_models import LaunchRequest, LaunchResult, ShortcutResult

# WScript.Shell can lose non-ANSI paths on English Windows. Use IShellLinkW
# and pass only environment variables to the fixed PowerShell script.
_SHELL_LINK = """
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
[ComImport, Guid("00021401-0000-0000-C000-000000000046")]
class ShellLink {}

[ComImport, Guid("000214F9-0000-0000-C000-000000000046"),
 InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IShellLinkW {
    void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path,
                 int size, IntPtr findData, uint flags);
    void GetIDList(out IntPtr pidl);
    void SetIDList(IntPtr pidl);
    void GetDescription(IntPtr text, int size);
    void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
    void GetWorkingDirectory(IntPtr path, int size);
    void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
    void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder args, int size);
    void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
    void GetHotkey(out short key);
    void SetHotkey(short key);
    void GetShowCmd(out int cmd);
    void SetShowCmd(int cmd);
    void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path,
                         int size, out int index);
    void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
    void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
    void Resolve(IntPtr hwnd, uint flags);
    void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
}
"""

LaunchMode = Literal["steam", "exe"]
logger = logging.getLogger(__name__)
_CREATE_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


class LauncherError(GohMMError):
    """启动或快捷方式生成失败。"""


class ShortcutConflictError(LauncherError):
    """快捷方式已存在且调用方未明确允许替换。"""


class ProcessHandle(Protocol):
    """允许读取 PID 与轮询状态的进程句柄。"""

    pid: int

    def poll(self) -> int | None:
        """返回 None 表示仍在运行。"""


class LaunchRunner(Protocol):
    """直接执行游戏的注入点；始终接收 argv 列表。"""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None,
    ) -> object:
        """启动进程并返回可轮询句柄。"""


class UriOpener(Protocol):
    """Steam URI 打开器注入点。"""

    def __call__(self, uri: str) -> object:
        """执行显式打开的 URI。"""


def _fallback_windows_parse(command_line: str) -> tuple[str, ...]:
    """按 Microsoft C 参数规则解析，供非 Windows 测试与静态验证使用。"""
    arguments: list[str] = []
    index = 0
    in_quotes = False
    length = len(command_line)
    while index < length:
        while index < length and command_line[index].isspace():
            index += 1
        if index >= length:
            break
        current: list[str] = []
        in_quotes = False
        while index < length:
            character = command_line[index]
            if character.isspace() and not in_quotes:
                break
            if character == "\\":
                slash_start = index
                while index < length and command_line[index] == "\\":
                    index += 1
                slash_count = index - slash_start
                if index < length and command_line[index] == '"':
                    current.extend("\\" * (slash_count // 2))
                    if slash_count % 2:
                        current.append('"')
                        index += 1
                    else:
                        in_quotes = not in_quotes
                        index += 1
                else:
                    current.extend("\\" * slash_count)
                continue
            if character == '"':
                if in_quotes and index + 1 < length and command_line[index + 1] == '"':
                    current.append('"')
                    index += 2
                else:
                    in_quotes = not in_quotes
                    index += 1
                continue
            current.append(character)
            index += 1
        arguments.append("".join(current))
    if in_quotes:
        raise ValueError("Windows 参数中的双引号未闭合。")
    return tuple(arguments)


def parse_windows_arguments(command_line: str) -> tuple[str, ...]:
    """解析 Windows 参数字符串；Windows 上使用 `CommandLineToArgvW`。"""
    if "\x00" in command_line:
        raise ValueError("Windows 参数不能包含 NUL 字符。")
    if os.name != "nt":
        return _fallback_windows_parse(command_line)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    command_line_to_argv = shell32.CommandLineToArgvW
    command_line_to_argv.argtypes = [
        ctypes.c_wchar_p,
        ctypes.POINTER(ctypes.c_int),
    ]
    command_line_to_argv.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argument_count = ctypes.c_int()
    pointer = command_line_to_argv(command_line, ctypes.byref(argument_count))
    if not pointer:
        raise OSError(ctypes.get_last_error(), "CommandLineToArgvW 解析失败。")
    try:
        return tuple(pointer[index] for index in range(argument_count.value))
    finally:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree(pointer)


def _normalize_arguments(extra_args: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(extra_args, str):
        parsed = parse_windows_arguments(extra_args)
    else:
        parsed = tuple(str(argument) for argument in extra_args)
    for argument in parsed:
        if "\x00" in argument or "\r" in argument or "\n" in argument:
            raise ValueError("启动参数不能包含 NUL、CR 或 LF 控制字符。")
    return parsed


def _default_launch_runner(argv: Sequence[str], *, cwd: Path | None) -> subprocess.Popen[bytes]:
    """显式直启时创建进程；绝不经过 shell。"""
    return popen_external(
        list(argv),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        shell=False,
    )


def _default_uri_opener(uri: str) -> None:
    """显式 Steam 启动时交给 Windows 协议处理。"""
    if os.name != "nt":
        raise LauncherError("Steam URI 启动仅支持 Windows。")
    startfile_external(uri)


class LauncherService:
    """构造、扫描与参数准备均零副作用；只有 `launch()` 会启动游戏。"""

    def __init__(
        self,
        game_root: Path,
        *,
        guard: ProcessGuard | None = None,
        runner: LaunchRunner | None = None,
        uri_opener: UriOpener | None = None,
        integrity_fn: Callable[[], ProcessIntegrity] | None = None,
    ) -> None:
        self.game_root = Path(game_root)
        self.guard = guard or ProcessGuard()
        self.runner = runner or _default_launch_runner
        self.uri_opener = uri_opener or _default_uri_opener
        self._integrity_fn = integrity_fn or get_process_integrity_level
        self._launch_lock = threading.RLock()
        self._active_process: ProcessHandle | None = None

    def preflight(
        self,
        mode: LaunchMode = "steam",
        *,
        extra_args: str | Sequence[str] = (),
        no_mods: bool = False,
        safe: bool = False,
    ) -> LaunchRequest:
        """只校验进程、权限、参数与目标，不启动游戏。"""
        with self._launch_lock:
            if isinstance(self.guard, ProcessGuard) and self.guard.monitor_game:
                status = self.guard.status()
                if status.running:
                    raise ProcessRunningError(status.process_name or "GoH", status.pid)
            else:
                self.guard.ensure_stopped()
            proc_integrity = self._integrity_fn()
            if os.name == "nt" and proc_integrity.is_low:
                fix_cmd = build_icacls_fix_command(self.game_root)
                raise LauncherError(
                    f"检测到工作台处于 Windows 低完整性模式（{proc_integrity.level}），"
                    "已拦截游戏启动以防触发“Steam 无法向其安装目录写入数据”或存档写失败。"
                    f"请将工作台迁至普通目录或清理权限标签后重启（参考命令：{fix_cmd}）。"
                )
            if self._active_process is not None:
                if self._active_process.poll() is None:
                    raise ProcessRunningError(
                        "Call to Arms - Gates of Hell",
                        self._active_process.pid,
                    )
                self._active_process = None
            arguments = list(_normalize_arguments(extra_args))
            self._append_flag(arguments, "-no_mods", no_mods)
            self._append_flag(arguments, "-safe", safe)
            if mode == "steam":
                return self._steam_request(tuple(arguments))
            if mode == "exe":
                return self._exe_request(tuple(arguments))
            raise LauncherError(f"未知启动模式：{mode}")

    def launch(
        self,
        mode: LaunchMode = "steam",
        *,
        extra_args: str | Sequence[str] = (),
        no_mods: bool = False,
        safe: bool = False,
    ) -> LaunchResult:
        """用户显式调用后才启动 Steam URI 或游戏可执行文件。"""
        with self._launch_lock:
            request = self.preflight(mode, extra_args=extra_args, no_mods=no_mods, safe=safe)
            if mode == "steam":
                logger.info("通过 Steam URI 启动游戏：%s", request.target)
                self.uri_opener(request.target)
                return LaunchResult(request=request)
            if mode == "exe":
                logger.info(
                    "直接启动游戏主程序：%s args=%s",
                    request.target,
                    request.arguments,
                )
                process = self.runner(
                    (request.target, *request.arguments),
                    cwd=request.working_directory,
                )
                self._active_process = self._as_process_handle(process)
                return LaunchResult(
                    request=request,
                    process_id=(
                        self._active_process.pid if self._active_process is not None else None
                    ),
                )
            raise LauncherError(f"未知启动模式：{mode}")

    def create_shortcut(
        self,
        preset_name: str,
        output_path: Path,
        workbench_executable: Path,
        *,
        icon_path: Path | None = None,
        overwrite: bool = False,
    ) -> ShortcutResult:
        """以固定 PowerShell 脚本和独立环境变量原子创建 `.lnk`。"""
        name = preset_name.strip()
        if not name:
            raise LauncherError("预设名称不能为空。")
        if any(ord(character) < 32 for character in name):
            raise LauncherError("预设名称不能包含控制字符。")
        target_executable = Path(workbench_executable)
        if not target_executable.is_file():
            raise LauncherError(f"工作台可执行文件不存在：{target_executable}")
        output = Path(output_path)
        if output.suffix.casefold() != ".lnk":
            raise LauncherError("快捷方式输出路径必须以 .lnk 结尾。")
        if output.exists() and not overwrite:
            raise ShortcutConflictError(
                f"快捷方式已存在：{output}。如确认替换，必须显式设置 overwrite=True。"
            )
        icon = Path(icon_path) if icon_path is not None else target_executable
        if not icon.is_file():
            raise LauncherError(f"快捷方式图标文件不存在：{icon}")

        assert_no_link_components(output.parent)
        output.parent.mkdir(parents=True, exist_ok=True)
        assert_no_link_components(output.parent)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".gohmw-",
            suffix=".lnk",
            dir=output.parent,
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            arguments = subprocess.list2cmdline(["--cli", "launch", "--preset", name])
            environment = dict(os.environ)
            environment.update(
                {
                    "GOHMM_SHORTCUT_OUTPUT": str(temporary),
                    "GOHMM_SHORTCUT_TARGET": str(target_executable.resolve()),
                    "GOHMM_SHORTCUT_ARGS": arguments,
                    "GOHMM_SHORTCUT_WORKDIR": str(target_executable.resolve().parent),
                    "GOHMM_SHORTCUT_ICON": str(icon.resolve()),
                }
            )
            self._run_powershell_shortcut(environment)
            if not temporary.is_file() or temporary.stat().st_size == 0:
                raise LauncherError("PowerShell 未生成有效快捷方式文件。")
            assert_no_link_components(output.parent)
            try:
                commit_temp_file(temporary, output, overwrite=overwrite)
            except FileExistsError as exc:
                raise ShortcutConflictError(
                    f"快捷方式生成期间出现同名文件：{output}。既有文件未改动。"
                ) from exc
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return ShortcutResult(
            output_path=output,
            target_path=target_executable.resolve(),
            arguments=arguments,
            icon_path=icon.resolve(),
        )

    @staticmethod
    def _run_powershell_shortcut(environment: Mapping[str, str]) -> None:
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            raise LauncherError("未找到 Windows PowerShell，无法生成 .lnk 快捷方式。")
        script = (
            _SHELL_LINK
            + """
public static class WorkbenchLink {
    public static void Save(string file, string exe, string args, string cwd, string icon) {
        var link = (IShellLinkW)new ShellLink();
        link.SetPath(exe);
        link.SetArguments(args);
        link.SetWorkingDirectory(cwd);
        link.SetIconLocation(icon, 0);
        link.SetDescription("GOH Mod Workbench preset launcher");
        ((IPersistFile)link).Save(file, true);
    }
}
'@
[WorkbenchLink]::Save($env:GOHMM_SHORTCUT_OUTPUT, $env:GOHMM_SHORTCUT_TARGET,
    $env:GOHMM_SHORTCUT_ARGS, $env:GOHMM_SHORTCUT_WORKDIR, $env:GOHMM_SHORTCUT_ICON)
"""
        )
        completed = run_external(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            executable=powershell,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=30,
            env=dict(environment),
            creationflags=_CREATE_NO_WINDOW,
        )
        if completed.returncode != 0:
            diagnostic = (completed.stderr or completed.stdout).decode(
                "utf-8",
                errors="replace",
            )
            raise LauncherError(
                f"PowerShell 创建快捷方式失败（退出码 {completed.returncode}）："
                f"{diagnostic.strip()}"
            )

    def _steam_request(self, arguments: tuple[str, ...]) -> LaunchRequest:
        if arguments:
            command_line = subprocess.list2cmdline(list(arguments))
            encoded = urllib.parse.quote(command_line, safe="-_.~/")
            # Valve issue #12264 and Lutris 一手实现均使用 run URI 携带参数。
            uri = f"steam://run/{STEAM_APP_ID}//{encoded}/"
        else:
            uri = f"steam://rungameid/{STEAM_APP_ID}"
        return LaunchRequest(
            mode="steam",
            target=uri,
            arguments=arguments,
            working_directory=None,
            steam_uri=uri,
        )

    def _exe_request(self, arguments: tuple[str, ...]) -> LaunchRequest:
        executable = self.game_root / "binaries" / "x64" / "call_to_arms.exe"
        if not executable.is_file():
            raise LauncherError(f"游戏主程序不存在：{executable}")
        return LaunchRequest(
            mode="exe",
            target=str(executable),
            arguments=arguments,
            working_directory=executable.parent,
            steam_uri=None,
        )

    @staticmethod
    def _append_flag(arguments: list[str], flag: str, enabled: bool) -> None:
        if enabled and flag.casefold() not in {argument.casefold() for argument in arguments}:
            arguments.append(flag)

    @staticmethod
    def _as_process_handle(value: object) -> ProcessHandle | None:
        poll = getattr(value, "poll", None)
        pid = getattr(value, "pid", None)
        if callable(poll) and isinstance(pid, int):
            if poll() is not None:
                return None
            return cast(ProcessHandle, value)
        return None


__all__ = [
    "LauncherError",
    "LauncherService",
    "ShortcutConflictError",
    "parse_windows_arguments",
]
