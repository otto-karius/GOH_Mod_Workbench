"""主 Agent 对真实存档、日志归类与缓存保护的独立验收。"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest

from goh_mm.core.models import ModRef, ModSource
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.services.catalogue_service import CatalogueService
from goh_mm.services.log_diagnostics_service import CacheSafetyError, LogDiagnosticsService
from goh_mm.services.options_service import OptionsService
from goh_mm.services.save_inspector_service import SaveInspectorService


def test_actual_windows_junction_cache_is_rejected_without_touching_target(tmp_path: Path) -> None:
    """通过无需符号链接特权的真实 Junction 验证 reparse point 拒绝防线。"""
    docs = tmp_path / "docs"
    docs.mkdir()
    outside = tmp_path / "other-data"
    outside.mkdir()
    preserved = outside / "keep.bin"
    preserved.write_bytes(b"must survive")
    cache = docs / "shader_cache"
    environment = dict(os.environ, GOH_REVIEW_LINK=str(cache), GOH_REVIEW_TARGET=str(outside))
    created = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$ErrorActionPreference='Stop'; "
            "New-Item -ItemType Junction -Path $env:GOH_REVIEW_LINK "
            "-Target $env:GOH_REVIEW_TARGET | Out-Null",
        ],
        env=environment,
        capture_output=True,
        check=False,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert created.returncode == 0, created.stderr.decode(errors="replace")
    try:
        assert cache.is_junction()
        with pytest.raises(CacheSafetyError):
            LogDiagnosticsService.clear_shader_cache(docs, tmp_path / "backup")
        assert preserved.read_bytes() == b"must survive"
        assert cache.is_junction()
    finally:
        if cache.is_junction():
            cache.rmdir()


def test_fake_saves_keep_independently_observed_bindings_and_cannot_swap_sources(
    fake_install: dict[str, Any], tmp_path: Path
) -> None:
    """7 份合成存档逐个比对原始绑定，本地缺失时不能把同名工坊版冒充就绪。"""
    discovery = fake_install["discovery"].discover()
    catalogue = CatalogueService(current_game_version=discovery.game_version).scan(
        local_mods_path=discovery.mods_dir,
        workshop_path=discovery.workshop_path,
    )
    profile_id = next(item["id"] for item in fake_install["profiles"] if item["id"].isdigit())
    profile = discovery.docs_root / "profiles" / profile_id
    active = OptionsService(profile / "options.set", tmp_path / "snapshots").read_mod_tokens()
    originals = {
        Path(item["path"]): hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest()
        for item in fake_install["saves"]
    }
    result = SaveInspectorService().scan_profile(profile, catalogue.records, active)
    assert not result.issues
    assert len(result.reports) == len(fake_install["saves"]) == 7
    expected = {Path(item["path"]): item for item in fake_install["saves"]}
    super_menu_reports = []
    for report in result.reports:
        block = re.search(
            r"\{mods\s+(.*?)\}", expected[report.save_path]["status_excerpt"], flags=re.DOTALL
        )
        assert block is not None
        assert report.required_tokens == tuple(re.findall(r'"([^"]+)"', block.group(1)))
        if "super_menu:0" in report.required_tokens:
            super_menu_reports.append(report)
    assert super_menu_reports
    assert ModRef(ModSource.WORKSHOP, "3843004374") in {item.ref for item in catalogue.records}
    assert ModRef(ModSource.LOCAL, "super_menu") not in {item.ref for item in catalogue.records}
    for report in super_menu_reports:
        assert report.overall_status == "missing_or_mismatch"
        plan = SaveInspectorService.make_sync_plan(report)
        assert not plan.can_apply
        assert "super_menu:0" in plan.missing_tokens
        assert not plan.refs
    for path, digest in originals.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_fake_logs_detect_campaign_context_msaa_and_fold_known_noise(
    fake_install: dict[str, Any],
) -> None:
    """合成日志须检出征服上下文及 8x 风险，同时把原版常见噪声保留为 noise。"""
    docs = Path(fake_install["docs_root"])
    profile = next(item["id"] for item in fake_install["profiles"] if item["id"].isdigit())
    report = LogDiagnosticsService().scan(
        docs,
        options_path=docs / "profiles" / profile / "options.set",
        game_root=Path(fake_install["game_root"]),
    )
    assert len(report.scanned_files) == 6
    assert report.render_settings is not None
    assert report.render_settings.antialiasing == "8x"
    assert any(item.finding.rule_id == "high-antialiasing" for item in report.findings)
    campaign = [
        item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
    ]
    assert campaign
    assert all(item.certainty == "candidate" for item in campaign)
    assert any("load_dynamic_campaign" in item.raw_excerpt for item in campaign)
    assert any(
        item.finding.level == "noise" and "Localization key redefinition" in item.raw_excerpt
        for item in report.findings
    )
    assert any(
        item.finding.level == "noise" and "Enumerator" in item.raw_excerpt
        for item in report.findings
    )


def test_different_exception_blocks_cannot_form_one_campaign_crash(tmp_path: Path) -> None:
    """同一文件中相邻的两个异常段不能被拼成不存在的征服崩溃证据。"""
    log = tmp_path / "log" / "game.log"
    log.parent.mkdir()
    log.write_text(
        "***************** Exception *****************\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x1234\n"
        "unrelated first error\n"
        "***************** Exception *****************\n"
        "> gui:dialog:ku(load_dynamic_campaign)\n"
        "second error without access violation\n",
        encoding="utf-8",
    )
    report = LogDiagnosticsService().scan(tmp_path)
    assert not any(item.finding.rule_id == "dynamic-campaign-crash" for item in report.findings)


@pytest.mark.parametrize("encoding", ["utf-8", "gb18030"])
def test_save_format_version_is_read_separately_from_game_version(
    tmp_path: Path, encoding: str
) -> None:
    """真实格式中的 version 是存档格式号，不能与 gameVersion 混淆或省略。"""
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    save = campaign / "metadata.sav"
    status = (
        '{saveinfo {version 9} {gameVersion "1.069.0"} {timestamp 1795694624} '
        '{mods "missing_local:0"} {name "征服;格式"} {army ger} {enemyArmy rus} '
        "{difficulty heroic} {region talvisota} {playedGames 7}}"
    )
    with zipfile.ZipFile(save, "w") as archive:
        archive.writestr("status", status.encode(encoding))
    before = save.read_bytes()
    result = SaveInspectorService().inspect(save, (), ())
    assert result.saveinfo_version == 9
    assert result.game_version == "1.069.0"
    assert result.timestamp == 1795694624
    assert result.save_name == "征服;格式"
    assert (
        result.army,
        result.enemy_army,
        result.region,
        result.difficulty,
        result.played_games,
    ) == (
        "ger",
        "rus",
        "talvisota",
        "heroic",
        7,
    )
    assert result.required_tokens == ("missing_local:0",)
    assert save.read_bytes() == before
    with zipfile.ZipFile(save, "w") as archive:
        archive.writestr("status", b"{saveinfo}")
    assert SaveInspectorService().inspect(save, (), ()).saveinfo_version is None


@pytest.mark.parametrize("omitted", [None, "termination", "version_header"])
def test_crash_tail_keeps_observed_lines_and_never_invents_a_missing_marker(
    tmp_path: Path, omitted: str | None
) -> None:
    """五种尾段特征保留真实行号，缺失行不通过关键词合成或补写。"""
    lines = (
        ("exception_marker", "***************** Exception *****************"),
        ("termination", "Program will be terminated."),
        ("access_violation", "EXCEPTION_ACCESS_VIOLATION read at 0x00000180"),
        ("gui_stack", "> gui:dialog:ku(load_dynamic_campaign)"),
        ("version_header", "CALL TO ARMS - GATES OF HELL - v1.069.0 - standard x64"),
    )
    observed = tuple((kind, line) for kind, line in lines if kind != omitted)
    log = tmp_path / "log" / "game.log"
    log.parent.mkdir()
    log.write_text("\n".join(line for _, line in observed) + "\n", encoding="utf-8")
    report = LogDiagnosticsService().scan(tmp_path)
    evidence = report.crash_evidence
    assert len(evidence) == 1
    assert evidence[0].source_file == str(log)
    assert tuple(
        (item.kind, item.line_number, item.raw_text) for item in evidence[0].lines
    ) == tuple((kind, index, line) for index, (kind, line) in enumerate(observed, start=1))


def test_a_new_startup_version_cannot_be_attached_to_the_previous_crash(tmp_path: Path) -> None:
    """新启动的产品版本行不是前一次崩溃的版本尾行，必须尊重启动边界。"""
    log = tmp_path / "log" / "game.log"
    log.parent.mkdir()
    log.write_text(
        "***************** Exception *****************\n"
        "Program will be terminated.\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x00000180\n"
        "> gui:dialog:ku(load_dynamic_campaign)\n"
        "CALL TO ARMS - GATES OF HELL - v1.070.0 - standard x64\n"
        "Initializing next game startup\n"
        "Initializing Steam\n",
        encoding="utf-8",
    )
    report = LogDiagnosticsService().scan(tmp_path)
    assert report.crash_evidence
    crash = report.crash_evidence[0]
    assert not any(item.kind == "version_header" for item in crash.lines)
    assert "Initializing next game startup" not in crash.raw_excerpt


@pytest.mark.parametrize(("mode", "expected"), [("desktop", "desktop"), ("custom", "1280x720")])
def test_render_resolution_does_not_report_an_inactive_custom_mode(
    tmp_path: Path, mode: str, expected: str
) -> None:
    """分辨率采用当前 mode，不能将历史 custom_mode 冒充正在使用的桌面分辨率。"""
    options = tmp_path / "options.set"
    options.write_text(
        '{options {video {resolution {custom_mode "1280x720"} {mode ' + mode + "}}}}",
        encoding="utf-8",
    )
    report = LogDiagnosticsService().scan(tmp_path, options_path=options)
    assert report.render_settings is not None
    assert report.render_settings.resolution == expected


def test_cache_clear_keeps_verified_backup_and_other_documents(tmp_path: Path) -> None:
    """清理成功后缓存根保留原样，完整备份与无关文档必须仍在。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    (cache / "dx11.0" / "empty").mkdir(parents=True)
    (cache / "dx11.0" / "shader.bin").write_bytes(b"compiled shader")
    other = docs / "keep.txt"
    other.write_bytes(b"keep")
    result = LogDiagnosticsService.clear_shader_cache(
        docs, tmp_path / "backups", guard=ProcessGuard(process_probe=lambda: ())
    )
    assert not result.cleared
    assert cache.is_dir()
    assert (cache / "dx11.0/shader.bin").read_bytes() == b"compiled shader"
    assert result.backup_path is not None
    assert (result.backup_path / "dx11.0/shader.bin").read_bytes() == b"compiled shader"
    assert (result.backup_path / "dx11.0/empty").is_dir()
    assert other.read_bytes() == b"keep"


