"""R1136: a law revision that only reordered the text is flagged, never shown as "no change".

Row 1278 made a counted law diff that finds no added or removed line store
``REORDER_ONLY_DIFF`` (notes only, a 0 byte delta). Its security read found that such a
revision was then dropped from every list that filters on ``delta_bytes != 0``, got no
flag and no AI summary, so a clause moved from one list to another (say from
"prohibited:" to "permitted:") went unnoticed. The ruling: flag it "reordered; order not
compared" x12 on every surface that lists or counts law changes. A row stored before the
flag existed (0.7) is recognised by its diff, so the readers go through one set of
helpers in ``src.law.track``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

import src.law.track as track
from src.database.models import Base, LawDocument, LawRevision
from src.ingest import FetchResult
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "src" / "static" / "locales"
BULLETIN = ROOT / "configs" / "bulletin_i18n"
LANGS = ("en", "fr", "de", "es", "pt", "ru", "ar", "zh", "ja", "hi", "bn", "id")

_LINES = [f"Clause {i}: a person may do thing number {i} under this act." for i in range(30)]


def _html(lines: list[str]) -> str:
    return "<html><head><title>Act</title></head><body><main>" + "".join(
        f"<p>{x}</p>" for x in lines) + "</main></body></html>"


class _Fetcher:
    def __init__(self) -> None:
        self.page = ""

    def fetch(self, url: str, **_kw) -> FetchResult:
        return FetchResult(requested_url=url, final_url=url, status_code=200, content=self.page,
                           content_type="text/html", fetched_at=datetime.now(UTC))


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _doc(db) -> LawDocument:
    doc = LawDocument(jurisdiction="uk", title="Test Act", url="https://example.test/act", watched=True)
    db.add(doc)
    db.commit()
    return doc


def _reordered(db, monkeypatch) -> tuple[LawDocument, dict]:
    """Track a baseline, then the same lines in another order, counted (not aligned)."""
    monkeypatch.setattr(track, "_ALIGN_MAX_LINES", 0)  # force the counted path
    doc = _doc(db)
    f = _Fetcher()
    f.page = _html(_LINES)
    assert track.track_document(db, f, doc)["status"] == "baseline"
    f.page = _html(_LINES[15:] + _LINES[:15])
    return doc, track.track_document(db, f, doc)


def _legacy_row(db, doc: LawDocument, **kw) -> LawRevision:
    """A reorder-only revision as 0.7 stored it: no flag, a 0 delta."""
    rev = LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="h-legacy",
                      size=100, delta_bytes=0, diff=track.REORDER_ONLY_DIFF, flagged=False,
                      diff_basis="previous", **kw)
    db.add(rev)
    db.commit()
    return rev


def _moved_row(db, doc: LawDocument, **kw) -> LawRevision:
    """An aligned move as track_document stores it: flagged "moved", removed and added lines."""
    rev = LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="h-moved",
                      size=100, delta_bytes=0, diff="-b\n+b", flagged=True,
                      flag_reasons=track.MOVED_REASON, diff_basis="previous", **kw)
    db.add(rev)
    db.commit()
    return rev


def test_a_reorder_is_recorded_flagged_with_its_reason_and_says_so(db, monkeypatch):
    doc, res = _reordered(db, monkeypatch)
    assert res["status"] == "changed"
    assert res["delta_bytes"] == 0
    assert res["flagged"] is True and res["flag_reasons"] == [track.REORDERED_REASON]
    rev = db.query(LawRevision).filter_by(document_id=doc.id).order_by(LawRevision.id.desc()).first()
    assert rev.diff == track.REORDER_ONLY_DIFF
    assert rev.flagged is True and rev.flag_reasons == track.REORDERED_REASON
    assert doc.last_status.startswith("changed (")  # the status class stays "changed"
    assert "reordered; order not compared" in doc.last_status


def test_an_aligned_reorder_is_shown_as_lines_and_not_flagged_as_reordered(db):
    """Aligned (the default for a small law), a move is a removed and an added line."""
    doc = _doc(db)
    f = _Fetcher()
    f.page = _html(_LINES)
    track.track_document(db, f, doc)
    f.page = _html(_LINES[15:] + _LINES[:15])
    res = track.track_document(db, f, doc)
    assert track.REORDERED_REASON not in res["flag_reasons"]
    rev = db.query(LawRevision).order_by(LawRevision.id.desc()).first()
    assert any(x.startswith("-") for x in rev.diff.splitlines())
    assert any(x.startswith("+") for x in rev.diff.splitlines())


def test_the_helpers_recognise_a_row_stored_before_the_flag():
    assert track.law_is_flagged(False, track.REORDER_ONLY_DIFF) is True
    assert track.law_flag_reasons(None, track.REORDER_ONLY_DIFF) == [track.REORDERED_REASON]
    assert track.law_flag_reasons("reordered", track.REORDER_ONLY_DIFF) == ["reordered"]  # not twice
    assert track.law_flag_reasons("large_addition", "+x") == ["large_addition"]
    assert track.law_is_flagged(False, "+x") is False
    assert track.law_flag_reasons(None, None) == []


@pytest.mark.parametrize("stored", ["tracked", "legacy"])
def test_the_law_api_lists_counts_and_flags_it(db, monkeypatch, stored):
    from src.api.law import law_changes, law_document, law_status

    if stored == "tracked":
        doc, _ = _reordered(db, monkeypatch)
    else:
        doc = _doc(db)
        _legacy_row(db, doc)
    for flagged_only in (False, True):
        rows = law_changes(flagged_only=flagged_only, limit=50, db=db)["changes"]
        assert len(rows) == 1, (flagged_only, rows)
        assert rows[0]["flagged"] is True
        assert rows[0]["flag_reasons"] == [track.REORDERED_REASON]
    st = law_status(db=db)
    assert st["changes"] == 1 and st["flagged"] == 1
    from src.api.law import law_documents

    listed = [d for d in law_documents(db=db)["documents"] if d["id"] == doc.id]
    assert listed and listed[0]["flagged"] == 1, listed
    revs = law_document(doc.id, db=db)["revisions"]
    mine = [r for r in revs if r["diff"] == track.REORDER_ONLY_DIFF]
    assert mine and mine[0]["flagged"] is True and mine[0]["flag_reasons"] == [track.REORDERED_REASON]


def test_the_reader_page_names_it_in_words(db):
    from src.api import law as law_api

    doc = _doc(db)
    _legacy_row(db, doc)
    assert law_api._FLAG_WORDS[track.REORDERED_REASON] == "reordered; order not compared"
    assert law_api._FLAG_WORDS[track.MOVED_REASON] == "lines moved; none added or removed"
    src = (ROOT / "src" / "api" / "law.py").read_text(encoding="utf-8")
    assert "law_flag_reasons(r.flag_reasons, r.diff)" in src
    assert "if law_is_flagged(r.flagged, r.diff)" in src


@pytest.mark.parametrize("stored", ["legacy", "moved"])
def test_the_living_overview_counts_it(db, stored):
    from src.api.living import _law

    doc = _doc(db)
    (_moved_row if stored == "moved" else _legacy_row)(db, doc)
    out = _law(db, datetime.now(UTC) - timedelta(days=7))
    assert out["changes"] == 1 and out["flagged"] == 1


def test_the_home_card_says_reordered_not_plus_zero_bytes(db):
    from src.briefing.producers import law_change

    doc = _doc(db)
    _legacy_row(db, doc)
    cards = law_change(db)
    assert len(cards) == 1
    card = cards[0].to_dict() if hasattr(cards[0], "to_dict") else cards[0].__dict__
    text = json.dumps(card, ensure_ascii=False, default=str)
    assert "was only reordered: no line was added or removed, and the order was not compared." in text
    assert "its lines were only reordered" in text
    assert "changed by +0 bytes" not in text
    assert cards[0].signal["flag_reasons"] == [track.REORDERED_REASON]


@pytest.mark.parametrize("stored", ["legacy", "moved"])
def test_this_week_names_the_reordered_versions(db, stored):
    from src.law.analytics import changed_this_week

    doc = _doc(db)
    (_moved_row if stored == "moved" else _legacy_row)(db, doc)
    db.add(LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="h2", size=110,
                       delta_bytes=10, diff="+more", diff_basis="previous"))
    db.commit()
    items = changed_this_week(db)["items"]
    assert len(items) == 1 and items[0]["changes"] == 2 and items[0]["reordered"] == 1


@pytest.mark.parametrize("stored", ["legacy", "tracked", "moved"])
def test_the_bulletin_counts_and_names_it_apart_from_the_large_ones(db, stored):
    from src.bulletin import sections
    from src.bulletin.i18n import Translator
    from src.bulletin.period import resolve_period
    from src.bulletin.render import _section_groups

    doc = _doc(db)
    if stored == "legacy":
        _legacy_row(db, doc)
    elif stored == "moved":
        _moved_row(db, doc)
    else:  # as track_document stores it now: flagged, with its reason
        db.add(LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="h-t", size=100,
                           delta_bytes=0, diff=track.REORDER_ONLY_DIFF, flagged=True,
                           flag_reasons=track.REORDERED_REASON, diff_basis="previous"))
    # A flagged large change whose diff was never stored (NULL) still counts as large.
    db.add(LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="h-null", size=8000,
                       delta_bytes=4000, diff=None, flagged=True, flag_reasons="large_addition",
                       diff_basis="previous"))
    big = LawRevision(document_id=doc.id, observed_at=datetime.now(UTC), content_hash="h3", size=9000,
                      delta_bytes=5000, diff="+x", flagged=True, flag_reasons="large_addition",
                      diff_basis="previous")
    db.add(big)
    db.commit()
    period = resolve_period("weekly", end=(datetime.now(UTC) + timedelta(days=1)).date())
    out = sections.changes_of_record(db, period)
    assert out["law_revisions"] == 3
    assert out["law_revisions_flagged"] == 2  # the two large ones, never the reorder
    assert out["law_revisions_reordered"] == 1
    ex = {e["delta_bytes"]: e for e in out["law_examples"]}
    kind = "moved" if stored == "moved" else "reordered"
    assert ex[0]["reorder"] == kind and ex[0]["flagged"] is False
    assert ex[5000]["reorder"] is None and ex[5000]["flagged"] is True
    assert ex[4000]["reorder"] is None and ex[4000]["flagged"] is True
    rows = [d for _label, items in _section_groups(out, Translator("en")) for _s, d in items]
    label = "lines moved; none added or removed" if stored == "moved" else "reordered; order not compared"
    assert any(label in d for d in rows), rows
    assert any("2 flagged as large, 1 with lines only moved or reordered" in d for d in rows), rows


def test_the_living_tab_colours_law_lines_by_sign_and_names_the_reason():
    js = (ROOT / "src" / "static" / "app-living.js").read_text(encoding="utf-8")
    assert "function livingDiffHtml(text, law)" in js
    assert 'const head = !law && (l.startsWith("+++")' in js
    assert "livingDiffHtml(c.diff, true)" in js
    assert 'x === "reordered" ? t("reordered; order not compared") : x' in js
    assert '"{k} with lines only moved or reordered"' in js
    assert 'x === "moved" ? t("lines moved; none added or removed")' in js
    gov = (ROOT / "src" / "static" / "app-gov-law.js").read_text(encoding="utf-8")
    assert 'reordered: "reordered; order not compared", moved: "lines moved; none added or removed"' in gov


_APP_KEYS = (
    "reordered; order not compared",
    "{k} with lines only moved or reordered",
    "A tracked legal document was only reordered: no line was added or removed, and the order was not compared.",
    "lines moved; none added or removed",
    "A tracked legal document's lines were only moved: no line was added or removed.",
    "{n} changed lines were not aligned line by line (the time bound was reached): they are paired by "
    "position, or shown removed and then added, so these counts are not exact.",
)
_BULLETIN_KEYS = (
    "reordered; order not compared",
    "lines moved; none added or removed",
    "{n} ({flagged} flagged as large, {reordered} with lines only moved or reordered)",
)


@pytest.mark.parametrize("lang", LANGS)
def test_every_string_ships_in_twelve_languages_with_its_placeholders(lang):
    app = json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))
    for k in _APP_KEYS:
        assert app.get(k), (lang, k)
        for hole in ("{k}", "{n}"):
            assert (hole in k) == (hole in app[k]), (lang, k, hole)
    if lang == "en":
        return
    bul = json.loads((BULLETIN / f"{lang}.json").read_text(encoding="utf-8"))
    for k in _BULLETIN_KEYS:
        assert bul.get(k), (lang, k)
        for hole in ("{n}", "{flagged}", "{reordered}"):
            assert (hole in k) == (hole in bul[k]), (lang, k, hole)


def test_the_version_picker_names_a_reordered_version(db):
    from src.law.versions import reader_payload

    doc = _doc(db)
    first = LawRevision(document_id=doc.id, observed_at=datetime.now(UTC) - timedelta(days=1), content_hash="h0",
                        size=100, delta_bytes=0, diff="", full_text="a\nb", diff_basis="first")
    db.add(first)
    db.commit()
    _legacy_row(db, doc, full_text="b\na")
    versions = reader_payload(db, doc)["versions"]
    kinds = sorted(str(v["reorder"]) for v in versions)
    assert kinds == ["None", "reordered"], versions
    js = (ROOT / "src" / "static" / "ooversions.js").read_text(encoding="utf-8")
    assert 'if (v.reorder === "reordered") s += " · " + t("reordered; order not compared");' in js
    assert 'else if (v.reorder === "moved") s += " · " + t("lines moved; none added or removed");' in js


def test_the_exported_card_text_says_reordered(db):
    """Home cards leave the app through the briefing draft's Markdown export, which
    writes the card's plain summary: the reordered sentence, never "+0 bytes"."""
    from src.briefing.producers import law_change

    doc = _doc(db)
    _legacy_row(db, doc)
    card = law_change(db)[0].to_dict()
    assert "was only reordered" in card["summary"]
    assert "+0 bytes" not in card["summary"]


