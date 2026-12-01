"""R856 (2) (docket row 409, stage 4e part 2b): what the sources list says about a deletion that started and has not finished.

A deletion this copy did not start (another copy's, or one found in a file that was put back, R862) is listed with the source's
remaining article count and finishes only on a person's click; the person may dismiss it, and the source then reads "partly
deleted" with the same count: never deleted, never intact, its articles still out of search and every count, and nothing
unattended finishes it. The count is the shared file's articles counted now plus what the intent recorded per segment when the
delete started, less the segments an attempt noted finished: exact when nothing of it is in a segment, else "up to"."""

from __future__ import annotations

import json

import pytest

from src.database import at_rest_state, segment_delete
from tests import test_segment_delete as base
from tests import test_segment_delete_evidence_r856 as r856

data, shared, session, _no_writer_left = base.data, base.shared, base.session, base._no_writer_left
_two_segments, _counters = base._two_segments, base._counters


def _not_ours(data, rec: dict) -> None:
    """Check (c) fails: the record no longer names the intent (what a copied-in shared file looks like)."""
    at_rest_state.drop_pending_delete(r856._main(data), rec["nonce"])


def _listed(session) -> dict:
    from src.api.source_io import list_sources

    out = list_sources(q=None, country=None, language=None, source_type=None, tag=None, tag_mode="any", enabled=None,
                       sort="name", order="asc", limit=100, offset=0, db=session)
    return {s["id"]: s for s in out["sources"]}


def test_the_intent_records_each_segment_s_count_and_an_attempt_notes_what_it_finished(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)  # segment 1 finished, segment 2 failed
    assert rec["counts"] == {"1": 3, "2": 2}
    assert rec["done"] == [1]
    p = segment_delete.pending_deletions(session)[7]
    assert p.seg_remaining == 2 and not p.dismissed


def test_the_list_gives_the_remaining_count_and_says_up_to_when_part_of_it_is_in_a_segment(data, session, shared, monkeypatch):
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)
    row = _listed(session)[7]
    dp = row["deletion_pending"]
    assert dp["remaining"] == 2 and dp["remaining_exact"] is False
    assert dp["reason"] == "unavailable" and dp["not_reached"] == 1 and dp["dismissed"] is False
    assert row["article_count"] is None and row["count_basis"] == "not_read", "R775: the count is never a guess"
    assert _listed(session)[8]["deletion_pending"] is None


def test_an_intent_without_a_readable_count_says_so_rather_than_a_number(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)
    for bad in ({"1": "3"}, {"x": 1}, {"1": -1}, {"1": True}, {"1": 10 ** 4000}, None):
        rec2 = dict(rec, counts=bad)
        r856._set_intent(shared, rec2)
        session.expire_all()
        assert segment_delete.pending_deletions(session)[7].seg_remaining is None
        assert _listed(session)[7]["deletion_pending"]["remaining"] is None


def test_this_copy_s_own_delete_cannot_be_dismissed(data, session, shared, monkeypatch):
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)
    assert segment_delete.dismiss_pending(session, 7) is False
    assert segment_delete.dismiss_pending(session, 8) is False, "no intent: nothing to dismiss"
    session.expire_all()
    assert segment_delete.read_intent(session, 7).get("dismissed") is None


