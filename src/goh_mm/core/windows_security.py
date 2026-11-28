"""Windows 进程强制完整性级别（MIC）与目录 ACL 权限只读探测及错误解释。"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import errno
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

IntegrityLevel = Literal["untrusted", "low", "medium", "high", "system", "unknown"]

_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_ERROR_INSUFFICIENT_BUFFER = 122
_SE_FILE_OBJECT = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_LABEL_SECURITY_INFORMATION = 0x00000010
_SDDL_REVISION_1 = 1

_LOW_LABEL_RE = re.compile(r"\(ML;[^)]*;(?:LW|UN|0x0|0x1000|S-1-16-0|S-1-16-4096)\)", re.I)
_ACE_RE = re.compile(r"\(([^()]+)\)")


@dataclass(frozen=True, slots=True)
class ProcessIntegrity:
    """当前进程的 Windows 强制完整性级别摘要。"""

    level: IntegrityLevel
    rid: int | None = None

    @property
    def is_low(self) -> bool:
        """当进程运行在 Untrusted 或 Low Integrity 时返回 True。"""
        return self.level in {"untrusted", "low"}


@dataclass(frozen=True, slots=True)
class DirectorySecurityStatus:
    """目标路径的只读 Windows ACL 与完整性阻断探测结果。"""

    path: Path
    exists: bool
    low_integrity: bool = False
    deny_delete_child: bool = False
    sddl: str | None = None
    error: str | None = None

    @property
    def has_blocker(self) -> bool:
        """是否存在会导致访问或删除失败的安全标签/拒绝规则。"""
        return self.low_integrity or self.deny_delete_child


def _classify_integrity_rid(rid: int) -> IntegrityLevel:
    if rid < 0x1000:
        return "untrusted"
    if rid < 0x2000:
        return "low"
    if rid < 0x3000:
        return "medium"
    if rid < 0x4000:
        return "high"
    return "system"


def get_process_integrity_level() -> ProcessIntegrity:
    """读取当前进程 Token 的 Windows Mandatory Integrity Level。"""
    if os.name != "nt":
        return ProcessIntegrity(level="unknown", rid=None)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = ctypes.wintypes.BOOL

    advapi32.GetTokenInformation.argtypes = [
        ctypes.wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = ctypes.wintypes.BOOL

    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(ctypes.wintypes.DWORD)

    token = ctypes.wintypes.HANDLE()
    process_handle = kernel32.GetCurrentProcess()
    if not advapi32.OpenProcessToken(process_handle, _TOKEN_QUERY, ctypes.byref(token)):
        return ProcessIntegrity(level="unknown", rid=None)

    try:
        size = ctypes.wintypes.DWORD(0)
        advapi32.GetTokenInformation(
            token,
            _TOKEN_INTEGRITY_LEVEL,
            None,
            0,
            ctypes.byref(size),
        )
        if size.value == 0:
            err = ctypes.get_last_error()
            if err != _ERROR_INSUFFICIENT_BUFFER:
                return ProcessIntegrity(level="unknown", rid=None)
        buf = (ctypes.c_ubyte * max(int(size.value), 64))()
        if not advapi32.GetTokenInformation(
            token,
            _TOKEN_INTEGRITY_LEVEL,
            buf,
            len(buf),
            ctypes.byref(size),
        ):
            return ProcessIntegrity(level="unknown", rid=None)

        # TOKEN_MANDATORY_LABEL 首字段为 SID_AND_ATTRIBUTES.Sid（c_void_p）
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents.value
        if not sid_ptr:
            return ProcessIntegrity(level="unknown", rid=None)
        sub_count_ptr = advapi32.GetSidSubAuthorityCount(ctypes.c_void_p(sid_ptr))
        sub_count = int(sub_count_ptr.contents.value)
        if sub_count <= 0:
            return ProcessIntegrity(level="unknown", rid=None)
        rid_ptr = advapi32.GetSidSubAuthority(ctypes.c_void_p(sid_ptr), sub_count - 1)
        rid = int(rid_ptr.contents.value)
        return ProcessIntegrity(level=_classify_integrity_rid(rid), rid=rid)
    except (OSError, ValueError):
        return ProcessIntegrity(level="unknown", rid=None)
    finally:
        kernel32.CloseHandle(token)


def parse_sddl_security(sddl: str) -> tuple[bool, bool]:
    """解析 Windows SDDL 字符串，检出低完整性标签与 Everyone 拒绝删除权限。"""
    if not sddl:
        return False, False
    low_integrity = bool(_LOW_LABEL_RE.search(sddl))
    deny_delete_child = False
    for raw_ace in _ACE_RE.findall(sddl):
        parts = [part.strip() for part in raw_ace.split(";")]
        if len(parts) < 6:
            continue
        ace_type, _flags, rights, _obj, _inh, trustee = parts[:6]
        ace_upper = ace_type.upper()
        if ace_upper == "ML" and trustee.upper() in {"LW", "UN", "S-1-16-4096", "S-1-16-0"}:
            low_integrity = True
        elif ace_upper == "D" and trustee.upper() in {"WD", "S-1-1-0"}:
            rights_upper = rights.upper()
            # 文件系统 SDDL 中 DT 为 FILE_DELETE_CHILD（icacls DC），
            # SD 为 DELETE，GA 为 GENERIC_ALL
            tokens = {rights_upper[idx : idx + 2] for idx in range(0, len(rights_upper) - 1, 2)}
            if (
                tokens & {"DT", "DC", "SD", "GA", "WD"}
                or "0X40" in rights_upper
                or "0X10040" in rights_upper
            ):
                deny_delete_child = True
    return low_integrity, deny_delete_child


def inspect_path_security(path: Path | str) -> DirectorySecurityStatus:
    """只读探测目标目录/文件在 Windows 下的 Mandatory Label 与 DENY ACE。"""
    target = Path(path)
    if not target.exists():
        return DirectorySecurityStatus(path=target, exists=False)
    if os.name != "nt":
        return DirectorySecurityStatus(path=target, exists=True)

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.GetNamedSecurityInfoW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = ctypes.wintypes.DWORD

    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(ctypes.wintypes.ULONG),
    ]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = ctypes.wintypes.BOOL

    sec_info = _DACL_SECURITY_INFORMATION | _LABEL_SECURITY_INFORMATION
    sd_ptr = ctypes.c_void_p()
    str_ptr = ctypes.c_wchar_p()
    try:
        rc = int(
            advapi32.GetNamedSecurityInfoW(
                str(target),
                _SE_FILE_OBJECT,
                sec_info,
                None,
                None,
                None,
                None,
                ctypes.byref(sd_ptr),
            )
        )
        if rc != 0:
            return DirectorySecurityStatus(
                path=target,
                exists=True,
                error=f"GetNamedSecurityInfoW failed (code={rc})",
            )
        ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd_ptr,
            _SDDL_REVISION_1,
            sec_info,
            ctypes.byref(str_ptr),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            return DirectorySecurityStatus(
                path=target,
                exists=True,
                error=f"ConvertSecurityDescriptorW failed (code={err})",
            )
        sddl = str_ptr.value or ""
        low_integrity, deny_delete_child = parse_sddl_security(sddl)
        return DirectorySecurityStatus(
            path=target,
            exists=True,
            low_integrity=low_integrity,
            deny_delete_child=deny_delete_child,
            sddl=sddl,
        )
    except OSError as exc:
        return DirectorySecurityStatus(path=target, exists=True, error=str(exc))
    finally:
        if str_ptr.value is not None:
            raw_str = ctypes.cast(str_ptr, ctypes.c_void_p).value
            if raw_str:
                kernel32.LocalFree(ctypes.c_void_p(raw_str))
        if sd_ptr.value:
            kernel32.LocalFree(sd_ptr)


def build_icacls_fix_command(target: Path | str) -> str:
    """生成用于清除低完整性标签与异常 DENY(DC) 的管理员/用户可执行命令。"""
    resolved = str(Path(target))
    escaped = resolved.replace('"', '`"')
    return (
        f'icacls "{escaped}" /inheritance:d; '
        f'icacls "{escaped}" /remove:d Everyone /T /C; '
        f'icacls "{escaped}" /setintegritylevel Medium /T /C'
    )


def is_permission_os_error(exc: BaseException) -> bool:
    """判断异常是否由 Windows WinError 5 或 POSIX EACCES 权限拒绝引发。"""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        return getattr(exc, "winerror", None) == 5 or exc.errno == errno.EACCES
    return False


def explain_permission_error(
    exc: OSError,
    target: Path | str,
    *,
    integrity: ProcessIntegrity | None = None,
    path_inspector: Callable[[Path | str], DirectorySecurityStatus] | None = None,
) -> str:
    """为权限拒绝异常生成包含进程完整性与目标目录 ACL 诊断的清晰中文说明。"""
    raw = str(exc)
    if not is_permission_os_error(exc):
        return raw
    proc = integrity if integrity is not None else get_process_integrity_level()
    if proc.is_low:
        return (
            f"{raw} | 原因：当前工作台进程处于 Windows 低完整性模式（{proc.level}），"
            "系统拦截了对普通目录或外部应用的访问/写入。"
            "请将便携包移至普通文件夹（如 C:\\Apps\\GOH_Mod_Workbench），"
            "或清理工作台目录的 Low Mandatory Level 权限标签后重启。"
        )
    inspector = path_inspector or inspect_path_security
    sec = inspector(target)
    if sec.has_blocker:
        reasons: list[str] = []
        if sec.low_integrity:
            reasons.append("Low Mandatory Level")
        if sec.deny_delete_child:
            reasons.append("Everyone:(DENY)(DC)")
        joined = " / ".join(reasons)
        return (
            f"{raw} | 原因：目标目录存在异常权限标记（{joined}），"
            f"请对 {Path(target)} 执行权限修复或检查目录所有权。"
        )
    return f"{raw} | 原因：目标路径权限不足、属性为只读，或正被其他程序/安全软件锁定。"


__all__ = [
    "DirectorySecurityStatus",
    "IntegrityLevel",
    "ProcessIntegrity",
    "build_icacls_fix_command",
    "explain_permission_error",
    "get_process_integrity_level",
    "inspect_path_security",
    "is_permission_os_error",
    "parse_sddl_security",
]
