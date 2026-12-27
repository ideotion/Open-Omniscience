"""Row 1531: a law that goes back to a text it had before is a change, kept, listed, counted, and carried by a restore."""

from __future__ import annotations

import hashlib
import itertools
import random
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Base, LawDocument, LawRevision, LawTextReturn
from src.ingest import FetchResult
from src.law.changes import NEW_TEXT, RETURN, change_events, return_diff
from src.law.track import track_document
from tests._app_engine import app_sqlite_engine

URL = "https://laws.example/act"
A = "<html><body><main><p>Article 1. The term is three years.</p>" + "".join(
    f"<p>Article {n}. A person may do thing number {n} under this act.</p>" for n in range(2, 40)) + "</main></body></html>"
B = A.replace("three years", "seven years")
BIG = A.replace("</main>", "<p>" + "Article 40. A long schedule of fees and dates. " * 40 + "</p></main>")

_META = {"artifact_kind": "oo-backup-3", "origin_label": "peer", "origin_app_version": "0.0.0-test"}


class _Fetcher:
    def __init__(self, html: str):
        self.html = html

    def fetch(self, url, **_kw):
        return FetchResult(requested_url=url, final_url=url, status_code=200, content=self.html, content_type="text/html",
                           fetched_at=datetime.now(UTC))


def _store(path: Path):
    engine = app_sqlite_engine(path)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _read(session, doc, html):
    return track_document(session, _Fetcher(html), doc)["status"]


@pytest.fixture()
def session(tmp_path):
    with _store(tmp_path / "live.db")() as s:
        yield s


def _law(session, url=URL, **kw):
    doc = LawDocument(jurisdiction="gb", title="An Act", url=url, watched=True, **kw)
    session.add(doc)
    session.commit()
    return doc


def test_going_back_is_recorded_with_both_texts_and_no_copy_of_either(session):
    doc = _law(session)
    assert [_read(session, doc, h) for h in (A, B, A)] == ["baseline", "changed", "reverted"]
    first, second = session.query(LawRevision).order_by(LawRevision.id).all()
    (ret,) = session.query(LawTextReturn).all()
    assert (ret.document_id, ret.revision_id, ret.from_revision_id, ret.delta_bytes, ret.flag_reasons) == (
        doc.id, first.id, second.id, 0, None)
    assert doc.latest_text_revid == first.id
    assert not {c.name for c in LawTextReturn.__table__.columns} & {"text", "full_text", "diff"}
    words = return_diff(session, ret.id)
    assert words["available"] and "-" in words["diff"] and "seven years" in words["diff"] and "three years" in words["diff"]
    assert _read(session, doc, A) == "unchanged"
    assert session.query(LawTextReturn).count() == 1


def test_a_large_return_carries_the_flag_a_revision_would(session):
    doc = _law(session)
    for html in (A, BIG, A):
        _read(session, doc, html)
    (ret,) = session.query(LawTextReturn).all()
    assert ret.flag_reasons == "large_removal" and ret.delta_bytes < -1000


def test_the_law_coming_back_over_a_stored_cookie_page_is_not_a_return(session):
    """Row 1372: a consent page stored before the screen existed. The law was never away."""
    doc = _law(session)
    _read(session, doc, A)
    notice = "We use cookies. Please accept cookies to continue."
    rev = LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash=hashlib.sha256(notice.encode()).hexdigest(),
                      size=len(notice), delta_bytes=-1, full_text=notice, diff="-x")
    session.add(rev)
    session.flush()
    doc.latest_text, doc.last_hash, doc.latest_text_revid = notice, rev.content_hash, rev.id
    session.commit()
    assert _read(session, doc, A) == "reverted"
    assert session.query(LawTextReturn).count() == 0


