"""共享 Badge、Toast、搜索、虚拟列表和详情抽屉测试。"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from PySide6.QtCore import QModelIndex, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QSplitter, QStyleOptionViewItem, QWidget

from goh_mm.application.state import (
    ActiveEntry,
    ActiveState,
    CatalogueState,
    ConflictState,
    ConflictSummary,
    IndexState,
    WorkbenchState,
)
from goh_mm.core.models import (
    AppConfig,
    ConflictSeverity,
    ModRecord,
    ModRef,
    ModSource,
    ProcessStatus,
    UiSettings,
    VersionCompat,
    VfsConflict,
    WorkshopMeta,
)
from goh_mm.i18n.translator import Translator
from goh_mm.ui.context import UiContext
from goh_mm.ui.widgets.badge import Badge
from goh_mm.ui.widgets.mod_detail_drawer import ModDetailDrawer
from goh_mm.ui.widgets.mod_list_view import (
    ModListDelegate,
    ModListModel,
    ModListRole,
    ModListView,
)
from goh_mm.ui.widgets.search_bar import SearchBar
from goh_mm.ui.widgets.toast import Toast


class _FakeFacade:
    def __init__(self, cache_dir: Path, state: WorkbenchState) -> None:
        self.app_paths = SimpleNamespace(thumbs_cache_dir=cache_dir)
        self._state = state

    @property
    def state(self) -> WorkbenchState:
        return self._state

    def poll_process_status(self) -> ProcessStatus:
        status = ProcessStatus(running=False)
        self._state = replace(self._state, process_status=status)
        return status

    def update_settings(
        self,
        *,
        ui: UiSettings | None = None,
        expected_revision: int | None = None,
    ) -> WorkbenchState:
        assert expected_revision in {None, self._state.revision}
        if ui is not None:
            self._state = replace(
                self._state,
                revision=self._state.revision + 1,
                config=replace(self._state.config, ui=ui),
            )
        return self._state


def _load_fragment(translator: Translator) -> None:
    for fragment in ("phase3-i18n-a.json", "phase3-i18n-c.json"):
        path = Path(__file__).resolve().parents[2] / "docs" / fragment
        raw = json.loads(path.read_text(encoding="utf-8"))
        translator.register_dictionary("zh_CN", raw["zh_CN"])
        translator.register_dictionary("en_US", raw["en_US"])


def _record(
    number: int,
    *,
    folder: Path,
    preview: Path | None = None,
    desc: str = "",
    patch_ids: tuple[int, ...] = (),
) -> ModRecord:
    source = ModSource.WORKSHOP if number % 2 else ModSource.LOCAL
    mod_id = str(3_840_000_000 + number) if source is ModSource.WORKSHOP else f"local_{number}"
    return ModRecord(
        ref=ModRef(source, mod_id),
        folder_path=folder / mod_id,
        display_name=f"Mod {number:03d}",
        raw_name=f"<c(FF0000)>Mod {number:03d}</c>",
        raw_desc=desc or f"Description {number}",
        tags=("Conquest", "UI"),
        requires=(),
        min_game_version="1.000",
        max_game_version="1.100",
        version_compat=VersionCompat.COMPATIBLE,
        preview_image=preview,
        patch_ids=patch_ids,
        folder_name_valid=number != 3,
        folder_name_issue="bad folder" if number == 3 else None,
    )


def _work_state(
    records: tuple[ModRecord, ...],
    *,
    active_records: tuple[ModRecord, ...] = (),
    conflicts: tuple[VfsConflict, ...] = (),
) -> WorkbenchState:
    active_entries = tuple(
        ActiveEntry(
            token=record.ref.options_token(record.patch_ids[-1] if record.patch_ids else 0),
            ref=record.ref,
            record=record,
            patch_id=record.patch_ids[-1] if record.patch_ids else 0,
            missing=False,
        )
        for record in active_records
    )
    conflict_state = (
        ConflictState(
            status="ready",
            profile_id="offline",
            revision=1,
            conflicts=conflicts,
            summary=ConflictSummary.from_conflicts(conflicts),
            severity_filter=None,
            analyzed_at=1,
            stale=False,
        )
        if conflicts
        else ConflictState.empty()
    )
    return WorkbenchState(
        revision=1,
        config=AppConfig.default(),
        catalogue=CatalogueState(
            status="ready",
            records=records,
            diagnostics=(),
            profiles=(),
            game_root=None,
            workshop_root=None,
            docs_root=None,
            game_version="1.069.0",
            scanned_at=1,
            revision=1,
        ),
        active=ActiveState(
            status="ready",
            profile_id="offline",
            options_path=None,
            saved_tokens=(),
            draft_entries=active_entries,
            duplicate_saved_tokens=(),
            duplicate_draft_tokens=(),
            dependencies=None,
            dirty=bool(active_entries),
            loaded_at=1,
            revision=1,
        ),
        index=IndexState.empty(),
        conflicts=conflict_state,
        presets=(),
        issues=(),
        process_status=None,
        refreshed_at=1,
    )


@st.composite
def _valid_single_moves(draw: Any) -> tuple[int, int, int]:
    """生成不会触发 QAbstractItemModel 无效移动的样例。"""
    row_count = draw(st.integers(min_value=2, max_value=40))
    source_row = draw(st.integers(min_value=0, max_value=row_count - 1))
    destinations = tuple(
        destination
        for destination in range(row_count + 1)
        if not source_row <= destination <= source_row + 1
    )
    destination = draw(st.sampled_from(destinations))
    return row_count, source_row, destination


@pytest.fixture
def widget_context(qtbot: Any, tmp_path: Path) -> Iterator[UiContext]:
    """构造 fake Facade 与 A 组片段注入的 UI Context。"""
    first_folder = tmp_path / "mods" / "first"
    first_folder.mkdir(parents=True)
    preview = tmp_path / "preview.png"
    image = QImage(120, 80, QImage.Format.Format_RGB32)
    image.fill(QColor("#B86020"))
    assert image.save(str(preview))
    record = _record(1, folder=tmp_path / "mods", preview=preview)
    state = _work_state((record,), active_records=(record,))
    translator = Translator(language="zh_CN")
    _load_fragment(translator)
    instance = UiContext(cast(Any, _FakeFacade(tmp_path / "thumbs", state)), translator)
    yield instance
    instance.shutdown()
    instance.tasks.wait_for_done(3000)
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.setStyleSheet("")


def test_badge_severity_and_toast_are_semantic_non_modal_widgets(
    qtbot: Any,
    tmp_path: Path,
) -> None:
    """Badge 映射指定值域，Toast 显示文本且不创建模态对话框。"""
    badge = Badge("STATUS", "critical")
    qtbot.addWidget(badge)
    assert badge.severity == "critical"
    assert badge.text() == "STATUS"
    assert badge.accessibleName() == "STATUS"
    badge.set_severity("duplicate")
    assert badge.property("severity") == "duplicate"
    assert badge.accessibleDescription() == "duplicate"
    with pytest.raises(ValueError, match="未知徽章语义"):
        badge.set_severity("unknown")

    parent = QWidget()
    parent.resize(500, 300)
    qtbot.addWidget(parent)
    parent.show()
    toast = Toast(parent)
    qtbot.addWidget(toast)
    toast.show_message("saved", duration_ms=40)
    assert toast.isVisible()
    assert toast.message_label.text() == "saved"
    qtbot.waitUntil(lambda: not toast.isVisible(), timeout=1000)
    assert not toast.isWindow()


def test_search_bar_parses_prefixes_and_retranslates(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """搜索框保留标准 textChanged，并实时识别结构化前缀。"""
    bar = SearchBar(widget_context)
    qtbot.addWidget(bar)
    prefixes: list[tuple[str, ...]] = []
    bar.prefix_changed.connect(prefixes.append)
    bar.setText("free tag:conquest id:384")
    assert SearchBar.structured_prefixes(bar.text()) == ("tag", "id")
    assert "tag" in bar.toolTip()
    bar.focus_and_select()
    assert bar.hasSelectedText()
    widget_context.set_language("en_US")
    assert "Search mods" in bar.placeholderText()


def test_virtual_model_handles_120_records_without_row_widgets(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """100+ 项由模型/Delegate 呈现，不创建逐行 QWidget。"""
    records = tuple(
        _record(index, folder=Path(widget_context.facade.state.catalogue.game_root or "."))
        for index in range(120)
    )
    view = ModListView(widget_context)
    qtbot.addWidget(view)
    view.resize(420, 320)
    view.show()
    view.set_state(_work_state(records))
    view.set_records(records)

    assert view.model_impl.rowCount() == 120
    assert view.viewport().findChildren(QWidget) == []
    first = view.model_impl.index(0, 0)
    assert first.data(ModListRole.RECORD) == records[0]
    assert first.data(ModListRole.SOURCE) in {"local", "workshop"}


def test_list_rows_expose_exact_id_and_known_or_worker_measured_size(
    qtbot: Any,
    widget_context: UiContext,
    tmp_path: Path,
) -> None:
    """列表 ID 精确可见，工坊大小读元数据，本地大小仅由 worker 统计。"""
    local = _record(2, folder=tmp_path)
    local.folder_path.mkdir()
    (local.folder_path / "first.bin").write_bytes(b"a" * 4096)
    (local.folder_path / "second.bin").write_bytes(b"b" * 1024)
    workshop = replace(
        _record(9, folder=tmp_path),
        workshop_meta=WorkshopMeta(
            workshop_id="3840000009",
            size_bytes=3_200_000,
        ),
    )
    records = (local, workshop)
    state = _work_state(records)
    view = ModListView(widget_context)
    qtbot.addWidget(view)
    view.resize(600, 260)
    view.show()
    view.set_state(state)
    view.set_records(records)

    local_index = view.model_impl.index(0, 0)
    workshop_index = view.model_impl.index(1, 0)
    assert local_index.data(ModListRole.MOD_ID) == "local_2"
    assert workshop_index.data(ModListRole.MOD_ID) == "3840000009"
    assert workshop_index.data(ModListRole.SIZE_BYTES) == 3_200_000
    qtbot.waitUntil(
        lambda: view.model_impl.index(0, 0).data(ModListRole.SIZE_BYTES) == 5120,
        timeout=3000,
    )
    delegate = view.itemDelegate()
    assert isinstance(delegate, ModListDelegate)
    assert delegate._format_size(3_200_000) == "3.1 MiB"
    assert delegate._format_size(None) == "未知"

    unknown = _record(4, folder=tmp_path / "missing")
    model = ModListModel(active=False)
    model.set_records((unknown,))
    unknown_index = model.index(0, 0)
    assert unknown_index.data(ModListRole.MOD_ID) == "local_4"
    assert unknown_index.data(ModListRole.SIZE_BYTES) is None


def test_list_paint_data_and_size_hint_never_stat_or_walk(
    widget_context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """绘制、模型读取和 sizeHint 只使用内存角色，不访问文件系统。"""
    local = _record(6, folder=Path("Z:/never-touch"))
    workshop = replace(
        _record(7, folder=Path("Z:/never-touch")),
        workshop_meta=WorkshopMeta(
            workshop_id="3840000007",
            size_bytes=2_048,
        ),
    )
    model = ModListModel(active=False)
    model.set_records((local, workshop))
    delegate = ModListDelegate(widget_context, active=False)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("绘制路径不得访问文件系统")

    monkeypatch.setattr(Path, "stat", forbidden)
    monkeypatch.setattr("goh_mm.ui.widgets.mod_list_view.os.walk", forbidden)
    canvas = QImage(480, 120, QImage.Format.Format_ARGB32)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    try:
        for row in range(2):
            index = model.index(row, 0)
            assert index.data(ModListRole.MOD_ID)
            delegate.sizeHint(QStyleOptionViewItem(), index)
            option = QStyleOptionViewItem()
            option.rect = QRect(0, row * 52, 480, 52)
            delegate.paint(painter, option, index)
    finally:
        painter.end()


def test_active_model_selection_moves_and_order_signal(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """激活列表提供完整引用、键盘移动和批量模型重排信号。"""
    records = tuple(_record(index, folder=Path(".")) for index in range(4))
    state = _work_state(records, active_records=records)
    view = ModListView(widget_context, active=True)
    qtbot.addWidget(view)
    view.resize(400, 260)
    view.show()
    view.set_state(state)

    assert view.select_ref(records[1].ref)
    assert view.selected_ref() == records[1].ref
    assert view.selected_item() == state.active.draft_entries[1]

    moves: list[tuple[int, int]] = []
    orders: list[tuple[ModRef, ...]] = []
    view.move_requested.connect(lambda first, second: moves.append((first, second)))
    view.order_changed.connect(orders.append)
    view.setFocus()
    QTest.keyClick(view, Qt.Key.Key_Down, Qt.KeyboardModifier.ControlModifier)
    assert moves == [(1, 2)]

    assert view.model_impl.moveRows(QModelIndex(), 0, 2, QModelIndex(), 4)
    assert orders
    assert orders[-1] == (records[2].ref, records[3].ref, records[0].ref, records[1].ref)


def test_visible_rows_request_background_thumbnail(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """可见行由 Context worker 生成 QImage，模型不执行文件 IO。"""
    record = widget_context.state.catalogue.records[0]
    view = ModListView(widget_context)
    qtbot.addWidget(view)
    view.resize(400, 240)
    view.show()
    view.set_state(widget_context.state)
    view.set_records((record,))

    qtbot.waitUntil(
        lambda: isinstance(
            view.model_impl.data(view.model_impl.index(0, 0), ModListRole.THUMBNAIL),
            QImage,
        ),
        timeout=3000,
    )
    image = view.model_impl.data(view.model_impl.index(0, 0), ModListRole.THUMBNAIL)
    assert isinstance(image, QImage)
    assert not image.isNull()


def test_catalogue_and_active_views_can_receive_same_thumbnail(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """两个列表共享服务缓存，但任务 key 独立，不互相淘汰结果。"""
    record = widget_context.state.catalogue.records[0]
    catalogue = ModListView(widget_context)
    active = ModListView(widget_context, active=True)
    for view in (catalogue, active):
        qtbot.addWidget(view)
        view.resize(400, 240)
        view.show()
        view.set_state(widget_context.state)
    catalogue.set_records((record,))

    def thumbnail_ready(view: ModListView) -> bool:
        return isinstance(
            view.model_impl.data(view.model_impl.index(0, 0), ModListRole.THUMBNAIL),
            QImage,
        )

    qtbot.waitUntil(lambda: thumbnail_ready(catalogue) and thumbnail_ready(active), timeout=3000)
    assert thumbnail_ready(catalogue)
    assert thumbnail_ready(active)


def test_detail_drawer_loads_metadata_safely_and_keeps_selection_on_language(
    qtbot: Any,
    widget_context: UiContext,
    tmp_path: Path,
) -> None:
    """详情异步统计、封面、安全富文本和热切换不丢失当前记录。"""
    preview_path = tmp_path / "detail-preview.png"
    image = QImage(80, 120, QImage.Format.Format_RGB32)
    image.fill(QColor("#228855"))
    assert image.save(str(preview_path))
    record = _record(
        7,
        folder=tmp_path,
        preview=preview_path,
        desc="<script>alert(1)</script> <c(00FF00)>Safe</c>",
        patch_ids=(1, 2),
    )
    record.folder_path.mkdir(parents=True)
    (record.folder_path / "data.bin").write_bytes(b"x" * 2048)
    conflict = VfsConflict(
        vfs_path="set/test.inc",
        severity=ConflictSeverity.HIGH,
        category="conquest_core",
        reason="fixture",
        winner=record.ref,
        losers=(),
        overrides_vanilla=False,
    )
    state = _work_state((record,), active_records=(record,), conflicts=(conflict,))
    widget_context.facade._state = state
    opened: list[str] = []
    drawer = ModDetailDrawer(widget_context, opener=lambda target: opened.append(target) is None)
    qtbot.addWidget(drawer)
    drawer.show()
    drawer.set_state(state)
    drawer.set_record(record)

    qtbot.waitUntil(lambda: drawer.size_value.text() != "", timeout=3000)
    qtbot.waitUntil(lambda: not drawer.cover_label.pixmap().isNull(), timeout=3000)
    assert "MiB" in drawer.size_value.text() or "KiB" in drawer.size_value.text()
    assert "<script>" in drawer.description.toPlainText()
    assert "alert(1)" in drawer.description.toPlainText()
    assert drawer.description.maximumHeight() > 48
    assert "查看冲突 (1)" in drawer.conflicts_button.text()

    signals: list[ModRef] = []
    drawer.conflicts_requested.connect(signals.append)
    qtbot.mouseClick(drawer.conflicts_button, Qt.MouseButton.LeftButton)
    assert signals == [record.ref]

    qtbot.mouseClick(drawer.open_folder_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: bool(opened), timeout=3000)
    assert Path(opened[0]) == record.folder_path

    widget_context.set_language("en_US")
    assert drawer.title_label.text() == record.display_name
    assert drawer.open_folder_button.text() == "Open folder"
    assert drawer.source_badge.text() == "Workshop"
    assert drawer.path_value.text() == "Folder name is valid"
    assert "files" in drawer.size_value.text()


def test_detail_drawer_uses_compact_multicolumn_layout(
    qtbot: Any,
    widget_context: UiContext,
    tmp_path: Path,
) -> None:
    """右侧 340px InspectorPanel 支持折叠主区域与多列元数据布局。"""
    record = _record(5, folder=tmp_path, desc=" ")
    record.folder_path.mkdir()
    drawer = ModDetailDrawer(widget_context)
    splitter = QSplitter(Qt.Orientation.Horizontal)
    qtbot.addWidget(splitter)
    splitter.addWidget(QWidget())
    splitter.addWidget(drawer)
    splitter.setStretchFactor(0, 1)
    splitter.setStretchFactor(1, 0)
    splitter.resize(1100, 620)
    splitter.show()
    drawer.set_state(widget_context.state)
    drawer.set_record(record)
    QApplication.processEvents()

    assert drawer.minimumWidth() >= 310
    assert not drawer.body.isHidden()
    assert drawer.cover_label.height() == 168
    drawer.toggle_button.click()
    QApplication.processEvents()
    assert drawer.body.isHidden()
    qtbot.waitUntil(lambda: not widget_context.busy, timeout=3000)
    drawer.toggle_button.click()
    QApplication.processEvents()
    assert not drawer.body.isHidden()
    assert drawer.description.isHidden()

    def position(widget: QWidget) -> tuple[int, int]:
        index = drawer.meta_grid.indexOf(widget)
        row, column, _row_span, _column_span = cast(
            tuple[int, int, int, int],
            drawer.meta_grid.getItemPosition(index),
        )
        return row, column

    assert position(drawer.version_value) == (1, 1)
    assert position(drawer.size_value) == (2, 1)
    assert position(drawer.updated_value) == (3, 1)
    assert position(drawer.tags_value) == (5, 1)
    assert position(drawer.dependencies_value) == (6, 1)


def test_no_preview_cover_placeholder_retranslates_without_reloading(
    qtbot: Any,
    widget_context: UiContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无封面记录在中英切换时保留战术几何封面、更新可访问名且不重新加载。"""
    record = _record(6, folder=tmp_path, preview=None)
    record.folder_path.mkdir()
    drawer = ModDetailDrawer(widget_context)
    qtbot.addWidget(drawer)
    drawer.set_state(widget_context.state)
    drawer.set_record(record)
    qtbot.waitUntil(lambda: drawer.size_value.text() != "", timeout=3000)

    assert drawer.cover_label.property("placeholder") is True
    assert not drawer.cover_label.pixmap().isNull()
    assert drawer.cover_label.accessibleName() == "无封面"

    reloads: list[str] = []
    monkeypatch.setattr(
        drawer,
        "_load_folder_stats",
        lambda _record: reloads.append("folder"),
    )
    monkeypatch.setattr(
        drawer,
        "_load_thumbnail",
        lambda _record: reloads.append("thumbnail"),
    )
    widget_context.set_language("en_US")
    assert drawer.cover_label.property("placeholder") is True
    assert not drawer.cover_label.pixmap().isNull()
    assert drawer.cover_label.accessibleName() == "No cover"

    widget_context.set_language("zh_CN")
    assert drawer.cover_label.property("placeholder") is True
    assert not drawer.cover_label.pixmap().isNull()
    assert drawer.cover_label.accessibleName() == "无封面"
    assert reloads == []