def test_a_dismissed_delete_is_partly_deleted_never_finished_unattended_and_finished_by_a_click(data, session, shared, monkeypatch):
    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)
    _not_ours(data, rec)
    session.expire_all()
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    before = _counters(shared)
    assert segment_delete.dismiss_pending(session, 7) is True
    session.expire_all()
    p = segment_delete.pending_deletions(session)[7]
    assert p.dismissed and p.seg_remaining == 2
    dp = _listed(session)[7]["deletion_pending"]
    assert dp["dismissed"] is True
    # Not this copy's own: the main file's articles counted now, the parts' figure only as recorded, never a total here.
    assert dp["remaining"] is None and dp["remaining_exact"] is False
    assert dp["main_file_remaining"] == 0 and dp["recorded_in_parts"] == 2
    # Nothing unattended finishes it, even were it to read as this copy's own again.
    assert segment_delete.finish_pending(session) == {
        "finished": 0, "pending": 0, "other_copy": 0, "put_back": 0, "dismissed": 1}
    assert base._rows(data, 2, 7)[0] == 2 and _counters(shared) == before, "nothing deleted, nothing restored"
    # Its articles stay out of search and every count: the intent is still there.
    assert 7 in segment_delete.deleting_source_ids(shared)
    # The person's click finishes it.
    from src.database.source_manager import SourceManager

    assert SourceManager(session=session).delete_source(7) is True
    session.expire_all()
    assert 7 not in segment_delete.pending_deletions(session)
    assert base._rows(data, 2, 7) == (0, 0)
    assert _counters(shared) == r856._END


def test_an_unreadable_intent_is_left_as_it_is(data, session, shared, monkeypatch):
    _two_segments(shared)
    r856._pending_7(monkeypatch, session)
    shared.execute("UPDATE derived_meta SET value = 'not json' WHERE key = ?", (segment_delete.INTENT_PREFIX + "7",))
    session.expire_all()
    assert segment_delete.pending_deletions(session)[7].reason == "other_copy"
    assert segment_delete.dismiss_pending(session, 7) is False
    assert shared.execute(
        "SELECT value FROM derived_meta WHERE key = ?", (segment_delete.INTENT_PREFIX + "7",)).fetchone()[0] == "not json"


def test_the_dismiss_route_refuses_what_waits_for_nobody(data, session, shared, monkeypatch):
    from fastapi import HTTPException

    from src.api import source_management as sm

    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)
    route = getattr(sm.dismiss_pending_deletion, "__wrapped__", sm.dismiss_pending_deletion)
    with pytest.raises(HTTPException) as e:
        route(request=None, source_id=7, db=session)
    assert e.value.status_code == 409 and e.value.detail["code"] == "not_dismissable"
    _not_ours(data, rec)
    session.expire_all()
    assert route(request=None, source_id=7, db=session) == {"dismissed": True, "source_id": 7}
    session.expire_all()
    assert json.loads(shared.execute(
        "SELECT value FROM derived_meta WHERE key = ?", (segment_delete.INTENT_PREFIX + "7",)).fetchone()[0])["dismissed"] is True


def test_the_sources_list_offers_the_click_and_the_words_in_every_language():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    js = (root / "src/static/app-sources.js").read_text(encoding="utf-8")
    assert 'data-on-click="dismissDeletion(' in js and "/deletion/dismiss" in js
    assert '"dismissDeletion"' in (root / "src/static/oo-on.js").read_text(encoding="utf-8")
    keys = ["A deletion started earlier is pending. It was found unfinished in a file that was put back.",
            "A deletion started earlier is pending. It was started in another copy of this corpus.",
            "Articles of {name} still to delete: {n}.", "Articles of {name} still to delete: up to {n}.",
            "Articles of {name} still in the main file: {n}.", "Finish deleting",
            "Recorded in its parts when the deletion started: {n} (not counted on this computer).",
            "Partly deleted. Its remaining articles stay out of search and counts until you finish deleting it.",
            "partly deleted", "deletion pending", "Segments not reached: {n}."]
    for k in keys:
        assert f't("{k}")' in js or f'"{k}"' in js, k
    for loc in sorted((root / "src/static/locales").glob("*.json")):
        d = json.loads(loc.read_text(encoding="utf-8"))
        missing = [k for k in keys if not d.get(k)]
        assert not missing, (loc.name, missing)


