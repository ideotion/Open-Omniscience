"""Uninstall the local app installation — modes from Minimal to Secure.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A GUI counterpart to ``./install.sh --uninstall`` for users who never open a terminal.

MODES (maintainer-ruled 2026-06-17 — "data dies only in Secure"):
  * minimal  — remove the **virtualenv** + the **desktop launchers**. Keeps the app
               folder AND your data. (The historical default.)
  * full     — minimal + delete the **app folder**. Keeps your data (the data dir
               lives outside the code tree, so it survives).
  * secure   — full + **wipe your data and keys** (best-effort overwrite then delete).
  * custom   — pick exactly what to remove (app folder / data), each off by default.
The virtualenv + launchers are removed in every mode; only the app folder and the
data are optional. HONEST about the limit (same as panic_wipe): an overwrite does NOT
guarantee erasure on SSD/flash/copy-on-write disks. The real protection is that the
corpus was *encrypted at rest*: without the passphrase nothing opens. Never a fabricated guarantee.

Doing this safely from the running server is the tricky part: the server runs *from* the
venv (and inside the folder) we may delete. So we don't delete in-process. Instead we hand
a tiny **detached watcher** (the system Python, not the venv) the server's PID and an
explicit plan of absolute paths; it waits for the server to exit, *then* removes them and
writes an **audit log** to ``~/.open-omniscience-uninstall.log`` (survives a full/secure
removal). The endpoint arms a graceful shutdown (closing the DB cleanly first, so the
encrypted store does not emit teardown noise) so the server actually exits. Everything is
dependency-injected so tests never delete anything.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from src import pid_probe
from src.safety import python_envs

if TYPE_CHECKING:
    from src.safety.uninstall_links import Found

_LOG = logging.getLogger(__name__)

APP_NAME = "open-omniscience"

# Where the watcher records what it removed (and any failures). In the user's HOME so it
# survives a full/secure removal of the app folder and data dir. Stated in the UI.
AUDIT_LOG = Path.home() / ".open-omniscience-uninstall.log"

# The watcher runs after the server exits, with the SYSTEM Python (the venv is being
# removed). Stdlib only. argv: <server_pid>; stdin: <json plan> on one line. The plan carries explicit
# absolute paths + flags — the detached process computes NO paths itself (so it can only
# ever remove exactly what plan_uninstall decided in-process).
_WATCHER_SRC = r"""
import os, re, sys, json, time, shutil, datetime, stat, struct, tempfile, errno, hmac, hashlib, itertools
# Row 587: started from a file in its own private folder (never ``-c``: Windows caps a command line at 32,767 characters); the
# interpreter has read and compiled the whole file, so the file and its folder go first, before anything else is done
if os.path.basename(sys.argv[0]) == "oo_uninstall_watcher.py" and os.path.basename(os.path.dirname(sys.argv[0])).startswith(".oo-uninstall-"):
    try: os.unlink(sys.argv[0])
    except OSError: pass
    try: os.rmdir(os.path.dirname(sys.argv[0]))
    except OSError: pass
pid = int(sys.argv[1])
# Row 587: the plan (and row 519's evidence) comes over stdin as one line, never the command line, which other local processes can
# read; read once, held in memory only. A plan that cannot be read is no plan, and no plan removes nothing.
try: plan = json.loads(sys.stdin.readline() or "{}")
except Exception: plan = {}
if not isinstance(plan, dict) or not plan: sys.exit(0)
if not isinstance(plan.get("db_evidence"), dict): plan.pop("db_evidence", None)   # anything unreadable is no evidence
# Row 595 (security reads): what can fail without touching the user's files comes BEFORE the answer below, so a watcher that cannot
# do it ends without a word: the server reads silence and refuses the uninstall, and nothing was promised.
try: os.chdir(os.path.expanduser("~"))     # never sit inside a folder we may delete
except OSError: sys.exit(0)                # no folder to leave for (a home folder that is not there): nothing is done
log = []
def rec(m): log.append(datetime.datetime.now().isoformat(timespec="seconds") + "  " + m)
def write_log():   # what is not written yet: after each step, and when an error stops the watcher (row 1646: a shutdown loses no step that ended)
    lp = plan.get("audit_log")
    if lp and log:
        try:
            with open(lp, "a", encoding="utf-8", errors="backslashreplace") as fh:
                fh.write("\n".join(log) + "\n"); fh.flush()
                try: os.fsync(fh.fileno())
                except OSError: pass
        except OSError: return   # kept for the next try
        del log[:]
scrub_state = {"left": False}   # row 1646: the free-space overwrite was asked for and has not finished
def stopped_hook(t, v, tb):   # an error nothing else caught (a tree too deep for this Python, say): said, then the log written
    rec("the uninstall watcher stopped on an error (%s) before it finished: the steps after it did not run; THE ERASE MAY BE "
        "INCOMPLETE" % getattr(t, "__name__", "error"))
    if scrub_state["left"]: rec("free disk space was not overwritten, or only in part: the watcher stopped before that step ended")
    write_log()
sys.excepthook = stopped_hook
def on_its_own():   # row 595: will this process outlive the server that started it? (what is checked; the rest is a stated limit)
    if os.name != "nt":
        if pid == 1: return False             # the server is process 1 (a container's first process): its end ends every process
        try: return os.getsid(0) == os.getpid()   # its own session (start_new_session): the server's exit does not end it
        except Exception: return False
    try:   # Windows: outside any job, or in one that does not kill its processes when its last handle closes
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.GetCurrentProcess.argtypes = []
        k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        k32.IsProcessInJob.restype = wintypes.BOOL
        k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
        k32.QueryInformationJobObject.restype = wintypes.BOOL
        injob = wintypes.BOOL()
        if not k32.IsProcessInJob(k32.GetCurrentProcess(), None, ctypes.byref(injob)): return False
        if not injob.value: return True
        class _Basic(ctypes.Structure):
            _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", wintypes.DWORD), ("c", ctypes.c_size_t),
                        ("d", ctypes.c_size_t), ("e", wintypes.DWORD), ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]
        class _Ext(ctypes.Structure):
            _fields_ = [("Basic", _Basic), ("Io", ctypes.c_uint64 * 6), ("i", ctypes.c_size_t), ("j", ctypes.c_size_t),
                        ("k", ctypes.c_size_t), ("l", ctypes.c_size_t)]
        info = _Ext()
        if not k32.QueryInformationJobObject(None, 9, ctypes.byref(info), ctypes.sizeof(info), None): return False
        return not (info.Basic.LimitFlags & 0x2000)   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    except Exception: return False
if plan.get("confirm_on_its_own"):          # row 595: said once on stdout, then stdout goes nowhere
    try:
        sys.stdout.write("OO-WATCHER " + ("on-its-own" if on_its_own() else "bound") + "\n"); sys.stdout.flush()
    except Exception: pass
    try:
        _null = os.open(os.devnull, os.O_WRONLY | getattr(os, "O_BINARY", 0)); os.dup2(_null, 1); os.close(_null)
    except OSError: pass
    try: _go = sys.stdin.read(1) == "G"     # row 595: the server's "go", sent only after the answer above was "on its own"
    except Exception: _go = False
    if not _go: sys.exit(0)                 # end-of-input without it: the server failed the uninstall; nothing is erased
try: sys.stdin.close()
except Exception: pass
__PID_PROBE__
for _ in range(240):                        # wait <=120s for the server to exit, then go
    if not pid_alive(pid): break
    time.sleep(0.5)
server_gone = not pid_alive(pid)            # R802: one still running may write into the data folder after the wipe
# R734/R736 (row 334): no line of this log names a path or a process id. A path is written as its role: the data folder as <data>,
# a path inside it or the home folder as <data>/.../<file name> or <home>/.../<file name>, any other as .../<file name> (the
# same form as the diagnostics' path tokens, src/monitoring/path_tokens.py, which this process cannot import). A path it cannot
# read is written as <path withheld>, never as given.
def tok(p):
    try:
        q = os.path.normpath(os.fspath(p)); c = os.path.normcase(q)
        name = os.path.basename(q)
        parts = [x for x in q.replace("\\", "/").split("/") if x]
        if len(parts) >= 2 and parts[-2].lower() in ("home", "users", "documents and settings"):
            return "<home>"                         # a profile folder itself, whatever root holds it: its name is the user's
        for label, root in (("<data>", plan.get("wipe_data_dir")), ("<home>", os.path.expanduser("~"))):
            if not root or root == "~": continue
            r = os.path.normcase(os.path.normpath(root))
            if label == "<home>" and not os.path.basename(r.rstrip("\\/")): continue   # a home of "/" names no role
            if c == r: return label
            if c.startswith(r.rstrip("\\/") + os.sep): return label + "/.../" + name
        for i, seg in enumerate(parts[:-1]):        # inside anyone's profile folder (/home/<name>, C:\\Users\\<name>)
            if seg.lower() in ("home", "users", "documents and settings"):
                return "<home>/.../" + name
        return ".../" + name if name else "<path withheld>"
    except Exception: return "<path withheld>"
# Crypto-erase, stdlib-only + inline (this detached process cannot import src, the venv
# is gone). SQLCipher keeps its 16-byte salt in page 1 of the encrypted DB: destroy that
# page and the key is underivable, so the (possibly multi-GB) ciphertext body is noise
# and is never rewritten. Everything else under the data dir is small and fully
# overwritten. The old code capped EVERY file at the first 4 MiB, so most of a large
# corpus survived (audit OO-02).
PAGE1 = 4096; CHUNK = 8 * 1024 * 1024; RESERVE = 64 * 1024 * 1024   # R805 (c)3, the panic scrub's reserve
# The lane databases join from the plan (row 30): each is an encrypted database with its own salt page, and a whole rewrite of a
# 100 GB lane would turn the uninstall's wipe into hours. Their names come from the lane registry, in-process.
_ENC = ("open_omniscience.db", "custody_log.db", "analytics.duckdb", "analytics.duckdb.kdf", "analytics.duckdb.wal", ".oo_columnar_probe.duckdb") + tuple(plan.get("enc_names") or ())
# The -wal and the -journal are overwritten WHOLE (R708): every commit that touched page 1 left a copy of it, salt
# included, in a WAL frame or the journal far past their first 4 KiB. Only the -shm index (no page data) is head-only.
DUCK_KDF = next(n for n in _ENC if n.endswith(".kdf"))   # the columnar cache's salt sidecar, the one columnar file holding the salt (R840)
# Row 1499: the library's own file when it is outside the data folder (or where the wipe does not reach in it), as the app opened it
LIB = plan.get("library") if isinstance(plan.get("library"), dict) else {}
LIB_P = LIB.get("path"); LIB_NAMES = tuple(os.path.basename(LIB_P) + x for x in ("", "-wal", "-shm", "-journal")) if LIB_P else ()
def is_lib(p): return bool(LIB_P and LIB.get("erase")) and os.path.abspath(p) == LIB_P
def kept_lib(st_):   # R1208: the library that is not to be erased, reached by another name of the file (a hard link in the data folder)
    return bool(LIB_P) and not LIB.get("erase") and [st_.st_dev, st_.st_ino] == LIB.get("now")
def header_only(name):
    return name in _ENC or any(name == b + "-shm" for b in _ENC)
# R839 / R840 (row 438): files with another name elsewhere, each once by (device, inode). "keyed": the app's key material, a store's
# page 1 or the columnar cache's salt, overwritten all the same; "left": any other, never written, only this name removed;
# "refused": a segment of the split corpus (no record is checked here, so it is never positively the app's), not written; here its
# name goes with the folder (the walk removes the folder whole; its other name reaches the file either way) and the log says a copy
# that may hold articles and their salt was left. The link count is read by fstat on the handle about to be written, at the moment of the decision.
# R841: "key": a file under a key name with another name somewhere the app does not write its keys (every name of the app's own key
# is in keys or keys/.pending): never written, this name removed, and the log says its contents may still be readable through the other.
linked = {"keyed": set(), "left": set(), "refused": set(), "key": set(), "written": set(), "left_db": set()}   # "written": every file whose overwrite completed
SEG = re.compile(r"seg-[1-9][0-9]{0,3}\.db(-wal|-shm|-journal)?")
CHK = re.compile(r"seg-[1-9][0-9]{0,3}\.check\.db(-journal|-wal|-shm)?")   # R854: a torn segment's recovery copy, in corpus/recovery
# Row 537: what a segment's rewrite leaves beside it (segment_open.LEFTOVER_PATTERNS, which this generated script cannot import; a
# test pins the two together): a rewrite in progress and its journal, a retired segment that may be plaintext. Each holds articles.
LEFT = re.compile(r"seg-[1-9][0-9]{0,3}\.db(\.rw-[0-9a-f]{16}(-journal)?|\.old-[0-9a-f]{16})")
def key_path(p):
    try: return bool(wd) and os.path.relpath(p, wd).replace("\\", "/").startswith("keys/")
    except ValueError: return False   # row 1499: on Windows, a library on another drive than the data folder
def keyed_path(p):   # the app's own by what it is: a file of its keys folder (verified, R841), or one of its stores (page 1 holds the salt)
    # and their logs, only where the app keeps them (the data folder itself): a store name deeper down is never the app's by its name alone
    # (the main file only: a log or log index with another name is never tied to its store here, R840; security read of row 438)
    if key_path(p) or is_lib(p): return True
    return at_top(p) and os.path.basename(p) in _SQL + (DUCK_KDF,)
def at_top(p):
    return bool(wd) and os.path.dirname(os.path.abspath(p)) == os.path.abspath(wd)
def store_log(p):   # a log of one of the app's stores, where the app keeps them: one with another name may hold articles (R840)
    nm = os.path.basename(p)
    return at_top(p) and any(nm == b + x for b in _SQL for x in ("-wal", "-journal"))
def key_names(ident):   # R841: how many names the file has in keys and keys/.pending, each looked at never following a link
    n = 0
    kd = os.path.join(wd, "keys")
    for d in (kd, os.path.join(kd, ks.get("pending", ".pending") if ks else ".pending")):
        if lkind(d) != "dir": continue
        try: names = os.listdir(d)
        except OSError: continue
        for nm in names:
            try: s_ = os.lstat(os.path.join(d, nm))
            except OSError: continue
            if stat.S_ISREG(s_.st_mode) and (s_.st_dev, s_.st_ino) == ident: n += 1
    return n
def segment_path(p):
    r = os.path.relpath(p, wd).replace("\\", "/").split("/") if wd else []
    return (len(r) == 2 and r[0] == "corpus" and (SEG.fullmatch(r[1]) is not None or LEFT.fullmatch(r[1]) is not None)
            or len(r) == 3 and r[:2] == ["corpus", "recovery"] and CHK.fullmatch(r[2]) is not None)   # R854: a copy holds articles too
# R797 (row 332), the panic erase's rule (src/safety/crypto_erase.py _rewrite_fd): a whole rewrite writes only the regions that
# hold data (SEEK_DATA/SEEK_HOLE), never a hole, and stops before the drive's free space would fall under RESERVE; a stop (the
# reserve, an error) is logged as "partially overwritten" with bytes done of bytes known, never "destroyed", and the delete goes on.
# Salt pages are head-only; key files and the logs (which hold copies of the salt page) are never held to the reserve.
partials = []; held_short = []
def data_regions(fd, limit):
    sd, sh = getattr(os, "SEEK_DATA", None), getattr(os, "SEEK_HOLE", None)
    if sd is None or sh is None: return None
    out = []; off = 0
    try:
        while off < limit:
            try: start = os.lseek(fd, off, sd)
            except OSError as e:
                if e.errno == errno.ENXIO: break   # no data past off: the rest is a hole
                raise
            if start >= limit: break
            end = min(os.lseek(fd, start, sh), limit)
            if end > start: out.append((start, end))
            off = max(end, start + 1)
    except (OSError, ValueError): return None
    return out
def free_bytes(fd, where=None):   # fstatvfs, else (Windows has none) the folder's disk usage; None when neither reads
    try: st = os.fstatvfs(fd); return st.f_bavail * st.f_frsize
    except (AttributeError, OSError): pass
    if where:
        try: return shutil.disk_usage(where).free
        except OSError: pass
    return None
def write_regions(fd, limit, capped, deadline=None, where=None, zeros=False):
    try: os.fsync(fd)   # dirty data is never taken for a hole
    except OSError: pass
    regs = data_regions(fd, limit)
    if regs is None: regs = [(0, limit)] if limit > 0 else []
    known = sum(e - s for s, e in regs); w = 0; stop = None
    try:
        for s, e in regs:
            os.lseek(fd, s, os.SEEK_SET); pos = s
            while pos < e:
                if deadline is not None and time.monotonic() >= deadline: stop = "deadline"; break
                n = min(CHUNK, e - pos)
                head = pos < PAGE1
                if head: n = min(n, PAGE1 - pos)   # the first page (a salt page in an encrypted database) is never held to the reserve
                if capped and not head:   # every other chunk: the logical size may reach holes, and copy-on-write takes new blocks
                    fr = free_bytes(fd, where)
                    if fr is None or fr - n < RESERVE: stop = "disk"; break
                d = os.write(fd, bytes(n) if zeros else os.urandom(n))   # zeros: a log index (row 625)
                if d <= 0: raise OSError("nothing written")
                w += d; pos += d
            if stop: break
        os.fsync(fd)
    except OSError as ex:
        stop = stop or ("disk" if ex.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)) else "error")
    return w, known, stop
def uncapped(p):   # R797 (a): key material and the logs that hold copies of the salt page are written whole
    # every -wal/-journal, as the panic erase's step 5b: a copy's or snapshot's log anywhere in the folder can hold its salt page;
    # a sign-in token file too, as the panic erase's _track_key (final-head security read B, row 332)
    return key_path(p) or p in hf_set or os.path.basename(p).endswith(("-wal", "-journal"))
