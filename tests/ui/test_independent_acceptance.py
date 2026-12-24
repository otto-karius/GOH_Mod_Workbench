"""主 Agent 使用真实业务门面核验跨页面、后台任务和用户操作，写入仅限隔离环境。"""

from __future__ import annotations

import ast
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtWidgets import QLineEdit, QPushButton, QWidget
from shiboken6 import isValid

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import (
    AppConfig,
    ConfigPaths,
    ModRef,
    ModSource,
    SteamDiscoveryResult,
    SteamManifestInfo,
)
from goh_mm.core.process_guard import ProcessGuard
from goh_mm.core.steam_discovery import SteamDiscovery
from goh_mm.i18n.translator import Translator
from goh_mm.services.config_service import ConfigService
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.diff_dialog import DiffDialog
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.main_window import MainWindow
from goh_mm.ui.pages.saves_page import SavesPage


class _IsolatedDiscovery(SteamDiscovery):
    """走真实 Profile 解析与 Catalogue，只替换注册表和本机 Steam 定位。"""

    def __init__(self, environment: SimpleNamespace) -> None:
        self.environment = environment

    def discover(self) -> SteamDiscoveryResult:
        environment = self.environment
        return SteamDiscoveryResult(
            steam_root=environment.root / "steam",
            library_root=environment.library_root,
            game_root=environment.game_root,
            docs_root=environment.docs_root,
            workshop_path=environment.workshop_root,
            manifest=SteamManifestInfo(
                install_dir=environment.game_root,
                build_id="fixture-build",
                language="schinese",
                game_directory_name=environment.game_root.name,
            ),
            profiles=self.discover_profiles(environment.docs_root),
            active_profile_id="offline",
            game_version="1.069.0",
            game_language_directory="ch",
            workshop_items=(),
        )