def test_two_overlapping_checks_never_make_a_return_of_a_new_text(tmp_path):
    """The slower check still holds the state from before the other one stored the text it now reads."""
    make = _store(tmp_path / "live.db")
    with make() as first, make() as second:
        doc = _law(first)
        _read(first, doc, A)
        slow = second.get(LawDocument, doc.id)
        assert slow.last_hash == doc.last_hash
        second.commit()

        class _Overtaken(_Fetcher):
            def fetch(self, url, **kw):
                assert slow.last_hash  # its state is read; now the other check runs to its end
                second.commit()
                _ = slow.last_hash, slow.latest_text, slow.latest_text_revid, slow.baseline_text, slow.last_status
                assert _read(first, doc, self.html) in ("changed", "reverted")
                return super().fetch(url, **kw)

        assert track_document(second, _Overtaken(B), slow)["status"] == "unchanged"
        assert first.query(LawTextReturn).count() == 0 and slow.last_status == doc.last_status
        assert track_document(second, _Overtaken(A), slow)["status"] == "unchanged"
        assert first.query(LawTextReturn).count() == 1  # the real one, told once


def test_a_check_counts_a_return_as_a_change(session):
    from src.law.track import track_watched

    doc = _law(session)
    for html in (A, B):
        _read(session, doc, html)
    tally = track_watched(session, _Fetcher(A))
    assert (tally["changed"], tally["flagged"]) == (1, 0)
    _read(session, doc, BIG)
    tally = track_watched(session, _Fetcher(A))
    assert (tally["changed"], tally["flagged"]) == (1, 1)


def test_every_change_reads_as_one_list(session):
    doc = _law(session)
    for html in (A, B, A, B):
        _read(session, doc, html)
    events = change_events()
    rows = session.query(events).order_by(events.c.observed_at).all()
    assert [r.kind for r in rows] == [NEW_TEXT, RETURN, RETURN]
    assert isinstance(rows[1].text_of, datetime) and rows[0].text_of is None