# Row 515 (R865 a): what the main database's own first 16 bytes showed through the handle that wrote it, by its (device, inode):
# "plain" (SQLite's own header: no salt, so R815's whole rewrite) or "other". Only this, with the record the app read before it
# stopped (plan "db_evidence", R820), lets the last line say "salt pages destroyed"; a name or a place never does.
SQLITE_MAGIC = b"SQLite format 3\x00"
db_seen = {}
def body_readable(fd, size):   # row 1610: a store whose first page an earlier, unfinished erase left as noise: do its other pages look like text and not like ciphertext?
    n = max(0, size // PAGE1 - 1)
    for i in sorted({1 + n * k // 16 for k in range(16)}) if n else ():
        os.lseek(fd, i * PAGE1, os.SEEK_SET); b = os.read(fd, PAGE1)
        # 4096 bytes of ciphertext hold each value about 16 times (64 or more is not chance), and a page of zeros holds nothing to read
        if len(b) == PAGE1 and b.count(0) < PAGE1 and max(b.count(v) for v in set(b)) >= 64: return True
    return False
side_plain = set()   # row 1610: the other databases (the custody log, a lane) not shown to be encrypted, by header or body: overwritten whole, never "crypto-erased"
def ev_ident():   # the main database's (device, inode) the app's evidence names, or None
    ev = plan.get("db_evidence")
    i = tuple(ev.get("ident") or ()) if isinstance(ev, dict) else ()
    return i if len(i) == 2 and all(type(x) is int for x in i) else None
def ev_binds(hd):   # Row 519 (R866 ii): the 16 bytes read through the writing handle match the app's binding (R828 form), else no claim
    ev = plan.get("db_evidence")
    try:
        key, mac = bytes.fromhex(ev["bind_key"]), bytes.fromhex(ev["mac"])
    except (TypeError, KeyError, ValueError, AttributeError): return False
    if len(key) != 32 or len(mac) != 32 or len(hd) != 16: return False
    return hmac.compare_digest(mac, hmac.new(key, hd, hashlib.sha256).digest())
def main_db(p):
    return is_lib(p) or bool(plan.get("main_db_name")) and at_top(p) and os.path.basename(p) == plan.get("main_db_name")
# Row 516 (R865 b): what is not a regular file is never opened, followed or written, and never counted as wiped: a link is removed
# as a link (its target never touched), anything else (a FIFO, a socket, a device) is left; both are counted and make the erase
# "may be incomplete". Counts only, no names (R806).
nonreg = {"link": 0, "other": 0, "left": 0}   # "other": removed with its folder, never overwritten; "left": still there
def dir_names(d, ident):   # Row 517 (R841 addendum): how many names the file has in folder d, counted through d's own handle
    if not hasattr(os, "O_DIRECTORY") or os.stat not in os.supports_dir_fd: return -1
    try: dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    except OSError: return -1
    try:
        n = 0
        for nm in os.listdir(dfd):
            try: s_ = os.stat(nm, dir_fd=dfd, follow_symlinks=False)
            except OSError: return -1   # a name that cannot be looked at: the count cannot be reconciled
            if stat.S_ISREG(s_.st_mode) and (s_.st_dev, s_.st_ino) == ident: n += 1
        return n
    except OSError: return -1
    finally: os.close(dfd)
# Row 520 (R866 iii, R783/R791): every file of the walk is looked at, opened and removed by name from its folder's handle, and that
# handle is reached from the data folder's (or the columnar store's) one name at a time with O_NOFOLLOW | O_DIRECTORY, so a folder on
# the way swapped for a link after the walk listed it is never entered: the file is not written or removed, it is counted and the
# result is "may be incomplete". Where the platform has no folder handles (Windows) the walk goes by path, as before.
DIRF = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
# Row 1289 (R1135): no removal or overwrite ever crosses a device boundary. An entry on another device than the folder being
# removed or wiped, a mount point (the system's mount table: /proc/self/mountinfo where there is one; a mount of the same disk
# shows no other device), and on Windows a junction or any other reparse point, is kept untouched with every folder that holds
# it; a link is removed as a link, never followed. An entry whose device cannot be read is kept too (fail safe). Each is named in
# the log at the end.
def _mount_points():
    out = set()
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape", newline="\n") as f_:
            for ln in f_:
                parts_ = ln.split(" ")
                if len(parts_) > 4:
                    out.add(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts_[4]))
    except OSError: pass
    out.discard("/")
    return out
MOUNTS = _mount_points()
crossed = []   # (where: app folder / venv / data / store, path, why) kept because removing it would cross a boundary
def reparse_boundary(st_):   # row 1289 (coordinator 12-23, as R779): a name-surrogate reparse point (a junction, a volume mount
    # point, a link) or one whose tag cannot be read; a cloud placeholder, a deduplicated or compressed file is an ordinary file
    if not getattr(st_, "st_file_attributes", 0) & 0x400: return False
    tag = getattr(st_, "st_reparse_tag", 0) or 0
    return not tag or bool(tag & 0x20000000)
def boundary(path, st_, dev):   # why the entry at path is kept, or None; st_ is its lstat, dev the device of the folder removed
    try:
        if st_ is None: return "unreadable"
        if stat.S_ISLNK(st_.st_mode): return None   # a link goes as a link, never followed
        if st_.st_dev != dev: return "other_device"
        if reparse_boundary(st_): return "reparse_point"
        if MOUNTS and (os.path.abspath(path) in MOUNTS or os.path.realpath(path) in MOUNTS): return "mount_point"
        return None
    except Exception: return "unreadable"   # noqa: BLE001 - fail safe: kept
def _wiped_here(path):   # "is": path is the data folder wiped on purpose; "holds": it is or holds that folder or the store; or None
    a = os.path.realpath(path)   # resolved, as the planner compares them
    d_, s_ = (os.path.realpath(h) if isinstance(h, str) else None for h in (plan.get("wipe_data_dir"), plan.get("wipe_store_dir")))
    if d_ and a == d_: return "is"
    return "holds" if any(h and (h == a or h.startswith(os.path.join(a, ""))) for h in (d_, s_)) else None
def cross_keep(where, path, why):
    # row 1289: the data folder wiped on purpose says itself what went (row 524); a folder across a boundary that is the store or
    # holds the data folder or the store is named as such: those are wiped (the operator's choice), the rest of it is untouched
    w_ = _wiped_here(path) if why not in ("unreadable", "reparse_point") else None   # a junction is never entered: named as one
    if w_ == "is": return
    if w_ == "holds": why = "holds_wiped"
    if not any(c[1] == path for c in crossed): crossed.append((where, path, why))   # each named once, whichever walk met it
def held_by_crossing(p):   # p is, or is in, or holds, something kept untouched at a device boundary
    a = os.path.abspath(p)
    return any(b == a or a.startswith(os.path.join(b, "")) or b.startswith(os.path.join(a, ""))
               for b in (os.path.abspath(c[1]) for c in crossed))
def crossing(p, base):   # (the first entry from base, excluded, down to p, included, that crosses a boundary, why), or None
    try: bdev = os.stat(base).st_dev   # the folder the base leads to: a data folder linked to another drive is the operator's choice
    except OSError: return (p, "unreadable")
    a, b = os.path.abspath(p), os.path.abspath(base)
    rel = os.path.relpath(a, b)
    if rel == "." or rel == ".." or rel.startswith(".." + os.sep): return None
    cur = b
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        try: st_ = os.lstat(cur)
        except FileNotFoundError: return None
        except OSError: return (cur, "unreadable")
        why = boundary(cur, st_, bdev)
        if why: return (cur, why)
        if stat.S_ISLNK(st_.st_mode): return None   # a link on the way: never gone through (the walks refuse it)
    return None
_RM_HANDLES = (hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
               and os.unlink in os.supports_dir_fd and os.rmdir in os.supports_dir_fd and os.listdir in os.supports_fd)
_RM_DIRF = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
def _rm_fd(dfd, here, dev, where):   # empties the folder held by dfd, by handle, never across a boundary; True when emptied
    clean = True
    try: names = os.listdir(dfd)
    except OSError: return False
    for nm in names:
        q = os.path.join(here, nm)
        try: st_ = os.stat(nm, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError: continue
        except OSError: st_ = None
        why = boundary(q, st_, dev)
        if why: cross_keep(where, q, why); clean = False; continue
        if stat.S_ISDIR(st_.st_mode):
            try: cfd = os.open(nm, _RM_DIRF, dir_fd=dfd)
            except OSError: clean = False; continue
            try:
                f_ = os.fstat(cfd)
                inner = (f_.st_dev, f_.st_ino) == (st_.st_dev, st_.st_ino) and _rm_fd(cfd, q, dev, where)
            finally: os.close(cfd)
            if not inner: clean = False; continue
            try: os.rmdir(nm, dir_fd=dfd)
            except FileNotFoundError: pass
            except OSError: clean = False
        else:
            try: os.unlink(nm, dir_fd=dfd)   # a file; a link goes as a link
            except FileNotFoundError: pass
            except OSError: clean = False
    return clean
def _rm_path(p, dev, where, keep_top=False):   # the same by path, where the system has no folder handles (Windows); True when p went
    left = {p} if keep_top else set()   # folders that keep something: never removed, nor the folders holding them
    stack = [(p, False)]
    while stack:
        d, done = stack.pop()
        if done:
            if d not in left:
                try: os.rmdir(d)
                except FileNotFoundError: pass
                except OSError: left.add(d)
            if d in left and d != p: left.add(os.path.dirname(d))
            continue
        try: names = os.listdir(d)
        except OSError:
            left.add(d)
            if d != p: left.add(os.path.dirname(d))
            continue
        stack.append((d, True))
        for nm in names:
            q = os.path.join(d, nm)
            try: st_ = os.lstat(q)
            except FileNotFoundError: continue
            except OSError: st_ = None
            why = boundary(q, st_, dev)
            if why: cross_keep(where, q, why); left.add(d); continue
            if stat.S_ISDIR(st_.st_mode): stack.append((q, False)); continue
            try: os.unlink(q)
            except FileNotFoundError: pass
            except OSError:
                try: os.rmdir(q)   # a folder link on Windows goes with rmdir, never followed
                except OSError: left.add(d)
    return p not in left and not os.path.lexists(p)
def rmtree_bounded(p, where, own_top=False):   # removes the folder p (by handle where it can), never across a device boundary
    # True when it went. own_top: p is the folder the uninstall removes or wipes (the app folder, the data folder), whatever it sits
    # on; otherwise p itself is kept when it crosses from the folder holding it (a venv mounted in the app folder, say)
    try: top_ = os.lstat(p)
    except FileNotFoundError: return True
    except OSError: cross_keep(where, p, "unreadable"); return False
    if not own_top:
        try: why = boundary(p, top_, os.lstat(os.path.dirname(os.path.abspath(p))).st_dev)
        except OSError: why = "unreadable"
        if why: cross_keep(where, p, why); return False
    if not stat.S_ISDIR(top_.st_mode): return False   # only a real folder is removed here (a link to one is never followed)
    if reparse_boundary(top_):
        if own_top:   # the folder itself a junction (the operator's choice, as a link is): what it leads to is emptied, it stays
            try: _rm_path(os.path.realpath(p), os.stat(p).st_dev, where, keep_top=True)
            except OSError: pass
            return False
        cross_keep(where, p, "reparse_point"); return False
    if not _RM_HANDLES: return _rm_path(p, top_.st_dev, where)
    try: fd = os.open(p, _RM_DIRF)
    except OSError: return False
    try:
        f_ = os.fstat(fd)
        if (f_.st_dev, f_.st_ino) != (top_.st_dev, top_.st_ino): return False   # another folder there now: never removed
        try: emptied = _rm_fd(fd, p, top_.st_dev, where)
        except (RecursionError, MemoryError, OSError): emptied = False   # too deep to walk, or a read error: left, never a stop
    except OSError: return False   # never stops the watcher before what comes after (the data wipe)
    finally: os.close(fd)
    if emptied:
        try: os.rmdir(p)
        except FileNotFoundError: pass
        except OSError: return False
    return emptied and not os.path.lexists(p)
# The walk removes by hand through folder handles (os.unlink and os.rmdir with dir_fd, os.listdir of a handle), never through
# shutil.rmtree's dir_fd, which Python 3.9 and 3.10 lack: the system Python of macOS and of Ubuntu 22.04 walks by handle too, and
# the walk goes by path only where the system has no folder handles at all (Windows).
BY_HANDLE = (hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
             and os.unlink in os.supports_dir_fd and os.rmdir in os.supports_dir_fd and os.mkdir in os.supports_dir_fd
             and os.listdir in os.supports_fd)
bases = {}   # a base folder (the data folder, the columnar store) -> its handle, opened once, never through a link
parent_links = {"n": 0}
base_changed = set()   # row 521 (g): a data folder or store that is not the folder the app planned for
rm_failed = {"n": 0}   # names the walk could not remove (never "wiped"): the result is "may be incomplete"
class ParentLink(Exception): pass
def base_of(p):
    a = os.path.abspath(p)
    for b in (wd, plan.get("wipe_store_dir"), LIB.get("folder") if LIB.get("erase") else None):
        if not b: continue
        ab = os.path.abspath(b)
        if a == ab or not a.startswith(ab.rstrip(os.sep) + os.sep): continue
        if ab not in bases:
            # the folder the plan named, as it resolves now (a data folder set up as a link to another drive is the operator's
            # choice), opened by its real path and checked to be the very folder the name leads to; if it cannot be, nothing
            # under it is reached by path instead: each file is counted as not reached (security reads of row 520)
            try:
                bfd = os.open(os.path.realpath(ab), DIRF)
                try:
                    bst = os.fstat(bfd)
                    same = os.path.samestat(bst, os.stat(ab))
                    # row 521 (g): the folder the app planned for (device and inode, as it resolved then): another folder
                    # under its name now is never followed, and nothing under it is touched
                    want = (plan.get("base_idents") or {}).get(b)
                    if same and (want == "absent" or (isinstance(want, list) and len(want) == 2
                                                       and [bst.st_dev, bst.st_ino] != want)):
                        same = False; base_changed.add(ab)
                        if want == "absent": appeared.add(ab)
                except OSError: same = False
                if not same: os.close(bfd); bfd = None
            except OSError: bfd = None
            bases[ab] = bfd
        return ab, bases[ab]
    return None, None
def planned_elsewhere(b):   # row 521 (g): the folder under this name now is not the one the app planned for (either walk)
    pins = plan.get("base_idents") or {}
    want = pins.get(b)
    if b in pins and want is None: base_changed.add(os.path.abspath(b)); unpinned.add(os.path.abspath(b)); return True
    if want == "absent":   # not there when the uninstall started: whatever is under the name now was put there after
        if not os.path.lexists(b): return False
        base_changed.add(os.path.abspath(b)); appeared.add(os.path.abspath(b)); return True
    if not (isinstance(want, list) and len(want) == 2): return False
    try: st_ = os.stat(b)
    except OSError: return False
    if [st_.st_dev, st_.st_ino] == want: return False
    base_changed.add(os.path.abspath(b)); return True
said_changed = set()
def say_changed(b):
    if os.path.abspath(b) not in said_changed: said_changed.add(os.path.abspath(b)); rec(changed_line(b))
unpinned = set()
appeared = set()
def changed_line(b):
    if os.path.abspath(b) in appeared:
        return ("%s was not there when the uninstall started, so the folder under its name now is not one the uninstall was planned "
                "for: nothing in it was overwritten or removed; THE ERASE MAY BE INCOMPLETE" % tok(b))
    if os.path.abspath(b) in unpinned:
        return ("%s could not be looked at when the uninstall started, so it is not known to be the folder the uninstall was planned "
                "for: nothing in it was overwritten or removed; THE ERASE MAY BE INCOMPLETE" % tok(b))
    return ("%s is not the folder the uninstall was planned for (another folder is under its name now): nothing in the folder now under its "
            "name was overwritten or removed; THE ERASE MAY BE INCOMPLETE" % tok(b))
def remove_base(d):   # row 521 (g): the data folder itself, removed only while its name still leads to the folder held
    a = os.path.abspath(d)
    if held_back(d): return
    if planned_elsewhere(d): say_changed(d); return   # looked at again right before: never another folder
    if not BY_HANDLE: rmtree_bounded(d, "data", own_top=True); return   # the path walk, as its log line says (never across a device boundary)
    ab, bfd = base_of(os.path.join(a, "_"))   # opens the held handle if nothing under it was reached yet
    if bfd is None: return
    real = os.path.realpath(a)
    try: pfd = os.open(os.path.dirname(real), DIRF)
    except OSError: rm_failed["n"] += 1; return
    try:
        try: st_ = os.stat(os.path.basename(real), dir_fd=pfd, follow_symlinks=False)
        except FileNotFoundError: return
        f_ = os.fstat(bfd)
        if (st_.st_dev, st_.st_ino) != (f_.st_dev, f_.st_ino):
            base_changed.add(a); say_changed(d); return
        dir_pins.setdefault(a, (f_.st_dev, f_.st_ino))
        try: emptied = rm_tree_fd(bfd, a)
        except (RecursionError, MemoryError): rm_failed["n"] += 1; emptied = False   # a tree too deep to walk: left, counted
        if emptied and not os.path.islink(a):   # a data folder set up as a link: its target is emptied, the link kept
            try: os.rmdir(os.path.basename(real), dir_fd=pfd)
            except FileNotFoundError: pass
            except OSError: rm_failed["n"] += 1
    finally: os.close(pfd)
def held_back(d):   # a base whose handle could not be held, or that changed after planning: nothing under it is removed by path
    a = os.path.abspath(d)
    if a in base_changed: return True
    return BY_HANDLE and a in bases and bases[a] is None
def at(p):   # (folder handle, name) for p, the handle the caller closes; None: no handle here (go by path); ParentLink: a link on the way
    if not BY_HANDLE: return None
    ab, bfd = base_of(p)
    if ab is None: return None   # outside both folders: as before
    if bfd is None: raise ParentLink()   # its folder could not be held: never reached by path instead
    parts = os.path.relpath(os.path.abspath(p), ab).split(os.sep)
    cur = os.dup(bfd); here = ab
    try:
        for part in parts[:-1]:
            try: nxt = os.open(part, DIRF, dir_fd=cur)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)): raise ParentLink() from None
                raise
            os.close(cur); cur = nxt; here = os.path.join(here, part)
            # row 521: a folder the walk listed is the folder it listed: another real folder put in its place is never entered
            pin = dir_pins.get(here)
            if pin is not None:
                f_ = os.fstat(cur)
                if (f_.st_dev, f_.st_ino) != pin: raise ParentLink()
        return cur, parts[-1]
    except BaseException:
        os.close(cur); raise
def lstat_at(p):
    h = at(p)
    if h is None: return os.lstat(p)
    try: return os.stat(h[1], dir_fd=h[0], follow_symlinks=False)
    finally: os.close(h[0])
def open_at(p, flags, mode=0o600):
    h = at(p)
    if h is None: return os.open(p, flags, mode)
    try: return os.open(h[1], flags, mode, dir_fd=h[0])
    finally: os.close(h[0])
opened = {}   # row 521 (e): path -> (device, inode) of the file overwrite() looked at under it
replaced_at = set()   # row 521: names whose file was replaced after the walk looked at it (counted once, in replaced)
dir_pins = {}   # row 521: folder path -> (device, inode) as the walk listed it
replaced = {"n": 0}   # row 521: a name that held another file by the time it was to be removed: that file was left
tree_left = {"n": 0}   # row 521: items a removal by handle found that the walk never looked at: left
def pin_dir(d):
    try:
        st_ = lstat_at(d)
        if stat.S_ISDIR(st_.st_mode): dir_pins.setdefault(os.path.abspath(d), (st_.st_dev, st_.st_ino))
    except (OSError, ParentLink): pass
def rm(p):   # removes the name p, never through a link on the way; True when it went
    try:
        h = at(p)
        if h is None: os.remove(p); return True
        try:
            want = opened.get(os.path.abspath(p))
            if want is not None:
                # row 521 (e): a folder on the way swapped for another real folder between the overwrite and this removal would
                # make this name another file: it is never removed, and counted as not reached
                s_ = os.stat(h[1], dir_fd=h[0], follow_symlinks=False)
                if (s_.st_dev, s_.st_ino) != want: replaced["n"] += 1; replaced_at.add(os.path.abspath(p)); return False
            os.unlink(h[1], dir_fd=h[0]); opened.pop(os.path.abspath(p), None); return True
        finally: os.close(h[0])
    except ParentLink: parent_links["n"] += 1; return False
    except FileNotFoundError: return False   # gone already: nothing of it left to remove, and not counted as wiped here
    except OSError: rm_failed["n"] += 1; return False
def lib_link(p):   # row 1499: a link to the library, which is erased where it is or named as left, below: never "its target was not touched"
    return bool(LIB_P) and os.path.islink(p) and os.path.realpath(p) == LIB_P
def rmdir_at(p):   # removes the empty folder p by its parent's handle; True when it went (row 521: key and shaped folders)
    try:
        h = at(p)
        if h is None: os.rmdir(p); return True
        try: os.rmdir(h[1], dir_fd=h[0]); return True
        finally: os.close(h[0])
    except ParentLink: parent_links["n"] += 1; return False
    except OSError: return False   # not empty, gone, or not a folder: what is left is measured by the caller
def rm_tree_fd(dfd, here):   # row 521: empties the folder held by dfd of what the walk knew; True when nothing was left
    clean = True
    try: names = os.listdir(dfd); dev = os.fstat(dfd).st_dev
    except OSError: rm_failed["n"] += 1; return False
    for nm in names:
        child = os.path.join(here, nm)
        try: st_ = os.stat(nm, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError: continue
        except OSError: rm_failed["n"] += 1; clean = False; continue
        why = boundary(child, st_, dev)   # row 1289: never across a device boundary
        if why: cross_keep("data", child, why); clean = False; continue
        ident = (st_.st_dev, st_.st_ino)
        if stat.S_ISDIR(st_.st_mode):
            if dir_pins.get(child) != ident: tree_left["n"] += 1; clean = False; continue   # a folder the walk never listed
            try: cfd = os.open(nm, DIRF, dir_fd=dfd)
            except OSError: rm_failed["n"] += 1; clean = False; continue
            try:
                f_ = os.fstat(cfd)
                inner = (f_.st_dev, f_.st_ino) == ident and rm_tree_fd(cfd, child)
            finally: os.close(cfd)
            if not inner: clean = False; continue
            try: os.rmdir(nm, dir_fd=dfd)
            except OSError: rm_failed["n"] += 1; clean = False
        elif child in replaced_at: clean = False   # counted once already, as replaced: never removed
        elif stat.S_ISREG(st_.st_mode) and opened.get(child) != ident:
            # a file the walk never looked at under this name (put there after, even on a freed inode number): never removed
            tree_left["n"] += 1; clean = False
        else:   # a file the walk looked at, a link (removed as a link) or another kind (removed with the folder, row 516)
            try: os.unlink(nm, dir_fd=dfd)
            except FileNotFoundError: pass
            except OSError: rm_failed["n"] += 1; clean = False
    return clean
def rmtree_at(p):
    c_ = crossing(p, wd) if wd else None   # row 1289: never across a device boundary, wherever below the data folder it is
    if c_:
        if c_[1] == "unreadable": unreached(c_[0])
        else: cross_keep("data", c_[0], c_[1])
        return
    try:
        h = at(p)
        if h is None:
            rmtree_bounded(p, "data", own_top=True)   # row 1289 (p itself checked above, from the data folder down): never across a device boundary (what is kept is named, not counted as failed)
            if os.path.lexists(p) and not any(c[1] == p or c[1].startswith(os.path.join(p, "")) for c in crossed): rm_failed["n"] += 1
            return
        try:
            st_ = os.stat(h[1], dir_fd=h[0], follow_symlinks=False)
            if not stat.S_ISDIR(st_.st_mode):
                # a link is removed as a link; any other item only when it is the very one the walk looked at under this name
                if stat.S_ISLNK(st_.st_mode) or opened.get(os.path.abspath(p)) == (st_.st_dev, st_.st_ino):
                    os.unlink(h[1], dir_fd=h[0])
                else: tree_left["n"] += 1
                return
            if dir_pins.get(os.path.abspath(p)) not in (None, (st_.st_dev, st_.st_ino)): raise ParentLink()
            if os.path.abspath(p) not in dir_pins: tree_left["n"] += 1; return   # never listed by the walk: left
            cfd = os.open(h[1], DIRF, dir_fd=h[0])
            try:
                f_ = os.fstat(cfd)
                if (f_.st_dev, f_.st_ino) != (st_.st_dev, st_.st_ino): raise ParentLink()
                emptied = rm_tree_fd(cfd, os.path.abspath(p))
            finally: os.close(cfd)
            if emptied:
                try: os.rmdir(h[1], dir_fd=h[0])
                except FileNotFoundError: pass
                except OSError: rm_failed["n"] += 1
        finally: os.close(h[0])
    except ParentLink: parent_links["n"] += 1
    except FileNotFoundError: pass
    except (OSError, TypeError, RecursionError, MemoryError): rm_failed["n"] += 1   # a tree too deep to walk is left and counted
def overwrite(p, head_only, keyed=False, own_dir=None):   # True once every byte it was to write is written and synced (R798: nothing else is "destroyed")
    # "left" / "refused": another name holds the file and it is not the app's own by what it is (R839/R840): never written
    # "link" / "other" (row 516): not a regular file, never opened or written; "elsewhere" (row 517): a salt file outside the data
    # folder with a name outside own_dir, never written
    pend = None
    try:
        try: st = lstat_at(p)
        except ParentLink: return "parent"                             # row 520: a folder on the way is a link: never entered
        except FileNotFoundError:
            # gone already: nothing left to overwrite -- unless the name is still there by path, when the held folder and the
            # folder the name leads to have parted: never reached (security reads of row 520)
            if BY_HANDLE and base_of(p)[0] is not None and os.path.lexists(p): return "parent"
            return True
        except OSError: unreached(p); return False                     # could not be looked at: never counted as handled
        opened[os.path.abspath(p)] = (st.st_dev, st.st_ino)   # row 521 (e): the file judged here is the only one rm() removes
        if stat.S_ISLNK(st.st_mode): return "link"   # a link is never written through: removed as a link by the caller
        if not stat.S_ISREG(st.st_mode): return "other"   # a FIFO, a socket, a device, a junction: never opened
        try: fd = open_at(p, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                     | getattr(os, "O_BINARY", 0))
        except ParentLink: return "parent"
        try: fs = os.fstat(fd)
        except OSError: os.close(fd); return False
        if not stat.S_ISREG(fs.st_mode): os.close(fd); return "other"
        if (fs.st_dev, fs.st_ino) != (st.st_dev, st.st_ino): os.close(fd); return False   # another file swapped in after the look: never written, not counted
        if kept_lib(fs): os.close(fd); linked["left"].add((fs.st_dev, fs.st_ino)); return "left"   # never written: only this name goes
        plain = False
        if head_only and (is_lib(p) or sqlite_kind(os.path.basename(p)) == "head"):   # R815 (row 515): a plaintext store has no salt page to destroy
            try:
                os.lseek(fd, 0, os.SEEK_SET); hd = os.read(fd, 16); os.lseek(fd, 0, os.SEEK_SET)
            except OSError: os.close(fd); return False
            plain = hd == SQLITE_MAGIC
            if plain: head_only = False   # rewritten whole, as the panic erase does (R815)
            if main_db(p):   # the 16 bytes are only compared here, never kept (R828)
                db_seen[(fs.st_dev, fs.st_ino)] = "plain" if plain else (("bound" if ev_binds(hd) else "other") if len(hd) == 16 else "short")
            if not plain and not main_db(p) and os.path.basename(p) != "open_omniscience.db":   # row 1610: a separate store's body says it, never a header alone
                try:
                    try: head_only = not body_readable(fd, fs.st_size)
                    finally: os.lseek(fd, 0, os.SEEK_SET)
                except OSError: pass   # unread: taken for an encrypted one, as before
            if not head_only and not main_db(p): side_plain.add((fs.st_dev, fs.st_ino))
        if fs.st_nlink != 1:   # R810 (1): a count that cannot be read (0) counts as more than one
            ident = (fs.st_dev, fs.st_ino)
            if plain: keyed = False   # no salt page: nothing makes it the app's own whatever its other name (R840)
            # Row 518 (R866 i): the main database with another name is the app's own only when the app's evidence names this very
            # file (its device and inode, and its 16 bytes under the binding); else nothing is written through the name, and it
            # is said as a copy that may hold articles and its salt
            if keyed and main_db(p) and not (ident == ev_ident() and db_seen.get(ident) == "bound"):
                os.close(fd); linked["refused"].add(ident); return "refused"
            if keyed and own_dir is not None:   # row 517 (R865 c): every name of the salt file in its own folder, or no write
                on = dir_names(own_dir, ident)
                try: same = os.fstat(fd).st_nlink == fs.st_nlink
                except OSError: same = False
                if on < 1 or on != fs.st_nlink or not same:
                    os.close(fd); return "elsewhere"
            if not keyed:
                os.close(fd)
                if segment_path(p) or store_log(p): linked["refused"].add(ident); return "refused"
                if main_db(p) and plain: linked["left_db"].add(ident)   # row 521 (f): said with its reason
                linked["left"].add(ident); return "left"
            kn = key_names(ident) if key_path(p) else 0
            if key_path(p) and (kn < 1 or kn != fs.st_nlink):   # R841: a name elsewhere, or a count of 0: not shown to be this installation's key
                os.close(fd); linked["key"].add(ident); return "key"
            pend = ident   # said as overwritten all the same only once it is (Opus read of row 438)
        n = fs.st_size
        if pend is not None and own_dir is not None:   # row 517: a name added since the count means no write (security read)
            try: again = os.fstat(fd).st_nlink
            except OSError: again = -1
            if again != fs.st_nlink: os.close(fd); return "elsewhere"
        if not head_only:
            try: w, known, stop = write_regions(fd, n, not uncapped(p), where=os.path.dirname(p), zeros=os.path.basename(p).endswith("-shm"))
            finally: os.close(fd)
            if stop:   # never said as overwritten, and the delete goes on
                # a key file's other names were all counted in its keys folder (R841) and are erased in the same walk: never said as "left"
                if w <= 0: return False                           # nothing written: "not overwritten", counted once
                partials.append((w, known))
                rec("partially overwritten %s (%d of %d bytes; stopped: %s)" % (tok(p), w, known, stop))
                return "partial"                                  # counted under partials only, never also as not overwritten
        else:
            limit = min(n, PAGE1)
            # row 625: a log index (-shm) is zeroed, never randomised: a random header reads as a frame count that grows the mapped
            # file toward 32 GiB for a program still on it (the panic erase's rule)
            zeros = os.path.basename(p).endswith("-shm")
            with os.fdopen(fd, "r+b", buffering=0) as f:
                f.seek(0); w = 0   # row 1610: a body look that failed part-way left the position elsewhere
                while w < limit:
                    c = bytes(min(CHUNK, limit - w)) if zeros else os.urandom(min(CHUNK, limit - w)); f.write(c); w += len(c)
                f.flush(); os.fsync(f.fileno())
        linked["written"].add((fs.st_dev, fs.st_ino))   # overwritten after all (through another of its names): never counted as left
        if pend is not None: linked["keyed"].add(pend)
        return True
    except (OSError, ValueError):   # ValueError: a path on another drive than the data folder (Windows relpath)
        if pend is not None: linked["left"].add(pend)   # its write failed: its other name may still hold it
        return False
# R798: every folder a walk of the wipe could not list (it then checked none of the files in it); one is enough for "may be
# incomplete", and the log gives their count and each as its role (tok), never "DB salt pages destroyed".
unlisted_dirs = []
def unlisted(e):
    if not isinstance(e, FileNotFoundError): unlisted_dirs.append(getattr(e, "filename", None))   # gone mid-walk: nothing in it
def unreached(p): unlisted_dirs.append(os.path.dirname(p))   # its folder could be listed, not searched (mode r--)
def there(p):   # never following a link; one that cannot be looked at is there, and named when it is reached (R798)
    try: os.lstat(p); return True
    except (FileNotFoundError, NotADirectoryError): return False
    except OSError: return True
# R792 (part B): ANOTHER process holding the database (a second copy of the app, a database tool) keeps the unlinked files alive
# and can go on committing into them, salt included -- measured on this watcher: a process writing in a loop through it kept
# the salt in 5 runs of 5. Never waited on and never signalled: a descriptor is kept on each SQLite file of an encrypted
# database before it is overwritten and unlinked; once the walk is over, SQLite's lock bytes are taken in one non-blocking
# attempt (only then: closing any descriptor this process has on the file drops its locks), one F_GETLK asks whether another
# process holds a lock (its id is never read), and while one does the kept files are rewritten every STEP s for at most BOUND s,
# each up to its size when kept plus GROWTH. The audit log then says whether another program still had the database open, or
# that it could not be checked (always so on Windows, where an open file cannot be found from here). No path, no process id.
try:
    import fcntl
except ImportError:
    fcntl = None
LAYOUT = "hhqqi" if sys.platform.startswith("linux") else ("qqihh" if sys.platform == "darwin" else None)
BOUND = 2.0; STEP = 0.1; GROWTH = 256 * 1024 * 1024; MAX_KEPT = 64
_SQL = tuple(n for n in _ENC if "duckdb" not in n)
kept = []; held_stat = {"missed": 0, "seen": 0, "ever": False, "unknown": False}
def sqlite_kind(name):
    for b in _SQL:
        if name == b: return "head"
        if name in (b + "-wal", b + "-journal"): return "whole"
        if name == b + "-shm": return "shm"
    return None
def keep(p, kind):
    held_stat["seen"] += 1
    if os.name != "posix": return               # an open descriptor would make the unlink fail there
    if len(kept) >= MAX_KEPT: held_stat["missed"] += 1; return   # a bounded number of descriptors; the rest is "could not check"
    try:   # row 516: what is not a regular file is never opened (a FIFO or a device at a store's name holds no database)
        if not stat.S_ISREG(lstat_at(p).st_mode): held_stat["seen"] -= 1; return
    except ParentLink: held_stat["seen"] -= 1; return   # row 520: never reached through a link; overwrite() counts it
    except OSError: pass
    try: fd = open_at(p, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                      | getattr(os, "O_BINARY", 0))
    except ParentLink: held_stat["seen"] -= 1; return
    except FileNotFoundError: return
    except OSError: held_stat["missed"] += 1; return
    try:
        st = os.fstat(fd)
        regular = stat.S_ISREG(st.st_mode)
    except OSError:
        regular = False
    if not regular:
        os.close(fd); held_stat["missed"] += 1; return
    if kept_lib(st) or st.st_nlink != 1 and not keyed_path(p):   # R839 (security read of row 438): another name holds it; the late rewrite never reaches it
        os.close(fd); return
    if st.st_nlink != 1 and main_db(p):   # row 518: the main database with another name is kept only when the evidence names it
        try: hd = os.read(fd, 16) if os.lseek(fd, 0, os.SEEK_SET) == 0 else b""
        except OSError: hd = b""
        if (st.st_dev, st.st_ino) != ev_ident() or not ev_binds(hd): os.close(fd); return
    kept.append((fd, kind, st.st_size + GROWTH))
def flock(kind, start, length):
    if LAYOUT == "hhqqi": return struct.pack(LAYOUT, kind, 0, start, length, 0)
    return struct.pack(LAYOUT, start, length, 0, kind, 0)
def holder(fd):
    if fcntl is None or LAYOUT is None: return None
    try: got = fcntl.fcntl(fd, fcntl.F_GETLK, flock(fcntl.F_WRLCK, 0, 0))
    except (OSError, ValueError): return None
    return struct.unpack(LAYOUT, got[:struct.calcsize(LAYOUT)])[0 if LAYOUT == "hhqqi" else 3] != fcntl.F_UNLCK
def holder_state():
    if os.name != "posix" or fcntl is None or LAYOUT is None: return "unknown"
    unknown = held_stat["missed"] > 0
    if not kept: return "unknown"                # nothing was probed, so nothing was checked
    for fd, _k, _c in kept:
        h = holder(fd)
        if h: held_stat["ever"] = True; return "held"
        unknown = unknown or h is None
    if unknown: held_stat["unknown"] = True   # never cleared by a later probe that saw nothing (R796, the panic copy too)
    return "unknown" if unknown else "none"
def rewrite_kept(deadline):
    # the salt-bearing heads first, so a long log cannot use the whole bound before a main file's first page is reached
    for fd, kind, cap in sorted(kept, key=lambda e: e[1] == "whole"):
        try:
            size = min(os.fstat(fd).st_size, cap)
            if kind == "whole":   # a log: only what holds data, never a hole, never held to the reserve (R797)
                _w, _k, stop = write_regions(fd, size, False, deadline)
                if stop == "deadline": return   # the bound ended this pass, as the panic erase's late pass: never counted short
                if stop:   # the result says "may be incomplete"; never counted again as a file (it was in the walk)
                    held_short.append(1)
                    rec("partially overwritten a held file (%d of %d bytes; stopped: %s)" % (_w, _k, stop))
                continue
            limit = min(size, PAGE1)
            os.lseek(fd, 0, os.SEEK_SET); w = 0
            while w < limit:
                if time.monotonic() >= deadline: break
                n = min(CHUNK, limit - w)
                w += os.write(fd, bytes(n) if kind == "shm" else os.urandom(n))   # a log index's head is zeroed, never randomised
            os.fsync(fd)
            if time.monotonic() >= deadline: return
        except OSError: pass
def check_other_holders():
    if fcntl is not None and LAYOUT is not None:
        for fd, kind, _c in kept:
            if kind in ("head", "shm"):
                start, length = (0x40000000, 512) if kind == "head" else (120, 9)
                try: fcntl.fcntl(fd, fcntl.F_SETLK, flock(fcntl.F_WRLCK, start, length))
                except (OSError, ValueError): pass
    state = holder_state()
    if state == "held":
        deadline = time.monotonic() + BOUND
        while True:
            rewrite_kept(deadline)
            if time.monotonic() >= deadline: break
            time.sleep(STEP)
            if holder_state() != "held": break
    rewrite_kept(time.monotonic() + BOUND)   # always, whatever was found: what a holder committed before it let go, or unseen
    state = holder_state()
    if held_stat["ever"]: state = "held"     # a program seen holding it during the erase may have written behind the rewrite
    elif held_stat.get("unknown"): state = "unknown"
    if state == "held":
        rec("THE ERASE MAY BE INCOMPLETE: another program had the database open during the erase, and it may have "
            "written the database's key material back to the disk. Close that program or restart the computer; overwriting the "
            "disk's free space after that may reach what it wrote, but not reliably on SSDs or copy-on-write file systems.")
    elif state == "unknown":
        rec("The erase could not check whether another program had the database open (it never can on Windows). If one did, "
            "the erase may be incomplete: close such a program or restart the computer.")
    else:
        rec("Checked: no other program was seen holding the database when the erase ended (a program that had it open "
            "without holding a lock on it at that moment, or one on another computer through a network share, cannot be seen).")
    for fd, _k, _c in kept:
        try: os.close(fd)
        except OSError: pass
    kept.clear()
rec("uninstall watcher start")
for f in plan.get("files", []):
    try: os.remove(f); rec("removed launcher " + tok(f))
    except OSError as e: rec("launcher kept " + tok(f) + " (" + (e.strerror or type(e).__name__) + ")")   # str(e) names the path
wd = plan.get("wipe_data_dir")
# R711: a data folder the app does not own (a home folder, a drive root...) is never walked whole or removed. The plan then
# carries the app's own NAMES (decided in-process, src/safety/data_scope.py, its common names such as "models" left out),
# matched against the folder's top level when the wipe runs, so a file the app wrote while it shut down is reached too, plus
# the app's key files by path; everything else stays, and the audit log gives only its COUNT (the names are the operator's).
only = plan.get("app_only")
def linkish(p):   # a symlink, or a Windows junction (os.walk enters those); any reparse point on a Python without isjunction
    try:
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode): return True
        if hasattr(os.path, "isjunction"): return os.path.isjunction(p)
        if not getattr(st, "st_file_attributes", 0) & 0x400: return False
        if getattr(st, "st_reparse_tag", None) != 0xA0000003: unreached(p)   # a reparse point it cannot tell: never entered, named
        return True
    except FileNotFoundError: return True    # gone: nothing to enter
    except OSError: unreached(p); return True   # could not be looked at: never entered, and named (R798)
def ours(nm):
    for c in dict.fromkeys((nm, re.sub(only["strip"], "", nm))):
        if c and (c in only["names"] or c.startswith(tuple(only["prefixes"])) or c.endswith(tuple(only["suffixes"]))): return True
    return False
# R806 (2): in a folder of the app's own, ``keys`` is the app's by its CONTENT (the plan's ``keys_spec``, from
# src/safety/data_scope.py): a real folder holding only the names the app writes there. Anything else (an entry the app does not
# write, a link) makes it foreign: only the app's key files in it go, the rest stays, and so does the data folder, said as KEPT.
ks = plan.get("keys_spec") or {}
def lkind(p):
    try: st = os.lstat(p)
    except FileNotFoundError: return "absent"
    except OSError: return "unlisted"
    if stat.S_ISLNK(st.st_mode): return "link"
    if stat.S_ISDIR(st.st_mode):
        # Row 525: os.path.isjunction is Python 3.12+, and this runs on the system Python (3.9 on every Mac, 3.10 on Ubuntu
        # 22.04). Without it the reparse-point attribute is read (none on POSIX): a missing function is never "link".
        if hasattr(os.path, "isjunction"):
            try: return "link" if os.path.isjunction(p) else "dir"
            except OSError: return "unlisted"
        # a junction is the mount-point reparse tag; any other reparse point (a cloud placeholder, a deduplicated folder) is
        # one this Python cannot tell: "could not check", never "link" or "dir" on a guess
        if not getattr(st, "st_file_attributes", 0) & 0x400: return "dir"
        return "link" if getattr(st, "st_reparse_tag", None) == 0xA0000003 else "unlisted"
    return "file" if stat.S_ISREG(st.st_mode) else "other"
def keys_state(kd):
    k = lkind(kd)
    if k in ("absent", "unlisted"): return k
    if k != "dir": return "foreign"
    try: names = os.listdir(kd)
    except FileNotFoundError: return "absent"
    except OSError: return "unlisted"
    for nm in names:
        if nm == ks.get("pending"):
            if lkind(os.path.join(kd, nm)) != "dir": return "foreign"
            try: inner = os.listdir(os.path.join(kd, nm))
            except OSError: return "unlisted"
            for n in inner:
                if not re.fullmatch(ks.get("pending_re", "(?!)"), n) or lkind(os.path.join(kd, nm, n)) != "file": return "foreign"
        elif nm not in ks.get("names", ()) or lkind(os.path.join(kd, nm)) != "file": return "foreign"
    return "app"
# Row 378 (R836, R837): the shaped folders (the plan's ``shaped_spec``, from src/safety/data_scope.py SHAPED_DIRS) are never
# walked or removed whole: only their first-level entries that fit one of the app's shapes go, a folder with a second-level rule
# only while it holds nothing else at its own first level; anything else (a link, a name that fits no shape) is left and
# counted, never followed, never named, and a folder that still holds such items stays, and the data folder with it.
sh = plan.get("shaped_spec") or {}
def second_ok(p, shape):   # True, False, or None: it or an entry of it could not be looked at ("could not check", R798)
    sec = shape.get("second")
    if not sec: return True
    try: kinds = [(n, lkind(os.path.join(p, n))) for n in os.listdir(p)]
    except OSError: return None
    if any(k == "unlisted" for _n, k in kinds): return None
    return all(n in sec["dirs"] and k == "dir" or n in sec["files"] and k == "file" for n, k in kinds)
def shape_of(folder, n, k):
    if k not in ("file", "dir"): return None   # a link, a junction or anything else is never matched by shape
    for s_ in sh.get(folder, ()):
        if s_["kind"] == k and re.fullmatch(s_["re"], n, re.ASCII): return s_
    return None
def shaped(folder):   # (the app's entries in it, how many entries are left, state)
    p = os.path.join(wd, folder)
    k = lkind(p)
    if k == "unlisted": unlisted_dirs.append(p)
    if k != "dir": return [], 0, k
    try: names = sorted(os.listdir(p))
    except FileNotFoundError: return [], 0, "absent"
    except OSError: unlisted_dirs.append(p); return [], 0, "unlisted"   # the folder, never an entry's name (R806)
    mine = []; n_left = 0; unchecked = False
    for n in names:
        q = os.path.join(p, n); kk = lkind(q)
        s_ = shape_of(folder, n, kk)
        ok = True if s_ is None else second_ok(q, s_)
        if kk == "unlisted" or ok is None: unchecked = True; continue   # "could not check" (R798): never taken, counted or named
        if s_ is None or not ok: n_left += 1; continue
        mine.append(q)
    if unchecked: unlisted_dirs.append(p)
    return mine, n_left, "partial" if unchecked else "dir"
def variant(nm):   # a shaped folder's name with an ending the app strips (wiki_dumps.tmp): never the app's in a shared folder
    c = re.sub(only["strip"], "", nm) if only else nm
    for suf in (only or {}).get("suffixes", ()):
        if c.endswith(suf):
            c = c[:-len(suf)]
            if suf == ".oopart": c = re.sub(r"\.[0-9a-f]{8}\Z", "", c)   # row 733: a copy's own temp, <name>.<8 hex>.oopart
    return c != nm and c in sh
def shaped_roots():
    out = []
    for f in sh:
        out += shaped(f)[0]
    return out
def shaped_dir(nm): return nm in sh and lkind(os.path.join(wd, nm)) == "dir"
# Row 378 (coordinator's ruling amending R837): Hugging Face's sign-in token files, credentials, go first with the key material.
# In a data folder the app owns they are taken by their exact names whatever else the Hugging Face home holds; in one it does not
# own, only in a home that fits the rule. A token file seen and left, or not overwritten and removed, is said in the log.
hf_left = []
hf_set = set()   # every token file hf_tokens() handed out: never held to the reserve (uncapped)
def hf_tokens():
    out = []
    for f in ("models", "cache"):
        home = os.path.join(wd, f, "huggingface")
        if lkind(os.path.join(wd, f)) != "dir" or lkind(home) != "dir": continue   # never through a link
        present = [os.path.join(home, n) for n in plan.get("hf_token_files") or () if lkind(os.path.join(home, n)) == "file"]
        if not present: continue
        s_ = shape_of(f, "huggingface", "dir")
        if s_ is None or (only and second_ok(home, s_) is not True): hf_left.append(f + "/huggingface"); continue
        out += present
    hf_set.update(out)
    return out
kstate = keys_state(os.path.join(wd, "keys")) if (wd and not only and ks) else "absent"
keys_foreign = kstate in ("foreign", "unlisted")
keys_link = bool(wd) and lkind(os.path.join(wd, "keys")) == "link"   # never followed; the app's keys may be where it points
def app_keys(kd):   # R806/R807 (3): the app's key files in keys by their EXACT names, and its private copies by their one name
    mine = []
    if lkind(kd) == "dir":   # a link or a junction is never entered
        # one that cannot be looked at is taken too: the wipe then names it as not overwritten (R798), never passes it over
        mine = [os.path.join(kd, n) for n in ks.get("names", ()) if lkind(os.path.join(kd, n)) in ("file", "unlisted")]
        pd = os.path.join(kd, ks.get("pending", ".pending"))
        if lkind(pd) == "dir":
            try: mine += [os.path.join(pd, n) for n in sorted(os.listdir(pd))
                          if re.fullmatch(ks.get("pending_re", "(?!)"), n) and lkind(os.path.join(pd, n)) in ("file", "unlisted")]
            except OSError as e: unlisted(e)
    return mine
def not_apps(kd):   # how many entries of keys the app did not write (a count only, never a name); None when it cannot be listed
    if lkind(kd) != "dir": return 1
    try: names = os.listdir(kd)
    except OSError: return None
    n = 0
    for nm in names:
        if nm == ks.get("pending", ".pending") and lkind(os.path.join(kd, nm)) == "dir":
            try: n += sum(1 for x in os.listdir(os.path.join(kd, nm))
                          if not (re.fullmatch(ks.get("pending_re", "(?!)"), x) and lkind(os.path.join(kd, nm, x)) == "file"))
            except OSError: return None
        elif nm not in ks.get("names", ()) or lkind(os.path.join(kd, nm)) != "file": n += 1
    return n
# Row 1623 (R1236): the whole copy of the library that migrate-countries keeps in backups/pre-country-form-<time>/ of the data folder:
# the files the app found there when it made the plan (``kept_copies``, src/safety/data_scope.py). In a folder the app does not own only
# those go, then the folders they leave empty; elsewhere they go with the data folder. Yielded, so nothing in ``backups`` is
# looked at before everything else, the keys first, is done.
kc = [os.path.join(wd, *n.split("/")) for n in plan.get("kept_copies") or ()] if wd else []
def kept_files():
    if not only: return
    for q in kc:
        if any(lkind(d) != "dir" for d in (os.path.dirname(os.path.dirname(q)), os.path.dirname(q))) or lkind(q) not in ("file", "unlisted"): continue
        if q.endswith(".partial"):   # a stop between its two names leaves one file under both: this second one goes
            try: twin = os.path.samestat(os.lstat(q), os.lstat(q[:-8]))
            except OSError: twin = False
            if twin and rm(q): continue
        yield q
def roots():
    if not only and keys_foreign:
        try: tops = [os.path.join(wd, nm) for nm in sorted(os.listdir(wd)) if nm != "keys" and not shaped_dir(nm)]
        except FileNotFoundError: tops = []
        except OSError as e: unlisted(e); tops = []
        return app_keys(os.path.join(wd, "keys")) + hf_tokens() + tops + shaped_roots()   # the app's key material first
    if not only: return hf_tokens() + [wd] + shaped_roots()
    try: tops = [os.path.join(wd, nm) for nm in sorted(os.listdir(wd)) if ours(nm) and not shaped_dir(nm) and not variant(nm)]
    except FileNotFoundError: tops = []
    except OSError as e: unlisted(e); tops = []
    return app_keys(os.path.join(wd, "keys")) + hf_tokens() + tops + shaped_roots()   # R807 (3): in shared scope too, exact names only, never a suffix
# Row 1646: the free-space overwrite is the LAST step, once every file has gone, so it also covers the space of what was erased after
# the data folder (a library or a columnar store kept elsewhere on the same drive). The data folder is usually gone by then, so
# the folders that can hold the overwrite's file are named here, before anything is erased, each with its identity: the data
# folder, then each folder above it on the same drive, the nearest first (R805 (c), as the panic erase's scrub).
passes = plan.get("passes") if plan.get("passes") in (1, 3, 8) and wd else None
scrub_state["left"] = bool(passes)
scrub_at = []; erased_on = []   # (device, what was erased on it after the data folder)
def dev_of(p):
    try: return os.stat(p).st_dev
    except OSError: return None
if passes:
    try:
        up_ = os.path.realpath(wd); top_ = os.stat(up_).st_dev
        while True:
            s_ = os.lstat(up_)
            if s_.st_dev != top_ or not stat.S_ISDIR(s_.st_mode): break
            scrub_at.append((up_, (s_.st_dev, s_.st_ino)))
            if os.path.dirname(up_) == up_: break
            up_ = os.path.dirname(up_)
    except OSError: pass
if wd or plan.get("wipe_store_dir") or LIB.get("erase"):
    rec("the erase starts: a line is written here as each step ends; if no later line says that the watcher is done, "
        "it was interrupted, and what no line names as erased may still be there")
    write_log()
wd_was_there = os.path.isdir(wd or "")
store_was_there = os.path.isdir(plan.get("wipe_store_dir") or "")   # row 1391: before a data folder it may be in goes whole
if wd and not os.path.isdir(wd) and there(wd):
    rec("could not check the data folder %s: THE ERASE MAY BE INCOMPLETE" % tok(wd))   # there, but not a folder it can look at
elif wd and not os.path.isdir(wd):   # row 1391: it was there when the uninstall was asked for; never passed over in silence
    rec("the data folder %s was not there when the erase ran: nothing in it was overwritten or removed; THE ERASE MAY BE INCOMPLETE" % tok(wd))
if kstate == "unlisted":
    unlisted(OSError(13, "could not list the keys folder", os.path.join(wd, "keys")))
if wd and os.path.isdir(wd) and planned_elsewhere(wd):
    say_changed(wd)
elif wd and os.path.isdir(wd):
    seen = wiped = not_overwritten = 0
    all_roots = roots()
    touched = set()
    for top in itertools.chain(all_roots, kept_files()):
        rel = os.path.relpath(top, wd).replace("\\", "/").split("/") if top != wd else []
        if len(rel) >= 2 and rel[0] in sh and lkind(os.path.join(wd, rel[0])) != "dir": continue   # its folder is no longer a folder (a link on the way): left
        if len(rel) == 3 and rel[0] in sh and lkind(os.path.join(wd, rel[0], rel[1])) != "dir": continue
        if len(rel) == 2 and rel[0] in sh:
            touched.add(rel[0])
            kk = lkind(top)
            if kk in ("file", "dir", "other") and shape_of(rel[0], rel[1], kk) is None: continue   # no longer what it was judged
        if len(rel) == 3 and rel[0] in sh and lkind(top) != "file": continue   # a token file no longer a file (or a link on the way): left
        if top != wd:   # row 1289: anything from the data folder down to it on another device, a mount point or a reparse point
            in_wd = os.path.relpath(os.path.abspath(top), os.path.abspath(wd)).split(os.sep)[0] != ".."
            c_ = crossing(top, wd if in_wd else os.path.dirname(os.path.abspath(top)))
            if c_ and c_[1] == "unreadable": unreached(c_[0]); continue   # could not be looked at: never written or removed, named (R798)
            if c_: cross_keep("data", c_[0], c_[1]); continue
        if top != wd and (linkish(top) or not os.path.isdir(top)):
            k = sqlite_kind(os.path.basename(top))
            if k and linkish(top): held_stat["seen"] += 1; held_stat["missed"] += 1   # a linked store file is never followed
            elif k: keep(top, k)
            seen += 1
            done = overwrite(top, header_only(os.path.basename(top)), keyed_path(top))
            if done is False: not_overwritten += 1
            if done == "parent": parent_links["n"] += 1; continue   # row 520: never written, never removed through the link
            if done == "link" and lib_link(top): rm(top); continue
            if done in ("link", "other"):   # row 516: never "wiped"; a link goes as a link, anything else stays
                nonreg["left" if done == "other" and only else done] += 1   # at the top of a broad folder nothing removes it
                if done == "link": rm(top)
                continue
            if rm(top): wiped += 1
            continue
        s2 = shape_of(rel[0], rel[1], "dir") if len(rel) == 2 and rel[0] in sh else None
        if s2 is not None and second_ok(top, s2) is not True: continue   # row 378 (R837): no longer only what its rule allows: left
        if top != wd and linkish(top): continue   # swapped for a link after the look: never walked through
        try: top_dev = os.stat(wd if os.path.relpath(os.path.abspath(top), os.path.abspath(wd)).split(os.sep)[0] != ".." else top).st_dev
        except OSError: top_dev = None   # the data folder's device: everything walked below it is compared with it
        def over(q):   # row 1289: why q is kept untouched (another device, a mount point, a reparse point), or None
            try: return boundary(q, os.lstat(q), top_dev) if top_dev is not None else "unreadable"
            except FileNotFoundError: return None
            except OSError: unreached(q); return "unreached"   # could not be looked at: never written or removed, named (R798)
        for root, dirs, names in os.walk(top, onerror=unlisted):
            pin_dir(root)   # row 521: what was listed here is what later removals here may take
            for d, why_ in [(d, over(os.path.join(root, d))) for d in list(dirs)]:
                if why_:
                    if why_ != "unreached": cross_keep("data", os.path.join(root, d), why_)
                    dirs.remove(d)
            # row 378: a shaped folder is never walked whole from the data folder (its app entries are roots of their own)
            nonreg["link"] += sum(1 for d in dirs if linkish(os.path.join(root, d)))   # row 516: removed with the folder, never followed
            dirs[:] = [d for d in dirs if not linkish(os.path.join(root, d)) and not (top == wd and root == wd and d in sh)]
            for nm in names:
                fp = os.path.join(root, nm)
                why_ = over(fp)
                if why_:   # row 1289: a file mounted here is never written or removed
                    if why_ != "unreached": cross_keep("data", fp, why_)
                    continue
                seen += 1
                k = sqlite_kind(nm)
                if k and os.path.islink(fp): held_stat["seen"] += 1; held_stat["missed"] += 1
                elif k: keep(fp, k)
                done = overwrite(fp, header_only(nm), keyed_path(fp))
                if done is False: not_overwritten += 1
                if done == "parent": parent_links["n"] += 1; continue   # row 520: never written, never removed through the link
                if done == "link" and lib_link(fp): rm(fp); continue
                if done in ("link", "other"):   # row 516: never "wiped"; a link goes as a link, anything else stays
                    nonreg[done] += 1
                    if done == "link": rm(fp)
                    continue
                if rm(fp): wiped += 1
        if top != wd and (s2 is None or second_ok(top, s2) is True): rmtree_at(top)
    if held_stat["seen"]:
        try: check_other_holders()
        except Exception:                     # never let the check stop the rest of the wipe or the audit log
            rec("The erase could not check whether another program had the database open. If one did, the erase may be "
                "incomplete: close such a program or restart the computer.")
            for fd, _k, _c in kept:
                try: os.close(fd)
                except OSError: pass
    # Row 378: each shaped folder emptied of the app's entries goes (only an empty one), each one still there is measured again
    shaped_kept = {}
    for f in sh:
        if lkind(os.path.join(wd, f)) != "dir": continue
        if not only or f in touched:   # in a folder the app does not own, never an operator's own empty folder it took nothing from
            if rmdir_at(os.path.join(wd, f)): continue
        m_, l_, st_ = shaped(f)
        if st_ not in ("dir", "unlisted", "partial"): continue
        if only and f not in touched and not (l_ or m_ or st_ != "dir"): continue
        shaped_kept[f] = (l_, sum(1 for e_ in m_ if not held_by_crossing(e_)), st_)   # row 1289: one kept untouched is named, never "could not be removed"
    for f in ("models", "cache"):   # a token file the early pass took that is still there (its overwrite or removal failed)
        home = os.path.join(wd, f, "huggingface")
        if lkind(home) == "dir" and any(lkind(os.path.join(home, n)) == "file" for n in plan.get("hf_token_files") or ()):
            hf_left.append(f + "/huggingface")
    if hf_left:
        rec("a Hugging Face sign-in token may remain in %s of %s: it can be revoked in the Hugging Face account; "
            "THE ERASE MAY BE INCOMPLETE" % (", ".join(sorted(set(hf_left))), tok(wd)))
    wr = linked["written"]
    lk = {"keyed": len(linked["keyed"]), "refused": len(linked["refused"] - linked["keyed"] - wr),
          "key": len(linked["key"] - linked["keyed"] - wr), "left": len(linked["left"] - linked["keyed"] - linked["refused"] - linked["key"] - wr)}
    if lk["key"]:
        rec("files under the app's key names in %s also had another name elsewhere on the disk and could not be shown to be this "
            "installation's own keys, so they were not overwritten, only removed: their contents may still be readable through that "
            "other name (count: %d): THE ERASE IS NOT COMPLETE" % (tok(wd), lk["key"]))
    if lk["refused"]:
        rec("copies that may hold articles and the salt of their key were left in %s, because they also had another name elsewhere "
            "on the disk and could not be shown to be the app's own (count: %d): THE ERASE IS NOT COMPLETE" % (tok(wd), lk["refused"]))
    left_db = len(linked["left_db"] - linked["keyed"] - linked["refused"] - linked["key"] - wr)
    if left_db:   # row 521 (f): "left", with the reason beside it
        rec("left the main database of %s under its other name: it is stored unencrypted and also had another name elsewhere on the "
            "disk, so it was not overwritten; its articles remain readable under that other name "
            "(count: %d): THE ERASE IS NOT COMPLETE" % (tok(wd), left_db))
        lk["left"] = max(0, lk["left"] - left_db)
    if lk["left"]:
        rec("files of %s that also had another name elsewhere on the disk were not overwritten, only removed: their contents may "
            "remain under that other name (count: %d): THE ERASE IS NOT COMPLETE" % (tok(wd), lk["left"]))
    if lk["keyed"]:
        rec("files of the app's own in %s also had another name elsewhere on the disk and were overwritten all the same (count: %d)"
            % (tok(wd), lk["keyed"]))
    def shaped_note():
        n_ = sum(v[0] for v in shaped_kept.values())
        if n_:
            rec("left items in the app's %s folders of %s, because the app did not create them or wrote them under an older name "
                "(count: %d): THE ERASE OF THE DATA FOLDER IS NOT COMPLETE"
                % (", ".join(f for f, v in shaped_kept.items() if v[0]), tok(wd), n_))
        if any(v[1] for v in shaped_kept.values()):
            rec("some of the app's own entries in its %s folders of %s could not be removed; THE ERASE MAY BE INCOMPLETE"
                % (", ".join(f for f, v in shaped_kept.items() if v[1]), tok(wd)))
    kd = os.path.join(wd, "keys")
    keep_names = set(shaped_kept)
    if only:
        for d in (os.path.join(kd, ks.get("pending", ".pending")), kd):
            if lkind(d) == "dir": rmdir_at(d)   # only when empty: what is left in it is not the app's
        for d in dict.fromkeys(os.path.dirname(q) for q in kc): rmdir_at(d)   # row 1623: each only when empty, then the one they were in
        if kc: rmdir_at(os.path.dirname(os.path.dirname(kc[0])))
        try: left = len([nm for nm in os.listdir(wd) if nm not in keep_names])
        except OSError: left = -1
        rec("wiped the app's own files in %s, a folder it does not own (%s), and left the folder and %d other entries"
            % (tok(wd), only.get("reason"), left))
        shaped_note()
    elif keys_foreign or shaped_kept:
        if keys_foreign:
            for d in (kd, os.path.join(kd, ks.get("pending", ".pending"))):   # row 1289: what in keys sits across a boundary is named
                if lkind(d) != "dir": continue
                for here, dirs_, files_ in os.walk(d):   # never follows a link; stops at the first boundary on each branch
                    for nm in list(dirs_) + files_:
                        c_ = crossing(os.path.join(here, nm), wd)
                        if c_:
                            if nm in dirs_: dirs_.remove(nm)
                            if c_[1] != "unreadable": cross_keep("data", c_[0], c_[1])
            for d in (os.path.join(kd, ks.get("pending", ".pending")), kd):
                if lkind(d) == "dir": rmdir_at(d)   # only when empty: what is left in it is not the app's
            if lkind(kd) != "absent": keep_names.add("keys")
        if not keep_names:
            remove_base(wd)   # nothing of the operator's was left after all
        else:
            try: tops_ = sorted(os.listdir(wd))
            except OSError as e: unlisted(e); tops_ = []
            for nm in tops_:
                if nm in keep_names: continue
                q = os.path.join(wd, nm)
                if any(c[1] == q for c in crossed): continue   # row 1289: kept untouched, and named so
                k_ = lkind(q)
                if k_ == "dir": rmtree_at(q); continue
                if k_ == "link" or os.path.abspath(q) in opened: rm(q)   # a link is removed, never followed; a file only when the
                else: tree_left["n"] += 1                                  # walk looked at it (rm checks it is still that one)
            if "keys" in keep_names:
                left = not_apps(kd)
                # row 1289: a keys folder kept at a device boundary keeps the app's key files in it too: never said to be wiped
                wiped_ = ("the app's own files in it were wiped" if not held_by_crossing(kd)
                          and not any(lkind(p) != "absent" for p in app_keys(kd))
                          else "not every one of the app's own files in it was wiped (named below)")
                if left is None:
                    rec("kept the data folder %s because its keys folder could not be checked; %s" % (tok(wd), wiped_))
                else:
                    rec("kept the data folder %s because it holds items the app did not create (count: %d) (in its keys folder); %s"
                        % (tok(wd), left, wiped_))
            shaped_note()
    else:
        # a data folder whose handle could not be held had nothing under it written; its files are not removed by path either,
        # so they are what the log says, "not overwritten or removed" (security reads of rows 520 and 521)
        remove_base(wd)
    removed_now = not only and not there(wd)   # R802: measured right after the wipe's own removal
    kc_left = [tok(wd) + "/" + os.path.relpath(q, wd).replace("\\", "/") for q in kc if lkind(q) != "absent"]
    # behind a link: by its real place, as this log writes one (its own folder and name); asked again only when that is in the data folder
    # and on its drive
    kc_left += [tok(os.path.dirname(q)) + "/" + os.path.basename(q) for q, away in plan.get("kept_linked") or () if away or not (os.path.join(q, "").startswith(os.path.join(os.path.realpath(wd), "")) and lkind(q) == "absent")]
    for q in kc_left[:20]:   # row 1623: named with its place
        rec("not erased, still at %s: a copy of the library that migrate-countries made; THE ERASE IS NOT COMPLETE" % q)
    unlisted_dirs.extend(plan.get("kept_unchecked") or ())
    gone = list(dict.fromkeys(unlisted_dirs))
    if gone:
        rec("could not check %d folder(s) it could not list: %s" % (len(gone), ", ".join(tok(d) for d in gone)))
    if not server_gone:
        rec("the app had not stopped after two minutes, so the wipe went ahead while it may still have been writing")
    # R802 (5): measured after the wipe's last write, and said truthfully: a data folder removed whole that is there again was written to after.
    back = removed_now and there(wd)
    # R806: kept on purpose (for keys alone) is never "could not be removed"; anything else left at its top is, and is said so
    try: rest = [nm for nm in os.listdir(wd) if nm not in keep_names] if (keep_names and there(wd)) else []
    except OSError: rest = [None]
    kept = not only and not removed_now and not (keep_names and there(wd) and not rest)
    # row 1289: a data folder that is itself a link or a junction (the operator's choice) is kept as a link once what it leads to
    # was emptied: said so, never "could not be removed"
    link_kept = False
    isj_ = getattr(os.path, "isjunction", None)
    if kept and (os.path.islink(wd) or bool(isj_ and isj_(wd))):
        try: link_kept = not os.listdir(wd)
        except OSError: link_kept = False
        if link_kept: kept = False
    # the app's own key files or private copies still there (an unlink that failed), and a .pending link never entered
    keys_left = [p for p in app_keys(os.path.join(wd, "keys")) if lkind(p) != "absent"]
    pending_link = lkind(os.path.join(wd, "keys", ks.get("pending", ".pending"))) == "link"
    if pending_link:
        rec("the private-copy folder in the keys folder of %s is a link, which the wipe never follows: copies of the app's keys "
            "may be where it points; THE ERASE MAY BE INCOMPLETE" % tok(wd))
    if not ks and lkind(os.path.join(wd, "keys")) != "absent":
        rec("could not check the keys folder of %s: the wipe was given no list of the app's key files; THE ERASE MAY BE "
            "INCOMPLETE" % tok(wd))
        keys_left.append("spec")
    elif keys_left:
        rec("%d of the app's own key files in %s could not be removed or were not reached; THE ERASE MAY BE INCOMPLETE"
            % (len(keys_left), tok(wd)))
    if keys_link:
        rec("the keys folder of %s is a link, which the wipe never follows: the app's key files may be where it points and were not "
            "wiped; THE ERASE MAY BE INCOMPLETE" % tok(wd))
    if back:
        rec("THE ERASE MAY BE INCOMPLETE: the data folder %s existed again after the wipe had removed it, so something recreated "
            "it afterwards. Restart the computer, then remove that folder." % tok(wd))
    elif link_kept:
        rec("the data folder %s is a link or a junction: what it leads to was emptied, and the link itself is kept" % tok(wd))
    elif kept and any(c[0] == "data" for c in crossed):
        rec("the data folder %s itself stays: it holds what was kept untouched (named below)" % tok(wd))
    elif kept:
        rec("the data folder %s itself could not be removed, so something may be left in it: check it and remove it by hand" % tok(wd))
    if partials:
        rec("THE ERASE MAY BE INCOMPLETE: some files were only partially overwritten before they were deleted (files: %d; %d of %d "
            "bytes): the rewrite stopped to keep free disk space, or on an error" % (len(partials), sum(x[0] for x in partials),
                                                                                    sum(x[1] for x in partials)))
    if nonreg["link"]:
        rec("link removed, its target was not touched: %d link(s) in %s were removed as links and never followed, so what they "
            "pointed to is still there; THE ERASE MAY BE INCOMPLETE" % (nonreg["link"], tok(wd)))
    if os.path.abspath(wd) in base_changed: say_changed(wd)
    if not BY_HANDLE:   # said, never assumed (security reads of row 520): the handle walk needs folder handles by name
        rec("the wipe of %s went by path, not by folder handle (this system or its Python cannot remove a folder by handle): a "
            "folder swapped for a link while it ran would have been followed" % tok(wd))
    if parent_links["n"]:
        rec("%d item(s) in %s were not reached because a folder on the way had become a link, which the wipe never follows, or "
            "could not be held open: they were not overwritten or removed; THE ERASE MAY BE INCOMPLETE" % (parent_links["n"], tok(wd)))
    if replaced["n"]:
        rec("%d name(s) in %s held another file by the time they were to be removed: that file was left, never removed; THE ERASE "
            "MAY BE INCOMPLETE" % (replaced["n"], tok(wd)))
    if tree_left["n"]:
        rec("%d item(s) in %s appeared after the wipe had looked at their folder, or were never listed by it: they were left, never "
            "removed; THE ERASE MAY BE INCOMPLETE" % (tree_left["n"], tok(wd)))
    if rm_failed["n"]:
        rec("%d item(s) in %s could not be removed after the wipe reached them; THE ERASE MAY BE INCOMPLETE" % (rm_failed["n"], tok(wd)))
    if nonreg["left"]:   # at the top of a folder the app does not own: never removed (R865 b)
        rec("left %d item(s) in %s that are not regular files (never opened or written); THE ERASE MAY BE INCOMPLETE"
            % (nonreg["left"], tok(wd)))
    if nonreg["other"]:   # inside a folder the erase removes, its removal takes the name too: removed, never overwritten (R865 b)
        rec("removed with the folder, not overwritten: %d item(s) in %s that are not regular files (never opened or written); "
            "THE ERASE MAY BE INCOMPLETE" % (nonreg["other"], tok(wd)))
    if gone or kc_left or not_overwritten or partials or held_short or back or kept or keys_link or keys_left or pending_link or shaped_kept or hf_left or lk["left"] or lk["refused"] or lk["key"] or nonreg["link"] or nonreg["other"] or nonreg["left"] or parent_links["n"] or rm_failed["n"] or replaced["n"] or tree_left["n"] or left_db or base_changed or any(c[0] == "data" for c in crossed) or not server_gone:
        rec("wiped data %s (%d/%d files, %d not overwritten; THE ERASE MAY BE INCOMPLETE)"
            % (tok(wd), wiped, seen, not_overwritten))
    else:
        # Row 515 (R865 a): "salt pages destroyed" only under R820's evidence: the record the app read names this very file (its
        # device and inode, plan "db_evidence") AND the handle that overwrote it read a header that is not SQLite's. SQLite's
        # own header: "overwritten" (R815, rewritten whole). Anything else (no evidence, another file, not reached): undetermined.
        ev_id = ev_ident()
        seen_ = {i: v for i, v in db_seen.items() if i in linked["written"]}
        if ev_id is not None and seen_.get(ev_id) == "bound" and len(seen_) == 1:   # row 519: identity AND the 16-byte binding
            what = "crypto-erase: DB salt pages destroyed"
        elif seen_ and all(v == "plain" for v in seen_.values()):
            what = "overwritten"
        else:
            what = "overwritten; encryption could not be determined"
        n_side = len(side_plain & linked["written"])
        if n_side: what += "; %d other database(s) were not shown to be encrypted: overwritten in full, not crypto-erased" % n_side   # row 1610
        rec("wiped data %s (%d/%d files, %s)" % (tok(wd), wiped, seen, what))
write_log()
# DuckDB analytics cache can live outside the data dir (OO_COLUMNAR_DIR). Only present in
# the plan when it actually differs from wd -- head-wipe the two known files there (never
# rmtree an externally-configured directory we don't otherwise own).
sd = plan.get("wipe_store_dir")
if sd and not store_was_there:   # row 1391
    rec("the columnar store's folder %s was not there when the erase ran: nothing in it was overwritten or removed; THE ERASE MAY BE INCOMPLETE" % tok(sd))
elif sd and os.path.isdir(sd) and planned_elsewhere(sd):
    say_changed(sd)
elif sd and os.path.isdir(sd):
    erased_on.append((dev_of(sd), "columnar store"))
    sd_wiped = sd_failed = sd_linked = sd_elsewhere = sd_keyed = sd_parent = sd_gone = 0; sd_nonreg = {"link": 0, "other": 0}
    def sd_ident(p):
        try: s_ = lstat_at(p); return (s_.st_dev, s_.st_ino)
        except (OSError, ParentLink): return None
    for nm in ("analytics.duckdb", "analytics.duckdb.kdf", "analytics.duckdb.wal", ".oo_columnar_probe.duckdb"):
        fp = os.path.join(sd, nm)
        try: why_ = boundary(fp, os.lstat(fp), os.stat(sd).st_dev)   # the store's folder, followed if it is a link   # row 1289: a file mounted here is never written or removed
        except FileNotFoundError: why_ = None
        except OSError: why_ = "unreadable"
        if why_: cross_keep("store", fp, why_); sd_failed += 1; continue
        if there(fp):
            # only the salt sidecar is written whatever its other name (R840), and only when every name of it is in this folder,
            # counted through the folder's handle (row 517, R865 c / R841 addendum)
            r = overwrite(fp, True, nm == DUCK_KDF, own_dir=sd if nm == DUCK_KDF else None)
            # Row 499 (R861 e): only True is overwritten. "left"/"refused"/"key"/"elsewhere" were never written (another name holds
            # the file, and it keeps the data once this name is removed); "partial" stopped part way. None of them is "wiped".
            if r == "elsewhere": sd_elsewhere += 1
            elif r in ("left", "refused", "key"): sd_linked += 1
            elif r == "parent": sd_parent += 1; continue   # row 521: not reached (its folder changed): never written or removed
            elif r in ("link", "other"):   # row 516: never "wiped"; a link goes as a link, anything else stays
                sd_nonreg[r] += 1
                if r == "link" and rm(fp): sd_gone += 1   # a name removed, never counted "wiped"
                continue
            elif r is not True: sd_failed += 1
            if r is True and nm == DUCK_KDF and sd_ident(fp) in linked["keyed"]: sd_keyed += 1
            if rm(fp): sd_wiped += 1
            elif r is True: sd_failed += 1   # overwritten, but its name is still there: never "wiped" (security reads of row 520)
    if sd_keyed:
        rec("the columnar store %s: the salt file of the app's own also had another name in its folder and was overwritten all the "
            "same (count: %d)" % (tok(sd), sd_keyed))
    if sd_elsewhere:
        rec("the columnar store %s: may be incomplete: another name for this file exists (count: %d); its salt file was not "
            "overwritten, only this name removed: THE ERASE MAY BE INCOMPLETE" % (tok(sd), sd_elsewhere))
    if sd_nonreg["link"]:
        rec("link removed, its target was not touched: %d link(s) in the columnar store %s; THE ERASE MAY BE INCOMPLETE"
            % (sd_nonreg["link"], tok(sd)))
    if sd_nonreg["other"]:
        rec("left %d item(s) in the columnar store %s that are not regular files (never opened or written); THE ERASE MAY BE "
            "INCOMPLETE" % (sd_nonreg["other"], tok(sd)))
    if os.path.abspath(sd) in base_changed: say_changed(sd)
    if sd_parent:
        rec("%d file(s) in the columnar store %s were not reached because a folder on the way changed, or could not be held open: "
            "they were not overwritten or removed; THE ERASE MAY BE INCOMPLETE" % (sd_parent, tok(sd)))
    sd_bad = sd_failed + sd_linked + sd_elsewhere + sd_nonreg["link"] + sd_nonreg["other"] + sd_parent
    rec("%s columnar store %s (%d files, header-only%s)" % (
        ("removed" if sd_wiped or sd_gone else "left") if sd_bad else "wiped", tok(sd), sd_wiped,
        ("; %d not overwritten%s" % (sd_bad, " (%d held by another name, which still holds its data), THE ERASE IS NOT COMPLETE"
                                       % sd_linked if sd_linked else ", THE ERASE MAY BE INCOMPLETE"))
        if sd_bad else ""))
write_log()
# Row 1499: the library outside the data folder, only while it is still the very file the app had open: its first page (or the
# whole of an unencrypted one), then its logs. R1208: a file whose overwrite failed is kept, and when that is the library itself its
# logs are too; the log says for each file "erased" or "not erased", where, and why. The rest of its folder is never touched.
LIB_WHY = {"left": "it also has another name elsewhere on the disk", "refused": "it also has another name elsewhere on the disk",
           "key": "it also has another name elsewhere on the disk", "elsewhere": "it also has another name elsewhere on the disk",
           "link": "it is a link", "other": "it is not a regular file", "parent": "a folder on the way to it changed",
           "partial": "it could be overwritten only in part"}
def lib_file(p, why): rec("erased: %s" % tok(p) if why is None else "not erased, still at %s: %s" % (tok(p), why))
def lib_left(why):
    rec("left the library file %s: %s; THE ERASE MAY BE INCOMPLETE" % (tok(LIB_P), why))
    if plan.get("wipe_asked"):
        for nm in LIB_NAMES:
            if there(os.path.join(os.path.dirname(LIB_P), nm)): lib_file(os.path.join(os.path.dirname(LIB_P), nm), why)
if LIB_P and LIB.get("erase"):
    lib_d = LIB["folder"]
    try: lib_st = lstat_at(LIB_P)
    except FileNotFoundError: lib_st = None
    except (OSError, ParentLink): lib_st = False
    if not os.path.isdir(lib_d) or lib_st is None: lib_left("it was not there when the erase ran, so nothing was overwritten")
    elif planned_elsewhere(lib_d): lib_left("the folder under that name now is not the one it was in when the uninstall started")
    elif lib_st is False: lib_left("it could not be looked at")
    elif [lib_st.st_dev, lib_st.st_ino] != LIB.get("ident") or not stat.S_ISREG(lib_st.st_mode):
        lib_left("the file under that name now is not the one the app had open")
    else:
        erased_on.append((lib_st.st_dev, "library file"))
        lib_id = (lib_st.st_dev, lib_st.st_ino); lib_n = lib_ok = lib_gone = 0; lib_why = None; lib_said = []
        cut, short, moved_, unrm = len(partials), len(held_short), replaced["n"], rm_failed["n"] + parent_links["n"]
        held_stat.update(missed=0, seen=0, ever=False, unknown=False); kept = []   # keep()'s list: the name was used for a flag above
        for nm, kind in zip(LIB_NAMES, ("head", "whole", "shm", "whole")):
            fp = os.path.join(lib_d, nm)
            if not there(fp): continue
            lib_n += 1
            if lib_why: lib_said.append((fp, "the library file it belongs to was kept")); continue
            keep(fp, kind)
            r = overwrite(fp, kind == "shm" or kind == "head" and LIB.get("form") != "plain", kind == "head" and LIB.get("form") != "plain")
            why = None if r is True else LIB_WHY.get(r, "it could not be overwritten")
            lib_ok += r is True
            if r is True:
                if rm(fp): lib_gone += 1
                if there(fp): why = "it was overwritten, but its name could not be removed"
            if kind == "head" and r is not True: lib_why = why
            lib_said.append((fp, why))
        try: check_other_holders()
        except Exception:
            held_stat["unknown"] = True; rec("The erase could not check whether another program had the library open.")
            for fd, _k, _c in kept:   # an open descriptor would keep the erased file's space from the overwrite below
                try: os.close(fd)
                except OSError: pass
        for fp, why in lib_said: lib_file(fp, why)
        if any(why == LIB_WHY["left"] for _fp, why in lib_said):
            rec("the library file %s, or a log of it, also has another name elsewhere on the disk, so it was neither overwritten nor "
                "removed: its articles can still be read under both names: THE ERASE IS NOT COMPLETE" % tok(LIB_P))
        lib_seen = db_seen.get(lib_id)
        if (lib_ok != lib_n or lib_gone != lib_n or len(partials) != cut or len(held_short) != short or replaced["n"] != moved_
                or rm_failed["n"] + parent_links["n"] != unrm or held_stat["ever"] or not server_gone):
            rec("%s (%d of %d files overwritten, %d removed); THE ERASE MAY BE INCOMPLETE" % (
                "erased the library file %s and its logs only in part" % tok(LIB_P) if lib_ok or lib_gone else
                "did not erase the library file %s or its logs" % tok(LIB_P), lib_ok, lib_n, lib_gone))
        else:
            rec("erased the library file %s, outside the data folder (%d of %d files, %s)" % (tok(LIB_P), lib_ok, lib_n,
                "overwritten" if LIB.get("form") == "plain" or lib_seen == "plain"
                else "crypto-erase: DB salt page destroyed" if lib_seen == "bound" and ev_ident() == lib_id
                else "overwritten; encryption could not be determined"))
elif LIB_P and plan.get("wipe_asked"):
    lib_left("the box for erasing it was not ticked, so it was not erased" if LIB.get("why") == "not_ticked" else
             "it also has another name elsewhere on the disk, so it was not erased" if LIB.get("why") == "other_name" else
             "it was not found, or could not be looked at, when the uninstall started, so nothing was erased" if LIB.get("why") == "not_found" else
             "the app could not confirm that it is the library it had open, so it was not erased")
elif LIB.get("why") and plan.get("wipe_asked"):
    rec(("the library is on a database server, not in a file on this computer: this uninstall did not erase it"
         if LIB.get("why") == "not_local" else "the app could not find out where its library file is, so if it is outside the data "
         "folder it was not erased") + "; THE ERASE IS NOT COMPLETE")
for d in LIB.get("unchecked") or () if plan.get("wipe_asked") else ():   # row 1623
    rec("could not look into %s for a copy of the library that migrate-countries may have made; THE ERASE MAY BE INCOMPLETE" % tok(d))
if LIB.get("copies"):
    rec("copies of the library that the app made beside it were %s (count: %d): %s%s%s"
        % ("not erased" if plan.get("wipe_asked") else "kept", len(LIB["copies"]),
           ", ".join(tok(c[0]) for c in LIB["copies"][:20]), ", ..." if len(LIB["copies"]) > 20 else "",
           "; THE ERASE IS NOT COMPLETE" if plan.get("wipe_asked") else ""))
    if plan.get("wipe_asked"):
        for c in LIB["copies"][:20]: lib_file(c[0], "it is a copy of the library, which the uninstall never erases")
write_log()
af = plan.get("app_folder")
# Row 524 (R867): a data folder or columnar store inside the app folder (a source checkout keeps its data in <repo>/data) is
# never removed with it. The plan names each with the identity it had then. Whether it is inside is decided by identity (each
# folder above it looked at until the app folder's own is met), never by spelling, which a case-insensitive disk or a link
# can make differ. The rest of the app folder is removed by folder handle, one entry at a time: a folder with a kept identity
# is never entered wherever it is found, and the folders holding it stay. When it cannot be established whether a kept folder
# is inside (it cannot be looked at, or it is not the folder planned), or this system has no folder handles, the app folder is
# not removed at all, and the log says so.
KEPT_WHAT = {"data": "data folder", "store": "columnar store", "library": "library file", "linked": "file or folder of your data that a link leads to,", "venv": "virtualenv, which holds some of your data,"}
def ident_of(st_): return (st_.st_dev, st_.st_ino)
def under(real, af_id):   # True when the folder real is the app folder or below it, by the identity of each folder above it
    cur = real
    while True:
        if ident_of(os.lstat(cur)) == af_id: return True
        up = os.path.dirname(cur)
        if up == cur: return False
        cur = up
def kept_in_app(af_id, dirs=None):   # [(what, real, ident)] of the planned folders still there and inside, or "not established"
    out = []
    for k in (plan.get("keep_dirs") or ()) if dirs is None else dirs:
        try: what, p, ident = k[0], k[1], (int(k[2]), int(k[3]))
        except (TypeError, ValueError, IndexError): return "not established"
        try:
            os.lstat(p); real = os.path.realpath(p); st_ = os.stat(real)
        except FileNotFoundError: continue              # gone (wiped whole, or a link to a folder that went): nothing to keep
        except OSError: return "not established"
        try: inside = under(real, af_id)
        except OSError: return "not established"
        if ident_of(st_) != ident:
            if inside: return "not established"         # inside, but not the folder planned: where that one is proves nothing
            continue
        if inside: out.append((what, real, ident))
    return out
def lib_copies_in(af_id):   # row 1499: a copy of the library, named as not erased, is never deleted with the app folder
    try: return any(under(os.path.dirname(c[0]), af_id) for c in LIB.get("copies") or () if os.path.lexists(c[0]))
    except OSError: return True
# After the wipes (R1208): a library in the .venv is overwritten where it is first, and the .venv stays when a file of it does.
v = plan.get("venv")
def lib_in(folder):   # a file of the library still there, in that folder; one that cannot be looked at counts as there
    try: v_id = ident_of(os.stat(folder))
    except OSError: return False
    try: return bool(LIB_P) and any(there(LIB_P + x) for x in ("", "-wal", "-shm", "-journal")) and under(os.path.dirname(LIB_P), v_id) or lib_copies_in(v_id)
    except FileNotFoundError: return False
    except OSError: return True
def left_in(folder, f_id):   # row 1506: a data folder or store the wipe left something in, or that is not the one planned: never "gone" with the .venv
    tops = [os.path.join(os.path.normcase(f(folder)), "") for f in (os.path.abspath, os.path.realpath)]
    def named_in(p):   # by its name, or by the identity of the folder that name is in (a mount, a letter case)
        if any(os.path.normcase(f(p)).startswith(t) for f in (os.path.abspath, os.path.realpath) for t in tops): return True
        try: return under(os.path.dirname(os.path.realpath(p)), f_id)
        except OSError: return False
    for k in plan.get("keep_dirs") or ():   # each by itself: one that cannot be looked at counts only when its name is in there
        got = kept_in_app(f_id, [k])
        if got and (got != "not established" or named_in(k[1])): return True
    # one whose name another folder has now, or that was not there when the erase ran: the folder planned may lie beside it, unwritten
    return any(named_in(c) for c in base_changed) or any(gone_ and named_in(p) for p, gone_ in ((wd, wd and not wd_was_there), (sd, sd and not store_was_there)))
if v:
    try: v_id = ident_of(os.stat(v))
    except OSError: v_id = None
if v and v_id and (lib_in(v) or left_in(v, v_id)):
    plan.setdefault("keep_dirs", []).append(["venv", v, *v_id])
    rec("venv KEPT, with everything in it, because %s: %s" % (
        "a file of your library is still in there" if lib_in(v) else
        "something in the data folder or store in there was not erased, or it could not be established that nothing was", tok(v)))
elif v and v_id is None and os.path.lexists(v) and not os.path.islink(v):
    rec("venv KEPT: it could not be looked at: " + tok(v))
elif v:
    rmtree_bounded(v, "venv")   # row 1289: never across a device boundary
    rec(("removed venv " if not os.path.lexists(v) else
         "venv KEPT untouched (named below) " if any(c[1] == v for c in crossed) else
         "removed the venv except what is kept untouched in it (named below) " if any(c[0] == "venv" for c in crossed) else
         "venv KEPT (in use?) ") + tok(v))
def handles():
    return (os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
            and os.rmdir in os.supports_dir_fd and os.listdir in os.supports_fd)
DIRF_ = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
def remove_around(af_real, af_id, keep_ids, cnt):   # empties the app folder by handle around the kept folders
    copy_ids = [[os.path.basename(c[0]), c[1], c[2]] for c in LIB.get("copies") or ()] + list(plan.get("linked_names") or ())   # row 1652
    def walk(dfd, here):   # True when the folder held by dfd was emptied
        clean = True
        try: names = os.listdir(dfd); here_id = ident_of(os.fstat(dfd)); dev = here_id[0]; lib_here = LIB_P and list(here_id) == LIB.get("folder_ident")
        except OSError: cnt["failed"] += 1; return False
        for nm in names:
            try:
                s_ = os.stat(nm, dir_fd=dfd, follow_symlinks=False)
                if not stat.S_ISDIR(s_.st_mode) and (lib_here and nm in LIB_NAMES or [nm, *here_id] in copy_ids or ident_of(s_) in keep_ids):
                    cnt["lib"] += 1; clean = False; continue   # row 1499: the library kept, with its logs and copies (named above or below)
                if stat.S_ISDIR(s_.st_mode) and ident_of(s_) in keep_ids: cnt["seen"].add(ident_of(s_)); clean = False; continue
                why = boundary(os.path.join(here, nm), s_, dev)   # row 1289: never across a device boundary
                if why: cross_keep("app", os.path.join(here, nm), why); clean = False; continue
                if not stat.S_ISDIR(s_.st_mode):
                    os.unlink(nm, dir_fd=dfd); cnt["gone"] += 1; continue   # a file; a link goes as a link
                if ident_of(s_) in keep_ids: cnt["seen"].add(ident_of(s_)); clean = False; continue   # kept: never entered, wherever
                                                                                                   # it is (moved there, too)
                cfd = os.open(nm, DIRF_, dir_fd=dfd)
                try:
                    if ident_of(os.fstat(cfd)) != ident_of(s_): cnt["failed"] += 1; clean = False; continue
                    emptied = walk(cfd, os.path.join(here, nm))
                finally: os.close(cfd)
                if emptied: os.rmdir(nm, dir_fd=dfd); cnt["gone"] += 1
                else: clean = False                                         # it holds a kept folder, or what could not go
            except FileNotFoundError: pass
            except OSError: cnt["failed"] += 1; clean = False
        return clean
    fd = os.open(af_real, DIRF_)
    try:
        if ident_of(os.fstat(fd)) != af_id: raise OSError("the app folder changed")
        clean = walk(fd, af_real)
    finally: os.close(fd)
    if clean: os.rmdir(af_real); cnt["gone"] += 1
    return clean
write_log()
# Row 1288: a second check here, as the plan's own (app_folder_refusal): a Python packages folder, a folder holding installed
# packages' .dist-info, a root, a folder holding the home folder, one without the app's install.sh, src/safety/uninstall.py and
# pyproject.toml naming open-omniscience, or a folder that is not the one planned (by identity) is never removed, whatever the
# plan says. Row 1302 (R1145): nor is one holding a Python environment other than the app's own (the folders the plan names).
__PYTHON_ENVS__
def _app_folder_ok(path):
    try:
        real = os.path.realpath(path); home = os.path.realpath(os.path.expanduser("~")).casefold()
        low = real.casefold(); parts = [x for x in low.replace("\\", "/").split("/") if x]
        if "site-packages" in parts or "dist-packages" in parts or os.path.dirname(real) == real:
            return False
        if home and home not in ("~", os.sep) and (home == low or home.startswith(low.rstrip(os.sep) + os.sep)):
            return False
        if any(e.casefold().endswith(".dist-info") for e in os.listdir(real)):
            return False
        if not (os.path.isfile(os.path.join(real, "install.sh")) and os.path.isfile(os.path.join(real, "src", "safety", "uninstall.py"))):
            return False
        with open(os.path.join(real, "pyproject.toml"), encoding="utf-8") as f:
            if not re.search(r'(?m)^\s*name\s*=\s*["\']open-omniscience["\']\s*$', f.read(1 << 20)):
                return False
        want = plan.get("app_folder_ident")
        st = os.lstat(real)
        if not want or [st.st_dev, st.st_ino] != [int(want[0]), int(want[1])]:
            return False
        own = set()
        for p, d, i in plan.get("app_env_skip") or ():  # one gone since (its number may be another folder's by now) skips nothing
            if os.path.isdir(p) and (os.stat(p).st_dev, os.stat(p).st_ino) == (int(d), int(i)):
                own.add((int(d), int(i)))
        return python_environment_in(real, own, boundary) is None
    except Exception:
        return False
if af and _app_folder_ok(af):
    af = os.path.realpath(af)  # from here the folder checked, by its resolved place, not the spelling handed over
elif af:
    rec("app folder KEPT %s: it is not positively the folder planned as the app's own install folder (a Python packages "
        "folder, a root, your home folder, another folder now at that place, or not the app's own install files), or it holds a "
        "Python environment other than its own .venv, so it was "
        "not removed" % tok(af))
    af = None
if af and os.path.isdir(af):
    try:
        af_real = os.path.realpath(af); af_id = ident_of(os.lstat(af_real))
        keeps = kept_in_app(af_id)
    except OSError: keeps = "not established"
    if isinstance(keeps, str):
        rec("app folder KEPT %s: it could not be established whether your data folder or columnar store is inside it, so the app "
            "folder was not removed" % tok(af))
    planned = set()
    for k in plan.get("keep_dirs") or ():
        try:
            if int(k[2]) >= 0: planned.add((int(k[2]), int(k[3])))
        except (TypeError, ValueError, IndexError): pass
    if isinstance(keeps, str): pass
    elif any(k[2] == af_id for k in keeps):
        rec("app folder KEPT %s: it is your data folder or columnar store itself, so it was not removed" % tok(af))
    elif planned and handles():
        # by handle whenever a folder is to be kept, wherever it is: a bind mount of the data inside the app folder, or a
        # folder moved there, is skipped by its identity (rmtree by path would cross into it)
        cnt = {"gone": 0, "failed": 0, "lib": 0, "seen": set()}; stopped = None; clean = False
        try: clean = remove_around(af_real, af_id, planned, cnt)
        except Exception as e: stopped = type(e).__name__   # noqa: BLE001 - said in the log, never a lost log
        for what, real, ident in keeps:
            try: still = ident_of(os.stat(real)) == ident
            except OSError: still = False
            rec(("kept the %s %s inside the app folder: it is not removed with the app folder" if still else
                 "the %s %s inside the app folder could not be found after the app folder was removed around it; THE UNINSTALL "
                 "MAY HAVE REMOVED IT") % (KEPT_WHAT.get(what, what), tok(real)))
        moved = cnt["seen"] - {k[2] for k in keeps}
        if moved:
            rec("kept %d folder(s) the uninstall was to keep, found at another place inside the app folder %s" % (len(moved), tok(af)))
        if clean:
            rec("removed app folder " + tok(af))
        elif stopped and not cnt["gone"]:
            rec("app folder KEPT %s: removing the rest of it around the kept folder(s) stopped before anything was removed (%s)"
                % (tok(af), stopped))
        elif stopped or cnt["failed"]:
            rec("removed part of the app folder %s%s (%d item(s) removed; %s)" % (
                tok(af), " around the folder(s) kept inside it" if keeps or cnt["seen"] or cnt["lib"] or held_by_crossing(af) else "", cnt["gone"], "stopped by an error (%s)" % stopped if stopped else "%d could not be removed" % cnt["failed"]))
        else:
            rec("removed app folder %s%s (%d item(s) removed)" % (
                tok(af), " around the folder(s) kept inside it" if keeps or cnt["seen"] or cnt["lib"] or held_by_crossing(af) else "", cnt["gone"]))
    elif not keeps and not lib_in(af):
        rmtree_bounded(af, "app", own_top=True)   # row 1289: never across a device boundary
        rec(("removed app folder " if not os.path.lexists(af) else
             "removed the app folder except what is kept untouched in it (named below) " if held_by_crossing(af) else
             "app folder KEPT ") + tok(af))
    else:
        rec("app folder KEPT %s: your data folder, columnar store or library is inside it and this system cannot remove the rest of it by "
            "folder handle, so the app folder was not removed" % tok(af))
write_log()
# Row 1289 (R1135): what was kept because removing it would have crossed a device boundary, named (as every path here, by its role)
CROSS_WHY = {"other_device": "it is on another disk or file system", "mount_point": "it is a mount point",
             "reparse_point": "it is a junction or another reparse point", "unreadable": "its device could not be read"}
for where_, p_, why_ in crossed[:50]:
    if why_ == "holds_wiped":
        rec("kept %s in the %s: it is on another disk or file system, or a mount point, and holds the data folder or the columnar "
            "store (the lines above say what of those was wiped); nothing else in it was overwritten or removed%s" % (
                tok(p_), {"app": "app folder", "data": "data folder"}.get(where_, where_),
                ": THE ERASE MAY BE INCOMPLETE" if where_ == "data" else ""))
        continue
    rec("kept untouched %s in the %s: %s, and the uninstall never crosses into another disk%s" % (
        tok(p_), {"app": "app folder", "venv": "venv", "data": "data folder", "store": "columnar store"}.get(where_, where_),
        CROSS_WHY.get(why_, why_), "; it was not overwritten or removed: THE ERASE MAY BE INCOMPLETE" if where_ in ("data", "store") else ""))
if len(crossed) > 50:
    rec("kept untouched %d more item(s) for the same reason" % (len(crossed) - 50))
# R805 (c), as in the panic's scrub: only on the data folder's own drive, in a private 0700 folder made there through a held handle
# (never the data folder made again, never through a link), with RESERVE bytes left unwritten. The file's name goes as soon as it
# is open (on Windows the system deletes it when it closes), so the space comes back however this process ends (row 1646).
def scrub_folder():   # ((path, its handle or None, the new folder's name, its handle or None), None) or (None, why not)
    if os.path.abspath(wd) in base_changed: return None, "the data folder is not the one the uninstall was planned for"
    if not wd_was_there or not scrub_at: return None, "the data folder was not there, or could not be looked at, when the erase ran"
    if BY_HANDLE and base_of(os.path.join(os.path.abspath(wd), "_"))[1] is None: return None, "the data folder could not be held"
    for at_, id_ in scrub_at:
        hfd = nfd = None; nm_ = ".oo_scrub_" + os.urandom(6).hex(); made = False
        try:
            if BY_HANDLE:
                try: hfd = os.open(at_, DIRF)
                except OSError as e:
                    if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP): continue   # gone with what was erased: the folder above it
                    raise
                if ident_of(os.fstat(hfd)) != id_: os.close(hfd); hfd = None; continue   # another folder under that name now: never written in
                os.mkdir(nm_, 0o700, dir_fd=hfd); made = True
                nfd = os.open(nm_, DIRF, dir_fd=hfd)
                return (at_, hfd, nm_, nfd), None
            try:
                if ident_of(os.lstat(at_)) != id_: continue
            except FileNotFoundError: continue
            os.mkdir(os.path.join(at_, nm_), 0o700)
            return (at_, None, nm_, None), None
        except OSError as e:
            if made:
                try: os.rmdir(nm_, dir_fd=hfd)
                except OSError: pass
            if hfd is not None: os.close(hfd)
            return None, "no folder for its file could be made on that drive (%s)" % type(e).__name__
    return None, "no folder that was above the data folder on its drive is left to hold its file"