def test_real_cover_pixmap_survives_language_switches(
    qtbot: Any,
    widget_context: UiContext,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实封面 pixmap 与可访问名在热切换时保持，不提交新 thumbnail 任务。"""
    preview = tmp_path / "real-cover.png"
    image = QImage(96, 128, QImage.Format.Format_RGB32)
    image.fill(QColor("#327A55"))
    assert image.save(str(preview))
    record = _record(7, folder=tmp_path, preview=preview)
    drawer = ModDetailDrawer(widget_context)
    qtbot.addWidget(drawer)
    drawer.show()
    drawer.set_state(widget_context.state)
    drawer.set_record(record)
    qtbot.waitUntil(
        lambda: (
            drawer.cover_label.property("placeholder") is False
            and not drawer.cover_label.pixmap().isNull()
        ),
        timeout=3000,
    )

    cache_key = drawer.cover_label.pixmap().cacheKey()
    thumbnail_calls: list[Path] = []
    monkeypatch.setattr(
        widget_context,
        "load_thumbnail",
        lambda _key, path, **_kwargs: thumbnail_calls.append(path) or True,
    )
    widget_context.set_language("en_US")
    assert drawer.cover_label.property("placeholder") is False
    assert drawer.cover_label.pixmap().cacheKey() == cache_key
    assert not drawer.cover_label.pixmap().isNull()
    assert drawer.cover_label.accessibleName() == record.display_name

    widget_context.set_language("zh_CN")
    assert drawer.cover_label.pixmap().cacheKey() == cache_key
    assert not drawer.cover_label.pixmap().isNull()
    assert drawer.cover_label.accessibleName() == record.display_name
    assert thumbnail_calls == []


@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=(HealthCheck.function_scoped_fixture,),
)
@given(move=_valid_single_moves())
def test_move_rows_preserves_every_reference_and_relative_order(
    qtbot: Any,
    move: tuple[int, int, int],
) -> None:
    """任意合法单行移动只改变目标位置并完整保留所有引用。"""
    del qtbot
    row_count, source_row, destination = move
    records = tuple(_record(index, folder=Path(".")) for index in range(row_count))
    model = ModListModel(active=True)
    model.set_state(_work_state(records, active_records=records))
    before = tuple(record.ref for record in records)

    assert model.moveRows(
        QModelIndex(),
        source_row,
        1,
        QModelIndex(),
        destination,
    )
    after = model.order_refs()
    expected_position = destination if destination < source_row else destination - 1
    moved = before[source_row]
    assert after[expected_position] == moved
    assert after[:expected_position] + after[expected_position + 1 :] == (
        before[:source_row] + before[source_row + 1 :]
    )
    assert set(after) == set(before)


def test_model_uses_highest_conflict_and_keeps_missing_expected_ref(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """冲突角标取最高等级，缺失项仍保留工坊期望来源。"""
    record = widget_context.state.catalogue.records[0]
    missing_ref = ModRef(ModSource.WORKSHOP, "3999999999")
    conflict_specs = (
        (ConflictSeverity.LOW, "resource/low.inc"),
        (ConflictSeverity.HIGH, "resource/high.inc"),
    )
    conflicts = tuple(
        VfsConflict(
            vfs_path=path,
            severity=severity,
            category="resources",
            reason="fixture",
            winner=record.ref,
            losers=(missing_ref,),
            overrides_vanilla=False,
        )
        for severity, path in conflict_specs
    )
    state = _work_state((record,), conflicts=conflicts)
    missing_entry = ActiveEntry(
        token=missing_ref.options_token(0),
        ref=missing_ref,
        record=None,
        patch_id=0,
        missing=True,
        missing_reason="未安装",
    )
    state = replace(
        state,
        active=replace(state.active, draft_entries=(missing_entry,)),
    )
    view = ModListView(widget_context, active=True)
    qtbot.addWidget(view)
    view.set_state(state)
    index = view.model_impl.index(0, 0)
    assert index.data(ModListRole.REF) == missing_ref
    assert index.data(ModListRole.MISSING) is True
    assert view.model_impl.order_refs() == (missing_ref,)
    removed: list[ModRef] = []
    view.remove_requested.connect(removed.append)
    assert view.select_ref(missing_ref)
    view.setFocus()
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert removed == [missing_ref]

    catalogue_view = ModListView(widget_context)
    qtbot.addWidget(catalogue_view)
    catalogue_view.set_state(state)
    catalogue_view.set_records((record,))
    assert (
        catalogue_view.model_impl.data(
            catalogue_view.model_impl.index(0, 0),
            ModListRole.CONFLICT_SEVERITY,
        )
        == ConflictSeverity.HIGH.value
    )


def test_list_signals_preserve_ambiguous_missing_ref_sources(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """同名 token 的本地/工坊缺失项按显式 ref 传递，禁止从 token 重猜来源。"""
    local_ref = ModRef(ModSource.LOCAL, "mod_3843004374")
    workshop_ref = ModRef(ModSource.WORKSHOP, "3843004374")
    assert local_ref.options_token(0) == workshop_ref.options_token(0)
    entries = (
        ActiveEntry(
            token=local_ref.options_token(0),
            ref=local_ref,
            record=None,
            patch_id=0,
            missing=True,
            missing_reason="本地缺失",
        ),
        ActiveEntry(
            token=workshop_ref.options_token(0),
            ref=workshop_ref,
            record=None,
            patch_id=0,
            missing=True,
            missing_reason="工坊缺失",
        ),
    )
    state = ActiveState(
        status="ready",
        profile_id="offline",
        options_path=None,
        saved_tokens=(),
        draft_entries=entries,
        duplicate_saved_tokens=(),
        duplicate_draft_tokens=(),
        dependencies=None,
        dirty=True,
        loaded_at=1,
        revision=1,
    )
    state = replace(widget_context.state, active=state)
    view = ModListView(widget_context, active=True)
    qtbot.addWidget(view)
    view.set_state(state)
    assert view.model_impl.order_refs() == (local_ref, workshop_ref)

    removed: list[ModRef] = []
    orders: list[tuple[ModRef, ...]] = []
    view.remove_requested.connect(removed.append)
    view.order_changed.connect(orders.append)
    assert view.select_ref(local_ref)
    view.setFocus()
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert removed == [local_ref]

    assert view.model_impl.moveRows(
        QModelIndex(),
        0,
        1,
        QModelIndex(),
        2,
    )
    assert orders == [(workshop_ref, local_ref)]


def test_conflict_badge_hit_rectangle_matches_rendered_badge(
    qtbot: Any,
    widget_context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """角标中英显示最高严重度，命中矩形随本地化文本宽度同步更新。"""
    record = widget_context.state.catalogue.records[0]
    conflicts = tuple(
        VfsConflict(
            vfs_path=f"set/{severity.value}.inc",
            severity=severity,
            category="resources",
            reason="fixture",
            winner=record.ref,
            losers=(),
            overrides_vanilla=False,
        )
        for severity in (ConflictSeverity.LOW, ConflictSeverity.HIGH)
    )
    state = _work_state((record,), conflicts=conflicts)
    view = ModListView(widget_context)
    qtbot.addWidget(view)
    view.resize(420, 160)
    view.show()
    view.set_state(state)
    view.set_records((record,))
    index = view.model_impl.index(0, 0)
    delegate = view.itemDelegate()
    assert isinstance(delegate, ModListDelegate)
    option = view._delegate_option(delegate, index)
    badge_rect = delegate.conflict_badge_rect(option, index)
    drawn_texts: list[str | int] = []
    original = delegate._draw_badge

    def capture_badge(
        painter: QPainter,
        x: int,
        y: int,
        text: str | int,
        color: str,
        *,
        height: int = 18,
        base_font: QFont | None = None,
    ) -> QRect:
        drawn_texts.append(text)
        return original(painter, x, y, text, color, height=height, base_font=base_font)

    monkeypatch.setattr(delegate, "_draw_badge", capture_badge)
    canvas = QImage(420, 52, QImage.Format.Format_ARGB32)
    painter = QPainter(canvas)
    try:
        delegate.paint(painter, option, index)
    finally:
        painter.end()
    assert delegate._conflict_text(ConflictSeverity.LOW) == "低"
    assert delegate._conflict_text(ConflictSeverity.HIGH) == "高"
    assert drawn_texts[-1] == "高"
    assert 18 not in drawn_texts
    metrics_font = QFont()
    metrics_font.setPixelSize(round(widget_context.tokens.secondary_px))
    metrics_font.setWeight(QFont.Weight.DemiBold)
    metrics = QFontMetrics(metrics_font)
    assert badge_rect.width() == delegate._badge_width(metrics, "高")
    assert badge_rect.width() > 0

    captured: list[ModRef] = []
    view.conflicts_requested.connect(captured.append)

    QTest.mouseClick(
        view.viewport(),
        Qt.MouseButton.LeftButton,
        pos=badge_rect.center(),
    )

    assert captured == [record.ref]

    widget_context.set_language("en_US")
    assert delegate._conflict_text(ConflictSeverity.LOW) == "Low"
    assert delegate._conflict_text(ConflictSeverity.HIGH) == "High"
    english_option = view._delegate_option(delegate, index)
    english_badge_rect = delegate.conflict_badge_rect(english_option, index)
    painter = QPainter(canvas)
    try:
        delegate.paint(painter, english_option, index)
    finally:
        painter.end()
    assert drawn_texts[-1] == "High"
    assert english_badge_rect.width() == delegate._badge_width(metrics, "High")
    assert english_badge_rect.width() > 18
    QTest.mouseClick(
        view.viewport(),
        Qt.MouseButton.LeftButton,
        pos=english_badge_rect.center(),
    )
    assert captured == [record.ref, record.ref]


def test_workshop_update_badge_renders_only_for_pending_and_hot_switches(
    qtbot: Any,
    widget_context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """待更新 true/false/local 三态由 Delegate 实绘，并随语言、主题和 DPR 更新。"""
    pending = replace(
        _record(9, folder=Path(".")),
        workshop_meta=WorkshopMeta(
            workshop_id="3840000009",
            manifest="old",
            latest_manifest="new",
        ),
    )
    current = replace(
        _record(7, folder=Path(".")),
        workshop_meta=WorkshopMeta(
            workshop_id="3840000007",
            manifest="same",
            latest_manifest="same",
        ),
    )
    local = _record(8, folder=Path("."))
    conflict = VfsConflict(
        vfs_path="set/pending.set",
        severity=ConflictSeverity.HIGH,
        category="conquest_core",
        reason="fixture",
        winner=pending.ref,
        losers=(),
        overrides_vanilla=False,
    )
    records = (pending, current, local)
    view = ModListView(widget_context)
    qtbot.addWidget(view)
    view.resize(300, 180)
    view.show()
    view.set_state(_work_state(records, conflicts=(conflict,)))
    view.set_records(records)

    delegate = view.itemDelegate()
    assert isinstance(delegate, ModListDelegate)
    pending_index = view.model_impl.index(0, 0)
    current_index = view.model_impl.index(1, 0)
    local_index = view.model_impl.index(2, 0)
    assert pending_index.data(ModListRole.WORKSHOP_UPDATE_PENDING) is True
    assert current_index.data(ModListRole.WORKSHOP_UPDATE_PENDING) is False
    assert local_index.data(ModListRole.WORKSHOP_UPDATE_PENDING) is False
    assert pending.display_name in str(pending_index.data(Qt.ItemDataRole.ToolTipRole))

    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 640, 52)
    pending_rect = delegate.workshop_update_badge_rect(option, pending_index)
    current_rect = delegate.workshop_update_badge_rect(option, current_index)
    local_rect = delegate.workshop_update_badge_rect(option, local_index)
    assert pending_rect.isValid()
    assert pending_rect.right() < option.rect.right()
    assert current_rect.isNull()
    assert local_rect.isNull()

    conflict_rect = delegate.conflict_badge_rect(option, pending_index)
    assert conflict_rect.isValid()
    assert pending_rect.bottom() < conflict_rect.top()

    rendered: list[tuple[str, str]] = []
    original = delegate._draw_badge

    def capture_badge(
        painter: QPainter,
        x: int,
        y: int,
        text: str | int,
        color: str,
        *,
        height: int = 18,
        base_font: QFont | None = None,
    ) -> QRect:
        rendered.append((str(text), color))
        return original(painter, x, y, text, color, height=height, base_font=base_font)

    monkeypatch.setattr(delegate, "_draw_badge", capture_badge)

    def render(index: QModelIndex, ratio: float = 1.0) -> None:
        rendered.clear()
        canvas = QImage(
            round(option.rect.width() * ratio),
            round(option.rect.height() * ratio),
            QImage.Format.Format_ARGB32,
        )
        canvas.setDevicePixelRatio(ratio)
        painter = QPainter(canvas)
        try:
            delegate.paint(painter, option, index)
        finally:
            painter.end()

    render(pending_index)
    assert rendered.count(("Steam 待更新", widget_context.tokens.status_high)) == 1

    render(current_index)
    assert all(text != "Steam 待更新" for text, _color in rendered)
    render(local_index)
    assert all(text != "Steam 待更新" for text, _color in rendered)

    widget_context.set_language("en_US")
    english_pending_rect = delegate.workshop_update_badge_rect(option, pending_index)
    assert english_pending_rect.width() > pending_rect.width()
    render(pending_index)
    assert rendered.count(("Steam update pending", widget_context.tokens.status_high)) == 1

    widget_context.set_theme("clean_light")
    render(pending_index, ratio=2.0)
    assert rendered.count(("Steam update pending", widget_context.tokens.status_high)) == 1


@pytest.mark.parametrize("active", [False, True], ids=["passive", "active"])
def test_workshop_update_badge_compact_geometry_fits_chinese_and_english(
    qtbot: Any,
    widget_context: UiContext,
    monkeypatch: pytest.MonkeyPatch,
    active: bool,
) -> None:
    """紧凑、激活列表的中英 badge 均与第二行严格分离且字体实际容纳。"""
    record = replace(
        _record(9, folder=Path(".")),
        workshop_meta=WorkshopMeta(
            workshop_id="3840000009",
            manifest="old",
            latest_manifest="new",
        ),
    )
    conflict = VfsConflict(
        vfs_path="set/pending.set",
        severity=ConflictSeverity.HIGH,
        category="conquest_core",
        reason="fixture",
        winner=record.ref,
        losers=(),
        overrides_vanilla=False,
    )
    state = _work_state(
        (record,),
        active_records=(record,) if active else (),
        conflicts=(conflict,),
    )
    state = replace(
        state,
        config=replace(
            state.config,
            ui=replace(state.config.ui, show_thumbnails=False),
        ),
    )
    view = ModListView(widget_context, active=active)
    qtbot.addWidget(view)
    view.resize(360, 100)
    view.show()
    view.set_state(state)
    if not active:
        view.set_records((record,))

    delegate = view.itemDelegate()
    assert isinstance(delegate, ModListDelegate)
    index = view.model_impl.index(0, 0)
    option = QStyleOptionViewItem()
    option.rect = QRect(0, 0, 360, 36)
    rendered_rects: list[QRect] = []
    original = delegate._draw_badge

    def capture_badge(
        painter: QPainter,
        x: int,
        y: int,
        text: str | int,
        color: str,
        *,
        height: int = 18,
        base_font: QFont | None = None,
    ) -> QRect:
        result = original(painter, x, y, text, color, height=height, base_font=base_font)
        if str(text) in {"Steam 待更新", "Steam update pending"}:
            rendered_rects.append(result)
        return result

    monkeypatch.setattr(delegate, "_draw_badge", capture_badge)
    for language, text in (
        ("zh_CN", "Steam 待更新"),
        ("en_US", "Steam update pending"),
    ):
        widget_context.set_language(language)
        update_rect = delegate.workshop_update_badge_rect(option, index)
        conflict_rect = delegate.conflict_badge_rect(option, index)
        font = delegate._badge_font(max_height=update_rect.height())
        metrics = QFontMetrics(font)

        assert update_rect.height() <= 16
        assert update_rect.bottom() < conflict_rect.top()
        assert metrics.height() <= update_rect.height() - 2
        assert metrics.horizontalAdvance(text) <= update_rect.width() - 8

        rendered_rects.clear()
        canvas = QImage(360, 36, QImage.Format.Format_ARGB32)
        painter = QPainter(canvas)
        try:
            delegate.paint(painter, option, index)
        finally:
            painter.end()
        assert rendered_rects == [update_rect]


def test_thumbnail_toggle_uses_model_role_without_row_widgets(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """紧凑模式由模型角色驱动，仍不创建逐行控件。"""
    record = widget_context.state.catalogue.records[0]
    state = _work_state((record,))
    state = replace(
        state,
        config=replace(state.config, ui=replace(state.config.ui, show_thumbnails=False)),
    )
    view = ModListView(widget_context)
    qtbot.addWidget(view)
    view.set_state(state)
    view.set_records((record,))
    index = view.model_impl.index(0, 0)
    assert index.data(ModListRole.SHOW_THUMBNAILS) is False
    assert (
        view.itemDelegate()
        .sizeHint(
            QStyleOptionViewItem(),
            index,
        )
        .height()
        == widget_context.tokens.row_compact_height
    )
    assert view.viewport().findChildren(QWidget) == []


def test_drawer_expansion_follows_frozen_config_and_language_updates_values(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """折叠状态读取配置，语言切换刷新来源、依赖和目录状态。"""
    record = widget_context.state.catalogue.records[0]
    drawer = ModDetailDrawer(widget_context)
    qtbot.addWidget(drawer)
    drawer.set_state(widget_context.state)
    assert drawer.toggle_button.isChecked() is True

    collapsed = replace(
        widget_context.state,
        config=replace(
            widget_context.state.config,
            ui=replace(widget_context.state.config.ui, detail_drawer_expanded=False),
        ),
    )
    drawer.set_state(collapsed)
    assert drawer.toggle_button.isChecked() is False
    assert drawer.body.isHidden()

    changes: list[bool] = []
    drawer.collapse_changed.connect(changes.append)
    drawer.toggle_button.setChecked(True)
    assert changes == [True]
    assert drawer.body.isVisibleTo(drawer)
    qtbot.waitUntil(lambda: not widget_context.busy, timeout=3000)
    drawer.toggle_button.setChecked(False)
    qtbot.waitUntil(
        lambda: widget_context.facade.state.config.ui.detail_drawer_expanded is False,
        timeout=3000,
    )
    assert changes == [True, False]
    qtbot.waitUntil(lambda: not widget_context.busy, timeout=3000)
    drawer.toggle_button.setChecked(True)
    qtbot.waitUntil(
        lambda: widget_context.facade.state.config.ui.detail_drawer_expanded is True,
        timeout=3000,
    )

    drawer.set_record(record)
    widget_context.set_language("en_US")
    assert drawer.dependencies_value.text() == "None"
    assert drawer.path_value.text() == "Folder name is valid"
    invalid_record = replace(
        record,
        folder_name_valid=False,
        folder_name_issue="unsafe name",
    )
    drawer.set_record(invalid_record)
    assert drawer.path_value.property("invalid") is True
    assert "engine will ignore" in drawer.path_value.text()


def test_bad_image_uses_safe_placeholder_without_widget_thread_io(
    qtbot: Any,
    widget_context: UiContext,
    tmp_path: Path,
) -> None:
    """损坏图片由后台服务返回安全占位图，GUI 只接收 QImage。"""
    invalid = tmp_path / "broken.png"
    invalid.write_bytes(b"not an image")
    record = replace(
        _record(8, folder=tmp_path, preview=invalid),
        folder_path=tmp_path / "broken_mod",
    )
    record.folder_path.mkdir()
    drawer = ModDetailDrawer(widget_context)
    qtbot.addWidget(drawer)
    drawer.show()
    drawer.set_record(record)

    qtbot.waitUntil(lambda: not drawer.cover_label.pixmap().isNull(), timeout=3000)
    assert drawer.cover_label.pixmap().size().isValid()


def test_drawer_actions_follow_busy_signal(
    qtbot: Any,
    widget_context: UiContext,
) -> None:
    """真实写任务开始时禁用外部打开动作，完成后恢复。"""
    record = widget_context.state.catalogue.records[0]
    drawer = ModDetailDrawer(widget_context)
    qtbot.addWidget(drawer)
    drawer.set_state(widget_context.state)
    drawer.set_record(record)
    started = threading.Event()

    def mutation(job: Any) -> None:
        started.set()
        while not job.cancelled():
            time.sleep(0.005)

    assert widget_context.run_job("drawer.mutation", mutation, mutating=True)
    assert started.wait(1)
    qtbot.waitUntil(lambda: widget_context.busy, timeout=3000)
    assert not drawer.open_folder_button.isEnabled()
    assert widget_context.cancel_job("drawer.mutation")
    qtbot.waitUntil(lambda: not widget_context.busy, timeout=3000)
    assert drawer.open_folder_button.isEnabled()
