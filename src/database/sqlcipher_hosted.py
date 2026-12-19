"""Row 1019 (R1061): the encrypting driver's connection to a PLAINTEXT file, which tells :mod:`src.database.connect` when it
closes.

sqlcipher3 and the standard library each carry their own SQLite, and two SQLite libraries in one process do not see each
other's POSIX locks: a sqlcipher3 open of a plaintext file beside a standard-library connection can truncate the ``-shm``
under it (row 1020: SIGBUS), and its close can remove a ``-wal`` the other still uses. While a connection of this class is
open, :mod:`src.database.connect` refuses every ``sqlite3.connect`` of its file and every ATTACH of it through
``connect.attach`` (``connect._HOSTED``), so the two libraries do not hold one file at once (``open_hosted`` states the
one window it cannot see). The class says it belongs to the driver's own module (``__module__``): the app tells a
connection's driver by that name, both to know it is the encrypting one (``connect._is_sqlcipher_conn``,
``staged_key.attach_staged``, ``session``) and to reach the driver itself (``segment_open`` imports it to make a sibling
connection, ``damage`` names it), and every one of them must keep reading this connection as sqlcipher3's.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlcipher3 import dbapi2 as _sqc


class HostedConnection(_sqc.Connection):
    """A sqlcipher3 connection whose :meth:`close` releases its file's hosting once the close succeeded (once; when it is
    collected unclosed, :meth:`__del__` closes it and then releases). This class opens nothing itself: :func:`src.database.connect.open_hosted` hands
    it to the driver's ``connect`` as the factory."""

    _oo_release: Callable[[], None] | None = None
    __module__ = _sqc.Connection.__module__  # read as the driver's own connection everywhere (see the module docstring)

    def close(self) -> None:
        super().close()  # a close that raises (another thread's, say) leaves the connection open: the marking stays
        release, self._oo_release = self._oo_release, None
        if release is not None:
            release()

    def __del__(self) -> None:
        """Collected unclosed: close the handle FIRST, then release (``__del__`` runs before the object's SQLite handle is
        freed, so a release can never come while that handle is still open). A close that fails here (a
        ``check_same_thread`` connection collected on another thread) keeps the marking: the handle is freed just after,
        but the file stays refused to the standard library for the rest of the process rather than ever shared (and so
        would a later file given the same device and inode numbers, once this one is gone); no caller today leaves such a
        connection unclosed. It is logged."""
        release = self._oo_release
        if release is None:
            return
        try:
            super().close()
        except Exception:  # noqa: BLE001 - kept marked: refused, never shared
            try:
                import logging

                logging.getLogger(__name__).warning(
                    "a database connection was dropped unclosed on another thread; its file stays refused to the other "
                    "SQLite library until the app restarts")
            except Exception:  # noqa: BLE001 - interpreter shutdown: nothing to say it with
                pass
            return
        self._oo_release = None
        release()
