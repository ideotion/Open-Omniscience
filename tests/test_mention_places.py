"""A mention keeps its source's country and city whichever path writes it, and the ones written without are filled in.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE DEFECT (audit R-COUNTRY, 2026-12-24; every release up to 0.6.0): collection wrote the source's country on each keyword
mention; a re-index, the backfill and an import wrote ``article.country``, which collection never sets. So after either, the
per-country trends, the Insights map, the map's country panel and the bulletin left those articles out.

The figures compared here are those of the readers themselves, before an export and after an import (or a re-index).
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from src.analytics import mention_places as mp
from src.analytics import queries as q
from src.analytics.extract import get_extractor
from src.analytics.store import backfill_corpus, index_article, reindex_all_batch
from src.database.country_form import writing_in
from src.database.models import Article, Source, SourceMetadata
from tests import test_derived_carry as dc

_ROOT = Path(__file__).resolve().parent.parent
_NOW = datetime.now(UTC).replace(microsecond=0)

#: (name, domain, country, city)
_SOURCES = [
    ("Le Test", "letest.example", "fr", "Lyon"),
    ("Der Test", "dertest.example", "de", None),
    ("Nowhere Post", "nowhere.example", None, None),
    ("City Only", "cityonly.example", None, "Atlantis"),
]
_BODY = "Energy prices rose in {p} as the budget talks stalled. NATO and the OECD sent observers. Budget energy {n}."
_PLACES = ("Berlin", "Paris", "Madrid")


@pytest.fixture(params=["alpha2", "alpha3"])
def form(request):
    dc._FORM[0] = request.param
    with writing_in(request.param):
        yield request.param
    dc._FORM[0] = "alpha2"


@pytest.fixture
def alpha2():
    """A test that names country codes says which form the store keeps, whatever ran before it."""
    with writing_in("alpha2"):
        yield


def _library(path, per_source: int = 5) -> None:
    """A library as collection leaves it: no article has a country of its own, every mention its source's."""
    dc._schema(path)
    engine, s = dc._session(path)
    try:
        n = 0
        for name, domain, country, city in _SOURCES:
            src = Source(name=name, domain=domain, country=country)
            s.add(src)
            s.flush()
            if city:
                s.add(SourceMetadata(source_id=src.id, city=city))
            s.commit()
            for i in range(per_source):
                n += 1
                day = _NOW - timedelta(days=i)
                a = Article(
                    url=f"https://{domain}/{i}", canonical_url=f"https://{domain}/{i}", source_id=src.id, title=f"Budget {n}",
                    content=_BODY.format(p=_PLACES[n % 3], n=n), hash=f"m{n:04d}", language="en", published_at=day, created_at=day,
                )
                s.add(a)
                s.commit()
                index_article(s, a, extractor=get_extractor("baseline"), country=src.country, city=city)  # as the collector calls it
    finally:
        s.close()
        engine.dispose()


def _figures(path) -> dict:
    """What the per-country screens read, through their own readers."""
    from src.bulletin.coverage import country_coverage
    from src.bulletin.period import Period

    engine, s = dc._session(path)
    try:
        area = q.map_data(s, days=None)
        today = _NOW.date()
        period = Period("monthly", today - timedelta(days=30), today + timedelta(days=2), today - timedelta(days=60))
        cover = country_coverage(s, period)
        return {
            "top": {cc: sorted((t["normalized"], t["mentions"]) for t in q.top_terms(s, days=30, country=cc)["terms"]) for cc in ("fr", "de")},
            "trend": {cc: [tuple(p.values()) for p in q.trend(s, "budget", country=cc)["points"]] for cc in ("fr", "de")},
            "panel": sorted((r["country"], r["articles"], r["keywords"]) for r in q.source_country_counts(s)["by_country"]),
            "map": sorted((c["code"], sorted((t["term"], t["mentions"]) for t in c["top"])) for c in area["countries"]),
            "cities": sorted((c["name"], c["country"], sorted((t["term"], t["mentions"]) for t in c["top"])) for c in area["cities"]),
            "bulletin": sorted((c["country"], c["local"]["articles"], c["international"]["articles"])
                               for c in cover["countries"]),
        }
    finally:
        s.close()
        engine.dispose()


def _nonempty(f: dict) -> None:
    assert f["top"]["fr"] and f["top"]["de"] and f["trend"]["fr"], f
    assert [c for c, _ in f["map"]] == ["de", "fr"] and ("Lyon", "fr") in [c[:2] for c in f["cities"]]
    assert {c: (a, k > 0) for c, a, k in f["panel"]} == {"de": (5, True), "fr": (5, True)}
    assert [c[0] for c in f["bulletin"]] and all(c[1] == 5 for c in f["bulletin"])


