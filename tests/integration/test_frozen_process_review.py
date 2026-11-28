"""主独立检查冻结程序的外部进程隔离，真实 Win32 API 仅作用于测试进程。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from goh_mm.core import external_process


@pytest.mark.skipif(os.name != "nt", reason="真实 DLL 搜索目录检查仅适用于 Windows。")
def test_actual_windows_dll_directory_is_reset_only_for_spawn_and_restored_on_error(
    tmp_path: Path, monkeypatch
) -> None:
    """真正创建短 Python 子进程，观察创建瞬间 DLL 状态与子 PATH，而非只验假控制器。"""
    controller = external_process.WindowsDllDirectoryController()
    original_directory = controller.get()
    original_path = os.environ.get("PATH")
    bundle = tmp_path / "_internal"
    sibling = tmp_path / "_internal_external"
    bundle.mkdir()
    sibling.mkdir()
    environment = dict(os.environ)
    environment["PATH"] = os.pathsep.join(
        (str(bundle), str(bundle / "PySide6"), str(sibling), original_path or "")
    )
    original_environment = dict(environment)
    observed_during_spawn: list[str | None] = []
    actual_popen = subprocess.Popen

    def observe_spawn(*args, **kwargs):
        observed_during_spawn.append(controller.get())
        return actual_popen(*args, **kwargs)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(subprocess, "Popen", observe_spawn)
    child = Path(getattr(sys, "_base_executable", sys.executable))
    program = "import json,os; print(json.dumps({'path':os.environ['PATH']},ensure_ascii=False))"
    try:
        controller.set(str(bundle))
        completed = external_process.run_external(
            [str(child), "-I", "-X", "utf8", "-c", program],
            env=environment,
            capture_output=True,
            timeout=5,
            check=True,
        )
        payload = json.loads(completed.stdout.decode("utf-8"))
        child_paths = [os.path.normcase(value) for value in payload["path"].split(os.pathsep)]
        assert os.path.normcase(str(bundle)) not in child_paths
        assert os.path.normcase(str(bundle / "PySide6")) not in child_paths
        assert os.path.normcase(str(sibling)) in child_paths
        assert observed_during_spawn == [None]
        assert controller.get() == str(bundle)
        with pytest.raises(FileNotFoundError):
            external_process.popen_external([str(tmp_path / "missing-helper.exe")], env=environment)
        assert observed_during_spawn == [None, None]
        assert controller.get() == str(bundle)
        assert environment == original_environment
        assert os.environ.get("PATH") == original_path
    finally:
        controller.set(original_directory)
    assert controller.get() == original_directory
