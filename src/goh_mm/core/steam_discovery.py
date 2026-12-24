"""Steam 注册表、VDF、ACF、用户文档、Profile 与工坊元数据探测。"""

from __future__ import annotations

import ctypes
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, cast

import vdf

from goh_mm.core.constants import STEAM_APP_ID, STEAM_LANGUAGE_TO_GAME_DIRECTORY
from goh_mm.core.exceptions import GemEncodingError, GemParseError, SteamDiscoveryError
from goh_mm.core.fs_utils import iter_decoded_lines
from goh_mm.core.gem_parser import parse_settings_game_version
from goh_mm.core.models import (
    ProfileInfo,
    SteamDiscoveryResult,
    SteamManifestInfo,
    WorkshopMeta,
)

_VERSION_PATTERN = re.compile(r"\bv(\d+\.\d+(?:\.\d+)?)\b", re.IGNORECASE)
_MAX_LOG_HEADER_BYTES = 64 * 1024
_MAX_LOG_HEADER_LINES = 256


class RegistryReader(Protocol):
    """跨平台可注入的注册表读取接口。"""

    def get_value(self, hive: str, subkey: str, value_name: str) -> str | None:
        """读取字符串值。"""


class WindowsRegistryReader:
    """使用 `winreg` 读取 HKCU/HKLM 字符串。"""

    def get_value(self, hive: str, subkey: str, value_name: str) -> str | None:
        if os.name != "nt":
            return None
        import winreg

        root = {
            "HKCU": winreg.HKEY_CURRENT_USER,
            "HKLM": winreg.HKEY_LOCAL_MACHINE,
        }.get(hive.upper())
        if root is None:
            return None
        try:
            with winreg.OpenKey(root, subkey) as key:
                value, _ = winreg.QueryValueEx(key, value_name)
        except OSError:
            return None
        return str(value) if value not in (None, "") else None


def _casefold_value(mapping: Mapping[str, Any], key: str) -> Any:
    folded = key.casefold()
    for candidate, value in mapping.items():
        if str(candidate).casefold() == folded:
            return value
    return None


def _load_vdf(path: Path) -> Mapping[str, Any]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            parsed = vdf.parse(stream, mapper=dict)
    except (OSError, SyntaxError, ValueError) as exc:
        raise SteamDiscoveryError(f"无法解析 Valve 数据文件 {path}：{exc}") from exc
    if not isinstance(parsed, Mapping):
        raise SteamDiscoveryError(f"Valve 数据文件根节点非法：{path}")
    return cast(Mapping[str, Any], parsed)


def _to_int(value: Any) -> int:
    if isinstance(value, int):
        return value
    text = str(value or "").split(",", maxsplit=1)[0].strip()
    try:
        return int(text)
    except ValueError:
        return 0


def _expand_environment_path(value: str, environ: Mapping[str, str]) -> Path:
    expanded = value
    for name, replacement in environ.items():
        expanded = expanded.replace(f"%{name}%", replacement)
        expanded = expanded.replace(f"${{{name}}}", replacement)
    expanded = os.path.expandvars(os.path.expanduser(expanded))
    return Path(expanded)


def _clean_vdf_value(value: Any) -> str:
    return str(value).strip().strip('"')


