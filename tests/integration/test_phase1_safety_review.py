"""主 Agent 对关键失败路径的独立审查，写操作全部局限于临时副本。"""

from __future__ import annotations

import base64
import json
import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from goh_mm.core.exceptions import (
    ArchiveSecurityError,
    ConfigError,
    GohMMError,
    ProcessRunningError,
    ShareCodeError,
)
from goh_mm.core.fs_utils import validate_archive_member
from goh_mm.core.models import (
    ModRecord,
    ModRef,
    ModSource,
    ShareCodeEntry,
    ShareCodePayload,
    VersionCompat,
)
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.i18n.translator import LanguageChangedSignal
from goh_mm.services.catalogue_service import CatalogueService
from goh_mm.services.config_service import ConfigService
from goh_mm.services.options_service import OptionsService, OptionsServiceError
from goh_mm.services.preset_share_service import PresetShareService

_OPTIONS = b'{options\r\n\t{video {antialiasing "8x"}}\r\n}\r\n'


def test_apply_stops_if_game_starts_while_backup_is_being_created(tmp_path: Path) -> None:
    """最初空闲不代表提交时空闲，备份后进程出现必须拒绝真正的落盘。"""
    running = []
    guard = ProcessGuard(process_probe=lambda: running)
    options = tmp_path / "profile" / "options.set"
    options.parent.mkdir()
    options.write_bytes(_OPTIONS)

    def clock_during_backup() -> datetime:
        running.append((2345, "call_to_arms.exe"))
        return datetime.now(UTC)

    service = OptionsService(
        options, tmp_path / "snapshots", guard=guard, clock=clock_during_backup
    )
    with pytest.raises(ProcessRunningError):
        service.write_mod_tokens(["super_menu:0"])
    assert options.read_bytes() == _OPTIONS


def test_apply_refuses_to_overwrite_external_changes_during_backup(tmp_path: Path) -> None:
    """外部程序在备份期间调整画质时，旧内存快照不得覆盖新配置。"""
    options = tmp_path / "profile" / "options.set"
    options.parent.mkdir()
    options.write_bytes(_OPTIONS)
    external_change = _OPTIONS.replace(b'"8x"', b'"2x"')

    def clock_during_backup() -> datetime:
        options.write_bytes(external_change)
        return datetime.now(UTC)

    service = OptionsService(
        options,
        tmp_path / "snapshots",
        guard=ProcessGuard(process_probe=lambda: ()),
        clock=clock_during_backup,
    )
    with pytest.raises((GohMMError, OptionsServiceError)):
        service.write_mod_tokens(["super_menu:0"])
    assert options.read_bytes() == external_change


def test_restore_refuses_a_corrupted_snapshot_before_mutation(tmp_path: Path) -> None:
    """损坏的快照不能被恢复成新的 options.set。"""
    options = tmp_path / "profile" / "options.set"
    options.parent.mkdir()
    options.write_bytes(_OPTIONS)
    service = OptionsService(
        options, tmp_path / "snapshots", guard=ProcessGuard(process_probe=lambda: ())
    )
    snapshot = service.create_manual_snapshot()
    assert snapshot is not None
    snapshot.path.write_bytes(b"not valid options data")
    with pytest.raises((GohMMError, OptionsServiceError)):
        service.restore_snapshot(snapshot.path)
    assert options.read_bytes() == _OPTIONS


@pytest.mark.parametrize(
    "member",
    [
        "safe/file:stream",
        "safe/CON",
        "safe/NUL.txt",
        "safe/.. /escape.set",
        "safe/COM¹.txt",
        "safe/LPT²",
    ],
)
def test_windows_archive_path_aliases_are_rejected(member: str) -> None:
    """NTFS 数据流、设备名和被 Win32 规整的路径不应通过压缩包路径校验。"""
    with pytest.raises(ArchiveSecurityError):
        validate_archive_member(member)


def test_same_second_snapshot_collision_keeps_restore_identity(tmp_path: Path) -> None:
    """同秒生成的第二个快照也必须有正确 ID 和完整性元数据并可恢复。"""
    options = tmp_path / "profile" / "options.set"
    options.parent.mkdir()
    options.write_bytes(_OPTIONS)
    service = OptionsService(
        options,
        tmp_path / "snapshots",
        guard=ProcessGuard(process_probe=lambda: ()),
        clock=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )
    first = service.write_mod_tokens(["super_menu:0"])
    before_second = options.read_bytes()
    second = service.write_mod_tokens(["max_menu:0"])
    assert first.snapshot is not None
    assert second.snapshot is not None
    assert first.snapshot.path != second.snapshot.path
    service.restore_snapshot(second.snapshot.path)
    assert options.read_bytes() == before_second