@pytest.fixture
def review_case(qapp, qtbot, tmp_path: Path, isolated_goh_environment: SimpleNamespace):
    """给主验收提供真实 Facade/Context 和两个完全隔离的档案。"""
    environment = isolated_goh_environment
    another = environment.docs_root / "profiles" / "12345"
    another.mkdir()
    (another / "options.set").write_bytes(b"{options\r\n}\r\n")
    (another / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')
    (environment.local_mod / "mod.info").write_text(
        '{mod {name "<c(DAA520)>基础模组</c>"} {tags "Conquest, Core"}}', encoding="utf-8"
    )
    addon = environment.game_root / "mods" / "addon"
    (addon / "resource/set").mkdir(parents=True)
    (addon / "mod.info").write_text(
        '{mod {name "Addon"} {require "super_menu"} {minGameVersion "any"}}',
        encoding="utf-8",
    )
    (environment.local_mod / "resource/set").mkdir(parents=True)
    (environment.local_mod / "resource/set/entitymanager.set").write_bytes(b"{value base}\n")
    (addon / "resource/set/entitymanager.set").write_bytes(b"{value addon}\n")
    with zipfile.ZipFile(environment.pak, "a") as archive:
        archive.writestr("set/entitymanager.set", b"{value vanilla}\n")
    paths = AppPaths.discover(app_dir=tmp_path, environ={"APPDATA": str(tmp_path / "appdata")})
    config = replace(
        AppConfig.default(),
        paths=ConfigPaths(
            game_path=environment.game_root,
            workshop_path=environment.workshop_root,
            docs_path=environment.docs_root,
            active_profile_id="offline",
        ),
        ui=replace(AppConfig.default().ui, onboarding_seen=True),
    )
    ConfigService(paths.config_file).save(config)
    processes: list[tuple[int, str]] = []
    launches: list[str] = []
    facade = WorkbenchFacade(
        paths,
        guard=ProcessGuard(process_probe=lambda: processes),
        discovery=_IsolatedDiscovery(environment),
        launcher_uri_opener=lambda uri: launches.append(uri),
    )
    assert facade.refresh().applied
    context = UiContext(facade, Translator(language="zh_CN"))
    errors: list[str] = []
    context.error.connect(errors.append)
    widgets: list[QWidget] = []

    def window(**kwargs) -> MainWindow:
        wait_refresh = kwargs.pop("wait_refresh", True)
        result = MainWindow(context, **kwargs)
        widgets.append(result)
        qtbot.addWidget(result)
        result.show()
        qapp.processEvents()
        if wait_refresh:
            qtbot.waitUntil(lambda: not context.tasks.is_running("window.refresh"), timeout=3000)
            qapp.processEvents()
        return result

    case = SimpleNamespace(
        environment=environment,
        facade=facade,
        context=context,
        errors=errors,
        widgets=widgets,
        processes=processes,
        launches=launches,
        window=window,
        addon=ModRef(ModSource.LOCAL, "addon"),
        base=ModRef(ModSource.LOCAL, "super_menu"),
    )
    yield case
    facade.discard_draft()
    for widget in reversed(widgets):
        if isValid(widget):
            widget.close()
    context.shutdown()
    assert context.tasks.wait_for_done(3000), "隔离短任务必须安全结束，不遗留测试线程。"
    qapp.processEvents()


def _find(window: QWidget, kind, name: str):
    """按稳定 objectName 从实际控件树查找用户操作目标。"""
    widget = window.findChild(kind, name)
    assert widget is not None, name
    return widget


def _settled(qtbot, case: SimpleNamespace, key: str) -> None:
    """等待一个已提交公开任务真正结束，不能以空事件循环冒充完成。"""
    qtbot.waitUntil(lambda: not case.context.tasks.is_running(key), timeout=4000)


def test_real_snapshot_ui_shows_notes_and_both_complete_orders_without_writing(review_case, qtbot):
    """真实快照接线要展示纯调序与备注；读取和切换语言不能回滚文件。"""
    case = review_case
    (case.environment.game_root / "mods/addon/mod.info").write_text(
        '{mod {name "Independent addon"} {minGameVersion "any"}}', encoding="utf-8"
    )
    assert case.facade.refresh().applied
    case.facade.set_draft_refs([case.base, case.addon])
    case.facade.apply_active()
    snapshot = case.facade.create_snapshot(notes="独立验收：只读对照")
    case.facade.set_draft_refs([case.addon, case.base])
    case.facade.apply_active()
    original = case.environment.options_path.read_bytes()
    window = case.window(unsaved_choice=lambda: "discard")
    page = _find(window, SavesPage, "SavesPage")
    case.context.request_navigation("saves")
    page.tabs.setCurrentIndex(1)
    _settled(qtbot, case, "ui.c.saves.snapshots")
    rows = [
        row
        for row in range(page.snapshot_table.rowCount())
        if page.snapshot_table.item(row, 0).data(Qt.ItemDataRole.UserRole).snapshot_id
        == snapshot.snapshot_id
    ]
    assert len(rows) == 1
    page.snapshot_table.selectRow(rows[0])
    qtbot.waitUntil(lambda: page.snapshot_preview.topLevelItemCount() == 2, timeout=4000)
    _settled(qtbot, case, "ui.c.saves.preview")
    assert page.snapshot_table.item(rows[0], 2).text() == "独立验收：只读对照"
    assert [page.snapshot_preview.topLevelItem(i).text(1) for i in range(2)] == [
        "super_menu:0",
        "addon:0",
    ]
    assert [page.snapshot_preview.topLevelItem(i).text(2) for i in range(2)] == [
        "addon:0",
        "super_menu:0",
    ]
    assert "顺序" in page.snapshot_preview_hint.text()
    case.context.set_language("en_US")
    assert "current" in page.snapshot_preview.headerItem().text(2).casefold()
    assert page.snapshot_preview.topLevelItemCount() == 2
    assert case.environment.options_path.read_bytes() == original
    assert not case.errors


def test_real_large_diff_ui_labels_coarse_regions_and_keeps_full_text(
    review_case, qtbot, monkeypatch
):
    """Exercise the actual bounded fallback with no native module available."""
    import sys

    monkeypatch.setitem(sys.modules, "goh_mm_native", None)
    _large_diff(review_case, qtbot, coarse=True)


def test_native_diff_preserves_full_text_and_no_warning(review_case, qtbot):
    _large_diff(review_case, qtbot, coarse=False)


def _large_diff(review_case, qtbot, *, coarse):
    case = review_case
    for ref in (case.base, case.addon):
        text = "{review\n" + f'{{item "{ref.mod_id}"}}\n' * 1200 + "}\n"
        path = case.environment.game_root / "mods" / ref.mod_id / "resource/set/entitymanager.set"
        path.write_text(text, encoding="utf-8", newline="")
    case.facade.set_draft_refs([case.base, case.addon])
    case.facade.analyze_conflicts()
    conflict = next(
        item
        for item in case.facade.state.conflicts.conflicts
        if item.vfs_path == "set/entitymanager.set"
    )
    dialog = DiffDialog(case.context, conflict)
    case.widgets.append(dialog)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(
        lambda: dialog.winner_loser_view.left.toPlainText().count('{item "addon"}') == 1200,
        timeout=4000,
    )
    assert dialog.coarse_notice.isVisible() == coarse
    assert case.context.translator.has_key("ui.c.diff.coarse_notice")
    if coarse:
        assert "整块" in dialog.coarse_notice.text()
    left = dialog.winner_loser_view.left.toPlainText()
    right = dialog.winner_loser_view.right.toPlainText()
    assert left.count('{item "addon"}') == 1200
    assert right.count('{item "super_menu"}') == 1200
    case.context.set_language("en_US")
    if coarse:
        assert "block" in dialog.coarse_notice.text().casefold()
    assert dialog.coarse_notice.isVisible() == coarse
    assert dialog.winner_loser_view.left.toPlainText() == left
    assert dialog.winner_loser_view.right.toPlainText() == right
    assert not case.errors


def test_real_facade_assembly_loads_all_four_pages_without_hidden_api_errors(review_case, qtbot):
    """真实页面必须能调用真实 Facade；fake 方法存在不能证明交付完整。"""
    case = review_case
    window = case.window(unsaved_choice=lambda: "discard")
    case.facade.set_draft_refs([case.base, case.addon])
    case.context.sync_state()
    for page in ("mods", "conflicts", "saves", "diagnostics"):
        case.context.request_navigation(page)
        qtbot.wait(80)
    _settled(qtbot, case, "ui.c.conflicts.analyze")
    _settled(qtbot, case, "ui.c.saves.scan")
    _settled(qtbot, case, "ui.c.saves.snapshots")
    _settled(qtbot, case, "ui.c.diagnostics.scan")
    assert window.nav.count() == 4
    assert not case.errors
    assert not case.launches


@pytest.mark.parametrize("choice", ["cancel", "discard", "save"])
def test_profile_switch_save_discard_cancel_has_real_disk_effects(review_case, qtbot, choice: str):
    """在设置路径页切换账号时，三路确认必须保留/丢弃/写入旧档草稿。"""
    case = review_case
    window = case.window(unsaved_choice=lambda: choice)
    old_options = case.environment.options_path
    original = old_options.read_bytes()
    case.facade.set_draft_refs([case.base, case.addon])
    case.context.sync_state()
    dialog = SettingsDialog(case.context, window, unsaved_choice=lambda: choice)
    qtbot.addWidget(dialog)
    combo = dialog.profile_combo
    target_index = combo.findData("12345")
    assert target_index >= 0
    combo.setCurrentIndex(target_index)
    dialog.save()
    if choice == "cancel":
        assert case.facade.state.active.profile_id == "offline"
        assert case.facade.state.active.dirty
        assert old_options.read_bytes() == original
    else:
        qtbot.waitUntil(lambda: case.facade.state.active.profile_id == "12345", timeout=3000)
        assert not case.facade.state.active.draft_tokens
        assert not case.facade.state.active.dirty
        if choice == "save":
            assert b"addon:0" in old_options.read_bytes()
            assert case.facade.list_snapshots("offline")
        else:
            assert old_options.read_bytes() == original
    assert not case.errors
    assert not case.launches


def test_process_poll_locks_apply_but_preserves_draft_and_preset_save(review_case, qtbot):
    """真实 Context 后台轮询锁写按钮，仍允许编辑与保存预设。"""
    case = review_case
    window = case.window(unsaved_choice=lambda: "discard")
    case.facade.set_draft_refs([case.base, case.addon])
    case.context.sync_state()
    options = case.environment.options_path.read_bytes()
    case.processes.append((8765, "call_to_arms_ed.exe"))
    case.context.poll_process_now()
    qtbot.waitUntil(lambda: bool(case.facade.state.process_status.running), timeout=2000)
    apply = _find(window, QPushButton, "applyButton")
    qtbot.waitUntil(lambda: not apply.isEnabled(), timeout=1000)
    case.facade.create_preset("游戏运行时仍能保存")
    case.context.sync_state()
    assert case.facade.state.presets[0].mods == (case.base, case.addon)
    assert case.environment.options_path.read_bytes() == options
    assert case.facade.state.active.draft_refs == (case.base, case.addon)
    assert not case.errors


def test_real_worker_does_not_block_typing_or_gui_heartbeat(review_case, qtbot, monkeypatch, qapp):
    """慢发现仍允许搜索输入和计时器重绘，实际 refresh 必须在 GUI 线程之外。"""
    case = review_case
    started = threading.Event()
    release = threading.Event()
    threads: list[QThread] = []
    original_refresh = case.facade.refresh

    def slow_refresh(*args, **kwargs):
        threads.append(QThread.currentThread())
        started.set()
        assert release.wait(4), "测试未释放受控后台任务。"
        return original_refresh(*args, **kwargs)

    monkeypatch.setattr(case.facade, "refresh", slow_refresh)
    window = case.window(unsaved_choice=lambda: "discard", wait_refresh=False)
    ticks: list[int] = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    try:
        qtbot.waitUntil(started.is_set, timeout=1000)
        search = _find(window, QLineEdit, "catalogueSearch")
        search.setFocus()
        qtbot.keyClicks(search, "id:3843")
        qtbot.waitUntil(lambda: len(ticks) >= 5, timeout=500)
        assert search.text() == "id:3843"
        assert all(thread != qapp.thread() for thread in threads)
    finally:
        timer.stop()
        release.set()
    _settled(qtbot, case, "window.refresh")
    assert not case.errors


def test_every_literal_ui_translation_key_exists_in_both_final_json_dictionaries():
    """最终 locale 必须包含源码实际调用的键，不能只让两个不完整词典互相相等。"""
    root = Path(__file__).resolve().parents[2] / "src/goh_mm"
    keys: dict[str, str] = {}
    for path in [root / "app.py", *sorted((root / "ui").rglob("*.py"))]:
        module = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(module):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"tr", "text"}
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                key = node.args[0].value
                if key.startswith(("ui.", "common.", "mods.", "process.", "profile.")):
                    keys[key] = f"{path.name}:{node.lineno}"
    for language in ("zh_CN", "en_US"):
        translator = Translator(language=language)
        missing = {key: source for key, source in keys.items() if not translator.has_key(key)}
        assert not missing, (language, missing)