if passes:
    rec("every other step has ended; the overwrite of free disk space starts now, on the drive the data folder was on (passes: %d). If "
        "no line below says how it ended, it was interrupted: old copies of erased files may remain in the free space, and an "
        "empty folder named .oo_scrub_... may be left where the data folder was or in a folder above it" % passes)
    write_log()
    place, why_not = scrub_folder()
    scrubbed = done_ = 0; early = None
    if place:
        at_, hfd, nm_, nfd = place
        try:
            for i in range(passes):
                wrote = 0; synced = True; part = 0; fds = []; names = []; more = True
                try:
                    while more:   # another file only where one cannot grow further (FAT32: 4 GiB); all stay open until the pass ends
                        more = False; f_nm = "scrub_%d_%d.bin" % (i, part); part += 1
                        f_at = f_nm if nfd is not None else os.path.join(at_, nm_, f_nm)
                        try:   # row 596: binary like every descriptor here
                            fd = os.open(f_at, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
                                         | getattr(os, "O_BINARY", 0) | getattr(os, "O_TEMPORARY", 0), 0o600, dir_fd=nfd)
                        except OSError as e: early = e; break
                        fds.append(fd); names.append(f_at); here_ = 0
                        if not hasattr(os, "O_TEMPORARY"):
                            try: os.unlink(f_at, dir_fd=nfd)
                            except OSError: pass
                        while True:
                            try:   # the free space of the folder held, never of another one put under its name
                                n = min(CHUNK, shutil.disk_usage(hfd if hfd is not None else at_).free - RESERVE)
                                if n <= 0: break
                                d_ = os.write(fd, os.urandom(n))
                                if d_ <= 0: raise OSError("nothing written")
                            except OSError as e:
                                if e.errno == errno.ENOSPC:   # full, or a limit of this one file (Windows says so of FAT32's 4 GiB)
                                    try: full = shutil.disk_usage(hfd if hfd is not None else at_).free <= RESERVE
                                    except OSError: full = False
                                else: full = False
                                if not full and here_ and e.errno in (errno.EFBIG, errno.ENOSPC): more = True
                                elif not full: early = e
                                break
                            wrote += d_; here_ += d_
                        try: os.fsync(fd)
                        except OSError as e: synced = False; early = early or e
                finally:
                    for fd in fds: os.close(fd)
                    for f_at in names:   # only where the name could not go before
                        try: os.unlink(f_at, dir_fd=nfd)
                        except OSError: pass
                scrubbed += wrote; done_ += early is None and synced and wrote > 0
                if early is not None: break   # the next pass would stop there too
        finally:
            try: os.rmdir(nm_, dir_fd=hfd) if hfd is not None else os.rmdir(os.path.join(at_, nm_))
            except OSError: rec("the overwrite's own empty folder could not be removed: %s" % tok(os.path.join(at_, nm_)))
            for h_ in (nfd, hfd):
                if h_ is not None: os.close(h_)
        if not scrubbed:
            why_not = ("writing its file failed (%s)" % type(early).__name__ if early is not None
                       else "nothing could be written on the drive (it may already be full)")
    if not scrubbed: rec("free disk space was not overwritten: " + why_not)
    else:
        if early is not None or done_ < passes:
            rec("free disk space overwritten only in part: %d bytes, then writing stopped%s; %d of %d passes ended. Old copies of erased "
                "files may remain in the rest" % (scrubbed, " on an error (%s)" % type(early).__name__ if early is not None else "", done_, passes))
        else:
            rec("free disk space overwritten: %d bytes; %d bytes were left unwritten so the disk would not fill, and anything "
                "in that part was not overwritten" % (scrubbed, RESERVE))
        for d_, what_ in erased_on:
            if d_ != scrub_at[0][1][0]:
                rec("the %s was on another drive or file system than the data folder: the free space there was not overwritten" % what_)
    scrub_state["left"] = False
