"""v1.6.0 设置页检测更新服务、SemVer 比较与安全外部链接打开测试。"""

from __future__ import annotations

import json
import urllib.error
from email.message import Message
from pathlib import Path

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import AppConfig, ConfigPaths, UpdateSettings
from goh_mm.i18n.translator import Translator
from goh_mm.services.config_service import ConfigService
from goh_mm.services.update_service import UpdateCheckResult, UpdateService, compare_semver
from goh_mm.ui.context import UiContext
from goh_mm.ui.desktop_opener import DesktopOpener
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog


def test_semver_comparison_with_prerelease() -> None:
    """SemVer 比较兼容 v 前缀及预发布标签顺序。"""
    assert compare_semver("v1.6.0", "1.5.0") == 1
    assert compare_semver("1.6.0", "v1.6.0") == 0
    assert compare_semver("1.6.0-beta.1", "1.6.0") == -1
    assert compare_semver("1.6.0-rc.1", "1.6.0-beta.2") == 1
    assert compare_semver("1.6.0-beta.2", "1.6.0-beta.10") == -1


def test_update_service_check_latest_and_errors() -> None:
    """离线模拟 GitHub Releases API 各种返回分支。"""
    release_payload = {
        "tag_name": "v1.7.0",
        "name": "GOH Mod Workbench v1.7.0",
        "html_url": "https://github.com/otto-karius/GOH_Mod_Workbench/releases/tag/v1.7.0",
        "published_at": "2026-12-01T10:00:00Z",
        "body": "## 更新内容\n- 修复若干问题",
        "assets": [
            {
                "name": "GOH_Mod_Workbench_v1.7.0_Portable.zip",
                "browser_download_url": "https://github.com/otto-karius/GOH_Mod_Workbench/releases/download/v1.7.0/GOH_Mod_Workbench_v1.7.0_Portable.zip",
                "size": 123456,
            },
            {
                "name": "GOH_Mod_Workbench_v1.7.0_Portable.zip.sha256",
                "browser_download_url": "https://github.com/otto-karius/GOH_Mod_Workbench/releases/download/v1.7.0/GOH_Mod_Workbench_v1.7.0_Portable.zip.sha256",
                "size": 110,
            },
        ],
    }

    def fake_fetch(url: str, _headers: dict[str, str], _timeout: float) -> bytes:
        if url.endswith(".sha256"):
            return b"abc123 *GOH_Mod_Workbench_v1.7.0_Portable.zip\n"
        return json.dumps(release_payload).encode("utf-8")

    service = UpdateService(fetch_fn=fake_fetch)
    res_update = service.check_latest(current_version="1.6.0")
    assert res_update.status == "update_available"
    assert res_update.latest_version == "1.7.0"
    assert res_update.sha256_text == "abc123 *GOH_Mod_Workbench_v1.7.0_Portable.zip"
    assert "修复若干问题" in res_update.notes

    res_same = service.check_latest(current_version="1.7.0")
    assert res_same.status == "up_to_date"

    def raise_403(_u: str, _h: dict[str, str], _t: float) -> bytes:
        raise urllib.error.HTTPError(_u, 403, "rate limit", Message(), None)

    res_err = UpdateService(fetch_fn=raise_403).check_latest("1.6.0")
    assert res_err.status == "error"
    assert "受限" in (res_err.error_message or "")

    def raise_timeout(_u: str, _h: dict[str, str], _t: float) -> bytes:
        raise TimeoutError("timed out")

    res_timeout = UpdateService(fetch_fn=raise_timeout).check_latest("1.6.0")
    assert res_timeout.status == "error"
    assert "超时" in (res_timeout.error_message or "")


def test_desktop_opener_open_web_url_whitelist(qapp) -> None:
    """open_web_url 严格拒绝非 https:// 链接。"""
    opened: list[str] = []
    opener = DesktopOpener(startfile_fn=opened.append, is_windows=True)
    bad = opener.open_web_url("file:///C:/Windows/notepad.exe")
    assert bad.ok is False
    assert opened == []

    bad_ctrl = opener.open_web_url("https://github.com/otto-karius/GOH\x00_Mod_Workbench")
    assert bad_ctrl.ok is False
    assert opened == []

    ok = opener.open_web_url("https://github.com/otto-karius/GOH_Mod_Workbench/releases")
    assert ok.ok is True
    assert opened == ["https://github.com/otto-karius/GOH_Mod_Workbench/releases"]


def test_settings_dialog_update_ui_and_ignore(qtbot, tmp_path: Path) -> None:
    """设置弹窗关于页可触发检查更新、展示日志与持久化忽略版本。"""
    app_paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    cfg_service = ConfigService(app_paths.config_file)
    cfg = AppConfig.default()
    cfg_service.save(
        AppConfig(
            schema_version=cfg.schema_version,
            paths=ConfigPaths(),
            ui=cfg.ui,
            launcher=cfg.launcher,
            safety=cfg.safety,
            presets=cfg.presets,
            update=UpdateSettings(auto_check_on_startup=False, ignored_version=None),
        )
    )
    facade = WorkbenchFacade(app_paths)
    context = UiContext(facade, Translator(language="zh_CN"))

    fake_result = UpdateCheckResult(
        status="update_available",
        current_version="1.6.0",
        latest_version="1.8.0",
        tag_name="v1.8.0",
        release_name="v1.8.0",
        release_url="https://github.com/otto-karius/GOH_Mod_Workbench/releases/tag/v1.8.0",
        notes="新增多项功能",
        sha256_text="deadbeef *GOH_Mod_Workbench_v1.8.0_Portable.zip",
    )
    dialog = SettingsDialog(
        context,
        path_validator=lambda _p: (),
        update_checker=lambda: fake_result,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.tabs.setCurrentIndex(dialog.tabs.count() - 1)

    dialog.check_for_updates()
    qtbot.waitUntil(lambda: dialog.open_release_button.isVisible(), timeout=3000)

    assert "1.8.0" in dialog.update_status_label.text()
    assert "deadbeef" in dialog.update_sha256_label.text()
    assert "新增多项功能" in dialog.update_notes_view.toPlainText()

    dialog.ignore_update_button.click()
    qtbot.waitUntil(
        lambda: facade.state.config.update.ignored_version == "1.8.0",
        timeout=3000,
    )
    assert "已忽略" in dialog.update_status_label.text()

    dialog.reject()
    context.shutdown()
