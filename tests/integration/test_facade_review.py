"""主 Agent 从用户操作边界核对草稿、配置和后台状态一致性。"""

from __future__ import annotations

import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GohMMError, SteamDiscoveryError
from goh_mm.core.models import AppConfig, ConfigPaths, ModRef, ModSource
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.services.config_service import ConfigService
from goh_mm.services.preset_share_service import PresetShareService


class _ManualDiscovery(SteamDiscovery):
    def discover(self):
        """本组仅使用手动配置的隔离游戏，禁止依赖本机真实 Steam 探测。"""
        raise SteamDiscoveryError("本组使用已配置的隔离路径。")


def _facade(tmp_path: Path, processes: list | None = None) -> tuple[WorkbenchFacade, Path]:
    game = tmp_path / "game"
    docs = tmp_path / "docs"
    workshop = tmp_path / "workshop"
    workshop.mkdir()
    profile = docs / "profiles" / "offline"
    profile.mkdir(parents=True)
    options = profile / "options.set"
    options.write_bytes(b'{options\r\n\t{mods\r\n\t\t"first:0"\r\n\t}\r\n}\r\n')
    (profile / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')
    for name in ("first", "second"):
        mod = game / "mods" / name
        mod.mkdir(parents=True)
        (mod / "mod.info").write_text(f'{{mod {{name "{name}"}}}}', encoding="utf-8")
    paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    ConfigService(paths.config_file).save(
        replace(
            AppConfig.default(),
            paths=ConfigPaths(
                game_path=game,
                workshop_path=workshop,
                docs_path=docs,
                active_profile_id="offline",
            ),
        )
    )
    live_processes = processes if processes is not None else []
    facade = WorkbenchFacade(
        paths,
        guard=ProcessGuard(process_probe=lambda: live_processes),
        discovery=_ManualDiscovery(),
    )
    assert facade.refresh().applied
    return facade, options


def test_catalogue_refresh_preserves_an_existing_unsaved_load_order(tmp_path: Path) -> None:
    """F5 只刷新模组库，不能默默丢掉调用刷新前已经存在的未保存草稿。"""
    facade, options = _facade(tmp_path)
    original = options.read_bytes()
    facade.set_draft_tokens(("second:0",))
    assert facade.state.active.dirty
    refreshed = facade.refresh()
    assert refreshed.applied
    assert facade.state.active.draft_tokens == ("second:0",)
    assert facade.state.active.saved_tokens == ("first:0",)
    assert facade.state.active.dirty
    assert options.read_bytes() == original


def test_settings_preserve_presets_draft_and_game_configuration(tmp_path: Path) -> None:
    """语言设置只改应用偏好，必须保留已新增预设和未应用的加载顺序。"""
    facade, options = _facade(tmp_path)
    original = options.read_bytes()
    facade.set_draft_tokens(("second:0",))
    facade.create_preset("保留的预设")
    facade.update_settings(ui=replace(facade.state.config.ui, language="en_US"))
    assert facade.state.active.draft_tokens == ("second:0",)
    assert facade.state.active.dirty
    assert facade.state.config.ui.language == "en_US"
    assert tuple(item.name for item in facade.state.presets) == ("保留的预设",)
    assert facade.state.config.presets == facade.state.presets
    assert ConfigService(facade.app_paths.config_file).load().presets == facade.state.presets
    assert options.read_bytes() == original


def test_process_poll_does_not_invalidate_business_revision(tmp_path: Path) -> None:
    """状态灯的两秒轮询不能让每个耗时超过两秒的后台任务都变为过期。"""
    processes = []
    facade, _options = _facade(tmp_path, processes)
    facade.set_draft_tokens(("second:0",))
    revision = facade.state.revision
    processes.append((1234, "call_to_arms.exe"))
    status = facade.poll_process_status()
    assert status.running
    assert facade.state.process_status == status
    assert facade.state.revision == revision
    assert facade.state.active.draft_tokens == ("second:0",)


def test_missing_mods_survive_preset_save_load_and_standard_share_export(tmp_path: Path) -> None:
    """预设保存和分享不能因本机没安装某 Mod 而静默截掉原始 ID。"""
    facade, options = _facade(tmp_path)
    original = options.read_bytes()
    expected_refs = (
        ModRef(ModSource.WORKSHOP, "918273"),
        ModRef(ModSource.LOCAL, "absent_local"),
        ModRef(ModSource.LOCAL, "second"),
    )
    facade.set_draft_tokens(("mod_918273:0", "absent_local:0", "second:0"))
    preset = facade.save_current_preset("包含缺失项")
    assert preset.mods == expected_refs
    facade.discard_draft()
    facade.load_preset_draft(preset.name)
    assert tuple(item.ref for item in facade.state.active.draft_entries) == expected_refs
    assert len(facade.state.active.missing_entries) == 2
    assert not facade.validate_active().valid
    code = facade.export_preset_share_code(preset.name)
    decoded = PresetShareService().decode_share_code(code)
    assert tuple((item.source, item.mod_id) for item in decoded.entries) == tuple(
        (ref.source, ref.mod_id) for ref in expected_refs
    )
    facade.discard_draft()
    imported_state = facade.import_share_to_draft(code)
    assert tuple(item.ref for item in imported_state.active.draft_entries) == expected_refs
    assert len(imported_state.active.missing_entries) == 2
    assert options.read_bytes() == original


def test_explicit_local_preset_cannot_be_substituted_by_colliding_workshop_token(
    tmp_path: Path,
) -> None:
    """本地 mod_123 与工坊 123 的 engine token 相同，显式来源仍不能被洗掉。"""
    facade, options = _facade(tmp_path)
    original = options.read_bytes()
    workshop = facade.state.catalogue.workshop_root
    assert workshop is not None
    installed = workshop / "123"
    installed.mkdir()
    (installed / "mod.info").write_text('{mod {name "Workshop only"}}', encoding="utf-8")
    facade.refresh()
    expected_ref = ModRef(ModSource.LOCAL, "mod_123")
    facade.create_preset("精确来源", refs=(expected_ref,))
    facade.load_preset_draft("精确来源")
    reordered = facade.reorder_draft((expected_ref,))
    for state in (facade.state, reordered, facade.refresh().state):
        assert state.active.draft_entries[0].ref == expected_ref
        assert state.active.missing_entries
    assert not facade.validate_active().valid
    assert options.read_bytes() == original


def test_unrepresentable_two_source_preset_is_rejected_without_partial_draft(
    tmp_path: Path,
) -> None:
    """同一 engine ID 的两个显式来源无法并存时，拒绝整体加载而非丢掉一项。"""
    facade, options = _facade(tmp_path)
    original = options.read_bytes()
    facade.create_preset(
        "来源碰撞",
        refs=(ModRef(ModSource.LOCAL, "mod_123"), ModRef(ModSource.WORKSHOP, "123")),
    )
    before = facade.state
    with pytest.raises(GohMMError):
        facade.load_preset_draft("来源碰撞")
    assert facade.state == before
    assert options.read_bytes() == original


def _campaign_save(path: Path, token: str) -> None:
    """为公开诊断流程写一份自有最小存档，绝不触碰本机真实存档。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "status",
            f'{{saveinfo {{version 9}} {{name "binding"}} {{mods "{token}"}}}}'.encode(),
        )


def _write_log(facade: WorkbenchFacade, text: str) -> Path:
    """只向隔离 Profile 的 docs/log 生成受控日志证据。"""
    docs = facade.state.catalogue.docs_root
    assert docs is not None
    log = docs / "log/game.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(text, encoding="utf-8")
    return log


def test_campaign_diagnostic_uses_saved_options_and_full_installed_catalogue(
    tmp_path: Path,
) -> None:
    """未应用草稿不是运行配置，安装但未激活也不等于缺失或切换致崩。"""
    facade, options = _facade(tmp_path)
    save = options.parent / "campaign/binding.sav"
    _campaign_save(save, "first:0")
    _write_log(
        facade,
        "***************** Exception *****************\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x00000180\n"
        "> gui:dialog:ku(load_dynamic_campaign)\n",
    )
    facade.set_draft_tokens(("second:0",))

    def association():
        report = facade.diagnose_log()
        finding = next(
            item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
        )
        assert finding.certainty == "candidate"
        assert finding.save_association is not None
        assert not finding.save_association.specific_save_identified
        return finding.save_association

    consistent = association()
    assert consistent.status == "no_binding_difference"
    assert consistent.baseline_source == "options_set"
    _campaign_save(save, "second:0")
    different = association()
    assert different.status == "candidate_differences"
    assert len(different.candidates) == 1
    candidate = different.candidates[0]
    assert candidate.save_path == save
    assert candidate.inactive_tokens == ("second:0",)
    assert not candidate.missing_or_mismatch_tokens
    options.write_bytes(b'{options {mods "second:0"}}')
    assert association().status == "no_binding_difference"
    assert facade.state.active.dirty


def test_diagnostic_keeps_a_bad_save_visible_while_scanning_other_evidence(tmp_path: Path) -> None:
    """损坏存档独立报告，不能静默丢失，也不能拖垮日志诊断。"""
    facade, options = _facade(tmp_path)
    save = options.parent / "campaign/bad.sav"
    save.parent.mkdir()
    save.write_bytes(b"not a zip")
    _write_log(facade, "Number expected\n")
    report = facade.diagnose_log()
    assert any(item.finding.rule_id == "number-expected" for item in report.findings)
    assert any(issue.path == save for issue in report.issues)


@pytest.mark.parametrize(
    ("case", "text", "rule_id", "category"),
    [
        ("cycle", "Possible cyclic dependency", "dependency-cycle", "cycle"),
        ("missing", "模组 ghost 已关闭：未安装", "disabled-missing-mod", "missing"),
        ("version", "disabled_warning", "disabled-version-mismatch", "version_mismatch"),
    ],
)
def test_dependency_log_categories_link_only_available_structural_evidence(
    tmp_path: Path, case: str, text: str, rule_id: str, category: str
) -> None:
    """环、未安装和版本停用分别输出候选与可核验结构证据。"""
    facade, options = _facade(tmp_path)
    game = facade.state.catalogue.game_root
    assert game is not None
    if case == "cycle":
        (game / "mods/first/mod.info").write_text(
            '{mod {name "first"} {require "second"}}', encoding="utf-8"
        )
        (game / "mods/second/mod.info").write_text(
            '{mod {name "second"} {require "first"}}', encoding="utf-8"
        )
        options.write_bytes(b'{options {mods "first:0" "second:0"}}')
    elif case == "missing":
        options.write_bytes(b'{options {mods "ghost:0"}}')
    else:
        (game / "mods/first/mod.info").write_text(
            '{mod {name "first"} {maxGameVersion "1.068.0"}}', encoding="utf-8"
        )
    facade.refresh()
    _write_log(facade, text + "\n")
    report = facade.diagnose_log()
    candidate = next(item for item in report.findings if item.finding.rule_id == rule_id)
    assert candidate.certainty == "candidate"
    linked = [item for item in candidate.dependency_evidence if item.category == category]
    assert len(linked) == 1
    assert linked[0].status == "linked"
    assert linked[0].tokens or linked[0].refs
