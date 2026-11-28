"""Windows 完整性级别（MIC）、SDDL 权限探测、写入与启动防护单元测试。"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from goh_mm.core import fs_utils, windows_security
from goh_mm.core.exceptions import AtomicWriteError
from goh_mm.core.windows_security import (
    DirectorySecurityStatus,
    ProcessIntegrity,
    build_icacls_fix_command,
    explain_permission_error,
    get_process_integrity_level,
    is_permission_os_error,
    parse_sddl_security,
)
from goh_mm.services.launcher_service import LauncherError, LauncherService
from goh_mm.services.log_diagnostics_service import LogDiagnosticsService


class _IdleGuard:
    def ensure_stopped(self) -> None:
        return None


def test_parse_sddl_detects_real_low_integrity_and_deny_dt() -> None:
    """SDDL 解析必须识别 (ML;OICI;NW;;;LW) 与 (D;CI;DT;;;WD) 等拒绝规则。"""
    sddl_blocked = "D:PAI(D;CI;DT;;;WD)(A;OICI;FA;;;BA)S:PAI(ML;OICI;NW;;;LW)"
    low, deny = parse_sddl_security(sddl_blocked)
    assert low is True
    assert deny is True

    low_untrusted, deny_hex = parse_sddl_security("D:(D;;0x10040;;;S-1-1-0)S:(ML;;NW;;;UN)")
    assert low_untrusted is True
    assert deny_hex is True

    low_clean, deny_clean = parse_sddl_security("D:(A;OICI;FA;;;BA)S:(ML;OICI;NW;;;ME)")
    assert low_clean is False
    assert deny_clean is False


def test_get_process_integrity_level_on_current_platform() -> None:
    """进程完整性读取在 Windows 返回有效枚举值，RID 分类边界正确。"""
    current = get_process_integrity_level()
    if os.name == "nt":
        assert current.level in {"untrusted", "low", "medium", "high", "system"}
        assert isinstance(current.rid, int)
    else:
        assert current.level == "unknown"

    assert windows_security._classify_integrity_rid(0x0000) == "untrusted"
    assert windows_security._classify_integrity_rid(0x1000) == "low"
    assert windows_security._classify_integrity_rid(0x2000) == "medium"
    assert windows_security._classify_integrity_rid(0x3000) == "high"
    assert windows_security._classify_integrity_rid(0x4000) == "system"


def test_explain_permission_error_and_is_permission_os_error(tmp_path: Path) -> None:
    """权限错误解释优先指出低完整性，其次指出目标目录异常 ACL 标记。"""
    perm_err = PermissionError(errno.EACCES, "拒绝访问", str(tmp_path))
    assert is_permission_os_error(perm_err) is True
    assert is_permission_os_error(OSError(errno.ENOENT, "not found")) is False

    low_msg = explain_permission_error(
        perm_err,
        tmp_path,
        integrity=ProcessIntegrity(level="low", rid=0x1000),
    )
    assert "低完整性模式" in low_msg

    acl_msg = explain_permission_error(
        perm_err,
        tmp_path,
        integrity=ProcessIntegrity(level="medium", rid=0x2000),
        path_inspector=lambda p: DirectorySecurityStatus(
            path=Path(p),
            exists=True,
            low_integrity=True,
            deny_delete_child=True,
        ),
    )
    assert "Low Mandatory Level" in acl_msg
    assert "Everyone:(DENY)(DC)" in acl_msg

    generic_msg = explain_permission_error(
        perm_err,
        tmp_path,
        integrity=ProcessIntegrity(level="medium", rid=0x2000),
        path_inspector=lambda p: DirectorySecurityStatus(path=Path(p), exists=True),
    )
    assert "权限不足" in generic_msg

    other_err = OSError(errno.ENOENT, "missing")
    assert explain_permission_error(other_err, tmp_path) == str(other_err)
    assert "icacls" in build_icacls_fix_command(tmp_path)


def test_fs_utils_permission_errors_include_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """atomic_write_bytes 与 replace_directory_atomic 遇权限拒接时附带中文排查原因。"""
    monkeypatch.setattr(
        windows_security,
        "get_process_integrity_level",
        lambda: ProcessIntegrity(level="low", rid=0x1000),
    )

    def _raise_perm(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Access denied")

    monkeypatch.setattr(fs_utils.os, "replace", _raise_perm)
    target = tmp_path / "options.set"
    with pytest.raises(AtomicWriteError, match="低完整性模式"):
        fs_utils.atomic_write_bytes(target, b"{options}\n")

    staged = tmp_path / "staged"
    staged.mkdir()
    dst_dir = tmp_path / "dest"
    monkeypatch.setattr(fs_utils.os, "replace", _raise_perm)
    with pytest.raises(PermissionError, match="低完整性模式"):
        fs_utils.replace_directory_atomic(staged, dst_dir)


def test_launcher_blocks_low_integrity_launch(tmp_path: Path) -> None:
    """处于低完整性模式下，LauncherService 必须主动拦截游戏启动，防止 Steam 致命错误。"""
    opened: list[str] = []
    ran: list[object] = []
    service = LauncherService(
        tmp_path / "game",
        guard=_IdleGuard(),
        runner=lambda *args, **kwargs: ran.append((args, kwargs)),
        uri_opener=opened.append,
        integrity_fn=lambda: ProcessIntegrity(level="low", rid=0x1000),
    )
    with pytest.raises(LauncherError, match="低完整性模式"):
        service.launch()
    assert opened == []
    assert ran == []


def test_log_diagnostics_reports_low_integrity_and_acl_blocker(tmp_path: Path) -> None:
    """诊断服务应检测低完整性运行状态与 mods/工坊/程序目录的异常 ACL 标记。"""
    docs_root = tmp_path / "docs"
    game_root = tmp_path / "game"
    mods_dir = game_root / "mods"
    workshop_root = tmp_path / "workshop"
    app_root = tmp_path / "app"
    for folder in (docs_root / "log", mods_dir, workshop_root, app_root):
        folder.mkdir(parents=True)

    def _fake_inspector(target: Path | str) -> DirectorySecurityStatus:
        resolved = Path(target)
        if resolved in (mods_dir, app_root):
            return DirectorySecurityStatus(
                path=resolved,
                exists=True,
                low_integrity=True,
                deny_delete_child=(resolved == mods_dir),
            )
        return DirectorySecurityStatus(path=resolved, exists=True)

    service = LogDiagnosticsService(
        integrity_fn=lambda: ProcessIntegrity(level="low", rid=0x1000),
        path_security_inspector=_fake_inspector,
    )
    report = service.scan(
        docs_root,
        game_root=game_root,
        workshop_root=workshop_root,
        app_root=app_root,
    )

    by_rule = {item.finding.rule_id: item for item in report.findings}
    assert "windows-low-integrity-process" in by_rule
    assert by_rule["windows-low-integrity-process"].finding.level == "critical"
    assert "windows-directory-acl-blocker" in by_rule
    assert by_rule["windows-directory-acl-blocker"].finding.level == "warning"
    assert "mods" in by_rule["windows-directory-acl-blocker"].finding.detail
