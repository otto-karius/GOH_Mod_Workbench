"""PyInstaller 外部进程环境隔离测试。"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import goh_mm.core.external_process as external_process
from goh_mm.core.external_process import (
    child_process_environment,
    external_launch_environment,
    popen_external,
    run_external,
    startfile_external,
)
from goh_mm.services.launcher_service import LauncherService, _default_launch_runner
from goh_mm.services.mod_import_service import ModImportService


class _FakeDllController:
    def __init__(
        self,
        original: str | None = "C:/original-dll",
        *,
        fail_restore: bool = False,
    ) -> None:
        self.current = original
        self.calls: list[tuple[str, str | None]] = []
        self.fail_restore = fail_restore

    def get(self) -> str | None:
        self.calls.append(("get", self.current))
        return self.current

    def set(self, path: str | None) -> None:
        self.calls.append(("set", path))
        if path == "C:/original-dll" and self.fail_restore:
            raise OSError("restore failed")
        self.current = path


class _FakeProcess:
    def __init__(
        self,
        *,
        controller: _FakeDllController | None = None,
        output: tuple[bytes, bytes] = (b"out", b"err"),
        returncode: int = 0,
        timeout_once: bool = False,
    ) -> None:
        self.controller = controller
        self.output = output
        self.returncode = returncode
        self.timeout_once = timeout_once
        self.args: object = None
        self.kwargs: dict[str, object] = {}
        self.communicate_calls = 0
        self.killed = False

    def configure(self, args: object, kwargs: dict[str, object]) -> _FakeProcess:
        self.args = args
        self.kwargs = kwargs
        assert kwargs["shell"] is False
        if self.controller is not None:
            assert self.controller.current is None
        return self

    def communicate(
        self,
        _input: bytes | str | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[bytes, bytes]:
        del timeout
        self.communicate_calls += 1
        if self.controller is not None:
            assert self.controller.current == "C:/original-dll"
        if self.timeout_once and self.communicate_calls == 1:
            raise subprocess.TimeoutExpired(self.args, 0.1)
        return self.output

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode


class _StreamProcess(_FakeProcess):
    def __init__(self) -> None:
        super().__init__(output=(b"", b""))
        self.stdout = io.BytesIO(b"x")


def test_non_frozen_environment_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通源码运行不复制、清理或修改调用方环境。"""
    anchor = tmp_path / "_MEIPASS"
    environment = {"Path": os.pathsep.join((str(anchor), "C:/Windows"))}
    controller = _FakeDllController()
    monkeypatch.setattr(
        external_process,
        "WindowsDllDirectoryController",
        lambda: controller,
    )

    with external_launch_environment(
        environment,
        frozen=False,
        meipass=anchor,
        windows=True,
        dll_controller=controller,
    ) as child:
        assert child is environment
    assert controller.calls == []
    assert environment == {"Path": os.pathsep.join((str(anchor), "C:/Windows"))}


def test_frozen_environment_strips_only_meipass_path_entries(tmp_path: Path) -> None:
    """冻结子环境删除 MEIPASS 及其子路径，保留相似前缀和调用方原环境。"""
    anchor = tmp_path / "bundle"
    similar = tmp_path / "bundle-extra"
    normal = tmp_path / "tools"
    environment = {
        "Path": os.pathsep.join(
            (
                str(anchor),
                str(anchor / "sub"),
                str(similar),
                "",
                str(normal),
            )
        ),
        "KEEP": "value",
    }
    original = dict(environment)

    child = child_process_environment(
        environment,
        frozen=True,
        meipass=anchor,
    )

    assert child is not environment
    assert environment == original
    assert child is not None
    assert tuple(child["Path"].split(os.pathsep)) == (
        str(similar),
        "",
        str(normal),
    )


def test_frozen_launch_resets_and_restores_dll_directory(tmp_path: Path) -> None:
    """冻结进程在创建窗口清除 DLL 目录，并在异常退出时恢复原值。"""
    controller = _FakeDllController()

    def fail_body() -> None:
        assert controller.current is None
        raise RuntimeError("body failure")

    with (
        pytest.raises(RuntimeError, match="body failure"),
        external_launch_environment(
            {"PATH": str(tmp_path)},
            frozen=True,
            meipass=tmp_path / "bundle",
            windows=True,
            dll_controller=controller,
        ),
    ):
        fail_body()

    assert controller.calls == [
        ("get", "C:/original-dll"),
        ("set", None),
        ("set", "C:/original-dll"),
    ]
    assert controller.current == "C:/original-dll"


