"""Row 844: a newsletters import or a large-data copy killed mid-run is not known to have imported nothing.

Both kinds write as they go: a chunk of newsletters is committed, a file is placed under its live name, before the
next one starts. The queue saves an item's result only when the item returns, so after a kill the item reads back as a
plain "interrupted" with no summary, no error and no cause. The server payload therefore carries no count for it, and
the per-backup view may not read that absence as "nothing imported" (``tests/import_conclusion_node_test.js`` pins the
page's words). It is not an unknown SAVE either (rows 832, 836): there is no swap that landed or did not.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy.orm import sessionmaker

from src.backup.folder_backup import BackupItem, restore_folder_backup, write_folder_backup
from src.backup.import_queue import ImportQueueManager, outcome_unknown
from src.database.models import Article, Base
from src.ingest import import_job
from src.ingest.import_job import NewsletterImportManager
from tests._app_engine import app_sqlite_engine
from tests.wallclock_helpers import HANG_GUARD_S

WIKI_A = "enwiki-latest-pages-articles.xml.bz2"
WIKI_B = "enwiki-latest-pages-articles-multistream.xml.bz2"


@pytest.mark.parametrize("kind", ["newsletters", "blobs"])
def test_the_payload_of_a_killed_item_holds_no_count_and_no_cause(tmp_path, kind):
    item = {
        "id": "0-x", "kind": kind, "path": "/b/1", "label": "one", "state": "running",
        "started_at": 1.0, "ended_at": None, "error": None, "summary": None,
    }  # fmt: skip
    (tmp_path / "q.json").write_text(
        json.dumps({"state": "running", "cursor": 0, "items": [item]}), encoding="utf-8"
    )
    st = ImportQueueManager(state_path=tmp_path / "q.json").status()
    it = st["items"][0]
    assert st["state"] == "interrupted" and it["state"] == "interrupted"
    # Nothing here says how much was written: the page has no figure to call zero.
    assert not it.get("summary") and not it.get("error")
    assert "discarded_cause" not in it and "interrupted_reason" not in it
    assert outcome_unknown(it) is False


def test_newsletters_are_committed_chunk_by_chunk(tmp_path, monkeypatch):
    """What a kill between two chunks leaves: the first chunk, readable from another connection."""
    engine = app_sqlite_engine(tmp_path / "store.sqlite", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True, autoflush=False)
    folder = tmp_path / "nl"
    folder.mkdir()
    for n in range(4):
        (folder / f"{n}.eml").write_bytes(
            (
                f"From: N <n@x.test>\nSubject: S{n}\nMessage-ID: <m{n}@x.test>\n"
                "Date: Mon, 05 Jan 2026 18:00:00 +0000\nContent-Type: text/plain; charset=utf-8\n\n"
                f"synthetic newsletter body number {n} about elections\n"
            ).encode()
        )
    seen_at_chunk_start: list[int] = []
    real = import_job.ingest_emails

    def _counting(session, source, raws):
        with Session() as other:  # another connection: it sees only what is committed
            seen_at_chunk_start.append(other.query(Article).count())
        return real(session, source, raws)

    monkeypatch.setattr(import_job, "_FILE_CHUNK", 2)
    monkeypatch.setattr(import_job, "ingest_emails", _counting)
    mgr = NewsletterImportManager(state_path=tmp_path / "import_state.json")
    mgr.start(str(folder), queued=True, _session_factory=Session)
    assert mgr._thread is not None
    mgr._thread.join(HANG_GUARD_S)
    assert mgr.status()["state"] == "done"
    assert seen_at_chunk_start == [0, 2]


def test_large_data_files_are_placed_one_by_one(tmp_path):
    """What a kill after the first file leaves: that file, under its live name."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.bz2").write_bytes(b"a" * 100)
    (src / "b.bz2").write_bytes(b"b" * 50)
    backup = tmp_path / "drive"
    write_folder_backup(
        backup,
        [
            BackupItem("wiki_dumps", WIKI_A, src / "a.bz2", 100),
            BackupItem("wiki_dumps", WIKI_B, src / "b.bz2", 50),
        ],
    )
    live = tmp_path / "live" / "wiki"
    placed_at_each_report: list[int] = []

    def _report(_tally: dict) -> None:
        placed_at_each_report.append(sum(1 for name in (WIKI_A, WIKI_B) if (live / name).is_file()))

    res = restore_folder_backup(
        backup, categories=["wiki_dumps"], targets={"wiki_dumps": live}, progress_cb=_report
    )
    assert res["restored"] == 2
    assert placed_at_each_report[0] == 1 and placed_at_each_report[-1] == 2
