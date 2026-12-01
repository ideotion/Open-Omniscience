"""R873 (row 535, docket row 409 stage 7): a volume backup carries the corpus segment files, and a restore brings their
rows back through the one additive merge.

What is pinned: each ``open``/``closed`` segment rides as its own member, its bytes exactly as on disk; the signed manifest
lists them with their identity and article count, names a segment left out (a crash's journal, newsletters) with its count,
lists reserved or abandoned numbers, and records the pending source deletions as counts; a corpus without segment files
writes the manifest it always did. On restore each segment is checked against the manifest's identity before a row is
read, folded into the staged shared file, merged with every source and keyword id remapped, and removed from the staging;
one that fails a check, is damaged or clashes is named with its article count and the restore goes on, incomplete.
Nothing is created under ``corpus/``."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from src.backup import segment_restore, staged_key
from src.backup import stream_backup as sb
from src.database import at_rest_state, segment_open, segment_write
from tests._app_engine import app_sqlite_engine

PW = "row535-backup-pw"


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock
    import src.backup.sqlite_backup as sqlite_backup

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    return d


@pytest.fixture()
def shared(data, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import src.database.session as session_mod
    from src.database.fts import ensure_fts
    from src.database.models import Base

    path = data / "open_omniscience.db"
    eng = app_sqlite_engine(path)
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    # the app's engine and sessions are this corpus's (the backup checkpoints it and reads its registry through them)
    monkeypatch.setattr(session_mod, "engine", eng)
    monkeypatch.setattr(session_mod, "SessionLocal", sessionmaker(bind=eng))
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.execute(
        "INSERT INTO sources (id, name, domain, tags) VALUES (7, 'Seven', 'seven.test', 'ports'),"
        " (8, 'eight', 'eight.test', 'rail')"
    )
    con.execute(
        "INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES (3, 'harbour', 'harbour', 0, 0)"
    )
    from sqlalchemy import text

    with eng.begin() as c:  # through the app's engine: its search-index triggers call the app's own functions
        c.execute(text(
            "INSERT INTO articles (id, url, canonical_url, source_id, title, content, hash) VALUES"
            " (1, 'https://7.test/s', 'https://7.test/s', 7, 'Shared harbour', 'harbour in the shared file', 'shared-hash')"
        ))
    yield con
    con.close()
    eng.dispose()


@pytest.fixture(autouse=True)
def _closed_after():
    yield
    segment_open.close_all()
    staged_key.forget_all()


def _rows(t, source_id: int, titles: list[str]) -> list[int]:
    ids = t.add_articles([
        {
            "url": (u := f"https://{source_id}.test/{os.urandom(4).hex()}"), "canonical_url": u, "source_id": source_id,
            "title": title, "content": f"{title} harbour", "hash": os.urandom(8).hex(), "language": "en",
        }
        for title in titles
    ])
    t.add_rows("keyword_mentions", [{"keyword_id": 3, "article_id": i, "source_id": source_id, "count": 2} for i in ids])
    return ids


def _two_segments(shared) -> tuple[list[int], list[int]]:
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        one = _rows(t, 7, ["Harbour cranes", "Rail news"])
    w = segment_write.rollover(w)  # segment 1 closed, segment 2 open
    with w.transaction() as t:
        two = _rows(t, 8, ["Harbour pilots", "Harbour fees", "Harbour tides"])
    w.close()
    return one, two


def _open_set(data: Path):
    path = data / "open_omniscience.db"
    sset = segment_open.start_background_open(lambda: sqlite3.connect(path, check_same_thread=False))
    assert sset is not None
    sset._done.wait(30)
    return sset


def _backup(tmp_path: Path, **kw) -> Path:
    dest = tmp_path / "dest"
    sb.write_stream_backup(dest, PW, side_members=[], volume_size=65536, **kw)
    return dest


def _corpus_listing(data: Path) -> list[str]:
    folder = data / "corpus"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _staged_rows(staged, sql: str) -> list[tuple]:
    con = staged_key.open_staged(staged.corpus_path)
    try:
        return [tuple(r) for r in con.execute(sql).fetchall()]
    finally:
        con.close()


def test_a_corpus_without_segment_files_writes_the_manifest_it_always_did(tmp_path, data, shared):
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    assert "segments" not in staged.manifest
    assert not [m for m in staged.manifest["members"] if m["role"] == "corpus-segment"]
    assert staged.segment_report is None


def test_each_segment_rides_as_its_own_member_and_the_manifest_lists_it(tmp_path, data, shared):
    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    members = {m["name"]: m for m in staged.manifest["members"] if m["role"] == "corpus-segment"}
    assert set(members) == {"corpus-seg-1", "corpus-seg-2"}
    # the member is the file's own bytes: its digest is the digest of the file on disk
    import hashlib

    for n in (1, 2):
        disk = (data / "corpus" / f"seg-{n}.db").read_bytes()
        assert members[f"corpus-seg-{n}"]["sha256"] == hashlib.sha256(disk).hexdigest()
    block = staged.manifest["segments"]
    files = {f["seg_no"]: f for f in block["files"]}
    assert files[1]["state"] == "closed" and files[2]["state"] == "open"
    assert files[1]["articles"] == 2 and files[2]["articles"] == 3
    assert files[1]["identity"] == [1, files[1]["id_lo"], files[1]["id_hi"]]
    assert files[1]["encrypted"] is False
    assert block["not_backed_up"] == [] and block["registry_read"] is True
    assert block["pending_deletes"] == []
    assert not any(k in json.dumps(block) for k in ("nonce", "run_token", "salt")), "the at-rest record is never carried"


def test_a_restore_folds_every_segment_and_leaves_no_segment_file_in_the_staging(tmp_path, data, shared):
    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    before = _corpus_listing(data)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    rep = staged.segment_report
    assert rep["complete"] is True and rep["unread"] == []
    assert sorted((e["seg_no"], e["articles"]) for e in rep["restored"]) == [(1, 2), (2, 3)]
    assert not any(p.name.startswith("corpus-seg-") for p in staged.staging_dir.iterdir())
    ids = {r[0]: r[1] for r in _staged_rows(staged, "SELECT id, source_id FROM articles")}
    assert set(ids) == {1, *one, *two}
    assert {ids[i] for i in one} == {7} and {ids[i] for i in two} == {8}
    mentions = _staged_rows(staged, "SELECT article_id, keyword_id, source_id FROM keyword_mentions")
    assert sorted(m[0] for m in mentions) == sorted([*one, *two]) and {m[1] for m in mentions} == {3}
    assert _corpus_listing(data) == before, "a restore creates nothing under corpus/"


def test_the_merge_remaps_every_source_id_and_local_wins(tmp_path, data, shared):
    from src.backup.merge import merge_corpus
    from src.database.models import Base

    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    from sqlalchemy import text

    from src.database.fts import ensure_fts

    working = tmp_path / "working.db"
    eng = app_sqlite_engine(working)
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    with eng.begin() as c:
        # this install already uses ids 7, 8 and 3 for other things, and holds the same shared article
        c.execute(text("INSERT INTO sources (id, name, domain) VALUES (7, 'Local', 'local.test'), (8, 'Other', 'other.test')"))
        c.execute(text("INSERT INTO keywords (id, term, normalized_term) VALUES (3, 'quay', 'quay')"))
        c.execute(text(
            "INSERT INTO articles (url, canonical_url, source_id, title, content, hash) VALUES"
            " ('https://local.test/x', 'https://local.test/x', 7, 'Local copy', 'harbour in the shared file', 'shared-hash')"
        ))
    eng.dispose()
    merge_corpus(staged.corpus_path, working, {"artifact_kind": "oo-backup-2"})
    con = sqlite3.connect(working)
    try:
        got = con.execute(
            "SELECT a.title, s.domain FROM articles a JOIN sources s ON s.id = a.source_id ORDER BY a.title"
        ).fetchall()
        assert ("Harbour pilots", "eight.test") in got and ("Harbour cranes", "seven.test") in got
        assert ("Local copy", "local.test") in got and not any(t == "Shared harbour" for t, _ in got), "local wins"
        assert len(got) == 1 + 5
        # The mentions are derived rows: the merge carries them only for an article whose engine stamp matches (R24),
        # else the re-index after the swap recomputes them over LOCAL keyword ids, as for any article of the shared file.
    finally:
        con.close()


def _staged_without_fold(tmp_path, dest, monkeypatch):
    real = segment_restore.fold_segments
    monkeypatch.setattr(segment_restore, "fold_segments", lambda staged, keys: None)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    monkeypatch.setattr(segment_restore, "fold_segments", real)
    return staged


@pytest.mark.parametrize("damage", ["identity", "trigger", "header"])
def test_a_segment_that_fails_its_checks_is_named_and_the_restore_goes_on(tmp_path, data, shared, monkeypatch, damage):
    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = _staged_without_fold(tmp_path, dest, monkeypatch)
    seg2 = staged.staging_dir / "corpus-seg-2"
    if damage == "identity":
        f = next(f for f in staged.manifest["segments"]["files"] if f["seg_no"] == 2)
        f["identity"] = [2, f["id_lo"] + 1, f["id_hi"]]
        f["id_lo"] += 1
    elif damage == "trigger":
        con = sqlite3.connect(seg2, isolation_level=None)
        con.execute("CREATE TRIGGER planted AFTER INSERT ON articles BEGIN DELETE FROM articles; END")
        con.close()
    else:
        next(f for f in staged.manifest["segments"]["files"] if f["seg_no"] == 2)["encrypted"] = True
    rep = segment_restore.fold_segments(staged, [PW])
    assert [e["seg_no"] for e in rep["restored"]] == [1]
    (u,) = rep["unread"]
    assert u["seg_no"] == 2 and u["articles"] == 3
    assert u["reason"] == {"identity": "identity", "trigger": "schema", "header": "encryption_differs"}[damage]
    assert rep["complete"] is False
    assert not seg2.exists(), "a refused segment leaves the staging at once"
    got = {r[0] for r in _staged_rows(staged, "SELECT id FROM articles")}
    assert set(one) <= got and not set(two) & got
    assert any("restore incomplete" in n for n in segment_restore.notes(rep))
    assert any("corpus segment 2" in n and "3 article(s)" in n for n in segment_restore.notes(rep))


def test_a_segment_clashing_with_the_shared_file_is_rolled_back_whole(tmp_path, data, shared, monkeypatch):
    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = _staged_without_fold(tmp_path, dest, monkeypatch)
    con = staged_key.open_staged(staged.corpus_path, read_only=False)
    con.execute("INSERT INTO articles (id, url, canonical_url, source_id, title, content, hash) VALUES (?, 'u', 'u', 8, 't', 'c', 'h-clash')",
                (two[1],))
    con.commit()
    con.close()
    rep = segment_restore.fold_segments(staged, [PW])
    assert [(e["seg_no"], e["reason"]) for e in rep["unread"]] == [(2, "conflict")]
    got = {r[0] for r in _staged_rows(staged, "SELECT id FROM articles")}
    assert two[0] not in got and two[2] not in got, "none of a clashing segment's rows stay"


def test_a_damaged_segment_member_is_named_and_the_rest_restores(tmp_path, data, shared, monkeypatch):
    import src.backup.parity as parity

    monkeypatch.setattr(parity, "parity_available", lambda: False)
    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    vman = sb.load_manifest(dest)
    seg_vols = next(m for m in vman["members"] if m["name"] == "corpus-seg-1")["volumes"]
    p = dest / seg_vols[0]
    p.write_bytes(b"\x00" * p.stat().st_size)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    rep = staged.segment_report
    assert rep["unread"] == [{"seg_no": 1, "reason": "damaged", "articles": 2}]
    assert [e["seg_no"] for e in rep["restored"]] == [2] and not staged.hash_failures
    got = {r[0] for r in _staged_rows(staged, "SELECT id FROM articles")}
    assert set(two) <= got and not set(one) & got


def test_a_damaged_corpus_member_still_refuses_the_whole_restore(tmp_path, data, shared, monkeypatch):
    import src.backup.parity as parity

    monkeypatch.setattr(parity, "parity_available", lambda: False)
    _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    vman = sb.load_manifest(dest)
    vol = next(m for m in vman["members"] if m["role"] == "corpus")["volumes"][0]
    p = dest / vol
    p.write_bytes(b"\x00" * p.stat().st_size)
    with pytest.raises(sb.VolumeError):
        sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")


def test_a_segment_with_a_crash_s_journal_is_listed_as_not_backed_up(tmp_path, data, shared):
    _two_segments(shared)
    _open_set(data)
    (data / "corpus" / "seg-2.db-journal").write_bytes(b"x" * 512)
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    block = staged.manifest["segments"]
    assert [f["seg_no"] for f in block["files"]] == [1]
    (left,) = block["not_backed_up"]
    # counted when the live set could still read it; a hot journal usually makes it unreadable, and then it is said so
    assert left["seg_no"] == 2 and left["reason"] == "interrupted_write" and left["articles"] in (3, None)
    assert any("corpus segment 2 is not in this backup (interrupted_write)" in n for n in staged.manifest["notes"])
    assert staged.segment_report["complete"] is False


def test_a_backup_without_newsletters_never_carries_a_segment_holding_one(tmp_path, data, shared):
    shared.execute("INSERT INTO sources (id, name, domain) VALUES (9, 'Letters', 'newsletters.import.local')")
    w = segment_write.open_writer(shared)
    with w.transaction() as t:
        _rows(t, 7, ["Harbour cranes"])
    w = segment_write.rollover(w)
    with w.transaction() as t:
        _rows(t, 9, ["A newsletter"])
    w.close()
    _open_set(data)
    dest = _backup(tmp_path, include_newsletters=False)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    block = staged.manifest["segments"]
    assert [f["seg_no"] for f in block["files"]] == [1]
    assert block["not_backed_up"] == [{"seg_no": 2, "reason": "holds_newsletters", "articles": 1}]


def _intent(shared, source_id: int, *, readable: bool = True, dismissed: bool = False) -> None:
    from src.database import segment_delete

    rec = {"v": 2, "source": source_id, "segments": [], "shifts": {}, **({"dismissed": True} if dismissed else {})}
    shared.execute("INSERT INTO derived_meta (key, value) VALUES (?, ?)",
                   (segment_delete.INTENT_PREFIX + str(source_id), json.dumps(rec) if readable else "{not json"))


def _shared_article_of(data: Path, source_id: int, title: str) -> None:
    from sqlalchemy import text

    eng = app_sqlite_engine(data / "open_omniscience.db")
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO articles (url, canonical_url, source_id, title, content, hash) VALUES (:u, :u, :s, :t, 'harbour', :h)"
        ), {"u": f"https://{source_id}.test/{title}", "s": source_id, "t": title, "h": os.urandom(8).hex()})
        aid = c.execute(text("SELECT max(id) FROM articles")).scalar()
        c.execute(text("INSERT INTO keyword_mentions (keyword_id, article_id, source_id, count) VALUES (3, :a, :s, 1)"),
                  {"a": aid, "s": source_id})
        c.execute(text("INSERT INTO places (id, name, article_id) VALUES (:p, 'Quay', :a)"), {"p": f"pl-{source_id}", "a": aid})
    eng.dispose()


@pytest.mark.parametrize("form", ["open", "dismissed", "unreadable"])
def test_a_source_being_deleted_is_left_out_everywhere_and_counted(tmp_path, data, shared, form):
    """R887 (1)-(3): every row of a source the backup lists as pending delete is left out, in the segment files and in
    the shared file, the source row too; the counts are what was skipped."""
    _shared_article_of(data, 8, "Shared pilots")  # before the segments: the shared file's ids lie below their ranges
    _shared_article_of(data, 7, "Shared cranes")
    _two_segments(shared)
    _intent(shared, 8, readable=form != "unreadable", dismissed=form == "dismissed")
    _open_set(data)
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    (p,) = staged.manifest["segments"]["pending_deletes"]
    assert p["source_id"] == 8 and set(p) == {"source_id", "readable", "dismissed", "counts"}
    assert p["readable"] is (form != "unreadable")
    rep = staged.segment_report
    assert rep["pending_deletes_checked"] is True
    assert rep["left_for_pending_delete"] == {"sources": 1, "articles": 4}, "3 in segment 2, 1 in the shared file"
    assert [(e["seg_no"], e["articles"]) for e in rep["restored"]] == [(1, 2), (2, 0)], "left out is never restored"
    assert rep["unread"] == [] and rep["complete"] is True, "nor failed"
    assert not _staged_rows(staged, "SELECT 1 FROM articles WHERE source_id = 8")
    assert not _staged_rows(staged, "SELECT 1 FROM keyword_mentions WHERE source_id = 8")
    assert not _staged_rows(staged, "SELECT 1 FROM sources WHERE id = 8"), "the source row is not added either"
    assert _staged_rows(staged, "SELECT count(*) FROM articles WHERE source_id = 7") == [(4,)]
    assert (
        "Articles left out, as the delete asked: 4 (from sources that were being deleted when the backup was made: 1)."
        in segment_restore.notes(rep)
    )
    # exactly what the app's own delete does: a SET NULL key keeps its row with the key cleared
    assert _staged_rows(staged, "SELECT id, article_id FROM places WHERE id = 'pl-8'") == [("pl-8", None)]
    assert _staged_rows(staged, "SELECT count(*) FROM places WHERE id = 'pl-7'") == [(1,)]


def test_a_restore_leaving_a_source_out_changes_nothing_local(tmp_path, data, shared):
    """R887 (2): the local store's own source and articles of the same name stay exactly as they were."""
    from sqlalchemy import text

    from src.backup.merge import merge_corpus
    from src.database.fts import ensure_fts
    from src.database.models import Base

    _shared_article_of(data, 8, "Shared pilots")  # before the segments: the shared file's ids lie below their ranges
    _two_segments(shared)
    _intent(shared, 8)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    working = tmp_path / "working.db"
    eng = app_sqlite_engine(working)
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    with eng.begin() as c:
        c.execute(text("INSERT INTO sources (id, name, domain) VALUES (4, 'eight', 'eight.test')"))
        c.execute(text(
            "INSERT INTO articles (url, canonical_url, source_id, title, content, hash) VALUES"
            " ('https://eight.test/mine', 'https://eight.test/mine', 4, 'My own pilots', 'harbour', 'mine')"
        ))
    eng.dispose()
    before = sqlite3.connect(working).execute("SELECT * FROM sources WHERE id = 4").fetchall()
    merge_corpus(staged.corpus_path, working, {"artifact_kind": "oo-backup-2"})
    con = sqlite3.connect(working)
    try:
        assert con.execute("SELECT * FROM sources WHERE id = 4").fetchall() == before
        titles = {r[0] for r in con.execute(
            "SELECT a.title FROM articles a JOIN sources s ON s.id = a.source_id WHERE s.domain = 'eight.test'")}
        assert titles == {"My own pilots"}
        assert {r[0] for r in con.execute("SELECT title FROM articles")} >= {"Harbour cranes", "Rail news"}
    finally:
        con.close()


