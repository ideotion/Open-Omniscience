"""Law-ingest reliability: did the 2026-08-07 fixes actually reach the data?

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Both law fixes heal on a document's next SUCCESSFUL poll and neither is reported
anywhere, so "has this reached all 23 documents?" had no answer -- and a portal that
cannot be fetched never heals, which is exactly the case a maintainer needs to see.

The delicate assertion here is the one about chrome residue: it is NOT a pre-strip
detector, because the strip stage deliberately leaves undeclared chrome (a text heuristic
would eat an Act's section headings -- pinned in tests/test_boilerplate_strip.py). A
future reader who mistakes residue for "the strip did not run" would go hunting a defect
that is not there, so the distinction is tested in both directions.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, LawDocument, LawRevision, Source
from src.law.ingest_report import CHROME_MARKERS, law_ingest_report
from tests._app_engine import app_sqlite_engine

_RE_EXTRACTED = "re-read with strip-1 (-2100 bytes of page chrome); the document itself is unchanged"


@pytest.fixture
def db():
    engine = app_sqlite_engine(":memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _doc(session, **kw) -> LawDocument:
    d = LawDocument(
        jurisdiction=kw.pop("jurisdiction", "uk"),
        title=kw.pop("title", "An Act 2018"),
        url=kw.pop("url", "https://example.test/act"),
        last_checked_at=kw.pop("last_checked_at", datetime.now(UTC)),
        **kw,
    )
    session.add(d)
    session.commit()
    return d


# ------------------------------------------------------------ the healing is visible


def test_a_re_extracted_document_is_counted_as_healed(db):
    _doc(db, last_status=_RE_EXTRACTED, baseline_text="Clean Act text.")
    r = law_ingest_report(db)
    assert r["re_extracted"] == 1
    assert r["last_status_mix"] == {"re_extracted": 1}
    assert r["per_document"][0]["re_extracted"] is True
    assert r["per_document"][0]["verdict"] == "re_extracted"


def test_a_document_that_cannot_be_fetched_is_the_one_worth_seeing(db):
    """A portal that cannot be fetched never heals: its verdict and check time say so."""
    checked = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
    _doc(
        db,
        last_status="fetch error: HTTP 503 from https://example.test/act",
        last_checked_at=checked,
    )
    r = law_ingest_report(db)
    assert r["re_extracted"] == 0
    assert r["last_status_mix"] == {"error": 1}
    row = r["per_document"][0]
    assert row["verdict"] == "error"
    assert row["last_checked_at"].startswith("2026-11-01T06:00:00")


def test_a_healed_document_polled_again_is_not_reported_as_awaiting(db):
    """F10 (diagnostics 2026-11-07): the counter this replaced said "23 of 23 awaiting".

    The tracker writes "re-read with ..." on ONE poll; the next poll of the same unchanged
    document writes "unchanged". A counter of "checked, last status not a re-read" therefore
    read N of N on a fully healed install. The report now says what the last check recorded.
    """
    _doc(db, last_status="unchanged", baseline_text="Clean Act text.")
    _doc(
        db,
        last_status="baseline captured",
        baseline_text="Clean Act text.",
        url="https://example.test/b",
    )
    r = law_ingest_report(db)
    assert "awaiting_re_extraction" not in r
    assert r["re_extracted"] == 0
    assert r["last_status_mix"] == {"baselined": 1, "unchanged": 1}
    assert "not a count of documents still to heal" in r["caveat"]
    assert "never proof" in r["caveat"]  # a failing verdict is a candidate, not a finding


def test_the_status_mix_uses_the_law_tabs_own_verdicts(db):
    """One classification, never a second guess: the mix must agree with the Law tab."""
    from src.api.law import _verdict_of

    statuses = [
        "deferred: Crawl-delay 30 s: not before 2026-11-08T06:00:00Z",
        "fetch error: robots.txt disallows https://example.test/act",
        "changed (+12 bytes vs baseline)",
        "no usable text extracted",
        None,
    ]
    for i, st in enumerate(statuses):
        _doc(db, last_status=st, url=f"https://example.test/{i}")
    r = law_ingest_report(db)
    want: dict[str, int] = {}
    for st in statuses:
        want[_verdict_of(st)] = want.get(_verdict_of(st), 0) + 1
    assert r["last_status_mix"] == want
    assert sum(r["last_status_mix"].values()) == r["documents"]
    assert [row["verdict"] for row in r["per_document"]] == [_verdict_of(st) for st in statuses]


def test_a_never_checked_document_is_not_smeared_into_awaiting(db):
    """No outcome to classify yet is its own fact, counted once and only once.

    (The same rule law_coverage already applies to its verdict tally: a document with no
    outcome must not be counted both as "never checked" and as a bad outcome.)
    """
    _doc(db, last_checked_at=None, last_status=None)
    r = law_ingest_report(db)
    assert r["never_checked"] == 1
    assert r["last_status_mix"] == {"never_checked": 1}
    assert r["re_extracted"] == 0
    assert r["per_document"][0]["last_checked_at"] is None


# --------------------------------------------------------------- the residue measure


def test_chrome_that_survived_into_the_stored_body_is_reported(db):
    _doc(db, baseline_text="Skip to main content Cymraeg\n1 Overview\nThis Act provides.")
    r = law_ingest_report(db)
    assert r["with_chrome_residue"] == 1
    assert r["chrome_markers_found"] == {"Cymraeg": 1, "Skip to main content": 1}
    assert set(r["per_document"][0]["chrome_residue"]) == {"Skip to main content", "Cymraeg"}


def test_residue_does_not_contradict_a_successful_re_read(db):
    """The direction that matters: residue is EXPECTED after a correct strip.

    The strip removes what the markup declares to be chrome and leaves the rest, so a
    document can be correctly re-read AND still contain a skip link. Reporting that as
    "the strip did not run" would send a reader after a defect that is not there.
    """
    _doc(db, last_status=_RE_EXTRACTED, baseline_text="Skip to main content\n1 Overview\nThe Act.")
    r = law_ingest_report(db)
    assert r["re_extracted"] == 1
    assert r["with_chrome_residue"] == 1
    assert r["per_document"][0]["re_extracted"] is True
    assert "NOT evidence" in r["caveat"]


def test_clean_stored_text_reports_no_residue(db):
    """The twin: an over-eager marker list would flag ordinary statute text."""
    _doc(
        db,
        baseline_text=(
            "1 Overview\nThis Act makes provision about the protection of personal data. "
            "Part 2 contains general processing provisions and applies to all controllers."
        ),
    )
    r = law_ingest_report(db)
    assert r["with_chrome_residue"] == 0
    assert r["chrome_markers_found"] == {}


def test_the_marker_vocabulary_is_declared_a_floor(db):
    _doc(db, baseline_text="Some text.")
    r = law_ingest_report(db)
    assert "FLOOR" in r["caveat"]
    assert len(CHROME_MARKERS) > 0


# --------------------------------------------------------- the poll-date-as-pub-date


def test_a_law_article_still_carrying_a_publication_date_is_counted(db):
    """The exact residue of the "Published 2026-07-31 for a 2018 Act" defect.

    upsert_law_corpus_article clears this on the next sync, so a non-zero count means
    the sync has not reached that document yet -- a fact, not a heuristic.
    """
    from src.law.corpus import law_canonical_url

    d = _doc(db, baseline_text="The Act.")
    src = Source(name="Law (uk)", domain="law.uk.local")
    db.add(src)
    db.commit()
    db.add(
        Article(
            url=law_canonical_url(d),
            canonical_url=law_canonical_url(d),
            source_id=src.id,
            title=d.title,
            content="The Act.",
            hash="h1",
            published_at=datetime(2026, 7, 31, tzinfo=UTC),
        )
    )
    db.commit()
    r = law_ingest_report(db)
    assert r["stored_publication_dates"] == 1
    assert r["per_document"][0]["stored_publication_date"] is not None


def test_a_healed_article_reports_no_publication_date(db):
    """The twin -- after the sync clears it, the field must go quiet."""
    from src.law.corpus import law_canonical_url

    d = _doc(db, baseline_text="The Act.")
    src = Source(name="Law (uk)", domain="law.uk.local")
    db.add(src)
    db.commit()
    db.add(
        Article(
            url=law_canonical_url(d),
            canonical_url=law_canonical_url(d),
            source_id=src.id,
            title=d.title,
            content="The Act.",
            hash="h1",
            published_at=None,
        )
    )
    db.commit()
    r = law_ingest_report(db)
    assert r["stored_publication_dates"] == 0
    assert r["per_document"][0]["stored_publication_date"] is None


# ------------------------------------------------------------------- shape + honesty


def test_an_install_with_no_tracked_law_reports_an_honest_empty(db):
    r = law_ingest_report(db)
    assert r["documents"] == 0
    assert r["per_document"] == []
    assert r["method"] and r["caveat"]


def test_the_structured_half_counts_nothing_where_nothing_was_captured(db, monkeypatch):
    monkeypatch.setattr("src.versioned.store.lane_exists", lambda kind: False)
    s = law_ingest_report(db)["structured"]
    assert s["documents_captured"] == 0 and s["provisions_stored"] == 0 and s["error"] is None
    assert s["adapters"] == ["clml", "gii"], "row 1378: both adapters of this build are named"
    assert "documents_reparsed" not in s and "is not kept" in s["note"]


def test_the_structured_half_counts_what_the_adapters_captured(db, tmp_path, monkeypatch):
    """Row 1378: the count was a literal 0 on a store that held two German acts."""
    from src.law.adapters.gii import parse_gii
    from src.law.lane_sync import record_document
    from src.versioned import store

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("src.paths.data_dir", lambda: tmp_path)
    store.dispose_all()
    try:
        doc = _doc(db, url="https://www.gesetze-im-internet.de/gg/xml.zip", jurisdiction="de", baseline_text="x")
        doc.lane_key = "w8-gg"
        rev = LawRevision(document_id=doc.id, content_hash="h", lane_key="w8-gg-r1")
        parsed = parse_gii((Path(__file__).parent / "fixtures/law/gii/gg_excerpt.xml").read_bytes())
        assert record_document(doc, rev, parsed, provisions=parsed.provisions) == "recorded"
        s = law_ingest_report(db)["structured"]
        assert s["documents_captured"] == 1 and s["provisions_stored"] == len(parsed.provisions) > 1
        monkeypatch.setattr("src.versioned.store.lane_session", lambda kind: (_ for _ in ()).throw(OSError("no")))
        s = law_ingest_report(db)["structured"]
        assert s["documents_captured"] is None and s["error"], "a file that could not be read is not a count of none"
    finally:
        store.dispose_all()


def test_the_adapter_selftest_proves_each_parser_runs_in_this_install(db):
    tests = law_ingest_report(db)["structured"]["adapter_selftest"]
    assert set(tests) == {"clml", "gii"}
    assert all(row["ok"] is True and row["state"] == "passed" and row["text_recovered_pct"] >= 80.0 for row in tests.values())
    assert tests["clml"]["provisions"] == 3


def test_a_missing_sample_is_not_a_parser_that_failed(db, monkeypatch):
    monkeypatch.setattr("src.law.ingest_report._ADAPTER_FIXTURES", (("clml", "not-here.xml"), ("gii", "PROVENANCE.md")))
    tests = law_ingest_report(db)["structured"]["adapter_selftest"]
    assert (tests["clml"]["ok"], tests["clml"]["state"]) == (None, "sample-missing")
    assert (tests["gii"]["ok"], tests["gii"]["state"]) == (False, "failed")


def test_no_field_in_the_report_is_score_shaped(db):
    _doc(db, baseline_text="Skip to main content The Act.", last_status=_RE_EXTRACTED)
    r = law_ingest_report(db)
    banned = ("score", "ranking", "rating", "grade", "quality", "health_score")

    def walk(node, path=""):
        if isinstance(node, dict):
            for k, v in node.items():
                assert not any(b in str(k).lower() for b in banned), f"{path}.{k}"
                walk(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(r)


def test_the_per_document_list_is_bounded_and_says_so(db):
    from src.law.ingest_report import _MAX_LISTED

    for i in range(_MAX_LISTED + 5):
        _doc(db, title=f"Act {i}", url=f"https://example.test/act/{i}", baseline_text="x")
    r = law_ingest_report(db)
    assert r["documents"] == _MAX_LISTED + 5
    assert r["listed"] == _MAX_LISTED
    assert r["truncated"] == 5  # stated, never a silent cut
    # the mix counts EVERY document; only the rows are capped
    assert sum(r["last_status_mix"].values()) == _MAX_LISTED + 5


# ------------------------------------------------------------------- the verdict badge


def test_a_re_read_is_its_own_verdict_and_not_other():
    """Ruling 35 succeeding must not read as "we do not know what happened"."""
    from src.api.law import _verdict_of

    assert _verdict_of(_RE_EXTRACTED) == "re_extracted"


def test_the_neighbouring_verdicts_are_unchanged():
    """The twin: a new branch must not capture outcomes that already had a verdict."""
    from src.api.law import _verdict_of

    assert _verdict_of("unchanged") == "unchanged"
    assert _verdict_of("changed (+120 bytes vs baseline)") == "changed"
    assert _verdict_of("baseline captured") == "baselined"
    assert _verdict_of("version already recorded") == "other"


# ------------------------------------------------------------------ zero network


def test_the_report_opens_no_socket_at_all(db, monkeypatch):
    """Network-free BY CONSTRUCTION, not merely by convention.

    Stronger than engaging the kill switch, which would only prove the guard works: here
    every socket entry point RAISES, so the report completing at all is proof it never
    tried. A diagnostic an operator runs to understand a stalled install must not be the
    thing that reaches for the network.
    """
    import socket

    def _boom(*a, **kw):  # pragma: no cover - the point is that it never runs
        raise AssertionError("law_ingest_report attempted a network call")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket.socket, "connect", _boom)

    _doc(db, last_status=_RE_EXTRACTED, baseline_text="Skip to main content\n1 The Act.")
    r = law_ingest_report(db)
    assert r["documents"] == 1
    assert r["structured"]["adapter_selftest"]["gii"]["ok"] is True  # the fixture read is local


# ------------------------------------------------- revisions that barely moved (row 72)


def _rev(session, doc, delta, diff, n, basis="previous"):
    from src.database.models import LawRevision

    session.add(LawRevision(document_id=doc.id, observed_at=datetime(2026, 11, n, tzinfo=UTC),
                            content_hash=f"h{doc.id}-{n}", size=1000 + (delta or 0), delta_bytes=delta, diff=diff,
                            diff_basis=basis))
    session.commit()


def test_revisions_that_barely_moved_are_counted_and_the_newest_is_quoted(db):
    """Field data 2026-11-08: five legislation.gov.uk documents ended every poll in
    "changed (+0 bytes)" or "(+1 bytes)". The report now counts such revisions and quotes
    the newest one's stored diff, so the next field report shows what changed."""
    d = _doc(db, last_status="changed (+1 bytes vs the previous version)")
    _rev(db, d, 2400, "+PART 2 inserted", 1)
    _rev(db, d, 1, "-Page generated 10:41\n+Page generated 10:42", 2)
    _rev(db, d, 0, "-token abc\n+token abd", 3)
    r = law_ingest_report(db)
    row = r["per_document"][0]
    assert (row["revisions"], row["small_revisions"]) == (3, 2)
    assert row["latest_small_revision"]["delta_bytes"] == 0
    assert row["latest_small_revision"]["diff_excerpt"] == "-token abc\n+token abd"
    assert row["latest_small_revision"]["diff_truncated"] is False
    assert (r["with_small_revisions"], r["small_revisions"]) == (1, 2)
    assert "not a verdict" in r["caveat"]