def test_late_cancel_cannot_hide_a_successfully_committed_write(review_case, qtbot, tmp_path: Path):
    """事务已经成功写盘时，晚到取消不能让 UI 误报“已取消且未执行”。"""
    case = review_case
    committed = threading.Event()
    release = threading.Event()
    destination = tmp_path / "committed.txt"
    delivered: list[str] = []
    finished: list[str] = []

    def write_transaction(_job):
        destination.write_text("committed", encoding="utf-8")
        committed.set()
        assert release.wait(3)
        return "successfully committed"

    assert case.context.run_job(
        "review.write",
        write_transaction,
        mutating=True,
        on_success=delivered.append,
        on_finished=finished.append,
    )
    try:
        qtbot.waitUntil(committed.is_set, timeout=1000)
        assert case.context.cancel_job("review.write")
    finally:
        release.set()
    _settled(qtbot, case, "review.write")
    assert destination.read_text(encoding="utf-8") == "committed"
    assert delivered == ["successfully committed"]
    assert finished == ["success"]


def test_rapid_profile_selection_is_serialized_or_keeps_the_latest_choice(
    review_case, qtbot, monkeypatch
):
    """设置路径页切换档案时的后台提交必须串行互斥，不能触发竞态抢占。"""
    case = review_case
    other = case.environment.docs_root / "profiles/67890"
    other.mkdir()
    (other / "options.set").write_bytes(b"{options}")
    (other / "settings.set").write_bytes(b'{settings {lastGameVersion "1.069.0"}}')
    case.facade.refresh()
    case.context.sync_state()
    window = case.window(unsaved_choice=lambda: "discard")
    _settled(qtbot, case, "window.refresh")
    dialog = SettingsDialog(case.context, window, unsaved_choice=lambda: "discard")
    qtbot.addWidget(dialog)
    combo = dialog.profile_combo
    local = threading.local()
    entered = {name: threading.Event() for name in ("12345", "67890")}
    released = {name: threading.Event() for name in entered}
    original_select = case.facade.select_profile
    original_discover = case.facade.discovery.discover

    def select(profile_id, **kwargs):
        local.target = profile_id
        return original_select(profile_id, **kwargs)

    def discover():
        target = getattr(local, "target", None)
        if target in entered:
            entered[target].set()
            assert released[target].wait(3)
        return original_discover()

    monkeypatch.setattr(case.facade, "select_profile", select)
    monkeypatch.setattr(case.facade.discovery, "discover", discover)
    try:
        combo.setCurrentIndex(combo.findData("12345"))
        dialog.save()
        qtbot.waitUntil(entered["12345"].is_set, timeout=1000)
        assert not dialog.save_button.isEnabled()
        released["12345"].set()
        _settled(qtbot, case, "settings.save")
        qtbot.waitUntil(lambda: case.facade.state.active.profile_id == "12345", timeout=2000)
    finally:
        for event in released.values():
            event.set()


