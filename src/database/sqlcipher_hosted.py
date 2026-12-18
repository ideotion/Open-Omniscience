"""Row 1019 (R1061): the encrypting driver's connection to a PLAINTEXT file, which tells :mod:`src.database.connect` when it
closes.

sqlcipher3 and the standard library each carry their own SQLite, and two SQLite libraries in one process do not see each
other's POSIX locks: a sqlcipher3 open of a plaintext file beside a standard-library connection can truncate the ``-shm``
under it (row 1020: SIGBUS), and its close can remove a ``-wal`` the other still uses. While a connection of this class is
open, :mod:`src.database.connect` refuses every standard-library open of its file (``connect._HOSTED``), so the two
libraries never hold one file at once. The class says it belongs to the driver's own module (``__module__``): the app tells a
connection's driver by that name, both to know it is the encrypting one (``connect._is_sqlcipher_conn``,
``staged_key.attach_staged``, ``session``) and to reach the driver itself (``segment_open`` imports it to make a sibling
connection, ``damage`` names it), and every one of them must keep reading this connection as sqlcipher3's.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlcipher3 import dbapi2 as _sqc


class HostedConnection(_sqc.Connection):
    """A sqlcipher3 connection whose :meth:`close` releases its file's hosting (once; a finalizer releases it too if it is
    never closed)."""

    _oo_release: Callable[[], None] | None = None
    __module__ = _sqc.Connection.__module__  # read as the driver's own connection everywhere (see the module docstring)

    def close(self) -> None:
        try:
            super().close()
        finally:
            release, self._oo_release = self._oo_release, None
            if release is not None:
                release()
