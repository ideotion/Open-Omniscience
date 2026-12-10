"""TEMPORARY diagnostic for row 776 (removed before the PR is ready): what still holds the shared data folder's library files
when the restore-timing tests start, after the earlier files of the same Windows leg."""
from __future__ import annotations

import gc
import os
import sqlite3


def test_diag_what_holds_the_library():
    from src.database import session
    from src.paths import data_dir

    base = os.path.normcase(os.path.abspath(str(data_dir())))
    lines = [f"data dir {base}; session.DB_FILE={getattr(session, 'DB_FILE', None)}"]
    try:
        import psutil

        for f in psutil.Process().open_files():
            if os.path.normcase(os.path.abspath(f.path)).startswith(base):
                lines.append(f"open: {f.path} fd={getattr(f, 'fd', '?')}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"psutil: {exc!r}")
    for obj in gc.get_objects():
        try:
            if isinstance(obj, sqlite3.Connection):
                try:
                    dbs = obj.execute("PRAGMA database_list").fetchall()
                except Exception as exc:  # noqa: BLE001
                    dbs = f"(closed or unusable: {type(exc).__name__})"
                lines.append(f"sqlite3.Connection {id(obj):x}: {dbs}")
            elif type(obj).__name__ == "Engine" and type(obj).__module__.startswith("sqlalchemy"):
                lines.append(f"Engine {id(obj):x}: {obj.url} pool={obj.pool.status()}")
        except Exception:  # noqa: BLE001
            continue
    print("\n".join(lines))