def _client(session):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.database.session import get_db

    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app), app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    engine = app_sqlite_engine(tmp_path / "api.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        c, app = _client(s)
        try:
            yield c, s
        finally:
            app.dependency_overrides.clear()


def test_lists_and_counts_show_the_return_and_a_flipping_page_is_one_line(client):
    c, s = client
    doc = _law(s)
    for html in (A, B, A, B, A):
        _read(s, doc, html)
    out = c.get("/api/law/changes").json()
    assert (out["total"], out["shown"]) == (4, 4)
    assert [(x["kind"], x["times"]) for x in out["changes"]] == [("return", 3), ("new", 1)]
    first = s.query(LawRevision).order_by(LawRevision.id).first()
    assert out["changes"][0]["text_of"] == first.observed_at.isoformat()
    assert c.get("/api/law/status").json()["changes"] == 4
    (listed,) = c.get("/api/law/documents").json()["documents"]
    assert listed["changes"] == 4
    detail = c.get(f"/api/law/documents/{doc.id}").json()
    assert [r["revision_id"] for r in detail["returns"]].count(first.id) == 2
    words = c.get(f"/api/law/returns/{out['changes'][0]['id']}").json()
    assert words["available"] and "seven years" in words["diff"]
    assert c.get("/api/law/returns/999").status_code == 404
    assert c.get("/api/law/changes?flagged_only=true").json()["total"] == 0
    page = c.get(f"/api/law/documents/{doc.id}/view").text
    assert page.count("went back to a text this law had before") == 3
    # The text shown holds from the day it was seen again, as the version list beside it says, and not from its first day.
    s.query(LawRevision).filter_by(id=first.id).update({"observed_at": datetime(2026, 1, 1)})
    s.commit()
    page = c.get(f"/api/law/documents/{doc.id}/view").text
    day = max(r["observed_at"] for r in detail["returns"])[:10]
    assert f"<span>{day}</span> <span class='muted'>dated by observation" in page.split("This text is in force from")[1][:200]
    # Where the text it came back over was to start later, the page gives the version list's day and no "seen on this day".
    s.query(LawRevision).filter(LawRevision.id != first.id).update({"valid_on": "2031-01-01", "valid_on_dating": "official"})
    s.commit()
    cell = c.get(f"/api/law/documents/{doc.id}/view").text.split("This text is in force from")[1][:200]
    assert "<span>2031-01-01</span>" in cell and "dated by observation" not in cell


def test_the_readers_of_changes_count_the_return(client):
    from src.briefing.producers import law_change, law_new_text
    from src.bulletin.period import Period
    from src.bulletin.sections import changes_of_record
    from src.law.analytics import amendment_map, amendment_velocity, changed_this_week

    _c, s = client
    doc = _law(s)
    for html in (A, BIG, A):
        _read(s, doc, html)
    (item,) = changed_this_week(s)["items"]
    assert (item["changes"], item["went_back"]) == (2, 1) and item["newest_went_back_to"]
    assert sum(p["count"] for x in amendment_velocity(s)["series"] for p in x["points"]) == 2
    assert sum(amendment_map(s)["values"].values()) == 2
    cards = law_change(s)
    assert len(cards) == 2 and any("went back to a text it had before" in card.summary for card in cards)
    (card,) = law_new_text(s)
    assert card.n == 1 and "Of these, now back to a text they had before: 1." in card.summary
    today = datetime.now(UTC).date()
    out = changes_of_record(s, Period(cadence="weekly", start=today - timedelta(days=6), end=today + timedelta(days=1), baseline_start=today - timedelta(days=13)))
    assert "law_error" not in out
    assert (out["law_revisions"], out["law_returns"]) == (1, 1)
    assert [bool(e["went_back_to"]) for e in out["law_examples"]] == [True, False]
    from src.api.living import _law as living_law

    assert living_law(s, datetime.now(UTC) - timedelta(days=30))["changes"] == 2


class _V:
    def __init__(self, id, observed, valid=None):  # noqa: A002 - the column's own name
        self.id, self.observed_at, self.lane_key = id, observed, None
        self.valid_on, self.valid_on_dating = valid, "official" if valid else "observed"


class _R:
    def __init__(self, rev, observed):
        self.revision_id, self.observed_at = rev, observed


def _days(rows, returns=()):
    from src.law.versions import effective_versions

    return [(v.revision_id, v.valid_from, v.valid_to, v.returned) for v in effective_versions(rows, returns)]


def test_the_text_in_force_on_a_day_follows_the_return():
    from src.law.versions import effective_versions, in_force_on

    rows = [_V(1, datetime(2026, 1, 1)), _V(2, datetime(2026, 3, 1))]
    back = [_R(1, datetime(2026, 5, 1))]
    placed = effective_versions(rows, back)
    assert [in_force_on(placed, d).revision_id for d in ("2026-02-01", "2026-04-01", "2026-06-01")] == [1, 2, 1]
    assert _days(rows, back) == [(1, "2026-01-01", "2026-03-01", False), (2, "2026-03-01", "2026-05-01", False),
                                 (1, "2026-05-01", None, True)]


def test_a_return_beats_a_text_dated_ahead_and_yields_to_one_read_later():
    # Version 2 was published for 20 June and taken back on the 15th: the first text still holds after the 20th.
    rows = [_V(1, datetime(2026, 1, 1), "2026-01-01"), _V(2, datetime(2026, 6, 10), "2026-06-20")]
    # The second was in force for no time: no span of it runs backwards.
    assert _days(rows, [_R(1, datetime(2026, 6, 15))]) == [
        (1, "2026-01-01", "2026-06-20", False), (2, "2026-06-20", "2026-06-20", False), (1, "2026-06-20", None, True)]
    # Published once more before its day: it starts on the day its source states.
    assert _days(rows, [_R(1, datetime(2026, 6, 15)), _R(2, datetime(2026, 6, 17))])[-1][:2] == (2, "2026-06-20")
    # A text read later whose stated date cannot be read says nothing about when it held.
    odd = [*rows, _V(4, datetime(2026, 7, 1), "no date")]
    assert any(returned for *_x, returned in _days(odd, [_R(1, datetime(2026, 6, 15))]))
    # Version 3, read on the 30th, says it has been in force since the 12th: the return has no time of its own.
    rows.append(_V(3, datetime(2026, 6, 30), "2026-06-12"))
    assert not any(returned for *_x, returned in _days(rows, [_R(1, datetime(2026, 6, 15))]))


def test_many_returns_are_placed_without_reading_every_version_for_each(monkeypatch):
    """A small crafted backup held a law's page for half a minute: every return walked over every version, twice."""
    from src.law import versions

    reads = 0

    class Counted(versions.VersionRow):
        def __getattribute__(self, name):
            nonlocal reads
            reads += name == "sort_day"
            return super().__getattribute__(name)

    monkeypatch.setattr(versions, "VersionRow", Counted)
    start, n = datetime(2026, 1, 1), 400
    rows = [_V(i + 1, start + timedelta(minutes=2 * i)) for i in range(n)]
    versions.effective_versions(rows, [_R(1, start + timedelta(minutes=2 * i + 1)) for i in range(n)])
    assert reads < 60 * n


def test_the_version_list_says_when_a_text_came_back(session):
    from src.law.versions import reader_payload

    doc = _law(session)
    for html in (A, B, A):
        _read(session, doc, html)
    newest, oldest = reader_payload(session, doc)["versions"]
    assert newest["again"] == [] and oldest["again"] == [{"from": oldest["again"][0]["from"], "until": None}]


# ---- backup, restore, merge ---------------------------------------------------------------------------------------------- #


def _q(path, sql, *a):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, a).fetchall()
    finally:
        con.close()


