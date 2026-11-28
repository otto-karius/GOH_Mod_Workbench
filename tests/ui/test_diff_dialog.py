"""三方只读 DiffDialog 的 pytest-qt 行为测试。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ConflictSeverity,
    DiffHunk,
    ModRecord,
    ModRef,
    ModSource,
    ProcessStatus,
    ProfileInfo,
    VersionCompat,
    VfsConflict,
    VfsDiff,
    VfsDiffSide,
)
from goh_mm.ui.dialogs.diff_dialog import DiffDialog
from goh_mm.ui.theme import CLEAN_LIGHT_TOKENS, TACTICAL_DARK_TOKENS


class _Translator:
    """提供测试所需的双语文本。"""

    def __init__(self) -> None:
        self.language = "zh_CN"
        self.zh = {
            "ui.c.diff.title": "三方只读差异",
            "ui.c.diff.path_value": "逻辑路径：{path}",
            "ui.c.diff.loser_label": "被覆盖方",
            "ui.c.diff.ignore_whitespace": "忽略空白",
            "ui.c.diff.winner_loser": "生效方 vs 被覆盖方",
            "ui.c.diff.winner_vanilla": "生效方 vs 原版基线",
            "ui.c.diff.loser_vanilla": "被覆盖方 vs 原版基线",
            "ui.c.diff.winner": "生效方",
            "ui.c.diff.loser": "被覆盖方",
            "ui.c.diff.vanilla": "原版基线",
            "ui.c.diff.missing_side": "此侧文件不存在",
            "ui.c.diff.side_error": "此侧读取失败：{error}",
            "ui.c.diff.loading": "正在读取",
            "ui.c.diff.load_unavailable": "无法读取",
            "ui.c.diff.stale": "已过期",
            "ui.c.diff.binary_notice": "二进制文件",
            "ui.c.diff.coarse_notice": (
                "大文件或高重复区域已按整块差异展示；完整原文仍可查看。"
                "整块底色只表示该范围存在差异，不代表其中每一行都被修改。"
            ),
            "ui.c.diff.role": "角色",
            "ui.c.diff.source": "来源",
            "ui.c.diff.presence": "状态",
            "ui.c.diff.size": "大小",
            "ui.c.diff.container": "容器",
            "ui.c.diff.member": "成员",
            "ui.c.diff.present": "存在",
            "ui.c.diff.absent": "不存在",
            "ui.c.diff.unavailable": "不可用",
            "ui.c.diff.copy_path": "复制路径",
            "ui.c.diff.open_directory": "打开目录",
            "ui.c.diff.reload": "重新读取",
            "ui.c.diff.path_copied": "已复制",
            "ui.c.diff.container_unavailable": "目录不可用",
            "ui.c.common.close": "关闭",
            "ui.c.unit.bytes": "{value} B",
            "ui.c.unit.kib": "{value:.1f} KiB",
            "ui.c.unit.mib": "{value:.1f} MiB",
        }
        self.en = {
            "ui.c.diff.title": "Read-only Three-way Diff",
            "ui.c.diff.path_value": "Logical path: {path}",
            "ui.c.diff.loser_label": "Overridden Mod",
            "ui.c.diff.ignore_whitespace": "Ignore whitespace",
            "ui.c.diff.winner_loser": "Winner vs overridden",
            "ui.c.diff.winner_vanilla": "Winner vs vanilla",
            "ui.c.diff.loser_vanilla": "Overridden vs vanilla",
            "ui.c.diff.winner": "Winner",
            "ui.c.diff.loser": "Overridden",
            "ui.c.diff.vanilla": "Vanilla baseline",
            "ui.c.diff.missing_side": "Missing on this side",
            "ui.c.diff.side_error": "This side could not be read: {error}",
            "ui.c.diff.loading": "Loading",
            "ui.c.diff.load_unavailable": "Unavailable",
            "ui.c.diff.stale": "Stale",
            "ui.c.diff.binary_notice": "Binary file",
            "ui.c.diff.coarse_notice": (
                "A large or highly repetitive region is shown as one coarse difference block. "
                "The complete source remains available; the block highlight does not mean every "
                "line in it changed."
            ),
            "ui.c.diff.role": "Role",
            "ui.c.diff.source": "Source",
            "ui.c.diff.presence": "Presence",
            "ui.c.diff.size": "Size",
            "ui.c.diff.container": "Container",
            "ui.c.diff.member": "Member",
            "ui.c.diff.present": "Present",
            "ui.c.diff.absent": "Absent",
            "ui.c.diff.unavailable": "Unavailable",
            "ui.c.diff.copy_path": "Copy path",
            "ui.c.diff.open_directory": "Open folder",
            "ui.c.diff.reload": "Reload",
            "ui.c.diff.path_copied": "Copied",
            "ui.c.diff.container_unavailable": "Folder unavailable",
            "ui.c.common.close": "Close",
            "ui.c.unit.bytes": "{value} B",
            "ui.c.unit.kib": "{value:.1f} KiB",
            "ui.c.unit.mib": "{value:.1f} MiB",
        }

    def text(self, key: str, **values: Any) -> str:
        dictionary = self.zh if self.language == "zh_CN" else self.en
        return dictionary.get(key, key).format(**values)

    def has_key(self, key: str) -> bool:
        return key in (self.zh if self.language == "zh_CN" else self.en)


class _Context(QObject):
    """同步任务与公开信号的 UiContext 替身。"""

    state_changed = Signal(object)
    busy_changed = Signal(bool)
    notice = Signal(str)
    error = Signal(str)
    navigate = Signal(str, object)
    language_changed = Signal()
    theme_changed = Signal()
    job_progress = Signal(str, int, int)
    job_finished = Signal(str, str)

    def __init__(self, facade: _Facade) -> None:
        super().__init__()
        self.facade = facade
        self.translator = _Translator()
        self.tokens = TACTICAL_DARK_TOKENS
        self.task_calls: list[tuple[str, bool]] = []
        self.notices: list[str] = []
        self.errors: list[str] = []
        self.notice.connect(self.notices.append)
        self.error.connect(self.errors.append)

    @property
    def state(self) -> WorkbenchState:
        return self.facade.state

    def tr(self, key: str, **values: Any) -> str:
        return self.translator.text(key, **values)

    def open_directory(self, path: Path) -> Any:
        from goh_mm.ui.desktop_opener import DesktopOpener

        result = DesktopOpener().open_local_directory(path)
        if not result.ok and result.error:
            self.error.emit(result.error)
        return result

    def run_job(
        self,
        key: str,
        work: Any,
        *,
        on_success: Any = None,
        on_error: Any = None,
        on_finished: Any = None,
        mutating: bool = False,
    ) -> bool:
        self.task_calls.append((key, mutating))
        job = SimpleNamespace(
            cancelled=lambda: False,
            raise_if_cancelled=lambda: None,
            progress=lambda current, total: self.job_progress.emit(key, current, total),
        )
        try:
            result = work(job)
        except Exception as exc:
            if on_error is not None:
                on_error(str(exc))
            if on_finished is not None:
                on_finished("error")
            self.job_finished.emit(key, "error")
            return True
        if on_success is not None:
            on_success(result)
        if on_finished is not None:
            on_finished("success")
        self.job_finished.emit(key, "success")
        return True

    def cancel_job(self, key: str) -> bool:
        del key
        return False


class _Facade:
    """只提供 read_diff 的 Facade 替身。"""

    def __init__(self, state: WorkbenchState, diff: VfsDiff) -> None:
        self.state = state
        self.diff = diff
        self.calls: list[tuple[str, Any, Any]] = []

    def read_diff(self, path: str, *, loser: ModRef | None, ignore_whitespace: bool) -> VfsDiff:
        self.calls.append((path, loser, ignore_whitespace))
        if ignore_whitespace:
            return replace(self.diff, ignore_whitespace=True)
        return replace(self.diff, loser=self.diff.loser, ignore_whitespace=False)


def _record(mod_id: str) -> ModRecord:
    ref = ModRef(ModSource.LOCAL, mod_id)
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixture") / mod_id,
        display_name=mod_id,
        raw_name=mod_id,
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
    )


def _state(tmp_path: Path, records: tuple[ModRecord, ...]) -> WorkbenchState:
    profile = ProfileInfo(
        "offline",
        tmp_path / "profiles/offline/options.set",
        "Offline",
        False,
        1.0,
        "1.069.0",
    )
    entries = tuple(
        ActiveEntry(
            record.ref.options_token(0),
            record.ref,
            record,
            0,
            False,
        )
        for record in records
    )
    active = ActiveState(
        "ready",
        "offline",
        profile.options_path,
        tuple(entry.token for entry in entries),
        entries,
        (),
        (),
        None,
        False,
        1,
        5,
    )
    return WorkbenchState(
        revision=5,
        config=AppConfig.default(),
        catalogue=CatalogueState(
            "ready",
            records,
            (),
            (profile,),
            tmp_path / "game",
            tmp_path / "workshop",
            tmp_path / "docs",
            "1.069.0",
            1,
            5,
        ),
        active=active,
        index=IndexState.empty(),
        conflicts=ConflictState.empty(),
        presets=(),
        issues=(),
        process_status=ProcessStatus(False),
        refreshed_at=1,
    )


def _conflict(winner: ModRef, losers: tuple[ModRef, ...]) -> VfsConflict:
    return VfsConflict(
        vfs_path="set/test.set",
        severity=ConflictSeverity.HIGH,
        category="conquest_core",
        reason="fixture",
        winner=winner,
        losers=losers,
        overrides_vanilla=True,
        vanilla_source="resource/vanilla.pak",
    )


def _diff(binary: bool = False) -> VfsDiff:
    winner_text = None if binary else "header\nnew\n"
    loser_text = None if binary else "header\nold\n"
    vanilla_text = None if binary else "header\nbase\n"
    return VfsDiff(
        vfs_path="set/test.set",
        ignore_whitespace=False,
        winner=VfsDiffSide(
            "local::second",
            ModRef(ModSource.LOCAL, "second"),
            "set/test.set",
            True,
            binary,
            6,
            "resource/base.pak",
            "set/test.set",
            winner_text,
        ),
        loser=VfsDiffSide(
            "local::first",
            ModRef(ModSource.LOCAL, "first"),
            "set/test.set",
            True,
            binary,
            3,
            "resource/base.pak",
            "set/test.set",
            loser_text,
        ),
        vanilla=VfsDiffSide(
            "vanilla",
            None,
            "set/test.set",
            True,
            binary,
            4,
            "resource/vanilla.pak",
            "set/test.set",
            vanilla_text,
        ),
        winner_vs_loser=(DiffHunk("replace", 1, 2, 1, 2, ("old\n",), ("new\n",)),),
        winner_vs_vanilla=(DiffHunk("replace", 1, 2, 1, 2, ("base\n",), ("new\n",)),),
        loser_vs_vanilla=(DiffHunk("replace", 1, 2, 1, 2, ("base\n",), ("old\n",)),),
    )


def test_text_diff_three_views_highlight_whitespace_copy_and_open(
    qtbot: Any,
    tmp_path: Path,
    captured_external_urls: list[str],
) -> None:
    """文本 Diff 提供三视角、行号高亮、忽略空白和容器目录动作。"""
    first = replace(_record("first"), folder_path=tmp_path / "fixture/first")
    second = replace(_record("second"), folder_path=tmp_path / "fixture/second")
    third = replace(_record("third"), folder_path=tmp_path / "fixture/third")
    (tmp_path / "fixture/second/resource").mkdir(parents=True)
    state = _state(tmp_path, (first, second, third))
    facade = _Facade(state, _diff())
    context = _Context(facade)
    dialog = DiffDialog(
        context,
        _conflict(second.ref, (first.ref, third.ref)),
    )
    qtbot.addWidget(dialog)
    dialog.show()

    assert dialog._diff is not None
    assert dialog.compares.count() == 3
    assert [dialog.compares.tabText(index) for index in range(3)] == [
        "生效方 vs 被覆盖方",
        "生效方 vs 原版基线",
        "被覆盖方 vs 原版基线",
    ]
    assert dialog.winner_loser_view.left.blockCount() == 3
    assert dialog.coarse_notice.isHidden()
    assert dialog.winner_loser_view.left.extraSelections()
    assert dialog.winner_loser_view.right.extraSelections()
    assert dialog.winner_loser_view.left.isReadOnly()
    assert dialog.winner_loser_view.left.line_number_area_width() > 0
    assert "Cascadia Mono" in dialog.winner_loser_view.left.styleSheet()
    assert not dialog.loser_label.isHidden()
    assert not dialog.loser_combo.isHidden()
    assert (
        dialog.winner_loser_view.left.extraSelections()[0].format.background().color().name()
        == QColor(TACTICAL_DARK_TOKENS.status_critical).name()
    )

    dialog.ignore_whitespace.setChecked(True)
    assert facade.calls[-1][2] is True
    dialog.loser_combo.setCurrentIndex(1)
    assert facade.calls[-1][1] == third.ref

    dialog.copy_path_button.click()
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == "set/test.set"
    dialog.open_directory_button.click()
    assert captured_external_urls
    assert Path(captured_external_urls[-1]).parts[-3:] == ("fixture", "second", "resource")

    dialog.compares.setCurrentIndex(2)
    context.tokens = CLEAN_LIGHT_TOKENS
    context.theme_changed.emit()
    assert dialog.compares.currentIndex() == 2
    read_calls = len(facade.calls)
    context.translator.language = "en_US"
    context.language_changed.emit()
    assert dialog.windowTitle() == "Read-only Three-way Diff"
    assert dialog.compares.tabText(2) == "Overridden vs vanilla"
    assert dialog.compares.currentIndex() == 2
    assert len(facade.calls) == read_calls
    dialog.close()


def test_coarse_diff_shows_non_panic_notice_and_retranslates(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """粗粒度整块差异保留完整原文，并明确提示高亮不等于逐行修改。"""
    first = _record("first")
    second = _record("second")
    state = _state(tmp_path, (first, second))
    normal = _diff()
    coarse = DiffHunk(
        "replace",
        1,
        2,
        1,
        2,
        ("old\n",),
        ("new\n",),
        coarse=True,
    )
    facade = _Facade(
        state,
        replace(normal, winner_vs_loser=(coarse,)),
    )
    context = _Context(facade)
    dialog = DiffDialog(context, _conflict(second.ref, (first.ref,)))
    qtbot.addWidget(dialog)
    dialog.show()

    assert not dialog.coarse_notice.isHidden()
    assert "整块差异" in dialog.coarse_notice.text()
    assert "不代表其中每一行都被修改" in dialog.coarse_notice.text()
    assert dialog.winner_loser_view.left.toPlainText() == normal.winner.text
    assert dialog.winner_loser_view.right.toPlainText() == normal.loser.text
    assert dialog.winner_loser_view.left.extraSelections()

    context.translator.language = "en_US"
    context.language_changed.emit()
    assert not dialog.coarse_notice.isHidden()
    assert "coarse difference block" in dialog.coarse_notice.text()
    assert "does not mean every line" in dialog.coarse_notice.text()
    assert dialog.winner_loser_view.left.toPlainText() == normal.winner.text
    dialog.close()


def test_binary_diff_shows_sizes_and_containers_without_text_diff(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """二进制冲突只展示元数据，不创建可渲染文本结果。"""
    first = _record("first")
    second = _record("second")
    state = _state(tmp_path, (first, second))
    facade = _Facade(state, _diff(binary=True))
    context = _Context(facade)
    dialog = DiffDialog(context, _conflict(second.ref, (first.ref,)))
    qtbot.addWidget(dialog)
    dialog.show()

    assert dialog._diff is not None
    assert dialog.stack.currentWidget() is dialog.binary_panel
    assert dialog.binary_tree.topLevelItemCount() == 3
    assert dialog.binary_tree.topLevelItem(0).text(3) == "6 B"
    assert dialog.binary_tree.topLevelItem(1).text(3) == "3 B"
    assert dialog.binary_tree.topLevelItem(2).text(3) == "4 B"
    assert dialog.winner_loser_view.left.toPlainText() == ""
    assert dialog.winner_vanilla_view.left.toPlainText() == ""
    assert dialog.loser_vanilla_view.left.toPlainText() == ""
    assert not dialog.winner_loser_view.left.extraSelections()
    assert not dialog.winner_loser_view.right.extraSelections()
    assert not dialog.ignore_whitespace.isEnabled()
    assert dialog.loser_label.isHidden()
    assert dialog.loser_combo.isHidden()
    dialog.close()


def test_diff_state_change_clears_previous_result_and_reports_stale(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """草稿 revision 改变后旧 Diff 必须清理，不能继续显示为当前结果。"""
    first = _record("first")
    second = _record("second")
    state = _state(tmp_path, (first, second))
    facade = _Facade(state, _diff())
    context = _Context(facade)
    dialog = DiffDialog(context, _conflict(second.ref, (first.ref,)))
    qtbot.addWidget(dialog)
    dialog.show()
    assert dialog._diff is not None

    facade.state = replace(state, revision=6)
    context.state_changed.emit(facade.state)
    assert dialog._diff is None
    assert dialog.stack.currentWidget() is dialog.compares
    assert dialog.winner_loser_view.left.toPlainText() == ""
    assert dialog.status_label.text() == "已过期"
    dialog.close()


def test_text_diff_distinguishes_empty_file_from_read_error(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """空文本文件保持为空，读取错误不能被误写成文件不存在。"""
    first = _record("first")
    second = _record("second")
    state = _state(tmp_path, (first, second))
    diff = _diff()
    diff = replace(
        diff,
        winner=replace(diff.winner, text=""),
        loser=replace(diff.loser, text=None, error="decode failed"),
    )
    facade = _Facade(state, diff)
    context = _Context(facade)
    dialog = DiffDialog(context, _conflict(second.ref, (first.ref,)))
    qtbot.addWidget(dialog)
    dialog.show()

    assert dialog.winner_loser_view.left.toPlainText() == ""
    assert "此侧读取失败：decode failed" in dialog.winner_loser_view.right.toPlainText()
    dialog.close()