rec("uninstall watcher done")
write_log()
"""

# Row 98: the watcher waits for the server with the ONE liveness probe (src/pid_probe.py), carried as source because this
# process cannot import src. Its old inline os.kill(pid, 0) was TerminateProcess on Windows: it killed the server it waited for.
try:
    _WATCHER_SRC = _WATCHER_SRC.replace("__PID_PROBE__\n", textwrap.dedent(inspect.getsource(pid_probe.pid_alive)), 1)
    # row 1302: and looks for another Python environment in the app folder with the plan's own function
    _WATCHER_SRC = _WATCHER_SRC.replace("__PYTHON_ENVS__\n", textwrap.dedent(inspect.getsource(python_envs.python_environment_in)), 1)
except (OSError, TypeError) as _exc:  # an install without the .py sources: the module still imports, and _default_spawn refuses
    _LOG.warning("uninstall: the watcher's shared sources could not be read (%s); the uninstall watcher cannot be started", type(_exc).__name__)



def repo_root() -> Path:
    """The installed app directory (where install.sh and .venv live)."""
    return Path(__file__).resolve().parents[2]


def _desktop_dir() -> Path:
    try:
        out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True,
                             text=True, timeout=3)
        p = Path(out.stdout.strip())
        if out.returncode == 0 and str(p):
            return p
    except (OSError, subprocess.SubprocessError):
        pass
    return Path.home() / "Desktop"


def _launcher_paths() -> list[Path]:
    """Every launcher install.sh may have created, all OSes (incl. the retired
    Desk launcher from older installs, so uninstall cleans those up too)."""
    apps = Path.home() / ".local" / "share" / "applications"
    desk = _desktop_dir()
    mac = Path.home() / "Desktop"
    stems = (APP_NAME, f"{APP_NAME}-desk", f"{APP_NAME}-uninstall")
    out: list[Path] = []
    for stem in stems:
        out.append(apps / f"{stem}.desktop")
        out.append(desk / f"{stem}.desktop")
    out += [mac / "Open Omniscience.command",
            mac / "Open Omniscience — Desk.command",
            mac / "Uninstall Open Omniscience.command"]
    return out


def _other_data_folders(data: str | None) -> list[str]:
    """The recorded and the default data folder that are not ``data`` and hold a library, keys or another store of the app, and the
    folders of a database or columnar store that ``oo.env`` names and this start did not use. Each once, and never ``data``."""
    from src.launch_env import same_folder
    from src.paths import LAUNCH
    from src.safety.data_scope import stores_in

    found = [f for f in (LAUNCH.recorded, LAUNCH.default) if f is not None and f.is_dir() and stores_in(f) != []]
    found += [p if p.is_dir() else p.parent for _name, p in LAUNCH.elsewhere if p.exists()]
    out: list[str] = []
    for f in found:
        if not any(same_folder(f, seen) for seen in [*out, *([data] if data else [])]):
            out.append(str(f))
    return out


def _open_database_folder() -> str | None:
    """The folder of the library in use (``DATABASE_URL`` can put it outside the data folder); None when that cannot be told."""
    try:
        from src.api.unlock import main_db_path

        db = main_db_path()
        return str(db.resolve().parent) if db is not None and db.exists() else None
    except Exception:  # noqa: BLE001 - as for the data folder above: the plan is still made
        return None


def _mode_label(*, remove_folder: bool, wipe_data: bool) -> str:
    if wipe_data and remove_folder:
        return "secure"
    if wipe_data:
        return "custom"  # data wiped without removing the folder (only via Customize)
    if remove_folder:
        return "full"
    return "minimal"


def plan_uninstall(src_dir: Path | None = None, *, remove_folder: bool = False,
                   wipe_data: bool = False, wipe_library: bool | str = False) -> dict:
    """Discover what an uninstall would remove (pure; deletes nothing).

    ``remove_folder``/``wipe_data`` widen the plan beyond the always-removed venv +
    launchers. The data dir is reported for honesty whether or not it is wiped. ``wipe_library`` (R1208): the box for a library
    outside the data folder, as True or as the path the user was shown; without it that library is never erased."""
    root = Path(src_dir) if src_dir else repo_root()
    launchers = [p for p in _launcher_paths() if p.exists()]
    erased_earlier = False
    try:
        from src.paths import DataFolderErased, data_dir_path
        from src.paths import data_dir as _data_dir
        try:
            data = str(_data_dir())
        except DataFolderErased:
            data = str(data_dir_path())  # R802: after a wipe in this process, the folder is named, never made again; wiped if it is there
            erased_earlier = True
        data_exists = Path(data).is_dir()
    except Exception:  # pragma: no cover - paths always importable in practice
        data, data_exists = None, False
    # The DuckDB analytics cache can live outside the data dir (``OO_COLUMNAR_DIR``).
    # crypto_erase.quick_crypto_erase() head-wipes it there independently of the data-dir
    # walk; the watcher must do the same or a secure uninstall silently misses it when the
    # override is set (audit follow-up on OO-02). Only reported when it actually differs.
    store: str | None = None
    try:
        from src.analytics.columnar import _store_dir as _columnar_store_dir
        s = str(_columnar_store_dir())
        if s != data:
            store = s
    except Exception:  # pragma: no cover - columnar extra may be absent
        store = None
    # Row 1288: the venv inside it, and the folder itself, go only when ``root`` is positively the app's own install folder.
    # Row 1302: the data folder and the store are not looked into for environments (the app's own vLLM one lives in the data
    # folder): what happens to them is their own choice, whether or not the app folder goes.
    app_env_skip = _app_env_skip(root, [data, store])
    skip_idents = {(d, i) for _p, d, i in app_env_skip}
    root_refused = app_folder_refusal(root, skip=skip_idents, environments=remove_folder)
    venv = root / ".venv"
    # the venv goes when the folder holds the app's install files and is not a packages folder, the home folder or a root
    venv_ok = _is_real_venv(str(venv)) and root_refused not in ("python_packages", "installed_packages", "home", "root") and _has_app_files(root)
    install_script = root / "install.sh"
    # Row 1288 (coordinator ruling 12-23): the folder goes only when it is positively the app's own install. On a wheel or pip
    # install ``root`` is the Python packages folder (site-packages), shared with every other program installed there: never removed.
    app_folder_refused = root_refused if remove_folder else None
    app_folder = str(root) if remove_folder and app_folder_refused is None else None
    app_folder_ident = None
    if app_folder:
        try:  # the watcher removes the folder only if it is still this one (a link or a folder swapped in since is kept)
            st = os.stat(os.path.realpath(root))
            app_folder_ident = [st.st_dev, st.st_ino]
        except OSError:
            app_folder, app_folder_refused = None, "not_identified"
    wipe_data_dir = data if (wipe_data and data and data_exists) else None
    wipe_store_dir = store if (wipe_data and store and Path(store).is_dir()) else None
    # Row 1499: the library itself when the data folder's wipe does not reach it. Below, once the scope of that folder is known.
    # R711: the scope of the data folder, read now (the watcher only applies it). A broad one is wiped by the app's names only.
    data_scope = None
    if data and data_exists:
        try:
            from src.safety.data_scope import folder_scope

            data_scope = folder_scope(Path(data))
        except Exception:  # noqa: BLE001 - unknown scope: reported as unknown, and the wipe below keeps to the app's names
            data_scope = {"broad": True, "reason": "unknown"}
    library = _library_plan(data, wiping=wipe_data, broad=bool(data_scope and data_scope.get("broad")), venv=str(venv) if venv_ok else None, app=str(root),
                            ticked=wipe_library)
    library_goes = bool(library and library["what"] == "erase")
    # Row 524 (R867): what is kept inside the app folder (a source checkout keeps its data in <repo>/data): named in the preview
    # before the user confirms, and never removed with the folder.
    # A wiped folder is named too when the wipe leaves the folder itself: the store's (only its four files are wiped) and a broad
    # data folder's (only the app's own names go, R711). With no folder handles here the app folder is kept whole (R867 (c)).
    # Another data folder of this install inside the one that is wiped whole goes with it: named before anyone confirms.
    also_wiped = [o for o in _other_data_folders(data) if wipe_data_dir and not (data_scope and data_scope.get("broad"))
                  and _inside(o, wipe_data_dir)]

    # Row 1652: what a link in one of these folders leads to inside the app folder is kept in every mode: no wipe follows such a link
    lib_folder = _open_database_folder()
    # what lies in a folder this plan keeps or wipes whole shares its fate; the library's own folder is neither when the data is wiped
    whole = [data if data_exists else None, *_other_data_folders(data), store, None if wipe_data else lib_folder]
    linked = _linked_into(str(root), str(venv) if venv_ok else None, [f for f in (*whole, lib_folder) if f and os.path.isdir(f)],
                          apart=[f for f in whole if f and os.path.isdir(f)], library=library["path"] if library else None)
    if wipe_data_dir and not (data_scope or {}).get("broad") and _inside(str(root), wipe_data_dir):
        linked = []   # the app folder goes with the data folder it is in
    if linked is None and app_folder:
        app_folder, app_folder_ident, app_folder_refused = None, None, "links_unread"

    def kept_in(folder: str) -> list[dict]:
        """What stays inside ``folder`` when it is removed: this install's folders that no wipe takes."""
        kept: list[dict] = []
        broad = bool(data_scope and data_scope.get("broad"))
        # the store's folder stays after its wipe, unless it is inside a data folder that is wiped whole with everything in it
        store_goes = bool(store and wipe_data_dir and not broad and _inside(store, wipe_data_dir))
        for what, p, wiped, stays in (("data", data if data_exists else None, wipe_data_dir, broad),
                                      ("store", store, wipe_store_dir, not store_goes)):
            if p and Path(p).is_dir() and (not wiped or stays) and _inside(p, folder):
                kept.append({"what": what, "path": p, "wiped": bool(wiped)})
        # this install's other data folder (src/launch_env.py): not the one in use, and as precious; kept, and named, in every mode
        for other in _other_data_folders(data):
            if other not in also_wiped and _inside(other, folder) and other not in [k["path"] for k in kept]:
                # kept, but the library in it is erased by its own path (row 1499): said so, never "your data is kept"
                erased_in = library is not None and library_goes and _inside(library["path"], other)
                kept.append({"what": "data", "path": other, "wiped": False, **({"library_erased": True} if erased_in else {})})
        kept += [{"what": "linked", "path": f.path, "wiped": False,
                  **({"library_erased": True} if library is not None and library_goes and _inside(library["path"], f.path) else {})} for f in linked or () if f.in_venv or folder != str(venv)]
        return kept

    # Row 1506: the .venv is removed whole, in every mode, after the wipes. With anything of this install's in it that is not erased
    # (a data folder, the store's folder, the library, a copy of it, put there by hand) it is not: it stays, with everything in it.
    venv_data = venv_ok and bool(kept_in(str(venv)) or library and library.get("venv"))
    venv_ok = venv_ok and not venv_data
    removable = bool(
        venv_ok or launchers or (app_folder and root.exists()) or wipe_data_dir or library_goes
    )
    if not removable and root_refused is None:  # nothing goes in any mode: never "delete it manually" of a folder holding one
        root_refused = app_folder_refusal(root, skip=skip_idents)
    kept_inside = kept_in(app_folder) if app_folder else []
    if app_folder and library and library["what"] in ("keep", "not_erased") and library["path"] and library["in_app"] and not library.get("venv"):
        kept_inside.append({"what": "library", "path": library["path"], "wiped": False})   # row 1499; one in a .venv: said with it
    # the folder of the library in use, when it is neither in the data folder nor wiped: "your data is kept" is said of it too, and
    # what lies beside the library stays with it (a .venv that holds it is kept whole)
    used = _open_database_folder() if app_folder and not wipe_data else None
    if used and _inside(used, str(app_folder)) and not (venv_data and _inside(used, str(venv))) and not any(
            _inside(used, k["path"]) for k in kept_inside):
        kept_inside.append({"what": "data", "path": used, "wiped": False})
    copies_inside = bool(app_folder and library and any(_inside(os.path.dirname(c), app_folder) for c in library["copies"]))   # row 1499
    # kept whole too when what is kept is the app folder itself: nothing can then be deleted around it
    app_folder_kept = bool(kept_inside or copies_inside or app_folder and venv_data) and (
        not _folder_handles() or any(_inside(str(app_folder), k["path"]) for k in kept_inside))
    folder_goes = bool(app_folder) and not app_folder_kept
    venv_link = _venv_link(venv, root, folder_goes, [k["path"] for k in kept_inside])
    # Row 1289 (R1135): what the removal will keep because it never crosses a device boundary, looked for now so the preview names
    # it (the watcher checks again at removal time, and its log names what it kept)
    scan = []
    if folder_goes:
        scan.append(str(root))
    if venv_ok:
        scan.append(str(venv))
    broad_wipe = bool(wipe_data_dir and (data_scope or {}).get("broad"))
    if wipe_data_dir and not broad_wipe:
        scan.append(wipe_data_dir)
    store_files = [os.path.join(wipe_store_dir, n) for n in ("analytics.duckdb", "analytics.duckdb.kdf", "analytics.duckdb.wal",
                                                              ".oo_columnar_probe.duckdb")] if wipe_store_dir else []
    boundary_kept, boundary_checked = _boundary_points(
        scan, skip=[k["path"] for k in kept_inside] + [p for p in (wipe_data_dir, str(venv) if venv_data else None) if p], held=[wipe_data_dir or "", wipe_store_dir or ""],
        tops=[str(venv)] if venv_ok else [], files=store_files)
    # a venv itself on another disk or a mount point stays whole: it is named there, and never said to be removed
    if venv_ok and linked is None and not any(b["path"] == str(venv) for b in boundary_kept):
        boundary_kept.insert(0, {"path": str(venv), "why": "links_unread"})   # row 1652
    venv_boundary = venv_ok and any(b["path"] == str(venv) for b in boundary_kept)
    if venv_boundary:
        venv_ok = False
        removable = bool(launchers or (app_folder and root.exists()) or wipe_data_dir or library_goes)
    venv_in_folder = folder_goes and not venv_ok and venv_link is None and _links_to_folder(venv)
    # row 1289: a .venv link into a folder kept at a device boundary: the link goes, what it points to stays (said as a link)
    venv_into_kept = venv_in_folder and any(_same_or_under(os.path.realpath(venv), os.path.realpath(b["path"])) for b in boundary_kept)
    venv_in_folder = venv_in_folder and not venv_into_kept
    boundary_checked = boundary_checked and not broad_wipe  # a broad folder is not looked through now: said, never "nothing"
    return {
        "mode": _mode_label(remove_folder=remove_folder, wipe_data=wipe_data),
        "src_dir": str(root),
        "venv": str(venv) if venv_ok else None,
        # row 1288: a .venv that is there but kept, because the folder it is in is not the app's own install folder
        "venv_kept": str(venv) if _is_real_venv(str(venv)) and not venv_ok and not venv_boundary and not venv_data else None,
        # row 1506: a .venv of the app's own that is kept, whole, because something of this install's that is not erased is inside it
        "venv_data": str(venv) if venv_data else None,
        "venv_boundary": str(venv) if venv_boundary else None,   # row 1289: kept untouched, named in boundary_kept
        # row 1288: a .venv that is a link (or a junction): only the link can go (with the folder); what it points to is never removed
        "venv_link": venv_link if venv_link is not None or not venv_into_kept else str(venv),   # row 1289: its target is kept
        # row 1288: a .venv that is a link into the app folder that goes: what it points to goes with the folder
        "venv_in_folder": str(venv) if venv_in_folder else None,
        "launchers": [str(p) for p in launchers],
        "data_dir": data,                       # reported for honesty, always
        "install_script": str(install_script) if install_script.exists() else None,
        "remove_folder": remove_folder,
        "app_folder": app_folder,               # the folder removed in full/secure
        "app_env_skip": app_env_skip if app_folder else [],   # row 1302: the watcher's own look skips them
        "app_folder_ident": app_folder_ident,   # row 1288: [st_dev, st_ino] of the folder planned, checked by the watcher
        # row 1288: why the folder asked for is kept (``APP_FOLDER_REFUSALS``), with its path; None when it goes or was not asked for
        "app_folder_refused": {"path": str(root), "why": app_folder_refused} if app_folder_refused else None,
        # row 1288: why the app's folder would be kept, in every mode (said when nothing goes, never "delete it manually")
        "install_refused": {"path": str(root), "why": root_refused} if root_refused else None,
        "wipe_data": wipe_data,
        "also_wiped": also_wiped,               # this install's other data folder, when it is inside the one wiped whole
        "wipe_data_dir": wipe_data_dir,         # the data dir wiped in secure
        # R802: the data was erased by a wipe earlier in this process and its folder is gone: never "kept", never made again.
        "data_erased_earlier": bool(erased_earlier and not data_exists),
        "wipe_store_dir": wipe_store_dir,       # OO_COLUMNAR_DIR override, wiped in secure
        # row 1506: the app folder holds data that stays: "delete the app folder manually" is never said of it
        "folder_holds_data": bool(data and data_exists and _inside(data, str(root)) or venv_data or linked is None or linked or library and (
            library["in_app"] or any(_inside(os.path.dirname(c), str(root)) for c in library["copies"]))),
        "library": library,                     # row 1499: the library when it is outside the data folder: what happens to it, and why
        "data_scope": data_scope,               # R711: a broad folder keeps everything but the app's own files
        "store_dir": store,                     # the columnar store when it is outside the data folder (wiped or not)
        "linked_names": [n for f in linked or () for n in f.names] if app_folder else [],   # row 1652: what the watcher knows them by
        "kept_inside": kept_inside,             # row 524: data folder / store inside the app folder: kept
        "app_folder_kept": app_folder_kept,     # row 524: kept whole, as no folder handle can remove the rest around it
        # row 1289: [{path, why}] kept untouched: on another disk, a mount point, a junction or reparse point (at most 20 named)
        "boundary_kept": boundary_kept[:_BOUNDARY_NAMED],
        "boundary_more": max(0, len(boundary_kept) - _BOUNDARY_NAMED),
        "boundary_checked": boundary_checked,   # row 1289: False when not every folder could be looked at before removal
        "audit_log": str(AUDIT_LOG),
        "removable": removable,
    }


