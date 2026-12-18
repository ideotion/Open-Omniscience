"""Row 1031 (R1025): on Windows, re-read a backup volume past the system's file cache.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Right after an export writes its volumes, Windows still holds them in its file cache, and a plain re-read is served from
there: it shows the bytes this computer sent, not the ones the drive stored. A second handle opened with
``FILE_FLAG_NO_BUFFERING`` reads around that cache. Such a read must use a buffer aligned to the volume's sector size and a
length that is a multiple of it: the buffer comes from ``VirtualAlloc`` (aligned to 64 KiB) and every read asks for 1 MiB,
a multiple of every sector size Windows volumes use (512 and 4096 bytes). A volume that refuses either (a larger sector, or a
file system or filter driver that does not take the flag) makes the very first read fail: the answer is then
None and the caller reads through the cache and says so ("Written and re-read").

Neither this nor the Linux and macOS ways reach past the drive's own internal cache: nothing the app can do does.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import sys
from pathlib import Path
from typing import Any, BinaryIO

from src.backup.bounded_hash import LongerThanListed
from src.monitoring import sentence

#: Every read asks for this much: a multiple of 512 and 4096, the sector sizes of Windows volumes.
CHUNK = 1 << 20
_GENERIC_READ = 0x80000000
_SHARE = 0x00000001 | 0x00000002  # FILE_SHARE_READ | FILE_SHARE_WRITE, what Python's own open() grants
_OPEN_EXISTING = 3
# FILE_FLAG_NO_BUFFERING | FILE_FLAG_OPEN_REPARSE_POINT (a link is opened as itself, never followed) | SEQUENTIAL_SCAN
_FLAGS = 0x20000000 | 0x00200000 | 0x08000000
_MEM_COMMIT_RESERVE = 0x1000 | 0x2000
_MEM_RELEASE = 0x8000
_PAGE_READWRITE = 0x04
#: FILE_ATTRIBUTE_SPARSE_FILE | REPARSE_POINT | COMPRESSED | ENCRYPTED: data the flag may not be honoured for.
_MAY_STAY_CACHED = 0x200 | 0x400 | 0x800 | 0x4000


def possible() -> bool:
    """Whether this platform has the unbuffered read (Windows). Says nothing about one volume."""
    return sys.platform == "win32"


def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    c: Any = ctypes  # WinDLL exists on Windows only
    k = c.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k.ReadFile.restype = wintypes.BOOL
    k.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    k.VirtualAlloc.restype = wintypes.LPVOID
    k.VirtualAlloc.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    k.VirtualFree.restype = wintypes.BOOL
    k.VirtualFree.argtypes = [wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD]
    k.CloseHandle.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _on_network_drive(c: Any, k: Any, path: Path) -> bool:
    """Whether ``path`` is on a network share (a UNC path or DRIVE_REMOTE); True also when that cannot be told."""
    try:
        vol = c.create_unicode_buffer(1024)
        if not k.GetVolumePathNameW(str(path), vol, 1024):
            return True
        return str(vol.value).startswith("\\\\") or k.GetDriveTypeW(vol) == 4
    except Exception:  # noqa: BLE001 - anything unexpected (ctypes.ArgumentError too) reads through the cache
        return True


def unbuffered_sha256(path: Path, f: BinaryIO, max_bytes: int | None) -> str | None:
    """The SHA-256 of ``path`` read past Windows' file cache, or None where that cannot be done here (not Windows, a network
    share, the open refused, a volume whose sector size or file system the read cannot meet, or ``path`` no longer names the file
    ``f`` holds open): the caller then reads ``f`` through the cache and does not say "Verified".

    ``f`` is the file the caller opened and checked as a regular file (``open_regular``); the second, unbuffered handle is
    used only when it names that same file (same volume and file id), so a swap between the two opens is never hashed.
    Bounded as :func:`src.backup.bounded_hash.sha256_read` is: a file larger than ``max_bytes`` raises
    :class:`LongerThanListed` before a byte is read, and one that grows raises it once a byte past the size arrives (at
    most one read, 1 MiB, past it). Any other read error raises ``OSError`` as a cached read would."""
    if not possible():
        return None
    import ctypes
    from ctypes import wintypes

    c: Any = ctypes
    k = _kernel32()
    if _on_network_drive(c, k, path):
        return None  # the share's server keeps its own cache, which no flag here reaches
    invalid = c.c_void_p(-1).value
    handle = k.CreateFileW(str(path), _GENERIC_READ, _SHARE, None, _OPEN_EXISTING, _FLAGS, None)
    if handle in (None, 0, invalid):
        return None
    msvcrt: Any = importlib.import_module("msvcrt")  # Windows only
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)  # the descriptor owns the handle from here: os.close closes it
    except OSError:
        k.CloseHandle(handle)
        return None
    buf = None
    try:
        held, here = os.fstat(f.fileno()), os.fstat(fd)
        if (held.st_dev, held.st_ino) != (here.st_dev, here.st_ino) or not held.st_ino:
            return None  # the path names another file now (or the volume gives no file id): never hash that one
        if getattr(here, "st_file_attributes", 0) & _MAY_STAY_CACHED:
            return None  # compressed, encrypted (EFS), sparse or reparse (deduplicated) data: not proven read past the cache
        if max_bytes is not None and here.st_size > max_bytes:
            raise LongerThanListed(sentence.said("{name}", name=str(path)))
        buf = k.VirtualAlloc(None, CHUNK, _MEM_COMMIT_RESERVE, _PAGE_READWRITE)
        if not buf:
            return None
        h = hashlib.sha256()
        got = wintypes.DWORD(0)
        total = 0
        first = True
        while True:
            if not k.ReadFile(handle, buf, CHUNK, c.byref(got), None):
                err = c.get_last_error()
                if first:
                    return None  # this volume, file system or a filter driver refuses the unbuffered read: read cached
                raise OSError(err, "the volume could not be re-read")
            first = False
            n = int(got.value)
            if n == 0:
                break
            total += n
            if max_bytes is not None and total > max_bytes:
                raise LongerThanListed(sentence.said("{name}", name=str(path)))
            h.update(c.string_at(buf, n))
            if n < CHUNK:
                break  # a short read of a local file is its end; the pointer is no longer sector-aligned, so never read on
        return h.hexdigest()
    finally:
        if buf:
            k.VirtualFree(buf, 0, _MEM_RELEASE)
        os.close(fd)
