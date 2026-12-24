"""GoH 主程序与编辑器进程存活检测。"""

from __future__ import annotations

from collections.abc import Callable, Iterable

import psutil

from goh_mm.core.constants import GAME_PROCESS_NAMES
from goh_mm.core.exceptions import ProcessRunningError
from goh_mm.core.models import ProcessStatus

ProcessProbe = Callable[[], Iterable[tuple[int, str]]]


def _default_process_probe() -> Iterable[tuple[int, str]]:
    for process in psutil.process_iter(["pid", "name"]):
        try:
            name = process.info.get("name")
            pid = process.info.get("pid")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if isinstance(name, str) and isinstance(pid, int):
            yield pid, name


class MonitoredGame(ProcessStatus):
    """Game is visible to status and launch checks, but does not veto writes."""

    @property
    def blocks_writes(self) -> bool:
        return False


class ProcessGuard:
    """检测游戏进程并可注入探针以便隔离测试。"""

    def __init__(
        self,
        *,
        monitor_game: bool = False,
        process_probe: ProcessProbe | None = None,
        process_names: tuple[str, ...] = GAME_PROCESS_NAMES,
    ) -> None:
        self.monitor_game = monitor_game
        self._process_probe = process_probe or _default_process_probe
        self._process_names = frozenset(name.casefold() for name in process_names)

    def status(self) -> ProcessStatus:
        """返回首个命中的游戏或编辑器进程。"""
        game = None
        for pid, raw_name in self._process_probe():
            name = raw_name.casefold()
            if name in self._process_names:
                if self.monitor_game and name == "call_to_arms.exe":
                    game = MonitoredGame(True, raw_name, pid)
                    continue
                return ProcessStatus(running=True, process_name=raw_name, pid=pid)
        return game or ProcessStatus(running=False)

    def is_running(self) -> bool:
        """是否存在受保护游戏进程。"""
        return self.status().running

    def ensure_stopped(self) -> None:
        """执行当前进程策略，编辑器始终阻止写入。"""
        status = self.status()
        if status.blocks_writes:
            raise ProcessRunningError(status.process_name or "游戏进程", status.pid)