# --- (1) every writer keeps the country ------------------------------------------------------------------------------- #


@pytest.mark.parametrize("carry", [True, False])
def test_the_per_country_figures_are_the_same_before_an_export_and_after_an_import(tmp_path, monkeypatch, form, carry):
    with writing_in("alpha2"):
        dc._FORM[0] = "alpha2"
        _library(tmp_path / "backup.db")
        want = _figures(tmp_path / "backup.db")
    _nonempty(want)
    dc._FORM[0] = form
    dc._schema(tmp_path / "empty.db")
    r = dc._restore(tmp_path / "backup.db", tmp_path / "empty.db", tmp_path / "in.db", carry=carry, monkeypatch=monkeypatch)
    assert bool(r["reindexed"]) is not carry, "each path is the one under test"
    con = sqlite3.connect(tmp_path / "in.db")
    con.execute("DELETE FROM screening_pending")  # the junk screening an import queues, done: until then no figure counts its articles
    con.commit()
    con.close()
    assert _figures(tmp_path / "in.db") == want


@pytest.mark.parametrize("how", ["re-index", "backfill"])
def test_a_re_index_and_the_backfill_keep_the_per_country_figures(tmp_path, form, how):
    path = tmp_path / "lib.db"
    _library(path)
    want = _figures(path)
    engine, s = dc._session(path)
    try:
        if how == "backfill":
            s.execute(text("DELETE FROM keyword_mentions"))
            s.commit()
            backfill_corpus(s, extractor=get_extractor("baseline"))
        else:
            reindex_all_batch(s, extractor=get_extractor("baseline"), limit=500, after_id=0)
    finally:
        s.close()
        engine.dispose()
    assert _figures(path) == want


@pytest.mark.usefixtures("alpha2")
def test_a_mention_takes_its_articles_country_only_when_the_source_has_none(tmp_path):
    dc._schema(tmp_path / "a.db")
    engine, s = dc._session(tmp_path / "a.db")
    try:
        for i, (src_cc, art_cc, want) in enumerate([("fr", "de", "fr"), (None, "de", "de"), (None, None, None)]):
            src = Source(name=f"s{i}", domain=f"s{i}.example", country=src_cc)
            s.add(src)
            s.flush()
            a = Article(url=f"https://s{i}.example/1", canonical_url=f"https://s{i}.example/1", source_id=src.id, title="Budget",
                        content="Budget energy prices.", hash=f"p{i}", language="en", country=art_cc, created_at=_NOW)
            s.add(a)
            s.commit()
            index_article(s, a, extractor=get_extractor("baseline"))
            assert {r[0] for r in s.execute(text("SELECT country FROM keyword_mentions WHERE article_id = :a"), {"a": a.id})} == {want}
    finally:
        s.close()
        engine.dispose()


# --- (2) the repair --------------------------------------------------------------------------------------------------- #


_REAL_TAKEN = mp._taken


@pytest.fixture(autouse=True)
def _no_other_work(monkeypatch):
    monkeypatch.setattr(mp, "_taken", lambda: None)
    monkeypatch.setattr(mp, "_checked", {"bind": None, "at": 0.0, "found": False, "run": 0})
    monkeypatch.setattr(mp, "_refresh_readers", lambda: None)


def _rows(path, columns: str = "*") -> list:
    con = sqlite3.connect(path)
    try:
        return con.execute(f"SELECT {columns} FROM keyword_mentions ORDER BY id").fetchall()
    finally:
        con.close()


def _erase(path, where: str = "1") -> None:
    con = sqlite3.connect(path)
    con.execute(f"UPDATE keyword_mentions SET country = NULL, city = NULL WHERE {where}")
    con.commit()
    con.close()


class _Ctx:
    def __init__(self, stop_after: int | None = None):
        self.windows, self.stop_after = 0, stop_after

    @property
    def stopping(self) -> bool:
        return self.stop_after is not None and self.windows >= self.stop_after

    def set_progress(self, **_k) -> None:
        self.windows += 1


def _fill(path, ctx=None) -> dict:
    engine, s = dc._session(path)
    s.close()
    try:
        return mp.fill_missing_places(engine, ctx)
    finally:
        engine.dispose()