def test_a_move_that_aligns_is_flagged_moved_and_listed(db):
    """The read of the first R1136 build: aligned (the default for a law that fits the bound), a
    move is stored as removed and added lines with a 0 byte delta, and was left out of every list."""
    from src.api.law import law_changes, law_status
    from src.briefing.producers import law_change

    doc = _doc(db)
    f = _Fetcher()
    f.page = _html(_LINES)
    track.track_document(db, f, doc)
    f.page = _html(_LINES[15:] + _LINES[:15])
    res = track.track_document(db, f, doc)
    assert res["delta_bytes"] == 0 and res["flagged"] is True
    assert res["flag_reasons"] == [track.MOVED_REASON]
    assert "lines moved; none added or removed" in doc.last_status and doc.last_status.startswith("changed (")
    rows = law_changes(limit=50, db=db)["changes"]
    assert len(rows) == 1 and rows[0]["flag_reasons"] == [track.MOVED_REASON]
    assert law_status(db=db)["changes"] == 1
    card = law_change(db)[0].to_dict()
    assert "lines were only moved: no line was added or removed." in card["summary"]


def test_a_same_length_edit_is_not_called_a_move(db):
    doc = _doc(db)
    f = _Fetcher()
    f.page = _html(_LINES)
    track.track_document(db, f, doc)
    f.page = _html(_LINES[:-1] + [_LINES[-1].replace("29", "92")])
    res = track.track_document(db, f, doc)
    assert res["delta_bytes"] == 0 and track.MOVED_REASON not in res["flag_reasons"]


