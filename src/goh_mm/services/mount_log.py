"""Read vanilla mount order without trusting file paths supplied by a log."""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

_START = re.compile(rb"^(?:\[\d\d:\d\d:\d\d\]\s+)?Steam initialization\.\.\.\s*$", re.I)
_MOUNT = re.compile(rb"Mount package\s+(.+?)\s+with\s+\d+\s+entries\b", re.I)
_LIMIT = 65536


@dataclass(frozen=True)
class MountReport:
    order: tuple[str, ...] = ()
    status: Literal["empty", "partial", "complete", "ambiguous", "unverified"] = "empty"


def _scan(stream: BinaryIO, inventory: dict[str, str]) -> MountReport:
    seen: dict[str, None] = {}
    round_items: dict[str, None] = {}
    started = ambiguous = False
    while line := stream.readline(_LIMIT):
        if len(line) == _LIMIT and not line.endswith(b"\n"):
            while (tail := stream.readline(_LIMIT)) and not tail.endswith(b"\n"):
                continue
            continue
        line = line.removeprefix(b"\xef\xbb\xbf")
        if _START.fullmatch(line):
            seen.clear()
            round_items.clear()
            started, ambiguous = True, False
            continue
        lower = line.lower()
        if b"product:" in lower and b"gates of hell - v" in lower:
            round_items.clear()
            continue
        if b"mount package" not in lower or not (m := _MOUNT.search(line)):
            continue
        raw = m[1].strip(b'"').replace(b"\\", b"/")
        try:
            path = raw.decode()
        except UnicodeDecodeError:
            path = raw.decode("gb18030", errors="replace")
        member = inventory.get(path.casefold())
        if member is None or member in round_items:
            continue
        if member in seen and tuple(seen)[len(round_items)] != member:
            ambiguous = True
        round_items[member] = None
        seen[member] = None
    if ambiguous:
        return MountReport((), "ambiguous")
    if not seen:
        return MountReport()
    if len(seen) < len(inventory):
        return MountReport(tuple(seen), "partial")
    return MountReport(tuple(seen), "complete" if started else "unverified")


class MountLog:
    """One content-verified result per index instance, including physical inventory."""

    def __init__(self) -> None:
        self._entry: tuple[bytes, dict[str, str], MountReport] | None = None

    def read(self, path: Path, inventory: dict[str, str]) -> MountReport:
        try:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").digest()
                entry = self._entry
                if entry and entry[0] == digest and entry[1] == inventory:
                    return entry[2]
                stream.seek(0)
                report = _scan(stream, inventory)
                stream.seek(0)
                if hashlib.file_digest(stream, "sha256").digest() != digest:
                    return MountReport((), "ambiguous")
                self._entry = (digest, inventory.copy(), report)
                return report
        except FileNotFoundError:
            return MountReport()
