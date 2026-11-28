"""主 Agent 对安全 ZIP 解压基础的独立黑盒验收。"""

from __future__ import annotations

import stat
import zipfile
from pathlib import Path

import pytest

from goh_mm.core.exceptions import ArchiveSecurityError
from goh_mm.core.fs_utils import safe_extract_zip


def test_zip_with_real_directories_and_chinese_text_extracts_exact_bytes(tmp_path: Path) -> None:
    """合法资源目录及中文文本可用，目录尾斜杠不应被视为空路径逃逸。"""
    archive = tmp_path / "valid.zip"
    payload = 'msgid "name"\nmsgstr "测试模组"\n'.encode()
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("resource/", b"")
        stream.writestr("resource/set/", b"")
        stream.writestr("resource/set/fixture.set", b"{fixture 1}\r\n")
        stream.writestr("localizations/ch/中文.po", payload)
    target = tmp_path / "output"
    outputs = safe_extract_zip(archive, target)
    assert (target / "resource/set/fixture.set").read_bytes() == b"{fixture 1}\r\n"
    assert (target / "localizations/ch/中文.po").read_bytes() == payload
    assert all(path.is_relative_to(target) for path in outputs)


@pytest.mark.parametrize(
    "malicious", ["../escape.txt", "resource/../../escape.txt", "C:/escape.txt"]
)
def test_invalid_late_member_does_not_commit_earlier_valid_files(
    tmp_path: Path, malicious: str
) -> None:
    """危险成员位于归档末尾时，前面的有效文件也不能提前提交。"""
    archive = tmp_path / "bad.zip"
    target = tmp_path / "output"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("ordinary/valid.set", b"valid")
        stream.writestr(malicious, b"bad")
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(archive, target)
    assert not (target / "ordinary/valid.set").exists()
    assert not (tmp_path / "escape.txt").exists()


def test_symlink_zip_entry_is_rejected_without_creating_the_link(tmp_path: Path) -> None:
    """Unix 外部属性声明的链接不能当成可提取成员。"""
    archive = tmp_path / "link.zip"
    info = zipfile.ZipInfo("unusual_name/jump")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr(info, b"../../outside")
    target = tmp_path / "output"
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(archive, target)
    assert not (target / "unusual_name/jump").exists()


def test_zip_quota_blocks_before_any_payload_reaches_destination(tmp_path: Path) -> None:
    """解压限额必须检查总量，不能只限制每个成员各自大小。"""
    archive = tmp_path / "over-quota.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as stream:
        stream.writestr("one.bin", b"a" * 6)
        stream.writestr("two.bin", b"b" * 6)
    target = tmp_path / "output"
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(archive, target, max_total_bytes=10)
    assert not (target / "one.bin").exists()
    assert not (target / "two.bin").exists()


def test_zip_preserves_existing_file_even_when_other_members_are_new(tmp_path: Path) -> None:
    """既有文件受保护，不能因压缩包里有新文件而先落下一半。"""
    target = tmp_path / "output"
    target.mkdir()
    existing = target / "existing.txt"
    existing.write_bytes(b"original")
    archive = tmp_path / "collision.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("new.txt", b"new")
        stream.writestr("existing.txt", b"replacement")
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(archive, target)
    assert existing.read_bytes() == b"original"
    assert not (target / "new.txt").exists()


def test_zip_casefold_duplicate_is_rejected_as_a_whole(tmp_path: Path) -> None:
    """Windows 同名文件的大小写变体不能依赖归档顺序决定写入哪份。"""
    archive = tmp_path / "ambiguous.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("resource/Thing.set", b"first")
        stream.writestr("resource/thing.set", b"second")
    target = tmp_path / "output"
    with pytest.raises(ArchiveSecurityError):
        safe_extract_zip(archive, target)
    assert not list(target.rglob("*.set"))