def _exec(path, sql, *a):
    con = sqlite3.connect(path)
    con.execute(sql, a)
    con.commit()
    con.close()


def _merge(staged, working):
    from src.backup.merge import merge_corpus

    report = merge_corpus(staged, working, _META)
    return report


_HELD = (
    "SELECT d.url, a.content_hash, b.content_hash, r.observed_at, r.delta_bytes FROM law_text_returns r"
    " JOIN law_documents d ON d.id = r.document_id JOIN law_revisions a ON a.id = r.revision_id"
    " LEFT JOIN law_revisions b ON b.id = r.from_revision_id"
)


def _backup_with_a_return(path, url=URL):
    with _store(path)() as s:
        doc = _law(s, url=url)
        for html in (A, B, A):
            _read(s, doc, html)


def test_a_restore_brings_returns_over_on_this_librarys_ids_once(tmp_path):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    _backup_with_a_return(staged)
    with _store(working)() as s:  # other laws first, so no id is the same on both sides
        for n in range(3):
            _read(s, _law(s, url=f"https://laws.example/other-{n}"), A.replace("three", f"{n + 11}"))
    _merge(staged, working)
    assert _q(working, _HELD) == _q(staged, _HELD) and len(_q(working, _HELD)) == 1
    # What the import brought is recorded as its own, as for a revision.
    assert _q(working, "SELECT COUNT(*) FROM merged_rows WHERE table_name = 'law_text_returns'") == [(1,)]
    again = _merge(staged, working)
    assert len(_q(working, _HELD)) == 1
    assert "law_text_returns" in str(again)


def _set_returns(path, *days_and_texts):
    """A law of texts 1 (read 1 January) and 2 (read 1 March), and the returns given."""
    _exec(path, "UPDATE law_revisions SET observed_at = CASE id WHEN 1 THEN '2026-01-01 00:00:00.000000' ELSE '2026-03-01 00:00:00.000000' END")
    _exec(path, "DELETE FROM law_text_returns")
    for day, to in days_and_texts:
        _exec(path, "INSERT INTO law_text_returns (document_id, observed_at, revision_id, from_revision_id, delta_bytes) VALUES (1, ?, ?, ?, 0)",
              f"2026-{day} 00:00:00.000000", to, 3 - to)


