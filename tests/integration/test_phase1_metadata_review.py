"""主 Agent 独立核对保留字段、预览候选与时间元数据。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from goh_mm.core.exceptions import ConfigError
from goh_mm.services.catalogue_service import CatalogueService, parse_mod_info
from goh_mm.services.config_service import ConfigService


def test_nested_reserved_mod_info_blocks_keep_their_full_structure() -> None:
    """保留字段不仅有直属标量，还要保留多层结构与字符串中的分号。"""
    info = parse_mod_info(
        b'{mod {name "Example"} {fileId "314"}'
        b' {delete {file "set/a;file.inc"} {scope {mode "preserve"}}}'
        b' {other "scalar"}}'
    )
    assert info.file_id == "314"
    assert ("other", ("scalar",)) in info.reserved_fields
    blocks = {block.key: block for block in info.reserved_blocks}
    delete = blocks["delete"]
    assert tuple(child.key for child in delete.children) == ("file", "scope")
    assert delete.children[0].values[0].value == "set/a;file.inc"
    assert delete.children[1].children[0].key == "mode"
    assert delete.children[1].children[0].values[0].value == "preserve"


def test_preview_fallback_checks_arbitrary_root_images_and_keeps_named_priority(
    tmp_path: Path,
) -> None:
    """根级任意 PNG 可作为后备，命名 preview.jpg 存在时仍应优先。"""
    local_root = tmp_path / "mods"
    mod = local_root / "example"
    (mod / "resource").mkdir(parents=True)
    (mod / "mod.info").write_bytes(b'{mod {name "Example"}}')
    arbitrary = mod / "unusual_cover.PNG"
    arbitrary.write_bytes(b"image bytes are not decoded during catalogue scan")
    (mod / "resource" / "preview.jpg").write_bytes(b"nested image is not a root preview")
    service = CatalogueService()
    first = service.scan(local_mods_path=local_root, workshop_path=None)
    assert len(first.records) == 1
    assert first.records[0].preview_image == arbitrary
    preferred = mod / "preview.jpg"
    preferred.write_bytes(b"preferred")
    second = service.scan(local_mods_path=local_root, workshop_path=None)
    assert second.records[0].preview_image == preferred


def test_preset_invalid_iso_timestamp_does_not_escape_config_error(tmp_path: Path) -> None:
    """配置里的无效预设时间不能在后续 UI 排序或展示中才崩溃。"""
    path = tmp_path / "config.json"
    original = json.dumps(
        {
            "schema_version": 1,
            "presets": {"demo": {"name": "demo", "mods": [], "notes": "", "updated_at": "broken"}},
        }
    ).encode()
    path.write_bytes(original)
    with pytest.raises(ConfigError):
        ConfigService(path).load()
    assert path.read_bytes() == original
