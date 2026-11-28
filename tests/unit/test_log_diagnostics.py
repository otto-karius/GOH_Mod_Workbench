"""日志诊断、渲染环境体检与着色器缓存清理测试。"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.constants import LOG_DIAGNOSTIC_RULES
from goh_mm.core.exceptions import ProcessRunningError
from goh_mm.core.models import (
    LogFinding,
    ModRecord,
    ModRef,
    ModSource,
    SaveModItemStatus,
    SaveModReport,
    VersionCompat,
)
from goh_mm.services import log_diagnostics_service as diagnostics_module
from goh_mm.services.diagnostics_models import DiagnosticFinding, DiagnosticsReport
from goh_mm.services.log_diagnostics_service import CacheSafetyError, LogDiagnosticsService


def _rule(rule_id: str):
    return next(item for item in LOG_DIAGNOSTIC_RULES if item.rule_id == rule_id)


def _record(
    mod_id: str,
    *,
    source: ModSource = ModSource.LOCAL,
    requires: tuple[str, ...] = (),
    version_compat: VersionCompat = VersionCompat.ANY,
) -> ModRecord:
    ref = ModRef(source, mod_id)
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixtures") / mod_id,
        display_name=mod_id,
        raw_name=mod_id,
        raw_desc="",
        tags=(),
        requires=requires,
        min_game_version=None,
        max_game_version=None,
        version_compat=version_compat,
    )


def _save_report(
    path: Path,
    *,
    save_kind: str = "campaign",
    statuses: tuple[tuple[str, str], ...] = (),
    active_tokens: tuple[str, ...] = (),
) -> SaveModReport:
    items = tuple(
        SaveModItemStatus(
            token=token,
            status=status,  # type: ignore[arg-type]
            resolved_ref=(
                ModRef(ModSource.LOCAL, token.split(":", maxsplit=1)[0])
                if status in {"ready", "order_diff"}
                else None
            ),
            expected_position=index,
            current_position=(active_tokens.index(token) if token in active_tokens else None),
        )
        for index, (token, status) in enumerate(statuses)
    )
    overall = "ready"
    values = {status for _, status in statuses}
    if "missing_or_mismatch" in values:
        overall = "missing_or_mismatch"
    elif "inactive" in values:
        overall = "inactive"
    elif "order_diff" in values:
        overall = "order_diff"
    return SaveModReport(
        save_path=path,
        save_kind=save_kind,  # type: ignore[arg-type]
        save_name=path.stem,
        game_version="1.069.0",
        timestamp=0,
        army="ger",
        enemy_army="rus",
        region="test",
        difficulty="normal",
        played_games=0,
        required_tokens=tuple(token for token, _ in statuses),
        item_statuses=items,
        overall_status=overall,  # type: ignore[arg-type]
        saveinfo_version=9,
    )


def _write_log(path: Path, data: str | bytes, *, encoding: str = "utf-8") -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = data.encode(encoding) if isinstance(data, str) else data
    path.write_bytes(raw)
    return raw


class _StoppedGuard:
    def __init__(self) -> None:
        self.calls = 0

    def ensure_stopped(self) -> None:
        self.calls += 1


class _RunningGuard:
    def ensure_stopped(self) -> None:
        raise ProcessRunningError("call_to_arms.exe", 1234)


class _SecondCallRunningGuard:
    def __init__(self) -> None:
        self.calls = 0

    def ensure_stopped(self) -> None:
        self.calls += 1
        if self.calls == 2:
            raise ProcessRunningError("call_to_arms_ed.exe", 5678)


class _Index:
    def __init__(self, paths: dict[str, frozenset[str]], indexed: set[str]) -> None:
        self._paths = paths
        self._indexed = indexed

    def source_summary(self, source_key: str) -> object | None:
        return object() if source_key in self._indexed else None

    def paths_for_source(self, source_key: str) -> frozenset[str]:
        return self._paths.get(source_key, frozenset())


def test_scan_decodes_mixed_logs_and_keeps_latest_five_crash_logs(tmp_path: Path) -> None:
    """混合编码日志应逐行解码，崩溃文件按最新时间只取五份。"""
    docs = tmp_path / "docs"
    game_log = docs / "log" / "game.log"
    game_log.parent.mkdir(parents=True)
    game_log.write_bytes(
        b"CALL TO ARMS - GATES OF HELL - v1.069.0\r\n"
        + "中文初始化\r\n".encode("gb18030")
        + b'Enumerator : can\'t find "enumerator" bones\r\n'
    )
    minidumps = docs / "log" / "minidumps"
    minidumps.mkdir()
    for index in range(6):
        path = minidumps / f"{index}.crash.mdmp.log"
        path.write_text(f"crash {index}\r\n", encoding="utf-8")
        os.utime(path, (100 + index, 100 + index))

    report = LogDiagnosticsService(rules=()).scan(docs)

    assert len(report.scanned_files) == 6
    assert report.scanned_files[0] == game_log
    assert tuple(path.name for path in report.scanned_files[1:]) == (
        "5.crash.mdmp.log",
        "4.crash.mdmp.log",
        "3.crash.mdmp.log",
        "2.crash.mdmp.log",
        "1.crash.mdmp.log",
    )

    noise_report = LogDiagnosticsService(rules=(_rule("enumerator-noise"),)).scan(docs)
    noise = next(
        item for item in noise_report.findings if item.finding.rule_id == "enumerator-noise"
    )
    assert noise.finding.level == "noise"
    assert noise.finding.line_number == 3
    assert "Enumerator" in noise.raw_excerpt


def test_match_all_requires_patterns_in_the_same_file_context(tmp_path: Path) -> None:
    """跨文件拼凑两个模式不能形成动态征服崩溃候选。"""
    minidumps = tmp_path / "docs" / "log" / "minidumps"
    combined = minidumps / "combined.crash.mdmp.log"
    partial = minidumps / "partial.crash.mdmp.log"
    segmented = minidumps / "segmented.crash.mdmp.log"
    _write_log(
        combined,
        "CALL TO ARMS\r\n"
        "***************** Exception *****************\r\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n"
        "> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )
    _write_log(partial, "EXCEPTION_ACCESS_VIOLATION read at 0x2\r\n")
    _write_log(
        segmented,
        "***************** Exception *****************\r\n"
        "> gui:dialog:ku(load_dynamic_campaign)\r\n"
        "***************** Exception *****************\r\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x3\r\n",
    )
    os.utime(combined, (200, 200))
    os.utime(partial, (100, 100))
    os.utime(segmented, (300, 300))

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(tmp_path / "docs")
    matches = [item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"]

    assert len(matches) == 1
    assert matches[0].finding.source_file == str(combined)
    assert matches[0].finding.line_number == 3
    assert "load_dynamic_campaign" in matches[0].raw_excerpt


def test_match_all_does_not_cross_a_new_startup_boundary(tmp_path: Path) -> None:
    """两次相邻启动日志不能只因上下文距离较近而被拼成同一崩溃。"""
    log = tmp_path / "log" / "game.log"
    _write_log(
        log,
        "\r\n".join(
            (
                "CALL TO ARMS - GATES OF HELL - v1.069.0",
                "EXCEPTION_ACCESS_VIOLATION read at 0x1234",
                *("ordinary line" for _ in range(198)),
                "CALL TO ARMS - GATES OF HELL - v1.069.0",
                "> gui:dialog:ku(load_dynamic_campaign)",
            )
        )
        + "\r\n",
    )

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(tmp_path)

    assert not any(item.finding.rule_id == "dynamic-campaign-crash" for item in report.findings)


def test_crash_evidence_is_structured_with_real_lines_and_segment_boundaries(
    tmp_path: Path,
) -> None:
    """通用崩溃证据须保留异常、终止、AV、GUI 和版本行及原始行号。"""
    log = tmp_path / "log" / "minidumps" / "fixture.crash.mdmp.log"
    _write_log(
        log,
        "***************** Exception *****************\r\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x1234\r\n"
        "> gui:dialog:ku(load_dynamic_campaign)\r\n"
        "Program will be terminated.\r\n"
        "Product: CALL TO ARMS - GATES OF HELL - v1.069.0 - standard x64\r\n",
    )

    report = LogDiagnosticsService(rules=()).scan(tmp_path)

    assert len(report.crash_evidence) == 1
    evidence = report.crash_evidence[0]
    assert evidence.source_file == str(log)
    assert evidence.start_line == 1
    assert [line.kind for line in evidence.lines] == [
        "exception_marker",
        "access_violation",
        "gui_stack",
        "termination",
        "version_header",
    ]
    assert [line.line_number for line in evidence.lines] == [1, 2, 3, 4, 5]


def test_new_startup_version_is_not_attached_to_previous_crash(tmp_path: Path) -> None:
    """异常后若版本行继续出现新会话初始化内容，该版本不能回填到旧崩溃。"""
    log = tmp_path / "log" / "minidumps" / "restart.crash.mdmp.log"
    _write_log(
        log,
        "***************** Exception *****************\r\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x1234\r\n"
        "> gui:dialog:ku(load_dynamic_campaign)\r\n"
        "Program will be terminated.\r\n"
        "Product: CALL TO ARMS - GATES OF HELL - v1.070.0 - standard x64\r\n"
        "Initializing new session\r\n"
        "Initializing Steam\r\n",
    )

    report = LogDiagnosticsService(rules=()).scan(tmp_path)

    assert len(report.crash_evidence) == 1
    assert all(line.kind != "version_header" for line in report.crash_evidence[0].lines)


def test_dynamic_campaign_crash_without_save_reports_does_not_claim_mod_switch(
    tmp_path: Path,
) -> None:
    """没有存档报告时只保留崩溃候选，并明确具体 .sav 与因果证据不足。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "***************** Exception *****************\r\n"
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n"
        "> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(tmp_path)
    finding = next(
        item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
    )

    assert finding.save_association is not None
    assert finding.save_association.status == "no_save_reports"
    assert finding.save_association.specific_save_identified is False
    assert finding.save_association.baseline_source == "unavailable"
    assert "未指定具体 .sav" in finding.save_association.message
    assert "证据不足" in finding.finding.detail
    assert "已证明" not in finding.finding.detail


