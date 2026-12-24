"""session use cases for the workbench."""

from __future__ import annotations

import threading
from dataclasses import replace

from goh_mm.application.state import (
    ActiveState,
    ActiveValidation,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GohMMError
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services.config_service import ConfigService
from goh_mm.services.launcher_service import LaunchRunner, UriOpener


class FacadeError(GohMMError):
    """门面无法完成调用方请求。"""


class FacadeProfileError(FacadeError):
    """指定 Profile 不存在或不可读取。"""


class FacadeSafetyError(FacadeError):
    """危险操作未通过安全边界。"""


class FacadeValidationError(FacadeError):
    """激活草稿存在阻止写入的问题。"""

    def __init__(self, validation: ActiveValidation) -> None:
        self.validation = validation
        detail = "；".join(issue.message for issue in validation.issues)
        super().__init__(f"激活草稿未通过校验：{detail}")


class StaleStateError(FacadeError):
    """调用方基于旧 revision 发起了修改。"""

    def __init__(self, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(f"应用状态已变化：期望 revision {expected}，当前为 {actual}。")


class WorkbenchSession:
    """Shared immutable state snapshots, revision checks and service bindings."""

    def __init__(
        self,
        app_paths: AppPaths,
        *,
        guard: ProcessGuard | None = None,
        discovery: SteamDiscovery | None = None,
        launcher_runner: LaunchRunner | None = None,
        launcher_uri_opener: UriOpener | None = None,
    ) -> None:
        self.app_paths = app_paths
        self.guard = guard or ProcessGuard(monitor_game=True)
        self.discovery = discovery or SteamDiscovery()
        self.launcher_runner = launcher_runner
        self.launcher_uri_opener = launcher_uri_opener
        self.config_service = ConfigService(app_paths.config_file)
        self._lock = threading.RLock()
        config = self.config_service.load()
        self._state = WorkbenchState(
            revision=0,
            config=config,
            catalogue=CatalogueState.empty(),
            active=ActiveState.empty(),
            index=IndexState.empty(),
            conflicts=ConflictState.empty(),
            presets=config.presets,
            issues=(),
            process_status=None,
            refreshed_at=None,
        )

    @property
    def state(self) -> WorkbenchState:
        """返回当前不可变状态快照。"""
        with self._lock:
            return self._state

    def _require_revision(self, expected_revision: int | None) -> int:
        with self._lock:
            actual = self._state.revision
            if expected_revision is not None and expected_revision != actual:
                raise StaleStateError(expected_revision, actual)
            return actual

    def _stale_conflicts(self, revision: int) -> ConflictState:
        state = self._state.conflicts
        if state.status == "not_analyzed":
            return state
        return replace(
            state,
            status="stale",
            revision=revision,
            stale=True,
        )
