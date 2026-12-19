"""Row 1072 (audit D3-10): the encryption's outside look at a store (``_store_seen``) and its byte digest (``_main_file_digest``)
read the main file through the R789 reader, so closing it never drops a lock a SQLite connection of this process holds on that
file (POSIX drops every fcntl lock a process holds on a file when ANY of its descriptors on it is closed).

Proved with a real lock: a connection here holds the write lock (BEGIN IMMEDIATE); after each read, a second PROCESS must still be
refused the write lock. With a plain ``open``/``close`` the lock is gone and the other process gets it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys

import pytest

from src.database import encrypt_tool

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="R789 is POSIX: Windows has no per-process fcntl locks")

_PROBE = (
    "import sqlite3, sys\n"
    "c = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
    "try:\n"
    "    c.execute('BEGIN IMMEDIATE')\n"
    "    print('GOT')\n"
    "    c.execute('ROLLBACK')\n"
    "except sqlite3.OperationalError:\n"
    "    print('REFUSED')\n"
)


def _other_process_gets_the_write_lock(path) -> bool:
    out = subprocess.run([sys.executable, "-c", _PROBE, str(path)], capture_output=True, text=True, timeout=60, check=True)
    return out.stdout.strip() == "GOT"


@pytest.mark.parametrize("read", ["_store_seen", "_main_file_digest"])
def test_the_read_leaves_this_processs_write_lock_in_place(tmp_path, read):
    db = tmp_path / "custody_log.db"
    setup = sqlite3.connect(db)
    setup.execute("CREATE TABLE t(x)")
    setup.commit()
    setup.close()
    holder = sqlite3.connect(db, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert not _other_process_gets_the_write_lock(db), "the setup: the lock is held before the read"
        getattr(encrypt_tool, read)(db)
        assert not _other_process_gets_the_write_lock(db), f"{read} dropped the write lock this process holds"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