@pytest.mark.parametrize("theirs,ours,after", [
    ([("05-03", 1)], [("05-01", 1)], [("05-01", 1)]),  # one return, seen on two days
    ([("04-28", 1)], [("05-01", 1)], [("05-01", 1)]),
    ([("05-01", 1), ("05-02", 1)], [], [("05-01", 1)]),
    ([("05-01", 1), ("05-10", 2), ("05-20", 1)], [("05-02", 1)], [("05-02", 1), ("05-10", 2), ("05-20", 1)]),
    ([("02-01", 1)], [], []),  # nothing was read between the text and its "return"
])
def test_one_return_seen_by_two_libraries_is_one_return(tmp_path, theirs, ours, after):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    for path, days in ((staged, theirs), (working, ours)):
        _backup_with_a_return(path)
        _set_returns(path, *days)
    _merge(staged, working)
    held = _q(working, "SELECT substr(observed_at, 6, 5), revision_id FROM law_text_returns ORDER BY observed_at")
    assert held == after


@pytest.mark.parametrize("checked,told", [("03-01", 1), ("06-01", 2)])
def test_a_return_another_library_told_of_first_is_not_recorded_again(tmp_path, checked, told):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    _backup_with_a_return(staged)
    _set_returns(staged, ("05-01", 1))
    with _store(working)() as s:
        doc = _law(s)
        for html in (A, B):
            _read(s, doc, html)
    _set_returns(working)
    _exec(working, "UPDATE law_documents SET last_checked_at = ?", f"2026-{checked} 00:00:00.000000")
    _merge(staged, working)
    with _store(working)() as s:
        assert _read(s, s.query(LawDocument).one(), A) == "reverted"
        assert s.query(LawTextReturn).count() == told
        if told == 2:  # this library still read the other text after that day: the law went back again
            return
        assert s.query(LawTextReturn).count() == 1
        for html in (B, A):
            _read(s, s.query(LawDocument).one(), html)
        assert s.query(LawTextReturn).count() == 3


@pytest.mark.parametrize("read_here,theirs", [
    ({1: "04-01"}, [("03-05", 1)]),  # a new install that read the law once, after all of it
    ({1: "03-04"}, [("03-05", 1)]),  # after the law went back, and before the other library noticed
    ({1: "01-02", 2: "03-10"}, [("03-05", 1), ("03-07", 2), ("03-09", 1)]),
])
def test_a_library_that_read_a_text_later_keeps_the_returns_it_is_given(tmp_path, read_here, theirs):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    _backup_with_a_return(staged)
    _set_returns(staged, *theirs)
    with _store(working)() as s:
        doc = _law(s)
        for html in (A, B)[:len(read_here)]:
            _read(s, doc, html)
    for text, day in read_here.items():
        _exec(working, "UPDATE law_revisions SET observed_at = ? WHERE id = ?", f"2026-{day} 00:00:00.000000", text)
    _merge(staged, working)
    held = _q(working, "SELECT substr(t.observed_at, 6, 5), r.content_hash = (SELECT content_hash FROM law_revisions WHERE id = 1)"
                       " FROM law_text_returns t JOIN law_revisions r ON r.id = t.revision_id ORDER BY t.observed_at")
    assert held == [(day, int(to == 1)) for day, to in theirs]


def test_a_return_dated_in_the_future_hides_no_real_one(tmp_path):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    _backup_with_a_return(staged)
    _set_returns(staged, ("05-01", 1))
    _exec(staged, "UPDATE law_text_returns SET observed_at = '9999-12-31 00:00:00.000000'")
    _store(working)().close()
    _merge(staged, working)
    with _store(working)() as s:
        doc = s.query(LawDocument).one()
        for html in (B, A, B, A):
            _read(s, doc, html)
        assert s.query(LawTextReturn).count() == 5


