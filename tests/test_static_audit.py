"""v1.6.0 {delete} 抹除冲突分析、冲突解读卡片与 L1-L3 分层静态检查测试。"""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import (
    AppConfig,
    ConfigPaths,
    ConflictSeverity,
    ModRecord,
    ModRef,
    ModSource,
    VersionCompat,
)
from goh_mm.i18n.translator import Translator
from goh_mm.services.config_service import ConfigService
from goh_mm.services.conflict_service import ConflictService, explain_conflict
from goh_mm.services.static_audit_service import (
    StaticAuditService,
    audit_gem_delimiters,
    audit_po_text,
)
from goh_mm.services.vfs_index_service import VfsIndexService
from goh_mm.ui.context import UiContext
from goh_mm.ui.pages.conflicts_page import ConflictsPage


def _fake_tga(width: int, height: int) -> bytes:
    # 18 字节未压缩 RGBA TGA 头 + 4 字节占位
    return struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, width, height, 32, 0) + b"\x00" * 4


def _fake_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def test_gem_delimiters_and_po_helpers() -> None:
    """轻词法器正确处理圆括号宏与注释，PO 校验捕获 Header 换行破坏。"""
    ok_script = '; comment with unpaired { (\n{squad\n\t(include "base.inc")\n\t{name "x;}"}\n}'
    assert audit_gem_delimiters(ok_script) is None

    bad_script = '{root\n\t(include "x.inc"\n}'
    err = audit_gem_delimiters(bad_script)
    assert err is not None

    bad_po = 'msgid ""\nmsgstr ""\n"Project: test\n"\n'
    po_err = audit_po_text(bad_po)
    assert po_err is not None

    # 兼容 GoH 社区汉化包 `;` 注释行与紧邻引号关键字
    good_po = (
        ";===================================\n"
        "; Strats\n"
        'msgid""\n'
        'msgstr""\n'
        '"Language: zh_CN\\n"\n'
        'msgctxt "desc/unit"\n'
        'msgid "Tank"\n'
        'msgstr "坦克"\n'
    )
    assert audit_po_text(good_po) is None

    # 检出上一条 msgid 缺少 msgstr 即开启新 msgid
    missing_msgstr_po = 'msgid ""\nmsgstr ""\nmsgid "a"\nmsgid "b"\nmsgstr "乙"\n'
    assert audit_po_text(missing_msgstr_po) is not None


