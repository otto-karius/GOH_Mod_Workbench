"""无 GUI 依赖的 GoH 工作台命令行接口。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import NoReturn

from goh_mm.application.facade import FacadeError, FacadeProfileError, WorkbenchFacade
from goh_mm.application.state import (
    WorkbenchDiagnostic,
)
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.exceptions import GohMMError
from goh_mm.core.models import ProcessStatus, WorkshopChange, model_to_dict


@dataclass(frozen=True, slots=True)
class _ConflictStatusPayload:
    status: str
    total: int | None
    critical: int | None
    high: int | None
    medium: int | None
    low: int | None


@dataclass(frozen=True, slots=True)
class _StatusPayload:
    profile_id: str | None
    game_version: str | None
    process: ProcessStatus | None
    index_status: str
    catalogue_count: int
    saved_tokens: tuple[str, ...]
    draft_tokens: tuple[str, ...]
    missing_tokens: tuple[str, ...]
    dirty: bool
    conflicts: _ConflictStatusPayload
    issues: tuple[WorkbenchDiagnostic, ...]
    workshop_changes: tuple[WorkshopChange, ...]


class _CliUsageError(Exception):
    """参数错误，避免 argparse 直接抛出带堆栈的退出。"""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliUsageError(message)


def _default_factory() -> WorkbenchFacade:
    return WorkbenchFacade(AppPaths.discover())


def _build_parser() -> _Parser:
    parser = _Parser(
        prog="goh-mm",
        description="战争号令：地狱之门模组工作台命令行",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    status = commands.add_parser("status", help="显示当前 Profile 与会话状态")
    status.add_argument("--profile", help="Profile ID")
    status.add_argument("--json", action="store_true", help="输出稳定 JSON")

    preset = commands.add_parser("preset", help="管理预设")
    preset_commands = preset.add_subparsers(dest="preset_command", required=True)
    preset_commands.add_parser("list", help="列出预设")
    preset_apply = preset_commands.add_parser("apply", help="安全应用预设")
    preset_apply.add_argument("name", help="预设名称")
    preset_apply.add_argument("--profile", help="目标 Profile ID")

    launch = commands.add_parser("launch", help="安全应用预设后启动游戏")
    launch.add_argument("--preset", required=True, help="预设名称")
    launch.add_argument("--mode", choices=("steam", "exe"), help="启动方式")
    launch.add_argument(
        "--no-mods",
        action="store_true",
        default=None,
        help="附加 -no_mods（不传则沿用设置）",
    )
    launch.add_argument(
        "--safe",
        action="store_true",
        default=None,
        help="附加 -safe（不传则沿用设置）",
    )
    launch.add_argument("--args", default=None, help="额外启动参数")

    audit = commands.add_parser("audit-conflicts", help="建立索引并审计 VFS 冲突")
    audit.add_argument("--profile", help="Profile ID")
    audit.add_argument(
        "--severity",
        choices=("critical", "high", "medium", "low"),
        help="仅输出指定严重度",
    )
    audit.add_argument("--json", action="store_true", help="输出稳定 JSON")

    diagnose = commands.add_parser("diagnose-log", help="扫描日志、崩溃与缓存环境")
    diagnose.add_argument("--json", action="store_true", help="输出稳定 JSON")

    snapshots = commands.add_parser("snapshots", help="查看或恢复 options 快照")
    snapshot_commands = snapshots.add_subparsers(dest="snapshot_command", required=True)
    snapshot_list = snapshot_commands.add_parser("list", help="列出快照")
    snapshot_list.add_argument("--profile", help="Profile ID")
    export = snapshot_commands.add_parser("export", help="将完整快照导出至工作台离线目录")
    export.add_argument("snapshot_id")
    export.add_argument("--profile", help="Profile ID")
    snapshot_restore = snapshot_commands.add_parser("restore", help="仅恢复快照中的模组加载顺序")
    snapshot_restore.add_argument("snapshot_id", help="清单元数据中的快照 ID")
    snapshot_restore.add_argument("--profile", help="Profile ID")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    facade_factory: Callable[[], WorkbenchFacade] | None = None,
) -> int:
    """执行 CLI 并返回退出码；不会创建 QApplication 或启动游戏。"""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] == "--cli":
        arguments = arguments[1:]
    parser = _build_parser()
    try:
        namespace = parser.parse_args(arguments)
    except _CliUsageError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        print(parser.format_usage().strip(), file=sys.stderr)
        return 2
    except SystemExit as exc:
        return int(exc.code or 0)

    try:
        facade = (facade_factory or _default_factory)()
        return _dispatch(namespace, facade)
    except (GohMMError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"错误：发生未预期错误：{exc}", file=sys.stderr)
        return 1


def _dispatch(namespace: argparse.Namespace, facade: WorkbenchFacade) -> int:
    command = namespace.command
    if command == "status":
        return _status(facade, namespace.profile, json_output=namespace.json)
    if command == "preset":
        return _preset(facade, namespace)
    if command == "launch":
        return _launch(facade, namespace)
    if command == "audit-conflicts":
        return _audit_conflicts(
            facade,
            profile_id=namespace.profile,
            severity=namespace.severity,
            json_output=namespace.json,
        )
    if command == "diagnose-log":
        return _diagnose(facade, json_output=namespace.json)
    if command == "snapshots":
        return _snapshots(facade, namespace)
    raise FacadeError(f"未知命令：{command}")


def _refresh(facade: WorkbenchFacade, profile_id: str | None):
    result = facade.refresh(profile_id)
    if not result.applied:
        raise FacadeError("刷新结果已因新的草稿或 Profile 修改而失效，请重试。")
    return result.state


def _status_payload(facade: WorkbenchFacade, profile_id: str | None) -> _StatusPayload:
    state = _refresh(facade, profile_id)
    conflict_state = state.conflicts
    if (
        conflict_state.status == "ready"
        and conflict_state.summary is not None
        and not conflict_state.stale
    ):
        summary = conflict_state.summary
        conflicts = _ConflictStatusPayload(
            status="ready",
            total=summary.total,
            critical=summary.critical,
            high=summary.high,
            medium=summary.medium,
            low=summary.low,
        )
    else:
        conflicts = _ConflictStatusPayload(
            status="stale" if conflict_state.stale else conflict_state.status,
            total=None,
            critical=None,
            high=None,
            medium=None,
            low=None,
        )
    return _StatusPayload(
        profile_id=state.active.profile_id,
        game_version=state.catalogue.game_version,
        process=state.process_status,
        index_status=state.index.status,
        catalogue_count=len(state.catalogue.records),
        saved_tokens=state.active.saved_tokens,
        draft_tokens=state.active.draft_tokens,
        missing_tokens=tuple(entry.token for entry in state.active.missing_entries),
        dirty=state.active.dirty,
        conflicts=conflicts,
        issues=state.issues,
        workshop_changes=state.catalogue.workshop_changes,
    )


def _status(
    facade: WorkbenchFacade,
    profile_id: str | None,
    *,
    json_output: bool,
) -> int:
    payload = _status_payload(facade, profile_id)
    if json_output:
        _print_json(payload)
        return 0
    process = (
        f"游戏运行中（PID: {payload.process.pid}）"
        if payload.process is not None and payload.process.running
        else "游戏未运行"
        if payload.process is not None
        else "进程状态未知"
    )
    print("GOH Mod Workbench 状态")
    print(f"Profile: {payload.profile_id or '未选择'}")
    print(f"游戏版本: {payload.game_version or '未知'}")
    print(f"进程: {process}")
    print(f"VFS 索引: {payload.index_status}")
    print(f"可用模组: {payload.catalogue_count}")
    print(f"已保存模组: {_tokens(payload.saved_tokens)}")
    print(f"草稿模组: {_tokens(payload.draft_tokens)}")
    print(f"缺失模组: {_tokens(payload.missing_tokens)}")
    print(f"未保存更改: {'是' if payload.dirty else '否'}")
    conflict = payload.conflicts
    if conflict.status == "ready":
        print(
            "冲突: "
            f"总计 {conflict.total}（critical {conflict.critical} / "
            f"high {conflict.high} / medium {conflict.medium} / low {conflict.low}）"
        )
    elif conflict.status == "stale":
        print("冲突: 冲突结果已被新草稿标记为陈旧，请重新审计")
    elif conflict.status == "not_analyzed":
        print("冲突: 冲突结果尚未分析")
    else:
        print(f"冲突: {conflict.status}")
    return 0


def _preset(facade: WorkbenchFacade, namespace: argparse.Namespace) -> int:
    if namespace.preset_command == "list":
        presets = facade.list_presets()
        if not presets:
            print("尚无预设。")
            return 0
        for preset in presets:
            refs = ", ".join(str(ref) for ref in preset.mods) or "无"
            print(f"{preset.name}: {refs}")
        return 0
    _refresh(facade, namespace.profile)
    facade.apply_preset(namespace.name, profile_id=namespace.profile)
    print(f"已安全应用预设：{namespace.name}")
    return 0


def _launch(facade: WorkbenchFacade, namespace: argparse.Namespace) -> int:
    _refresh(facade, None)
    result = facade.launch(
        preset_name=namespace.preset,
        mode=namespace.mode,
        no_mods=namespace.no_mods,
        safe=namespace.safe,
        extra_args=namespace.args,
    )
    print(f"已提交显式启动请求：{result.request.target}")
    return 0


def _audit_conflicts(
    facade: WorkbenchFacade,
    *,
    profile_id: str | None,
    severity: str | None,
    json_output: bool,
) -> int:
    _refresh(facade, profile_id)
    state = facade.analyze_conflicts(
        severity=severity,
        profile_id=profile_id,
    )
    if json_output:
        _print_json(state)
        return 0
    if state.status == "stale":
        raise FacadeError("冲突分析结果已因草稿变化而失效，请重试。")
    summary = state.summary
    if summary is None:
        print("冲突审计未生成摘要。")
        return 0
    print(
        "冲突总计: "
        f"{summary.total}（critical {summary.critical} / high {summary.high} / "
        f"medium {summary.medium} / low {summary.low}）"
    )
    for hit in state.po_conflicts:
        print(
            f"[PO] {hit.locale} {hit.context} {hit.msgid!r} "
            + " → ".join(f"{loc.ref} {loc.path}:{loc.line}" for loc in hit.locations)
        )
    for path in state.po_issues:
        print(f"[PO] 无法完整解析 {path}")
    for conflict in state.conflicts:
        losers = "、".join(str(item) for item in conflict.losers)
        print(
            f"[{conflict.severity.value}] {conflict.vfs_path}: "
            f"{conflict.winner} 最终生效；被覆盖：{losers}"
        )
    return 0


def _diagnose(facade: WorkbenchFacade, *, json_output: bool) -> int:
    _refresh(facade, None)
    report = facade.diagnose_log()
    if json_output:
        _print_json(report)
        return 0
    critical = sum(item.finding.level == "critical" for item in report.findings)
    warning = sum(item.finding.level == "warning" for item in report.findings)
    noise = sum(item.finding.level == "noise" for item in report.findings)
    print(f"诊断完成：critical {critical} / warning {warning} / noise {noise}")
    for item in report.findings:
        if item.finding.level != "noise":
            print(
                f"[{item.finding.level}] {item.finding.title} "
                f"({item.finding.source_file}:{item.finding.line_number})"
            )
    for issue in report.issues:
        print(f"[扫描问题] {issue.message}")
    return 0


def _snapshots(facade: WorkbenchFacade, namespace: argparse.Namespace) -> int:
    try:
        _refresh(facade, namespace.profile)
    except FacadeProfileError:
        if (
            namespace.snapshot_command not in {"list", "export"}
            or not namespace.profile
            or not facade.list_snapshots(namespace.profile)
        ):
            raise
    if namespace.snapshot_command == "list":
        snapshots = facade.list_snapshots(namespace.profile)
        if not snapshots:
            print("尚无 options 快照。")
            return 0
        for snapshot in snapshots:
            print(
                f"{snapshot.snapshot_id} | {snapshot.created_at} | "
                f"{snapshot.mod_count} 个模组 | {snapshot.reason}"
            )
        return 0
    if namespace.snapshot_command == "export":
        print(facade.export_snapshot(namespace.snapshot_id, profile_id=namespace.profile))
        return 0
    result = facade.restore_snapshot(
        namespace.snapshot_id,
        profile_id=namespace.profile,
    )
    print(f"已从快照恢复 options.set：{result.restored_from}")
    return 0


def _tokens(tokens: tuple[str, ...]) -> str:
    return ", ".join(tokens) if tokens else "无"


def _print_json(value: object) -> None:
    payload = model_to_dict(value)
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
