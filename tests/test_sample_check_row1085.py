"""Row 1085 (R1041, R1054-R1056): a backup whose stamps name ANOTHER engine carries its analysis when a sample of each group,
re-analysed here, matches row for row; every article carried that way is marked, by its stamp and in ``article_sample_checks``.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

"Another engine" is forged the way a real one differs: the backup's own engine record with ONE component changed (the Python
version, which a sample may judge; the indexer version, which it may not), re-hashed into a new id, so the record recomputes to its
id exactly as an app-made one does, and every stamp re-pointed to it. The rows themselves are this engine's, so they match.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.analytics.engine_identity import (
    _canonical_blob,
    baseline_engine_id,
    engine_record,
    www_engine_id,
    www_engine_record,
)
from src.backup import sample_check as sc
from src.backup.merge import MergeError, merge_corpus, sample_mark_value
from tests.test_derived_carry import _BATCH_META, _backup, _schema


@pytest.fixture(autouse=True)
def _alpha2():
    from src.database.country_form import writing_in

    with writing_in("alpha2"):
        yield


def _forge(path: Path, *, kw: dict | None = None, www: dict | None = None, mark: bool = False) -> dict[str, str]:
    """Re-point the backup's stamps to an engine whose record differs from this machine's in the given components."""
    out: dict[str, str] = {}
    con = sqlite3.connect(path)
    try:
        for half, change, (_own_id, blob), table, prefix in (
            ("kw", kw, engine_record(extractor_name="baseline"), "article_index_stamps", "e1-"),
            ("www", www, www_engine_record(), "article_www_stamps", "w1-"),
        ):
            if change is None:
                continue
            comp = json.loads(blob)
            comp.update(change)
            text = _canonical_blob(comp)
            new = prefix + hashlib.sha256(text.encode()).hexdigest()[:32]
            con.execute("INSERT OR REPLACE INTO index_engines (engine, stage, components) VALUES (?, ?, ?)", (new, half, text))
            con.execute(f"UPDATE {table} SET engine = ?", (new,))  # noqa: S608 - test literals
            out[half] = new
        if mark:
            for table in ("article_index_stamps", "article_www_stamps"):
                con.execute(f"UPDATE {table} SET carried_from_batch = -7")  # noqa: S608 - test literals
        con.commit()
    finally:
        con.close()
    return out


def _restore(backup: Path, tmp: Path, *, sample: bool) -> tuple[dict, int, Path]:
    target = tmp / "target.db"
    if not target.exists():
        _schema(target)
    working = tmp / f"working-{secrets.token_hex(4)}.db"
    shutil.copyfile(target, working)
    counts, batch_id = merge_corpus(backup, working, dict(_BATCH_META), sample_checked_carry=sample)
    return counts, batch_id, working


def _q(path: Path, sql: str, params: tuple = ()) -> list:
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


@pytest.fixture
def backup(tmp_path):
    path = tmp_path / "backup.db"
    _backup(path)
    return path


# ------------------------------------------------------------------------------------------------------------------------------ #
#  The rules, on their own
# ------------------------------------------------------------------------------------------------------------------------------ #


def test_judge_names_the_refusing_component():
    assert sc.judge("kw", ["python"]) is None
    assert sc.judge("kw", ["distributions:jieba", "unicode"]) is None
    assert sc.judge("kw", ["indexer", "python"]) == "indexer"
    assert sc.judge("kw", ["distributions:simplemma"]) == "distributions:simplemma"
    assert sc.judge("kw", ["distributions:py3langid"]) == "distributions:py3langid"
    assert sc.judge("kw", ["distributions:unrecognised"]) == "unnamed"
    assert sc.judge("kw", ["unrecognised"]) == "unnamed"
    assert sc.judge("kw", []) == "no_difference_named"
    assert sc.judge("www", ["python"]) is None
    assert sc.judge("www", ["data"]) == "data"


def test_every_component_of_both_records_is_triaged():
    """A component this machine's record holds is in exactly one list, so a new one cannot be sampled by default (R1056 (b))."""
    for half, blob in (("kw", engine_record(extractor_name="baseline")[1]), ("www", www_engine_record()[1])):
        comp = json.loads(blob)
        names = set()
        for key, value in comp.items():
            names |= {f"{key}:{sub}" for sub in value} if isinstance(value, dict) else {key}
        both = set(sc.OUTPUT_CHANGING[half]) & set(sc.SAMPLED[half])
        assert not both
        assert names <= set(sc.OUTPUT_CHANGING[half]) | set(sc.SAMPLED[half]), names - set(sc.OUTPUT_CHANGING[half]) - set(sc.SAMPLED[half])


