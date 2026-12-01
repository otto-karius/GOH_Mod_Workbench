"""基于 GitHub Releases API 的只读更新检测服务（方案 A）。"""

from __future__ import annotations

import json
import re
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from goh_mm import __version__ as APP_VERSION
from goh_mm.core.constants import (
    GITHUB_RELEASES_API_URL,
    GITHUB_RELEASES_PAGE_URL,
    UPDATE_REQUEST_TIMEOUT_SECONDS,
)

_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_MAX_SHA256_BYTES = 4096
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024

FetchBytesFn = Callable[[str, dict[str, str], float], bytes]


def _is_valid_https_url(url: str) -> bool:
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    parsed = urlsplit(url)
    return parsed.scheme == "https" and bool(parsed.netloc)


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """仅允许重定向到合法 HTTPS 地址。"""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not _is_valid_https_url(newurl):
            raise ValueError(f"拒绝重定向至非 HTTPS 地址：{newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True, slots=True)
class ReleaseAssetInfo:
    """GitHub Release 单个附件元数据。"""

    name: str
    download_url: str
    size: int


@dataclass(frozen=True, slots=True)
class UpdateCheckResult:
    """更新检测结果（只读，不含应用内自更新写入）。"""

    status: Literal["up_to_date", "update_available", "error"]
    current_version: str
    latest_version: str | None = None
    tag_name: str | None = None
    release_name: str | None = None
    release_url: str | None = None
    published_at: str | None = None
    notes: str = ""
    sha256_text: str | None = None
    assets: tuple[ReleaseAssetInfo, ...] = ()
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class ParsedSemVer:
    """解析后的 SemVer 结构，支持预发布权重比较。"""

    major: int
    minor: int
    patch: int
    prerelease: tuple[int | str, ...]

    @property
    def normalized(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if not self.prerelease:
            return base
        return f"{base}-" + ".".join(str(item) for item in self.prerelease)


def parse_semver(raw: str) -> ParsedSemVer | None:
    """解析带可选 `v` 前缀及预发布后缀的版本字符串。"""
    text = raw.strip()
    match = _SEMVER_RE.fullmatch(text)
    if match is None:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre_raw = match.group(4)
    pre_parts: list[int | str] = []
    if pre_raw:
        for token in pre_raw.split("."):
            if token.isdigit():
                pre_parts.append(int(token))
            else:
                pre_parts.append(token.casefold())
    return ParsedSemVer(
        major=major,
        minor=minor,
        patch=patch,
        prerelease=tuple(pre_parts),
    )


def compare_semver(left: str, right: str) -> int:
    """比较两个 SemVer 字符串：left > right 返回 1，相等返回 0，小于返回 -1。"""
    parsed_left = parse_semver(left)
    parsed_right = parse_semver(right)
    if parsed_left is None or parsed_right is None:
        raise ValueError(f"无法比较 SemVer 版本：{left!r} vs {right!r}")

    core_left = (parsed_left.major, parsed_left.minor, parsed_left.patch)
    core_right = (parsed_right.major, parsed_right.minor, parsed_right.patch)
    if core_left != core_right:
        return 1 if core_left > core_right else -1

    pre_left = parsed_left.prerelease
    pre_right = parsed_right.prerelease
    if not pre_left and not pre_right:
        return 0
    # 正式版始终高于同主次补丁号的预发布版
    if not pre_left:
        return 1
    if not pre_right:
        return -1

    for a, b in zip(pre_left, pre_right, strict=False):
        if a == b:
            continue
        if isinstance(a, int) and isinstance(b, int):
            return 1 if a > b else -1
        if isinstance(a, int):
            # SemVer 规范：数字标识符权重低于非数字标识符
            return -1
        if isinstance(b, int):
            return 1
        return 1 if a > b else -1
    if len(pre_left) == len(pre_right):
        return 0
    return 1 if len(pre_left) > len(pre_right) else -1


def _default_fetch_bytes(
    url: str,
    headers: dict[str, str],
    timeout: float,
    *,
    max_bytes: int = _MAX_RESPONSE_BYTES,
) -> bytes:
    if not _is_valid_https_url(url):
        raise ValueError(f"拒绝非 HTTPS 更新请求地址：{url}")
    # 已在前置校验严格限制仅允许 https:// 协议并阻止非 HTTPS 重定向
    request = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    context = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _HttpsOnlyRedirectHandler(),
    )
    with opener.open(request, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"更新服务响应体积超过安全上限（{max_bytes} 字节）。")
        return cast(bytes, data)


def _safe_https_url(raw: Any, *, fallback: str) -> str:
    if isinstance(raw, str):
        candidate = raw.strip()
        if _is_valid_https_url(candidate):
            return candidate
    return fallback


class UpdateService:
    """只读检查 GitHub Releases 最新版本并返回更新摘要。"""

    def __init__(
        self,
        *,
        api_url: str = GITHUB_RELEASES_API_URL,
        releases_page_url: str = GITHUB_RELEASES_PAGE_URL,
        timeout_seconds: float = UPDATE_REQUEST_TIMEOUT_SECONDS,
        fetch_fn: FetchBytesFn | None = None,
    ) -> None:
        self.api_url = api_url
        self.releases_page_url = releases_page_url
        self.timeout_seconds = timeout_seconds
        self._fetch = fetch_fn or _default_fetch_bytes

    def check_latest(self, current_version: str = APP_VERSION) -> UpdateCheckResult:
        """查询 GitHub 最新正式 Release 并与当前版本比较。"""
        parsed_current = parse_semver(current_version)
        normalized_current = parsed_current.normalized if parsed_current else current_version
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"GOH-Mod-Workbench/{normalized_current}",
        }
        try:
            raw_bytes = self._fetch(self.api_url, headers, self.timeout_seconds)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                msg = "仓库暂无正式发布的 Release 版本。"
            elif exc.code == 403:
                msg = "GitHub API 访问受限（可能触发频率限制），请稍后重试或直接访问发布页。"
            else:
                msg = f"检查更新失败：GitHub 返回 HTTP {exc.code}。"
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                release_url=self.releases_page_url,
                error_message=msg,
            )
        except urllib.error.URLError as exc:
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                release_url=self.releases_page_url,
                error_message=f"无法连接 GitHub 更新服务器：{exc.reason}",
            )
        except TimeoutError:
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                release_url=self.releases_page_url,
                error_message="连接 GitHub 更新服务器超时，请检查网络或代理设置。",
            )
        except (OSError, ValueError, ssl.SSLError) as exc:
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                release_url=self.releases_page_url,
                error_message=f"检查更新请求异常：{exc}",
            )

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                release_url=self.releases_page_url,
                error_message=f"GitHub 更新响应解析失败：{exc}",
            )

        if not isinstance(payload, Mapping):
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                release_url=self.releases_page_url,
                error_message="GitHub 更新响应格式异常。",
            )

        tag_name = str(payload.get("tag_name") or "").strip()
        parsed_latest = parse_semver(tag_name)
        if parsed_latest is None:
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                tag_name=tag_name or None,
                release_url=self.releases_page_url,
                error_message=f"最新 Release 标签版本号无法识别：{tag_name!r}",
            )

        latest_version = parsed_latest.normalized
        release_name = str(payload.get("name") or tag_name).strip()
        release_url = _safe_https_url(payload.get("html_url"), fallback=self.releases_page_url)
        published_at = str(payload.get("published_at") or "").strip() or None
        notes = str(payload.get("body") or "").strip()

        parsed_assets: list[ReleaseAssetInfo] = []
        sha256_url: str | None = None
        raw_assets = payload.get("assets")
        if isinstance(raw_assets, list):
            for entry in raw_assets:
                if not isinstance(entry, Mapping):
                    continue
                name = str(entry.get("name") or "").strip()
                dl_url = _safe_https_url(entry.get("browser_download_url"), fallback="")
                size = int(entry.get("size") or 0) if isinstance(entry.get("size"), int) else 0
                if name and dl_url:
                    parsed_assets.append(
                        ReleaseAssetInfo(name=name, download_url=dl_url, size=size)
                    )
                    if (
                        sha256_url is None
                        and name.casefold().endswith(".sha256")
                        and size <= _MAX_SHA256_BYTES
                    ):
                        sha256_url = dl_url

        try:
            cmp = compare_semver(latest_version, normalized_current)
        except ValueError as exc:
            return UpdateCheckResult(
                status="error",
                current_version=normalized_current,
                latest_version=latest_version,
                tag_name=tag_name,
                release_url=release_url,
                error_message=str(exc),
            )

        sha256_text: str | None = None
        if cmp > 0 and sha256_url is not None:
            sha256_text = self._try_fetch_sha256(sha256_url, headers)

        return UpdateCheckResult(
            status="update_available" if cmp > 0 else "up_to_date",
            current_version=normalized_current,
            latest_version=latest_version,
            tag_name=tag_name,
            release_name=release_name,
            release_url=release_url,
            published_at=published_at,
            notes=notes,
            sha256_text=sha256_text,
            assets=tuple(parsed_assets),
        )

    def _try_fetch_sha256(self, url: str, headers: dict[str, str]) -> str | None:
        try:
            raw = self._fetch(url, headers, min(5.0, self.timeout_seconds))
        except Exception:
            return None
        if len(raw) > _MAX_SHA256_BYTES:
            return None
        text = raw.decode("utf-8", errors="replace").strip()
        return text or None


__all__ = [
    "FetchBytesFn",
    "ParsedSemVer",
    "ReleaseAssetInfo",
    "UpdateCheckResult",
    "UpdateService",
    "compare_semver",
    "parse_semver",
]
