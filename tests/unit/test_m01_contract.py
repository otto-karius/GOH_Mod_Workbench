"""M01 契约基线。全部进程与命令操作均使用替身。"""

from types import SimpleNamespace

import psutil
import pytest

from goh_mm.cli.main import main
from goh_mm.core.exceptions import ProcessRunningError
from goh_mm.core.process_guard import ProcessGuard


@pytest.mark.parametrize("name", ["CALL_TO_ARMS.EXE", "Call_To_Arms_Ed.exe"])
def test_guard_does_not_miss_later_game_after_incomplete_records(monkeypatch, name):
    class Vanished:
        @property
        def info(self):
            raise psutil.NoSuchProcess(1)

    processes = [
        Vanished(),
        SimpleNamespace(info={"name": None, "pid": 2}),
        SimpleNamespace(info={"name": "other.exe", "pid": 3}),
        SimpleNamespace(info={"name": name, "pid": 4}),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda attrs: iter(processes))
    guard = ProcessGuard()
    assert guard.is_running()
    assert guard.status().pid == 4
    with pytest.raises(ProcessRunningError):
        guard.ensure_stopped()


@pytest.mark.parametrize(
    ("error", "code"),
    [(OSError("fixture"), 2), (ValueError("fixture"), 2), (RuntimeError("fixture"), 1)],
)
def test_cli_failure_codes_are_exact(error, code, capsys):
    def broken():
        raise error

    assert main(["--cli", "status", "--json"], facade_factory=broken) == code
    result = capsys.readouterr()
    assert not result.out
    assert "fixture" in result.err
    assert "Traceback" not in result.err
    assert main(["launch"], facade_factory=broken) == 2


def test_packaged_verifier_refuses_non_sandbox_paths(tmp_path, monkeypatch, capsys):
    import runpy
    import sys
    from pathlib import Path

    verifier = Path(__file__).resolve().parents[2] / "scripts/verify_packaged_release.py"
    args = [
        str(verifier),
        "--bundle",
        str(tmp_path / "bundle"),
        "--sandbox",
        str(tmp_path / "run"),
        "--evidence",
        str(tmp_path / "out"),
    ]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(verifier), run_name="__main__")
    assert stopped.value.code == 2
    assert "验收临时目录" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())