def test_the_exclusions_name_real_columns_and_everything_else_is_compared():
    from src.database.models import Base

    for table, excluded in sc.EXCLUDED.items():
        cols = {c.name for c in Base.metadata.tables[table].columns}
        assert set(excluded) <= cols, set(excluded) - cols
        assert set(sc.compared_columns(table)) == cols - set(excluded)
    article_cols = {c.name for c in Base.metadata.tables["articles"].columns}
    assert set(sc.ARTICLE_COLUMNS) <= article_cols


def test_the_tables_a_pass_writes_are_all_compared_or_named(tmp_path):
    """Run index_article on the scratch database and list every table that gained a row and every article column that moved: each
    is compared, or named in NOT_COMPARED / ARTICLE_COLUMNS with its reason (R1056 (a))."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from src.analytics.store import index_article
    from src.database.models import Article, Base, Source

    scratch = sc.Scratch()
    try:
        with Session(scratch.engine, future=True) as s:
            src = Source(name="Daily", domain="daily.example", country="fr")
            s.add(src)
            s.flush()
            art = Article(url="https://daily.example/1", canonical_url="https://daily.example/1", source_id=src.id, title="Budget",
                          content="President Emmanuel Macron met NATO in Paris on 3 April 2024 about the budget. Budget budget.",
                          hash="hx", language="en", country="fr")
            s.add(art)
            s.flush()
            before = {t: s.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() for t in Base.metadata.tables}  # noqa: S608
            cols = [c.name for c in Base.metadata.tables["articles"].columns]
            row0 = s.execute(text(f"SELECT {', '.join(cols)} FROM articles WHERE id = :i"), {"i": art.id}).one()  # noqa: S608
            index_article(s, art, extractor=scratch.extractor, country=art.country, commit=False)
            s.flush()
            after = {t: s.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() for t in Base.metadata.tables}  # noqa: S608
            row1 = s.execute(text(f"SELECT {', '.join(cols)} FROM articles WHERE id = :i"), {"i": art.id}).one()  # noqa: S608
            s.rollback()
    finally:
        scratch.close()
    grew = {t for t in after if after[t] != before[t]}
    named = set(sc.TABLES["kw"]) | set(sc.TABLES["www"]) | set(sc.NOT_COMPARED)
    assert grew - named == set(), grew - named
    assert {"keyword_mentions", "article_mentioned_places", "article_entities"} <= grew  # the pass did write
    moved = {c for c, a, b in zip(cols, row0, row1, strict=True) if a != b}
    assert moved <= set(sc.ARTICLE_COLUMNS), moved - set(sc.ARTICLE_COLUMNS)


def test_draw_groups_samples_at_most_the_cap_per_group_and_counts_all():
    rows = [("e1-x", i, "en", None) for i in range(1000)] + [("e1-x", 5000 + i, None, "FR-fr") for i in range(10)]
    groups, over = sc.draw_groups(iter(rows))
    assert over == 0
    assert groups[("e1-x", "en")]["articles"] == 1000
    assert len(groups[("e1-x", "en")]["ids"]) == sc.SAMPLE_PER_GROUP
    assert len(set(groups[("e1-x", "en")]["ids"])) == sc.SAMPLE_PER_GROUP
    assert sorted(groups[("e1-x", "fr")]["ids"]) == [5000 + i for i in range(10)]


def test_language_key_never_copies_backup_text():
    assert sc.language_key("en-US", None) == "en"
    assert sc.language_key(None, " de ") == "de"
    assert sc.language_key(None, None) == "unknown"
    assert sc.language_key("<script>", None) == "other"


@pytest.mark.parametrize("bad", [0, -1, True, "3", None])
def test_a_marked_stamp_needs_a_positive_batch_id(bad):
    with pytest.raises(ValueError):
        sample_mark_value(bad)
    assert sample_mark_value(4) == -4


# ------------------------------------------------------------------------------------------------------------------------------ #
#  Through the merge
# ------------------------------------------------------------------------------------------------------------------------------ #


def test_option_off_carries_nothing_from_another_engine_and_reports_as_before(backup, tmp_path):
    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    counts, _b, working = _restore(backup, tmp_path, sample=False)
    plan = counts["_derived_carry"]
    assert "sample_check" not in plan
    assert plan["planned"] == 0 and plan["www_planned"] == 0
    assert _q(working, "SELECT COUNT(*) FROM article_sample_checks") == [(0,)]


def test_another_python_is_sampled_carried_and_marked(backup, tmp_path):
    forged = _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    counts, batch_id, working = _restore(backup, tmp_path, sample=True)
    plan = counts["_derived_carry"]
    report = plan["sample_check"]
    assert report["enabled"] and report["groups"], report
    assert all(g["passed"] for g in report["groups"]), report["groups"]
    carried = plan["carried"]
    assert carried["keyword_articles"] > 0 and carried["www_articles"] > 0
    # The stamp says it on its own: this engine's id (so no backlog re-index), minus the batch id (never "analysed here").
    kw = _q(working, "SELECT engine, carried_from_batch FROM article_index_stamps")
    assert kw and {e for e, _c in kw} == {baseline_engine_id()} and {c for _e, c in kw} == {-batch_id}
    www = _q(working, "SELECT engine, carried_from_batch FROM article_www_stamps")
    assert www and {e for e, _c in www} == {www_engine_id()} and {c for _e, c in www} == {-batch_id}
    marks = _q(working, "SELECT half, batch_id, engine_seen, language, sampled, group_articles FROM article_sample_checks")
    assert {(h, e) for h, _b, e, *_r in marks} == {("kw", forged["kw"]), ("www", forged["www"])}
    assert len([m for m in marks if m[0] == "kw"]) == carried["keyword_articles"]
    assert len([m for m in marks if m[0] == "www"]) == carried["www_articles"]
    assert all(m[1] == batch_id and 0 < m[4] <= m[5] for m in marks)
    assert carried["sample_marked"] == _q(working, "SELECT COUNT(DISTINCT article_id) FROM article_sample_checks")[0][0]


def test_the_sampled_rows_are_the_rows_an_ordinary_carry_writes(backup, tmp_path):
    """The forged engine's articles, carried by the sample, end with the same mentions, places and entities as the same backup
    carried the ordinary way (its stamps naming this engine)."""
    plain = tmp_path / "plain"
    plain.mkdir()
    _c0, _b0, ordinary = _restore(backup, plain, sample=False)
    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c1, _b1, sampled = _restore(backup, tmp_path, sample=True)
    for sql in (
        "SELECT a.hash, k.normalized_term, m.count, m.first_offset, m.observed_on, m.country, m.language FROM keyword_mentions m"
        " JOIN articles a ON a.id = m.article_id JOIN keywords k ON k.id = m.keyword_id",
        "SELECT a.hash, p.name, p.country, p.kind, p.mentions, p.snippet FROM article_mentioned_places p JOIN articles a ON a.id = p.article_id",
        "SELECT a.hash, e.name, e.entity_class, e.mentions FROM article_entities e JOIN articles a ON a.id = e.article_id",
    ):
        assert sorted(_q(sampled, sql)) == sorted(_q(ordinary, sql))


def test_one_altered_article_refuses_its_language_only(backup, tmp_path):
    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    con = sqlite3.connect(backup)
    aid = con.execute("SELECT id FROM articles WHERE language = 'fr'").fetchone()[0]
    con.execute("UPDATE keyword_mentions SET count = count + 1 WHERE id = (SELECT MIN(id) FROM keyword_mentions WHERE article_id = ?)",
                (aid,))
    con.commit()
    con.close()
    counts, _b, working = _restore(backup, tmp_path, sample=True)
    groups = {(g["half"], g["language"]): g for g in counts["_derived_carry"]["sample_check"]["groups"]}
    assert not groups[("kw", "fr")]["passed"] and groups[("kw", "fr")]["reason"] == "keyword_mentions"
    assert groups[("kw", "en")]["passed"] and groups[("www", "fr")]["passed"]
    langs = {r[0] for r in _q(working, "SELECT language FROM article_sample_checks WHERE half = 'kw'")}
    assert "fr" not in langs and "en" in langs
    assert counts["_derived_carry"]["refused"]["sample_not_passed"] >= 1


def test_an_output_changing_component_is_never_sampled(backup, tmp_path):
    _forge(backup, kw={"indexer": 999}, www={"indexer": 999})
    counts, _b, working = _restore(backup, tmp_path, sample=True)
    report = counts["_derived_carry"]["sample_check"]
    assert not report["groups"]
    assert report["not_sampled"].get("kw:indexer") and report["not_sampled"].get("www:indexer")
    assert _q(working, "SELECT COUNT(*) FROM article_index_stamps") == [(0,)]


def test_a_record_that_does_not_recompute_is_refused(backup, tmp_path):
    forged = _forge(backup, kw={"python": "3.99"})
    con = sqlite3.connect(backup)
    con.execute("UPDATE index_engines SET components = replace(components, '3.99', '3.98') WHERE engine = ?", (forged["kw"],))
    con.commit()
    con.close()
    counts, _b, _w = _restore(backup, tmp_path, sample=True)
    report = counts["_derived_carry"]["sample_check"]
    assert report["not_sampled"].get("kw:record_unreadable")
    assert not [g for g in report["groups"] if g["half"] == "kw"]


def test_an_incoming_sample_mark_is_never_carried_as_analysed(backup, tmp_path):
    """Plan's guard (12-17): stamps naming THIS engine but carried by a sample elsewhere (carried_from_batch < 0)."""
    _forge(backup, mark=True)
    counts, _b, working = _restore(backup, tmp_path, sample=False)
    refused = counts["_derived_carry"]["refused"]
    assert refused.get("sample_marked") and refused.get("www_sample_marked")
    assert _q(working, "SELECT COUNT(*) FROM article_index_stamps") == [(0,)]