def test_the_ingest_report_names_the_reorder(db):
    from src.law.ingest_report import law_ingest_report

    doc = _doc(db)
    _legacy_row(db, doc)
    rows = law_ingest_report(db)["per_document"]
    assert len(rows) == 1, rows
    assert rows[0]["latest_small_revision"]["reorder"] == "reordered"


def test_the_compare_view_says_when_blocks_were_not_aligned(monkeypatch):
    import src.versioned.diff_bound as bound
    from src.versioned.compare import side_by_side

    a = [f"| {'abc'[i % 3]}" for i in range(300)]
    b = ["| x"] + a[:-1]
    monkeypatch.setattr(bound, "COUNTED_MAX_STEPS", 0)
    out = side_by_side("\n".join(a), "\n".join(b))
    # In the units of the tally beside it: the rows shown as changed, added or removed.
    assert out["method"] == "line"
    assert 0 < out["unaligned_lines"] <= out["changed"] + out["added"] + out["removed"], out
    monkeypatch.setattr(bound, "COUNTED_MAX_STEPS", 10**9)
    full = side_by_side("\n".join(a), "\n".join(b))
    assert full["method"] == "line" and full["unaligned_lines"] == 0
    js = (ROOT / "src" / "static" / "ooversions.js").read_text(encoding="utf-8")
    assert "c.unaligned_lines ?" in js


