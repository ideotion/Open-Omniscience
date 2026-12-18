"""Row 1031 (R1025): on Linux and macOS, make a re-read of a freshly written volume come from the drive, and prove it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Dropping a file's cached pages is a request the system may ignore: ``posix_fadvise(DONTNEED)`` succeeds and does nothing on
ZFS (its own cache), tmpfs (memory is the file) or many network and FUSE mounts, and macOS' ``F_NOCACHE`` stops new caching
without evicting what is cached. So a read counts as past the cache only with evidence: the file is on a file system known
to keep its cache in the system's page cache (Linux: by type; macOS: APFS, HFS+, FAT, exFAT), the pages were flushed and
dropped (Linux: ``fsync`` + ``posix_fadvise(DONTNEED)``; macOS: ``F_FULLFSYNC`` then ``msync(MS_INVALIDATE)`` on a mapping),
``mincore`` then reports no page of the file resident, and the device is not a file in disguise (a Linux loop device without
direct I/O, at any depth under device mapper; a macOS disk image), whose reads would come from the host's cache of that file.
Anything else answers False and the panel says "Written and re-read". None of this reaches past the drive's own internal
cache. Stated limit: the proof is taken just before the read, so another program reading the same volume at that moment (an
indexer, an antivirus) can bring pages back into the cache in between; the app reads its own fresh volumes at once, so the
window is the read itself.
"""

from __future__ import annotations

import os
import sys
from typing import Any

#: Linux file systems whose cached data lives in the page cache that ``posix_fadvise(DONTNEED)`` drops and ``mincore`` reports.
#: Not ZFS (ARC), tmpfs/ramfs (memory), overlay (its upper layer may be any), network or FUSE mounts; not btrfs or bcachefs,
#: whose files carry an anonymous device number with no block device to check for a loop underneath.
_PAGE_CACHE_LINUX = frozenset({"ext2", "ext3", "ext4", "xfs", "f2fs", "vfat", "msdos", "exfat", "ntfs3"})
#: macOS file systems whose cached data lives in the unified buffer cache.
_PAGE_CACHE_MACOS = frozenset({"apfs", "hfs", "msdos", "exfat"})

_PROT_READ = 0x1
_MAP_SHARED = 0x1
_MS_INVALIDATE = 0x2  # the same value on Linux and macOS
_MS_SYNC_MACOS = 0x10
_F_FULLFSYNC = 51  # macOS


def _libc() -> Any:
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int64]
    libc.munmap.restype = ctypes.c_int
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.msync.restype = ctypes.c_int
    libc.msync.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    libc.mincore.restype = ctypes.c_int
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    return libc


def _linux_type(fd: int) -> str | None:
    """The type of the file system the open file ``fd`` is on, from /proc/self/mountinfo by its device; None when unknown."""
    from src.llm.model_store import _mount_type

    try:
        st = os.fstat(fd)
        real = os.readlink(f"/proc/self/fd/{fd}")
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
            return _mount_type(f.read().splitlines(), f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}", real)
    except OSError:
        return None