def test_the_counts_are_measured_never_taken_from_the_manifest(tmp_path, data, shared, monkeypatch):
    """R887 (3): a source the manifest lists but whose rows the backup does not hold adds nothing to K or N."""
    _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = _staged_without_fold(tmp_path, dest, monkeypatch)
    staged.manifest["segments"]["pending_deletes"] = [
        {"source_id": 99, "readable": True, "dismissed": False, "counts": {"1": 500}},
        {"source_id": 7, "readable": True, "dismissed": False, "counts": None},
    ]
    rep = segment_restore.fold_segments(staged, [PW])
    assert rep["left_for_pending_delete"] == {"sources": 1, "articles": 3}, "segment 1 holds 2, the shared file 1"


@pytest.mark.parametrize("listed", [None, "garbage", [{"source_id": "eight"}]])
def test_an_unreadable_pending_list_is_said_and_the_restore_goes_on(tmp_path, data, shared, monkeypatch, listed):
    """R887 (4): no guess. The rows are restored, the report says the deletions could not be checked, and the restore
    continues (not a critical member)."""
    one, two = _two_segments(shared)
    _open_set(data)
    dest = _backup(tmp_path)
    staged = _staged_without_fold(tmp_path, dest, monkeypatch)
    staged.manifest["segments"]["pending_deletes"] = listed
    rep = segment_restore.fold_segments(staged, [PW])
    assert rep["pending_deletes_checked"] is False
    assert rep["left_for_pending_delete"] == {"sources": 0, "articles": 0}
    assert {r[0] for r in _staged_rows(staged, "SELECT id FROM articles")} == {1, *one, *two}
    assert segment_restore.PENDING_NOT_CHECKED in segment_restore.notes(rep)


