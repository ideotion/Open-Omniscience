## 2026-12-28 — replacing a SQLite file by name joins two files unless its lock is held, before AND after

A log is found by NAME (`<file>-wal`), never by whose it is, so `os.replace(new, live)` with another PROCESS on the file has two ways to
an unreadable library, not one. (1) It opens between the log's removal and the replace: its log for the old file lies beside the new one.
(2) It opened the old file BEFORE the replace and first reads AFTER: a connection holds no lock until its first read, so nothing shows it,
and it then joins the new file's log and writes old pages into it. The second one was found only by playing it.

THE RULES. (1) Hold SQLite's own lock bytes of the old file (0x40000000, 512 bytes, `F_WRLCK`) from before the log goes until well after
the replace: every later reader of the old file meets "database is locked". Rollback-journal mode on the old file does not help: the log is
looked for whatever the mode. (2) POSIX locks belong to the process and go when ANY descriptor of the file is closed, a plain `open().read()`
of its first bytes included: take the lock again right before each step, and never close a descriptor of your own on a live database file.
(3) For the same reason another program may have the file open with no lock on it left; the lock it keeps is in the `-shm`. Ask both.
(4) A test that opens an encrypted store through `connect()` does not play way (2): that open already reads.

`src/database/shut_out.py`; `tests/test_swap_shuts_others_out_row1678.py`, whose damage tests are red with the lock step removed.