def test_with_the_option_an_incoming_mark_is_sampled_again_and_kept(backup, tmp_path):
    _forge(backup, mark=True)
    counts, batch_id, working = _restore(backup, tmp_path, sample=True)
    assert counts["_derived_carry"]["sample_check"]["groups"]
    stamps = _q(working, "SELECT DISTINCT carried_from_batch FROM article_index_stamps")
    assert stamps == [(-batch_id,)]
    assert _q(working, "SELECT DISTINCT engine_seen FROM article_sample_checks WHERE half = 'kw'") == [(baseline_engine_id(),)]


# ------------------------------------------------------------------------------------------------------------------------------ #
#  The background confirm (R1055) and what a bundle says (R1041)
# ------------------------------------------------------------------------------------------------------------------------------ #


def _confirm_worker(working: Path):
    from sqlalchemy.orm import sessionmaker

    from src.analytics.sample_confirm import SampleConfirm
    from tests._app_engine import app_sqlite_engine

    engine = app_sqlite_engine(working, future=True)
    return engine, SampleConfirm(session_factory=sessionmaker(bind=engine, future=True))


def test_confirm_reanalyses_marked_articles_clears_marks_and_counts(backup, tmp_path):
    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    counts, _b, working = _restore(backup, tmp_path, sample=True)
    marked = _q(working, "SELECT COUNT(DISTINCT article_id) FROM article_sample_checks")[0][0]
    assert marked > 0
    # One marked article's carried row is altered, so the confirm has something to replace.
    aid = _q(working, "SELECT MIN(article_id) FROM article_sample_checks WHERE half = 'kw'")[0][0]
    con = sqlite3.connect(working)
    con.execute("UPDATE keyword_mentions SET count = count + 5 WHERE id = (SELECT MIN(id) FROM keyword_mentions WHERE article_id = ?)", (aid,))
    con.commit()
    con.close()
    engine, worker = _confirm_worker(working)
    try:
        while worker._one_chunk() > 0:
            pass
        tally = worker.status()
    finally:
        engine.dispose()
    assert tally["replaced"] >= 1
    assert tally["replaced"] + tally["confirmed_same"] == marked and tally["failed"] == 0
    assert tally["marked"]["articles"] == 0
    assert _q(working, "SELECT COUNT(*) FROM article_sample_checks") == [(0,)]
    # Confirmed: analysed here now, so the stamp no longer says "carried by a sample".
    assert _q(working, "SELECT COUNT(*) FROM article_index_stamps WHERE carried_from_batch < 0") == [(0,)]
    assert _q(working, "SELECT COUNT(*) FROM article_www_stamps WHERE carried_from_batch < 0") == [(0,)]