def test_settings_path_status_checks_never_probe_directories_on_the_gui_thread(
    review_case, qtbot, monkeypatch, qapp
):
    """路径可能在慢盘或网络上，构造/输入状态提示也必须走后台文件探测。"""
    case = review_case
    roots = {
        case.environment.game_root,
        case.environment.workshop_root,
        case.environment.docs_root,
    }
    probes: list[tuple[Path, bool]] = []
    original = Path.is_dir

    def observed(path: Path) -> bool:
        if path in roots:
            probes.append((path, QThread.currentThread() == qapp.thread()))
        return original(path)

    monkeypatch.setattr(Path, "is_dir", observed)
    dialog = SettingsDialog(case.context)
    case.widgets.append(dialog)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(
        lambda: (
            bool(probes)
            and dialog.path_labels["game"].text() == case.context.tr("ui.d.settings.path_valid")
        ),
        timeout=3000,
    )
    assert not any(on_gui for _, on_gui in probes), probes
    assert dialog.path_labels["game"].text() == case.context.tr("ui.d.settings.path_valid")
    missing = case.environment.game_root / "missing-child"
    roots.add(missing)
    dialog.game_path_edit.setText(str(missing))
    qtbot.waitUntil(
        lambda: dialog.path_labels["game"].text() == case.context.tr("ui.d.settings.path_invalid"),
        timeout=2000,
    )
    assert not any(on_gui for _, on_gui in probes), probes


