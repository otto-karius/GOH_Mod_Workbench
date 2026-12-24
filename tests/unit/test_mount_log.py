"""Regression for long logs, conflicting sessions and cache identity."""

import os
import zipfile
from pathlib import Path

import pytest

from goh_mm.services.vfs_index_service import VfsIndexService


def scenarios(root: Path):
    a, b, c, d = "resource/z.pak", "resource/a.pak", "localizations/ch.pak", "resource/_dlc7.pak"
    for name in (a, b, c, d):
        p = root / name
        p.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(p, "x") as archive:
            archive.writestr("set/item.set", p.stem)

    def line(name):
        return f'[00:00:01] Mount package "{root / name}" with 5 entries\r\n'.encode()

    start = b"[00:00:00] Steam initialization...\r\n"
    x, y, z, w = map(line, (a, b, c, d))
    group = x + y + w + b"STARTUP stage=filesystem\r\n" + z
    noise = b"Info.\r\n" * 25000
    all4 = (a, b, d, c)
    cases = {
        "missing": (None, ()),
        "empty": (b"", ()),
        "noise": (noise, ()),
        "long_tail": (start + group + noise, all4),
        "no_header": (group, all4),
        "repeated_round": (start + group + b"Product: GATES OF HELL - v1.069.0\n" + group, all4),
        "new_order": (start + group + start + z + y + x + w, (c, b, a, d)),
        "new_empty": (start + group + start + b"crash\n", ()),
        "new_partial": (start + group + start + z + x, (c, a)),
        "new_header_across_chunks": (
            start + group + noise + start + y + b"\n" + b"0" * (65536 - len(y) - 12),
            (b,),
        ),
        "partial": (y, (b,)),
        "duplicate": (y + x + y, (b, a)),
        "truncated": (x + y[:-8], (a,)),
        "case_slash": (x.replace(b"\\", b"/").replace(b"z.pak", b"Z.PAK"), (a,)),
        "foreign": (
            line("mods/other/resource/z.pak")
            + line("resource/gone.pak")
            + line("../other.pak")
            + z,
            (c,),
        ),
        "invalid_bytes": (b"\xff\xff\r\n" + x, (a,)),
        "long_line": (x + b"x" * 300000 + b"\n" + y, (a, b)),
        "no_eol": (x.rstrip(), (a,)),
        "bom_reset": (start + group + b"\xef\xbb\xbf" + start + y, (b,)),
        "stats_split": (x + b"STARTUP stage=filesystem\n" + z, (a, c)),
        "false_marker": (y + b"debug: Steam initialization...\n" + x, (b, a)),
        "lf_only": ((start + group).replace(b"\r", b""), all4),
        "nonsteam_ambiguous": (group + b"Product: GATES OF HELL - v1.069.0\n" + z + y, ()),
    }
    for i in (1, 12, 42, 65):
        cases["forward_cut_" + str(i)] = (b"a" * (65535 - i) + b"\n" + x, (a,))
        cases["reverse_cut_" + str(i)] = (x + b"b" * (65536 - i), (a,))
    return cases


@pytest.mark.parametrize(
    "case",
    [
        "bom_reset",
        "case_slash",
        "duplicate",
        "empty",
        "false_marker",
        "foreign",
        "forward_cut_1",
        "forward_cut_12",
        "forward_cut_42",
        "forward_cut_65",
        "invalid_bytes",
        "lf_only",
        "long_line",
        "long_tail",
        "missing",
        "new_empty",
        "new_header_across_chunks",
        "new_order",
        "new_partial",
        "no_eol",
        "no_header",
        "noise",
        "nonsteam_ambiguous",
        "partial",
        "repeated_round",
        "reverse_cut_1",
        "reverse_cut_12",
        "reverse_cut_42",
        "reverse_cut_65",
        "stats_split",
        "truncated",
    ],
)
def test_log(tmp_path: Path, case: str):
    data, want = scenarios(tmp_path)[case]
    log = tmp_path / "game.log"
    if data is not None:
        log.write_bytes(data)
    assert VfsIndexService.mount_order_from_log(log, tmp_path) == want
    if case == "nonsteam_ambiguous":
        index = VfsIndexService(tmp_path / "vfs.db")
        index.index_vanilla(tmp_path, game_log_path=log)
        assert index.last_mount_report.status == "ambiguous"


def test_log_change_and_winner(tmp_path: Path):
    log = tmp_path / "game.log"
    root = tmp_path / "resource"
    root.mkdir()
    for n in ["a", "z"]:
        with zipfile.ZipFile(root / (n + ".pak"), "x") as z:
            z.writestr("set/item.set", n)
    idx = VfsIndexService(tmp_path / "v.db")
    start = b"Steam initialization...\n"
    a, zline = (f"Mount package {root}/{n}.pak with 1 entries\n".encode() for n in ["a", "z"])

    def check(expected, changed):
        result = idx.index_vanilla(tmp_path, game_log_path=log)
        assert result.changed == changed
        assert idx.read_bytes("vanilla", "set/item.set") == expected

    check(b"z", True)
    pad = b"noise\n" * 30000
    log.write_bytes(start + zline + a + pad)
    check(b"a", True)
    check(b"a", False)
    stamp = log.stat().st_mtime_ns
    log.write_bytes(start + a + zline + pad)
    os.utime(log, ns=(stamp, stamp))
    check(b"z", True)
    with log.open("ab") as h:
        h.write(start + zline + a)
    check(b"a", True)
    log.write_bytes(a)
    check(b"z", True)
    other = tmp_path / "new"
    other.write_bytes(zline)
    other.replace(log)
    check(b"a", True)
    (root / "z.pak").unlink()
    check(b"a", True)
    assert idx.last_mount_report.status == "empty"