def test_dynamic_campaign_crash_ready_save_does_not_claim_mod_switch(tmp_path: Path) -> None:
    """绑定 ready 的存档不能被解释为 Mod 切换根因。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )
    ready = _save_report(
        tmp_path / "profiles" / "offline" / "campaign" / "ready.sav",
        statuses=(("max_menu:0", "ready"),),
        active_tokens=("max_menu:0",),
    )

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(
        tmp_path,
        available_records=(_record("max_menu"),),
        save_reports=(ready,),
        active_tokens=("max_menu:0",),
    )
    finding = next(
        item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
    )

    assert finding.save_association is not None
    assert finding.save_association.status == "no_binding_difference"
    assert finding.save_association.baseline_source == "explicit_active_tokens"
    assert "不是崩溃发生时的历史" in finding.save_association.baseline_note
    assert finding.save_association.candidates == ()
    assert "没有明确 Mod 切换证据" in finding.finding.detail


def test_dynamic_campaign_crash_reports_binding_differences_without_causality(
    tmp_path: Path,
) -> None:
    """存在绑定差异时只输出候选存档/token，并明确日志未关联具体 sav。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )
    changed = _save_report(
        tmp_path / "profiles" / "offline" / "campaign" / "changed.sav",
        statuses=(("max_menu:0", "ready"), ("removed_mod:0", "missing_or_mismatch")),
        active_tokens=("max_menu:0",),
    )
    unrelated_kind = _save_report(
        tmp_path / "profiles" / "offline" / "save" / "manual.sav",
        save_kind="save",
        statuses=(("other:0", "missing_or_mismatch"),),
    )

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(
        tmp_path,
        available_records=(_record("max_menu"),),
        save_reports=(changed, unrelated_kind),
        active_tokens=("max_menu:0",),
    )
    finding = next(
        item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
    )

    association = finding.save_association
    assert association is not None
    assert association.status == "candidate_differences"
    assert association.specific_save_identified is False
    assert len(association.candidates) == 1
    candidate = association.candidates[0]
    assert candidate.save_path == changed.save_path
    assert candidate.ready_tokens == ("max_menu:0",)
    assert candidate.missing_or_mismatch_tokens == ("removed_mod:0",)
    assert "removed_mod:0" in candidate.missing_saved_tokens
    assert "未指定具体 .sav" in association.message
    assert "候选" in finding.finding.detail