def test_standard_share_code_never_substitutes_a_different_source(tmp_path: Path) -> None:
    """显式 local 来源缺失时，同名 Workshop 不能被默默当作同一个模组。"""
    workshop = ModRecord(
        ref=ModRef(ModSource.WORKSHOP, "3843004374"),
        folder_path=tmp_path,
        display_name="Super_Menu",
        raw_name="Super_Menu",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version="any",
        max_game_version="any",
        version_compat=VersionCompat.ANY,
    )
    payload = ShareCodePayload(
        format="gohmw1",
        name="来源精确匹配",
        entries=(ShareCodeEntry("super_menu", "Super_Menu", ModSource.LOCAL),),
    )
    result = PresetShareService.resolve_payload(payload, [workshop])
    assert result.resolved == ()
    assert result.missing == payload.entries


@pytest.mark.parametrize("invalid_version", ["broken", {}, []])
def test_invalid_share_version_reports_a_domain_error(invalid_version: object) -> None:
    """用户分享码的版本字段无效时应返回可展示的领域错误。"""
    raw = json.dumps({"v": invalid_version, "mods": []}).encode()
    code = "GOHMW1:" + base64.urlsafe_b64encode(zlib.compress(raw)).decode()
    with pytest.raises(ShareCodeError):
        PresetShareService().decode_share_code(code)


def test_language_signal_disconnect_accepts_a_fresh_bound_method_reference() -> None:
    """窗口关闭时按绑定方法断开翻译通知，不应遗留对已销毁控件的调用。"""
    calls = []

    class Listener:
        def changed(self, old_language: str, new_language: str) -> None:
            calls.append((old_language, new_language))

    listener = Listener()
    signal = LanguageChangedSignal()
    signal.connect(listener.changed)
    signal.disconnect(listener.changed)
    signal.emit("zh_CN", "en_US")
    assert calls == []


@pytest.mark.parametrize(
    "payload",
    [
        {"schema_version": "broken"},
        {"schema_version": 1, "paths": []},
        {"schema_version": 1, "ui": None},
    ],
)
def test_malformed_config_reports_domain_error_without_overwriting(
    tmp_path: Path, payload: dict
) -> None:
    """无效配置字段应被隔离为可展示错误，原始内容仍可人工恢复。"""
    path = tmp_path / "config.json"
    original = json.dumps(payload).encode()
    path.write_bytes(original)
    with pytest.raises(ConfigError):
        ConfigService(path).load()
    assert path.read_bytes() == original


def test_bad_profile_settings_do_not_abort_profile_discovery(tmp_path: Path) -> None:
    """单份 settings 语法损坏时仍应发现 Profile，版本留空以允许后备探测。"""
    profile = tmp_path / "profiles" / "offline"
    profile.mkdir(parents=True)
    (profile / "options.set").write_bytes(_OPTIONS)
    (profile / "settings.set").write_bytes(b'{settings {lastGameVersion "unterminated')
    discovered = SteamDiscovery().discover_profiles(tmp_path)
    assert len(discovered) == 1
    assert discovered[0].profile_id == "offline"
    assert discovered[0].game_version is None


def test_catalogue_uses_engine_identity_for_workshop_shadowing(tmp_path: Path) -> None:
    """工坊覆盖同引擎 ID 的本地目录，同时保留不同 ID 的本地同名模组。"""
    local_root = tmp_path / "game" / "mods"
    workshop_root = tmp_path / "workshop" / "400750"
    shadowed = local_root / "mod_3843004374"
    distinct = local_root / "super_menu"
    workshop = workshop_root / "3843004374"
    for folder in (shadowed, distinct, workshop):
        folder.mkdir(parents=True)
        (folder / "mod.info").write_text('{mod {name "Super_Menu"}}', encoding="utf-8")
    result = CatalogueService().scan(local_mods_path=local_root, workshop_path=workshop_root)
    refs = {item.ref for item in result.records}
    assert refs == {
        ModRef(ModSource.LOCAL, "super_menu"),
        ModRef(ModSource.WORKSHOP, "3843004374"),
    }
    assert any(
        diagnostic.ref == ModRef(ModSource.LOCAL, "mod_3843004374")
        for diagnostic in result.diagnostics
    )


def test_new_mods_block_is_crlf_even_if_original_nonmods_use_lf(tmp_path: Path) -> None:
    """非规范 LF 输入的原有字节仍保留，新建 mods 块则必须采用规范 CRLF。"""
    original = _OPTIONS.replace(b"\r\n", b"\n")
    options = tmp_path / "profile" / "options.set"
    options.parent.mkdir()
    options.write_bytes(original)
    service = OptionsService(
        options, tmp_path / "snapshots", guard=ProcessGuard(process_probe=lambda: ())
    )
    result = service.write_mod_tokens(["super_menu:0"])
    inserted = b'\t{mods\r\n\t\t"super_menu:0"\r\n\t}\r\n'
    assert options.read_bytes() == original[:-2] + inserted + original[-2:]
    assert result.snapshot is not None
    assert result.snapshot.path.read_bytes() == original
