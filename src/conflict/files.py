"""Reading one UCDP release file, fetched or brought by the person, through the same checks (row 1149, S08-01 S1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

No socket, no file path, no database: bytes in, a checked CSV stream out. The fetch (``src/conflict/fetch.py``) and the
offline import (``POST /api/conflict/import``) hand their bytes here, so a file the person downloaded themselves meets exactly
the checks a fetched one does (the coordinator's 2026-12-18 ruling on row 1149, condition 3).

WHAT IS CHECKED, EACH A NAMED REFUSAL (:class:`ReleaseRefused`), NEVER A GUESS:

* the size: at most :data:`MAX_FILE_BYTES` as received, and for a ZIP at most :data:`MAX_CSV_BYTES` uncompressed as its own
  directory declares, read before anything is decompressed (a ZIP whose member claims less than it holds stops at the claim,
  which ``zipfile`` enforces with its CRC);
* the kind: a ZIP holds EXACTLY ONE member, a ``.csv`` named the way UCDP names its releases; a bare CSV is a CSV; anything else
  (an HTML page, an error message, a ZIP of several files) is refused, saying what was found;
* the version: read from the release's own file name (``GEDEvent_v26_1.csv`` is GED 26.1, ``GEDEvent_v26_0_10.csv`` is
  Candidate 26.0.10), never typed and never inferred from the rows; a fetch also checks it is the version it asked for;
* the header: the columns this app reads must all be there (:data:`REQUIRED_COLUMNS`); a missing one is named.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
import zlib
from dataclasses import dataclass
from typing import IO

#: The largest file received, fetched or imported. GED 26.1's ZIP is 39,122,522 bytes; a CSV release of Candidate is ~2 MB.
MAX_FILE_BYTES = 128 * 1024 * 1024
#: The largest CSV read out of a ZIP. GED 26.1 holds 417,968 events at roughly 700 bytes each (about 300 MB).
MAX_CSV_BYTES = 768 * 1024 * 1024
#: The longest physical line read. A UCDP row is about 700 bytes; a line past this is not a release, and the bound keeps a
#: hostile file from making the text layer hold one enormous line. A record over several lines is bounded in ucdp.py.
MAX_LINE_BYTES = 1024 * 1024
#: The most entries a ZIP may list (folders included) before anything is built from its directory.
MAX_ZIP_ENTRIES = 4
#: A ZIP member that claims more than this many times its compressed size is refused (a decompression bomb, not a release).
MAX_RATIO = 60

#: The longest header line read (UCDP's is about 700 bytes).
_HEADER_BYTES = 16 * 1024

#: The columns this app reads. UCDP's GED and Candidate files share them (the GED codebook, version 26.1).
REQUIRED_COLUMNS = (
    "id", "type_of_violence", "conflict_new_id", "conflict_name", "dyad_name", "side_a", "side_b", "country", "country_id",
    "region", "date_start", "date_end", "latitude", "longitude", "best", "low", "high",
)

#: UCDP's release file name: ``GEDEvent_v<yy>_1.csv`` (GED, yearly) or ``GEDEvent_v<yy>_0_<month>.csv`` (Candidate, monthly).
_NAME = re.compile(r"GEDEvent_v([0-9]{2})_(1|0_([1-9]|1[0-2]))\.csv", re.IGNORECASE)


class ReleaseRefused(ValueError):
    """The bytes are not a UCDP release this app will read. The message says what was found, never a path or an address.

    ``reason`` is the fixed token the interface keys its sentence on (``not_a_release`` or ``too_large``)."""

    def __init__(self, message: str, reason: str = "not_a_release") -> None:
        super().__init__(message)
        self.reason = reason


#: What reading a ZIP member can raise on a malformed, encrypted or oddly compressed member (none of them is a release).
_ZIP_READ_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, NotImplementedError, EOFError, OSError,
                    ValueError, zlib.error)


class _LineBounded(io.RawIOBase):
    """A stream that refuses a physical line longer than ``MAX_LINE_BYTES`` (and a malformed ZIP member) by name.

    A line ends at ``\\n`` or ``\\r``, as the text layer reading it splits lines. A record spanning several lines (line
    breaks inside quoted cells) is bounded where ``csv`` reads it: :class:`src.conflict.ucdp._RecordBound` counts what
    ``csv`` itself was fed for one record, so the bound never depends on a second reading of the quoting rules."""

    def __init__(self, raw: IO[bytes]) -> None:
        self._raw = raw
        self._run = 0

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[no-untyped-def]
        try:
            chunk = self._raw.read(len(b))
        except _ZIP_READ_ERRORS:
            raise ReleaseRefused("the CSV in the ZIP cannot be read (damaged, encrypted or compressed in a way UCDP does not use)") from None
        n = len(chunk)
        b[:n] = chunk
        end = max(chunk.rfind(b"\n"), chunk.rfind(b"\r"))
        self._run = (n - end - 1) if end >= 0 else self._run + n
        if self._run > MAX_LINE_BYTES:
            raise ReleaseRefused(f"a line of the file is longer than {MAX_LINE_BYTES} bytes; a UCDP release's lines are far shorter")
        return n

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


#: The largest central directory read: four entries with names far longer than UCDP's fit in a fraction of this.
MAX_ZIP_DIRECTORY_BYTES = 64 * 1024


def _zip_entry_count(data: bytes) -> int | None:
    """The entry count the ZIP's end record declares, read before its directory is built (``None`` when there is none, when
    the directory it declares is larger than :data:`MAX_ZIP_DIRECTORY_BYTES`, or when it is a ZIP64 archive). The directory's
    SIZE is checked too, because Python's reader walks the directory by its size and never by the declared count."""
    tail = data[-(22 + 65535):]
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        return None
    pos = len(data) - len(tail) + at  # where the end record sits in the whole file, which is where Python's reader looks
    if b"PK\x06\x07" in data[max(0, pos - 20 - 56):pos] or b"PK\x06\x06" in data[max(0, pos - 20 - 56):pos]:
        return None  # a ZIP64 record or locator: it declares its own directory, and no UCDP release needs one
    size_cd = int.from_bytes(tail[at + 12:at + 16], "little")
    if size_cd > MAX_ZIP_DIRECTORY_BYTES:
        return None
    return int.from_bytes(tail[at + 10:at + 12], "little")