def test_confirm_touches_only_marked_articles(backup, tmp_path):
    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    keep = _q(working, "SELECT MAX(article_id) FROM article_sample_checks")[0][0]
    con = sqlite3.connect(working)
    con.execute("DELETE FROM article_sample_checks WHERE article_id = ?", (keep,))
    con.commit()
    con.close()
    before = _q(working, "SELECT stamped_at, carried_from_batch FROM article_index_stamps WHERE article_id = ?", (keep,))
    engine, worker = _confirm_worker(working)
    try:
        while worker._one_chunk() > 0:
            pass
    finally:
        engine.dispose()
    assert _q(working, "SELECT stamped_at, carried_from_batch FROM article_index_stamps WHERE article_id = ?", (keep,)) == before


def test_a_bundle_never_signs_a_sampled_article_as_confirmed(backup, tmp_path):
    from sqlalchemy.orm import sessionmaker

    from src.analytics.claim_bundle import SAMPLE_CHECKED_NOTE, sample_checked_ids
    from tests._app_engine import app_sqlite_engine

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    ids = [r[0] for r in _q(working, "SELECT id FROM articles")]
    marked = {r[0] for r in _q(working, "SELECT article_id FROM article_sample_checks")}
    engine = app_sqlite_engine(working, future=True)
    try:
        s = sessionmaker(bind=engine, future=True)()
        assert sample_checked_ids(s, ids) == marked
        s.close()
    finally:
        engine.dispose()
    assert "not confirmed" in SAMPLE_CHECKED_NOTE