#: Row 1289: how many of the items kept at a device boundary the plan names (the rest are counted; the log names every one).
_BOUNDARY_NAMED = 20
#: Row 1289: the planner's look for boundaries stops after this many folders or seconds, and says so (the watcher checks at removal).
_BOUNDARY_MAX_DIRS = 20000
_BOUNDARY_MAX_SECONDS = 2.0


def _mount_points() -> set[str]:
    """Row 1289: the system's mount points from /proc/self/mountinfo (none where it is not there); a mount of the same disk shows no
    other device, so it is found here only."""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            text = f.read()
    except OSError:
        return set()
    out: set[str] = set()
    for line in text.split("\n"):
        parts = line.split(" ")
        if len(parts) > 4:
            out.add(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[4]))
    out.discard("/")
    return out


def _reparse_boundary(st: object) -> bool:
    """Row 1289 (coordinator 12-23, aligned with R779): a Windows reparse point is a boundary when it is a name surrogate (a junction,
    a volume mount point, a symbolic link: tag bit 0x20000000) or its tag cannot be read (kept, fail safe). A OneDrive placeholder, a
    deduplicated or a compressed file is an ordinary file. The watcher's ``reparse_boundary``, the same test."""
    if not getattr(st, "st_file_attributes", 0) & 0x400:
        return False
    tag = getattr(st, "st_reparse_tag", 0) or 0
    return not tag or bool(tag & 0x20000000)