def _sightings(rng, truth, end):
    """What a library that checks at some moments writes down: the day it first read each text, and the returns it saw."""
    first, returns, now = {}, [], None
    for hour in sorted(rng.sample(range(rng.randint(0, end // 2), end), rng.randint(1, min(12, end // 2)))):
        text = [t for since, t in truth if since <= hour][-1]
        if text != now:
            returns.extend([(hour, text)] if text in first else [])
            first.setdefault(text, hour)
            now = text
    return first, returns


def _joined(ours, theirs):
    """The plain model: walk every sighting in time; each time the law comes back to a text it has left, one change tells it."""
    capture = [min(first.values()) for first, _r in (ours, theirs)]
    stored = {t: (h, h != capture[0]) for t, h in ours[0].items()}
    for t, h in theirs[0].items():
        stored.setdefault(t, (h, h != capture[1]))
    seen = [(h, 0, t, "change" if told else "read") for t, (h, told) in stored.items()]
    seen += [(h, 0, t, "read") for t, h in theirs[0].items()] + [(h, 0, t, "change") for h, t in ours[1]]
    seen += [(h, 1, t, "incoming") for h, t in theirs[1] if h not in {x for x, _t in ours[1]}]
    keep, left = list(ours[1]), set()
    for text, stay in itertools.groupby(sorted(seen), key=lambda e: e[2]):
        stay = list(stay)
        new = [h for h, _n, _t, what in stay if what == "incoming"]
        if text in left and new and not any(what == "change" for *_x, what in stay):
            keep.append((new[0], text))
        left.add(text)
    return sorted(keep)


def test_joining_two_libraries_drops_no_return_and_tells_none_twice(tmp_path):
    rng, laws = random.Random(1531), 400

    def day(hour):
        return (datetime(2026, 1, 1) + timedelta(hours=hour)).strftime("%Y-%m-%d %H:%M:%S.000000")

    staged, working, expected = tmp_path / "inc.db", tmp_path / "live.db", {}
    for path in (staged, working):
        with _store(path)() as s:
            s.commit()
    cons = [sqlite3.connect(working), sqlite3.connect(staged)]
    for law in range(1, laws + 1):
        hour, truth = 0, [(0, 1)]
        for _ in range(rng.randint(1, 7)):
            hour += rng.randint(2, 12)
            truth.append((hour, rng.choice([t for t in (1, 2, 3) if t != truth[-1][1]])))
        sides = [_sightings(rng, truth, hour + 12) for _ in cons]
        expected[f"https://laws.example/{law}"] = [(day(h), f"{law}-{t}") for h, t in _joined(*sides)]
        for con, (first, returns), base in zip(cons, sides, (0, 9000), strict=True):
            doc = law + base
            con.execute("INSERT INTO law_documents (id, jurisdiction, title, url, watched) VALUES (?, 'gb', 'An Act', ?, 1)",
                        (doc, f"https://laws.example/{law}"))
            for t, h in first.items():
                con.execute("INSERT INTO law_revisions (id, document_id, observed_at, content_hash, delta_bytes) VALUES (?, ?, ?, ?, ?)",
                            (doc * 10 + t, doc, day(h), f"{law}-{t}", int(h != min(first.values()))))
            con.executemany("INSERT INTO law_text_returns (document_id, observed_at, revision_id) VALUES (?, ?, ?)",
                            [(doc, day(h), doc * 10 + t) for h, t in returns])
    for con in cons:
        con.commit()
        con.close()
    _merge(staged, working)
    got = {url: [] for url in expected}
    for url, at, text in _q(working, "SELECT d.url, t.observed_at, r.content_hash FROM law_text_returns t"
                                     " JOIN law_documents d ON d.id = t.document_id JOIN law_revisions r ON r.id = t.revision_id"
                                     " ORDER BY t.observed_at"):
        got[url].append((at, text))
    assert sum(map(len, expected.values())) > 200
    assert {u: (got[u], expected[u]) for u in expected if got[u] != expected[u]} == {}


def test_a_made_up_backup_cannot_tie_a_return_to_another_law_or_an_unreadable_day(tmp_path):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    _backup_with_a_return(staged)
    with sqlite3.connect(staged) as con:
        con.execute("PRAGMA foreign_keys = OFF")
    _exec(staged, "INSERT INTO law_documents (id, jurisdiction, title, url, watched) VALUES (50, 'gb', 'Other', 'https://laws.example/o', 1)")
    _exec(staged, "INSERT INTO law_revisions (id, document_id, observed_at, content_hash) VALUES (60, 50, '2026-01-01 00:00:00', 'other')")
    bad = [
        (50, "2026-02-01 00:00:00.000000", 1, None, 5, None),  # another law's text
        (1, "2026-02-01 00:00:00.000000", 99, None, 5, None),  # a text the backup does not hold
        (1, "yesterday", 1, None, 5, None),
        (1, "2026-02-31 00:00:00.000000", 1, None, 5, None),
        (1, "2026-02-01T00:00:00+00:00", 1, None, 5, None),
        (1, "0000-01-01 00:00:00.000000", 1, None, 5, None),  # a year SQLite accepts and Python does not
        (1, "2026-02-01 00:00:00\0x", 1, None, 5, None),
    ]
    for row in bad:
        _exec(staged, "INSERT INTO law_text_returns (document_id, observed_at, revision_id, from_revision_id, delta_bytes, flag_reasons)"
                      " VALUES (?, ?, ?, ?, ?, ?)", *row)
    _exec(staged, "UPDATE law_revisions SET observed_at = '2026-01-0' || (3 - id) || ' 00:00:00.000000' WHERE document_id = 1")
    # Kept, without what cannot be used: the text it left belongs to another law, and its size is not a number.
    _exec(staged, "INSERT INTO law_text_returns (document_id, observed_at, revision_id, from_revision_id, delta_bytes, flag_reasons)"
                  " VALUES (1, '2026-02-02 00:00:00.000000', 2, 60, 'many', 'large_removal')")
    # Kept, without reasons that are not this app's short codes: bytes no page could print, and a text of any size.
    for day, to, reasons in ((3, 1, b"\xff"), (4, 2, "x" * 501), (5, 1, "a\0b"), (6, 2, "large_removal")):
        _exec(staged, "INSERT INTO law_text_returns (document_id, observed_at, revision_id, from_revision_id, delta_bytes, flag_reasons)"
                      " VALUES (1, ?, ?, NULL, 5, ?)", f"2026-02-0{day} 00:00:00.000000", to, reasons)
    _exec(staged, "INSERT INTO law_text_returns (document_id, observed_at, revision_id, from_revision_id, delta_bytes, flag_reasons)"
                  " VALUES (1, '2026-02-07 00:00:00.000000', 1, NULL, 5, CAST(x'ff41' AS TEXT)),"
                  " (1, '2026-02-08 00:00:00.000000', 2, NULL, 5, 'large_removal')")  # a text by its type, and no page could read it
    with _store(working)() as s:
        s.commit()
    _merge(staged, working)
    held = _q(working, "SELECT observed_at, from_revision_id, delta_bytes, flag_reasons FROM law_text_returns ORDER BY observed_at")
    assert len(held) == 8 and held[0] == ("2026-02-02 00:00:00.000000", None, None, None)
    assert [h[3] for h in held[1:5]] == [None, None, None, "large_removal"] and held[5][3] is None
    with _store(working)() as s:
        events = change_events()
        assert len(s.query(events).filter(events.c.kind == RETURN).all()) == 8


def test_a_backup_from_before_the_table_still_restores(tmp_path):
    staged, working = tmp_path / "inc.db", tmp_path / "live.db"
    _backup_with_a_return(staged)
    _exec(staged, "DROP TABLE law_text_returns")
    with _store(working)() as s:
        s.commit()
    _merge(staged, working)
    assert _q(working, "SELECT COUNT(*) FROM law_revisions") == [(2,)] and _q(working, _HELD) == []


def test_deleting_a_law_takes_its_returns_with_it(session):
    doc = _law(session)
    for html in (A, B, A):
        _read(session, doc, html)
    session.delete(doc)
    session.commit()
    assert session.query(LawTextReturn).count() == 0


# ---- a whole backup, the export's list, the panic wipe, the uninstall, and an update ---------------------------------------- #


def test_a_backup_copy_and_its_summary_carry_the_table(tmp_path):
    from src.backup.artifact import _corpus_stats, snapshot_sqlite
    from src.backup.export_summary import _table_rows

    live, copy = tmp_path / "live.db", tmp_path / "copy.db"
    _backup_with_a_return(live)
    snapshot_sqlite(live, copy)
    assert _q(copy, _HELD) == _q(live, _HELD) != []
    assert {"name": "law_text_returns", "rows": 1} in _table_rows(_corpus_stats(copy)["tables"])


def test_the_panic_wipe_and_the_uninstall_take_it_with_the_library(tmp_path, monkeypatch):
    from src.safety import crypto_erase, uninstall

    folder = tmp_path / "library"
    folder.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(folder))
    _backup_with_a_return(folder / "open_omniscience.db")
    # The row is in the library's own file and in no other, so whatever removes the library removes it.
    assert {f.name.split("-")[0] for f in folder.rglob("*") if f.is_file()} <= {"open_omniscience.db", "law.db"}
    app = tmp_path / "app"
    app.mkdir()
    assert uninstall.plan_uninstall(app, remove_folder=True, wipe_data=True)["wipe_data_dir"] == str(folder)
    crypto_erase.quick_crypto_erase(confirm=True, data_dir=folder)
    assert not (folder / "open_omniscience.db").exists()


def test_an_older_library_gains_the_empty_table_and_nothing_else_changes(tmp_path):
    import os
    import subprocess
    import sys

    env = {**os.environ, "OO_DATA_DIR": str(tmp_path)}

    def alembic(*args):
        res = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=Path(__file__).resolve().parents[1], env=env,
                             capture_output=True, text=True, encoding="utf-8")
        assert res.returncode == 0, res.stdout + res.stderr

    def everything():
        names = [n for (n,) in _q(db, "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {n: _q(db, f'SELECT * FROM "{n}"') for n in names if n not in ("alembic_version", "law_text_returns")}

    db = tmp_path / "open_omniscience.db"
    alembic("upgrade", "f1150a7c2b9e")  # the step before the table
    assert _q(db, "SELECT name FROM sqlite_master WHERE name = 'law_text_returns'") == []
    _exec(db, "INSERT INTO law_documents (id, jurisdiction, title, url, watched) VALUES (7, 'de', 'GG', 'https://laws.example/gg', 1)")
    _exec(db, "INSERT INTO law_revisions (id, document_id, observed_at, content_hash) VALUES (11, 7, '2026-11-01 12:00:00', 'r1')")
    before = everything()
    alembic("upgrade", "head")
    assert everything() == before and _q(db, "SELECT COUNT(*) FROM law_text_returns") == [(0,)]
    made = {(r[1], r[2], r[3]) for r in _q(db, "PRAGMA table_info(law_text_returns)")}
    with _store(tmp_path / "fresh.db")() as s:
        s.commit()
    assert made == {(r[1], r[2], r[3]) for r in _q(tmp_path / "fresh.db", "PRAGMA table_info(law_text_returns)")}
    alembic("downgrade", "f1150a7c2b9e")
    alembic("upgrade", "head")