def test_delete_conflict_analysis_and_explanation(tmp_path: Path) -> None:
    """{delete} 指令精准检测对前置 Mod 的抹除，并提供子系统解读。"""
    game_root = tmp_path / "game"
    (game_root / "resource").mkdir(parents=True)
    with zipfile.ZipFile(game_root / "resource" / "gamelogic.pak", "w") as zf:
        zf.writestr("entity/-vehicle/germany/pz4.def", "{entity}\n")
        zf.writestr("set/breed/mp/ger/rifle.set", "{breed}\n")

    mod_a_dir = tmp_path / "mods" / "mod_a"
    (mod_a_dir / "resource" / "entity" / "-vehicle" / "germany").mkdir(parents=True)
    (mod_a_dir / "resource" / "entity" / "-vehicle" / "germany" / "tiger.def").write_text(
        "{entity}\n", encoding="utf-8"
    )

    mod_b_dir = tmp_path / "mods" / "west81"
    (mod_b_dir / "resource").mkdir(parents=True)

    index = VfsIndexService(tmp_path / "vfs.sqlite3")
    ref_a = ModRef(ModSource.LOCAL, "mod_a")
    ref_b = ModRef(ModSource.WORKSHOP, "2897299509")
    index.index_vanilla(game_root)
    index.index_source(str(ref_a), mod_a_dir)
    index.index_source(str(ref_b), mod_b_dir)

    svc = ConflictService(index)
    delete_conflicts = svc.analyze_deletes(
        [ref_a, ref_b],
        {ref_b: ("resource/entity/-vehicle/germany/", "resource/set/breed/mp/ger/")},
    )
    assert len(delete_conflicts) == 2
    mod_hit = next(item for item in delete_conflicts if item.affected_mod == ref_a)
    assert mod_hit.severity is ConflictSeverity.HIGH
    assert mod_hit.affected_count == 1
    assert "entity/-vehicle/germany/tiger.def" in mod_hit.sample_paths

    vanilla_only = next(item for item in delete_conflicts if item.affected_mod is None)
    assert vanilla_only.overrides_vanilla is True
    assert vanilla_only.affected_count == 1

    # 无尾斜杠高危全局目录与路径折叠应判定为 CRITICAL
    from goh_mm.services.conflict_service import normalize_delete_prefix

    assert normalize_delete_prefix("/resource/set//breed/./presets/perks") == (
        "set/breed/presets/perks"
    )
    (mod_a_dir / "resource" / "set" / "breed" / "presets" / "perks").mkdir(parents=True)
    (mod_a_dir / "resource" / "set" / "breed" / "presets" / "perks" / "health.inc").write_text(
        "(define civilian 1)\n", encoding="utf-8"
    )
    index.index_source(str(ref_a), mod_a_dir)
    crit_deletes = svc.analyze_deletes(
        [ref_a, ref_b], {ref_b: ("resource/set/breed/presets/perks",)}
    )
    assert len(crit_deletes) == 1
    assert crit_deletes[0].severity is ConflictSeverity.CRITICAL

    # 测试 explain_conflict
    dummy_conflict = svc.analyze([ref_a, ref_b])
    assert dummy_conflict == ()
    from goh_mm.core.models import VfsConflict

    explained = explain_conflict(
        VfsConflict(
            vfs_path="set/multiplayer/units/conquest/inf_ger.set",
            severity=ConflictSeverity.HIGH,
            category="conquest_core",
            reason="覆盖",
            winner=ref_b,
            losers=(ref_a,),
            overrides_vanilla=True,
            vanilla_source="gamelogic.pak",
        )
    )
    assert "征服" in explained.subsystem
    assert "gamelogic.pak" in explained.vanilla_impact