def _linux_backed_by_a_file(fd: int) -> bool:
    """Whether the block device under ``fd`` is, at any depth (device mapper, LUKS, LVM), a loop device reading a file
    without direct I/O: its reads then come from the host's page cache of that file, which no drop here reaches. True also
    when it cannot be told (a device with no /sys entry, an unreadable link)."""
    try:
        st = os.fstat(fd)
        seen: set[str] = set()
        todo = [os.path.realpath(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}")]
        while todo:
            dev = todo.pop()
            if dev in seen:
                continue
            seen.add(dev)
            if not os.path.isdir(dev):
                return True
            name = os.path.basename(dev)
            if name.startswith("loop"):
                try:
                    with open(os.path.join(dev, "loop", "dio"), encoding="ascii") as f:
                        if f.read().strip() != "1":
                            return True
                except OSError:
                    return True
            slaves = os.path.join(dev, "slaves")
            if os.path.isdir(slaves):
                todo.extend(os.path.realpath(os.path.join(slaves, n)) for n in os.listdir(slaves))
            # a partition's own entry has no slaves: its parent disk (one folder up) is the device to look at
            parent = os.path.dirname(dev)
            if os.path.isfile(os.path.join(dev, "partition")) and os.path.isdir(parent):
                todo.append(parent)
        return False
    except (OSError, ValueError):
        return True


def _macos_on_a_disk_image(fd: int) -> bool:
    """Whether the volume under ``fd`` comes from a disk image (a .dmg or sparsebundle: its reads come from the host's
    cache of the image file). Asked of ``diskutil``, by its fixed path, about the volume's device; True when it cannot be
    told."""
    import ctypes
    import plistlib
    import subprocess  # nosec B404 # one fixed system tool, no shell, a device name from the kernel

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, "fstatfs$INODE64", None) or libc.fstatfs
        buf = ctypes.create_string_buffer(4096)
        if fn(fd, buf) != 0:
            return True
        source = buf.raw[1112:2136].split(b"\0", 1)[0].decode("utf-8", "replace")
        if not source.startswith("/dev/disk"):
            return True
        out = subprocess.run(  # nosec B603 # fixed argv
            ["/usr/sbin/diskutil", "info", "-plist", source], capture_output=True, timeout=15, check=True
        ).stdout
        info = plistlib.loads(out)
        return not isinstance(info, dict) or info.get("BusProtocol", info.get("Protocol")) in (None, "Disk Image")
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError, plistlib.InvalidFileException):
        return True


def _macos_type(fd: int) -> str | None:
    """``f_fstypename`` of ``fstatfs`` (the 64-bit-inode layout: the name sits at byte 72); None when unknown."""
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, "fstatfs$INODE64", None) or libc.fstatfs
        buf = ctypes.create_string_buffer(4096)
        if fn(fd, buf) != 0:
            return None
        return buf.raw[72:88].split(b"\0", 1)[0].decode("ascii", "replace") or None
    except (OSError, AttributeError, ValueError):
        return None


def _resident_pages(libc: Any, fd: int, size: int, *, invalidate: bool) -> int | None:
    """How many pages of the first ``size`` bytes of ``fd`` the system holds in memory (``mincore``), after an
    ``msync(MS_INVALIDATE)`` first when ``invalidate``; None when it cannot be told."""
    import ctypes

    if size <= 0:
        return 0
    failed = ctypes.c_void_p(-1).value
    addr = libc.mmap(None, size, _PROT_READ, _MAP_SHARED, fd, 0)
    if addr in (None, failed):
        return None
    try:
        if invalidate and libc.msync(addr, size, _MS_SYNC_MACOS | _MS_INVALIDATE) != 0:
            return None
        page = os.sysconf("SC_PAGE_SIZE")
        vec = (ctypes.c_ubyte * ((size + page - 1) // page))()
        if libc.mincore(addr, size, vec) != 0:
            return None
        return sum(b & 1 for b in bytes(vec))
    finally:
        libc.munmap(addr, size)


def read_past_cache(fd: int) -> bool:
    """Drop the open file ``fd``'s cached pages and say whether the coming read will come from the drive: True only with the
    evidence the module docstring names; False otherwise (and on any error), never an exception."""
    try:
        size = os.fstat(fd).st_size
        if sys.platform.startswith("linux"):
            if not hasattr(os, "posix_fadvise") or _linux_type(fd) not in _PAGE_CACHE_LINUX or _linux_backed_by_a_file(fd):
                return False
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            return _resident_pages(_libc(), fd, size, invalidate=False) == 0
        if sys.platform == "darwin":
            import fcntl

            if _macos_type(fd) not in _PAGE_CACHE_MACOS or _macos_on_a_disk_image(fd):
                return False
            fcntl.fcntl(fd, _F_FULLFSYNC)
            fcntl.fcntl(fd, getattr(fcntl, "F_NOCACHE", 48), 1)  # the read that follows adds nothing to the cache
            return _resident_pages(_libc(), fd, size, invalidate=True) == 0
    except (OSError, AttributeError, ValueError):
        return False
    return False