def test_save_binding_distinguishes_all_four_engine_states(tmp_path: Path) -> None:
    """候选关联必须分别保留 ready/order_diff/inactive/missing_or_mismatch。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )
    available = (
        _record("same"),
        _record("first"),
        _record("second"),
        _record("installed"),
        _record("other"),
    )
    service = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),))

    def association(report: SaveModReport, active: tuple[str, ...]):
        diagnostics = service.scan(
            tmp_path,
            available_records=available,
            active_tokens=active,
            save_reports=(report,),
        )
        finding = next(
            item
            for item in diagnostics.findings
            if item.finding.rule_id == "dynamic-campaign-crash"
        )
        assert finding.save_association is not None
        return finding.save_association

    ready = association(
        _save_report(
            tmp_path / "campaign" / "ready.sav",
            statuses=(("same:0", "ready"),),
            active_tokens=("same:0",),
        ),
        ("same:0",),
    )
    order = association(
        _save_report(
            tmp_path / "campaign" / "order.sav",
            statuses=(("first:0", "order_diff"), ("second:0", "order_diff")),
            active_tokens=("second:0", "first:0"),
        ),
        ("second:0", "first:0"),
    )
    inactive = association(
        _save_report(
            tmp_path / "campaign" / "inactive.sav",
            statuses=(("installed:0", "inactive"),),
            active_tokens=(),
        ),
        ("other:0",),
    )
    missing = association(
        _save_report(
            tmp_path / "campaign" / "missing.sav",
            statuses=(("missing:0", "missing_or_mismatch"),),
            active_tokens=(),
        ),
        ("other:0",),
    )

    assert ready.status == "no_binding_difference"
    assert order.candidates[0].order_diff_tokens == ("first:0", "second:0")
    assert inactive.candidates[0].inactive_tokens == ("installed:0",)
    assert inactive.candidates[0].extra_active_tokens == ("other:0",)
    assert {ref.mod_id for ref in inactive.candidates[0].changed_refs} == {
        "installed",
        "other",
    }
    assert missing.candidates[0].missing_or_mismatch_tokens == ("missing:0",)


def test_save_binding_reads_saved_options_tokens_when_explicit_baseline_is_absent(
    tmp_path: Path,
) -> None:
    """未传 active_tokens 时只读取 options.set，不读取 draft。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )
    options = tmp_path / "profiles" / "offline" / "options.set"
    options.parent.mkdir(parents=True)
    options.write_bytes(b'{options {mods "same:0"}}')
    save = _save_report(
        tmp_path / "profiles" / "offline" / "campaign" / "same.sav",
        statuses=(("same:0", "ready"),),
        active_tokens=("same:0",),
    )

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(
        tmp_path,
        options_path=options,
        active_records=(_record("draft_only"),),
        available_records=(_record("same"),),
        save_reports=(save,),
    )
    finding = next(
        item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
    )

    assert finding.save_association is not None
    assert finding.save_association.baseline_source == "options_set"
    assert finding.save_association.status == "no_binding_difference"
    assert not any(ref.mod_id == "draft_only" for ref in finding.finding.suspected_mods)