def test_static_audit_rules_l1_l2_l3(tmp_path: Path) -> None:
    """L1+L2+L3 静态检查捕获全部实证缺陷，同时避免 player5 等误报。"""
    game_root = tmp_path / "game"
    (game_root / "resource").mkdir(parents=True)
    with zipfile.ZipFile(game_root / "resource" / "gamelogic.pak", "w") as zf:
        zf.writestr(
            "set/multiplayer/units/roster_conquest.set",
            '{roster\n\t(include "conquest/inf_ger.set")\n\t(include "conquest/inf_rus.set")\n}\n',
        )
        zf.writestr("set/multiplayer/units/conquest/inf_ger.set", "{inf}\n")

    mod_dir = game_root / "mods" / "bad mod"
    (mod_dir / "resource" / "set" / "breed" / "presets" / "perks").mkdir(parents=True)
    (mod_dir / "resource" / "set" / "multiplayer" / "units" / "conquest").mkdir(parents=True)
    (mod_dir / "resource" / "set" / "multiplayer" / "armies").mkdir(parents=True)
    (mod_dir / "resource" / "set" / "dynamic_campaign").mkdir(parents=True)
    (mod_dir / "resource" / "set" / "ability").mkdir(parents=True)
    (mod_dir / "resource" / "interface" / "scene" / "unit_icon_small").mkdir(parents=True)
    (mod_dir / "resource" / "interface" / "scene" / "unit_icon").mkdir(parents=True)
    (mod_dir / "resource" / "interface" / "scene" / "portrait_squad").mkdir(parents=True)
    (mod_dir / "localizations" / "ch" / "interface" / "text" / "desc").mkdir(parents=True)

    # 触发 L1 global-perk-missing-civilian
    (mod_dir / "resource" / "set" / "breed" / "presets" / "perks" / "health.inc").write_text(
        '(define "super_soldier" {"health" "200%"})\n', encoding="utf-8"
    )
    # 触发 L1 roster-conquest-missing-vanilla-include + L2 broken-include-target
    (mod_dir / "resource" / "set" / "multiplayer" / "units" / "roster_conquest.set").write_text(
        '{roster\n\t(include "conquest/inf_ger.set")\n\t(include "conquest/missing.set")\n}\n',
        encoding="utf-8",
    )
    # 触发 L1 invalid-sixth-army（player5 不应触发，army 5 触发）
    (mod_dir / "resource" / "set" / "multiplayer" / "armies" / "custom.set").write_text(
        "{player5 1}\n{army 5}\n", encoding="utf-8"
    )
    # 触发 L2 conquest-inf-tier-missing-r-rm
    (
        mod_dir / "resource" / "set" / "multiplayer" / "units" / "conquest" / "inf_custom.set"
    ).write_text(
        '{"mp/ger/late/sgt" ("inf_tier0" side(ger) period(late) cost(12.0))}\n',
        encoding="utf-8",
    )
    # 触发 L2 conquest-squad-arity-mismatch
    (
        mod_dir / "resource" / "set" / "multiplayer" / "units" / "conquest" / "units_custom.set"
    ).write_text(
        '("squad_with3types_conquest" side(ger) name(sq_test) c1(a:1) c2(b:2))\n',
        encoding="utf-8",
    )
    # 触发 L2 conquest-research-coord-collision
    (mod_dir / "resource" / "set" / "dynamic_campaign" / "unit_research_ger.set").write_text(
        '{positions\n\t{"sq_a(ger)" 0 3}\n\t{"sq_b(ger)" 0 3}\n}\n', encoding="utf-8"
    )
    # 触发 L2 veterancy-level-overflow
    (mod_dir / "resource" / "set" / "ability" / "veterancy.set").write_text(
        '{veterancy\n\t{"lvl_16" 1}\n}\n', encoding="utf-8"
    )
    # 触发 L2 po-format-invalid
    (mod_dir / "localizations" / "ch" / "interface" / "text" / "desc" / "desc_mod.po").write_text(
        'msgid ""\nmsgstr ""\n"Project: x\n"\n', encoding="utf-8"
    )

    # 普通 Skirmish 遭遇战 inf_*.set 不应触发征服 r()/rm() 误报
    (mod_dir / "resource" / "set" / "multiplayer" / "units" / "late").mkdir(parents=True)
    (mod_dir / "resource" / "set" / "multiplayer" / "units" / "late" / "inf_ger.set").write_text(
        '{"mp/ger/late/rifle" ("inf_tier0" side(ger) period(late) cost(8.0))}\n',
        encoding="utf-8",
    )

    # 通过 file_id + 非零补丁后缀 :1 声明的前置应视为已满足
    dep_ref = ModRef(ModSource.LOCAL, "custom_dep_folder")
    dep_record = ModRecord(
        ref=dep_ref,
        folder_path=mod_dir,
        display_name="Custom Dep",
        raw_name="Custom Dep",
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.COMPATIBLE,
        file_id="99887766",
    )

    # 触发 L3 buy-icon-format-mismatch（PNG 伪装 .tga）
    (
        mod_dir / "resource" / "interface" / "scene" / "unit_icon_small" / "sq_test(ger)_00.tga"
    ).write_bytes(_fake_png(112, 48))
    (
        mod_dir / "resource" / "interface" / "scene" / "unit_icon" / "sq_test(ger)_00.tga"
    ).write_bytes(_fake_tga(144, 72))
    (
        mod_dir / "resource" / "interface" / "scene" / "portrait_squad" / "sq_test(ger)_00.png"
    ).write_bytes(_fake_png(112, 140))

    ref = ModRef(ModSource.LOCAL, "bad mod")
    record = ModRecord(
        ref=ref,
        folder_path=mod_dir,
        display_name="Bad Mod",
        raw_name="Bad Mod",
        raw_desc="",
        tags=(),
        requires=("missing_dep_mod", "99887766:1"),
        min_game_version="1.070",
        max_game_version="1.069",
        version_compat=VersionCompat.FUTURE,
        folder_name_valid=False,
        folder_name_issue="包含空格",
    )

    index = VfsIndexService(tmp_path / "vfs2.sqlite3")
    index.index_vanilla(game_root)
    index.index_source(str(ref), mod_dir)

    report = StaticAuditService(index).audit(
        records=[record],
        all_catalogue_records=[record, dep_record],
        active_refs=[ref],
        depth="deep",
    )
    rule_ids = {f.rule_id for f in report.findings}
    assert {
        "local-folder-name-invalid",
        "mod-info-version-range",
        "mod-info-missing-require",
        "global-perk-missing-civilian",
        "roster-conquest-missing-vanilla-include",
        "invalid-sixth-army",
        "broken-include-target",
        "conquest-inf-tier-missing-r-rm",
        "conquest-squad-arity-mismatch",
        "conquest-research-coord-collision",
        "veterancy-level-overflow",
        "po-format-invalid",
        "buy-icon-format-mismatch",
    } <= rule_ids
    # 验证普通遭遇战路径不触发征服规则，且已通过 file_id:1 匹配的依赖不误报
    assert not any(
        f.rule_id == "conquest-inf-tier-missing-r-rm" and "late/inf_ger.set" in f.vfs_path
        for f in report.findings
    )
    missing_req_details = [
        f.detail for f in report.findings if f.rule_id == "mod-info-missing-require"
    ]
    assert len(missing_req_details) == 1
    assert "99887766" not in missing_req_details[0]


