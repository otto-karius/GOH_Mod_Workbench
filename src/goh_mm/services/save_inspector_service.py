"""存档只读反查、状态比较与加载顺序草稿生成。"""

from __future__ import annotations

import io
import itertools
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from goh_mm.core.exceptions import GemParseError, GohMMError
from goh_mm.core.fs_utils import iter_decoded_lines
from goh_mm.core.gem_parser import (
    GemBlock,
    GemDocument,
    direct_children,
    normalize_mod_tokens,
    parse_gem_bytes,
)
from goh_mm.core.models import ModRecord, ModSource, SaveModItemStatus, SaveModReport
from goh_mm.services.diagnostics_models import (
    SaveScanIssue,
    SaveScanIssueCode,
    SaveScanResult,
    SaveSyncPlan,
)

STATUS_MEMBER_NAME = "status"
DEFAULT_MAX_STATUS_BYTES = 5_000_000


class SaveInspectionError(GohMMError):
    """存档无法安全解析时的领域异常。"""

    def __init__(self, message: str, *, code: SaveScanIssueCode = "io_error") -> None:
        self.code = code
        super().__init__(message)


class SaveArchiveSecurityError(SaveInspectionError):
    """存档 ZIP 或 status 成员不符合只读安全边界。"""


@dataclass(frozen=True, slots=True)
class _TokenBinding:
    raw_token: str
    canonical_token: str
    record: ModRecord | None
    expected_position: int
    current_position: int | None


def _field_values(block: GemBlock, key: str) -> tuple[str, ...]:
    return tuple(value.value for child in direct_children(block, key) for value in child.values)


def _first_value(document: GemDocument, *path: str) -> str:
    current = document.root
    remaining = list(path)
    if remaining and remaining[0].casefold() == current.key.casefold():
        remaining.pop(0)
    for key in remaining:
        children = direct_children(current, key)
        if not children:
            return ""
        current = children[0]
    return current.values[0].value if current.values else ""


def _integer_field(document: GemDocument, key: str) -> int:
    value = _first_value(document, "saveinfo", key).strip()
    try:
        return int(value)
    except ValueError:
        return 0


def _optional_integer_field(document: GemDocument, key: str) -> int | None:
    value = _first_value(document, "saveinfo", key).strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _infer_save_kind(save_path: Path) -> Literal["campaign", "save"]:
    folder = save_path.parent.name.casefold()
    if folder == "campaign":
        return "campaign"
    if folder == "save":
        return "save"
    raise SaveInspectionError(f"无法从目录推断存档类型：{save_path.parent}；请显式传入 save_kind。")


def _read_status_member(save_path: Path, max_status_bytes: int) -> bytes:
    if max_status_bytes < 0:
        raise ValueError("max_status_bytes 不能为负数。")
    if save_path.is_symlink():
        raise SaveArchiveSecurityError("拒绝读取符号链接形式的存档。", code="not_a_file")
    if not save_path.exists():
        raise SaveInspectionError(f"存档不存在：{save_path}", code="file_missing")
    if not save_path.is_file():
        raise SaveInspectionError(f"存档路径不是文件：{save_path}", code="not_a_file")
    try:
        with zipfile.ZipFile(save_path) as archive:
            matches = [
                item
                for item in archive.infolist()
                if item.filename.replace("\\", "/").casefold() == STATUS_MEMBER_NAME
            ]
            if not matches:
                raise SaveArchiveSecurityError(
                    "存档根目录缺少 status 成员。", code="missing_status"
                )
            if len(matches) != 1:
                raise SaveArchiveSecurityError(
                    "存档包含重复 status 根成员，拒绝有歧义的读取。",
                    code="duplicate_status",
                )
            info = matches[0]
            if info.is_dir():
                raise SaveArchiveSecurityError("status 必须为普通文件。", code="missing_status")
            if info.file_size < 0 or info.file_size > max_status_bytes:
                raise SaveArchiveSecurityError(
                    f"status 声明大小 {info.file_size} 超过读取上限 {max_status_bytes}。",
                    code="status_too_large",
                )
            with archive.open(info, "r") as stream:
                chunks: list[bytes] = []
                remaining = max_status_bytes + 1
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(chunks)
            if len(data) > max_status_bytes:
                raise SaveArchiveSecurityError(
                    f"status 实际读取大小超过上限 {max_status_bytes}。",
                    code="status_too_large",
                )
            return data
    except SaveArchiveSecurityError:
        raise
    except zipfile.BadZipFile as exc:
        raise SaveInspectionError(
            f"存档不是有效 ZIP：{save_path}：{exc}",
            code="invalid_zip",
        ) from exc
    except (EOFError, NotImplementedError, RuntimeError) as exc:
        raise SaveInspectionError(
            f"存档成员无法读取：{save_path}：{exc}",
            code="invalid_zip",
        ) from exc
    except OSError as exc:
        raise SaveInspectionError(
            f"无法读取存档 {save_path}：{exc}",
            code="io_error",
        ) from exc