def test_patch_preview_is_memory_only(review_case, qtbot):
    from goh_mm.ui.dialogs.patch_dialog import PatchDialog

    case = review_case
    case.facade.set_draft_refs([case.base, case.addon])
    case.facade.analyze_conflicts()
    case.context.sync_state()
    before = case.environment.options_path.read_bytes()
    dialog = PatchDialog(case.context)
    qtbot.addWidget(dialog)
    assert not dialog.install.isEnabled()
    assert dialog.source.count() >= 1
    assert not (case.environment.game_root / "mods" / "zz_workbench_patch").exists()
    assert before == case.environment.options_path.read_bytes()


def test_save_jpeg_and_drift_ui(review_case, qtbot, tmp_path):
    from PySide6.QtGui import QImage

    from goh_mm.core.models import WorkshopChange, WorkshopMeta
    from goh_mm.ui.pages.mods_page import ModsPage

    case = review_case
    window = case.window(unsaved_choice=lambda: "discard")
    page = _find(window, SavesPage, "SavesPage")
    report = case.facade.scan_saves().reports[0]
    path = tmp_path / "sample.sav"
    jpg = tmp_path / "preview.jpg"
    image = QImage(320, 180, QImage.Format.Format_RGB32)
    image.fill(0xFF3388AA)
    assert image.save(str(jpg))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("screenshot.jpg", jpg.read_bytes())
    raw = path.read_bytes()
    stamp = path.stat().st_mtime_ns
    updated = replace(
        report, save_path=path, timestamp=100, required_tokens=("mod_123:0", "dlc1:0")
    )
    catalog = replace(
        case.facade.state.catalogue,
        workshop_items=(WorkshopMeta("123", time_updated=300),),
        dlc=(("1911520", False),),
        workshop_changes=(
            WorkshopChange("123", "saved", "100", "200", "300", 100, 300, True, True),
        ),
    )
    state = replace(case.facade.state, catalogue=catalog)
    page.set_state(state)
    page._render_save_details(updated)
    assert not page.thumbnail.pixmap().isNull()
    assert page.thumbnail.pixmap().width() <= 228
    assert "1911520" in page.save_evidence.text()
    assert "200" in page.save_evidence.text()
    mods = window.findChild(ModsPage)
    mods.set_state(state)
    assert "100" in mods.drift.text()
    assert "200" in mods.drift.text()
    assert path.read_bytes() == raw
    assert path.stat().st_mtime_ns == stamp