def _boundary_why(path: str, st: os.stat_result | None, dev: int, mounts: set[str]) -> str | None:
    """Row 1289: why ``path`` is kept by a removal of the folder on device ``dev``, or None. The watcher's ``boundary``."""
    if st is None:
        return "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None  # a link goes as a link, never followed
    if st.st_dev != dev:
        return "other_device"
    if _reparse_boundary(st):
        return "reparse_point"
    if mounts and (os.path.abspath(path) in mounts or os.path.realpath(path) in mounts):
        return "mount_point"
    return None


def _boundary_points(roots: list[str], skip: list[str] | None = None, tops: list[str] | None = None,
                     files: list[str] | None = None, held: list[str] | None = None) -> tuple[list[dict], bool]:
    """Row 1289: the items under ``roots`` that a removal keeps because it never crosses a device boundary, and whether every
    folder could be looked at within the bounds (``_BOUNDARY_MAX_DIRS``, ``_BOUNDARY_MAX_SECONDS``). Folders in ``skip`` (kept
    anyway, row 524) are neither entered nor named. Each of ``tops`` is itself compared with the folder holding it (a venv mounted
    in the app folder is kept whole), and each of ``files`` with its own folder (the columnar store's files). A root inside another
    root is looked at once. Deletes nothing. ``os.lstat`` throughout: a directory entry's own stat has no device on Windows."""
    mounts = _mount_points()
    found: list[dict] = []
    complete = True
    skip_ids = set()
    for k in skip or ():
        with contextlib.suppress(OSError):
            ks = os.stat(k)
            skip_ids.add((ks.st_dev, ks.st_ino))

    def lst(p: str, follow: bool = False) -> os.stat_result | None:
        try:
            return os.stat(p) if follow else os.lstat(p)
        except OSError:
            return None

    for p in [*(tops or ()), *(files or ())]:
        # the folder holding it is followed (a store folder linked to another drive is the operator's choice, as the watcher has it)
        try:
            tst = os.lstat(p)
        except FileNotFoundError:
            continue
        except OSError:
            found.append({"path": p, "why": "unreadable"})   # there, but not looked at: kept, and named (the watcher's own reason)
            continue
        up = lst(os.path.dirname(os.path.abspath(p)), follow=True)
        if up is None:
            complete = False
            continue
        why = _boundary_why(p, tst, up.st_dev, mounts)
        if why:
            found.append({"path": p, "why": why})
            roots = [r for r in roots if os.path.abspath(r) != os.path.abspath(p)]
    real_roots = [os.path.realpath(r) for r in roots]
    skip_real = {os.path.realpath(k) for k in skip or ()}
    # a root inside another root is looked at once, with the outer one; one the outer scan does not enter (kept with it) by itself
    roots = [r for r, rr in zip(roots, real_roots, strict=True)
             if rr in skip_real or not any(o != rr and rr.startswith(os.path.join(o, "")) for o in real_roots)]
    held_real = [os.path.realpath(h) if h else "" for h in held or ()]   # the data folder first, then the store ("" when none)
    deadline = time.monotonic() + _BOUNDARY_MAX_SECONDS
    dirs_seen = 0
    for root in roots:
        top = lst(root, follow=True)   # the folder the root leads to: a data folder linked to another drive is the operator's choice
        if top is None:
            continue
        stack = [root]
        while stack:
            if dirs_seen >= _BOUNDARY_MAX_DIRS or time.monotonic() > deadline:
                return _named_once(found), False
            d = stack.pop()
            dirs_seen += 1
            try:
                names = os.listdir(d)
            except OSError:
                complete = False
                continue
            for i, nm in enumerate(names):
                if i % 2000 == 1999 and time.monotonic() > deadline:
                    return _named_once(found), False
                path = os.path.join(d, nm)
                try:
                    st = os.lstat(path)
                except FileNotFoundError:
                    continue
                except OSError:
                    st = None
                if st is not None and stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) in skip_ids:
                    continue  # kept anyway (row 524): said as kept there, never here
                why = _boundary_why(path, st, top.st_dev, mounts)
                if why and why not in ("unreadable", "reparse_point") and any(held_real):
                    rp = os.path.realpath(path)
                    if held_real[0] and rp == held_real[0]:
                        continue   # the data folder wiped on purpose: its own lines say what goes (row 524)
                    if any(h and (h == rp or h.startswith(os.path.join(rp, ""))) for h in held_real):
                        why = "holds_wiped"   # it is the store, or holds what is wiped: named as such, the rest of it untouched
                if why:
                    found.append({"path": path, "why": why})
                elif st is not None and stat.S_ISDIR(st.st_mode):
                    stack.append(path)
    return _named_once(found), complete


def _named_once(found: list[dict]) -> list[dict]:
    unique: dict[str, dict] = {}
    for f in found:
        unique.setdefault(f["path"], f)   # named once, at its first place
    return list(unique.values())



#: Row 1288: why an app folder asked for in Full or Secure mode is kept. Each is said x12 (``NOTE_APP_FOLDER_REFUSED``).
APP_FOLDER_REFUSALS = ("links_unread", "python_packages", "installed_packages", "interpreter_folder", "home", "root", "not_identified")
_PACKAGES_NAMES = ("site-packages", "dist-packages")
#: The folders the app's own installers put a Python in, inside the app folder (install-offline.sh, the older install.ps1).
_INSTALLER_RUNTIMES = (".python-runtime", ".python-x64")


def _same_or_under(path: str, folder: str) -> bool:
    """``path`` is ``folder`` or below it, spelled after both are resolved (a link, ``..``) and compared case-blind on every system
    (a case-insensitive disk on macOS as on Windows): for a check that refuses, where the looser match is the safe one (an
    exemption uses :func:`_exactly_under`)."""
    a, b = os.path.realpath(path).casefold(), os.path.realpath(folder).casefold()
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def _exactly_under(path: str, folder: str) -> bool:
    """As :func:`_same_or_under`, but case-blind only where the system's own path rules are (Windows): used for an exemption,
    where the looser match would be the unsafe one."""
    a, b = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(folder))
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def _interpreter_folders() -> list[str]:
    """The folders the running Python and its installs live in: its prefixes and every packages folder it reads."""
    import site
    import sysconfig

    out = {sys.prefix, sys.base_prefix, sys.exec_prefix, getattr(sys, "base_exec_prefix", sys.exec_prefix)}
    with contextlib.suppress(Exception):
        out.update(site.getsitepackages())
    with contextlib.suppress(Exception):
        out.add(site.getusersitepackages())
    for key in ("purelib", "platlib", "stdlib", "platstdlib"):
        with contextlib.suppress(Exception):
            out.add(sysconfig.get_paths()[key])
    return [p for p in out if p]


def _is_app_pyproject(folder: str) -> bool:
    """The folder's ``pyproject.toml`` names this app's distribution (``open-omniscience``): a wheel never ships one at the top
    of a packages folder, and another project's names itself."""
    try:
        with open(os.path.join(folder, "pyproject.toml"), encoding="utf-8") as f:
            text = f.read(1 << 20)
    except OSError:
        return False
    return re.search(r'(?m)^\s*name\s*=\s*["\']open-omniscience["\']\s*$', text) is not None


