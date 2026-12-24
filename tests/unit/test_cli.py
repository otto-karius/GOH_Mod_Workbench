"""CLI 参数、JSON、中文输出和错误边界测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from goh_mm.application.facade import FacadeError
from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    IndexState,
    RefreshResult,
    WorkbenchState,
)
from goh_mm.cli.main import main
from goh_mm.core.models import (
    AppConfig,
    ConflictSeverity,
    ModRef,
    ModSource,
    OptionsSnapshot,
    PresetRecord,
    ProcessStatus,
    VfsConflict,
)
from goh_mm.services.diagnostics_models import DiagnosticsReport
from goh_mm.services.workbench_models import LaunchRequest, LaunchResult


def _state(*, conflicts: ConflictState | None = None) -> WorkbenchState:
    local = ModRef(ModSource.LOCAL, "super_menu")
    active = ActiveState(
        status="ready",
        profile_id="offline",
        options_path=Path("C:/fixture/offline/options.set"),
        saved_tokens=("super_menu:0",),
        draft_entries=(
            ActiveEntry(
                token="super_menu:0",  # noqa: S106 - fixture token, not a credential
                ref=local,
                record=None,
                patch_id=0,
                missing=False,
            ),
        ),
        duplicate_saved_tokens=(),
        duplicate_draft_tokens=(),
        dependencies=None,
        dirty=False,
        loaded_at=123,
        revision=2,
    )
    catalogue = CatalogueState(
        status="ready",
        records=(),
        diagnostics=(),
        profiles=(),
        game_root=Path("C:/fixture/game"),
        workshop_root=Path("C:/fixture/workshop"),
        docs_root=Path("C:/fixture/docs"),
        game_version="1.069.0",
        scanned_at=123,
        revision=2,
    )
    return WorkbenchState(
        revision=2,
        config=AppConfig.default(),
        catalogue=catalogue,
        active=active,
        index=IndexState.empty(),
        conflicts=conflicts or ConflictState.empty(),
        presets=(PresetRecord(name="Fixture", mods=(local,)),),
        issues=(),
        process_status=ProcessStatus(running=False),
        refreshed_at=123,
    )


class _FakeFacade:
    def __init__(self) -> None:
        self.state = _state()
        self.calls: list[tuple[str, object]] = []

    def refresh(
        self,
        profile_id: str | None = None,
        *,
        expected_revision: int | None = None,
    ) -> RefreshResult:
        self.calls.append(("refresh", profile_id))
        return RefreshResult(applied=True, stale=False, state=self.state)

    def list_presets(self) -> tuple[PresetRecord, ...]:
        self.calls.append(("list_presets", None))
        return self.state.presets

    def apply_preset(
        self,
        name: str,
        *,
        profile_id: str | None = None,
        expected_revision: int | None = None,
    ) -> SimpleNamespace:
        self.calls.append(("apply_preset", (name, profile_id)))
        return SimpleNamespace(changed=True)

    def launch(
        self,
        *,
        preset_name: str | None = None,
        mode: str | None = None,
        no_mods: bool = False,
        safe: bool = False,
        extra_args: str | None = None,
    ) -> LaunchResult:
        self.calls.append(("launch", (preset_name, mode, no_mods, safe, extra_args)))
        return LaunchResult(
            request=LaunchRequest(
                mode="steam",
                target="steam://rungameid/400750",
                arguments=(),
                working_directory=None,
                steam_uri="steam://rungameid/400750",
            )
        )

    def analyze_conflicts(
        self,
        *,
        severity: str | None = None,
        profile_id: str | None = None,
    ) -> ConflictState:
        self.calls.append(("analyze_conflicts", (severity, profile_id)))
        winner = ModRef(ModSource.LOCAL, "winner")
        conflict = VfsConflict(
            vfs_path="set/test.set",
            severity=ConflictSeverity.HIGH,
            category="conquest_core",
            reason="fixture",
            winner=winner,
            losers=(ModRef(ModSource.LOCAL, "loser"),),
            overrides_vanilla=False,
        )
        return ConflictState(
            status="ready",
            profile_id=profile_id or "offline",
            revision=3,
            conflicts=(conflict,),
            summary=ConflictSummary(0, 1, 0, 0, 1),
            severity_filter=ConflictSeverity.HIGH if severity else None,
            analyzed_at=124,
            stale=False,
        )

    def diagnose_log(
        self,
        *,
        profile_id: str | None = None,
    ) -> DiagnosticsReport:
        self.calls.append(("diagnose_log", profile_id))
        return DiagnosticsReport(
            findings=(),
            render_settings=None,
            cache_info=None,
            third_party_files=(),
            scanned_files=(),
            issues=(),
            scanned_at=125,
        )

    def list_snapshots(self, profile_id: str | None = None) -> tuple[OptionsSnapshot, ...]:
        self.calls.append(("list_snapshots", profile_id))
        return (
            OptionsSnapshot(
                snapshot_id="options-123",
                path=Path("C:/fixture/snapshot.set"),
                metadata_path=Path("C:/fixture/snapshot.set.json"),
                profile_id=profile_id or "offline",
                created_at="2026-11-27T00:00:00+08:00",
                reason="fixture",
                mod_count=1,
                sha256="abc",
            ),
        )

    def export_snapshot(self, snapshot_id: str, *, profile_id: str | None = None) -> Path:
        self.calls.append(("export_snapshot", (snapshot_id, profile_id)))
        return Path("options.set.backup")

    def restore_snapshot(
        self,
        snapshot_id: str,
        *,
        profile_id: str | None = None,
    ) -> SimpleNamespace:
        self.calls.append(("restore_snapshot", (snapshot_id, profile_id)))
        return SimpleNamespace(restored_from=Path("C:/fixture/snapshot.set"))


def _factory(facade: _FakeFacade):
    def create() -> _FakeFacade:
        return facade

    return create


def test_status_json_reports_not_analyzed_conflicts_without_zero(
    capsys,
) -> None:
    """未做冲突分析时 JSON 必须为 not_analyzed 且 total 为 null。"""
    facade = _FakeFacade()

    exit_code = main(["status", "--profile", "offline", "--json"], facade_factory=_factory(facade))

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["profile_id"] == "offline"
    assert payload["game_version"] == "1.069.0"
    assert payload["saved_tokens"] == ["super_menu:0"]
    assert payload["index_status"] == "not_indexed"
    assert payload["conflicts"]["status"] == "not_analyzed"
    assert payload["conflicts"]["total"] is None
    assert facade.calls == [("refresh", "offline")]


def test_status_human_output_is_chinese_and_explicitly_says_not_analyzed(capsys) -> None:
    """默认输出中文，未分析状态不能显示成 0 冲突。"""
    facade = _FakeFacade()

    exit_code = main(["status"], facade_factory=_factory(facade))
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "Profile" in output
    assert "游戏未运行" in output
    assert "VFS 索引: not_indexed" in output
    assert "冲突结果尚未分析" in output
    assert "冲突：0" not in output


def test_audit_conflicts_passes_profile_and_severity_and_emits_json(capsys) -> None:
    facade = _FakeFacade()

    exit_code = main(
        [
            "audit-conflicts",
            "--profile",
            "offline",
            "--severity",
            "high",
            "--json",
        ],
        facade_factory=_factory(facade),
    )
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert facade.calls == [
        ("refresh", "offline"),
        ("analyze_conflicts", ("high", "offline")),
    ]
    assert payload["status"] == "ready"
    assert payload["summary"]["high"] == 1
    assert payload["conflicts"][0]["severity"] == "high"


def test_launch_is_explicit_and_passes_preset_and_flags(capsys) -> None:
    facade = _FakeFacade()

    exit_code = main(
        [
            "launch",
            "--preset",
            "Fixture",
            "--mode",
            "steam",
            "--no-mods",
            "--safe",
            "--args",
            "--fixture value",
        ],
        facade_factory=_factory(facade),
    )

    assert exit_code == 0
    assert facade.calls == [
        ("refresh", None),
        ("launch", ("Fixture", "steam", True, True, "--fixture value")),
    ]
    assert "steam://rungameid/400750" in capsys.readouterr().out


def test_preset_list_and_apply_snapshot_and_diagnose_commands(capsys) -> None:
    facade = _FakeFacade()

    assert main(["preset", "list"], facade_factory=_factory(facade)) == 0
    assert (
        main(
            ["preset", "apply", "Fixture", "--profile", "offline"],
            facade_factory=_factory(facade),
        )
        == 0
    )
    assert main(["snapshots", "list", "--profile", "offline"], facade_factory=_factory(facade)) == 0
    assert (
        main(
            ["snapshots", "restore", "options-123", "--profile", "offline"],
            facade_factory=_factory(facade),
        )
        == 0
    )
    assert main(["diagnose-log", "--json"], facade_factory=_factory(facade)) == 0

    output = capsys.readouterr().out
    assert "Fixture" in output
    assert "options-123" in output
    assert '"findings": []' in output
    assert facade.calls == [
        ("list_presets", None),
        ("refresh", "offline"),
        ("apply_preset", ("Fixture", "offline")),
        ("refresh", "offline"),
        ("list_snapshots", "offline"),
        ("refresh", "offline"),
        ("restore_snapshot", ("options-123", "offline")),
        ("refresh", None),
        ("diagnose_log", None),
    ]


def test_domain_error_is_clear_nonzero_and_has_no_traceback(capsys) -> None:
    class BrokenFacade(_FakeFacade):
        def refresh(
            self,
            profile_id: str | None = None,
            *,
            expected_revision: int | None = None,
        ) -> RefreshResult:
            raise FacadeError("测试域错误")

    exit_code = main(["status"], facade_factory=lambda: BrokenFacade())
    captured = capsys.readouterr()

    assert exit_code != 0
    assert "测试域错误" in captured.err
    assert "Traceback" not in captured.err


def test_invalid_arguments_return_nonzero_without_building_facade(capsys) -> None:
    calls = 0

    def factory() -> _FakeFacade:
        nonlocal calls
        calls += 1
        return _FakeFacade()

    exit_code = main(["launch"], facade_factory=factory)
    captured = capsys.readouterr()

    assert exit_code != 0
    assert calls == 0
    assert "错误" in captured.err


def test_cli_launcher_prefix_is_accepted_without_reaching_argparse(capsys) -> None:
    """Phase 3 GUI 传入 `--cli` 时应只剥离前缀，不改变业务命令。"""
    facade = _FakeFacade()

    exit_code = main(["--cli", "status", "--json"], facade_factory=_factory(facade))

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["profile_id"] == "offline"


def test_export_full_snapshot(capsys) -> None:
    facade = _FakeFacade()
    assert (
        main(
            ["snapshots", "export", "options-123", "--profile", "offline"],
            facade_factory=_factory(facade),
        )
        == 0
    )
    assert facade.calls == [("refresh", "offline"), ("export_snapshot", ("options-123", "offline"))]
    assert "options.set.backup" in capsys.readouterr().out