def test_conflicts_page_has_static_audit_tab(qtbot, tmp_path: Path) -> None:
    """ConflictsPage 正确挂载三标签页并可通过 open_static_audit_for 运行静态检查。"""
    game_root = tmp_path / "game"
    local_root = game_root / "mods"
    ws_root = tmp_path / "ws"
    docs_root = tmp_path / "docs"
    profile_dir = docs_root / "profiles" / "offline"
    for p in (game_root / "resource", local_root / "demo_mod" / "resource", ws_root, profile_dir):
        p.mkdir(parents=True)
    with zipfile.ZipFile(game_root / "resource" / "gamelogic.pak", "w") as zf:
        zf.writestr("set/ballistics.set", "{ballistics}\n")
    (local_root / "demo_mod" / "mod.info").write_text('{mod {name "Demo Mod"}}', encoding="utf-8")
    (local_root / "demo_mod" / "resource" / "set").mkdir(parents=True)
    (local_root / "demo_mod" / "resource" / "set" / "broken.set").write_text(
        "{unclosed\n", encoding="utf-8"
    )
    (profile_dir / "options.set").write_text('{options\n\t{mods\n\t\t"demo_mod:0"\n\t}\n}\n')
    (profile_dir / "settings.set").write_text('{settings\n\t{lastGameVersion "1.069.0"}\n}\n')

    app_paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    cfg_service = ConfigService(app_paths.config_file)
    cfg = AppConfig.default()
    cfg_service.save(
        AppConfig(
            schema_version=cfg.schema_version,
            paths=ConfigPaths(
                game_path=game_root,
                local_mods_path=local_root,
                workshop_path=ws_root,
                docs_path=docs_root,
                active_profile_id="offline",
            ),
            ui=cfg.ui,
            launcher=cfg.launcher,
            safety=cfg.safety,
            presets=cfg.presets,
            update=cfg.update,
        )
    )
    facade = WorkbenchFacade(app_paths)
    facade.refresh()

    context = UiContext(facade, Translator(language="zh_CN"))
    page = ConflictsPage(context)
    qtbot.addWidget(page)
    assert page.tabs.count() == 3

    demo_ref = ModRef(ModSource.LOCAL, "demo_mod")
    page.open_static_audit_for(demo_ref, auto_run=True)
    qtbot.waitUntil(lambda: page._audit_report is not None, timeout=5000)

    assert page.tabs.currentIndex() == 2
    assert page.audit_table.rowCount() >= 1
    assert "gem-syntax-unbalanced" in page.audit_detail_text.toPlainText()
    context.shutdown()