@dataclass(frozen=True)
class Release:
    """A release that passed every check: its dataset, its version and the name its CSV carries."""

    dataset: str
    version: str
    member: str
    data: bytes
    zipped: bool

    def open(self) -> IO[bytes]:
        """A fresh stream over the CSV (a second call starts again at its first byte)."""
        if not self.zipped:
            return io.BufferedReader(_LineBounded(io.BytesIO(self.data)))
        try:
            raw = zipfile.ZipFile(io.BytesIO(self.data)).open(self.member)  # noqa: SIM115 - returned open; the caller closes it
        except _ZIP_READ_ERRORS:
            raise ReleaseRefused("the CSV in the ZIP cannot be read (damaged, encrypted or compressed in a way UCDP does not use)") from None
        return io.BufferedReader(_LineBounded(raw))


def _latest_year() -> int:
    """The last two digits of the latest release year accepted: this year's (UCDP names each release by the year it comes
    out in, GED's in June and Candidate's monthly). A file naming a later year is not a release: held, it would make every
    real release read as older and lock it out."""
    from datetime import UTC, datetime

    return datetime.now(UTC).year % 100


def release_of(name: str) -> tuple[str, str] | None:
    """``(dataset, version)`` from UCDP's release file name, or ``None`` when the name is not one."""
    m = _NAME.fullmatch((name or "").strip())
    if not m:
        return None
    year, month = m.group(1), m.group(3)
    if int(year) > _latest_year():
        return None  # a release from a year still to come would lock every real one out as "older than held"
    if month is None:
        return "ged", f"{year}.1"
    return "candidate", f"{year}.0.{int(month)}"


def _what_it_is(data: bytes) -> str:
    head = data[:512].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html")) or b"<html" in head:
        return "an HTML page"
    if not data:
        return "an empty file"
    return "neither a ZIP nor a CSV file"


def check_release(data: bytes, name: str | None = None) -> Release:
    """Every check above, on the bytes of one file. ``name`` is the file's own name (an upload's) when it is a bare CSV."""
    if len(data) > MAX_FILE_BYTES:
        raise ReleaseRefused(f"the file is {len(data)} bytes, more than the {MAX_FILE_BYTES} a UCDP release can be here",
                             "too_large")
    if data[:4] == b"PK\x03\x04":
        declared = _zip_entry_count(data)
        if declared is None or declared > MAX_ZIP_ENTRIES:
            raise ReleaseRefused("the ZIP's directory is missing, larger than a UCDP release's or lists more entries than one holds")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
            infos = zf.infolist()
        except _ZIP_READ_ERRORS:
            raise ReleaseRefused("the file starts like a ZIP but cannot be read as one") from None
        if len(infos) != 1 or infos[0].is_dir():
            raise ReleaseRefused(f"the ZIP holds {len(infos)} entries; a UCDP release holds exactly one CSV")
        info = infos[0]
        if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ReleaseRefused("the CSV in the ZIP is encrypted or compressed in a way UCDP does not use")
        member = info.filename.rsplit("/", 1)[-1]
        found = release_of(member)
        if found is None:
            raise ReleaseRefused("the file in the ZIP is not named like a UCDP GED or Candidate release (GEDEvent_v…csv)")
        if info.file_size > MAX_CSV_BYTES:
            raise ReleaseRefused(f"the CSV in the ZIP declares {info.file_size} bytes, more than the {MAX_CSV_BYTES} read here",
                                 "too_large")
        if info.compress_size and info.file_size > info.compress_size * MAX_RATIO:
            raise ReleaseRefused("the CSV in the ZIP claims far more than its compressed size; it is not read")
        release = Release(found[0], found[1], info.filename, data, True)
    else:
        if not data.strip() or data[:512].lstrip().lower().startswith((b"<", b"{", b"[")) or b"\x00" in data[:4096]:
            raise ReleaseRefused(f"the file is {_what_it_is(data)}, not a UCDP release")
        found = release_of(name or "")
        if found is None:
            raise ReleaseRefused("the file is not named like a UCDP GED or Candidate release (GEDEvent_v…csv or a ZIP holding one)")
        release = Release(found[0], found[1], name or "", data, False)
    check_header(release)
    return release


def check_header(release: Release) -> list[str]:
    """The header's column names, once every required column is there; otherwise refused, naming the missing ones."""
    with release.open() as raw:
        first = raw.readline(_HEADER_BYTES)
    try:
        header = next(csv.reader([first.decode("utf-8-sig").rstrip("\r\n")]), None)
    except (UnicodeDecodeError, csv.Error):
        raise ReleaseRefused("the file's first line is not readable UTF-8 CSV") from None
    if not header:
        raise ReleaseRefused("the file has no header line")
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        shown = ", ".join(missing[:8]) + ("…" if len(missing) > 8 else "")
        raise ReleaseRefused(f"the header lacks the columns {shown}; it is not a UCDP GED or Candidate release")
    return header