def _decode_status(data: bytes) -> str:
    lines = iter_decoded_lines(io.BytesIO(data), strip_utf8_bom=True)
    text = "".join(lines)
    return text


def _canonical_token(token: str) -> str:
    normalized, _ = normalize_mod_tokens((token,))
    return normalized[0]


def _record_for_token(token: str, records: Sequence[ModRecord]) -> tuple[ModRecord, str] | None:
    canonical = _canonical_token(token)
    local_base, _, local_patch_text = canonical.rpartition(":")
    local_patch = int(local_patch_text) if local_patch_text.isdigit() else 0
    candidates: list[ModRecord] = []
    for record in records:
        record_token = record.ref.options_token(0).casefold()
        if record.ref.source is ModSource.WORKSHOP:
            if record_token == canonical:
                candidates.append(record)
            continue
        record_base, _, _ = record_token.rpartition(":")
        if record_base != local_base:
            continue
        if local_patch != 0 and local_patch not in record.patch_ids:
            continue
        candidates.append(record)

    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (
            0 if item.ref.source is ModSource.WORKSHOP else 1,
            str(item.ref).casefold(),
        )
    )
    return candidates[0], canonical


def _build_bindings(
    required_tokens: Sequence[str],
    available_records: Sequence[ModRecord],
    active_tokens: Sequence[str],
) -> tuple[tuple[_TokenBinding, ...], bool]:
    canonical_active: list[str] = []
    for token in active_tokens:
        try:
            canonical_active.append(_canonical_token(token))
        except (GemParseError, ValueError):
            canonical_active.append(token.strip().casefold())
    active_positions: dict[str, int] = {}
    for index, token in enumerate(canonical_active):
        active_positions.setdefault(token, index)

    bindings: list[_TokenBinding] = []
    for expected_position, raw_token in enumerate(required_tokens):
        match = _record_for_token(raw_token, available_records)
        if match is None:
            try:
                canonical = _canonical_token(raw_token)
            except (GemParseError, ValueError):
                canonical = raw_token.strip().casefold()
            record = None
        else:
            record, canonical = match
        bindings.append(
            _TokenBinding(
                raw_token=raw_token,
                canonical_token=canonical,
                record=record,
                expected_position=expected_position,
                current_position=active_positions.get(canonical),
            )
        )

    active_required = [
        binding.current_position for binding in bindings if binding.current_position is not None
    ]
    order_mismatch = any(left >= right for left, right in itertools.pairwise(active_required))
    required_set = {binding.canonical_token for binding in bindings}
    extra_active = any(token not in required_set for token in canonical_active)
    return tuple(bindings), order_mismatch or extra_active


def _overall_status(
    statuses: Sequence[SaveModItemStatus],
    *,
    order_mismatch: bool,
) -> Literal["ready", "order_diff", "inactive", "missing_or_mismatch"]:
    values = {status.status for status in statuses}
    if "missing_or_mismatch" in values:
        return "missing_or_mismatch"
    if "inactive" in values:
        return "inactive"
    if order_mismatch or "order_diff" in values:
        return "order_diff"
    return "ready"