def test_developer_page_toggle_keeps_draft(review_case):
    case = review_case
    window = case.window(unsaved_choice=lambda: "discard")
    case.facade.set_draft_refs([case.base, case.addon])
    state = case.facade.state
    assert window.nav.count() == 4
    window.set_state(
        replace(
            state,
            config=replace(state.config, ui=replace(state.config.ui, show_developer_tools=True)),
        )
    )
    assert window.nav.count() == 5
    window.nav.setCurrentRow(4)
    assert window.stack.currentIndex() == 4
    window.set_state(state)
    assert window.nav.count() == 4
    assert window.stack.currentIndex() == 0
    assert case.facade.state.active.draft_refs == (case.base, case.addon)


def test_running_game_is_advisory(review_case, qtbot):
    case = review_case
    case.facade.guard.monitor_game = True
    window = case.window(unsaved_choice=lambda: "discard")
    case.facade.set_draft_refs([case.base, case.addon])
    case.context.sync_state()
    case.processes.append((123, "call_to_arms.exe"))
    case.context.poll_process_now()
    qtbot.waitUntil(lambda: case.facade.state.process_status.running)
    assert "仅监测" in window.write_lock_banner.text()
    qtbot.waitUntil(lambda: _find(window, QPushButton, "applyButton").isEnabled())
    case.facade.apply_active()
    assert b"addon" in case.environment.options_path.read_bytes()
    assert not case.launches


def test_cleanup_actions_and_guides(review_case, qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from goh_mm.ui.file_actions import cleanup, tutorial

    case = review_case
    window = case.window(unsaved_choice=lambda: "discard")
    messages = []
    monkeypatch.setattr(QMessageBox, "information", lambda _, title, text: messages.append(text))
    for topic in ("dev", "patch"):
        tutorial(window, case.context, topic)
    assert "mod.info" in messages[0]
    assert "zz_workbench_patch" in messages[1]
    profile = case.environment.options_path.parent
    save = profile / "save/selected.sav"
    save.parent.mkdir(exist_ok=True)
    save.write_bytes(b"fixture")
    done = []
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.No)
    cleanup(window, case.context, lambda: done.append(1), save)
    assert save.exists()
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Yes)
    cleanup(window, case.context, lambda: done.append(1), save)
    qtbot.waitUntil(lambda: len(done) == 1)
    assert not save.exists()
    assert "recovery" in messages[-1]
    case.environment.game_log.write_bytes(b"log")
    cleanup(window, case.context, lambda: done.append(1))
    qtbot.waitUntil(lambda: len(done) == 2)
    assert not case.environment.game_log.exists()
    assert not case.errors


def test_cleanup_interruption_details(review_case, qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from goh_mm.ui import file_actions

    case = review_case
    window = case.window(unsaved_choice=lambda: "discard")
    case.environment.game_log.write_bytes(b"log")
    messages = []

    def interrupt(request, root, storage, guard):
        try:
            raise PermissionError("interrupted")
        except PermissionError as e:
            raise file_actions.CleanupInterrupted(request, storage, 0, e) from e

    def confirm(box):
        messages.append((box.text(), box.detailedText()))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(file_actions, "recoverable_remove", interrupt)
    monkeypatch.setattr(QMessageBox, "exec", confirm)
    done = []
    file_actions.cleanup(window, case.context, lambda: done.append(1))
    qtbot.waitUntil(lambda: bool(done))
    assert "interrupted" in messages[-1][0]
    assert "recovery" in messages[-1][0]
    assert "game.log" in messages[-1][1]
    assert case.environment.game_log.read_bytes() == b"log"