def test_a_document_with_only_real_sized_changes_quotes_nothing(db):
    d = _doc(db)
    _rev(db, d, -5000, "-a repealed Part", 1)
    _rev(db, d, None, "-unknown size", 2)  # no delta recorded: never counted as small
    r = law_ingest_report(db)
    row = r["per_document"][0]
    assert (row["revisions"], row["small_revisions"], row["latest_small_revision"]) == (2, 0, None)
    assert r["with_small_revisions"] == 0


def test_the_quoted_diff_is_capped_and_says_so(db):
    from src.law.ingest_report import _SMALL_DIFF_EXCERPT_CHARS

    d = _doc(db)
    _rev(db, d, 1, "+" + "x" * (_SMALL_DIFF_EXCERPT_CHARS * 3), 1)
    row = law_ingest_report(db)["per_document"][0]
    assert len(row["latest_small_revision"]["diff_excerpt"]) == _SMALL_DIFF_EXCERPT_CHARS
    assert row["latest_small_revision"]["diff_truncated"] is True


def test_a_first_capture_and_a_baseline_measured_row_are_never_small(db):
    """A first capture records 0 against nothing, and a baseline-measured row measures drift
    from the first capture, so neither says a poll barely moved the text."""
    d = _doc(db)
    _rev(db, d, 0, None, 1, basis="first")
    _rev(db, d, 3, "-x\n+y", 2, basis="baseline")
    _rev(db, d, 2, "-old\n+new", 3, basis=None)
    r = law_ingest_report(db)
    row = r["per_document"][0]
    assert (row["revisions"], row["small_revisions"], row["latest_small_revision"]) == (3, 0, None)
    assert r["with_small_revisions"] == 0 and r["small_revision_chars"] == 16
