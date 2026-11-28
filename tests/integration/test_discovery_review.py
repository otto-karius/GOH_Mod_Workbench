"""主 Agent 独立核对探测的后备路径与多库选择行为。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from goh_mm.core.steam_discovery import SteamDiscovery


def test_real_version_log_fallback_finds_the_actual_header(
    real_environment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """无法读取 exe 版本时，真实日志的标准版本头仍应可用。"""
    game = Path(real_environment["game_root"])
    docs = Path(real_environment["docs_root"])
    raw = (docs / "log" / "game.log").read_bytes()
    match = re.search(rb"GATES OF HELL - v(\d+\.\d+(?:\.\d+)?)", raw)
    assert match is not None
    monkeypatch.setattr(
        SteamDiscovery, "_read_windows_file_version", staticmethod(lambda _path: None)
    )
    assert SteamDiscovery().discover_game_version(game, docs) == match.group(1).decode("ascii")


def test_multi_library_discovery_prefers_the_library_that_declares_the_app(tmp_path: Path) -> None:
    """根库残留旧 ACF 时，应优先选择 VDF apps 明确登记了 400750 的实际库。"""
    steam = tmp_path / "steam"
    active_library = tmp_path / "active-library"
    for library in (steam, active_library):
        (library / "steamapps" / "common" / "GOH").mkdir(parents=True)
        (library / "steamapps" / "appmanifest_400750.acf").write_text(
            '"AppState"\n{\n"appid" "400750"\n"installdir" "GOH"\n"buildid" "1"\n}\n',
            encoding="utf-8",
        )
    escaped_library = active_library.as_posix()
    escaped_steam = steam.as_posix()
    (steam / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n'
        f'"0"\n{{\n"path" "{escaped_steam}"\n"apps"\n{{\n}}\n}}\n'
        f'"1"\n{{\n"path" "{escaped_library}"\n"apps"\n{{\n"400750" "1"\n}}\n}}\n'
        "}\n",
        encoding="utf-8",
    )
    selected, manifest = SteamDiscovery().find_library_for_app(steam)
    assert selected == active_library.resolve()
    assert manifest == active_library / "steamapps" / "appmanifest_400750.acf"
