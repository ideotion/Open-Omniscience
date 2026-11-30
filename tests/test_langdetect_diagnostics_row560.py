"""Row 560: the field Diagnostics zip says how sure the language detector is on the user's own store, in counts only.

A bounded random sample (stated), the detector version and gate, a 0.05-bin histogram of the top probability per top
language, the count under the 0.90 gate, and agreement with the declared language. Never a text, title, URL, source
name or id. Read by primary key (never a table scan), reads only, never raises, cut to its slot's 3,000 bytes.
"""

from __future__ import annotations

import json
import random

import pytest
from sqlalchemy.orm import sessionmaker

from src.analytics import langdetect as ld
from src.analytics import langdetect_diagnostics as m
from src.api import diagnostics_slots as slots
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

_EN = (
    "Parliament approved the regional infrastructure budget after a long committee inquiry into energy policy. "
    * 4
)
_DE = (
    "Das Parlament hat den regionalen Haushalt nach einer langen Untersuchung zur Energiepolitik beschlossen. "
    * 4
)
_SECRET_TITLE = "a title that must never reach the bundle"
_SECRET_URL = "https://never-in-the-bundle.test/"

needs_detector = pytest.mark.skipif(
    ld._get_identifier() is None, reason="py3langid is not installed in this venv"
)


@pytest.fixture()
def db(monkeypatch):
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="A Source Name Never Shown", domain="never-in-the-bundle.test", enabled=True))
    s.commit()
    monkeypatch.setattr("src.database.session.get_session", lambda: s)
    return s


def _add(db, i: int, body: str, lang: str | None, quarantined: bool = False) -> None:
    db.add(
        Article(
            url=f"{_SECRET_URL}{i}",
            canonical_url=f"{_SECRET_URL}{i}",
            source_id=1,
            title=_SECRET_TITLE,
            content=body,
            hash=f"h{i}",
            language=lang,
            quarantined=quarantined,
        )
    )


@needs_detector
def test_counts_per_top_language_with_histogram_gate_and_declared_agreement(db):
    for i in range(30):
        _add(db, i, _EN, "en" if i % 2 else None)
    for i in range(30, 40):
        _add(db, i, _DE, "en")  # declared wrongly: the gated decision disagrees
    _add(db, 40, "too short", "en")
    _add(db, 41, _EN, "en", quarantined=True)  # never sampled
    db.commit()
    out = m.measure(random.Random(1))
    assert out["detector"]["min_prob"] == 0.90 and out["detector"]["py3langid"] != "not installed"
    assert out["read"] == 41 and out["under_min_chars"] == 1 and out["classified"] == 40
    assert out["capped_by"] == "store size"
    langs = out["by_top_language"]
    assert langs["en"]["n"] == 30 and langs["de"]["n"] == 10
    for v in langs.values():
        bins = [int(x) for x in v["hist"].split(",")]
        assert len(bins) == 20 and sum(bins) == v["n"] and 0 <= v["under_min_prob"] <= v["n"]
    d = out["declared"]
    assert d["agrees"] == 15 and d["disagrees"] + d["no_decision"] == 10
    assert (
        sum(d.values()) == 25
    )  # 15 declared en + 10 declared en on German text; undeclared rows are not counted


@needs_detector
def test_nothing_identifying_reaches_the_member(db):
    for i in range(20):
        _add(db, i, _EN, "en")
    db.commit()
    text = json.dumps(m.diagnostics_member(slots.budget_of("language-detection.json")))
    for secret in (
        _SECRET_TITLE,
        _SECRET_URL,
        "never-in-the-bundle",
        "A Source Name",
        "Parliament",
        "approved",
    ):
        assert secret not in text
    assert '"id"' not in text


def test_the_sample_is_bounded_and_read_by_primary_key(db, monkeypatch):
    for i in range(50):
        _add(db, i, _EN, "en")
    db.commit()
    monkeypatch.setattr(m, "SAMPLE_MAX", 7)
    seen: list[str] = []
    from sqlalchemy import event

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def spy(_c, _cur, statement, *_a):
        seen.append(statement)

    rows = m._sample(db, random.Random(3), deadline=float("inf"))
    assert len(rows) == 7
    article_reads = [s for s in seen if "FROM articles" in s and "max(" not in s.lower()]
    assert article_reads and all(" IN (" in s for s in article_reads), (
        "articles are read by id, never scanned"
    )


def test_an_empty_store_and_a_missing_detector_are_said_not_zero(db, monkeypatch):
    assert m._sample(db, random.Random(1), deadline=float("inf")) == []
    monkeypatch.setattr(ld, "_get_identifier", lambda: None)
    out = m.measure()
    assert (
        out["not_measured"] == "the detector is not available in this install"
        and "by_top_language" not in out
    )


def test_the_member_never_raises_and_withholds_the_error_words(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("SELECT content FROM articles WHERE secret")

    monkeypatch.setattr(m, "measure", boom)
    out = m.diagnostics_member(3000)
    assert out == {"error": "RuntimeError", "error_words": "withheld"} and "secret" not in json.dumps(out)


def _ceiling() -> dict:
    h = ",".join(["400"] * 20)
    langs = {
        f"l{i:02d}x": {"n": 400, "under_min_prob": 400, "hist": h} for i in range(m.LANGS_SHOWN)
    }
    langs["other"] = {"n": 400, "under_min_prob": 400, "hist": h, "languages": 128}
    return {
        "method": "random_ids_read_by_primary_key",
        "detector": {"py3langid": "10.10.10", "min_prob": 0.9, "min_chars": 200, "max_chars": 5000},
        "sample_max": 400,
        "seconds_max": 20.0,
        "read": 400,
        "under_min_chars": 400,
        "classified": 400,
        "seconds": 20.01,
        "capped_by": "store size",
        "by_top_language": langs,
        "declared": {"agrees": 400, "disagrees": 400, "no_decision": 400},
        "hist_bins": "20 counts, comma-separated, bins of 0.05 from 0.00; the last is 0.95 to 1.00",
    }


def test_the_slot_budget_holds_the_member_at_its_ceiling_as_the_bundle_writes_it():
    """3,000 is measured, not guessed: thirteen rows, every count at the sample's 400, written indented."""
    assert slots.budget_of("language-detection.json") == 3_000 == m.DEFAULT_MAX_BYTES
    assert m.SAMPLE_MAX == 400 and m.BINS == 20
    assert len(json.dumps(_ceiling(), indent=2)) <= 3_000


def test_over_budget_the_histograms_go_first_then_the_rarest_languages(monkeypatch):
    monkeypatch.setattr(m, "measure", _ceiling)
    out = m.diagnostics_member(1500)
    assert out["cut"].startswith("histograms") and all(
        "hist" not in v for v in out["by_top_language"].values()
    )
    assert len(json.dumps(out, separators=(",", ":"))) <= 1500
