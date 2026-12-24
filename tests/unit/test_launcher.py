"""显式游戏启动、Windows 参数和快捷方式安全测试。"""

from __future__ import annotations

import os
import subprocess
import urllib.parse
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from goh_mm.core.exceptions import ProcessRunningError
from goh_mm.services.launcher_service import (
    _SHELL_LINK,
    LauncherError,
    LauncherService,
    ShortcutConflictError,
    parse_windows_arguments,
)


class _Guard:
    def __init__(self, running: bool = False) -> None:
        self.running = running
        self.calls = 0

    def ensure_stopped(self) -> None:
        self.calls += 1
        if self.running:
            raise ProcessRunningError("call_to_arms.exe", 1111)


class _PendingProcess:
    def __init__(self, pid: int = 2468) -> None:
        self.pid = pid
        self.poll_count = 0

    def poll(self) -> None:
        self.poll_count += 1
        return None


def test_constructor_does_not_scan_or_launch(tmp_path: Path) -> None:
    """构造 LauncherService 不访问可执行文件，也不调用任何启动注入点。"""
    calls: list[object] = []
    service = LauncherService(
        tmp_path / "missing_game",
        guard=_Guard(),
        runner=lambda *args, **kwargs: calls.append((args, kwargs)),
        uri_opener=lambda uri: calls.append(uri),
    )

    assert service.game_root == tmp_path / "missing_game"
    assert calls == []


def test_steam_launch_is_explicit_and_uses_safe_encoded_uri(tmp_path: Path) -> None:
    """Steam 模式仅显式调用 URI opener，参数编码且不运行直启 runner。"""
    opened: list[str] = []
    direct: list[object] = []
    service = LauncherService(
        tmp_path / "game",
        guard=_Guard(),
        runner=lambda *args, **kwargs: direct.append((args, kwargs)),
        uri_opener=opened.append,
    )

    result = service.launch(
        "steam",
        extra_args=r'--name "A & B" --literal $HOME 中文',
        no_mods=True,
        safe=True,
    )

    assert len(opened) == 1
    assert direct == []
    prefix = "steam://run/400750//"
    assert opened[0].startswith(prefix)
    assert opened[0].endswith("/")
    decoded = urllib.parse.unquote(opened[0][len(prefix) : -1])
    assert subprocess.list2cmdline(list(result.request.arguments)) == decoded
    assert result.request.arguments[-2:] == ("-no_mods", "-safe")


def test_steam_without_arguments_keeps_rungameid_uri(tmp_path: Path) -> None:
    """无参数启动继续使用 Valve 的 rungameid 协议。"""
    opened: list[str] = []
    service = LauncherService(
        tmp_path / "game",
        guard=_Guard(),
        uri_opener=opened.append,
    )

    result = service.launch("steam")

    assert result.request.target == "steam://rungameid/400750"
    assert opened == ["steam://rungameid/400750"]


def test_direct_launch_passes_argument_list_and_no_shell(tmp_path: Path) -> None:
    """直启使用可执行文件列表、工作目录与 Popen 风格参数，不拼 shell 文本。"""
    executable = tmp_path / "game" / "binaries" / "x64" / "call_to_arms.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    calls: list[tuple[tuple[str, ...], Path | None]] = []
    process = _PendingProcess()

    def runner(argv: tuple[str, ...], *, cwd: Path | None) -> _PendingProcess:
        calls.append((argv, cwd))
        return process

    service = LauncherService(tmp_path / "game", guard=_Guard(), runner=runner)
    result = service.launch(
        "exe",
        extra_args=("--fixture", "value with spaces"),
        no_mods=True,
    )

    assert len(calls) == 1
    argv, cwd = calls[0]
    assert argv == (
        str(executable),
        "--fixture",
        "value with spaces",
        "-no_mods",
    )
    assert cwd == executable.parent
    assert result.process_id == process.pid


def test_running_process_rejects_repeated_launch(tmp_path: Path) -> None:
    """同一服务已持有运行中进程时，第二次显式启动被拒绝。"""
    executable = tmp_path / "game" / "binaries" / "x64" / "call_to_arms.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture")
    calls = 0

    def runner(argv: tuple[str, ...], *, cwd: Path | None) -> _PendingProcess:
        nonlocal calls
        calls += 1
        return _PendingProcess()

    service = LauncherService(tmp_path / "game", guard=_Guard(), runner=runner)
    service.launch("exe")

    with pytest.raises(ProcessRunningError):
        service.launch("exe")

    assert calls == 1


def test_process_guard_rejects_before_any_opener(tmp_path: Path) -> None:
    """外部进程锁命中时不会调用 URI opener 或 runner。"""
    opened: list[str] = []
    service = LauncherService(
        tmp_path / "game",
        guard=_Guard(running=True),
        uri_opener=opened.append,
    )

    with pytest.raises(ProcessRunningError):
        service.launch("steam")

    assert opened == []


def test_windows_argument_parser_handles_quotes_spaces_and_backslashes() -> None:
    """Windows 参数解析保留空格参数、路径反斜杠与转义引号。"""
    parsed = parse_windows_arguments(r'--name "A B" --path C:\Folder\file --literal \"quoted\"')

    assert parsed == (
        "--name",
        "A B",
        "--path",
        r"C:\Folder\file",
        "--literal",
        '"quoted"',
    )


