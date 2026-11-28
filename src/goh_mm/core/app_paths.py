"""应用数据与便携数据目录解析。"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from goh_mm.core.constants import APP_DIR_NAME


@dataclass(frozen=True, slots=True)
class AppPaths:
    """应用所有持久化路径。"""

    data_dir: Path
    config_file: Path
    vfs_index_file: Path
    snapshots_dir: Path
    thumbs_cache_dir: Path
    logs_dir: Path
    portable: bool

    @classmethod
    def discover(
        cls,
        *,
        app_dir: Path | None = None,
        executable: Path | None = None,
        environ: Mapping[str, str] | None = None,
        portable_flag: Path | None = None,
        create: bool = False,
    ) -> AppPaths:
        """优先检测 `portable.flag`，否则使用 `%APPDATA%`。"""
        env = os.environ if environ is None else environ
        executable_path = executable or Path(sys.executable)
        app_directory = app_dir or executable_path.resolve().parent
        flag_path = portable_flag or app_directory / "portable.flag"

        if flag_path.is_file():
            data_dir = app_directory / "data"
            portable = True
        else:
            appdata = env.get("APPDATA")
            if appdata:
                data_dir = Path(appdata) / APP_DIR_NAME
            else:
                local_appdata = env.get("LOCALAPPDATA")
                if local_appdata:
                    data_dir = Path(local_appdata) / APP_DIR_NAME
                else:
                    data_dir = Path.home() / ".goh-mod-workbench"
            portable = False

        paths = cls(
            data_dir=data_dir,
            config_file=data_dir / "config.json",
            vfs_index_file=data_dir / "vfs_index.sqlite3",
            snapshots_dir=data_dir / "snapshots",
            thumbs_cache_dir=data_dir / "thumbs_cache",
            logs_dir=data_dir / "logs",
            portable=portable,
        )
        if create:
            paths.ensure_directories()
        return paths

    def ensure_directories(self) -> None:
        """创建应用需要的基础目录。"""
        for directory in (
            self.data_dir,
            self.snapshots_dir,
            self.thumbs_cache_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