def test_the_repair_gives_back_every_country_and_city_and_changes_nothing_else(tmp_path, form):
    path = tmp_path / "lib.db"
    _library(path)
    want, rows = _figures(path), _rows(path)
    con = sqlite3.connect(path)
    everything = {t: con.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                  for t in ("articles", "sources", "source_metadata", "article_index_stamps", "article_www_stamps", "keywords")}
    con.close()
    _erase(path)
    assert not _figures(path)["map"], "the fixture must show the defect"

    out = _fill(path)

    assert out["ended"] == "filled" and out["finished_at"]
    assert _rows(path) == rows and _figures(path) == want
    had = list(_rows(path, "country, city"))
    assert out["countries"] == sum(1 for c, _ in had if c) and out["no_country"] == sum(1 for c, _ in had if not c) > 0
    assert out["cities"] == sum(1 for _, c in had if c) > 0
    con = sqlite3.connect(path)
    assert everything == {t: con.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in everything}
    con.close()


@pytest.mark.usefixtures("alpha2")
def test_a_value_that_is_there_is_left_alone(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    con = sqlite3.connect(path)
    # A mention of the French source kept from when it was a Belgian one: neither its country nor its (empty) city is today's to change.
    con.execute("UPDATE keyword_mentions SET country = 'be', city = NULL WHERE source_id = 1 AND id % 2 = 0")
    con.execute("UPDATE keyword_mentions SET country = NULL, city = NULL WHERE source_id = 1 AND id % 2 = 1")
    con.commit()
    con.close()
    _fill(path)
    assert set(_rows(path, "source_id = 1, id % 2, country, city")) >= {(1, 0, "be", None), (1, 1, "fr", "Lyon")}


def test_a_row_without_its_own_source_id_is_filled_through_its_article(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    want = _rows(path, "country, city")
    con = sqlite3.connect(path)
    con.execute("UPDATE keyword_mentions SET country = NULL, city = NULL, source_id = NULL")
    con.commit()
    con.close()
    assert _needed(path)
    _fill(path)
    assert _rows(path, "country, city") == want


@pytest.mark.usefixtures("alpha2")
def test_a_source_country_with_no_meaning_is_not_copied(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    con = sqlite3.connect(path)
    con.execute("UPDATE sources SET country = 'nowhere' WHERE id = 1")
    con.commit()
    con.close()
    _fill(path)
    assert {r[0] for r in _rows(path, "country")} == {"de", None}


def test_a_stopped_walk_goes_on_from_where_it_was_and_counts_nothing_twice(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    rows = _rows(path)
    _erase(path)
    monkeypatch.setattr(mp, "FIRST_WINDOW", 7)
    monkeypatch.setattr(mp, "MIN_WINDOW", 7)
    monkeypatch.setattr(mp, "MAX_WINDOW", 7)
    first = _fill(path, _Ctx(stop_after=3))
    assert first["ended"] == "stopping" and first["cursor"] == 21 and not first["finished_at"]
    assert sum(1 for r in _rows(path, "id, country") if r[1]) == first["countries"]
    second = _fill(path)
    assert second["ended"] == "filled" and _rows(path) == rows
    assert second["countries"] == sum(1 for r in _rows(path, "country") if r[0])
    assert second["countries"] + second["no_country"] == len(rows)


def test_a_walk_stops_at_the_next_window_when_an_import_takes_the_machine(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    before = _rows(path)
    monkeypatch.setattr(mp, "_taken", lambda: "exclusive_hold")
    out = _fill(path)
    assert out["ended"] == "exclusive_hold" and _rows(path) == before


def test_a_crash_inside_a_window_leaves_neither_its_rows_nor_its_position(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    rows = _rows(path)
    _erase(path)
    erased = _rows(path)
    real = mp._write_state
    monkeypatch.setattr(mp, "_write_state", lambda *_a: (_ for _ in ()).throw(RuntimeError("power cut")))
    with pytest.raises(RuntimeError):
        _fill(path)
    assert _rows(path) == erased
    monkeypatch.setattr(mp, "_write_state", real)
    _fill(path)
    assert _rows(path) == rows


def _needed(path) -> bool:
    engine, s = dc._session(path)
    try:
        return mp.status(s.connection())["needed"]
    finally:
        s.close()
        engine.dispose()


def test_the_repair_is_offered_only_while_there_is_something_to_fill(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    assert not _needed(path), "mentions of a source without a country are not a reason to offer it"
    _erase(path, "id > 40")
    assert _needed(path)
    monkeypatch.setattr(mp, "FIRST_WINDOW", 7)
    _fill(path, _Ctx(stop_after=1))
    assert _needed(path), "stopped half way: still offered"
    _fill(path)
    assert not _needed(path)


def test_the_check_finds_an_import_behind_many_mentions_that_rightly_have_no_country(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path, per_source=2)
    monkeypatch.setattr(mp, "_CHECK_FIRST", 50)
    con = sqlite3.connect(path)
    first = con.execute("SELECT max(id) FROM keyword_mentions").fetchone()[0]
    kid = con.execute("SELECT min(id) FROM keywords").fetchone()[0]
    con.execute("PRAGMA foreign_keys = OFF")
    # 30,000 mentions of the source without a country, then an "import" of 3,000 of the French source, then 30,000 more.
    for start, n, source in ((first, 30_000, 3), (first + 30_000, 3_000, 1), (first + 33_000, 30_000, 3)):
        con.executemany(
            "INSERT INTO keyword_mentions (id, keyword_id, article_id, count, source_id) VALUES (?, ?, ?, 1, ?)",
            [(start + i, kid, 10_000 + start + i, source) for i in range(1, n + 1)],
        )
    con.commit()
    con.close()
    assert _needed(path)


def test_the_check_finds_a_small_import_in_a_large_library_by_its_own_record(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path, per_source=2)
    monkeypatch.setattr(mp, "_CHECK_FIRST", 50)
    con = sqlite3.connect(path)
    kid = con.execute("SELECT min(id) FROM keywords").fetchone()[0]
    con.execute("PRAGMA foreign_keys = OFF")
    # 700 mentions of 7 French articles between two runs of 64 spread over 40 million ids; the first mentions have no country rightly.
    for start, n, source in ((1_000, 100, 3), (1_000_000, 700, 1), (40_000_000, 100, 3)):
        con.executemany(
            "INSERT INTO keyword_mentions (id, keyword_id, article_id, count, source_id, country) VALUES (?, ?, ?, 1, ?, NULL)",
            [(start + i, kid + i % 5, 900_000 + start // 1_000 + i // 5, source) for i in range(n)],
        )
    con.commit()
    assert not _needed(path), "the fixture must hide the import from the spread"
    con.execute("INSERT INTO merge_batches (id, artifact_kind, origin_fingerprint, status) VALUES (1, 'x', 'unsigned', 'merged')")
    con.executemany("INSERT INTO merged_rows (batch_id, table_name, row_id) VALUES (1, 'articles', ?)", [(901_000 + i,) for i in range(140)])
    con.commit()
    con.close()
    assert _needed(path)


def test_the_check_answers_while_the_bulk_build_has_taken_the_indexes_away(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    con = sqlite3.connect(path)
    con.execute("DROP INDEX ix_mention_country")
    con.execute("DROP INDEX ix_mention_article")
    con.commit()
    con.close()
    assert not _needed(path)
    _erase(path)
    assert _needed(path)


def test_a_source_given_its_country_after_a_finished_fill_is_offered_again(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    assert _fill(path)["ended"] == "filled" and not _needed(path)
    con = sqlite3.connect(path)
    con.execute("UPDATE sources SET country = 'nowhere' WHERE id = 3")
    con.commit()
    assert not _needed(path), "a country the app does not know fills nothing, so it is not offered"
    con.execute("UPDATE sources SET country = (SELECT country FROM sources WHERE id = 1) WHERE id = 3")
    con.commit()
    con.close()
    assert _needed(path)
    assert _fill(path)["countries"] > 0 and not _needed(path)


@pytest.mark.parametrize("value", ["x'0102ff'", "CAST(x'4cff41' AS TEXT)"])  # a BLOB, and text that is not UTF-8
def test_a_country_or_city_that_is_no_text_is_no_value(tmp_path, value):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    con = sqlite3.connect(path)
    con.execute(f"UPDATE sources SET country = {value} WHERE id = 1")
    con.execute(f"UPDATE source_metadata SET city = {value}")
    con.commit()
    con.close()
    assert _needed(path) and _fill(path)["ended"] == "filled"
    assert {r[0] for r in _rows(path, "country") if r[0]} and not [r for r in _rows(path, "city") if r[0]]
    from src.analytics.store import city_text, mention_country

    assert mention_country(b"fr", None) is None and city_text(b"x") is None and city_text("L" * 500) is None  # type: ignore[arg-type]


def test_a_window_grown_on_rows_it_only_read_is_cut_where_the_missing_ones_begin(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    want = _rows(path)
    _erase(path, "id > 100 AND source_id IS NOT 3")
    monkeypatch.setattr(mp, "FIRST_WINDOW", 10)
    monkeypatch.setattr(mp, "MIN_WINDOW", 10)
    monkeypatch.setattr(mp, "HOLD_TARGET_S", 1e9)  # every window doubles
    ctx, seen = _Ctx(), []
    real = mp._window

    def window(conn, st, hi, most):
        out = real(conn, st, hi, most)
        seen.append((st["cursor"], hi, most, out[0]["cursor"], out[1]))
        return out

    monkeypatch.setattr(mp, "_window", window)
    assert _fill(path, ctx)["ended"] == "filled" and _rows(path) == want
    assert any(got < asked for _c, asked, _m, got, _n in seen), "the fixture must meet the border with a large window"
    assert all(n <= max(most, 10) or got - cur <= 10 for cur, _hi, most, got, n in seen if n)


@pytest.mark.parametrize("how", ["restore", "newsletter", "newsletter between its chunks", "re-index"])
def test_an_import_of_any_kind_keeps_the_walk_away(monkeypatch, how):
    from src.analytics import reindex_job
    from src.backup import restore_claim
    from src.database import corpus_lease
    from src.ingest import import_job
    from src.jobs import insights_backlog as ib

    monkeypatch.setattr(ib, "machine_taken_reason", lambda: None)
    assert _REAL_TAKEN() is None
    if how == "restore":
        monkeypatch.setattr(restore_claim, "held", lambda: True)
        assert _REAL_TAKEN() == "import_running"
    elif how == "newsletter between its chunks":
        monkeypatch.setattr(import_job.get_import_manager(), "status", lambda: {"state": "running"})
        assert _REAL_TAKEN() == "import_running"
    elif how == "newsletter":
        monkeypatch.setattr(corpus_lease, "active_leases", lambda: ["newsletter-import"])
        assert _REAL_TAKEN() == "reindex_running"
        monkeypatch.setattr(corpus_lease, "active_leases", lambda: ["screening"])
        assert _REAL_TAKEN() is None, "a lease of ordinary work does not stop it"
    else:
        monkeypatch.setattr(reindex_job.get_reindex_manager(), "status", lambda: {"state": "running"})
        assert _REAL_TAKEN() == "reindex_running"
    monkeypatch.setattr(ib, "machine_taken_reason", lambda: "storage_guard")
    assert _REAL_TAKEN() == "storage_guard"


def test_a_map_build_that_read_the_old_countries_does_not_settle_the_change(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from src.analytics import columnar, map_serve, rollup_serve, serve_gate
    from src.api import boot_sequence, insights
    from src.database import session as db_session

    con = SimpleNamespace(execute=lambda _q: SimpleNamespace(fetchone=lambda: (1,)), close=lambda: None)
    monkeypatch.setattr(serve_gate, "exclusive_verdict", lambda: None)
    monkeypatch.setattr(boot_sequence, "heavy_step_verdict", lambda: None)
    monkeypatch.setattr(serve_gate, "change_token", lambda *_a, **_k: "now")
    monkeypatch.setattr(rollup_serve, "_on_frozen_drive", lambda _s: False)
    monkeypatch.setattr(rollup_serve, "_spill_setting", lambda: None)
    monkeypatch.setattr(columnar, "connect", lambda **_k: con)
    monkeypatch.setattr(columnar, "source_coverage_rows", lambda _c: [{"old": True}])
    monkeypatch.setattr(db_session, "session_scope", lambda: nullcontext(SimpleNamespace(get_bind=lambda: "bind")))
    monkeypatch.setattr(map_serve, "_STATE", {**map_serve._STATE, "con": None, "spill": None, "token": None, "pending": False, "old_places": False})
    asked = []
    monkeypatch.setattr(map_serve, "_trigger_build_async", lambda: asked.append(1))

    def build(during):
        monkeypatch.setattr(columnar, "build_source_coverage", lambda _c, _s: during())
        assert map_serve._BUILD_LOCK.acquire(blocking=False)
        map_serve._build_and_swap()

    build(map_serve.places_changed)  # the fill ends while a build that read the old countries is at work
    assert (map_serve._STATE["token"], map_serve._STATE["pending"], asked) == (None, True, [1])
    monkeypatch.setattr(map_serve, "serve_enabled", lambda: True)
    monkeypatch.setattr(map_serve, "_same_bind", lambda _s, _b: True)
    monkeypatch.setattr(map_serve, "_maybe_refresh", lambda _s: None)
    monkeypatch.setattr(map_serve, "_assemble", lambda _s, rows: rows)
    monkeypatch.setattr(insights, "forget_read_answers", lambda: asked.append("forget"))
    assert map_serve.map_coverage(None) and map_serve.basis()["stale"], "served meanwhile, and says that a newer state exists"
    build(lambda: None)
    assert asked.pop() == "forget", "the answer read from the build before goes when the new one is in"
    build(lambda: None)
    assert "forget" not in asked, "once per fill"
    assert map_serve._STATE["token"] == "now" and not map_serve._STATE["pending"] and asked == [1]
    assert not map_serve.basis()["stale"]
    map_serve.places_changed()
    assert map_serve.basis()["stale"] and asked == [1, 1]


def test_a_library_whose_sources_have_no_city_is_not_read_again_and_again(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    con = sqlite3.connect(path)
    con.execute("DELETE FROM source_metadata")
    con.execute("UPDATE keyword_mentions SET city = NULL")
    con.commit()
    con.close()
    n = len(_rows(path, "id"))
    for name, v in (("FIRST_WINDOW", 5), ("MIN_WINDOW", 5), ("HOLD_TARGET_S", 1e9)):
        monkeypatch.setattr(mp, name, v)
    real, asked = mp._window, []
    monkeypatch.setattr(mp, "_window", lambda conn, st, hi, most: (asked.append(hi - st["cursor"]), real(conn, st, hi, most))[1])
    assert _fill(path)["ended"] == "filled"
    assert sum(asked) == n and len(asked) < 12, "windows double, and each row is read by one of them"


def test_the_walk_keeps_its_place_when_an_import_begins_in_the_middle(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    want = _rows(path)
    _erase(path)
    for name in ("FIRST_WINDOW", "MIN_WINDOW", "MAX_WINDOW"):
        monkeypatch.setattr(mp, name, 7)
    answers = iter([None, None])
    monkeypatch.setattr(mp, "_taken", lambda: next(answers, "import_running"))
    out = _fill(path)
    assert out["ended"] == "import_running" and out["cursor"] == 14 and not out["finished_at"]
    monkeypatch.setattr(mp, "_taken", lambda: None)
    assert _fill(path)["ended"] == "filled" and _rows(path) == want


def test_the_figures_read_before_a_fill_are_not_served_after_it(tmp_path, monkeypatch):
    """Through the screens' own routes, whose answers are kept for two minutes."""
    monkeypatch.undo()
    from src.analytics import map_serve
    from src.api import insights
    from src.utils.cache import SimpleCache

    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    monkeypatch.setattr(mp, "_taken", lambda: None)
    monkeypatch.setattr(insights, "_CACHE_TTL_S", 120)
    monkeypatch.setattr(insights, "_read_cache", SimpleCache(max_size=16, default_ttl=120))
    monkeypatch.setattr(map_serve, "serve_enabled", lambda: False)
    engine, s = dc._session(path)

    def panel() -> int:
        out = insights.insights_map_coverage(db=s)
        s.rollback()
        return sum(c["keywords"] for c in out["by_country"])

    try:
        assert panel() == 0 and panel() == 0
        assert mp.fill_missing_places(engine)["ended"] == "filled"
        assert panel() > 0
        # A read that began before the fill ended keeps nothing.
        out = insights._cached("k", lambda: (insights.forget_read_answers(), {"v": 1})[1])
        assert out["v"] == 1 and insights._read_cache.get("k") is None
    finally:
        s.close()
        engine.dispose()


def test_while_another_request_looks_the_answer_is_not_known_yet_and_not_no(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    engine, s = dc._session(path)
    try:
        with mp._checking:
            st = mp.status(s.connection())
        assert st["checking"] and not st["needed"]
        st = mp.status(s.connection())
        assert st["needed"] and not st["checking"]
        mp._checked["at"] -= 10_000
        with mp._checking:
            st = mp.status(s.connection())
        assert st["needed"] and not st["checking"], "an earlier answer stands meanwhile"
    finally:
        s.close()
        engine.dispose()


def test_a_local_country_that_is_not_utf8_does_not_stop_an_import(tmp_path, monkeypatch):
    _library(tmp_path / "backup.db")
    _library(tmp_path / "local.db", per_source=0)
    con = sqlite3.connect(tmp_path / "local.db")
    con.execute("UPDATE sources SET country = CAST(x'4cff41' AS TEXT) WHERE id = 1")
    con.execute("UPDATE source_metadata SET city = CAST(x'4cff41' AS TEXT)")
    con.commit()
    con.close()
    r = dc._restore(tmp_path / "backup.db", tmp_path / "local.db", tmp_path / "in.db", carry=True, monkeypatch=monkeypatch)
    assert not r["reindexed"] and {c for (c,) in _rows(tmp_path / "in.db", "country")} == {None, "de"}


def test_each_window_runs_under_a_lease_and_the_write_gate_and_the_question_is_asked_under_the_lease(tmp_path, monkeypatch):
    from src.database.corpus_lease import active_leases
    from src.database.writer import write_gate

    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    held = []
    monkeypatch.setattr(mp, "_taken", lambda: held.append(("asked", "mention-places" in active_leases())))
    real = mp._window
    monkeypatch.setattr(mp, "_window", lambda *a: (held.append(("window", "mention-places" in active_leases() and write_gate.held_by_current_thread())), real(*a))[1])
    assert _fill(path)["ended"] == "filled"
    assert held == [("asked", True), ("window", True)] and "mention-places" not in active_leases()


def test_a_library_replaced_between_two_windows_ends_the_walk_without_an_error(tmp_path, monkeypatch):
    from src.database.library_generation import StaleLibraryError

    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    for name in ("FIRST_WINDOW", "MIN_WINDOW", "MAX_WINDOW"):
        monkeypatch.setattr(mp, name, 7)
    real, n = mp._window, []

    def window(*a):
        n.append(1)
        if len(n) == 3:
            raise StaleLibraryError("replaced")
        return real(*a)

    monkeypatch.setattr(mp, "_window", window)
    out = _fill(path)
    assert out["ended"] == "library_replaced" and out["cursor"] == 14 and not out["finished_at"]


def test_a_gap_in_the_numbers_is_crossed_in_one_step(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    want = _rows(path, "country, city")
    _erase(path)
    con = sqlite3.connect(path)
    con.execute("UPDATE keyword_mentions SET id = id + 1099511627776 WHERE id > 100")
    con.execute("UPDATE keyword_mentions SET id = 4611686018427387904 + 5 WHERE id = (SELECT max(id) FROM keyword_mentions)")
    con.execute("UPDATE keyword_mentions SET id = -5 WHERE id = 1")
    con.commit()
    con.close()
    calls = []
    real = mp._window
    monkeypatch.setattr(mp, "_window", lambda *a: (calls.append(1), real(*a))[1])
    out = _fill(path)
    assert out["ended"] == "filled" and len(calls) < 6 and out["end"] == mp._MAX_ID
    got = _rows(path, "country, city")
    assert got[1:-1] == want[1:-1] and not _needed(path), "numbers no library gives are left, and not offered for ever"


def test_more_imports_than_are_read_are_sampled_from_the_newest_and_across_the_others(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    dc._schema(path)
    con = sqlite3.connect(path)
    con.executemany("INSERT INTO merge_batches (id, artifact_kind, origin_fingerprint, status) VALUES (?, 'x', 'unsigned', 'merged')", [(i,) for i in range(1, 101)])
    con.executemany("INSERT INTO merged_rows (batch_id, table_name, row_id) VALUES (?, 'articles', ?)", [(i, i) for i in range(1, 101)])
    con.commit()
    con.close()
    monkeypatch.setattr(mp, "_CHECK_BATCHES", 20)
    engine, s = dc._session(path)
    try:
        got = sorted(set(mp._import_samples(s.connection())))
    finally:
        s.close()
        engine.dispose()
    assert got[-10:] == list(range(91, 101)) and len(got) == 20 and got[0] < 10 and max(b - a for a, b in zip(got, got[1:], strict=False)) <= 10


def test_a_fill_makes_the_last_answer_of_the_check_old(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    engine, s = dc._session(path)
    try:
        assert mp.status(s.connection())["needed"]
        s.rollback()
        assert mp.fill_missing_places(engine)["ended"] == "filled"
        assert not mp.status(s.connection())["needed"], "not the answer kept from before the fill"
    finally:
        s.close()
        engine.dispose()


@pytest.mark.parametrize("why", ["import_running", "exclusive_hold", "reindex_running", "import_analysis_pending", "import_analysis_unreadable"])
def test_it_never_starts_while_an_import_or_its_analysis_is_unfinished(monkeypatch, why):
    import src.backup.merge as merge
    from src.jobs import insights_backlog as ib

    monkeypatch.setattr(ib, "busy_reason_for", lambda _k: why if why in ("exclusive_hold", "reindex_running") else None)
    monkeypatch.setattr(merge, "reindex_backlog", lambda: {"available": why != "import_analysis_unreadable", "articles_pending": 4 if "analysis" in why else 0})
    if why == "import_running":  # what only the walk's own question sees: a single file's restore, a newsletter import
        monkeypatch.setattr(mp, "_taken", lambda: why)
    monkeypatch.setattr(mp.JOB, "start_for_operator", lambda **_k: pytest.fail("started"))
    assert mp.start() == {"started": False, "reason": why}


def test_the_button_starts_the_operators_own_writer_job(monkeypatch):
    import src.backup.merge as merge
    from src.jobs import insights_backlog as ib

    monkeypatch.setattr(ib, "busy_reason_for", lambda _k: None)
    monkeypatch.setattr(merge, "reindex_backlog", lambda: {"available": True, "articles_pending": 0})
    asked = []
    monkeypatch.setattr(mp.JOB, "start_for_operator", lambda **k: asked.append(k))
    assert mp.start() == {"started": True, "reason": None} and asked == [{}]
    assert mp.JOB.is_writer and mp.JOB.cancellable, "an import waits for a running writer job, and the person can stop it"


def test_filling_drops_the_answers_computed_before_and_not_the_epoch(tmp_path, monkeypatch):
    monkeypatch.undo()
    from src.analytics import corpus_epoch, map_serve
    from src.api import served_cache

    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    monkeypatch.setattr(mp, "_taken", lambda: None)
    calls = []
    monkeypatch.setattr(served_cache, "invalidate", lambda *a: calls.append("cache"))
    monkeypatch.setattr(map_serve, "_trigger_build_async", lambda: calls.append("map"))
    monkeypatch.setitem(map_serve._STATE, "con", object())
    monkeypatch.setitem(map_serve._STATE, "token", ("t",))
    monkeypatch.setitem(map_serve._STATE, "pending", False)
    monkeypatch.setattr(corpus_epoch, "bump_corpus_epoch", lambda *a, **k: calls.append("epoch"))
    _fill(path)
    assert calls == ["map", "cache"] and map_serve._STATE["token"] is None and map_serve._STATE["pending"]
    calls.clear()
    _fill(path)
    assert calls == [], "a run that filled nothing drops nothing"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_the_notice_says_what_the_status_says() -> None:
    proc = subprocess.run(
        ["node", str(_ROOT / "tests" / "mention_places_node_test.js")], capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "passed" in proc.stdout


def test_the_check_never_scans_a_library_with_nothing_missing(tmp_path):
    path = tmp_path / "lib.db"
    _library(path)
    con = sqlite3.connect(path)
    # What the optimiser knows of a library from very few countries: it then prefers a scan of every mention to the index.
    con.execute("ANALYZE")
    con.execute("DELETE FROM sqlite_stat1 WHERE idx = 'ix_mention_country'")
    con.execute("INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES ('keyword_mentions', 'ix_mention_country', '1000000 1000000')")
    con.commit()
    con.close()
    con = sqlite3.connect(path)
    plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + mp.FIRST_MISSING_SQL, (10,)))
    con.close()
    assert "ix_mention_country" in plan and "SEARCH keyword_mentions" in plan, plan


@pytest.mark.parametrize("value", ["[]", "{}", "no json", '{"cursor": -1, "end": 5, "countries": 0, "cities": 0, "no_country": 0, "finished_at": null}',
                                   '{"cursor": "x", "end": 5, "countries": 0, "cities": 0, "no_country": 0, "finished_at": null}',
                                   '{"cursor": 5, "end": 5, "countries": 0, "cities": 0, "no_country": 0, "finished_at": true}',
                                   '{"cursor": 9, "end": 5, "countries": 0, "cities": 0, "no_country": 0, "finished_at": null}'])
def test_a_record_that_is_not_one_starts_from_the_beginning(tmp_path, value):
    path = tmp_path / "lib.db"
    _library(path)
    want = _figures(path)
    _erase(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO derived_meta (key, value, updated_at) VALUES (?, ?, '2026-12-24 00:00:00')", (mp.STATE_KEY, value))
    con.commit()
    con.close()
    assert _fill(path)["ended"] == "filled" and _figures(path) == want


def test_the_offer_is_only_made_when_the_fill_could_start(tmp_path, monkeypatch):
    path = tmp_path / "lib.db"
    _library(path)
    _erase(path)
    engine, s = dc._session(path)
    try:
        monkeypatch.setattr(mp, "busy_reason", lambda: "import_analysis_pending")
        st = mp.status(s.connection(), offer=True)
        assert st["needed"] and st["offer"] is False
        monkeypatch.setattr(mp, "busy_reason", lambda: None)
        assert mp.status(s.connection(), offer=True)["offer"] is True
        assert "offer" not in mp.status(s.connection()), "the page that always shows the notice does not ask"
    finally:
        s.close()
        engine.dispose()


def test_the_notice_has_its_three_places_and_is_offered_when_an_import_ends() -> None:
    page = (_ROOT / "src/static/index.html").read_text(encoding="utf-8")
    insights = page[page.index('id="tab-insights"'):]
    assert insights.index('id="ins-places"') < insights.index('id="ins-subtabs"'), "above the subtabs, whichever is open"
    home = page[page.index('id="tab-home"'):]
    assert home.index('id="home-places"') < home.index('id="home-alerts-panel"')
    assert page.index('id="ux-imp-statements"') < page.index('id="ux-imp-places"')
    for name in ("app-core.js", "taskmanager.js"):
        assert 'j.kind === "mention-places"' in (_ROOT / "src/static" / name).read_text(encoding="utf-8"), name
    assert 'loadMentionPlaces("home")' in (_ROOT / "src/static/app-home.js").read_text(encoding="utf-8")