def test_cache_clear_running_game_refuses_to_change_source(tmp_path: Path) -> None:
    """运行锁失败时不能删掉任何缓存内容。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    cache.mkdir(parents=True)
    data = cache / "shader.bin"
    data.write_bytes(b"keep")
    result = LogDiagnosticsService.clear_shader_cache(
        docs,
        tmp_path / "backups",
        guard=ProcessGuard(process_probe=lambda: ((1234, "call_to_arms.exe"),)),
    )
    assert not result.cleared
    assert result.failure_reason
    assert data.read_bytes() == b"keep"


def test_cache_change_at_filesystem_commit_survives_a_failed_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟外部写入恰好发生在目录提交边界，检测失败后仍须保留更新内容。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    cache.mkdir(parents=True)
    data = cache / "shader.bin"
    data.write_bytes(b"original")
    actual_rename = os.rename
    external_update_occurred = False

    def rename_with_external_update(source, target, *args, **kwargs):
        nonlocal external_update_occurred
        if Path(source).name.startswith(".pending-") and not external_update_occurred:
            data.write_bytes(b"external update")
            external_update_occurred = True
        return actual_rename(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename_with_external_update)
    result = LogDiagnosticsService.clear_shader_cache(
        docs, tmp_path / "backups", guard=ProcessGuard(process_probe=lambda: ())
    )
    assert external_update_occurred
    assert not result.cleared
    assert data.read_bytes() == b"external update"


@pytest.mark.parametrize(("count", "broken"), [(0, 0), (1, 0), (5, 0), (50, 0), (10, 2)])
def test_save_inventory_is_complete_without_swapping_sources(tmp_path, count, broken):
    """独立构造不同规模与损坏组合，逐路径核对报告、来源、错误和原始字节。"""
    profile = tmp_path / "case"
    saves = profile / "save"
    saves.mkdir(parents=True)
    expected = {}
    corrupt = set()
    for i in range(count):
        path = saves / f"{i}.sav"
        if i < broken:
            path.write_bytes(b"not a zip")
            corrupt.add(path)
        else:
            token = f"local_{i}:0" if i % 2 else f"mod_{1000 + i}:0"
            with zipfile.ZipFile(path, "x") as archive:
                archive.writestr("status", '{saveinfo {mods "' + token + '"}}')
            expected[path] = (token,)
    before = {path: path.read_bytes() for path in saves.iterdir()}
    result = SaveInspectorService().scan_profile(profile, (), ())
    assert len(result.reports) == len(expected)
    assert {r.save_path: r.required_tokens for r in result.reports} == expected
    assert len(result.issues) == broken
    assert {item.save_path for item in result.issues} == corrupt
    assert all(not SaveInspectorService.make_sync_plan(r).can_apply for r in result.reports)
    assert {path: path.read_bytes() for path in saves.iterdir()} == before