def test_restore_failure_does_not_mask_body_exception(tmp_path: Path) -> None:
    """DLL 恢复失败作为附加说明，原业务异常仍向外传播。"""
    controller = _FakeDllController(fail_restore=True)
    with (
        pytest.raises(RuntimeError, match="body failure") as captured,
        external_launch_environment(
            frozen=True,
            meipass=tmp_path / "bundle",
            windows=True,
            dll_controller=controller,
        ),
    ):
        raise RuntimeError("body failure")
    assert any("恢复 DLL 搜索目录失败" in note for note in captured.value.__notes__)


def test_popen_uses_short_dll_window_and_sanitized_child_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Popen 仅在构造时看到空 DLL 目录，返回后父目录已经恢复。"""
    anchor = tmp_path / "bundle"
    controller = _FakeDllController()
    process = _FakeProcess(controller=controller)
    recorded_popen: list[_FakeProcess] = []

    def fake_popen(_args: object, **kwargs: object) -> _FakeProcess:
        recorded_popen.append(process.configure(_args, kwargs))
        return process

    monkeypatch.setattr(external_process, "is_frozen_application", lambda: True)
    monkeypatch.setattr(sys, "_MEIPASS", str(anchor), raising=False)
    monkeypatch.setattr(
        external_process,
        "WindowsDllDirectoryController",
        lambda: controller,
    )
    monkeypatch.setattr(external_process.subprocess, "Popen", fake_popen)

    returned = popen_external(
        ("tool.exe", "--version"),
        env={"Path": os.pathsep.join((str(anchor), "C:/Windows"))},
        creationflags=123,
    )

    assert returned is process
    assert controller.current == "C:/original-dll"
    assert recorded_popen[0].kwargs["env"] == {"Path": "C:/Windows"}
    assert recorded_popen[0].kwargs["creationflags"] == 123


def test_run_waits_after_dll_environment_is_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """communicate 在锁和 DLL 改动窗口外执行，并保留 capture/check 语义。"""
    controller = _FakeDllController()
    process = _FakeProcess(controller=controller)

    def fake_popen(args: object, **kwargs: object) -> _FakeProcess:
        return process.configure(args, kwargs)

    monkeypatch.setattr(external_process, "is_frozen_application", lambda: True)
    monkeypatch.setattr(
        external_process,
        "WindowsDllDirectoryController",
        lambda: controller,
    )
    monkeypatch.setattr(external_process.subprocess, "Popen", fake_popen)

    completed = run_external(
        ("tool.exe", "--check"),
        capture_output=True,
        timeout=30,
    )

    assert completed.args == ("tool.exe", "--check")
    assert completed.returncode == 0
    assert completed.stdout == b"out"
    assert completed.stderr == b"err"
    assert process.kwargs["stdout"] is subprocess.PIPE
    assert process.kwargs["stderr"] is subprocess.PIPE
    assert controller.current == "C:/original-dll"


def test_run_helpers_reject_shell_check_failure_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """禁止 shell；check 失败抛 CalledProcessError；超时会终止子进程。"""
    shell_enabled = True
    with pytest.raises(ValueError, match="shell=True"):
        popen_external(("tool.exe",), shell=shell_enabled)

    failed = _FakeProcess(returncode=3)
    monkeypatch.setattr(
        external_process.subprocess,
        "Popen",
        lambda args, **kwargs: failed.configure(args, kwargs),
    )
    with pytest.raises(subprocess.CalledProcessError) as captured:
        run_external(("tool.exe",), check=True)
    assert captured.value.returncode == 3

    timed_out = _FakeProcess(timeout_once=True)
    monkeypatch.setattr(
        external_process.subprocess,
        "Popen",
        lambda args, **kwargs: timed_out.configure(args, kwargs),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_external(("tool.exe",), timeout=0.1)
    assert timed_out.killed


def test_run_external_pipes_actual_bytes_and_text_input() -> None:
    """input 自动配置 stdin=PIPE，并支持真实 bytes/text 子进程往返。"""
    bytes_result = run_external(
        (
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
        ),
        input=b"bytes-input",
        capture_output=True,
        timeout=10,
    )
    text_result = run_external(
        (
            sys.executable,
            "-c",
            "import sys; sys.stdout.write(sys.stdin.read())",
        ),
        input="中文 text input\n",
        capture_output=True,
        timeout=10,
        text=True,
        encoding="utf-8",
    )

    assert bytes_result.returncode == 0
    assert bytes_result.stdout == b"bytes-input"
    assert text_result.returncode == 0
    assert text_result.stdout == "中文 text input\n"


def test_run_external_rejects_input_with_explicit_stdin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """input 与显式 stdin 同时出现时在启动前报标准 ValueError。"""
    launched: list[object] = []
    monkeypatch.setattr(
        external_process.subprocess,
        "Popen",
        lambda args, **kwargs: launched.append((args, kwargs)),
    )
    with pytest.raises(ValueError, match="stdin"):
        run_external(
            ("tool.exe",),
            input=b"data",
            stdin=subprocess.PIPE,
        )
    assert launched == []


def test_process_lock_serializes_dll_mutation_windows() -> None:
    """进程级 RLock 防止并发外部启动交错清除/恢复 DLL 目录。"""
    controller = _FakeDllController()
    entered_first = threading.Event()
    release_first = threading.Event()
    attempting_second = threading.Event()
    entered_second = threading.Event()

    def first() -> None:
        with external_launch_environment(
            frozen=True,
            windows=True,
            dll_controller=controller,
        ):
            entered_first.set()
            assert release_first.wait(2)

    def second() -> None:
        assert entered_first.wait(2)
        attempting_second.set()
        with external_launch_environment(
            frozen=True,
            windows=True,
            dll_controller=controller,
        ):
            entered_second.set()

    first_thread = threading.Thread(target=first)
    second_thread = threading.Thread(target=second)
    first_thread.start()
    second_thread.start()
    try:
        assert attempting_second.wait(2)
        assert not entered_second.wait(0.2)
    finally:
        release_first.set()
    first_thread.join(2)
    second_thread.join(2)
    assert entered_second.is_set()
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()


def test_startfile_runs_inside_short_dll_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ShellExecute 调用仅在 DLL 清除窗口内执行。"""
    controller = _FakeDllController()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(external_process, "is_frozen_application", lambda: True)
    monkeypatch.setattr(
        external_process,
        "WindowsDllDirectoryController",
        lambda: controller,
    )
    monkeypatch.setattr(
        external_process.os,
        "startfile",
        lambda *args: calls.append(args),
        raising=False,
    )

    startfile_external("steam://example")

    assert calls == [("steam://example",)]
    assert controller.current == "C:/original-dll"


