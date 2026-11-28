"""Row 476 (R802/R806/R854): once an erase has started, a segment open that begins after it (the background opener's thread,
or one started later) is refused and makes nothing in ``<data>/corpus/``: no file, no -journal/-wal/-shm, no recovery folder.

The guard is the erase latch (``src.paths.latch_erased``, set by ``crypto_erase._latch`` before a byte is touched and before the
disposal that calls ``segment_open.close_all``): every store open goes through ``src.database.connect.connect``, which refuses a
target in a latched folder (``refuse_if_erased``), and a new segment's name is refused in ``segment_open._take_name``.

NOT covered, and stated in docs/SECURITY.md: a connection already open before the latch can still make a -journal or -wal from
SQLite's own C code; the disposal closes every connection the app holds before a byte is overwritten."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from src import paths
from src.database import at_rest_state, segment_open
from src.database.segments import Reservation, Segment


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    yield d
    segment_open.close_all()
    paths._reset_erased_for_tests()


def _tree(root: Path) -> list[tuple[str, int]]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        for n in sorted(dirnames + filenames):
            p = Path(dirpath) / n
            out.append((str(p.relative_to(root)), p.stat().st_size if p.is_file() else -1))
    return sorted(out)


def _shared_registry() -> sqlite3.Connection:
    shared = sqlite3.connect(":memory:", check_same_thread=False)
    shared.execute(
        "CREATE TABLE corpus_segments (seg_no INTEGER PRIMARY KEY, file_name TEXT, state TEXT, id_lo INTEGER,"
        " id_hi INTEGER, created_at TEXT, state_at TEXT)"
    )
    shared.execute("CREATE TABLE corpus_id_counter (id INTEGER PRIMARY KEY, next_id INTEGER)")
    shared.execute("INSERT INTO corpus_segments VALUES (1, 'seg-1.db', 'closed', 1000, 1999, '', '')")
    return shared


def test_a_segment_open_after_the_erase_started_is_refused_and_makes_nothing_in_the_corpus_folder(data):
    segment_open.create_segment(Reservation(1, "seg-1.db", 1000, 1999))
    shared = _shared_registry()
    paths.latch_erased(data)  # what crypto_erase._latch does before a byte is touched
    segment_open.close_all()  # the erase's disposal
    before = _tree(data / "corpus")
    try:
        sset = segment_open.start_background_open(lambda: shared)
        assert sset is not None
        assert sset._done.wait(30)
        status = segment_open.current_status()
        assert status["opened"] == 0 and [u["segment"] for u in status["unavailable"]] == [1]
        with pytest.raises(Exception):  # noqa: B017 - refused whatever it is named; what matters is that nothing was made
            segment_open.open_segment(Segment(1, "seg-1.db", "closed", 1000, 1999))
        with pytest.raises(paths.DataFolderErased):
            segment_open.create_segment(Reservation(2, "seg-2.db", 2000, 2999))
        with pytest.raises(paths.DataFolderErased):  # stage 4d's recovery folder is never made either (R854)
            segment_open._open_recovery_folder(create=True)
    finally:
        shared.close()
    assert _tree(data / "corpus") == before, "nothing is made in the corpus folder after the erase started"
    assert not (data / "corpus" / "recovery").exists()