@pytest.mark.parametrize("stored", ["moved"])
def test_the_version_picker_names_a_moved_version(db, stored):
    from src.law.versions import reader_payload

    doc = _doc(db)
    db.add(LawRevision(document_id=doc.id, observed_at=datetime.now(UTC) - timedelta(days=1), content_hash="h0",
                       size=100, delta_bytes=0, diff="", full_text="a\nb", diff_basis="first"))
    db.commit()
    _moved_row(db, doc, full_text="b\na")
    kinds = sorted(str(v["reorder"]) for v in reader_payload(db, doc)["versions"])
    assert kinds == ["None", "moved"]


def test_the_ai_prompt_says_a_moved_version_only_moved(db):
    from src.law.summarize import _build_prompt

    doc = _doc(db)
    moved = _moved_row(db, doc)
    assert "the same lines only moved" in _build_prompt(doc, moved)
    plain = LawRevision(document_id=doc.id, diff="-a\n+b", flag_reasons=None)
    assert "only moved" not in _build_prompt(doc, plain)


def test_a_same_shape_unaligned_block_counts_only_its_changed_rows():
    import src.versioned.diff_bound as bound

    a = [f"line {i}" for i in range(10)]
    b = list(a)
    b[3], b[7] = "changed 3", "changed 7"
    got: list[int] = []
    old = bound.COUNTED_MAX_STEPS
    try:
        bound.COUNTED_MAX_STEPS = 0
        ops = bound.refined_opcodes(a, b, got)
    finally:
        bound.COUNTED_MAX_STEPS = old
    assert ops is not None
    assert sum(got) in (0, 2), got  # 0 when the first pass already isolated the two lines
