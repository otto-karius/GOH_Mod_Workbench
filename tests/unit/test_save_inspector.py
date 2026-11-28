"""存档只读反查、来源匹配和加载草稿测试。"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from goh_mm.core.models import (
    ModRecord,
    ModRef,
    ModSource,
    SaveModItemStatus,
    SaveModReport,
    VersionCompat,
)
from goh_mm.services.save_inspector_service import SaveInspectorService


def _record(
    source: ModSource,
    mod_id: str,
    *,
    display_name: str | None = None,
    patch_ids: tuple[int, ...] = (),
) -> ModRecord:
    ref = ModRef(source, mod_id)
    return ModRecord(
        ref=ref,
        folder_path=Path("C:/fixtures") / mod_id,
        display_name=display_name or mod_id,
        raw_name=display_name or mod_id,
        raw_desc="",
        tags=(),
        requires=(),
        min_game_version=None,
        max_game_version=None,
        version_compat=VersionCompat.ANY,
        patch_ids=patch_ids,
    )


def _write_save(path: Path, status: str | bytes, *, member: str = "status") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = status.encode() if isinstance(status, str) else status
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(member, data)


@pytest.mark.parametrize("encoding", ["utf-8", "gb18030"])
def test_inspect_parses_all_saveinfo_fields_and_preserves_raw_mod_tokens(
    tmp_path: Path,
    encoding: str,
) -> None:
    """完整字段、匿名组和原始 Mod token 均应只读解析。"""
    status = (
        "{saveinfo\r\n"
        "\t{version 9}\r\n"
        '\t{gameVersion "1.069.0"}\r\n'
        "\t{timestamp 1795694624}\r\n"
        "\t{mapPoints { {name hq_a} {flags {active}} }}\r\n"
        "\t{mods\r\n"
        '\t\t"Max_Menu"\r\n'
        '\t\t"goh_fps_max:1"\r\n'
        '\t\t"mod_3837938886:0"\r\n'
        "\t}\r\n"
        '\t{name "征服 1"}\r\n'
        "\t{army ger}\r\n"
        "\t{enemyArmy rus}\r\n"
        "\t{difficulty heroic}\r\n"
        "\t{region talvisota}\r\n"
        "\t{playedGames 7}\r\n"
        "}\r\n"
    ).encode(encoding)
    save_path = tmp_path / "campaign" / "测试.sav"
    _write_save(save_path, status)
    records = (
        _record(ModSource.LOCAL, "max_menu", patch_ids=(1,)),
        _record(ModSource.LOCAL, "goh_fps_max", patch_ids=(1, 2)),
        _record(ModSource.WORKSHOP, "3837938886", display_name="Berserk"),
    )
    active = ("max_menu:0", "goh_fps_max:1", "mod_3837938886:0")

    report = SaveInspectorService().inspect(save_path, records, active)

    assert report.save_kind == "campaign"
    assert report.saveinfo_version == 9
    assert report.game_version == "1.069.0"
    assert report.timestamp == 1795694624
    assert report.save_name == "征服 1"
    assert (report.army, report.enemy_army) == ("ger", "rus")
    assert (report.region, report.difficulty, report.played_games) == ("talvisota", "heroic", 7)
    assert report.required_tokens == ("Max_Menu", "goh_fps_max:1", "mod_3837938886:0")
    assert report.overall_status == "ready"
    assert tuple(item.resolved_ref for item in report.item_statuses) == tuple(
        item.ref for item in records
    )


def test_order_difference_and_additional_active_mods_are_not_ready(tmp_path: Path) -> None:
    """存档顺序倒置或当前列表含附加项时，总体状态必须是 order_diff。"""
    save_path = tmp_path / "campaign" / "battle.sav"
    _write_save(
        save_path,
        b'{saveinfo {gameVersion "1.069.0"} {mods "max_menu:0" "berserk:0"}}',
    )
    records = (
        _record(ModSource.LOCAL, "max_menu"),
        _record(ModSource.LOCAL, "berserk"),
        _record(ModSource.LOCAL, "extra"),
    )

    reversed_report = SaveInspectorService().inspect(
        save_path,
        records,
        ["berserk:0", "max_menu:0"],
    )
    extra_report = SaveInspectorService().inspect(
        save_path,
        records,
        ["max_menu:0", "berserk:0", "extra:0"],
    )

    assert reversed_report.overall_status == "order_diff"
    assert extra_report.overall_status == "order_diff"
    assert {item.status for item in reversed_report.item_statuses} == {"order_diff"}

    inactive_report = SaveInspectorService().inspect(
        save_path,
        records,
        ["max_menu:0"],
    )
    assert inactive_report.overall_status == "inactive"
    assert inactive_report.item_statuses[1].status == "inactive"


def test_local_save_token_never_substitutes_same_named_workshop_mod(tmp_path: Path) -> None:
    """本地 super_menu:0 缺失时，同名工坊记录不能冒充。"""
    save_path = tmp_path / "save" / "slot.sav"
    _write_save(save_path, b'{saveinfo {mods "super_menu:0"}}')
    workshop = _record(ModSource.WORKSHOP, "3843004374", display_name="Super_Menu")

    report = SaveInspectorService().inspect(
        save_path,
        (workshop,),
        ["mod_3843004374:0"],
    )
    plan = SaveInspectorService.make_sync_plan(report)

    assert report.overall_status == "missing_or_mismatch"
    assert report.item_statuses[0].resolved_ref is None
    assert plan.can_apply is False
    assert plan.missing_tokens == ("super_menu:0",)
    assert plan.load_tokens == ()


def test_same_engine_token_prefers_workshop_and_local_only_still_resolves(
    tmp_path: Path,
) -> None:
    """同一 engine token 的后到工坊优先，但仅安装本地版本时仍可解析。"""
    save_path = tmp_path / "save" / "identity.sav"
    _write_save(save_path, b'{saveinfo {mods "mod_3843004374:0"}}')
    local = _record(ModSource.LOCAL, "mod_3843004374")
    workshop = _record(ModSource.WORKSHOP, "3843004374")
    service = SaveInspectorService()

    both = service.inspect(save_path, (local, workshop), ["mod_3843004374:0"])
    local_only = service.inspect(save_path, (local,), ["mod_3843004374:0"])

    assert both.item_statuses[0].resolved_ref == workshop.ref
    assert local_only.item_statuses[0].resolved_ref == local.ref
    assert both.overall_status == local_only.overall_status == "ready"


def test_patch_id_must_exist_on_local_record(tmp_path: Path) -> None:
    """存档声明的本地 patch 必须存在于记录 patch_ids。"""
    save_path = tmp_path / "campaign" / "patch.sav"
    _write_save(save_path, b'{saveinfo {mods "max_menu:2"}}')
    service = SaveInspectorService()

    missing_patch = service.inspect(
        save_path,
        (_record(ModSource.LOCAL, "max_menu", patch_ids=(1,)),),
        ["max_menu:2"],
    )
    present_patch = service.inspect(
        save_path,
        (_record(ModSource.LOCAL, "max_menu", patch_ids=(1, 2)),),
        ["max_menu:2"],
    )

    assert missing_patch.overall_status == "missing_or_mismatch"
    assert present_patch.overall_status == "ready"


def test_empty_mods_is_ready_only_when_current_list_has_no_extra_mods(tmp_path: Path) -> None:
    """空 mods 与缺失 mods 块均应正常处理，附加激活项仍提示顺序差异。"""
    missing_mods = tmp_path / "campaign" / "empty-a.sav"
    empty_mods = tmp_path / "campaign" / "empty-b.sav"
    _write_save(missing_mods, b'{saveinfo {name "No mods"}}')
    _write_save(empty_mods, b"{saveinfo {mods}}")
    service = SaveInspectorService()

    assert service.inspect(missing_mods, (), ()).overall_status == "ready"
    assert service.inspect(empty_mods, (), ()).overall_status == "ready"
    assert service.inspect(empty_mods, (), ("extra:0",)).overall_status == "order_diff"
    assert service.inspect(empty_mods, (), ()).saveinfo_version is None


def test_invalid_saveinfo_version_is_not_fabricated(tmp_path: Path) -> None:
    """缺失或非法 saveinfo.version 必须保持 None，不能伪造引擎版本。"""
    invalid = tmp_path / "campaign" / "invalid-version.sav"
    _write_save(invalid, b'{saveinfo {version "unknown"} {mods}}')

    report = SaveInspectorService().inspect(invalid, (), ())

    assert report.saveinfo_version is None


def test_scan_profile_isolates_bad_saves_and_enforces_root_status_limit(tmp_path: Path) -> None:
    """一个坏存档或超限 status 不得清空同 Profile 的其他成功报告。"""
    profile = tmp_path / "profiles" / "offline"
    good = profile / "campaign" / "good.sav"
    corrupt = profile / "campaign" / "corrupt.sav"
    nested = profile / "save" / "nested.sav"
    oversized = profile / "save" / "large.sav"
    _write_save(good, b"{saveinfo {mods}}")
    corrupt.parent.mkdir(parents=True, exist_ok=True)
    corrupt.write_bytes(b"not zip")
    _write_save(nested, b"{saveinfo {mods}}", member="nested/status")
    _write_save(oversized, b"x" * 33)

    result = SaveInspectorService(max_status_bytes=32).scan_profile(profile, (), ())

    assert tuple(report.save_path.name for report in result.reports) == ("good.sav",)
    assert {issue.code for issue in result.issues} == {
        "invalid_zip",
        "missing_status",
        "status_too_large",
    }


def test_inspection_is_read_only(tmp_path: Path) -> None:
    """查看与扫描不会改写存档字节。"""
    save_path = tmp_path / "campaign" / "immutable.sav"
    _write_save(save_path, b"{saveinfo {mods}}")
    original = save_path.read_bytes()

    SaveInspectorService().inspect(save_path, (), ())

    assert save_path.read_bytes() == original


@settings(max_examples=250, deadline=None)
@given(
    entries=st.lists(
        st.tuples(
            st.sampled_from(("max_menu:0", "goh_fps_max:1", "berserk:0", "missing:0")),
            st.booleans(),
        ),
        max_size=10,
    )
)
def test_sync_plan_never_silently_drops_unresolved_tokens(
    entries: list[tuple[str, bool]],
) -> None:
    """缺失项集合必须精确保留，缺失时不得返回部分加载顺序。"""
    statuses = tuple(
        SaveModItemStatus(
            token=token,
            status="ready" if resolved else "missing_or_mismatch",
            resolved_ref=ModRef(ModSource.LOCAL, token.split(":", maxsplit=1)[0])
            if resolved
            else None,
            expected_position=index,
            current_position=index if resolved else None,
        )
        for index, (token, resolved) in enumerate(entries)
    )
    report = SaveModReport(
        save_path=Path("save.sav"),
        save_kind="save",
        save_name="fixture",
        game_version="1.069.0",
        timestamp=0,
        army="ger",
        enemy_army="rus",
        region="test",
        difficulty="normal",
        played_games=0,
        required_tokens=tuple(item.token for item in statuses),
        item_statuses=statuses,
        overall_status="ready",
    )

    plan = SaveInspectorService.make_sync_plan(report)
    missing = tuple(item.token for item in statuses if item.resolved_ref is None)

    assert plan.missing_tokens == missing
    assert plan.can_apply is (not missing)
    if missing:
        assert plan.load_tokens == ()
        assert plan.refs == ()
