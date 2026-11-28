"""以真实只读 GoH 数据渲染五页主题/语言矩阵，输出图片、布局与心跳证据。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QApplication,
    QDialog,
    QLabel,
    QTableWidget,
    QToolButton,
    QTreeWidget,
    QWidget,
)

from goh_mm.application.facade import WorkbenchFacade
from goh_mm.core.app_paths import AppPaths
from goh_mm.core.models import AppConfig, ConfigPaths, ModSource, ShareCodeEntry, WorkshopMeta
from goh_mm.i18n.translator import Translator
from goh_mm.services.config_service import ConfigService
from goh_mm.ui.context import UiContext
from goh_mm.ui.dialogs.diff_dialog import DiffDialog
from goh_mm.ui.dialogs.import_dialog import ImportDialog
from goh_mm.ui.dialogs.missing_mods_dialog import MissingModsDialog
from goh_mm.ui.dialogs.settings_dialog import SettingsDialog
from goh_mm.ui.dialogs.share_code_dialog import ShareCodeDialog
from goh_mm.ui.dialogs.shortcut_dialog import ShortcutDialog
from goh_mm.ui.main_window import MainWindow


def _sources(root: Path) -> dict[str, str]:
    """将图片绑定到真实源码与词典，检测渲染期间的并行修改。"""
    files = [
        *sorted((root / "src").rglob("*.py")),
        *sorted((root / "src/goh_mm/i18n/locales").glob("*.json")),
    ]
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in files
    }


def _install_protection(protected: tuple[Path, ...]) -> None:
    """独立于业务代码禁止真实写入；此脚本不会触发真实游戏启动。"""

    def inside(value: object) -> bool:
        if not isinstance(value, (str, bytes, os.PathLike)):
            return False
        resolved = Path(os.fsdecode(value)).resolve()
        return any(resolved == root or resolved.is_relative_to(root) for root in protected)

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if event in {"subprocess.Popen", "os.startfile", "os.startfile/2", "os.system"}:
            command = str(arguments).casefold()
            if any(
                marker in command
                for marker in (
                    "call_to_arms.exe",
                    "call_to_arms_ed.exe",
                    "steam://rungameid/",
                    "steam://run/",
                    "-applaunch",
                )
            ):
                raise PermissionError("渲染验收禁止启动真实游戏。")
        if event == "open":
            path, _mode, flags = arguments[:3]
            if (
                isinstance(flags, int)
                and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
                and inside(path)
            ):
                raise PermissionError(f"渲染验收禁止写入真实数据：{path}")
        elif event in {"os.remove", "os.rmdir", "os.mkdir", "os.truncate", "os.utime", "os.chmod"}:
            if inside(arguments[0]):
                raise PermissionError(f"渲染验收禁止改变真实数据：{arguments[0]}")
        elif event in {"os.rename", "os.link", "os.symlink", "shutil.copyfile"}:
            candidates = arguments[:2] if event in {"os.rename", "os.link"} else arguments[1:2]
            if any(inside(value) for value in candidates):
                raise PermissionError("渲染验收禁止移动或覆盖真实数据。")

    sys.addaudithook(audit)


def main() -> int:
    """截图仅输出到指定隔离目录，不向游戏、Workshop 或档案写任何内容。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--width", type=int, default=1380)
    parser.add_argument("--height", type=int, default=860)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--dialogs", action="store_true")
    parser.add_argument("--details", action="store_true", help="检查各页面或弹窗的其余子标签")
    parser.add_argument("--language", choices=("zh_CN", "en_US"))
    parser.add_argument("--theme", choices=("tactical_dark", "clean_light"))
    parser.add_argument(
        "--pending-update",
        action="store_true",
        help="仅对模组页的内存展示快照叠加工坊待更新状态，不更改真实 ACF",
    )
    parser.add_argument(
        "--compact-mods", action="store_true", help="检查模组列表关闭缩略图的紧凑布局"
    )
    parser.add_argument(
        "--page", choices=("mods", "conflicts", "saves", "diagnostics", "workbench")
    )
    arguments = parser.parse_args()
    if arguments.pending_update and arguments.page != "mods":
        parser.error("待更新展示夹具必须与 --page mods 一起使用。")
    root = Path(__file__).resolve().parents[1]
    evidence_path = root / "docs/evidence/real-environment.json"
    observed = (
        json.loads(evidence_path.read_text(encoding="utf-8")) if evidence_path.is_file() else {}
    )
    protected = tuple(
        Path(observed[key]).resolve()
        for key in ("game_root", "workshop_root", "docs_root")
        if key in observed
    )
    destination = arguments.output.resolve()
    if any(destination == path or destination.is_relative_to(path) for path in protected):
        parser.error("截图与应用数据必须放在真实数据根以外。")
    destination.mkdir(parents=True, exist_ok=False)
    _install_protection(protected)
    os.environ["APPDATA"] = str(destination / "appdata")
    paths = AppPaths.discover(app_dir=destination, create=True)
    game_path = protected[0] if len(protected) == 3 else destination / "fake_game"
    workshop_path = protected[1] if len(protected) == 3 else destination / "fake_workshop"
    docs_path = protected[2] if len(protected) == 3 else destination / "fake_docs"
    config = replace(
        AppConfig.default(),
        paths=ConfigPaths(
            game_path=game_path,
            workshop_path=workshop_path,
            docs_path=docs_path,
            active_profile_id="1000000001",
        ),
        ui=replace(
            AppConfig.default().ui,
            developer_mode=True,
            onboarding_seen=True,
            show_thumbnails=not arguments.compact_mods,
        ),
    )
    ConfigService(paths.config_file).save(config)
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(["GOH Mod Workbench render review"])
    app.setQuitOnLastWindowClosed(False)
    # Windows 的 offscreen 字库不继承原生字体数据库，必须显式加载已安装系统字体。
    # 不加载时 QtAwesome 字体会被误用为正文 fallback，所得截图不可用于产品验收。
    registered_fonts: list[str] = []
    fonts_root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for name in ("msyh.ttc", "msyhbd.ttc", "msyhl.ttc", "segoeui.ttf", "consola.ttf"):
        font_path = fonts_root / name
        if font_path.is_file():
            identifier = QFontDatabase.addApplicationFont(str(font_path))
            if identifier >= 0:
                registered_fonts.extend(QFontDatabase.applicationFontFamilies(identifier))
    app.setFont(QFont("Microsoft YaHei UI", 10))
    facade = WorkbenchFacade(paths)
    context = UiContext(facade, Translator(language="zh_CN"))
    window = MainWindow(context, unsaved_choice=lambda: "discard")
    window.resize(arguments.width, arguments.height)
    if arguments.native:
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        window.setWindowFlag(Qt.WindowType.WindowTransparentForInput)
        window.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus)
        window.setWindowTitle(window.windowTitle() + " [渲染验收]")
    window.show()
    if arguments.native:
        window.lower()
    errors: list[str] = []
    context.error.connect(errors.append)
    initial_sources = _sources(root)
    items = (
        ("diff", "settings", "import", "share", "missing", "shortcut")
        if arguments.dialogs
        else ("mods", "conflicts", "saves", "diagnostics", "workbench")
    )
    if arguments.details:
        items = (
            (
                "diff-winner-vanilla",
                "diff-loser-vanilla",
                "settings-appearance",
                "settings-launch",
                "settings-migration",
                "share-import",
            )
            if arguments.dialogs
            else (
                "conflicts-matrix",
                "saves-snapshots",
                "diagnostics-noise",
                "workbench-audit",
                "workbench-vanilla",
            )
        )
    if arguments.page:
        items = (arguments.page,)
    variants = [
        (language, theme, page)
        for language in ((arguments.language,) if arguments.language else ("zh_CN", "en_US"))
        for theme in ((arguments.theme,) if arguments.theme else ("tactical_dark", "clean_light"))
        for page in items
    ]
    captures: list[dict] = []
    heartbeat_delays: list[float] = []
    stalls: list[dict] = []
    synchronous_operations: list[dict] = []
    current: tuple[str, str, str] | None = None
    variant_started = time.monotonic()
    last_beat = time.monotonic()
    started = time.monotonic()
    changing = False
    target: QWidget = window
    active_dialog: QDialog | None = None
    prepared = not (arguments.dialogs or arguments.details or arguments.page == "mods")
    prepare_started = False
    source = destination / "import_fixture"
    source.mkdir()
    (source / "mod.info").write_text('{mod {name "Render fixture"}}', encoding="utf-8")

    def preparation_done(_result: object) -> None:
        nonlocal prepared
        prepared = True

    def prepare_dialog_data(job) -> object:
        job.raise_if_cancelled()
        facade.create_preset("验收预设", overwrite=True)
        facade.create_snapshot(notes="仅供只读渲染验收，不恢复或改写真实配置")
        return facade.analyze_conflicts()

    def make_dialog(name: str) -> QDialog:
        base, _, detail = name.partition("-")
        if base == "diff":
            conflicts = facade.state.conflicts.conflicts
            if not conflicts:
                raise ValueError("真实激活配置没有冲突，不能伪造已验证的 Diff。")
            dialog = DiffDialog(context, conflicts[0], window)
            dialog.compares.setCurrentIndex(
                {"winner-vanilla": 1, "loser-vanilla": 2}.get(detail, 0)
            )
            return dialog
        if base == "settings":
            dialog = SettingsDialog(context, window)
            # 其他变体尚未持久化，使用真实控件的即时预览选择保持截图与选项一致。
            dialog.language_combo.setCurrentIndex(
                dialog.language_combo.findData(context.translator.language)
            )
            dialog.theme_combo.setCurrentIndex(
                dialog.theme_combo.findData(context.theme_preference)
            )
            dialog.tabs.setCurrentIndex(
                {"appearance": 1, "launch": 2, "migration": 3}.get(detail, 0)
            )
            return dialog
        if name == "import":
            return ImportDialog(context, source, window)
        if base == "share":
            dialog = ShareCodeDialog(context, "验收预设", window)
            dialog.tabs.setCurrentIndex(1 if detail == "import" else 0)
            return dialog
        if name == "missing":
            return MissingModsDialog(
                context,
                (
                    ShareCodeEntry("123456789", "Workshop example", ModSource.WORKSHOP),
                    ShareCodeEntry("missing_local", "Local example", ModSource.LOCAL),
                ),
                window,
            )
        if name == "shortcut":
            return ShortcutDialog(context, "验收预设", window)
        raise ValueError(f"未知弹窗：{name}")

    def save_manifest() -> None:
        after = _sources(root)
        report = {
            "recorded_at": datetime.now().astimezone().isoformat(),
            "platform": app.platformName(),
            "requested_size": [arguments.width, arguments.height],
            "scale_factor": os.environ.get("QT_SCALE_FACTOR", "1"),
            "compact_mods": arguments.compact_mods,
            "synthetic_ui_overlay": (
                "仅列表模型中的 WorkshopMeta 清单不匹配；真实 ACF 与业务状态不变。"
                if arguments.pending_update
                else None
            ),
            "captures": captures,
            "errors": errors,
            "maximum_gui_heartbeat_gap_ms": max(heartbeat_delays, default=0.0),
            "heartbeat_stalls_over_100ms": stalls,
            "synchronous_operations_over_50ms": synchronous_operations,
            "registered_font_families": sorted(set(registered_fonts)),
            "source_hashes": initial_sources,
            "changed_during_render": [
                key
                for key in sorted(set(initial_sources) | set(after))
                if initial_sources.get(key) != after.get(key)
            ],
        }
        (destination / "manifest.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            json.dumps(
                {
                    key: report[key]
                    for key in (
                        "platform",
                        "scale_factor",
                        "errors",
                        "maximum_gui_heartbeat_gap_ms",
                        "changed_during_render",
                    )
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    def finish() -> None:
        timer.stop()
        context.stop_process_polling()
        save_manifest()
        if active_dialog is not None:
            active_dialog.close()
        window.close()
        context.shutdown()
        context.tasks.wait_for_done(3000)
        app.quit()

    def capture() -> None:
        nonlocal current, last_beat, changing
        assert current is not None
        language, theme, page = current
        changing = True
        filename = f"{language}-{theme}-{page}.png"
        if arguments.pending_update:
            # 只向列表的公开模型传入合成快照，不修改门面或持久化真实工坊元数据。
            state = context.state
            records = tuple(
                replace(
                    record,
                    workshop_meta=replace(
                        record.workshop_meta or WorkshopMeta(record.ref.mod_id),
                        manifest="review-installed",
                        latest_manifest="review-latest",
                    ),
                )
                if record.ref.source is ModSource.WORKSHOP
                else record
                for record in state.catalogue.records
            )
            by_ref = {record.ref: record for record in records}
            overlay = replace(
                state,
                catalogue=replace(state.catalogue, records=records),
                active=replace(
                    state.active,
                    draft_entries=tuple(
                        replace(entry, record=by_ref.get(entry.ref, entry.record))
                        for entry in state.active.draft_entries
                    ),
                ),
            )
            selected = window.stack.currentWidget()
            selected.catalogue_view.model_impl.set_state(overlay)
            selected.catalogue_view.model_impl.set_records(records)
            selected.active_view.model_impl.set_state(overlay)
        image = target.grab()
        if not image.save(str(destination / filename)):
            errors.append(f"无法保存截图：{filename}")
        controls = []
        raw_keys = []
        for widget in target.findChildren(QAbstractButton):
            if not widget.isVisibleTo(target) or not widget.text():
                continue
            if (
                isinstance(widget, QToolButton)
                and widget.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
            ):
                continue
            hint = widget.minimumSizeHint()
            if widget.width() + 3 < hint.width() or widget.height() + 3 < hint.height():
                controls.append(
                    {
                        "name": widget.objectName(),
                        "text": widget.text(),
                        "actual": [widget.width(), widget.height()],
                        "minimum_hint": [hint.width(), hint.height()],
                    }
                )
        for widget in target.findChildren(QLabel):
            if widget.isVisibleTo(target) and re.search(r"\bui\.[a-d]\.", widget.text()):
                raw_keys.append(widget.text())
        bounds = []
        scroll_clipping = []
        for widget in target.findChildren(QAbstractButton):
            if not widget.isVisibleTo(target):
                continue
            relative = QRect(widget.mapTo(target, QPoint()), widget.size())
            if not target.rect().contains(relative):
                ancestor = widget.parentWidget()
                scroll_parent = None
                while ancestor is not None and ancestor is not target:
                    if isinstance(ancestor, QAbstractItemView):
                        scroll_parent = ancestor
                        break
                    ancestor = ancestor.parentWidget()
                detail = {"name": widget.objectName(), "text": widget.text()}
                if scroll_parent is not None:
                    detail["scrollable_view"] = scroll_parent.objectName()
                    scroll_clipping.append(detail)
                else:
                    bounds.append(detail)
        table_metrics = []
        for view in target.findChildren(QAbstractItemView):
            if not view.isVisibleTo(target):
                continue
            # Qt 内置列表的私有 model 覆写不能从 Python 调用，采用公开树表接口。
            if isinstance(view, QTreeWidget):
                count = view.topLevelItemCount()
                columns = view.columnCount()
                heights = [
                    view.visualItemRect(view.topLevelItem(row)).height()
                    for row in range(min(5, count))
                ]
                headers = [view.headerItem().text(column) for column in range(columns)]
            elif isinstance(view, QTableWidget):
                count = view.rowCount()
                columns = view.columnCount()
                heights = [view.rowHeight(row) for row in range(min(5, count))]
                headers = [
                    item.text() if (item := view.horizontalHeaderItem(column)) else ""
                    for column in range(columns)
                ]
            else:
                continue
            table_metrics.append(
                {
                    "name": view.objectName(),
                    "rows": count,
                    "columns": columns,
                    "first_row_heights": heights,
                    "column_headers": headers,
                }
            )
        captures.append(
            {
                "file": filename,
                "language": language,
                "theme": theme,
                "page": page,
                "client_size": [target.width(), target.height()],
                "image_size": [image.width(), image.height()],
                "device_pixel_ratio": image.devicePixelRatio(),
                "control_hint_deficits": controls,
                "controls_outside_window": bounds,
                "expected_scroll_clipping": scroll_clipping,
                "visible_raw_translation_keys": raw_keys,
                "visible_table_metrics": table_metrics,
                "elapsed_seconds": time.monotonic() - started,
            }
        )
        print(f"截图 {len(captures)}/{len(variants)}：{filename}", flush=True)
        current = None
        changing = False
        last_beat = time.monotonic()

    def tick() -> None:
        nonlocal current, variant_started, last_beat, active_dialog, target, prepare_started
        now = time.monotonic()
        if not changing:
            gap = (now - last_beat) * 1000
            heartbeat_delays.append(gap)
            if gap > 100:
                stalls.append({"gap_ms": gap, "variant": current})
        last_beat = now
        if not prepared:
            if not prepare_started and facade.state.catalogue.status == "ready":
                prepare_started = True
                context.run_job(
                    "review.prepare-dialogs",
                    prepare_dialog_data,
                    on_success=preparation_done,
                    mutating=True,
                )
            return
        if current is None:
            if len(captures) == len(variants):
                finish()
                return
            current = variants[len(captures)]
            language, theme, page = current
            if active_dialog is not None:
                active_dialog.close()
                active_dialog.deleteLater()
                active_dialog = None
            for name, action in (
                ("language", lambda: context.set_language(language)),
                ("theme", lambda: context.set_theme(theme)),
                (
                    "navigation",
                    lambda: context.request_navigation(
                        "mods" if arguments.dialogs else page.partition("-")[0]
                    ),
                ),
            ):
                operation_started = time.monotonic()
                action()
                elapsed_ms = (time.monotonic() - operation_started) * 1000
                if elapsed_ms > 50:
                    synchronous_operations.append(
                        {"operation": name, "duration_ms": elapsed_ms, "variant": current}
                    )
            window.resize(arguments.width, arguments.height)
            if arguments.dialogs:
                active_dialog = make_dialog(page)
                if arguments.native:
                    active_dialog.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
                    active_dialog.setWindowFlag(Qt.WindowType.WindowTransparentForInput)
                    active_dialog.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus)
                active_dialog.show()
                if arguments.native:
                    active_dialog.lower()
                target = active_dialog
            else:
                target = window
                base, _, detail = page.partition("-")
                selected = window.stack.currentWidget()
                if detail in {"matrix", "snapshots", "audit"}:
                    selected.tabs.setCurrentIndex(1)
                elif detail == "vanilla":
                    selected.tabs.setCurrentIndex(2)
                    selected.vanilla_search.setText("health.inc")
                    selected.vanilla_search_button.click()
                if detail == "audit":
                    selected.audit_button.click()
                elif detail == "matrix" and facade.state.conflicts.conflicts:
                    ref = facade.state.conflicts.conflicts[0].winner
                    for index in range(selected.mod_combo.count()):
                        if selected.mod_combo.itemData(index) == ref:
                            selected.mod_combo.setCurrentIndex(index)
                            break
                if base == "diagnostics":
                    selected.groups["noise"].setChecked(detail == "noise")
            variant_started = time.monotonic()
            return
        if time.monotonic() - variant_started > 20:
            errors.append(f"页面后台任务超时：{current}")
            capture()
            return
        if not arguments.dialogs and current[2] == "saves-snapshots":
            selected = window.stack.currentWidget()
            if selected.snapshot_table.rowCount() and selected.snapshot_table.currentRow() < 0:
                selected.snapshot_table.selectRow(0)
                return
        if context.tasks.wait_for_done(0) and time.monotonic() - variant_started > 0.25:
            capture()

    timer = QTimer()
    timer.setInterval(15)

    def guarded_tick() -> None:
        """Qt 信号异常也必须使验收失败，避免只打印 traceback 后继续假通过。"""
        try:
            tick()
        except Exception as error:
            errors.append(f"验收脚本回调失败：{type(error).__name__}: {error}")
            timer.stop()
            finish()

    timer.timeout.connect(guarded_tick)
    timer.start()
    QTimer.singleShot(120_000, finish)
    app.exec()
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