def _has_app_files(root: Path) -> bool:
    """``root`` holds the app's ``install.sh``, ``src/safety/uninstall.py`` and a ``pyproject.toml`` naming the app."""
    real = os.path.realpath(root)
    return (os.path.isfile(os.path.join(real, "install.sh")) and os.path.isfile(os.path.join(real, "src", "safety", "uninstall.py"))
            and _is_app_pyproject(real))


def _is_real_venv(path: str) -> bool:
    """A ``.venv`` folder that is really there, at that place: not itself a link, nor a junction (its resolved place is its folder's
    resolved place plus its name; a link ABOVE it, such as macOS /tmp, is fine). The watcher's rmtree never follows a link, so a
    linked one would be said to go and stay."""
    return (os.path.isdir(path) and not os.path.islink(path)
            and os.path.normcase(os.path.realpath(path))
            == os.path.normcase(os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(path))), os.path.basename(path))))


def _under_by_identity(path: str, folder: str) -> bool:
    """``path`` is ``folder`` or under it, by the identity of each folder above it (as the watcher keeps folders), never by
    spelling. False when it cannot be told: used to say a folder STAYS, so the unsure answer is "it may not"."""
    try:
        want = os.stat(folder)
        cur = os.path.realpath(path)
        while True:
            st = os.stat(cur)
            if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
                return True
            up = os.path.dirname(cur)
            if up == cur:
                return False
            cur = up
    except OSError:
        return False


def _links_to_folder(venv: Path) -> bool:
    """``venv`` is a link (or a junction) to a folder that is there: not a real .venv."""
    try:
        return (not _is_real_venv(str(venv)) and (venv.is_symlink() or venv.is_dir())
                and os.path.isdir(os.path.realpath(venv)))
    except OSError:
        return False


def _venv_link(venv: Path, root: Path, folder_goes: bool, kept: list | None = None) -> str | None:
    """Row 1288: ``venv`` when it is a link (or a junction) to a folder that stays: never removed through the link. None for a real
    .venv, a plain file, a dangling link, or a link into the app folder when that folder goes (its target goes with it), unless
    the target is in a folder kept inside it (row 524's ``kept``)."""
    try:
        if _is_real_venv(str(venv)) or not (venv.is_symlink() or venv.is_dir()):
            return None
        target = os.path.realpath(venv)
        if not os.path.isdir(target):
            return None
        if (folder_goes and _inside(target, str(root))  # by identity, as the watcher removes it (unsure: inside, nothing said to stay)
                and not any(_under_by_identity(target, k) for k in kept or ())):
            return None
        return str(venv)
    except OSError:
        return None


def _venv_base(real: str) -> str | None:
    """The Python the folder's own ``.venv`` was built on, when it sits inside the folder (the offline installer's bundled
    runtime, ``.python-runtime``; an older Windows installer's ``.python-x64``): part of the app's own install, so it goes with
    it. Read from ``.venv/pyvenv.cfg``'s ``home``, and only when it sits in one of those two installer folders: any other Python
    in the folder (a conda the user put there) is someone else's and keeps the folder. None otherwise."""
    try:
        with open(os.path.join(real, ".venv", "pyvenv.cfg"), encoding="utf-8") as f:
            for line in f.read(1 << 16).splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip().casefold() == "home":
                    home = os.path.realpath(value.strip())
                    base = os.path.dirname(home) if os.path.basename(home).casefold() in ("bin", "scripts") else home
                    rel = os.path.relpath(base, real).replace("\\", "/").split("/")
                    if (os.path.isdir(base) and not os.path.samefile(base, real) and _exactly_under(base, real)
                            and rel[0] in _INSTALLER_RUNTIMES):
                        return base
    except (OSError, ValueError):
        return None
    return None


def _app_env_skip(root: Path, others: list[str | None] | None = None) -> list[list]:
    """Row 1302 (R1145): ``[path, st_dev, st_ino]`` of the folders in the app folder that are not looked into for a Python
    environment somebody else made: its own ``.venv`` (a real folder at that place) and the installer's Python that ``.venv`` was
    built on, and ``others`` (the data folder and the columnar store). One with no file number (0, as some network drives say) is
    left out: every folder there would match it."""
    real = os.path.realpath(root)
    own = os.path.join(real, ".venv")
    out: list[list] = []
    for p in ([own, _venv_base(real)] if _is_real_venv(own) else []) + (others or []):
        if p:
            with contextlib.suppress(OSError):
                st = os.stat(p)
                if st.st_ino:
                    out.append([os.path.realpath(p), st.st_dev, st.st_ino])
    return out


def app_folder_refusal(root: Path, *, skip: set[tuple[int, int]] | None = None, environments: bool = True) -> str | None:
    """Row 1288: None when ``root`` is positively the app's own install folder and may be removed whole; otherwise why it may not
    (one of :data:`APP_FOLDER_REFUSALS`). Positively the app's: it holds the app's ``install.sh``, ``src/safety/uninstall.py`` and
    a ``pyproject.toml`` naming ``open-omniscience``, and no installed package's ``*.dist-info`` (a ``pip install --target``
    folder); it is not a Python packages folder nor inside one, it is not inside an interpreter's folder and holds none other
    than its own ``.venv``'s, and it is not, nor holds, the home folder or a drive or file system root. Row 1302 (R1145): nor does
    it hold any other Python environment, running or not (:func:`src.safety.python_envs.python_environment_in`; ``skip`` as
    :func:`_app_env_skip` gives it; ``environments=False`` where the folder is not to be removed, so nothing in it is looked for).
    Fails safe: a check that cannot be made refuses."""
    try:
        real = os.path.realpath(root)
        own_venv = os.path.join(real, ".venv")
        if os.path.dirname(real) == real or os.path.splitdrive(real)[1] in ("", os.sep, "/"):
            return "root"
        home = os.path.expanduser("~")
        if home and home != "~" and _same_or_under(home, real):
            return "home"
        names = {n.casefold() for n in _PACKAGES_NAMES}
        if {x.casefold() for x in Path(real).parts} & names:
            return "python_packages"
        if os.path.isdir(real) and any(e.casefold().endswith(".dist-info") for e in os.listdir(real)):
            return "installed_packages"  # packages installed straight into it (pip install --target, a prefix)
        own_runtime = _venv_base(real)
        # its own .venv only when it is a real folder at that place (a .venv linked to the folder or above it exempts nothing)
        if not _is_real_venv(own_venv):
            own_venv, own_runtime = os.path.join(real, ".venv-not-its-own"), None  # nor the Python its config names
        # every match is weighed before one is said, packages folders first, so the reason (and the virtualenv's fate and the pip
        # advice that follow it) never depends on the order a set gives
        matched = set()
        for p in sorted(_interpreter_folders()):
            if _exactly_under(p, own_venv) or (own_runtime and _exactly_under(p, own_runtime)):
                continue
            if _same_or_under(real, p) or _same_or_under(p, real):
                matched.add("python_packages" if os.path.basename(os.path.realpath(p)).casefold() in names
                            else "interpreter_folder")
        if matched:
            return "python_packages" if "python_packages" in matched else "interpreter_folder"
        if not _has_app_files(Path(real)):
            return "not_identified"
        if environments:
            mounts = _mount_points()
            if python_envs.python_environment_in(real, {(d, i) for _p, d, i in _app_env_skip(root)} if skip is None else skip,
                                                 lambda p, st, dev: _boundary_why(p, st, dev, mounts)):
                return "interpreter_folder"
        return None
    except Exception:  # noqa: BLE001 - fail safe: a folder that cannot be checked is kept
        return "not_identified"


def _inside(path: str, folder: str) -> bool:
    """True when ``path`` resolves to ``folder`` or a place under it: decided by the identity of each folder above it, never by
    spelling (a case-insensitive disk or a link makes two spellings of one folder), as the watcher decides it."""
    try:
        want = os.stat(folder)
        cur = os.path.realpath(path)
        while True:
            st = os.lstat(cur)
            if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
                return True
            up = os.path.dirname(cur)
            if up == cur:
                return False
            cur = up
    except OSError:
        return True  # cannot be told: treated as inside, so it is named as kept (the watcher keeps the app folder then)


def _folder_handles() -> bool:
    """Whether this system can remove a folder's entries by folder handle (the watcher's own test, R867 (c))."""
    return (os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
            and os.rmdir in os.supports_dir_fd and os.listdir in os.supports_fd)


def _library_plan(data: str | None, *, wiping: bool, broad: bool, venv: str | None = None, app: str | None = None,
                  ticked: bool | str = False) -> dict | None:
    """Row 1499: :func:`src.safety.uninstall_library.plan_library`; a library that cannot be looked for is said as not erased."""
    from src.safety.uninstall_library import plan_library

    try:
        return plan_library(data, wiping=wiping, broad=broad, venv=venv, app=app, ticked=ticked)
    except Exception as exc:  # noqa: BLE001 - an uninstall is never stopped by it
        _LOG.warning("uninstall: the library could not be looked for (%s)", type(exc).__name__)
        return {"what": "not_erased", "why": "not_known", "path": None, "form": None, "ident": None, "copies": [], "in_app": False,
                "files": [], "can_erase": False} if wiping else None


def _linked_into(app: str, venv: str | None, folders: list[str], *, apart: list[str], library: str | None) -> list[Found] | None:
    """Row 1652: :func:`src.safety.uninstall_links.linked_into`; None, and the app folder and its .venv stay whole, when it cannot be told."""
    from src.safety.uninstall_links import linked_into

    try:
        return linked_into(app, venv, folders, apart=apart, library=library)
    except Exception as exc:  # noqa: BLE001 - an uninstall is never stopped by it, and nothing is deleted on a guess
        _LOG.warning("uninstall: the links in the data folder could not be looked at (%s)", type(exc).__name__)
        return None


def _library_parts(plan: dict) -> list[dict]:
    """Row 1499: the sentences on a library outside the data folder (one kept inside the app folder is in ``kept_inside``)."""
    from src.safety.uninstall_library import (
        FILES_NAMED,
        NOTE_FILE_ERASED,
        NOTE_FILE_LEFT,
        NOTE_LIBRARY_COPIES,
        note_key,
    )

    lib = plan.get("library")
    if not lib:
        return []
    # with no folder handles the app folder is kept whole, and the answer names nothing of ``kept_inside``
    inside = not plan.get("app_folder_kept") and any(k.get("what") == "library" for k in plan.get("kept_inside") or ())
    out = [] if lib["what"] == "copies" or lib["what"] == "keep" and inside else [_part(note_key(lib), **({"path": str(lib["path"])} if lib["path"] else {}))]
    if lib["copies"] and plan.get("wipe_data"):
        out.append(_part(NOTE_LIBRARY_COPIES, path=str(lib["path"]), n=str(len(lib["copies"]))))
    out += [_part(NOTE_FILE_ERASED if erased else NOTE_FILE_LEFT, path=str(f)) for f, erased in lib["files"][:FILES_NAMED]]
    return out


def _venv_data_parts(plan: dict) -> list[dict]:
    """Row 1506: a .venv kept for what is inside it; a library kept with the data says it in its own sentence."""
    if not plan.get("venv_data") or (plan.get("library") or {}).get("why") == "venv_kept":
        return []
    return [_part(NOTE_VENV_DATA, path=str(plan["venv_data"]))]


def _keep_dirs(plan: dict) -> list:
    """Row 524 (R867): the data folder and the columnar store with their identity now, for the watcher, which keeps either one
    that is inside the app folder and still there after the wipe (kept on purpose, or left by the erase)."""
    out = []
    named = [("data", plan.get("data_dir")), ("store", plan.get("store_dir")), ("venv", plan.get("venv_data"))]   # row 1506: kept whole
    named += [(k["what"], k["path"]) for k in plan.get("kept_inside") or ()
              if k["what"] != "library" and k["path"] not in (named[0][1], named[1][1])]   # the library's file: keep_entries, below
    for what, p in named:  # with this install's other data folder, when the plan says it is kept
        if not p:
            continue
        try:
            st = os.stat(p)
        except OSError:
            st = None
        # a folder that is not there now, or cannot be looked at, is handed with an identity no folder has: if one is under its
        # name inside the app folder by the time the watcher runs, it was put there after, and the watcher keeps the app folder
        # (row 521 security reads: never removed with it while the log says nothing in it was touched)
        out.append([what, p, st.st_dev if st else -1, st.st_ino if st else -1])
    from src.safety.uninstall_library import keep_entries

    return [*out, *keep_entries(plan.get("library"))]   # row 1499: its file, with its logs beside it


def _system_python() -> str:
    """A Python that will survive the venv removal (prefer the OS one)."""
    for cand in ("/usr/bin/python3", "/usr/local/bin/python3"):
        if Path(cand).exists():
            return cand
    return shutil.which("python3") or sys.executable


# Row 521 (h): what the watcher's handle walk (row 520) needs, asked of a candidate interpreter as the watcher itself decides it.
_HANDLE_WALK_PROBE = (
    "import os\n"
    "ok = (hasattr(os, 'O_DIRECTORY') and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd\n"
    "      and os.unlink in os.supports_dir_fd and os.rmdir in os.supports_dir_fd and os.mkdir in os.supports_dir_fd\n"
    "      and os.listdir in os.supports_fd)\n"
    "print('handles' if ok else 'paths')\n"
)


def _python_candidates() -> list[str]:
    """The app's own interpreter first (its base, which outlives the venv), then the usual system ones."""
    out: list[str] = []
    for c in (getattr(sys, "_base_executable", None), os.path.realpath(sys.executable), "/usr/bin/python3",
              "/usr/local/bin/python3", "/opt/homebrew/bin/python3", shutil.which("python3")):
        if c and c not in out:
            out.append(c)
    return out


def _walks_by_handle(python: str) -> bool:
    try:
        from src.llm.model_store import child_env

        r = subprocess.run([python, "-I", "-c", _HANDLE_WALK_PROBE], capture_output=True, text=True, timeout=10,
                           env=child_env(), stdin=subprocess.DEVNULL)
        return r.returncode == 0 and r.stdout.strip() == "handles"
    except Exception:  # noqa: BLE001 - a probe that cannot run says nothing: that interpreter is not taken for the handle walk
        return False


def _watcher_python(plan: dict) -> str:
    """Row 521 (h): an interpreter that survives the uninstall and can walk the data folder by handle, the app's own first;
    the system one as before when none can (the watcher then says its walk went by path)."""
    # a broad data folder (the home folder) is wiped by the app's own names only, so interpreters under it outlive the erase
    broad = bool((plan.get("data_scope") or {}).get("broad"))
    removed = [os.path.realpath(p) for p in (plan.get("venv"), plan.get("app_folder"), None if broad else plan.get("wipe_data_dir"))
               if p]

    def survives(c: str) -> bool:
        rc = os.path.realpath(c)
        return os.path.isfile(rc) and not any(rc == r or rc.startswith(r.rstrip(os.sep) + os.sep) for r in removed)

    if os.name != "posix":
        # Row 595 (security read): in a virtual environment on Windows sys.executable is a redirector that starts the real interpreter
        # as its child and may hold it in a job that ends with it; the watcher is standard library only, so it runs on the base
        # interpreter when there is one, another file than sys.executable, that the uninstall does not remove. NOT verified on Windows
        # with a virtual environment. Otherwise the choice is as before.
        base = getattr(sys, "_base_executable", None)
        if (os.name == "nt" and isinstance(base, str) and base and survives(base)
                and os.path.normcase(os.path.realpath(base)) != os.path.normcase(os.path.realpath(sys.executable))):
            return base
        return _system_python()

    alive = [os.path.realpath(c) for c in _python_candidates() if survives(c)]
    for c in alive:
        if _walks_by_handle(c):
            return c
    # none walks by handle: one that outlives the uninstall all the same (the watcher says its walk went by path)
    fallback = _system_python()
    return fallback if survives(fallback) or not alive else alive[0]


def _lane_names() -> list[str]:
    """The lane database file names, from the lane registry (each with its own salt page)."""
    try:
        from src.versioned.lanes import all_lanes

        return [spec.filename for spec in all_lanes()]
    except Exception:  # noqa: BLE001 - the registry's names as of writing; a whole rewrite is the slow fallback, never a skip
        return ["wiki.db", "law.db", "osm.db", "medical.db"]


def _app_only(scope: dict | None) -> dict | None:
    """The app's own names for the watcher when the data folder is broad (R711), else None (the folder is removed whole)."""
    if not scope or not scope.get("broad"):
        return None
    from src.safety.data_scope import owned_spec

    # R807 (3): no key paths or suffixes here any more: the watcher reaches the app's key files by the exact names in keys_spec.
    return {**owned_spec(shared=True), "reason": scope.get("reason")}


def _kept_copies(wipe_dir: str | None) -> dict:
    """Row 1623 (R1236): the copies ``migrate-countries`` kept in the data folder, for the watcher: those it takes, those behind a link
    or on another drive, which it never enters and names, and the folders that could not be looked at in time."""
    if not wipe_dir:
        return {}
    from src.safety.data_scope import data_folder_stems, kept_copies

    found, unseen = kept_copies(Path(wipe_dir), data_folder_stems())
    return {"kept_copies": [c.name for c in found if c.direct], "kept_linked": [[c.real, c.other_drive] for c in found if not c.direct], "kept_unchecked": unseen}


def _shaped_spec(scope: dict | None) -> dict:
    """Row 378 (R836, R837): the first-level shapes of the shaped folders for the watcher (src/safety/data_scope.py), without the
    bare generic names in a broad data folder."""
    from src.safety.data_scope import shaped_spec

    return shaped_spec(shared=bool(scope and scope.get("broad")))


def _hf_token_files() -> tuple[str, ...]:
    from src.safety.data_scope import HF_TOKEN_FILES

    return HF_TOKEN_FILES


def _keys_spec() -> dict:
    """R806 (2): what the watcher needs to tell the app's ``keys`` folder by its content (src/safety/data_scope.py)."""
    from src.safety.data_scope import APP_KEY_NAMES, KEYS_PENDING, KEYS_PENDING_RE

    return {"names": sorted(APP_KEY_NAMES), "pending": KEYS_PENDING, "pending_re": KEYS_PENDING_RE}


def _base_idents(payload: dict) -> dict:
    """Row 521 (g): the device and inode of the data folder and the columnar store as they resolve now (a folder set up as a
    link is followed: that is the operator's choice), so the watcher never follows another folder put under the same name."""
    out: dict = {}
    lib = payload.get("library") or {}
    for d in (payload.get("wipe_data_dir"), payload.get("wipe_store_dir"), lib.get("folder") if lib.get("erase") else None):
        if not d:
            continue
        try:
            st = os.stat(d)
        except FileNotFoundError:
            out[d] = "absent"   # not there: a folder that appears under this name later is not the one planned, never wiped
            continue
        except OSError:
            out[d] = None   # could not be pinned: the watcher leaves it and says so, never wipes it unpinned
            continue
        out[d] = [st.st_dev, st.st_ino]
    return out


#: Row 587: the watcher's source (about 86,000 characters) never rides in the command line. Windows caps a command line at
#: 32,767 characters (CreateProcess), so ``-c <source>`` failed there with WinError 206 every time and no uninstall mode could
#: start. The source is written whole to this file name in a private folder made for this one uninstall (mkdtemp: 0700 on POSIX,
#: the user's own temporary folder on Windows), synced and closed before the watcher starts, and the watcher removes the file
#: and the folder as its first act (the interpreter has read and compiled the whole file by then). ``python -m`` cannot do it:
#: the watcher runs a base or system interpreter that cannot import ``src`` under ``-I``, and ``src`` lives in the app folder
#: the watcher removes. The file holds the watcher's own (public) code only: never the evidence, which still goes over stdin.
WATCHER_SCRIPT_NAME = "oo_uninstall_watcher.py"
WATCHER_DIR_PREFIX = ".oo-uninstall-"
#: CreateProcess's limit on the whole command line (Windows); every platform is held to it, so a payload that grows past it
#: fails here, before anything is started, on the platform the tests run on too.
_COMMAND_LINE_MAX = 32767


#: Where the watcher's private folder is made: the system's temporary folder (None). The suites that stand a fake in for Popen set
#: it to the test's own folder (tests/conftest.py ``fake_watcher_spawn``), so no folder of public code is left in the real one.
_WATCHER_TMP_DIR: str | None = None


def _command_line_length(argv: list[str]) -> int:
    """An upper bound of the command line Windows builds from ``argv`` (list2cmdline quotes and escapes each argument), counted
    as Windows counts it: in UTF-16 code units, so a character outside the BMP in a path counts twice."""
    return len(subprocess.list2cmdline(argv).encode("utf-16-le", "surrogatepass")) // 2


def _write_watcher_script() -> Path:
    """The watcher's source in a new private folder: written whole, synced, closed. Raises :class:`OSError` with nothing left."""
    folder = Path(tempfile.mkdtemp(prefix=WATCHER_DIR_PREFIX, dir=_WATCHER_TMP_DIR))
    script = folder / WATCHER_SCRIPT_NAME
    try:
        fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
        try:
            data = _WATCHER_SRC.encode("utf-8")
            if os.write(fd, data) != len(data):
                raise OSError("the uninstall watcher's source was not written in full")
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        _remove_watcher_script(script)
        raise
    return script


def _remove_watcher_script(script: Path) -> None:
    with contextlib.suppress(OSError):
        os.unlink(script)
    with contextlib.suppress(OSError):
        os.rmdir(script.parent)


#: Windows process-creation flags (subprocess has them on Windows only): no console to close, its own Ctrl+C group, and out of the
#: app's job where the job allows it. Whether the watcher then outlives the server is what it answers itself, for the cases its check
#: sees (:func:`_popen_detached` lists those it does not see).
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
#: How long the server waits for the watcher to say whether it runs on its own (row 595); silence is "it does not".
_ON_ITS_OWN_WAIT_S = 30.0
#: The one byte that lets the watcher go on (row 595): sent after its "on its own"; end-of-input without it means erase nothing.
_GO = b"G"
#: How long a stopped watcher is waited for on a refusal; one that did not end by then is left (it has no go: it erases nothing).
_STOPPED_WAIT_S = 10.0


def _send_go(pipe) -> None:
    """Row 595 (security read): the go as ONE unbuffered write to the pipe itself, so a raise means the byte was not delivered. Through
    the pipe's buffer, a flush that raised once left the byte there and the close delivered it after the uninstall was refused.
    Raises :class:`OSError` unless the byte was written."""
    if os.write(pipe.fileno(), _GO) != len(_GO):
        raise OSError("the go was not written")


def _popen_detached(argv: list[str], env: dict) -> subprocess.Popen:
    """Row 595: start the watcher detached from the server. POSIX: its own session. Windows: no console, its own process group and,
    where the app's job allows it, out of that job; a job that refuses the breakaway (access denied) is tried without it, and the
    watcher then says itself whether that job would end it with the server (:func:`_confirm_on_its_own`).

    NOT seen by that check, stated: on POSIX a kill of the whole control group (a systemd service with KillMode=control-group, a
    container whose first process is the server); on Windows an outer job with kill-on-close around an inner one (only the innermost
    job is read), a launcher that ends its job explicitly, a "kill process tree", and a logoff or shutdown before the watcher is
    done. In each the watcher can still end with the app; its audit log then has no "done" line."""
    common: dict = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL, "env": env}
    if os.name != "nt":
        return subprocess.Popen(argv, start_new_session=True, **common)  # nosec B603
    flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(argv, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB, **common)  # nosec B603
    except PermissionError:
        # access denied (ERROR_ACCESS_DENIED is a PermissionError): a job that does not allow breakaway. By its class alone: nothing
        # of the error is read or kept. Any other error is raised; a second refusal below is raised too.
        pass
    return subprocess.Popen(argv, creationflags=flags, **common)  # nosec B603


def _confirm_on_its_own(proc, wait_s: float = _ON_ITS_OWN_WAIT_S) -> bool:
    """Row 595: the watcher's own word, on its stdout, that it will outlive the server; anything else (another answer, silence
    within ``wait_s``, a watcher that ended) is "it will not". Never raises."""
    out = getattr(proc, "stdout", None)
    if out is None:
        return False
    line: list[bytes] = []

    def _read() -> None:
        # read once, then closed HERE: the watcher sends nothing more (its stdout goes nowhere after its answer). Closing it from
        # another thread waits for this read, so for as long as a silent watcher lives; nobody else closes it (security read).
        try:
            with contextlib.suppress(Exception):
                line.append(out.readline(64))
        finally:
            with contextlib.suppress(Exception):
                out.close()

    reader = threading.Thread(target=_read, name="oo-uninstall-confirm", daemon=True)
    reader.start()
    reader.join(wait_s)
    if reader.is_alive():
        return False  # silence; the daemon thread keeps the pipe and closes it when the watcher ends
    return bool(line) and line[0].strip() == b"OO-WATCHER on-its-own"