def test_explicit_saved_tokens_override_draft_records_for_vfs_suspects(
    tmp_path: Path,
) -> None:
    """提供完整 catalogue 和真实 token 基准时，VFS 疑似来源也不能取 draft。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "define not found: set/breed/presets/perks/health.inc\r\n",
    )
    actual = _record("actual_active")
    draft = _record("draft_only")
    index = _Index(
        {
            str(actual.ref): frozenset({"set/breed/presets/perks/health.inc"}),
            str(draft.ref): frozenset({"set/breed/presets/perks/health.inc"}),
        },
        {str(actual.ref), str(draft.ref)},
    )

    report = LogDiagnosticsService(rules=(_rule("missing-reference"),)).scan(
        tmp_path,
        available_records=(actual, draft),
        active_tokens=("actual_active:0",),
        active_records=(draft,),
        index=index,
    )
    finding = next(item for item in report.findings if item.finding.rule_id == "missing-reference")

    assert finding.finding.suspected_mods == (actual.ref,)


def test_dependency_rules_attach_structured_cycle_missing_and_version_evidence(
    tmp_path: Path,
) -> None:
    """依赖环、未安装和版本停用必须分规则并附带可用结构证据。"""
    docs = tmp_path / "docs"
    cycle_a = _record("cycle_a", requires=("cycle_b",))
    cycle_b = _record("cycle_b", requires=("cycle_a",))
    missing = _record("missing_parent", requires=("absent_mod",))
    outdated = _record("old_mod", version_compat=VersionCompat.OUTDATED)

    _write_log(
        docs / "log" / "game.log",
        "Possible cyclic dependency\r\n"
        "模组 absent_mod 已关闭：未安装\r\n"
        "disabled_warning old_mod\r\n",
    )
    report = LogDiagnosticsService(
        rules=(
            _rule("dependency-cycle"),
            _rule("disabled-missing-mod"),
            _rule("disabled-version-mismatch"),
        )
    ).scan(
        docs,
        available_records=(cycle_a, cycle_b, missing, outdated),
        active_tokens=(
            "cycle_a:0",
            "cycle_b:0",
            "missing_parent:0",
            "old_mod:0",
        ),
    )

    findings = {item.finding.rule_id: item for item in report.findings}
    cycle_finding = findings["dependency-cycle"]
    missing_finding = findings["disabled-missing-mod"]
    version_finding = findings["disabled-version-mismatch"]
    assert cycle_finding.dependency_evidence[0].status == "linked"
    assert set(cycle_finding.dependency_evidence[0].refs) == {
        cycle_a.ref,
        cycle_b.ref,
    }
    assert missing_finding.dependency_evidence[0].status == "linked"
    assert missing_finding.dependency_evidence[0].refs == (missing.ref,)
    assert version_finding.dependency_evidence[0].status == "linked"
    assert version_finding.dependency_evidence[0].refs == (outdated.ref,)


def test_dependency_rule_without_records_states_evidence_is_insufficient(
    tmp_path: Path,
) -> None:
    """只有日志关键词、没有可用依赖证据时必须明确证据不足。"""
    docs = tmp_path / "docs"
    _write_log(docs / "log" / "game.log", "Possible cyclic dependency\r\n")

    draft_cycle_a = _record("draft_cycle_a", requires=("draft_cycle_b",))
    draft_cycle_b = _record("draft_cycle_b", requires=("draft_cycle_a",))
    finding = next(
        item
        for item in LogDiagnosticsService(rules=(_rule("dependency-cycle"),))
        .scan(
            docs,
            active_records=(draft_cycle_a, draft_cycle_b),
        )
        .findings
        if item.finding.rule_id == "dependency-cycle"
    )

    assert finding.dependency_evidence[0].status == "insufficient"
    assert finding.dependency_evidence[0].tokens == ()
    assert "证据不足" in finding.finding.detail
    assert finding.finding.suspected_mods == ()


def test_save_association_without_installed_catalogue_or_saved_tokens_is_unavailable(
    tmp_path: Path,
) -> None:
    """缺少完整 installed catalogue 或真实 token 基准时不得用 draft 推断状态。"""
    _write_log(
        tmp_path / "log" / "game.log",
        "EXCEPTION_ACCESS_VIOLATION read at 0x1\r\n> gui:dialog:ku(load_dynamic_campaign)\r\n",
    )
    report_with_difference = _save_report(
        tmp_path / "profiles" / "offline" / "campaign" / "unknown.sav",
        statuses=(("some_mod:0", "missing_or_mismatch"),),
    )

    report = LogDiagnosticsService(rules=(_rule("dynamic-campaign-crash"),)).scan(
        tmp_path,
        active_records=(_record("draft_only"),),
        save_reports=(report_with_difference,),
    )
    finding = next(
        item for item in report.findings if item.finding.rule_id == "dynamic-campaign-crash"
    )

    assert finding.save_association is not None
    assert finding.save_association.status == "baseline_unavailable"
    assert finding.save_association.candidates == ()
    assert "draft" in finding.save_association.message
    assert finding.finding.suspected_mods == ()


@settings(max_examples=250, deadline=None)
@given(occurrences=st.integers(min_value=0, max_value=1000))
def test_no_breed_rule_requires_a_consecutive_threshold_run(occurrences: int) -> None:
    """no-breed 只在连续至少 10 行时形成一条 warning 候选。"""
    with tempfile.TemporaryDirectory() as temporary:
        docs = Path(temporary) / "docs"
        lines = ["no breed found for the human: soldier\r\n"] * occurrences
        _write_log(docs / "log" / "game.log", b"".join(line.encode() for line in lines))
        service = LogDiagnosticsService(
            rules=(_rule("no-breed-cleanup-chain"),),
            cache_size_warning_bytes=1,
            cache_age_warning_days=1,
        )

        findings = [
            item
            for item in service.scan(docs).findings
            if item.finding.rule_id == "no-breed-cleanup-chain"
        ]

    assert bool(findings) is (occurrences >= 10)
    if findings:
        assert findings[0].finding.level == "warning"
        assert findings[0].certainty == "candidate"
        assert "候选" in findings[0].finding.title


def test_interrupted_no_breed_runs_do_not_cross_threshold(tmp_path: Path) -> None:
    """两次较短 no-breed 连续段不能拼成一次超过 10 条的预警。"""
    docs = tmp_path / "docs"
    data = (
        "no breed found for the human: soldier\r\n" * 5
        + "ordinary line\r\n"
        + "no breed found for the human: soldier\r\n" * 5
    )
    _write_log(docs / "log" / "game.log", data)

    report = LogDiagnosticsService(rules=(_rule("no-breed-cleanup-chain"),)).scan(docs)

    assert not any(item.finding.rule_id == "no-breed-cleanup-chain" for item in report.findings)


def test_missing_reference_reverse_lookup_only_uses_indexed_exact_source(tmp_path: Path) -> None:
    """缺失引用只能反查真实已索引来源，不能凭显示名替代。"""
    docs = tmp_path / "docs"
    game_log = docs / "log" / "game.log"
    _write_log(game_log, "define not found: set/breed/presets/perks/health.inc\r\n")
    first = _record("first")
    second = _record("second")
    index = _Index(
        {
            str(first.ref): frozenset({"set/breed/presets/perks/health.inc"}),
            str(second.ref): frozenset({"set/unrelated.set"}),
        },
        {str(first.ref), str(second.ref)},
    )

    report = LogDiagnosticsService(rules=(_rule("missing-reference"),)).scan(
        docs,
        active_records=(first, second),
        index=index,
    )
    match = next(item for item in report.findings if item.finding.rule_id == "missing-reference")

    assert match.finding.suspected_mods == (first.ref,)
    assert match.vfs_lookup_status == "indexed_match"

    unavailable = LogDiagnosticsService(rules=(_rule("missing-reference"),)).scan(
        docs,
        active_records=(first, second),
        index=_Index({}, set()),
    )
    unresolved = next(
        item for item in unavailable.findings if item.finding.rule_id == "missing-reference"
    )
    assert unresolved.finding.suspected_mods == ()
    assert unresolved.vfs_lookup_status == "index_unavailable"


def test_scan_reports_render_settings_cache_thresholds_and_third_party_clues(
    tmp_path: Path,
) -> None:
    """渲染设置、缓存阈值与注入文件都只作为环境候选线索。"""
    docs = tmp_path / "docs"
    options = docs / "profiles" / "offline" / "options.set"
    options.parent.mkdir(parents=True)
    options.write_bytes(
        b"{options\r\n"
        b"\t{video\r\n"
        b'\t\t{adapter "Test GPU"}\r\n'
        b'\t\t{resolution {custom_mode "1280x720"}}\r\n'
        b"\t\t{window_mode windowed_fullscreen}\r\n"
        b'\t\t{antialiasing "8x"}\r\n'
        b"\t}\r\n"
        b"}\r\n"
    )
    cache_file = docs / "shader_cache" / "dx11.0" / "cache.bin"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(b"12345678")
    old = time.time() - 3 * 86400
    os.utime(cache_file, (old, old))
    binaries = tmp_path / "game" / "binaries" / "x64"
    binaries.mkdir(parents=True)
    (binaries / "dxgi.dll").write_bytes(b"proxy")
    (binaries / "helper.dll").write_bytes(b"ordinary")

    report = LogDiagnosticsService(
        rules=(_rule("high-antialiasing"),),
        cache_size_warning_bytes=4,
        cache_age_warning_days=1,
    ).scan(docs, game_root=tmp_path / "game")

    assert report.render_settings is not None
    assert report.render_settings.adapter == "Test GPU"
    assert report.render_settings.resolution == "1280x720"
    assert report.render_settings.antialiasing == "8x"
    assert report.cache_info is not None
    assert report.cache_info.file_count == 1
    assert report.cache_info.total_bytes == 8
    assert report.cache_info.size_warning
    assert report.cache_info.age_warning
    assert tuple(item.relative_path for item in report.third_party_files) == ("dxgi.dll",)
    rule_ids = {item.finding.rule_id for item in report.findings}
    assert {
        "high-antialiasing",
        "shader-cache-size-warning",
        "shader-cache-age-warning",
        "third-party-binary",
    } <= rule_ids


@pytest.mark.parametrize(("mode", "expected"), [("desktop", "desktop"), ("custom", "1280x720")])
def test_render_resolution_uses_active_mode(
    tmp_path: Path,
    mode: str,
    expected: str,
) -> None:
    """desktop 模式不能误报历史 custom_mode。"""
    docs = tmp_path / "docs"
    options = docs / "options.set"
    options.parent.mkdir(parents=True)
    options.write_text(
        '{options {video {resolution {custom_mode "1280x720"} {mode ' + mode + "}}}}",
        encoding="utf-8",
    )

    report = LogDiagnosticsService(rules=()).scan(docs, options_path=options)

    assert report.render_settings is not None
    assert report.render_settings.resolution == expected


def test_export_report_redacts_windows_paths_and_does_not_modify_log(tmp_path: Path) -> None:
    """默认导出必须脱敏用户名路径，原日志保持原字节。"""
    docs = tmp_path / "docs"
    log_path = docs / "log" / "game.log"
    original = _write_log(log_path, 'Enumerator : can\'t find "enumerator" bones\r\n')
    report = LogDiagnosticsService(rules=(_rule("enumerator-noise"),)).scan(docs)
    destination = tmp_path / "report.json"

    LogDiagnosticsService.export_report(report, destination)

    exported = destination.read_text(encoding="utf-8")
    assert Path.home().name not in exported
    assert "<USER>" in exported
    assert log_path.read_bytes() == original


def test_export_redacts_forward_and_backslash_windows_paths_case_insensitively(
    tmp_path: Path,
) -> None:
    """c:\\USERS\\Name 与 c:/Users/name 两种写法都必须脱敏。"""
    findings = tuple(
        DiagnosticFinding(
            finding=LogFinding(
                level="noise",
                rule_id="fixture",
                title="测试",
                detail="测试",
                source_file=path,
                line_number=1,
                suspected_mods=(),
                suggestion="无",
            ),
            raw_excerpt=path,
            certainty="noise",
            vfs_lookup_status="not_requested",
        )
        for path in ("c:\\USERS\\Example_Name\\game.log", "C:/Users/example_name/game.log")
    )
    report = DiagnosticsReport(
        findings=findings,
        render_settings=None,
        cache_info=None,
        third_party_files=(),
        scanned_files=(),
        issues=(),
        scanned_at=0,
    )
    destination = tmp_path / "redacted.json"

    LogDiagnosticsService.export_report(report, destination)

    exported = destination.read_text(encoding="utf-8")
    assert "Example_Name" not in exported
    assert "example_name" not in exported
    assert exported.count("<USER>") >= 2


def test_clear_shader_cache_backs_up_verifies_and_keeps_empty_root(tmp_path: Path) -> None:
    """成功清理必须先完整备份、校验 SHA 并保留空 shader_cache。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    (cache / "dx11.0").mkdir(parents=True)
    (cache / "dx11.0" / "a.bin").write_bytes(b"alpha")
    (cache / "b.bin").write_bytes(b"beta")
    (cache / "empty").mkdir()
    backup_root = tmp_path / "backups"
    progress: list[tuple[int, int]] = []
    guard = _StoppedGuard()

    result = LogDiagnosticsService.clear_shader_cache(
        docs,
        backup_root,
        guard=guard,
        progress=lambda current, total: progress.append((current, total)),
    )

    assert result.cleared
    assert result.backup_path is not None
    assert result.backup_path.name.startswith("shader_cache-")
    assert cache.is_dir()
    assert tuple(cache.iterdir()) == ()
    assert (result.backup_path / "dx11.0" / "a.bin").read_bytes() == b"alpha"
    assert (result.backup_path / "b.bin").read_bytes() == b"beta"
    assert progress
    assert progress[-1][0] == progress[-1][1] == 9
    assert guard.calls >= 2


