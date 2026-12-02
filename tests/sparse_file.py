"""A file of a given size made of holes, on every platform the suite runs on.

``truncate`` is enough on POSIX. On Windows, Python's truncate goes through the C runtime's _chsize, which writes the zeros out,
so a test asking for gigabytes of holes filled the runner's disk (row 336 took 25 GiB of shard 4; test_context_window 10 GiB of
shard 6). There the file is marked sparse (FSCTL_SET_SPARSE) and extended by SetEndOfFile instead. Lane S's row 336 helper, shared.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
from pathlib import Path

_FSCTL_SET_SPARSE = 0x000900C4
_FILE_BEGIN = 0


def make_sparse(path: Path, size: int) -> Path:
    """``path`` created (or emptied) as ``size`` bytes of holes; returns it."""
    with open(path, "wb") as fh:
        if os.name == "nt":
            _sparse_on_windows(fh, size)
        else:
            fh.truncate(size)
    return path


def _sparse_on_windows(fh, size: int) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fh.fileno()))
    returned = wintypes.DWORD()
    if not k.DeviceIoControl(handle, _FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(returned), None):
        raise ctypes.WinError(ctypes.get_last_error())
    if not k.SetFilePointerEx(handle, ctypes.c_longlong(size), None, _FILE_BEGIN):
        raise ctypes.WinError(ctypes.get_last_error())
    if not k.SetEndOfFile(handle):
        raise ctypes.WinError(ctypes.get_last_error())