def test_services_route_external_tools_through_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外部工具实际调用均经过统一外部进程入口。"""
    import goh_mm.services.launcher_service as launcher_module
    import goh_mm.services.mod_import_service as import_module

    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def fake_run(args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(("run", tuple(args) if not isinstance(args, str) else (args,), kwargs))
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def fake_popen(args: object, **kwargs: object) -> _FakeProcess:
        calls.append(
            (
                "popen",
                tuple(args) if not isinstance(args, str) else (args,),
                kwargs,
            )
        )
        return _StreamProcess()

    monkeypatch.setattr(import_module, "run_external", fake_run)
    monkeypatch.setattr(import_module, "popen_external", fake_popen)
    monkeypatch.setattr(launcher_module, "run_external", fake_run)
    monkeypatch.setattr(launcher_module, "popen_external", fake_popen)

    importer = ModImportService(tmp_path / "game", tmp_path / "backup")
    importer._run_listing_command(("7z.exe", "l", "fixture.rar"))
    target_path = tmp_path / "streamed.bin"
    backend = import_module._RarBackend("7z", Path("7z.exe"))
    budget = import_module._WriteBudget(1, 10)
    with target_path.open("w+b") as target:
        importer._stream_rar_member(
            tmp_path / "fixture.rar",
            "streamed.bin",
            backend,
            target,
            budget,
            expected_size=1,
        )
    _default_launch_runner(("game.exe", "-safe"), cwd=tmp_path)
    monkeypatch.setattr(
        launcher_module.shutil,
        "which",
        lambda _name: "powershell.exe",
    )
    LauncherService._run_powershell_shortcut({"GOHMM_SHORTCUT_OUTPUT": "x.lnk"})

    assert [call[0] for call in calls] == ["run", "popen", "popen", "run"]
    assert target_path.read_bytes() == b"x"
    assert all(call[2]["shell"] is False for call in calls if call[0] == "popen")