def test_reserved_and_abandoned_numbers_are_listed_by_number_only(tmp_path, data, shared):
    _two_segments(shared)
    shared.execute(
        "INSERT INTO corpus_segments (seg_no, file_name, state, id_lo, id_hi, created_at, state_at)"
        " VALUES (3, 'seg-3.db', 'abandoned', 1, 0, '2026-12-01', '2026-12-01')"
    )
    _open_set(data)
    dest = _backup(tmp_path)
    staged = sb.read_stream_backup(dest, PW, staging_root=tmp_path / "st")
    assert staged.manifest["segments"]["not_corpus"] == [3]
    assert [f["seg_no"] for f in staged.manifest["segments"]["files"]] == [1, 2]


_EPW = "row535-planted-segment-passphrase-7d1f"


@pytest.mark.skipif(not __import__("src.database.connect", fromlist=["have_driver"]).have_driver(), reason="sqlcipher3")
def test_an_encrypted_segment_is_read_with_the_key_that_opens_it_and_no_key_appears_anywhere(
    tmp_path, data, monkeypatch, caplog
):
    """The fold of an encrypted segment member: its header is checked against the manifest, each given passphrase is
    tried until one opens it, and neither the right one nor a wrong one reaches a report, a log record or a file name."""
    import logging
    from types import SimpleNamespace

    from src.backup.segment_members import _header_encrypted
    from src.database.connect import connect
    from src.database.models import Base
    from src.database.segments import Reservation

    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: True)
    monkeypatch.setattr(segment_open, "start_background_open", lambda *a, **k: None)
    live = segment_open.create_segment(Reservation(1, "seg-1.db", 1000, 1999), key=_EPW)
    con = connect(live, key=_EPW, existing_no_follow=True, cipher_page_size=segment_open.SEGMENT_PAGE_SIZE)
    con.execute(
        "INSERT INTO articles (id, url, canonical_url, source_id, title, content, hash)"
        " VALUES (1000, 'https://7.test/e', 'https://7.test/e', 7, 'Sealed harbour', 'harbour', 'enc-hash')"
    )
    con.commit()
    con.close()
    assert _header_encrypted(live) is True, "the backup side reads the header through the kept descriptor"
    assert live.read_bytes()[:16] != b"SQLite format 3\x00"

    staging = tmp_path / "staging"
    staging.mkdir(mode=0o700)
    (staging / "corpus-seg-1").write_bytes(live.read_bytes())  # the member is the file's own (cipher) bytes
    eng = app_sqlite_engine(staging / "corpus.db")
    Base.metadata.create_all(eng)
    eng.dispose()
    staged = SimpleNamespace(
        manifest={"segments": {"files": [{"seg_no": 1, "member": "corpus-seg-1", "state": "closed", "id_lo": 1000,
                                          "id_hi": 1999, "identity": [1, 1000, 1999], "encrypted": True, "articles": 1}],
                               "not_backed_up": [], "not_corpus": [], "pending_deletes": [], "registry_read": True}},
        staging_dir=staging, corpus_path=staging / "corpus.db", hash_failures=[], segment_problems={},
        segment_report=None,
    )
    caplog.set_level(logging.DEBUG)
    rep = segment_restore.fold_segments(staged, ["row535-a-wrong-passphrase", None, _EPW])
    assert rep["restored"] == [{"seg_no": 1, "articles": 1}] and rep["complete"] is True
    c = sqlite3.connect(staged.corpus_path)
    assert c.execute("SELECT id, title FROM articles").fetchall() == [(1000, "Sealed harbour")]
    c.close()
    assert sorted(os.listdir(staging)) == ["corpus.db"], "the staged segment is gone once folded"
    for secret in (_EPW, "row535-a-wrong-passphrase"):
        assert secret not in json.dumps(rep) and secret not in caplog.text
        assert not any(secret in n for n in os.listdir(staging))
    # the manifest's word on the header decides: the same file listed as plaintext is refused, unread
    (staging / "corpus-seg-1").write_bytes(live.read_bytes())
    staged.manifest["segments"]["files"][0]["encrypted"] = False
    rep = segment_restore.fold_segments(staged, [_EPW])
    assert rep["unread"] == [{"seg_no": 1, "reason": "encryption_differs", "articles": 1}]
    # and no passphrase that opens it: unread, never guessed
    (staging / "corpus-seg-1").write_bytes(live.read_bytes())
    staged.manifest["segments"]["files"][0]["encrypted"] = True
    rep = segment_restore.fold_segments(staged, ["row535-a-wrong-passphrase"])
    assert [(e["seg_no"], e["reason"]) for e in rep["unread"]] == [(1, "unreadable")]