def test_clear_refuses_running_guard_and_nested_backup(tmp_path: Path) -> None:
    """游戏运行或备份嵌在缓存内时必须保留缓存且不开始复制。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    cache.mkdir(parents=True)
    original = cache / "keep.bin"
    original.write_bytes(b"keep")

    running = LogDiagnosticsService.clear_shader_cache(
        docs,
        tmp_path / "backups",
        guard=_RunningGuard(),
    )
    assert not running.cleared
    assert running.failure_reason
    assert original.read_bytes() == b"keep"
    assert not (tmp_path / "backups").exists()

    with pytest.raises(CacheSafetyError):
        LogDiagnosticsService.clear_shader_cache(docs, cache / "nested")
    assert original.read_bytes() == b"keep"

    second_guard = _SecondCallRunningGuard()
    interrupted = LogDiagnosticsService.clear_shader_cache(
        docs,
        tmp_path / "backups-after-start",
        guard=second_guard,
    )
    assert not interrupted.cleared
    assert interrupted.failure_reason
    assert original.read_bytes() == b"keep"


def test_clear_absent_cache_is_noop(tmp_path: Path) -> None:
    """目录不存在时不创建替身或备份。"""
    docs = tmp_path / "docs"
    docs.mkdir()
    backup_root = tmp_path / "backups"

    result = LogDiagnosticsService.clear_shader_cache(docs, backup_root)

    assert not result.cleared
    assert result.backup_path is None
    assert not (docs / "shader_cache").exists()
    assert not backup_root.exists()


def test_clear_aborts_if_source_changes_before_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录提交边界发生外部写入时必须中止并优先恢复实际 retired 目录。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    cache.mkdir(parents=True)
    data = cache / "shader.bin"
    data.write_bytes(b"original")
    actual_rename = os.rename
    external_update_occurred = False

    def rename_with_external_update(source: Path, target: Path, *args, **kwargs):
        nonlocal external_update_occurred
        if Path(source) == cache and not external_update_occurred:
            data.write_bytes(b"external update")
            external_update_occurred = True
        return actual_rename(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename_with_external_update)
    result = LogDiagnosticsService.clear_shader_cache(
        docs,
        tmp_path / "backups",
        guard=_StoppedGuard(),
    )

    assert external_update_occurred
    assert not result.cleared
    assert result.failure_reason
    assert data.read_bytes() == b"external update"


def test_clear_rejects_link_like_cache(tmp_path: Path) -> None:
    """缓存根为链接或 reparse point 时必须拒绝。"""
    docs = tmp_path / "docs"
    docs.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.bin").write_bytes(b"keep")
    cache = docs / "shader_cache"
    try:
        cache.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"当前 Windows 环境不允许创建目录符号链接：{exc}")

    with pytest.raises(CacheSafetyError):
        LogDiagnosticsService.clear_shader_cache(docs, tmp_path / "backups")

    assert (outside / "keep.bin").read_bytes() == b"keep"


def test_clear_restores_original_cache_if_final_delete_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """最终删除失败时必须从已核验备份恢复原缓存内容。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    cache.mkdir(parents=True)
    original = cache / "keep.bin"
    original.write_bytes(b"keep")
    original_rmtree = diagnostics_module.shutil.rmtree
    failed_once = False

    def fail_retired_once(path: Path, *args, **kwargs):
        nonlocal failed_once
        if path.name.startswith(".shader_cache.retired-") and not failed_once:
            failed_once = True
            raise OSError("模拟目录删除失败")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(diagnostics_module.shutil, "rmtree", fail_retired_once)
    result = LogDiagnosticsService.clear_shader_cache(
        docs,
        tmp_path / "backups",
        guard=_StoppedGuard(),
    )

    assert not result.cleared
    assert result.failure_reason
    assert result.backup_path is not None
    assert (cache / "keep.bin").read_bytes() == b"keep"


def test_clear_final_delete_failure_preserves_newly_generated_cache_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """末尾删除失败时，提交阶段新生成的数据须保留，原内容再从核验备份恢复。"""
    docs = tmp_path / "docs"
    cache = docs / "shader_cache"
    cache.mkdir(parents=True)
    (cache / "keep.bin").write_bytes(b"original")
    original_rmtree = diagnostics_module.shutil.rmtree
    failed_once = False

    def fail_retired_once(path: Path, *args, **kwargs):
        nonlocal failed_once
        if path.name.startswith(".shader_cache.retired-") and not failed_once:
            failed_once = True
            (cache / "new-generated.bin").write_bytes(b"new")
            raise OSError("模拟目录删除失败")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(diagnostics_module.shutil, "rmtree", fail_retired_once)
    result = LogDiagnosticsService.clear_shader_cache(docs, tmp_path / "backups")

    assert not result.cleared
    assert (cache / "keep.bin").read_bytes() == b"original"
    assert not (cache / "new-generated.bin").exists()
    assert len(result.preserved_paths) == 1
    assert (result.preserved_paths[0] / "new-generated.bin").read_bytes() == b"new"