# ------------------------------------------------------------------------------------------------------------------------------ #
#  Security reads (12-17): the sample is drawn from what would be carried; repeated keyword ids; the confirm's epoch and stop
# ------------------------------------------------------------------------------------------------------------------------------ #


def test_the_sample_is_drawn_only_from_what_would_be_carried(backup, tmp_path):
    """An article another check refuses (here: its inputs digest) is never part of a group's sample, so a backup cannot dilute the
    sample with articles that will not be carried."""
    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    con = sqlite3.connect(backup)
    con.execute("UPDATE article_index_stamps SET inputs = 'x' WHERE article_id IN (SELECT id FROM articles WHERE language = 'en')")
    con.commit()
    con.close()
    counts, _b, working = _restore(backup, tmp_path, sample=True)
    carry = counts["_derived_carry"]
    groups = {(g["half"], g["language"]) for g in carry["sample_check"]["groups"]}
    assert ("kw", "en") not in groups and ("www", "en") in groups
    assert carry["refused"]["inputs_changed"] >= 1
    planned = _q(working, "SELECT COUNT(*) FROM article_sample_checks WHERE half = 'kw' AND language = 'en'")
    assert planned == [(0,)]


def _repeat_keyword_ids(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE k2 AS SELECT * FROM keywords;"
        "INSERT INTO k2 SELECT * FROM keywords WHERE id = (SELECT MIN(id) FROM keywords);"
        "UPDATE k2 SET normalized_term = normalized_term || 'x' WHERE rowid = (SELECT MAX(rowid) FROM k2);"
        "DROP TABLE keywords; ALTER TABLE k2 RENAME TO keywords;"
        # an index on id, not unique: without one the restore refuses the file before the merge (row 1195), and this test is
        # about the carry's own guard against repeating ids
        "CREATE INDEX keywords_id_not_unique ON keywords(id);"
    )
    con.close()


def _plan_sample(backup: Path, tmp: Path) -> tuple[bool, dict, dict]:
    """Row 1212: run the sample plan on its own, against a target with this machine's schema and the backup attached as ``inc``, as
    merge_corpus does, so the keyword-id guard is reached even where the keyword merge would refuse the file first."""
    from src.analytics.engine_identity import baseline_engine_ids
    from src.backup.merge import _sample_check_plan

    target = tmp / f"plan-{secrets.token_hex(4)}.db"
    _schema(target)
    con = sqlite3.connect(target)
    try:
        con.execute("ATTACH DATABASE ? AS inc", (str(backup),))
        con.execute("CREATE TEMP TABLE merge_options (key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO temp.merge_options VALUES (?, '1')", (sc.OPTION,))
        plan: dict = {}
        enabled, eligible = _sample_check_plan(con, plan, baseline_engine_ids(), www_engine_id())
        return enabled, eligible, plan.get("sample_check", {})
    finally:
        con.close()


