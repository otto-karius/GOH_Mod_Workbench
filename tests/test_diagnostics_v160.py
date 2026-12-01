"""v1.6.0 日志诊断规则扩充、真实挂载比对、调用栈提取与跨页联动测试。"""

from __future__ import annotations

from pathlib import Path

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import ModRecord, ModRef, ModSource, VersionCompat
from goh_mm.i18n.translator import Translator
from goh_mm.services.log_diagnostics_service import LogDiagnosticsService
from goh_mm.ui.context import UiContext
from goh_mm.ui.pages.diagnostics_page import DiagnosticsPage


class _FakeIndex:
    def __init__(self, paths_map: dict[str, frozenset[str]]) -> None:
        self._paths = paths_map

    def source_summary(self, source_key: str) -> object | None:
        return object() if source_key in self._paths else None

    def paths_for_source(self, source_key: str) -> frozenset[str]:
        return self._paths.get(source_key, frozenset())


def test_diagnostics_v160_rules_mounted_diff_and_call_stack(tmp_path: Path) -> None:
    """验证英文停用、DXGI/OOM/语法规则、挂载对比与扩展 VFS 反查。"""
    docs_root = tmp_path / "docs"
    profile_dir = docs_root / "profiles" / "offline"
    log_dir = docs_root / "log"
    steam_cache = tmp_path / "steamapps" / "shadercache" / "400750"
    for p in (profile_dir, log_dir, steam_cache):
        p.mkdir(parents=True)
    (steam_cache / "dx11.bin").write_bytes(b"123456")

    options_path = profile_dir / "options.set"
    options_path.write_text('{options\n\t{mods\n\t\t"mod_2897299509:0"\n\t}\n}\n', encoding="utf-8")

    game_log = log_dir / "game.log"
    game_log.write_text(
        "\n".join(
            [
                "CALL TO ARMS - GATES OF HELL - v1.069.0 - standard x64",
                "Mod 'mod_111111:0' applied (s=1)",
                "Mod 'mod_2897299509:0' applied (s=1)",
                "Mod 'mod_999999:0' disabled: not installed",
                "Unknown texture: texture/custom/missing_tank.dds",
                "Unexpected EOF in set/custom.set",
                "DXGI_ERROR_DEVICE_REMOVED",
                "E_OUTOFMEMORY while allocating render target",
                "***************** Exception *****************",
                "> world: load map /map/custom",
                "EXCEPTION_ACCESS_VIOLATION read at 0x00000010",
                "Fatal asset corruption near custom_tank",
                "Program will be terminated.",
            ]
        ),
        encoding="utf-8",
    )

    ref_81 = ModRef(ModSource.WORKSHOP, "2897299509")
    rec_81 = ModRecord(
        ref=ref_81,
        folder_path=tmp_path / "2897299509",
        display_name="West-81",
        raw_name="West-81",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version="1.066.0",
        max_game_version="1.069.0",
        version_compat=VersionCompat.COMPATIBLE,
    )
    fake_index = _FakeIndex({str(ref_81): frozenset({"texture/custom/missing_tank.dds"})})

    report = LogDiagnosticsService().scan(
        docs_root,
        options_path=options_path,
        active_records=(rec_81,),
        available_records=(rec_81,),
        index=fake_index,
        steam_shader_cache_dir=steam_cache,
    )

    rule_ids = {item.finding.rule_id for item in report.findings}
    assert {
        "disabled-missing-mod",
        "entity-or-bitmap-error",
        "gem-script-syntax-error",
        "gpu-dxgi-device-error",
        "out-of-memory",
    } <= rule_ids

    # 验证扩展 VFS 反查命中 entity-or-bitmap-error
    tex_finding = next(
        item for item in report.findings if item.finding.rule_id == "entity-or-bitmap-error"
    )
    assert ref_81 in tex_finding.finding.suspected_mods

    # 验证挂载快照对比
    assert report.mounted_comparison is not None
    assert report.mounted_comparison.matches_current_options is False
    assert "mod_111111:0" in report.mounted_comparison.only_in_log

    # 验证 Steam 缓存统计
    assert report.steam_shader_cache is not None
    assert report.steam_shader_cache.total_bytes == 6

    # 验证调用栈与错误上下文提取
    assert report.crash_evidence
    kinds = {line.kind for ev in report.crash_evidence for line in ev.lines}
    assert "call_stack" in kinds
    assert "error_context" in kinds


def test_diagnostics_page_triggers_static_audit_navigation(qtbot, tmp_path: Path) -> None:
    """DiagnosticsPage 选中带嫌疑 Mod 的发现时展示静态检查按钮并发射正确跳转载荷。"""
    app_paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    facade = WorkbenchFacade(app_paths)
    context = UiContext(facade, Translator(language="zh_CN"))
    page = DiagnosticsPage(context)
    qtbot.addWidget(page)

    from goh_mm.core.models import LogFinding
    from goh_mm.services.diagnostics_models import DiagnosticFinding, DiagnosticsReport

    target_ref = ModRef(ModSource.WORKSHOP, "2897299509")
    report = DiagnosticsReport(
        findings=(
            DiagnosticFinding(
                finding=LogFinding(
                    level="critical",
                    rule_id="gem-script-syntax-error",
                    title="GEM 脚本语法解析错误",
                    detail="语法错误",
                    source_file="game.log",
                    line_number=12,
                    suspected_mods=(target_ref,),
                    suggestion="运行静态检查",
                ),
                raw_excerpt="Unexpected EOF",
                certainty="candidate",
                vfs_lookup_status="indexed_match",
            ),
        ),
        render_settings=None,
        cache_info=None,
        third_party_files=(),
        scanned_files=(),
        issues=(),
        scanned_at=1,
    )
    page.show()
    page._report = report
    page._render_report()
    assert page.findings_tree.topLevelItemCount() >= 1
    first = page.findings_tree.topLevelItem(0)
    page.findings_tree.setCurrentItem(first)
    assert page.static_audit_action_button.isVisible() is True

    navigated: list[tuple[str, object]] = []
    context.navigate.connect(lambda p, payload: navigated.append((p, payload)))
    page.static_audit_action_button.click()
    assert navigated == [
        ("conflicts", {"tab": "static_audit", "ref": target_ref, "auto_run": True})
    ]
    context.shutdown()
    context.shutdown()