def _default_spawn(plan: dict, server_pid: int) -> None:
    """Launch the detached watcher that removes the planned paths after the server exits."""
    if any(p and not os.path.isabs(p) for p in (plan.get("wipe_data_dir"), plan.get("wipe_store_dir"))):
        # row 1391: the watcher works from the home folder, so it would look for such a folder there, or not find it
        raise RuntimeError("the uninstall watcher cannot be started: a folder to erase has no full path; nothing was erased or removed")
    from src.safety.uninstall_library import watcher_library

    payload = {
        "files": plan["launchers"],
        "venv": plan["venv"],
        "app_folder": plan.get("app_folder"),
        "app_env_skip": plan.get("app_env_skip") or [],  # row 1302: the app's own environments, by identity
        "app_folder_ident": plan.get("app_folder_ident"),  # row 1288: the watcher removes the folder only if it is still this one
        "keep_dirs": _keep_dirs(plan) if plan.get("app_folder") or plan.get("venv") else [],  # rows 524, 1506: never removed with either
        "linked_names": plan.get("linked_names") or [],  # row 1652: with the logs of each, also one made while the app stops
        "wipe_data_dir": plan.get("wipe_data_dir"),
        "wipe_store_dir": plan.get("wipe_store_dir"),  # OO_COLUMNAR_DIR override, if set
        "library": watcher_library(plan.get("library")),  # row 1499: the library outside the data folder
        "wipe_asked": bool(plan.get("wipe_data")),
        "passes": plan.get("passes"),  # optional free-space scrub (1/3/8)
        "enc_names": _lane_names(),  # row 30: the lane databases, header-only like the corpus
        "app_only": _app_only(plan.get("data_scope")),  # R711: a broad data folder is wiped by the app's own names only
        "keys_spec": _keys_spec(),  # R806 (2): keys is the app's by its content, read by the watcher when it wipes
        "shaped_spec": _shaped_spec(plan.get("data_scope")),  # row 378 (R836): the shaped folders, judged entry by entry
        **_kept_copies(plan.get("wipe_data_dir")),  # row 1623: the migration's copy of the library in the data folder
        "hf_token_files": list(_hf_token_files()),  # row 378: wiped first, with the key material
        "audit_log": plan.get("audit_log"),
    }
    # Row 515: what the last line may say. Row 519 (R866 08:33Z): the evidence (with its per-erase key and MAC) never rides in the
    # command line, which other local processes can read for the watcher's whole life. Row 587: nor does the rest of the plan
    # (its paths come from the request): the whole plan goes over the watcher's stdin as one line, read once and held in memory.
    payload.update(_db_evidence(plan["wipe_data_dir"]) if plan.get("wipe_data_dir") else {})
    if (payload["library"] or {}).get("erase") and "db_evidence" not in payload:   # row 1499: the same evidence, for the file where it is
        ev = _db_evidence(payload["library"]["folder"]).get("db_evidence")
        payload.update({"db_evidence": ev} if ev else {})
    payload["confirm_on_its_own"] = True   # row 595
    payload["base_idents"] = _base_idents(payload)
    if "__PID_PROBE__" in _WATCHER_SRC or "__PYTHON_ENVS__" in _WATCHER_SRC:
        # Without the probe the watcher cannot wait for the server, and erasing while the server still writes is the one outcome
        # this must never have: nothing is started, nothing is erased, and the caller reports the failure.
        raise RuntimeError("the uninstall watcher cannot be started: its liveness probe's source is missing from this install")
    # The watcher outlives the app and has no use for the passphrase: it is not handed the server's copy (``child_env``).
    from src.llm.model_store import child_env

    python = _watcher_python(plan)
    try:
        script = _write_watcher_script()
    except OSError:
        # the temp folder full, read-only or missing: said without its path (R734/R736), and nothing was started or latched
        raise RuntimeError("the uninstall watcher cannot be started: its file could not be written to the temporary folder") from None
    try:
        argv = [python, "-I", str(script), str(server_pid)]   # the plan goes over stdin, below
        if _command_line_length(argv) >= _COMMAND_LINE_MAX:
            # Row 587: refused before anything starts, on every platform, never a spawn that fails on Windows alone
            raise RuntimeError("the uninstall watcher cannot be started: its command line is longer than Windows allows")
        proc = _popen_detached(argv, child_env())
    except BaseException:
        _remove_watcher_script(script)   # nothing started: nothing left behind either
        raise
    pipe = getattr(proc, "stdin", None)
    try:   # the watcher reads its plan first, before it answers, so a plan past the pipe's buffer is taken as it goes
        if pipe is not None:
            pipe.write((json.dumps(payload) + "\n").encode("ascii"))
            pipe.flush()
    except OSError:
        # a watcher that did not get its plan removes nothing: the uninstall fails here, before the latch, and says so
        with contextlib.suppress(OSError):
            pipe.close()  # type: ignore[union-attr]
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=_STOPPED_WAIT_S)
        with contextlib.suppress(Exception):
            getattr(proc, "stdout", None).close()  # type: ignore[union-attr]  # nothing reads it yet: this close cannot wait
        _remove_watcher_script(script)
        raise RuntimeError("the uninstall watcher cannot be started: its plan could not be handed to it; nothing was erased or "
                           "removed") from None
    on_its_own = _confirm_on_its_own(proc)
    try:
        # Row 595 (security read): the watcher erases nothing until it reads this "go", sent only once it has said it runs on its own.
        # A kill that does not take, a server that dies here, a pipe that breaks: each is end-of-input without "go", and nothing is
        # erased. The plan was flushed whole above, so the pipe's buffer is empty and the go is the next byte the watcher reads.
        if on_its_own and pipe is not None:
            _send_go(pipe)
    except (OSError, ValueError):   # ValueError: a pipe already closed
        on_its_own = False
    finally:
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()
    if not on_its_own:
        # Row 595: a watcher that would end with the server erases nothing, after the page has said "will be overwritten". It is
        # stopped here, before the latch and the shutdown, and the uninstall fails: nothing erased, nothing said as done.
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=_STOPPED_WAIT_S)
        # its stdout is not closed here: the thread that reads it does (:func:`_confirm_on_its_own`), and a close from here would wait
        # for a watcher that says nothing and did not end
        _remove_watcher_script(script)
        raise RuntimeError("the uninstall watcher cannot be started on its own here (it would stop with the app): nothing was "
                           "erased or removed")


def _default_arm_shutdown(delay: float = 2.0) -> None:
    """Ask the server to exit gracefully so the watcher can proceed (DB closed first)."""
    def _stop() -> None:
        time.sleep(delay)
        # No disposal here (R689): the signal runs the lifespan shutdown, which stops the jobs and the collector first and disposes
        # after them, the one order every graceful stop takes (src/safety/shutdown.py).
        _LOG.warning("uninstall: stopping the server (graceful signal to self)")
        from src.safety.shutdown import stop_self

        stop_self()
    threading.Thread(target=_stop, name="oo-uninstall", daemon=True).start()


#: Row 499 (R861 e): the sentences of the note the Settings page shows when an uninstall is asked for. Each is a translation key
#: (the page renders ``note_parts`` through OOI18N.tf); ``note`` keeps the same sentences in English for API callers.
#: Row 1288: opens the answer when nothing goes because what is there is kept (the reasons follow it), never "delete it manually".
NOTE_NOTHING_WILL_BE_REMOVED = "Nothing will be removed."
#: Row 1288: a .venv kept with the folder it is in.
NOTE_VENV_KEPT = "The virtualenv {path} is kept: the folder it is in is not the app's own install folder."
#: Row 1506: a .venv of the app's own, kept because this install's data is inside it.
NOTE_VENV_DATA = "The virtualenv {path} is kept: some of your data is inside it."
#: Row 1288: a .venv that is a link: what it points to is never removed.
NOTE_VENV_LINK = "{path} is a link: the virtualenv it points to is not removed."
NOTE_STOP_LAUNCHERS_AND_FOLDER = "The app will stop in a moment, then the desktop launchers will be removed and the app folder deleted."
NOTE_NOTHING_TO_REMOVE = "Nothing to remove (no virtualenv or launchers found). Delete the app folder manually if needed."
NOTE_STOP = "The app will stop in a moment, then the virtualenv and desktop launchers will be removed."
#: Row 1288: said when the .venv there is kept (``venv_kept``): only the launchers go.
NOTE_STOP_LAUNCHERS = "The app will stop in a moment, then the desktop launchers will be removed."
NOTE_STOP_AND_FOLDER = ("The app will stop in a moment, then the virtualenv and desktop launchers will be removed and the app "
                        "folder deleted.")
NOTE_DATA_WILL_BE_OVERWRITTEN = ("Your data and keys will be overwritten (irreversible); the uninstall log records whether every "
                                 "file was.")
#: R1208: the data is wiped and a file of the library outside the data folder is not.
NOTE_DATA_BUT_LIBRARY = ("The app's files and keys in the data folder {path} will be overwritten and deleted (irreversible), but not "
                         "every file of your library will be: see below.")
NOTE_DATA_ERASED_EARLIER = "Your data was already erased by the wipe earlier in this session."
NOTE_DATA_KEPT = "Your data is KEPT (use Secure mode, or Panic wipe, to erase it)."
NOTE_LOG_PATH = "An uninstall log is written to {path}."
#: Row 524 (R867): a data folder or columnar store inside the app folder is kept, said before the user confirms and again here.
NOTE_KEPT_INSIDE = {
    "data": "Your data at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.",
    "linked": "Your data at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.",   # row 1652
    "store": "Your columnar store at {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.",
    "library": "Your library file {path} is inside the app folder and is kept: the rest of the app folder is deleted around it.",
}
NOTE_KEPT_AFTER_WIPE = ("The folder {path} inside the app folder is kept after the wipe, with anything in it the app did not "
                        "write: the rest of the app folder is deleted around it.")
NOTE_KEPT_BUT_LIBRARY = ("The folder {path} is inside the app folder and is kept, except your library file, which is erased: the rest of the "
                         "app folder is deleted around it.")
#: Row 1652: the app folder, or its .venv, kept because what a link in the data folder leads to could not be told.
NOTE_LINKS_UNREAD = ("{path} is kept: the links in your data folder could not all be checked, so some of your data may be inside it. "
                     "You can try again later.")
#: Row 1288: the app folder asked for is kept, and why.
NOTE_APP_FOLDER_REFUSED = {
    "python_packages": ("The app folder {path} is kept: it is, or holds, a Python packages folder that other programs use too "
                        "(the app was installed with pip). To remove the app there, run: pip uninstall open-omniscience"),
    "installed_packages": ("The app folder {path} is kept: Python packages were installed straight into it (it holds their "
                           ".dist-info folders), so other programs may use what is in it."),
    "interpreter_folder": ("The app folder {path} is kept: it sits inside a Python installation's folder, or holds a Python "
                           "environment other than its own .venv, so it is not deleted."),
    "links_unread": NOTE_LINKS_UNREAD,
    "home": "The app folder {path} is kept: it is, or holds, your home folder.",
    "root": "The app folder {path} is kept: it is the root of a drive or of the file system.",
    "not_identified": ("The app folder {path} is kept: it could not be identified as this app's own install folder, so it is "
                       "not deleted."),
}
NOTE_APP_FOLDER_KEPT = ("The app folder {path} is kept: your data is inside it, and this system cannot delete the rest of it "
                        "safely.")

#: Row 1289 (R1135): an item the removal keeps because it never crosses a device boundary, by why (``_boundary_why``).
NOTE_BOUNDARY_KEPT = {
    "other_device": ("{path} is on another disk or file system: it is kept, untouched (the uninstall never crosses into another "
                     "disk)."),
    "mount_point": "{path} is a mount point: it is kept, untouched (the uninstall never crosses into another disk).",
    "reparse_point": ("{path} is a junction or another reparse point: it is kept, untouched (the uninstall never crosses into "
                      "another disk)."),
    "unreadable": "{path} could not be looked at: it is kept, untouched.",
    "links_unread": NOTE_LINKS_UNREAD,
    "holds_wiped": ("{path} is on another disk or is a mount point, and holds your data folder or columnar store: those are wiped "
                    "as planned, and everything else in it is kept, untouched."),
}
NOTE_BOUNDARY_MORE = "Other such items kept untouched: {n}. The uninstall log names them."
NOTE_BOUNDARY_UNCHECKED = ("Not every folder could be checked now: anything on another disk, a mount point or a junction found when "
                           "the uninstall runs is kept untouched, and the uninstall log names it.")


def _boundary_parts(plan: dict) -> list[dict]:
    """Row 1289: the sentences naming what is kept at a device boundary (plan, scheduled note)."""
    out = [_part(NOTE_BOUNDARY_KEPT[b["why"]], path=str(b["path"])) for b in plan.get("boundary_kept") or ()
           if b.get("why") in NOTE_BOUNDARY_KEPT]
    if plan.get("boundary_more"):
        out.append(_part(NOTE_BOUNDARY_MORE, n=str(plan["boundary_more"])))
    if plan.get("boundary_checked") is False:
        out.append(_part(NOTE_BOUNDARY_UNCHECKED))
    return out


def _part(key: str, **values: str) -> dict:
    return {"i18n": key, "vars": values} if values else {"i18n": key}


def _note_fields(parts: list[dict]) -> dict:
    """``note_parts`` for the page, ``note`` (the same sentences in English) for API callers."""
    text = " ".join(p["i18n"].format(**p.get("vars", {})) for p in parts)
    return {"note_parts": parts, "note": text}


OVERWRITE_LIMIT_PLAINTEXT = (
    "Your corpus is stored unencrypted, so its files will be overwritten in place and deleted once the app has stopped. "
    "Overwriting in place cannot guarantee erasure on SSD/flash or copy-on-write disks: a copy may survive there. For a "
    "guaranteed wipe, use full-disk encryption (LUKS/Qubes/Tails) and destroy its key.")
OVERWRITE_LIMIT_DATA_FOLDER = (
    "Once the app has stopped, the files in your data folder will be overwritten in place and deleted. Overwriting in place "
    "cannot guarantee erasure on SSD/flash or copy-on-write disks. For a guaranteed wipe, use full-disk encryption "
    "(LUKS/Qubes/Tails) and destroy its key.")
OVERWRITE_LIMIT_KEYED = (
    "Once the app has stopped, the corpus's key material will be overwritten first, then its files overwritten in place and "
    "deleted. Overwriting in place cannot guarantee erasure on SSD/flash or copy-on-write disks. For a guaranteed wipe, use "
    "full-disk encryption (LUKS/Qubes/Tails) and destroy its key.")


def _db_evidence(wipe_dir: str | Path | None) -> dict:
    """Row 515 (R865 a): what the watcher may say about the main database, read here while the app still runs. ``main_db_name``
    when the main database is a file at the TOP of the folder the erase wipes (the watcher tells that file by name and place,
    then by what its own handle reads); ``db_evidence`` only when R820/R821's evidence holds now (this installation's record, or a
    keyed read in this process, names the very file, and its header is not SQLite's): its (device, inode), which the watcher
    must find again through the handle that overwrites the file. Neither is the salt or any byte of the file (R828). A deeper
    file, a file elsewhere, another backend or any failure gives nothing, and the watcher then says it could not determine."""
    out: dict = {}
    try:
        from src.api.unlock import main_db_path
        from src.database import at_rest_state

        db = main_db_path()
        if db is None or not wipe_dir:
            return out
        dbr, wd = Path(db).resolve(), Path(wipe_dir).resolve()
        if dbr.parent != wd or not dbr.is_file():
            return out
        out["main_db_name"] = dbr.name
        before = at_rest_state._mark(Path(db))   # (device, inode, 16 bytes) from one descriptor, never an open and close (R789)
        claim, ev = at_rest_state.claim_with_evidence(Path(db))
        after = at_rest_state._mark(Path(db))
        if claim == "encrypted" and ev in ("key", "record") and before is not None and before == after:
            # Row 519 (R866 ii): the 16 bytes (the salt) never leave this process: the watcher gets a MAC of them under a key made
            # for this erase alone (R828's form), and matches the file it overwrites to it, so a reused inode is never taken for it
            import hashlib
            import hmac
            import secrets

            key = secrets.token_bytes(32)
            out["db_evidence"] = {"ident": [before[0], before[1]], "bind_key": key.hex(),
                                  "mac": hmac.new(key, before[2][:16], hashlib.sha256).hexdigest()}
    except Exception:  # noqa: BLE001 - no reading means no claim
        return {}
    return out


def _overwrite_note(wipe_dir: str | Path | None = None, broad: bool = False) -> str:
    """R861 (e), row 499: the honest limit, worded for the moment the erase is SCHEDULED (the watcher runs it after this process
    has gone), so nothing here says "destroyed" before it happened. "Encrypted" needs the R820/R821 evidence, which a header
    read is not (only a keyed open is), so this never says the corpus was encrypted: a plaintext main database (a positive
    header read) is worded "overwritten" (R815). The corpus is named only when its main database is a file INSIDE the folder
    the erase wipes (``wipe_dir``): a non-SQLite backend, a missing or empty file, a file elsewhere or no reading at all gets the
    neutral wording about the data folder, which claims nothing about the corpus or its key."""
    state = None
    try:
        from src.api.unlock import main_db_path
        from src.database.connect import is_encrypted_file

        db = main_db_path()
        inside = db is not None and (wipe_dir is None or Path(db).resolve().is_relative_to(Path(wipe_dir).resolve()))
        if inside and broad and db is not None and wipe_dir is not None and Path(db).resolve().parent != Path(wipe_dir).resolve():
            inside = False   # a folder the app does not own is wiped by its top-level names only (R711): a deeper file is kept
        state = is_encrypted_file(db) if (db is not None and inside) else None
    except Exception:  # noqa: BLE001 - no reading means no claim either way
        state = None
    if state is False:
        return OVERWRITE_LIMIT_PLAINTEXT
    if state is True:
        return OVERWRITE_LIMIT_KEYED
    return OVERWRITE_LIMIT_DATA_FOLDER


def overwrite_limit_fields(wipe_dir: str | Path | None = None, broad: bool = False) -> dict:
    """The honest limit for a data wipe: ``overwrite_limit`` in English for API callers, ``overwrite_limit_parts`` keyed for the
    page (the uninstall preview and the scheduled note both show it). ``broad``: the data folder is one the app does not own
    (R711), whose erase takes only the app's own names at its top."""
    key = _overwrite_note(wipe_dir, broad)
    return {"overwrite_limit": key, "overwrite_limit_parts": [_part(key)]}


def request_uninstall(*, confirm: bool, remove_folder: bool = False, wipe_data: bool = False, wipe_library: bool | str = False,
                      src_dir: Path | None = None, passes: int | None = None,
                      _spawn=_default_spawn, _arm_shutdown=_default_arm_shutdown) -> dict:
    """Schedule removal per the chosen mode, then stop the server.

    Requires ``confirm=True``. ``remove_folder``/``wipe_data`` select the mode
    (minimal/full/secure/custom — see the module docstring). ``passes`` (1/3/8, only
    meaningful when data is wiped) adds an optional free-space scrub in
    the watcher on top of the crypto-erase. The actual deletion happens in a detached
    watcher *after* this process exits. ``_spawn``/``_arm_shutdown`` are injected in tests
    so nothing is ever deleted there.
    """
    if not confirm:
        raise PermissionError("request_uninstall requires confirm=True")
    plan = plan_uninstall(src_dir, remove_folder=remove_folder, wipe_data=wipe_data, wipe_library=wipe_library)
    if passes is not None:
        plan["passes"] = passes  # honored by the watcher only when data is wiped
    if not plan["removable"]:
        # row 1288: a folder kept is said, with why, also when nothing else goes, and in every mode (a pip install's packages
        # folder is never "deleted manually")
        refused = plan.get("app_folder_refused") or plan.get("install_refused")
        return {**plan, "scheduled": False, "data_kept": not plan.get("data_erased_earlier"),  # nothing is wiped from here
                **_note_fields([_part(NOTE_NOTHING_WILL_BE_REMOVED if refused or plan.get("venv_kept") or plan.get("venv_link")
                                      or plan.get("venv_boundary") or plan.get("venv_data") or plan.get("folder_holds_data")
                                      else NOTE_NOTHING_TO_REMOVE)]
                               + ([_part(NOTE_APP_FOLDER_REFUSED[refused["why"]], path=str(refused["path"]))] if refused else [])
                               + ([_part(NOTE_VENV_KEPT, path=str(plan["venv_kept"]))] if plan.get("venv_kept") else [])
                               + _venv_data_parts(plan)
                               + ([_part(NOTE_VENV_LINK, path=str(plan["venv_link"]))] if plan.get("venv_link") else [])
                               + (_boundary_parts(plan) if plan.get("venv_boundary") else [])
                               + _library_parts(plan))}
    _spawn(plan, os.getpid())
    if plan.get("wipe_data_dir"):
        # R802 (4): the erase is under way from here (the watcher wipes once this process has gone): for the rest of this process nothing
        # in it writes into the data folder or makes it again, the shutdown's own writes included.
        from src.safety.crypto_erase import _latch

        _latch(Path(plan["wipe_data_dir"]))
    if (plan.get("library") or {}).get("what") == "erase":   # row 1499: nor is the library made again where it was
        from src.paths import latch_erased

        for side in ("", "-wal", "-shm", "-journal"):
            latch_erased(Path(plan["library"]["path"] + side))
    _arm_shutdown()
    _LOG.warning("uninstall scheduled: mode=%s venv=%s launchers=%d folder=%s data=%s",
                 plan["mode"], bool(plan["venv"]), len(plan["launchers"]),   # R734/R736: no path in the app's log
                 bool(plan.get("app_folder")), bool(plan.get("wipe_data_dir")))
    limit = overwrite_limit_fields(plan["wipe_data_dir"], bool((plan.get("data_scope") or {}).get("broad"))) if plan.get("wipe_data_dir") else {"overwrite_limit": None, "overwrite_limit_parts": []}
    # R861 (e), row 499: said when the erase is SCHEDULED, so it says what will be done, never the outcome (the erase can still end
    # partly overwritten or INCOMPLETE; the uninstall log says which). Sent as keyed sentences the page translates.
    # no virtualenv goes (one kept, a link, one on another disk, or none at all, as on a pip install): never "the virtualenv ... removed"
    no_venv = not (plan.get("venv") or plan.get("venv_in_folder"))
    folder_goes = plan.get("app_folder") and not plan.get("app_folder_kept")
    parts = [_part((NOTE_STOP_LAUNCHERS_AND_FOLDER if no_venv else NOTE_STOP_AND_FOLDER) if folder_goes
                   else NOTE_STOP_LAUNCHERS if no_venv else NOTE_STOP)]
    if plan.get("wipe_data_dir"):
        from src.safety.uninstall_library import left_behind

        parts.append(_part(NOTE_DATA_BUT_LIBRARY, path=str(plan["wipe_data_dir"])) if left_behind(plan) else _part(NOTE_DATA_WILL_BE_OVERWRITTEN))
    elif plan.get("data_erased_earlier"):
        parts.append(_part(NOTE_DATA_ERASED_EARLIER))
    else:
        parts.append(_part(NOTE_DATA_KEPT))
    parts += _library_parts(plan)   # row 1499
    refused = plan.get("app_folder_refused")
    if refused:
        parts.append(_part(NOTE_APP_FOLDER_REFUSED[refused["why"]], path=str(refused["path"])))
    if plan.get("venv_kept"):
        parts.append(_part(NOTE_VENV_KEPT, path=str(plan["venv_kept"])))
    parts += _venv_data_parts(plan)
    if plan.get("venv_link"):
        parts.append(_part(NOTE_VENV_LINK, path=str(plan["venv_link"])))
    if plan.get("app_folder_kept"):
        parts.append(_part(NOTE_APP_FOLDER_KEPT, path=str(plan["app_folder"])))
    else:
        for k in plan.get("kept_inside") or ():
            parts.append(_part(NOTE_KEPT_AFTER_WIPE if k.get("wiped") else NOTE_KEPT_BUT_LIBRARY if k.get("library_erased")
                               else NOTE_KEPT_INSIDE[k["what"]], path=str(k["path"])))
    parts += _boundary_parts(plan)   # row 1289
    parts.append(_part(NOTE_LOG_PATH, path=str(plan["audit_log"])))
    return {**plan, "scheduled": True, "data_kept": not (plan.get("wipe_data_dir") or plan.get("data_erased_earlier") or (plan.get("library") or {}).get("what") == "erase"),
            **limit, **_note_fields(parts)}