def test_repeating_keyword_ids_are_never_sampled(backup, tmp_path):
    """The comparison reads one term per mention, the carry one mention per keyword row: a keywords table whose ids repeat (a staged
    file need not declare its key) keeps the keyword half out of the sample altogether. Row 1212: the keyword merge refuses such
    a file first (row 1654: its ids are not the table's own row ids), so the guard is the second line; it is reached here by running the sample plan on its own."""
    forged = _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    clean = tmp_path / "clean.db"
    shutil.copyfile(backup, clean)
    # Control: with unique keyword ids the same forged engine IS eligible, so what refuses below is the guard and nothing else.
    enabled, eligible, report = _plan_sample(clean, tmp_path)
    assert enabled and forged["kw"] in eligible["kw"] and "kw_reason" not in report, (eligible, report)
    assert "no_kw" not in eligible

    _repeat_keyword_ids(backup)
    enabled, eligible, report = _plan_sample(backup, tmp_path)
    assert enabled and report.get("kw_reason") == "keyword_ids_repeat", report
    assert report["not_sampled"].get("kw:keyword_ids_repeat", 0) > 0
    assert not eligible["kw"] and eligible.get("no_kw") == {"keyword_ids_repeat"}
    assert forged["www"] in eligible["www"]  # the other half is judged as before

    # End to end the first line holds: the keyword merge refuses the file before any carry or sample is written.
    with pytest.raises(MergeError, match="holds a definition of an unknown kind; it was not read"):
        _restore(backup, tmp_path, sample=True)


def test_the_confirm_bumps_the_epoch_at_start_and_end_even_when_stopped(backup, tmp_path, monkeypatch):
    from src.analytics import sample_confirm as mod

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    engine, worker = _confirm_worker(working)
    bumps: list[str] = []
    monkeypatch.setattr(worker, "_bump_epoch", lambda: bumps.append("bump"))
    monkeypatch.setattr(mod, "_import_owns_the_machine", lambda: False)
    real = worker._one_chunk

    def one_then_stop():
        n = real()
        worker._stop.set()
        return n

    monkeypatch.setattr(worker, "_one_chunk", one_then_stop)
    try:
        worker._run()
    finally:
        engine.dispose()
    assert bumps == ["bump", "bump"]
    assert worker.status()["state"] == "stopped"


def test_an_interrupted_chunk_counts_nothing_as_failed(backup, tmp_path, monkeypatch):
    from src.analytics import sample_confirm as mod

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    engine, worker = _confirm_worker(working)
    monkeypatch.setattr(mod, "_import_owns_the_machine", lambda: False)
    monkeypatch.setattr(worker, "_should_stop", lambda: True)  # the re-index stops before its first article
    try:
        worker._one_chunk()
        tally = worker.status()
    finally:
        engine.dispose()
    assert tally["failed"] == 0 and not worker._skip
    assert worker._after < _q(working, "SELECT MIN(article_id) FROM article_sample_checks")[0][0]


def test_a_start_during_a_stop_runs_a_fresh_walk_and_status_never_blocks(backup, tmp_path, monkeypatch):
    from src.analytics import sample_confirm as mod

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    engine, worker = _confirm_worker(working)
    monkeypatch.setattr(worker, "_bump_epoch", lambda: None)
    monkeypatch.setattr(mod, "_import_owns_the_machine", lambda: False)
    walks: list[int] = []
    real_walk = worker._walk

    def walk():
        walks.append(1)
        if len(walks) == 1:
            # The person stops, then starts again while this walk is still ending (through the real calls, with the lock).
            worker.stop(timeout=0)
            assert worker.start() is False  # the thread in flight runs the new walk
        real_walk()

    monkeypatch.setattr(worker, "_walk", walk)
    worker._running = True
    worker._thread = None
    try:
        worker._run()
        tally = worker.status()
    finally:
        engine.dispose()
    assert len(walks) == 2 and not worker._running
    assert tally["state"] == "idle" and tally["marked"]["articles"] == 0