class SaveInspectorService:
    """只读解析 `.sav`，比较精确引擎 token 并生成加载草稿。"""

    def __init__(self, *, max_status_bytes: int = DEFAULT_MAX_STATUS_BYTES) -> None:
        if max_status_bytes < 0:
            raise ValueError("max_status_bytes 不能为负数。")
        self.max_status_bytes = max_status_bytes

    def inspect(
        self,
        save_path: Path,
        available_records: Sequence[ModRecord],
        active_tokens: Sequence[str],
        *,
        save_kind: Literal["campaign", "save"] | None = None,
    ) -> SaveModReport:
        """读取单个存档并逐项比较已安装记录与当前激活顺序。"""
        path = Path(save_path)
        detected_kind = save_kind or _infer_save_kind(path)
        if detected_kind not in {"campaign", "save"}:
            raise ValueError(f"不支持 save_kind={detected_kind!r}。")
        status_bytes = _read_status_member(path, self.max_status_bytes)
        text = _decode_status(status_bytes)
        try:
            document = parse_gem_bytes(text.encode("utf-8"))
        except (GemParseError, UnicodeError) as exc:
            raise SaveInspectionError(
                f"status 不是有效的 UTF-8 GEM 文档：{exc}",
                code="invalid_status_syntax",
            ) from exc
        if document.root.key.casefold() != "saveinfo":
            raise SaveInspectionError(
                "status GEM 根块必须是 saveinfo。",
                code="invalid_saveinfo",
            )

        mods_blocks = direct_children(document.root, "mods")
        if len(mods_blocks) > 1:
            raise SaveInspectionError(
                "saveinfo 下存在多个 mods 块，拒绝有歧义的读取。",
                code="invalid_saveinfo",
            )
        required_tokens = (
            tuple(value.value for value in mods_blocks[0].values) if mods_blocks else ()
        )
        bindings, order_mismatch = _build_bindings(
            required_tokens,
            tuple(available_records),
            tuple(active_tokens),
        )

        item_statuses: list[SaveModItemStatus] = []
        for binding in bindings:
            if binding.record is None:
                item_status = "missing_or_mismatch"
            elif binding.current_position is None:
                item_status = "inactive"
            elif order_mismatch:
                item_status = "order_diff"
            else:
                item_status = "ready"
            item_statuses.append(
                SaveModItemStatus(
                    token=binding.raw_token,
                    status=item_status,
                    resolved_ref=binding.record.ref if binding.record is not None else None,
                    expected_position=binding.expected_position,
                    current_position=binding.current_position,
                )
            )

        save_name = _first_value(document, "saveinfo", "name") or path.stem
        return SaveModReport(
            save_path=path,
            save_kind=detected_kind,
            save_name=save_name,
            game_version=_first_value(document, "saveinfo", "gameVersion"),
            timestamp=_integer_field(document, "timestamp"),
            army=_first_value(document, "saveinfo", "army"),
            enemy_army=_first_value(document, "saveinfo", "enemyArmy"),
            region=_first_value(document, "saveinfo", "region"),
            difficulty=_first_value(document, "saveinfo", "difficulty"),
            played_games=_integer_field(document, "playedGames"),
            required_tokens=required_tokens,
            item_statuses=tuple(item_statuses),
            overall_status=_overall_status(item_statuses, order_mismatch=order_mismatch),
            saveinfo_version=_optional_integer_field(document, "version"),
        )

    def scan_profile(
        self,
        profile_path: Path,
        available_records: Sequence[ModRecord],
        active_tokens: Sequence[str],
    ) -> SaveScanResult:
        """扫描 campaign/save 下的全部存档，并将坏文件隔离为 issue。"""
        profile = Path(profile_path)
        reports: list[SaveModReport] = []
        issues: list[SaveScanIssue] = []
        if not profile.is_dir():
            return SaveScanResult(
                reports=(),
                issues=(
                    SaveScanIssue(
                        save_path=profile,
                        code="not_a_file",
                        message=f"Profile 路径不是目录：{profile}",
                    ),
                ),
            )
        save_paths = sorted(
            (
                path
                for folder_name in ("campaign", "save")
                for path in (profile / folder_name).glob("*.sav")
                if path.is_file()
            ),
            key=lambda path: (str(path).casefold(), str(path)),
        )
        for path in save_paths:
            try:
                reports.append(self.inspect(path, available_records, active_tokens))
            except SaveInspectionError as exc:
                issues.append(
                    SaveScanIssue(
                        save_path=path,
                        code=exc.code,
                        message=str(exc),
                    )
                )
            except OSError as exc:
                issues.append(
                    SaveScanIssue(
                        save_path=path,
                        code="io_error",
                        message=f"读取存档失败：{exc}",
                    )
                )
        return SaveScanResult(reports=tuple(reports), issues=tuple(issues))

    @staticmethod
    def make_sync_plan(report: SaveModReport) -> SaveSyncPlan:
        """从已安装绑定生成只读加载草稿；缺失项不静默删除。"""
        missing_tokens = tuple(
            item.token
            for item in report.item_statuses
            if item.status == "missing_or_mismatch" or item.resolved_ref is None
        )
        can_apply = not missing_tokens
        return SaveSyncPlan(
            report=report,
            can_apply=can_apply,
            load_tokens=(
                tuple(_canonical_token(item.token) for item in report.item_statuses)
                if can_apply
                else ()
            ),
            refs=(
                tuple(
                    item.resolved_ref
                    for item in report.item_statuses
                    if item.resolved_ref is not None
                )
                if can_apply
                else ()
            ),
            missing_tokens=missing_tokens,
        )


__all__ = [
    "DEFAULT_MAX_STATUS_BYTES",
    "SaveArchiveSecurityError",
    "SaveInspectionError",
    "SaveInspectorService",
    "SaveScanIssue",
    "SaveScanResult",
    "SaveSyncPlan",
]
