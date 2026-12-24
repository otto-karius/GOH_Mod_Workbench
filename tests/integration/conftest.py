"""独立构造历史场景，不读取个人目录、注册表或原版文件。"""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from pathlib import Path

import pytest
import vdf

from goh_mm.core.steam_discovery import SteamDiscovery


class _Registry:
    def __init__(self, steam: Path, documents: Path):
        self.values = {"SteamPath": str(steam), "Personal": str(documents)}

    def get_value(self, hive: str, subkey: str, value_name: str) -> str | None:
        return self.values.get(value_name) if hive == "HKCU" else None


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _packages(game: Path) -> list[tuple[str, int]]:
    names = [f"resource/r{i:02}.pak" for i in range(43)]
    names += [
        "resource/_dlc7.pak",
        "localizations/ch.pak",
        "localizations/ch_video.pak",
        "localizations/default.pak",
    ]
    order = []
    for i, name in enumerate(names):
        target = game / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "x") as archive:
            archive.writestr(f"set/item{i}.inc", b"{item}")
            if i in (0, 43):
                archive.writestr("interface/pages/main/logo.png", f"version-{i}")
        order.append((target.as_posix(), 1 + int(i in (0, 43))))
    _write(game / "resource/scatter.set", "{value 5}")
    return order


@pytest.fixture
def fake_install(tmp_path: Path) -> dict:
    steam = tmp_path / "steam"
    apps = steam / "steamapps"
    game = apps / "common" / "FakeGoH"
    ws = apps / "workshop" / "content" / "400750"
    documents = tmp_path / "personal"
    docs = documents / "my games" / "gates of hell"
    _write(
        apps / "libraryfolders.vdf",
        vdf.dumps({"libraryfolders": {"0": {"path": steam.as_posix(), "apps": {"400750": "1"}}}}),
    )
    _write(
        apps / "appmanifest_400750.acf",
        vdf.dumps(
            {
                "AppState": {
                    "installdir": "FakeGoH",
                    "buildid": "26734796",
                    "UserConfig": {"language": "schinese"},
                }
            }
        ),
    )
    _write(
        apps / "workshop/appworkshop_400750.acf",
        vdf.dumps(
            {
                "AppWorkshop": {
                    "WorkshopItemsInstalled": {"3843004374": {"size": "512", "manifest": "15"}},
                    "WorkshopItemDetails": {"3843004374": {"latest_manifest": "16"}},
                }
            }
        ),
    )
    _write(ws / "3843004374/mod.info", '{mod {name "Super Menu"}}')
    _write(game / "mods/fixture/mod.info", '{mod {name "Fixture"}}')
    profiles = []
    for i, profile in enumerate(("offline", "1000000001")):
        directory = docs / "profiles" / profile
        tokens = ["mod_3843004374:0"] if i else []
        block = '\t{mods\r\n\t\t"mod_3843004374:0"\r\n\t}\r\n' if i else ""
        options = (
            '{options\r\n\t{video {antialiasing "8x"}}\r\n'
            + block
            + '\t{keys {action "中文"}}\r\n}\r\n'
        )
        _write(directory / "options.set", options)
        os.utime(directory / "options.set", (1700000000 + i * 60,) * 2)
        _write(directory / "settings.set", '{settings {lastGameVersion "1.069.0"}}')
        profiles.append(
            dict(
                id=profile,
                tokens=tokens,
                options_sha256=hashlib.sha256(options.encode()).hexdigest(),
            )
        )
    saves = []
    for i in range(7):
        path = docs / "profiles/1000000001" / ("save" if i % 2 else "campaign") / f"s{i}.sav"
        path.parent.mkdir(exist_ok=True)
        token = "super_menu:0" if i % 2 else "mod_3843004374:0"
        status = (
            '{saveinfo {gameVersion "1.069.0"} {mapPoints { {name hq} }} {mods "' + token + '"}}'
        )
        with zipfile.ZipFile(path, "x") as archive:
            archive.writestr("status", status)
        saves.append(dict(path=path, status_excerpt=status))
    order = _packages(game)
    lines = ["CALL TO ARMS - GATES OF HELL - v1.069.0"]
    for i, (file, count) in enumerate(order):
        if i == 44:
            lines.append("STARTUP statistics")
        lines.append(f"Mount package {file} with {count} entries")
    lines.extend(
        ["Localization key redefinition 'fixture'", 'Enumerator : can\'t find "enumerator" bones']
    )
    _write(docs / "log/game.log", "\r\n".join(lines) + "\r\n")
    for i in range(5):
        _write(
            docs / f"log/minidumps/{i}.crash.mdmp.log",
            "***************** Exception *****************\n"
            "EXCEPTION_ACCESS_VIOLATION read at 0x1\n"
            "> gui:dialog:ku(load_dynamic_campaign)\n",
        )
    legacy = tmp_path / "legacy/config.json"
    _write(
        legacy,
        json.dumps(
            dict(
                game_path=str(game),
                workshop_path=str(ws),
                profile_path=str(docs / "profiles/1000000001/options.set"),
                language="zh_Hans",
                theme="auto",
                onboarding_seen=True,
                presets={"Fixture": ["super_menu"]},
            )
        ),
    )
    return dict(
        game_root=game,
        docs_root=docs,
        workshop_root=str(ws),
        profiles=profiles,
        saves=saves,
        legacy=legacy,
        discovery=SteamDiscovery(registry=_Registry(steam, documents), environ={}, home=tmp_path),
        mount_order=order,
        package_count=len(order),
        raw_entry_count=sum(n for _, n in order),
    )