def test_a_mark_an_ordinary_reindex_overtook_is_no_longer_counted(backup, tmp_path):
    """Any ordinary pass over the article rewrites its stamp as analysed here; the mark then says nothing, so no reader counts it."""
    from sqlalchemy.orm import sessionmaker

    from src.analytics.claim_bundle import sample_checked_ids
    from src.analytics.extract import get_extractor
    from src.analytics.sample_confirm import marked_counts
    from src.analytics.store import reindex_articles
    from tests._app_engine import app_sqlite_engine

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    ids = [r[0] for r in _q(working, "SELECT DISTINCT article_id FROM article_sample_checks")]
    engine = app_sqlite_engine(working, future=True)
    s = sessionmaker(bind=engine, future=True)()
    try:
        assert marked_counts(s)["articles"] == len(ids) and sample_checked_ids(s, ids) == set(ids)
        reindex_articles(s, extractor=get_extractor("baseline"), article_ids=ids[:1], commit_batch=1, workers=0)
        assert marked_counts(s)["articles"] == len(ids) - 1
        assert sample_checked_ids(s, ids) == set(ids[1:])
    finally:
        s.close()
        engine.dispose()


# ------------------------------------------------------------------------------------------------------------------------------ #
#  Row 1103 (fix-forward of #2701): a mark stays live while its half has no stamp; a clean exit never clears a newer thread's flag
# ------------------------------------------------------------------------------------------------------------------------------ #


def test_a_mark_whose_half_lost_its_stamp_stays_counted(backup, tmp_path):
    from sqlalchemy.orm import sessionmaker

    from src.analytics.claim_bundle import sample_checked_ids
    from src.analytics.sample_confirm import marked_counts
    from tests._app_engine import app_sqlite_engine

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    ids = [r[0] for r in _q(working, "SELECT DISTINCT article_id FROM article_sample_checks WHERE half = 'kw'")]
    con = sqlite3.connect(working)
    con.execute("DELETE FROM article_index_stamps WHERE article_id = ?", (ids[0],))  # a pass removed the stamp without re-analysing
    con.commit()
    con.close()
    engine = app_sqlite_engine(working, future=True)
    s = sessionmaker(bind=engine, future=True)()
    try:
        assert marked_counts(s)["kw"] == len(ids)
        assert ids[0] in sample_checked_ids(s, ids)
    finally:
        s.close()
        engine.dispose()


def test_a_clean_exit_leaves_a_newer_threads_running_flag_alone(backup, tmp_path, monkeypatch):
    import threading

    from src.analytics import sample_confirm as mod

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    engine, worker = _confirm_worker(working)
    monkeypatch.setattr(mod, "_import_owns_the_machine", lambda: False)
    newer = threading.Thread(target=lambda: None)

    def walk():
        pass

    monkeypatch.setattr(worker, "_walk", walk)
    worker._running = True
    worker._thread = threading.current_thread()
    real_lock = worker._lock

    class _Lock:
        """After the clean exit releases the lock, a start() takes over: a new thread, running again."""

        def __enter__(self):
            return real_lock.__enter__()

        def __exit__(self, *a):
            out = real_lock.__exit__(*a)
            if not worker._running and worker._thread is threading.current_thread():
                worker._running, worker._thread = True, newer
            return out

    worker._lock = _Lock()
    try:
        worker._run()
    finally:
        engine.dispose()
    assert worker._running is True and worker._thread is newer


def test_an_abnormal_exit_leaves_no_running_state_and_no_extra_walk(backup, tmp_path, monkeypatch):
    import threading

    import pytest as _pytest

    from src.analytics import sample_confirm as mod

    _forge(backup, kw={"python": "3.99"}, www={"python": "3.99"})
    _c, _b, working = _restore(backup, tmp_path, sample=True)
    engine, worker = _confirm_worker(working)
    monkeypatch.setattr(mod, "_import_owns_the_machine", lambda: False)

    def walk():
        worker._restart = True  # a start landed mid-walk, then the walk dies with a BaseException
        raise KeyboardInterrupt

    monkeypatch.setattr(worker, "_walk", walk)
    worker._running = True
    worker._state = "running"
    worker._thread = threading.current_thread()
    try:
        with _pytest.raises(KeyboardInterrupt):
            worker._run()
    finally:
        engine.dispose()
    assert worker._running is False
    assert worker._restart is False
    assert worker._state == "error"