class SteamDiscovery:
    """在 Windows 或注入文件系统下探测 GoH 与本机 Profiles。"""

    def __init__(
        self,
        *,
        registry: RegistryReader | None = None,
        environ: Mapping[str, str] | None = None,
        home: Path | None = None,
    ) -> None:
        self.registry = registry or WindowsRegistryReader()
        self.environ = dict(os.environ if environ is None else environ)
        self.home = home or Path(self.environ.get("USERPROFILE", Path.home()))

    def discover(self) -> SteamDiscoveryResult:
        """执行完整只读探测并返回不可变结果。"""
        steam_root = self.discover_steam_root()
        library_root, manifest_path = self.find_library_for_app(steam_root)
        manifest = self.parse_app_manifest(manifest_path)
        docs_root = self.discover_goh_documents()
        login_nicknames = self.discover_steam_nicknames(steam_root)
        most_recent_steam32 = self.discover_most_recent_steam32(steam_root)
        profiles = self.discover_profiles(docs_root, login_nicknames)
        active_profile = max(
            profiles,
            key=lambda item: (
                item.modified_at,
                1 if most_recent_steam32 and item.profile_id == most_recent_steam32 else 0,
            ),
            default=None,
        )
        game_version = active_profile.game_version if active_profile else None
        if game_version is None:
            game_version = next(
                (
                    profile.game_version
                    for profile in sorted(
                        profiles,
                        key=lambda item: item.modified_at,
                        reverse=True,
                    )
                    if profile.game_version is not None
                ),
                None,
            )
        if game_version is None:
            game_version = self.discover_game_version(manifest.install_dir, docs_root)
        workshop_path = library_root / "steamapps" / "workshop" / "content" / STEAM_APP_ID
        try:
            workshop_items = self.parse_workshop_metadata(library_root / "steamapps" / "workshop")
        except SteamDiscoveryError as error:
            import logging

            logging.getLogger(__name__).warning("Workshop metadata unavailable: %s", error)
            workshop_items = ()
        normalized_language = manifest.language.casefold()
        language_directory = STEAM_LANGUAGE_TO_GAME_DIRECTORY.get(normalized_language, "default")
        return SteamDiscoveryResult(
            steam_root=steam_root,
            library_root=library_root,
            game_root=manifest.install_dir,
            docs_root=docs_root,
            workshop_path=workshop_path,
            manifest=manifest,
            profiles=profiles,
            active_profile_id=active_profile.profile_id if active_profile else None,
            game_version=game_version,
            game_language_directory=language_directory,
            workshop_items=workshop_items,
        )

    def discover_steam_root(self) -> Path:
        """按 HKCU、SteamExe、HKLM 的顺序探测 Steam 根目录。"""
        candidates: list[str] = []
        steam_path = self.registry.get_value("HKCU", r"Software\Valve\Steam", "SteamPath")
        steam_exe = self.registry.get_value("HKCU", r"Software\Valve\Steam", "SteamExe")
        install_path = self.registry.get_value(
            "HKLM",
            r"SOFTWARE\WOW6432Node\Valve\Steam",
            "InstallPath",
        )
        if steam_path:
            candidates.append(steam_path)
        if steam_exe:
            candidates.append(str(Path(steam_exe).parent))
        if install_path:
            candidates.append(install_path)
        for raw_path in candidates:
            path = _expand_environment_path(raw_path, self.environ)
            if path.is_dir():
                return path.resolve()
        raise SteamDiscoveryError("未在 Windows 注册表中找到有效的 Steam 根目录。")

    def discover_goh_documents(self) -> Path:
        """优先读取已迁移的“文档”Shell Folder，再回退 `~/Documents`。"""
        shell_value = self.registry.get_value(
            "HKCU",
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            "Personal",
        )
        if shell_value:
            documents = _expand_environment_path(shell_value, self.environ)
        else:
            documents = self.home / "Documents"
        return documents / "my games" / "gates of hell"

    def find_library_for_app(self, steam_root: Path) -> tuple[Path, Path]:
        """优先选择 VDF 显式登记 AppID 且安装路径有效的库。"""
        library_file = steam_root / "steamapps" / "libraryfolders.vdf"
        declared_libraries: list[Path] = []
        fallback_libraries: list[Path] = []
        if library_file.is_file():
            parsed = _load_vdf(library_file)
            root_data = _casefold_value(parsed, "libraryfolders")
            if isinstance(root_data, Mapping):
                for key, raw_entry in root_data.items():
                    if str(key).casefold() == "contentstatsid":
                        continue
                    raw_path: Any = None
                    if isinstance(raw_entry, Mapping):
                        raw_path = _casefold_value(raw_entry, "path")
                        apps = _casefold_value(raw_entry, "apps")
                        app_present = isinstance(apps, Mapping) and (
                            _casefold_value(cast(Mapping[str, Any], apps), STEAM_APP_ID) is not None
                        )
                    else:
                        raw_path = raw_entry
                        app_present = False
                    if raw_path:
                        path = _expand_environment_path(_clean_vdf_value(raw_path), self.environ)
                        target = declared_libraries if app_present else fallback_libraries
                        if path not in target:
                            target.append(path)

        ordered_libraries: list[Path] = []
        seen: set[Path] = set()
        for library in (
            *declared_libraries,
            steam_root,
            *fallback_libraries,
        ):
            resolved = library.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            ordered_libraries.append(resolved)

        for library in ordered_libraries:
            validated = self._validated_manifest_for_library(library)
            if validated is not None:
                return library, validated
        raise SteamDiscoveryError(f"未找到 AppID {STEAM_APP_ID} 的 appmanifest ACF。")

    @staticmethod
    def _validated_manifest_for_library(library: Path) -> Path | None:
        """验证 ACF、AppID、installdir 与实际游戏目录同时有效。"""
        manifest = library / "steamapps" / f"appmanifest_{STEAM_APP_ID}.acf"
        if not manifest.is_file():
            return None
        try:
            parsed = _load_vdf(manifest)
        except SteamDiscoveryError:
            return None
        app_state = _casefold_value(parsed, "AppState")
        if not isinstance(app_state, Mapping):
            return None
        state = cast(Mapping[str, Any], app_state)
        raw_app_id = _casefold_value(state, "appid")
        if raw_app_id not in (None, "") and _clean_vdf_value(raw_app_id) != STEAM_APP_ID:
            return None
        raw_install_dir = _casefold_value(state, "installdir")
        if raw_install_dir in (None, ""):
            return None
        install_dir = _clean_vdf_value(raw_install_dir)
        game_root = manifest.parent / "common" / install_dir
        return manifest if game_root.is_dir() else None

    def parse_app_manifest(self, manifest_path: Path) -> SteamManifestInfo:
        """读取安装目录、BuildID 与 Steam 语言。"""
        parsed = _load_vdf(manifest_path)
        app_state = _casefold_value(parsed, "AppState")
        if not isinstance(app_state, Mapping):
            raise SteamDiscoveryError(f"ACF 缺少 AppState：{manifest_path}")
        app_state_mapping = cast(Mapping[str, Any], app_state)
        install_name = _casefold_value(app_state_mapping, "installdir")
        if not install_name:
            raise SteamDiscoveryError(f"ACF 缺少 installdir：{manifest_path}")
        build_id = _clean_vdf_value(_casefold_value(app_state_mapping, "buildid") or "")
        user_config = _casefold_value(app_state_mapping, "UserConfig")
        language = "english"
        if isinstance(user_config, Mapping):
            raw_language = _casefold_value(cast(Mapping[str, Any], user_config), "language")
            if raw_language:
                language = _clean_vdf_value(raw_language)
        game_directory_name = _clean_vdf_value(install_name)
        install_dir = manifest_path.parent / "common" / game_directory_name
        return SteamManifestInfo(
            install_dir=install_dir.resolve(),
            build_id=build_id,
            language=language,
            game_directory_name=game_directory_name,
        )

    def discover_steam_nicknames(self, steam_root: Path) -> dict[str, str]:
        """解析 `loginusers.vdf` 并同时索引 SteamID64 与 Steam32 ID。"""
        loginusers_path = steam_root / "config" / "loginusers.vdf"
        if not loginusers_path.is_file():
            return {}
        parsed = _load_vdf(loginusers_path)
        users = _casefold_value(parsed, "users")
        if not isinstance(users, Mapping):
            return {}
        nicknames: dict[str, str] = {}
        for steam_id, raw_user in cast(Mapping[str, Any], users).items():
            if not isinstance(raw_user, Mapping):
                continue
            persona = _casefold_value(cast(Mapping[str, Any], raw_user), "PersonaName")
            nickname = _clean_vdf_value(persona or "")
            steam_id_text = str(steam_id)
            if nickname:
                nicknames[steam_id_text] = nickname
                if steam_id_text.isdigit():
                    steam32 = int(steam_id_text) - 76561197960265728
                    if steam32 > 0:
                        nicknames[str(steam32)] = nickname
        return nicknames

    def discover_most_recent_steam32(self, steam_root: Path) -> str | None:
        """解析 `loginusers.vdf` 中 `MostRecent == 1` 的 Steam32 ID。"""
        loginusers_path = steam_root / "config" / "loginusers.vdf"
        if not loginusers_path.is_file():
            return None
        try:
            parsed = _load_vdf(loginusers_path)
        except SteamDiscoveryError:
            return None
        users = _casefold_value(parsed, "users")
        if not isinstance(users, Mapping):
            return None
        for steam_id, raw_user in cast(Mapping[str, Any], users).items():
            if not isinstance(raw_user, Mapping):
                continue
            most_recent = _clean_vdf_value(
                _casefold_value(cast(Mapping[str, Any], raw_user), "MostRecent") or ""
            )
            if most_recent == "1" and str(steam_id).isdigit():
                steam32 = int(str(steam_id)) - 76561197960265728
                if steam32 > 0:
                    return str(steam32)
        return None

    def discover_profiles(
        self,
        goh_docs: Path,
        nicknames: Mapping[str, str] | None = None,
    ) -> tuple[ProfileInfo, ...]:
        """枚举包含 `options.set` 的 Profile（含 `%LOCALAPPDATA%\\digitalmindsoft` 回退）。"""
        candidate_roots = [goh_docs / "profiles"]
        local_app_data = getattr(self, "environ", {}).get("LOCALAPPDATA")
        if local_app_data:
            fallback_root = Path(local_app_data) / "digitalmindsoft" / "gates of hell" / "profiles"
            if fallback_root not in candidate_roots:
                candidate_roots.append(fallback_root)

        found_by_id: dict[str, ProfileInfo] = {}
        for profiles_root in candidate_roots:
            if not profiles_root.is_dir():
                continue
            for profile_dir in profiles_root.iterdir():
                options_path = profile_dir / "options.set"
                if not profile_dir.is_dir() or not options_path.is_file():
                    continue
                profile_id = profile_dir.name
                if profile_id in found_by_id:
                    continue
                game_version: str | None = None
                settings_path = profile_dir / "settings.set"
                if settings_path.is_file():
                    try:
                        game_version = parse_settings_game_version(settings_path.read_bytes())
                    except (OSError, GemParseError, GemEncodingError):
                        game_version = None
                found_by_id[profile_id] = ProfileInfo(
                    profile_id=profile_id,
                    options_path=options_path,
                    nickname=(nicknames or {}).get(profile_id),
                    online=profile_id.isdigit(),
                    modified_at=options_path.stat().st_mtime,
                    game_version=game_version,
                )
        return tuple(sorted(found_by_id.values(), key=lambda item: item.profile_id.casefold()))

    def discover_game_version(self, game_root: Path, goh_docs: Path) -> str | None:
        """优先读取 Windows exe 版本资源，其次读取 `game.log` 首部。"""
        executable = game_root / "binaries" / "x64" / "call_to_arms.exe"
        executable_version = self._read_windows_file_version(executable)
        if executable_version:
            return executable_version
        game_log = goh_docs / "log" / "game.log"
        if game_log.is_file():
            try:
                with game_log.open("rb") as stream:
                    for line in iter_decoded_lines(
                        stream,
                        max_bytes=_MAX_LOG_HEADER_BYTES,
                        max_lines=_MAX_LOG_HEADER_LINES,
                    ):
                        match = _VERSION_PATTERN.search(line)
                        if match:
                            return match.group(1)
            except OSError:
                return None
        return None

    @staticmethod
    def _read_windows_file_version(path: Path) -> str | None:
        if os.name != "nt" or not path.is_file():
            return None

        class FixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("signature", ctypes.c_uint32),
                ("struct_version", ctypes.c_uint32),
                ("file_version_ms", ctypes.c_uint32),
                ("file_version_ls", ctypes.c_uint32),
                ("product_version_ms", ctypes.c_uint32),
                ("product_version_ls", ctypes.c_uint32),
                ("file_flags_mask", ctypes.c_uint32),
                ("file_flags", ctypes.c_uint32),
                ("file_os", ctypes.c_uint32),
                ("file_type", ctypes.c_uint32),
                ("file_subtype", ctypes.c_uint32),
                ("file_date_ms", ctypes.c_uint32),
                ("file_date_ls", ctypes.c_uint32),
            ]

        try:
            version_dll = ctypes.WinDLL("version")
            size = version_dll.GetFileVersionInfoSizeW(str(path), None)
            if not size:
                return None
            buffer = ctypes.create_string_buffer(size)
            if not version_dll.GetFileVersionInfoW(str(path), 0, size, buffer):
                return None
            pointer = ctypes.c_void_p()
            length = ctypes.c_uint()
            if not version_dll.VerQueryValueW(
                buffer,
                "\\",
                ctypes.byref(pointer),
                ctypes.byref(length),
            ):
                return None
            fixed = ctypes.cast(pointer, ctypes.POINTER(FixedFileInfo)).contents
            major = fixed.file_version_ms >> 16
            minor = fixed.file_version_ms & 0xFFFF
            patch = fixed.file_version_ls >> 16
            return f"{major}.{minor}.{patch}"
        except (AttributeError, OSError, ValueError):
            return None

    def parse_workshop_metadata(self, workshop_root: Path) -> tuple[WorkshopMeta, ...]:
        """合并 appworkshop ACF 的安装清单与最新详情。"""
        acf_path = workshop_root / f"appworkshop_{STEAM_APP_ID}.acf"
        if not acf_path.is_file():
            return ()
        parsed = _load_vdf(acf_path)
        app_workshop = _casefold_value(parsed, "AppWorkshop")
        if not isinstance(app_workshop, Mapping):
            return ()
        app_mapping = cast(Mapping[str, Any], app_workshop)
        installed = _casefold_value(app_mapping, "WorkshopItemsInstalled")
        details = _casefold_value(app_mapping, "WorkshopItemDetails")
        installed_mapping = (
            cast(Mapping[str, Any], installed) if isinstance(installed, Mapping) else {}
        )
        details_mapping = cast(Mapping[str, Any], details) if isinstance(details, Mapping) else {}
        ids = sorted(set(installed_mapping) | set(details_mapping), key=str)
        items: list[WorkshopMeta] = []
        for raw_id in ids:
            workshop_id = str(raw_id)
            raw_installed = installed_mapping.get(raw_id, {})
            raw_details = details_mapping.get(raw_id, {})
            installed_item = (
                cast(Mapping[str, Any], raw_installed) if isinstance(raw_installed, Mapping) else {}
            )
            detail_item = (
                cast(Mapping[str, Any], raw_details) if isinstance(raw_details, Mapping) else {}
            )
            items.append(
                WorkshopMeta(
                    workshop_id=workshop_id,
                    size_bytes=_to_int(_casefold_value(installed_item, "size")),
                    time_updated=_to_int(_casefold_value(installed_item, "timeupdated")),
                    latest_time_updated=_to_int(_casefold_value(detail_item, "latest_timeupdated")),
                    manifest=_clean_vdf_value(_casefold_value(installed_item, "manifest") or ""),
                    latest_manifest=_clean_vdf_value(
                        _casefold_value(detail_item, "latest_manifest") or ""
                    ),
                    update_requested=any(
                        _to_int(_casefold_value(row, "NeedsUpdate")) == 1
                        for row in (installed_item, detail_item)
                    ),
                    subscribed_by=_to_int(_casefold_value(detail_item, "subscribedby")),
                )
            )
        return tuple(items)


def find_first_missing_path(result: SteamDiscoveryResult) -> Path | None:
    """辅助诊断：返回核心探测路径中首个缺失项。"""
    for path in (result.steam_root, result.game_root, result.workshop_path):
        if not path.exists():
            return path
    return None
