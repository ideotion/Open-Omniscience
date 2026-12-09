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


# Row 859: the advice such an item reads, "Importing it again is safe: what is already here is skipped, and nothing is
# overwritten." The three tests below are the sentence's wording (12 languages) and the two behaviours it states.
AGAIN_859 = "Importing it again is safe: what is already here is skipped, and nothing is overwritten."


def test_the_import_again_advice_is_keyed_in_twelve_languages_and_drawn_by_both_views():
    from pathlib import Path

    from tests.js_source_helper import function_source

    static = Path(__file__).resolve().parent.parent / "src" / "static"
    locales = sorted((static / "locales").glob("*.json"))
    assert len(locales) == 12
    for path in locales:
        value = json.loads(path.read_text(encoding="utf-8")).get(AGAIN_859)
        assert isinstance(value, str) and value.strip(), path.name
        assert (value == AGAIN_859) == (path.stem == "en"), path.name
    js = (static / "app-backup.js").read_text(encoding="utf-8")
    helper = function_source(js, "_uxImAgainSafeLine")
    assert f't("{AGAIN_859}")' in helper
    # the item's row while the dialog is open, and its row in the conclusion
    assert "_uxImAgainSafeLine(it, t)" in function_source(js, "_uxImRenderQueue")
    assert "_uxImAgainSafeLine(r, t)" in function_source(js, "_uxPerItemView")


def test_importing_the_same_newsletters_again_stores_nothing_twice(tmp_path):
    engine = app_sqlite_engine(tmp_path / "store.sqlite", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, future=True, autoflush=False)
    folder = tmp_path / "nl"
    folder.mkdir()
    for n in range(3):
        (folder / f"{n}.eml").write_bytes(
            (
                f"From: N <n@x.test>\nSubject: S{n}\nMessage-ID: <m{n}@x.test>\n"
                "Date: Mon, 05 Jan 2026 18:00:00 +0000\nContent-Type: text/plain; charset=utf-8\n\n"
                f"synthetic newsletter body number {n} about elections\n"
            ).encode()
        )
    tallies = []
    for run in range(2):
        mgr = NewsletterImportManager(state_path=tmp_path / f"import_state_{run}.json")
        mgr.start(str(folder), queued=True, _session_factory=Session)
        assert mgr._thread is not None
        mgr._thread.join(HANG_GUARD_S)
        assert mgr.status()["state"] == "done"
        tallies.append(mgr.status()["tally"])
    assert tallies[0]["stored"] == 3
    assert tallies[1]["stored"] == 0 and tallies[1]["duplicate"] == 3
    with Session() as s:
        assert s.query(Article).count() == 3


def test_copying_the_same_large_data_again_keeps_every_file_already_there(tmp_path):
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
    live.mkdir(parents=True)
    # what a killed copy left: the first file only, and here with other bytes than the backup's, to see it is not replaced
    (live / WIKI_A).write_bytes(b"k" * 100)
    res = restore_folder_backup(backup, categories=["wiki_dumps"], targets={"wiki_dumps": live})
    assert res["restored"] == 1 and res["skipped"] == 1
    assert (live / WIKI_A).read_bytes() == b"k" * 100
    assert (live / WIKI_B).read_bytes() == b"b" * 50