def test_a_dismissal_stops_counting_once_the_delete_is_this_copy_s_own_again(data, session, shared, monkeypatch):
    """Security read 1: a delete that read as another copy's only for a moment (the record unreadable, a segment unregistered)
    and was dismissed then is still this copy's own: once every check holds again it finishes as R856 (1) allows."""
    _two_segments(shared)
    rec = r856._pending_7(monkeypatch, session)
    real = segment_delete._bound_here
    monkeypatch.setattr(segment_delete, "_bound_here", lambda *a, **k: False)
    assert segment_delete.dismiss_pending(session, 7) is True
    monkeypatch.setattr(segment_delete, "_bound_here", real)
    session.expire_all()
    p = segment_delete.pending_deletions(session)[7]
    assert p.reason == "unavailable" and not p.dismissed
    assert segment_delete.finish_pending(session)["finished"] == 1
    assert rec["nonce"] not in at_rest_state.pending_delete_nonces(r856._main(data))


def test_a_crafted_intent_key_hides_no_source(data, session, shared):
    """Security read 2: only a plain decimal tail names a source, the rule ``pending_deletions`` reads them by."""
    from src.analytics import quarantine_scope as qs

    for tail in ("8x", " 8", "8 ", "+8", "-8", "8.0", ""):
        shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, '{}', '2026-01-01')",
                       (segment_delete.INTENT_PREFIX + tail,))
    session.expire_all()
    assert [r[0] for r in session.execute(qs.deleting_sources_select())] == []
    assert shared.execute(qs._DELETING_SOURCES_SQL).fetchall() == []
    shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, '{}', '2026-01-01')",
                   (segment_delete.INTENT_PREFIX + "8",))
    session.expire_all()
    assert [r[0] for r in session.execute(qs.deleting_sources_select())] == [8]
    assert shared.execute(qs._DELETING_SOURCES_SQL).fetchall() == [(8,)]


def test_a_deeply_nested_intent_breaks_no_reader(data, session, shared, monkeypatch):
    from src.analytics import quarantine_scope as qs

    _two_segments(shared)
    r856._pending_7(monkeypatch, session)
    shared.execute("UPDATE derived_meta SET value = ? WHERE key = ?", ("[" * 200000, segment_delete.INTENT_PREFIX + "7"))
    session.expire_all()
    p = segment_delete.pending_deletions(session)[7]
    assert p.reason == "other_copy" and p.readable is False
    assert segment_delete.dismiss_pending(session, 7) is False
    assert qs.deleting_shifts_unreadable(session) is True
    assert isinstance(qs.pending_keyword_contributions(session), dict)
    assert _listed(session)[7]["deletion_pending"]["readable"] is False


def test_a_non_canonical_intent_key_names_no_source(data, session, shared):
    """Security re-read: "05" would read as source 5 under a key no delete of source 5 writes or clears."""
    from src.analytics import quarantine_scope as qs

    assert not segment_delete._is_id("05") and segment_delete._is_id("0") and segment_delete._is_id("50")
    shared.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, '{}', '2026-01-01')",
                   (segment_delete.INTENT_PREFIX + "08",))
    session.expire_all()
    assert [r[0] for r in session.execute(qs.deleting_sources_select())] == []
    assert shared.execute(qs._DELETING_SOURCES_SQL).fetchall() == []
    assert 8 not in segment_delete.pending_deletions(session)


def test_open_intents_lists_each_open_delete_for_a_backup_and_writes_nothing(data, session, shared, monkeypatch):
    """R871 (stage 7, R856 (3)): what a backup records as pending."""
    _two_segments(shared)
    assert segment_delete.open_intents(session) == []
    r856._pending_7(monkeypatch, session)
    session.expire_all()

    def state():
        return [tuple(r) for r in shared.execute("SELECT key, value FROM derived_meta ORDER BY key")]

    before = state()
    got = segment_delete.open_intents(session)
    assert got == [{"source_id": 7, "readable": True, "dismissed": False, "counts": {"1": 3, "2": 2}}]
    assert state() == before, "a read: nothing written"
    shared.execute("UPDATE derived_meta SET value = 'not json' WHERE key = ?", (segment_delete.INTENT_PREFIX + "7",))
    session.expire_all()
    assert segment_delete.open_intents(session) == [{"source_id": 7, "readable": False, "dismissed": False, "counts": None}]