def test_launch_arguments_reject_control_injection(tmp_path: Path) -> None:
    """NUL、CR 与 LF 出现在参数中时在调用执行器前拒绝。"""
    opened: list[str] = []
    service = LauncherService(
        tmp_path / "game",
        guard=_Guard(),
        uri_opener=opened.append,
    )

    with pytest.raises(ValueError, match="控制字符"):
        service.launch("steam", extra_args=("safe", "bad\nvalue"))

    assert opened == []


@pytest.mark.skipif(os.name != "nt", reason="Windows .lnk 验证仅在 Windows 运行")
def test_shortcut_creates_tmp_lnk_without_powershell_injection(tmp_path: Path) -> None:
    """特殊预设名通过环境变量传值，实际 LNK 参数仍保持单参数边界。"""
    workbench = tmp_path / "工具 Workbench App.exe"
    workbench.write_bytes(b"fixture")
    output = tmp_path / "快捷方式 & $literal'.lnk"
    preset = '中文征服 预设 "quoted" & $env:SECRET \' ; Write-Host injected'
    service = LauncherService(tmp_path / "game", guard=_Guard())

    result = service.create_shortcut(preset, output, workbench)

    assert output.is_file()
    target, arguments, icon = _read_shortcut(output)
    assert target == str(workbench.resolve())
    assert parse_windows_arguments(arguments) == (
        "--cli",
        "launch",
        "--preset",
        preset,
    )
    assert icon.startswith(str(workbench.resolve()))
    assert result.output_path == output


def test_shortcut_failure_does_not_damage_existing_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """辅助 PowerShell 失败时既有 .lnk 内容保持字节不变。"""
    workbench = tmp_path / "Workbench App.exe"
    workbench.write_bytes(b"fixture")
    output = tmp_path / "existing.lnk"
    output.write_bytes(b"keep-existing")
    service = LauncherService(tmp_path / "game", guard=_Guard())

    def fail(_environment: object) -> None:
        raise OSError("fixture PowerShell failure")

    monkeypatch.setattr(service, "_run_powershell_shortcut", fail)
    with pytest.raises(OSError, match="fixture PowerShell failure"):
        service.create_shortcut("Preset", output, workbench, overwrite=True)

    assert output.read_bytes() == b"keep-existing"


def test_existing_shortcut_requires_explicit_overwrite(tmp_path: Path) -> None:
    """默认不替换已有快捷方式。"""
    workbench = tmp_path / "Workbench App.exe"
    workbench.write_bytes(b"fixture")
    output = tmp_path / "existing.lnk"
    output.write_bytes(b"keep")
    service = LauncherService(tmp_path / "game", guard=_Guard())

    with pytest.raises(ShortcutConflictError):
        service.create_shortcut("Preset", output, workbench)

    assert output.read_bytes() == b"keep"


def test_shortcut_requires_lnk_suffix(tmp_path: Path) -> None:
    """快捷方式输出扩展名不合法时不调用 PowerShell。"""
    workbench = tmp_path / "Workbench App.exe"
    workbench.write_bytes(b"fixture")
    service = LauncherService(tmp_path / "game", guard=_Guard())

    with pytest.raises(LauncherError, match=r"\.lnk"):
        service.create_shortcut("Preset", tmp_path / "output.txt", workbench)


def test_launch_result_model_is_frozen(tmp_path: Path) -> None:
    """启动请求和结果不能被原地修改。"""
    service = LauncherService(
        tmp_path / "game",
        guard=_Guard(),
        uri_opener=lambda _uri: None,
    )
    result = service.launch("steam")

    with pytest.raises(FrozenInstanceError):
        result.request.mode = "exe"  # type: ignore[misc]


def _read_shortcut(path: Path) -> tuple[str, str, str]:
    """通过固定 PowerShell 脚本只读回显 tmp_path 中测试 LNK 的三个字段。"""
    powershell = shutil_which_powershell()
    script = (
        _SHELL_LINK
        + """
public static class LinkReader {
    public static void Read(string file) {
        var link = (IShellLinkW)new ShellLink();
        ((IPersistFile)link).Load(file, 0);
        var buffer = new StringBuilder(32768);
        link.GetPath(buffer, buffer.Capacity, IntPtr.Zero, 0);
        Console.WriteLine("TARGET=" + buffer);
        link.GetArguments(buffer, buffer.Capacity);
        Console.WriteLine("ARGS=" + buffer);
        int index;
        link.GetIconLocation(buffer, buffer.Capacity, out index);
        Console.WriteLine("ICON=" + buffer);
    }
}
'@
[Console]::OutputEncoding = [Text.UTF8Encoding]::new()
[LinkReader]::Read($env:GOHMM_VERIFY_LNK)
"""
    )
    environment = dict(os.environ)
    environment["GOHMM_VERIFY_LNK"] = str(path)
    completed = subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ],
        executable=powershell,
        check=True,
        capture_output=True,
        env=environment,
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
    )
    values: dict[str, str] = {}
    for line in completed.stdout.decode("utf-8-sig").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    return values["TARGET"], values["ARGS"], values["ICON"]


def shutil_which_powershell() -> str:
    """查找 PowerShell，不执行游戏或 Steam。"""
    import shutil

    executable = shutil.which("powershell.exe") or shutil.which("powershell")
    assert executable is not None
    return executable
