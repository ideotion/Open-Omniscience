"""Row 601: the path segments Windows reads as something other than a plain file name.

A restore joins member names from a backup's manifest (foreign input: anyone can self-sign one) under its staging and data
folders. On Windows several spellings of a segment do not name a plain file there:

- a ":" anywhere in the segment. ``C:x`` is a drive (``member_segment_is_safe`` already refused that), and ``b:stream`` writes
  the NTFS alternate data stream ``stream`` of file ``b``: bytes no listing shows, beside a file the restore may not mean to touch.
  Before this row the folder restore checked for ":" only in a name's FIRST segment, so ``a/b:stream`` passed.
- a reserved device name, alone or with any extension and with spaces before the dot (``CON``, ``nul.txt``, ``COM1 .log``,
  ``LPT¹``): the open reaches the device, not a file.
- a trailing dot or space (``name.``, ``name ``): Windows strips them, so the write lands on ``name``, a different member's file.
- a control character or one of ``< > " | ? *``: never a file name on Windows (the open fails, or ``*``/``?`` read as wildcards).

Elsewhere every one of these is a plain name, so the check applies only on Windows. :func:`on_windows` is the one place that asks,
which is what a test patches to walk the Windows path on another system.
"""

from __future__ import annotations

import os

#: Device names Windows reserves in every folder, compared case-insensitively on the part before the first dot, trailing spaces
#: stripped. COM/LPT take a digit 0-9 or a superscript 1-3 (Windows reads those as the digit).
_RESERVED = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$", "clock$"}
    | {f"{dev}{n}" for dev in ("com", "lpt") for n in (*"0123456789", "¹", "²", "³")}
)

#: Characters no Windows file name holds (":" among them: a drive or a stream), plus the control characters.
_FORBIDDEN = frozenset('<>:"|?*') | frozenset(chr(c) for c in range(32))


def on_windows() -> bool:
    """Whether names are judged by Windows' rules here (patched by tests to walk that path on another system)."""
    return os.name == "nt"


def windows_reads_differently(seg: str) -> bool:
    """True for a path segment Windows does not read as the plain file name it spells (see the module docstring). Judged by
    Windows' rules whatever system this is: callers ask :func:`segment_unsafe_here`."""
    if not seg or seg in (".", ".."):
        return False  # an empty, "." or ".." part is each caller's own refusal, not this one's
    if any(ch in _FORBIDDEN for ch in seg):
        return True
    if seg[-1] in ". ":
        return True
    return seg.split(".", 1)[0].rstrip(" ").lower() in _RESERVED


def segment_unsafe_here(seg: str) -> bool:
    """True when this system is Windows and ``seg`` is a segment Windows reads as something other than its plain name."""
    return on_windows() and windows_reads_differently(seg)


def name_unsafe_here(name: str) -> bool:
    """:func:`segment_unsafe_here` for EVERY segment of ``name`` ("/" or "\\" separated), not only the first."""
    return on_windows() and any(windows_reads_differently(seg) for seg in name.replace("\\", "/").split("/"))
