"""R24: a same-engine backup CARRIES its derived rows -- and they are exactly the rows a
re-index would have written.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE ACCEPTANCE CRITERION IS A DIFFERENTIAL, NOT A LIST OF EXPECTATIONS. The same backup is
restored twice into two identical copies of one target: once with the carry, once with it
switched off so the 2026-07-29 option (a) runs -- the merge copies no derived rows and a
re-index produces them. Everything the carry claims to reproduce is then compared,
row for row: every mention (to the KEYWORD ROW, not just the term), every place, entity
and date, each article's top keyword and sentiment, each keyword's entity status and
counters, and the stamps. If they differ, the carry wrote something a re-index would not
have, which is the one thing it exists never to do.

The scenarios are the ways it could go wrong, each made to fire (a scenario that does not
fire proves nothing, so each asserts it did):

  * a FRESH INSTALL, where everything should carry;
  * a POPULATED corpus with a keyword row that shares a carried term under another
    language and a LOWER id -- the merge's own map (term + language) and the indexer's
    lookup (term alone, lowest id) disagree there, and the carry must follow the indexer;
  * a local keyword that is NOT an entity where the incoming one is -- a re-index would
    upgrade it, the carry cannot, so the article must be left to the re-index;
  * a local source with the same domain and a DIFFERENT name -- its self-name forms are
    different inputs, so its articles must be left to the re-index;
  * an article already present locally, which nothing carries INTO.

What deliberately differs between the two, and is excluded from the comparison with the
reason: row ids and ``created_at`` stamps (a clock, not a fact), and
``articles.keyword_indexed_at`` -- the per-machine attempt record, which stays NULL for a
carried article because this machine ran no pass on it.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.analytics.engine_identity import baseline_engine_id, www_engine_id
from src.analytics.extract import get_extractor
from src.analytics.store import index_article, reindex_articles
from src.backup.merge import _BACKLOG_SQL, _STATUS_MERGED, _STATUS_REINDEXED, merge_corpus
from src.database.fts import _FTS_DDL
from src.database.fts_norm import register as _register_fts_functions
from src.database.models import Article, ArticleIndexStamp, ArticleWwwStamp, Base, Keyword, Source
from src.utils.url_utils import generate_content_hash
from tests._app_engine import app_sqlite_engine


def _writer(path: Path) -> sqlite3.Connection:
    """A raw connection that may write ``articles``: the index's sync triggers call the
    search transform (``src/database/fts_norm.py``), which every app connection registers."""
    con = sqlite3.connect(path)
    _register_fts_functions(con)
    return con


_BATCH_META = {
    "artifact_kind": "oo-backup-2",
    "origin_fingerprint": "test",
    "app_version": "0.3.0",
    "alembic_rev": "head",
    "manifest": None,
}

_DAILY = ("The Daily Test", "dailytest.example")
_WIRE = ("Wire", "wire.example")

#: (source, language, title, body, stored compressed?)
_ARTICLES = [
    (_DAILY, "en", "Budget talks",
     "Chancellor Olaf Scholz met President Emmanuel Macron in Berlin on 12 March 2024. "
     "The budget talks in Berlin covered the European budget and energy prices. "
     # Acronyms are the one route by which the BASELINE extractor yields an entity
     # keyword (no gazetteer, no spaCy), and the entity-upgrade guard needs one.
     "NATO and the OECD sent observers. Budget budget energy.", False),
    (_DAILY, "fr", "Budget européen",
     "Le président Emmanuel Macron a rencontré le chancelier Olaf Scholz à Paris le "
     "3 avril 2024 pour discuter du budget européen et des prix de l'énergie.", False),
    (_DAILY, "de", "Haushalt",
     "Bundeskanzler Olaf Scholz traf Präsident Emmanuel Macron am 12. März 2024 in Berlin, "
     "um den europäischen Haushalt zu besprechen.", False),
    (_DAILY, None, "United Nations",
     "The United Nations met in New York and Geneva on 5 May 2024 to discuss climate "
     "finance and energy prices. Climate climate finance.", False),
    (_DAILY, "en", "Compressed",
     "A compressed article about the World Health Organization in Geneva on 1 June 2024, "
     "and vaccine supply chains. Vaccine supply.", True),
    (_DAILY, "en", "Ties", "Alpha beta gamma delta. Alpha beta. Gamma delta.", False),
    (_WIRE, "en", "Wire copy",
     "Energy prices rose in Madrid and Lisbon on 2 February 2024, the wire reported. "
     "Energy energy markets.", False),
]


#: The country form this test's working files keep. A side file made with ``create_all`` carries no marker, which
#: reads as alpha-2, while the ORM binds in the form the PROCESS's store holds -- so the two are made to agree here:
#: every test runs once per form, its files stamped and its writes pinned to it (``writing_in``).
_FORM = ["alpha2"]


@pytest.fixture(autouse=True, params=["alpha2", "alpha3"])
def _country_form(request):
    from src.database.country_form import writing_in

    _FORM[0] = request.param
    with writing_in(request.param):
        yield request.param
    _FORM[0] = "alpha2"


def _schema(path: Path) -> None:
    engine = app_sqlite_engine(path, future=True)
    Base.metadata.create_all(engine)
    engine.dispose()
    if _FORM[0] == "alpha3":
        from src.database.country_form import write_form

        con = sqlite3.connect(path)
        write_form(con, "alpha3", by="test")
        con.commit()
        con.close()
    con = sqlite3.connect(path, isolation_level=None)
    for ddl in _FTS_DDL:
        con.execute(ddl)
    con.close()


def _session(path: Path):
    engine = app_sqlite_engine(path, future=True)
    return engine, sessionmaker(bind=engine, future=True)()


def _backup(path: Path) -> None:
    """The exporting corpus: every article indexed by THIS engine, so each is stamped. An alpha-2 file, as every
    backup written before 0.5 is."""
    _FORM[0] = "alpha2"
    _schema(path)
    engine, s = _session(path)
    try:
        sources = {}
        for name, domain in (_DAILY, _WIRE):
            # A source country that DIFFERS from its articles' own, on purpose: every writer
            # of a mention takes the SOURCE's (tests/test_mention_places.py), and the digest
            # of the inputs reads the ARTICLE's, so mixing the two up shows here.
            src = Source(name=name, domain=domain, country="fr")
            s.add(src)
            s.flush()
            sources[(name, domain)] = src
        ex = get_extractor("baseline")
        for i, (src, lang, title, body, compressed) in enumerate(_ARTICLES):
            a = Article(
                url=f"https://{src[1]}/{i}", canonical_url=f"https://{src[1]}/{i}",
                source_id=sources[src].id, title=title, content=body, hash=generate_content_hash(body),
                language=lang, country="de" if src == _DAILY else "es",
                published_at=datetime(2024, 3, 12, 9, 0, tzinfo=UTC),
                created_at=datetime(2024, 3, 12, 10, 0, tzinfo=UTC),
            )
            if compressed:
                # The stored-compressed shape: the text lives in compressed_content and
                # the NOT NULL content column is empty -- so get_content() and the raw
                # column the When x Where x Who stores read DISAGREE, which is exactly
                # the case the inputs digest hashes both halves for.
                a.compress_content()
                a.content = ""
            s.add(a)
            s.commit()
            # Indexed the way src/ingest/pipeline.py indexes: the source's country, a city. The backup holds no
            # metadata row for the source, so the local store has no city to give the mention, by either path.
            index_article(s, a, extractor=ex, country=sources[src].country, city="Lyon")
    finally:
        s.close()
        engine.dispose()


def _stamped(path: Path) -> int:
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT COUNT(*) FROM article_index_stamps").fetchone()[0]
    finally:
        con.close()


def _populated_target(path: Path, backup: Path) -> dict:
    """A target that already holds things the backup collides with, each chosen to make
    one guard fire. Returns what it planted, for the assertions."""
    _schema(path)
    src_con = sqlite3.connect(backup)
    try:
        # An entity term the backup's articles use, and a plain term they use.
        entity_term = src_con.execute(
            "SELECT k.normalized_term FROM keywords k JOIN keyword_mentions m"
            " ON m.keyword_id = k.id WHERE k.is_entity = 1 ORDER BY k.id LIMIT 1"
        ).fetchone()[0]
        plain_term = src_con.execute(
            "SELECT k.normalized_term FROM keywords k JOIN keyword_mentions m"
            # 'budget', because a CARRIED article (h0001) uses it. The first draft planted
            # 'energy', which only REFUSED articles use -- so every mention of it came from
            # the re-index, and a mutation resolving terms to the HIGHEST id survived.
            " ON m.keyword_id = k.id WHERE k.is_entity = 0 AND k.normalized_term = 'budget'"
            " LIMIT 1"
        ).fetchone()[0]
        dup = src_con.execute(
            "SELECT url, canonical_url, title, content, hash FROM articles"
            " WHERE url LIKE '%/5'"
        ).fetchone()
    finally:
        src_con.close()
    engine, s = _session(path)
    try:
        # FIRST, so these rows hold the LOWEST ids for their terms.
        s.add(Keyword(term=plain_term, normalized_term=plain_term, language="it", frequency=0))
        s.add(Keyword(term=entity_term, normalized_term=entity_term, language="en",
                      frequency=0, is_entity=False))
        s.flush()
        # Same domain as the backup's wire source, different NAME: different self-name
        # forms, so different inputs for every article of that source.
        wire = Source(name="Wire Service International", domain=_WIRE[1])
        daily = Source(name=_DAILY[0], domain=_DAILY[1])
        s.add_all([wire, daily])
        s.flush()
        # The backup's "Ties" article, already here.
        s.add(Article(url=dup[0], canonical_url=dup[1], source_id=daily.id, title=dup[2],
                      content=dup[3], hash=dup[4], language="en",
                      created_at=datetime(2024, 3, 12, 10, 0, tzinfo=UTC)))
        s.commit()
    finally:
        s.close()
        engine.dispose()
    return {"entity_term": entity_term, "plain_term": plain_term}


def _restore(backup: Path, target: Path, working: Path, *, carry: bool, monkeypatch) -> dict:
    """merge_corpus, then the post-swap re-index of every batch article not certified --
    the same selection reindex_imported_articles makes, run against this file."""
    shutil.copyfile(target, working)
    monkeypatch.setenv("OO_CARRY_DERIVED", "1" if carry else "0")
    counts, batch_id = merge_corpus(backup, working, _BATCH_META)
    engine, s = _session(working)
    try:
        ids = [int(r[0]) for r in s.execute(text(
            "SELECT row_id FROM merged_rows WHERE batch_id = :b AND table_name = 'articles'"
        ), {"b": batch_id})]
        # "Certified" is BOTH stamps (R415): the keyword stamp and the places-and-entities stamp, as reindex_imported_articles reads it.
        certified = {int(r[0]) for r in s.execute(text(
            "SELECT k.article_id FROM article_index_stamps k JOIN article_www_stamps w ON w.article_id = k.article_id"
            " WHERE k.engine = :e AND w.engine = :w"
        ), {"e": baseline_engine_id(), "w": www_engine_id()})}
        todo = sorted(set(ids) - certified)
        if todo:
            reindex_articles(s, extractor=get_extractor("baseline"), article_ids=todo,
                             commit_batch=1, workers=0, bump_epoch=False)
        status = s.execute(text("SELECT status FROM merge_batches WHERE id = :b"),
                           {"b": batch_id}).scalar()
    finally:
        s.close()
        engine.dispose()
    return {"counts": counts, "batch_id": batch_id, "reindexed": todo, "status": status,
            "inserted": ids}


def _snapshot(path: Path) -> dict:
    """Everything the carry claims to reproduce, keyed on natural identities."""
    con = sqlite3.connect(path)
    try:
        def rows(sql):
            return sorted(tuple(r) for r in con.execute(sql).fetchall())

        return {
            "mentions": rows(
                "SELECT a.hash, m.keyword_id, k.normalized_term, m.count, m.first_offset,"
                " m.observed_on, m.country, m.city, m.language, s.domain, m.extractor"
                " FROM keyword_mentions m JOIN articles a ON a.id = m.article_id"
                " JOIN keywords k ON k.id = m.keyword_id"
                " LEFT JOIN sources s ON s.id = m.source_id"
            ),
            "places": rows(
                "SELECT a.hash, p.name, p.country, p.kind, p.mentions, p.snippet, p.lat,"
                " p.lon, p.note, p.extractor FROM article_mentioned_places p"
                " JOIN articles a ON a.id = p.article_id"
            ),
            "entities": rows(
                "SELECT a.hash, e.name, e.entity_class, e.mentions, e.snippet, e.note,"
                " e.extractor FROM article_entities e JOIN articles a ON a.id = e.article_id"
            ),
            "dates": rows(
                "SELECT a.hash, d.mentioned_on, d.precision, d.snippet, d.confidence,"
                " d.extractor, d.status FROM article_mentioned_dates d"
                " JOIN articles a ON a.id = d.article_id"
            ),
            "articles": rows(
                "SELECT hash, top_keyword_id, top_keyword_count, top_keyword_tied_n,"
                " sentiment_score, sentiment_label, detected_language FROM articles"
            ),
            "keywords": rows(
                "SELECT id, normalized_term, language, is_entity, entity_type,"
                " mention_count, article_count FROM keywords"
            ),
            "stamps": rows(
                "SELECT a.hash, st.engine, st.inputs FROM article_index_stamps st"
                " JOIN articles a ON a.id = st.article_id"
            ),
            "www_stamps": rows(
                "SELECT a.hash, st.engine, st.inputs FROM article_www_stamps st"
                " JOIN articles a ON a.id = st.article_id"
            ),
        }
    finally:
        con.close()


def _assert_same(carried: dict, reindexed: dict) -> None:
    for key in carried:
        assert carried[key] == reindexed[key], (
            f"the carry wrote different {key} than a re-index would have:\n"
            f"only carried:   {sorted(set(carried[key]) - set(reindexed[key]))[:5]}\n"
            f"only reindexed: {sorted(set(reindexed[key]) - set(carried[key]))[:5]}"
        )


@pytest.fixture(scope="module")
def backup(tmp_path_factory):
    from src.database.country_form import writing_in

    path = tmp_path_factory.mktemp("carry") / "backup.db"
    with writing_in("alpha2"):
        _backup(path)
    assert _stamped(path) == len(_ARTICLES), "the exporter did not stamp every article"
    return path


# --- the differential ------------------------------------------------------- #

def test_a_fresh_install_restore_carries_everything_and_matches_a_re_index(
    backup, tmp_path, monkeypatch
):
    target = tmp_path / "empty.db"
    _schema(target)
    carried = _restore(backup, target, tmp_path / "carry.db", carry=True, monkeypatch=monkeypatch)
    classic = _restore(backup, target, tmp_path / "classic.db", carry=False,
                       monkeypatch=monkeypatch)

    plan = carried["counts"]["_derived_carry"]
    assert plan["carried"]["articles"] == len(_ARTICLES), plan
    assert plan["carried"]["mentions"] > 0 and plan["carried"]["places"] > 0
    assert carried["reindexed"] == [], "a fresh install of a same-engine backup owes nothing"
    assert classic["reindexed"], "the comparison run must actually have re-indexed"
    _assert_same(_snapshot(tmp_path / "carry.db"), _snapshot(tmp_path / "classic.db"))


def test_many_small_windows_write_the_same_rows_as_one(backup, tmp_path, monkeypatch):
    """The field corpus carries across hundreds of windows; the fixture fits in one. So
    shrink both windows until every article is its own round trip, and require the SAME
    rows as a re-index -- a boundary that dropped or repeated an article would differ."""
    import src.backup.merge as merge_mod

    monkeypatch.setattr(merge_mod, "_CARRY_PLAN_CHUNK", 2)
    monkeypatch.setattr(merge_mod, "_CARRY_WRITE_WINDOW", 1)
    target = tmp_path / "empty.db"
    _schema(target)
    carried = _restore(backup, target, tmp_path / "carry.db", carry=True, monkeypatch=monkeypatch)
    _restore(backup, target, tmp_path / "classic.db", carry=False, monkeypatch=monkeypatch)
    assert carried["counts"]["_derived_carry"]["carried"]["articles"] == len(_ARTICLES)
    _assert_same(_snapshot(tmp_path / "carry.db"), _snapshot(tmp_path / "classic.db"))


def test_a_merge_into_a_populated_corpus_matches_a_re_index(backup, tmp_path, monkeypatch):
    target = tmp_path / "populated.db"
    planted = _populated_target(target, backup)
    # One article whose TITLE was edited after it was indexed. Its stored rows describe
    # the old title, so carrying them would differ from a re-index -- which makes the
    # inputs check load-bearing in THIS comparison, not only in a refusal count.
    edited = tmp_path / "edited.db"
    shutil.copyfile(backup, edited)
    con = _writer(edited)
    # Not h0000: that one carries the acronyms the entity scenario needs, and an input
    # refusal would pre-empt it (the first draft edited it, and the entity guard went
    # silent -- the scenario assertions below are what said so).
    con.execute("UPDATE articles SET title = 'Climate finance talks resume' WHERE url LIKE '%/3'")
    con.commit()
    con.close()
    backup = edited
    carried = _restore(backup, target, tmp_path / "carry.db", carry=True, monkeypatch=monkeypatch)
    classic = _restore(backup, target, tmp_path / "classic.db", carry=False,
                       monkeypatch=monkeypatch)

    assert classic["reindexed"], "the comparison run must actually have re-indexed"
    plan = carried["counts"]["_derived_carry"]
    refused = plan["refused"]
    # Every scenario FIRED -- a guard that was never exercised proves nothing.
    assert refused["already_present"] == 1, refused
    assert refused["inputs_changed"] >= 1, refused  # the wire source's renamed articles
    assert refused["entity_upgrade"] >= 1, refused
    assert plan["carried"]["articles"] >= 1, plan
    # The three keyword guards and the source rename take the KEYWORD half of an article and leave its places and entities (R415): every
    # article that was neither present here nor on an unmapped source has them carried, whichever way its keywords went.
    assert plan["carried"]["www_articles"] == _N - refused["already_present"] - refused["source_unmapped"], plan
    assert plan["carried"]["www_articles"] > plan["carried"]["keyword_articles"], plan
    # ...and the carried ones still match a re-index, row for row, including which
    # KEYWORD ROW each mention landed on where two rows share a term.
    snap = _snapshot(tmp_path / "carry.db")
    _assert_same(snap, _snapshot(tmp_path / "classic.db"))
    plain = [r for r in snap["mentions"] if r[2] == planted["plain_term"]]
    con = sqlite3.connect(tmp_path / "carry.db")
    rows_by_id = dict(con.execute(
        "SELECT id, language FROM keywords WHERE normalized_term = ?", (planted["plain_term"],)
    ).fetchall())
    con.close()
    con = sqlite3.connect(target)
    italian = con.execute(
        "SELECT MIN(id) FROM keywords WHERE normalized_term = ?", (planted["plain_term"],)
    ).fetchone()[0]
    con.close()
    # The term exists here in ITALIAN with a LOWER id than the row the merge inserts for
    # the incoming one. The indexer files a mention under the lowest-id row of the term
    # that may take the article's language (R698: a row with no language, or the same
    # one), so the carry must follow it: an English mention never lands on the Italian
    # row, and each lands on the lowest row of its own language.
    assert plain and all(r[8] for r in plain), plain
    for r in plain:
        eligible = [i for i, lang in rows_by_id.items() if not lang or lang == r[8]]
        assert r[1] == min(eligible), (r, rows_by_id)
    assert italian not in {r[1] for r in plain if r[8] != "it"}, (italian, plain)
    con = sqlite3.connect(tmp_path / "carry.db")
    marks = ",".join("?" * len(carried["reindexed"])) or "NULL"
    carried_uses = con.execute(
        "SELECT COUNT(*) FROM keyword_mentions m JOIN keywords k ON k.id = m.keyword_id"
        f" WHERE k.normalized_term = ? AND m.article_id NOT IN ({marks})",
        (planted["plain_term"], *carried["reindexed"]),
    ).fetchone()[0]
    con.close()
    assert carried_uses, "no CARRIED article mentions the shared term, so its resolution is untested"
    # The ingest-vs-re-index convention: no carried mention keeps the exporter's city.
    assert not any(r[7] for r in snap["mentions"]), "a mention kept the ingest city"


# --- what is refused, and why ------------------------------------------------ #

def test_a_backup_without_stamps_carries_nothing(backup, tmp_path, monkeypatch):
    """Every backup made before this change: option (a), unchanged."""
    old = tmp_path / "old.db"
    shutil.copyfile(backup, old)
    con = sqlite3.connect(old)
    con.execute("DELETE FROM article_index_stamps")
    con.execute("DELETE FROM article_www_stamps")  # R415: a backup with no stamps has neither of the two
    con.commit()
    con.close()
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(old, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    plan = out["counts"]["_derived_carry"]
    assert plan.get("carried") is None and plan["stamped"] == 0 and plan["www_stamped"] == 0, plan
    assert sorted(out["reindexed"]) == sorted(out["inserted"])


def test_a_backup_without_an_article_index_is_declined_not_scanned(backup, tmp_path, monkeypatch):
    """The carry reaches each article's incoming rows through an index led by
    article_id. Without one, every window would scan the whole incoming table -- so it
    declines, says why, and the merge runs exactly as option (a)."""
    bare = tmp_path / "bare.db"
    shutil.copyfile(backup, bare)
    con = sqlite3.connect(bare)
    for (name,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'keyword_mentions'"
        " AND sql IS NOT NULL"
    ).fetchall():
        first = con.execute(f'PRAGMA index_info("{name}")').fetchone()[2]
        if first == "article_id":
            con.execute(f'DROP INDEX "{name}"')
    con.commit()
    con.close()
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(bare, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    plan = out["counts"]["_derived_carry"]
    assert "article_id" in plan.get("reason", ""), plan
    assert out["counts"]["keyword_mentions"]["new"] == 0
    assert sorted(out["reindexed"]) == sorted(out["inserted"])


def test_a_foreign_engine_carries_nothing(backup, tmp_path, monkeypatch):
    foreign = tmp_path / "foreign.db"
    shutil.copyfile(backup, foreign)
    con = sqlite3.connect(foreign)
    con.execute("UPDATE article_index_stamps SET engine = 'e1-' || substr(engine, 4, 31) || 'x'")
    con.commit()
    con.close()
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(foreign, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    assert out["counts"]["_derived_carry"]["stamped"] == 0
    assert out["counts"]["keyword_mentions"]["new"] == 0
    # the report names the stamps the backup DID carry, so a refusal can be traced to an engine
    mix = out["counts"]["_derived_carry"]["incoming_engines"]
    assert len(mix) == 1 and mix[0][0].endswith("x") and mix[0][1] == len(_ARTICLES)


def test_the_switch_turns_the_carry_off(backup, tmp_path, monkeypatch):
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(backup, target, tmp_path / "w.db", carry=False, monkeypatch=monkeypatch)
    plan = out["counts"]["_derived_carry"]
    assert "OO_CARRY_DERIVED" in plan["reason"]
    assert out["counts"]["keyword_mentions"]["new"] == 0


def test_an_article_edited_after_it_was_indexed_is_refused(backup, tmp_path, monkeypatch):
    """The stamp says which inputs its rows came from. A title edited afterwards (a wiki
    revision, an adopted field) means a re-index would read different inputs."""
    edited = tmp_path / "edited.db"
    shutil.copyfile(backup, edited)
    con = _writer(edited)
    con.execute("UPDATE articles SET title = title || ' (updated)' WHERE url LIKE '%/0'")
    con.commit()
    con.close()
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(edited, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    plan = out["counts"]["_derived_carry"]
    assert plan["refused"]["inputs_changed"] == 1, plan
    assert plan["carried"]["articles"] == len(_ARTICLES) - 1
    assert len(out["reindexed"]) == 1


def test_a_forged_collision_is_refused_not_fatal(backup, tmp_path, monkeypatch):
    """Two incoming mentions of ONE article naming two keyword rows that share a term.
    A real pass cannot write that (it would collide on the exporter's own unique index),
    so only a hand-edited or damaged backup can -- and without the guard the carried
    INSERT would hit the unique (keyword_id, article_id) index here and abort the WHOLE
    merge. Refused, and re-indexed instead."""
    forged = tmp_path / "forged.db"
    shutil.copyfile(backup, forged)
    con = sqlite3.connect(forged)
    aid = con.execute("SELECT id FROM articles WHERE url LIKE '%/1'").fetchone()[0]
    con.execute(
        "INSERT INTO keywords (term, normalized_term, language, frequency, is_ngram,"
        " ngram_size, is_entity, mention_count, article_count)"
        " VALUES ('budget', 'budget', 'fr', 0, 0, 1, 0, 0, 0)"
    )
    kid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute(
        "INSERT INTO keyword_mentions (keyword_id, article_id, count, first_offset)"
        " VALUES (?, ?, 1, 0)", (kid, aid),
    )
    con.commit()
    con.close()
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(forged, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    plan = out["counts"]["_derived_carry"]
    assert plan["refused"]["keyword_collision"] == 1, plan
    assert len(out["reindexed"]) == 1


def test_a_stamp_is_never_copied_only_written_for_what_was_carried(backup, tmp_path, monkeypatch):
    target = tmp_path / "populated.db"
    _populated_target(target, backup)
    out = _restore(backup, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    # Re-index nothing, to see the merge's own writes.
    con = sqlite3.connect(tmp_path / "w.db")
    try:
        engines = {r[0] for r in con.execute("SELECT engine FROM article_index_stamps")}
        n_stamps = con.execute("SELECT COUNT(*) FROM article_index_stamps").fetchone()[0]
    finally:
        con.close()
    assert engines == {baseline_engine_id()}
    # carried articles, plus the ones the post-swap re-index certified in _restore
    assert n_stamps == out["counts"]["_derived_carry"]["carried"]["articles"] + len(out["reindexed"])


# --- bookkeeping: the batch, the backlog, the counters, provenance ---------- #

def test_a_fully_carried_batch_is_complete_at_merge(backup, tmp_path, monkeypatch):
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(backup, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    assert out["status"] == _STATUS_REINDEXED


def test_a_partly_carried_batch_stays_merged_and_the_backlog_counts_only_what_is_owed(
    backup, tmp_path, monkeypatch
):
    target = tmp_path / "populated.db"
    _populated_target(target, backup)
    working = tmp_path / "w.db"
    shutil.copyfile(target, working)
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    counts, batch_id = merge_corpus(backup, working, _BATCH_META)
    carried = counts["_derived_carry"]["carried"]["articles"]
    con = sqlite3.connect(working)
    try:
        status = con.execute("SELECT status FROM merge_batches WHERE id = ?", (batch_id,)).fetchone()[0]
        row = con.execute(
            _BACKLOG_SQL,
            {"s": _STATUS_MERGED, "engine": baseline_engine_id(), "kw_legacy": baseline_engine_id(), "www_engine": www_engine_id()},
        ).fetchone()
        inserted = con.execute(
            "SELECT COUNT(*) FROM merged_rows WHERE batch_id = ? AND table_name = 'articles'",
            (batch_id,),
        ).fetchone()[0]
    finally:
        con.close()
    assert status == _STATUS_MERGED
    assert row[2] == inserted and row[3] == carried
    assert row[2] - row[3] == inserted - carried > 0


def test_the_keyword_counters_equal_the_mentions_after_a_carry(backup, tmp_path, monkeypatch):
    target = tmp_path / "t.db"
    _schema(target)
    _restore(backup, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    con = sqlite3.connect(tmp_path / "w.db")
    try:
        drift = con.execute(
            "SELECT k.id, k.mention_count, k.article_count, COALESCE(SUM(m.count), 0),"
            " COUNT(m.id) FROM keywords k LEFT JOIN keyword_mentions m ON m.keyword_id = k.id"
            " GROUP BY k.id HAVING k.mention_count <> COALESCE(SUM(m.count), 0)"
            " OR k.article_count <> COUNT(m.id)"
        ).fetchall()
    finally:
        con.close()
    assert not drift, f"counters disagree with the mentions they count: {drift[:5]}"


def test_the_scoped_reconcile_of_a_carried_import_finds_nothing_to_repair_and_matches_the_sweep(backup, tmp_path, monkeypatch):
    """Row 424 on a real carry: the import stage reconciles only the keywords the imported articles mention. Their carried
    deltas must already be exact (no drift to repair), and the scoped pass must leave every keyword as the sweep would."""
    from src.analytics.store import (
        reconcile_keyword_counters,
        reconcile_keyword_counters_for_articles,
    )

    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(backup, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    engine, s = _session(tmp_path / "w.db")
    try:
        scoped = reconcile_keyword_counters_for_articles(s, out["inserted"], budget_s=0)
        assert scoped["keywords_in_scope"] > 0 and scoped["complete"] is True
        assert scoped["drift_repaired"] == 0, scoped
        after_scoped = sorted(s.execute(text("SELECT id, mention_count, article_count FROM keywords")).fetchall())
        swept = reconcile_keyword_counters(s, budget_s=0, restart=True)
        assert swept["drift_repaired"] == 0
        assert sorted(s.execute(text("SELECT id, mention_count, article_count FROM keywords")).fetchall()) == after_scoped
    finally:
        s.close()
        engine.dispose()


def test_carried_rows_leave_no_provenance_but_their_articles_do(backup, tmp_path, monkeypatch):
    """~92 provenance rows per article would cost more than the rows they describe; a
    carried row's provenance is its article's, which is recorded."""
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(backup, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    con = sqlite3.connect(tmp_path / "w.db")
    try:
        tables = {r[0] for r in con.execute(
            "SELECT DISTINCT table_name FROM merged_rows WHERE batch_id = ?", (out["batch_id"],)
        )}
    finally:
        con.close()
    assert "articles" in tables
    assert not tables & {"keyword_mentions", "article_mentioned_places", "article_entities",
                         "article_index_stamps"}


def test_a_leftover_stamp_on_a_reused_id_cannot_certify_a_new_article(backup, tmp_path, monkeypatch):
    """SQLite hands the highest rowid out again after it is deleted. A stamp that outlived
    its article (deleted with foreign keys off) must not certify whatever lands on that id
    next -- the post-swap re-index would skip it and it would have no keywords."""
    target = tmp_path / "t.db"
    _schema(target)
    engine, s = _session(target)
    try:
        src = Source(name="Other", domain="other.example")
        s.add(src)
        s.flush()
        gone = Article(url="https://other.example/x", canonical_url="https://other.example/x",
                       source_id=src.id, title="gone", content="gone", hash="gone",
                       created_at=datetime.now(UTC))
        s.add(gone)
        s.flush()
        s.add(ArticleIndexStamp(article_id=gone.id, engine=baseline_engine_id(),
                                inputs="i1-" + "0" * 32))
        s.commit()
        gone_id = gone.id
    finally:
        s.close()
        engine.dispose()
    con = _writer(target)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("DELETE FROM articles WHERE id = ?", (gone_id,))
    con.commit()
    con.close()
    # Nothing carries: every inserted article must be re-indexed, INCLUDING the one that
    # lands on the reused id.
    monkeypatch.setenv("OO_CARRY_DERIVED", "0")
    working = tmp_path / "w.db"
    shutil.copyfile(target, working)
    counts, batch_id = merge_corpus(backup, working, _BATCH_META)
    con = sqlite3.connect(working)
    try:
        reused = con.execute(
            "SELECT row_id FROM merged_rows WHERE batch_id = ? AND table_name = 'articles'"
            " AND row_id = ?", (batch_id, gone_id),
        ).fetchone()
        stamp = con.execute(
            "SELECT 1 FROM article_index_stamps WHERE article_id = ?", (gone_id,)
        ).fetchone()
    finally:
        con.close()
    assert reused, "the fixture did not reuse the id, so this proves nothing"
    assert stamp is None, "a leftover stamp survived onto a newly inserted article"


def test_the_post_swap_re_index_skips_an_article_already_certified(monkeypatch):
    """Through the REAL reindex_imported_articles against the app's store -- the file
    tests above replicate its selection, and a replica can agree with itself while the
    real function drifts (PR 5's lesson: pin the wiring)."""
    from src.backup import merge as merge_mod
    from src.database.models import KeywordMention, MergeBatch, MergedRow
    from src.database.session import init_db, session_scope

    init_db()
    made: list[int] = []
    batch_id = None
    try:
        with session_scope() as s:
            src = s.query(Source).filter_by(domain="carry-skip.test").first()
            if src is None:
                src = Source(name="Carry Skip", domain="carry-skip.test")
                s.add(src)
                s.flush()
            for i in range(4):
                a = Article(url=f"https://carry-skip.test/{i}",
                            canonical_url=f"https://carry-skip.test/{i}", source_id=src.id,
                            title=f"Skip {i}", content="Energy prices and the budget.",
                            hash=f"carry-skip-{i}-{datetime.now(UTC).timestamp()}",
                            language="en", created_at=datetime.now(UTC))
                s.add(a)
                s.flush()
                made.append(a.id)
            batch = MergeBatch(artifact_kind="oo-backup-2", origin_fingerprint="t", status="merged")
            s.add(batch)
            s.flush()
            batch_id = batch.id
            for aid in made:
                s.add(MergedRow(batch_id=batch_id, table_name="articles", row_id=aid))
            # The first article arrives CERTIFIED by this engine (as a carry leaves it).
            s.add(ArticleIndexStamp(article_id=made[0], engine=baseline_engine_id(),
                                    inputs="i1-" + "0" * 32))
            # ...and by BOTH: "certified" is the two stamps (R415), so an article with the keyword stamp alone would still be owed.
            s.add(ArticleWwwStamp(article_id=made[0], engine=www_engine_id(), inputs="wi1-" + "0" * 32))
            # The third holds the KEYWORD stamp alone: it still owes its places and entities, so it is NOT skipped.
            s.add(ArticleIndexStamp(article_id=made[2], engine=baseline_engine_id(), inputs="i1-" + "0" * 32))
            # The fourth holds the PLACES-AND-ENTITIES stamp alone: it still owes its keywords. (A reader that certified on the www stamp
            # alone would skip it, and nothing else in this file runs the production query.)
            s.add(ArticleWwwStamp(article_id=made[3], engine=www_engine_id(), inputs="wi1-" + "0" * 32))
            s.commit()

        seen: list[list[int]] = []
        import src.analytics.store as store_mod

        real = store_mod.reindex_articles

        def _spy(session, *, article_ids, **kw):
            seen.append(list(article_ids))
            return real(session, article_ids=article_ids, **kw)

        # The backlog, through BOTH readers: four articles in the batch, one certified (both stamps); the other three are owed -- one with
        # nothing, one with the keyword stamp alone, one with the places-and-entities stamp alone.
        mine = [b for b in merge_mod.reindex_backlog()["batches"] if b["batch_id"] == batch_id]
        assert mine and mine[0]["articles"] == 3 and mine[0]["certified"] == 1, mine
        pend = [b for b in merge_mod.pending_reindex_batches() if b["batch_id"] == batch_id]
        assert pend and pend[0]["articles"] == 3 and pend[0]["certified"] == 1, pend

        monkeypatch.setattr(store_mod, "reindex_articles", _spy)
        out = merge_mod.reindex_imported_articles(batch_id, commit_batch=1, workers=0)
        # Newest first since row 423; these share one date, so the id breaks the tie, newest inserted first.
        assert seen == [[made[3], made[2], made[1]]], f"the certified article was re-indexed, or a half-stamped one skipped: {seen}"
        assert out["already_certified"] == 1
    finally:
        with session_scope() as s:
            for aid in made:
                s.query(ArticleIndexStamp).filter_by(article_id=aid).delete()
                s.query(ArticleWwwStamp).filter_by(article_id=aid).delete()
                s.query(KeywordMention).filter_by(article_id=aid).delete()
                a = s.get(Article, aid)
                if a is not None:
                    s.delete(a)
            if batch_id is not None:
                s.query(MergedRow).filter_by(batch_id=batch_id).delete()
                b = s.get(MergeBatch, batch_id)
                if b is not None:
                    s.delete(b)
            s.commit()


def test_carried_timestamps_are_stored_in_the_orms_own_format(backup, tmp_path, monkeypatch):
    """One format per column. A '+00:00' suffix in rows the carry wrote beside offset-free
    rows the ORM wrote is two formats in one column, and every reader assumes one."""
    import re

    target = tmp_path / "t.db"
    _schema(target)
    _restore(backup, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    shape = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}$")
    con = sqlite3.connect(tmp_path / "w.db")
    try:
        for table, col in (("keyword_mentions", "created_at"), ("article_mentioned_places", "created_at"),
                           ("article_entities", "created_at"), ("article_index_stamps", "stamped_at"),
                           ("article_www_stamps", "stamped_at")):
            bad = [v for (v,) in con.execute(f"SELECT {col} FROM {table}") if not shape.match(v or "")]
            assert not bad, f"{table}.{col} holds a second timestamp format: {bad[:3]}"
    finally:
        con.close()


def _put_done(path: Path, fingerprint: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("INSERT OR REPLACE INTO derived_meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("stoplist_recompute_done", fingerprint, "2026-10-06 00:00:00"))
        con.commit()
    finally:
        con.close()


def _put_cursor(path: Path, value: str) -> None:
    con = sqlite3.connect(path)
    try:
        con.execute("INSERT OR REPLACE INTO derived_meta (key, value, updated_at) VALUES (?, ?, ?)",
                    ("stoplist_recompute_cursor", value, "2026-10-06 00:00:00"))
        con.commit()
    finally:
        con.close()


def _cursor(path: Path):
    con = sqlite3.connect(path)
    try:
        row = con.execute(
            "SELECT value FROM derived_meta WHERE key = 'stoplist_recompute_cursor'"
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _done(path: Path):
    con = sqlite3.connect(path)
    try:
        row = con.execute("SELECT value FROM derived_meta WHERE key = 'stoplist_recompute_done'").fetchone()
        return row[0] if row else None
    finally:
        con.close()


def test_a_carry_forgets_the_finished_stoplist_run_and_its_cursor(
    backup, tmp_path, monkeypatch
):
    """R111 step T3: carried tops come from the incoming mentions with no stoplist filter, so after a
    merge that carried articles the live corpus must no longer read as 'finished under this list'
    (the next window walks every hidden word, once)."""
    target = tmp_path / "t.db"
    _schema(target)
    _put_done(target, "finished-before")
    _put_cursor(target, "finished-before.abc:1:1")  # a pass in flight when the corpus was copied
    carried = _restore(backup, target, tmp_path / "carry.db", carry=True, monkeypatch=monkeypatch)
    assert carried["counts"]["_derived_carry"]["carried"]["articles"] > 0, "the scenario must carry"
    assert _done(tmp_path / "carry.db") is None
    assert _cursor(tmp_path / "carry.db") is None, "a cursor would resume past the carried articles"
    # nothing carried, nothing forgotten: the switch off leaves the record where it was
    off = _restore(backup, target, tmp_path / "off.db", carry=False, monkeypatch=monkeypatch)
    assert "carried" not in off["counts"]["_derived_carry"]
    assert _done(tmp_path / "off.db") == "finished-before"
    assert _cursor(tmp_path / "off.db") == "finished-before.abc:1:1"


def _encrypted_copy(tmp_path: Path, monkeypatch, *, drop_meta: bool):
    from src.database import connect as dbc

    key = "carry-forget-test-1"
    target = tmp_path / "t.db"
    _schema(target)
    _put_done(target, "finished-before")
    _put_cursor(target, "finished-before.abc:1:1")
    if drop_meta:
        con = sqlite3.connect(target)
        try:
            con.execute("DROP TABLE derived_meta")
            con.commit()
        finally:
            con.close()
    enc = tmp_path / "enc.db"
    dbc.reencrypt_plain_to(target, enc, key)
    assert dbc.is_encrypted_file(enc)
    monkeypatch.setattr(dbc, "_passphrase", key)
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    return dbc, key, enc


def test_the_forget_also_runs_on_an_encrypted_working_copy(backup, tmp_path, monkeypatch):
    """The carry's DELETE works on an encrypted working copy, where derived_meta exists."""
    pytest.importorskip("sqlcipher3")
    dbc, key, enc = _encrypted_copy(tmp_path, monkeypatch, drop_meta=False)
    counts, _batch = merge_corpus(backup, enc, _BATCH_META)
    assert counts["_derived_carry"]["carried"]["articles"] > 0
    con = dbc.connect(enc, key=key)
    try:
        left = con.execute(
            "SELECT key FROM derived_meta WHERE key LIKE 'stoplist_recompute_%'"
        ).fetchall()
    finally:
        con.close()
    assert left == []


def test_a_working_copy_without_derived_meta_merges_on_the_encrypted_driver(backup, tmp_path, monkeypatch):
    """merge.py documents a cross-driver trap: sqlcipher3 raises its own exception class, so a
    `suppress(sqlite3.OperationalError)` around the DELETE would let the 'no such table' error escape
    and fail the merge on an encrypted copy. The guard asks `_local_has_table` instead, and the DELETE
    names `main.`: an unqualified name would fall through to the attached backup's own table and make
    this test pass for the wrong reason. The copy has no derived_meta table, so only the guard keeps
    the merge alive (mutation-checked: `suppress` in its place fails this test)."""
    pytest.importorskip("sqlcipher3")
    dbc, key, enc = _encrypted_copy(tmp_path, monkeypatch, drop_meta=True)
    counts, _batch = merge_corpus(backup, enc, _BATCH_META)
    assert counts["_derived_carry"]["carried"]["articles"] > 0


def test_a_carry_that_carried_nothing_leaves_the_stoplist_run_alone(backup, tmp_path, monkeypatch):
    """The same backup restored a second time into its own result carries no article (every one is
    already local), so the finished run, which carried tops would have outdated, is still true and
    stays. (The carry returns early on an empty plan; `if ids:` after it cannot be reached empty by a
    merge, so this pins the observable behaviour and not that line.)"""
    target = tmp_path / "t.db"
    _schema(target)
    first = _restore(backup, target, tmp_path / "first.db", carry=True, monkeypatch=monkeypatch)
    assert first["counts"]["_derived_carry"]["carried"]["articles"] > 0, "the scenario must carry"
    _put_done(tmp_path / "first.db", "finished-after-first")
    _put_cursor(tmp_path / "first.db", "finished-after-first.abc:1:1")
    again = _restore(backup, tmp_path / "first.db", tmp_path / "second.db", carry=True,
                     monkeypatch=monkeypatch)
    assert "carried" not in again["counts"]["_derived_carry"], "the second restore must carry nothing"
    assert _done(tmp_path / "second.db") == "finished-after-first"
    assert _cursor(tmp_path / "second.db") == "finished-after-first.abc:1:1"


# --- R415: the places and entities ride their OWN stamp ------------------------------------------ #
#
# ``article_index_stamps`` certifies the keyword rows and ``article_www_stamps`` the places and entities, each with its own engine and its own
# inputs digest (the www one is made by ``www_inputs_digest``, which the carry CALLS on the incoming row and never recomputes). An article may hold
# either stamp without the other, so the carry takes each half on its own evidence, and "owes the re-index nothing" means BOTH.

_N = len(_ARTICLES)


def _variant(backup: Path, tmp_path: Path, name: str, *statements: str) -> Path:
    """A copy of the backup with the statements applied (foreign keys OFF, so a stamp can be planted without its article)."""
    path = tmp_path / name
    shutil.copyfile(backup, path)
    con = _writer(path)
    con.execute("PRAGMA foreign_keys=OFF")
    for sql in statements:
        con.execute(sql)
    con.commit()
    con.close()
    return path


def _restore_both_ways(variant: Path, tmp_path: Path, monkeypatch) -> dict:
    """Restore the variant into a fresh install with the carry and without it, require the two to end in the SAME rows (the differential), and
    return the carry run."""
    target = tmp_path / "empty.db"
    _schema(target)
    carried = _restore(variant, target, tmp_path / "carry.db", carry=True, monkeypatch=monkeypatch)
    classic = _restore(variant, target, tmp_path / "classic.db", carry=False, monkeypatch=monkeypatch)
    assert classic["reindexed"], "the comparison run must actually have re-indexed"
    _assert_same(_snapshot(tmp_path / "carry.db"), _snapshot(tmp_path / "classic.db"))
    return carried


def _merge_only(variant: Path, tmp_path: Path, monkeypatch) -> tuple[dict, int, Path]:
    """merge_corpus alone into a fresh install (no re-index afterwards), so the state a restore leaves is what the test reads."""
    target = tmp_path / "t.db"
    _schema(target)
    working = tmp_path / "w.db"
    shutil.copyfile(target, working)
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    counts, batch_id = merge_corpus(variant, working, _BATCH_META)
    return counts, batch_id, working


def _assert_rows_only_where_their_stamp_is(path: Path) -> None:
    """The invariant a stamp exists for: no row of a half exists for an article that does not hold that half's stamp (a row with no stamp is
    re-extracted, which is slow and correct; the other way round is a certified article missing rows), and the keyword counters equal the
    mentions they count, the top keyword is set only with its mentions."""
    assert not _scalar(
        path,
        "SELECT COUNT(*) FROM keyword_mentions m WHERE NOT EXISTS (SELECT 1 FROM article_index_stamps s WHERE s.article_id = m.article_id)",
    ), "a keyword mention was carried for an article with no keyword stamp"
    assert not _scalar(
        path,
        "SELECT COUNT(*) FROM article_mentioned_places p WHERE NOT EXISTS (SELECT 1 FROM article_www_stamps s WHERE s.article_id = p.article_id)",
    ), "a place was carried for an article with no places-and-entities stamp"
    assert not _scalar(
        path,
        "SELECT COUNT(*) FROM article_entities e WHERE NOT EXISTS (SELECT 1 FROM article_www_stamps s WHERE s.article_id = e.article_id)",
    ), "an entity was carried for an article with no places-and-entities stamp"
    assert not _scalar(
        path,
        "SELECT COUNT(*) FROM articles a WHERE (a.top_keyword_id IS NOT NULL OR a.top_keyword_count IS NOT NULL)"
        " AND NOT EXISTS (SELECT 1 FROM article_index_stamps s WHERE s.article_id = a.id)",
    ), "an article got a top keyword without its keyword stamp"
    assert not _scalar(
        path,
        "SELECT COUNT(*) FROM (SELECT k.id FROM keywords k LEFT JOIN keyword_mentions m ON m.keyword_id = k.id"
        " GROUP BY k.id HAVING k.mention_count <> COALESCE(SUM(m.count), 0) OR k.article_count <> COUNT(m.id))",
    ), "a keyword counter moved by rows that were not carried"


def _scalar(path: Path, sql: str, *args):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql, args).fetchone()[0]
    finally:
        con.close()


#: One article's row count per half, keyed on the article's hash, for the articles holding the half's stamp. Fixed statements, no interpolation.
_ROWS_PER_STAMPED_ARTICLE = {
    "mentions": (
        "SELECT a.hash, (SELECT COUNT(*) FROM keyword_mentions t WHERE t.article_id = a.id)"
        " FROM articles a JOIN article_index_stamps s ON s.article_id = a.id"
    ),
    "places": (
        "SELECT a.hash, (SELECT COUNT(*) FROM article_mentioned_places t WHERE t.article_id = a.id)"
        " FROM articles a JOIN article_www_stamps s ON s.article_id = a.id"
    ),
    "entities": (
        "SELECT a.hash, (SELECT COUNT(*) FROM article_entities t WHERE t.article_id = a.id)"
        " FROM articles a JOIN article_www_stamps s ON s.article_id = a.id"
    ),
}


def _assert_every_stamp_has_its_rows(path: Path, backup: Path) -> None:
    """The dangerous direction of the stamp invariant, which `_assert_rows_only_where_their_stamp_is` cannot see: an article holding a half's
    stamp must hold ALL of that half's rows -- as many as the backup it came from, which is what a re-index of unchanged text writes. A stamp
    written without (or ahead of) its rows would make the re-index skip an article that is missing them."""
    for half, sql in _ROWS_PER_STAMPED_ARTICLE.items():
        con = sqlite3.connect(backup)
        try:
            want = dict(con.execute(sql).fetchall())
        finally:
            con.close()
        con = sqlite3.connect(path)
        try:
            got = dict(con.execute(sql).fetchall())
        finally:
            con.close()
        assert got == {h: want[h] for h in got}, f"a stamped article is missing {half} rows it was exported with"
        assert sum(got.values()) > 0 or not got, f"the {half} comparison was vacuous: the stamped articles hold no {half} at all"


def test_a_fresh_install_carries_both_halves_and_both_stamps(backup, tmp_path, monkeypatch):
    carried = _restore_both_ways(backup, tmp_path, monkeypatch)
    done = carried["counts"]["_derived_carry"]["carried"]
    assert done["articles"] == done["keyword_articles"] == done["www_articles"] == _N, done
    assert carried["counts"]["_derived_carry"]["www_engine"] == www_engine_id()
    assert _scalar(tmp_path / "carry.db", "SELECT COUNT(*) FROM article_www_stamps WHERE engine = ?", www_engine_id()) == _N
    assert carried["reindexed"] == []


@pytest.mark.parametrize("drop", ["article_www_stamps", "article_index_stamps"])
def test_a_batch_carried_for_one_half_stays_merged_and_owes_the_other(backup, tmp_path, monkeypatch, drop):
    """The hazard R415 names: counting the batch complete (or the article certified) on ONE stamp would hide the half that was not carried
    for good -- a keyword-only article would never get its places and entities, a www-only one never its keywords."""
    variant = _variant(backup, tmp_path, "half.db", f"DELETE FROM {drop}")
    counts, batch_id, working = _merge_only(variant, tmp_path, monkeypatch)
    done = counts["_derived_carry"]["carried"]
    kw_half = drop == "article_www_stamps"
    assert done["keyword_articles"] == (_N if kw_half else 0) and done["www_articles"] == (0 if kw_half else _N), done
    assert done["articles"] == 0, "carried COMPLETELY means both halves"
    assert (done["mentions"] > 0) is kw_half and (done["places"] > 0) is (not kw_half), done
    assert _scalar(working, "SELECT status FROM merge_batches WHERE id = ?", batch_id) == _STATUS_MERGED
    con = sqlite3.connect(working)
    try:
        row = con.execute(
            _BACKLOG_SQL, {"s": _STATUS_MERGED, "engine": baseline_engine_id(), "kw_legacy": baseline_engine_id(), "www_engine": www_engine_id()}
        ).fetchone()
    finally:
        con.close()
    assert row[2] == _N and row[3] == 0, f"nothing is certified by one stamp: {row}"
    # Only the stamp for the half that WAS carried was written.
    assert _scalar(working, "SELECT COUNT(*) FROM article_index_stamps") == (_N if kw_half else 0)
    assert _scalar(working, "SELECT COUNT(*) FROM article_www_stamps") == (0 if kw_half else _N)
    _assert_rows_only_where_their_stamp_is(working)
    _assert_every_stamp_has_its_rows(working, backup)


@pytest.mark.parametrize("drop", ["article_www_stamps", "article_index_stamps"])
def test_the_half_that_was_not_carried_is_re_indexed_to_the_same_rows(backup, tmp_path, monkeypatch, drop):
    variant = _variant(backup, tmp_path, "half.db", f"DELETE FROM {drop}")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    assert sorted(carried["reindexed"]) == sorted(carried["inserted"]), "an article with one stamp is still owed the other half"


def test_a_fully_carried_batch_is_certified_by_both_stamps_in_the_backlog(backup, tmp_path, monkeypatch):
    counts, batch_id, working = _merge_only(backup, tmp_path, monkeypatch)
    assert _scalar(working, "SELECT status FROM merge_batches WHERE id = ?", batch_id) == _STATUS_REINDEXED
    con = sqlite3.connect(working)
    try:
        row = con.execute(
            _BACKLOG_SQL, {"s": _STATUS_REINDEXED, "engine": baseline_engine_id(), "kw_legacy": baseline_engine_id(), "www_engine": www_engine_id()}
        ).fetchone()
        other = con.execute(
            _BACKLOG_SQL, {"s": _STATUS_REINDEXED, "engine": baseline_engine_id(), "kw_legacy": baseline_engine_id(), "www_engine": "w1-" + "0" * 32}
        ).fetchone()
    finally:
        con.close()
    assert row[2] == _N and row[3] == _N, row
    assert other[3] == 0, "a different places-and-entities engine certifies nothing"


def test_a_different_www_engine_carries_the_keywords_and_not_the_places(backup, tmp_path, monkeypatch):
    variant = _variant(backup, tmp_path, "w.db", "UPDATE article_www_stamps SET engine = 'w1-' || substr(engine, 4, 31) || 'x'")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["www_stamped"] == 0 and "places-and-entities stamp from this engine" in plan["www_reason"], plan
    assert plan["carried"]["keyword_articles"] == _N and plan["carried"]["www_articles"] == 0 and plan["carried"]["places"] == 0, plan


def test_a_www_stamp_whose_inputs_changed_is_refused_for_the_places_only(backup, tmp_path, monkeypatch):
    variant = _variant(backup, tmp_path, "w.db", "UPDATE article_www_stamps SET inputs = 'wi1-00000000000000000000000000000000' WHERE article_id = 2")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["refused"]["www_inputs_changed"] == 1 and plan["refused"]["inputs_changed"] == 0, plan
    assert plan["carried"]["keyword_articles"] == _N and plan["carried"]["www_articles"] == _N - 1 and plan["carried"]["articles"] == _N - 1, plan


def test_a_title_edit_refuses_the_keywords_and_keeps_the_places_and_entities(backup, tmp_path, monkeypatch):
    """The point of the split: the title is an input of the keyword rows and of no places-and-entities row, so the edit costs the keywords a
    re-extraction and leaves the places and entities carried -- and they still equal what a re-index writes (the differential)."""
    variant = _variant(backup, tmp_path, "t.db", "UPDATE articles SET title = 'Climate finance talks resume' WHERE url LIKE '%/3'")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["refused"]["inputs_changed"] == 1 and plan["refused"]["www_inputs_changed"] == 0, plan
    assert plan["carried"]["keyword_articles"] == _N - 1 and plan["carried"]["www_articles"] == _N, plan
    assert plan["carried"]["articles"] == _N - 1, "carried completely: the edited article still owes its keywords"


def test_a_body_edit_refuses_both_halves(backup, tmp_path, monkeypatch):
    variant = _variant(backup, tmp_path, "b.db", "UPDATE articles SET content = content || ' Added in Madrid on 4 July 2024.' WHERE url LIKE '%/3'")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["refused"]["inputs_changed"] == 1 and plan["refused"]["www_inputs_changed"] == 1, plan
    assert plan["carried"]["keyword_articles"] == plan["carried"]["www_articles"] == plan["carried"]["articles"] == _N - 1, plan


def test_a_country_edit_refuses_both_halves(backup, tmp_path, monkeypatch):
    variant = _variant(backup, tmp_path, "c.db", "UPDATE articles SET country = 'it' WHERE url LIKE '%/3'")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["refused"]["inputs_changed"] == 1 and plan["refused"]["www_inputs_changed"] == 1, plan


def test_a_backup_from_before_the_www_stamp_carries_the_keywords_alone(backup, tmp_path, monkeypatch):
    variant = _variant(backup, tmp_path, "old.db", "DROP TABLE article_www_stamps")
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["www_reason"] == "the backup predates the places-and-entities stamp" and plan["www_engine"] is None, plan
    assert plan["carried"]["keyword_articles"] == _N and plan["carried"]["www_articles"] == 0, plan


def test_a_corpus_without_the_www_table_carries_the_keywords_and_says_so(backup, tmp_path, monkeypatch):
    target = tmp_path / "t.db"
    _schema(target)
    con = _writer(target)
    con.execute("DROP TABLE article_www_stamps")
    con.commit()
    con.close()
    working = tmp_path / "w.db"
    shutil.copyfile(target, working)
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    counts, _batch = merge_corpus(backup, working, _BATCH_META)
    plan = counts["_derived_carry"]
    assert plan["www_reason"] == "this corpus has no table to record a places-and-entities stamp in", plan
    assert plan["carried"]["keyword_articles"] == _N and plan["carried"]["www_articles"] == 0 and plan["carried"]["places"] == 0, plan


def test_a_www_identity_that_cannot_be_computed_carries_the_keywords_alone(backup, tmp_path, monkeypatch):
    import src.analytics.engine_identity as ident

    def boom():
        raise RuntimeError("no www identity")

    monkeypatch.setattr(ident, "www_engine_id", boom)
    counts, _batch, _working = _merge_only(backup, tmp_path, monkeypatch)
    plan = counts["_derived_carry"]
    assert plan["www_engine"] is None and "could not be computed" in plan["www_reason"], plan
    assert plan["carried"]["keyword_articles"] == _N and plan["carried"]["www_articles"] == 0, plan
    from src.backup.merge import _backlog_www_engine

    assert _backlog_www_engine() == "<unknown>", "an identity nobody can compute certifies nothing"


def test_the_two_stamp_tables_are_walked_together_in_small_chunks(backup, tmp_path, monkeypatch):
    """Each article holds the stamps the variant leaves it: the first two only the www stamp, the next two only the keyword stamp, the rest
    both. Chunks of two candidates and windows of one: every article must be carried for exactly the halves it holds, in the same rows a
    re-index writes. The WALK is what this pins (a walk that followed one table, or lost its place at a chunk edge, would drop or repeat an
    article); the rows themselves are pinned by the merge-only tests that read the state before any re-index (`_assert_every_stamp_has_its_rows`)."""
    import src.backup.merge as merge_mod

    monkeypatch.setattr(merge_mod, "_CARRY_PLAN_CHUNK", 2)
    monkeypatch.setattr(merge_mod, "_CARRY_WRITE_WINDOW", 1)
    variant = _variant(
        backup, tmp_path, "mixed.db",
        "DELETE FROM article_index_stamps WHERE article_id IN (1, 2)",
        "DELETE FROM article_www_stamps WHERE article_id IN (3, 4)",
    )
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    done = plan["carried"]
    assert plan["candidates"] == _N, "every article holding either stamp is one candidate, whichever table it came from"
    assert done["keyword_articles"] == _N - 2 and done["www_articles"] == _N - 2 and done["articles"] == _N - 4, done
    # Which articles are still owed, by page (the ids a fresh install hands out are not the test's business).
    owed = {_scalar(tmp_path / "carry.db", "SELECT url FROM articles WHERE id = ?", aid).rsplit("/", 1)[1] for aid in carried["reindexed"]}
    assert owed == {"0", "1", "2", "3"}, f"only the four half-stamped articles are still owed: {owed}"


@pytest.mark.parametrize("mismatch", ["none", "www", "keyword"])
def test_each_stamp_table_is_read_once_in_pages_whatever_the_other_one_holds(backup, tmp_path, monkeypatch, mismatch):
    """The walk that was first written merged the two tables inside ONE ordered, limited statement; SQLite has to read the next row of BOTH
    sides to return a row of either, so a table with nothing left to give was scanned from the cursor to its end on every page -- quadratic,
    18 s at a million articles when one engine had changed. The statement count is the cheap regression guard: one seek per page per table,
    pages that follow the cursor, and a table whose engine matches nothing asked ONCE."""
    import src.backup.merge as merge_mod

    monkeypatch.setattr(merge_mod, "_CARRY_PLAN_CHUNK", 2)
    seen: list[tuple[str, tuple]] = []
    real = merge_mod._q

    def spy(con, sql, params=()):
        if "ORDER BY article_id LIMIT" in sql and "FROM inc.article_" in sql and "_stamps" in sql:
            seen.append((sql, params))
        return real(con, sql, params)

    monkeypatch.setattr(merge_mod, "_q", spy)
    statements = {
        "none": (),
        "www": ("UPDATE article_www_stamps SET engine = engine || 'x'",),
        "keyword": ("UPDATE article_index_stamps SET engine = engine || 'x'",),
    }[mismatch]
    variant = _variant(backup, tmp_path, "m.db", *statements) if statements else backup
    counts, _batch, working = _merge_only(variant, tmp_path, monkeypatch)
    kw = [p for sql, p in seen if "FROM inc.article_index_stamps" in sql]
    www = [p for sql, p in seen if "FROM inc.article_www_stamps" in sql]
    full_walk = _N // 2 + 1  # pages of two over seven rows: 2, 2, 2, 1
    assert len(kw) == (1 if mismatch == "keyword" else full_walk), kw
    assert len(www) == (1 if mismatch == "www" else full_walk), www
    for pages in (kw, www):
        cursors = [p[-2] for p in pages]  # (*engines, cursor, limit): R758 binds one or two engines first
        assert cursors == sorted(set(cursors)), f"a page did not move the cursor past the one before: {cursors}"
    plan = counts["_derived_carry"]
    # The mismatched half is declined in the report and the matching half still carries, whichever it is.
    done = plan["carried"]
    assert done["keyword_articles"] == (0 if mismatch == "keyword" else _N), done
    assert done["www_articles"] == (0 if mismatch == "www" else _N), done
    _assert_rows_only_where_their_stamp_is(working)


def test_a_mixed_backup_leaves_rows_only_where_their_stamp_is(backup, tmp_path, monkeypatch):
    """Two articles with the www stamp alone and two with the keyword stamp alone, the rest with both: what the merge leaves BEFORE any
    re-index must satisfy the stamp invariant (rows only where their stamp is, counters equal to the mentions)."""
    variant = _variant(
        backup, tmp_path, "mixed.db",
        "DELETE FROM article_index_stamps WHERE article_id IN (1, 2)",
        "DELETE FROM article_www_stamps WHERE article_id IN (3, 4)",
    )
    counts, batch_id, working = _merge_only(variant, tmp_path, monkeypatch)
    done = counts["_derived_carry"]["carried"]
    assert done["keyword_articles"] == _N - 2 and done["www_articles"] == _N - 2 and done["articles"] == _N - 4, done
    _assert_rows_only_where_their_stamp_is(working)
    _assert_every_stamp_has_its_rows(working, backup)
    assert _scalar(working, "SELECT status FROM merge_batches WHERE id = ?", batch_id) == _STATUS_MERGED


def test_a_stamp_whose_article_is_missing_cannot_end_the_walk_early(backup, tmp_path, monkeypatch):
    """Orphan stamps (a backup taken with foreign keys off) sort FIRST here, so a whole chunk of them: the walk must go on past it."""
    import src.backup.merge as merge_mod

    monkeypatch.setattr(merge_mod, "_CARRY_PLAN_CHUNK", 2)
    ghost_kw = "INSERT INTO article_index_stamps (article_id, engine, inputs) VALUES ({}, '" + baseline_engine_id() + "', 'i1-x')"
    ghost_www = "INSERT INTO article_www_stamps (article_id, engine, inputs) VALUES ({}, '" + www_engine_id() + "', 'wi1-x')"
    variant = _variant(
        backup, tmp_path, "ghosts.db",
        ghost_kw.format(-9), ghost_kw.format(-8), ghost_www.format(-9), ghost_www.format(-7), ghost_www.format(-6),
    )
    carried = _restore_both_ways(variant, tmp_path, monkeypatch)
    plan = carried["counts"]["_derived_carry"]
    assert plan["carried"]["articles"] == _N, plan
    assert plan["candidates"] == _N + 4, "four distinct ghost ids were walked, and none of them ended the walk or was carried"
    assert plan["refused"]["article_missing"] == 4, "each stamp whose article the backup does not hold is counted once, not once per table"


def test_a_leftover_www_stamp_on_a_reused_id_cannot_certify_a_new_article(backup, tmp_path, monkeypatch):
    """The keyword stamp's hazard (above), in the second table: a www stamp that outlived its article would let the re-index skip the places
    and entities of whatever lands on that id next."""
    target = tmp_path / "t.db"
    _schema(target)
    engine, s = _session(target)
    try:
        src = Source(name="Other", domain="other.example")
        s.add(src)
        s.flush()
        gone = Article(url="https://other.example/x", canonical_url="https://other.example/x",
                       source_id=src.id, title="gone", content="gone", hash="gone", created_at=datetime.now(UTC))
        s.add(gone)
        s.flush()
        s.add(ArticleWwwStamp(article_id=gone.id, engine=www_engine_id(), inputs="wi1-" + "0" * 32))
        s.commit()
        gone_id = gone.id
    finally:
        s.close()
        engine.dispose()
    con = _writer(target)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("DELETE FROM articles WHERE id = ?", (gone_id,))
    con.commit()
    con.close()
    monkeypatch.setenv("OO_CARRY_DERIVED", "0")  # nothing carries, so any www stamp left on the id is the leftover
    working = tmp_path / "w.db"
    shutil.copyfile(target, working)
    _counts, batch_id = merge_corpus(backup, working, _BATCH_META)
    assert _scalar(working, "SELECT COUNT(*) FROM merged_rows WHERE batch_id = ? AND table_name = 'articles' AND row_id = ?", batch_id, gone_id), (
        "the fixture did not reuse the id, so this proves nothing"
    )
    assert _scalar(working, "SELECT COUNT(*) FROM article_www_stamps WHERE article_id = ?", gone_id) == 0, "a leftover www stamp survived onto a new article"


def test_a_carried_top_keyword_never_holds_a_hidden_word(backup, tmp_path, monkeypatch):
    """R111 step T3, the fuller fix (OPEN_QUEUE: the merge carry): the carry plan computes each carried article's top
    keyword WITHOUT the shipped stoplist's words, as ``keyword_fold`` and the stoplist pass do. The backup here carries a
    mention of a hidden word ('the') that outnumbers every other word of one article; the article must arrive with its top
    taken from the words that remain, and the hidden word's mention row is still carried as it came."""
    from src.analytics.extract import global_stopwords

    assert "the" in global_stopwords(), "the scenario needs a word the shipped list hides"
    planted = tmp_path / "planted.db"
    shutil.copyfile(backup, planted)
    con = sqlite3.connect(planted)
    try:
        aid, lang = con.execute("SELECT id, language FROM articles WHERE url LIKE '%/1'").fetchone()
        top = con.execute(
            "SELECT MAX(count) FROM keyword_mentions WHERE article_id = ? AND count > 0", (aid,)
        ).fetchone()[0]
        assert top, "the article must have keywords of its own"
        tied = con.execute(
            "SELECT COUNT(*) FROM keyword_mentions WHERE article_id = ? AND count = ?", (aid, top)
        ).fetchone()[0]
        con.execute(
            "INSERT INTO keywords (term, normalized_term, language, frequency, is_ngram,"
            " ngram_size, is_entity, mention_count, article_count)"
            " VALUES ('the', 'the', ?, 0, 0, 1, 0, 0, 0)",
            # In the article's own language (R698): a row of another language cannot take
            # its mention, so the carry would refuse the article and leave it to a re-index.
            (lang,),
        )
        kid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        con.execute(
            "INSERT INTO keyword_mentions (keyword_id, article_id, count, first_offset) VALUES (?, ?, ?, 0)",
            (kid, aid, top + 5),
        )
        con.commit()
    finally:
        con.close()
    counts, _batch, working = _merge_only(planted, tmp_path, monkeypatch)
    assert counts["_derived_carry"]["carried"]["articles"] == _N, counts["_derived_carry"]
    con = sqlite3.connect(working)
    try:
        hidden_id = con.execute("SELECT id FROM keywords WHERE normalized_term = 'the'").fetchone()[0]
        row = con.execute(
            "SELECT top_keyword_id, top_keyword_count, top_keyword_tied_n FROM articles WHERE url LIKE '%/1'"
        ).fetchone()
        expected = con.execute(
            "SELECT MIN(m.keyword_id) FROM keyword_mentions m JOIN articles a ON a.id = m.article_id"
            " WHERE a.url LIKE '%/1' AND m.count = ? AND m.keyword_id != ?", (top, hidden_id)
        ).fetchone()[0]
        carried_hidden = con.execute(
            "SELECT m.count FROM keyword_mentions m JOIN articles a ON a.id = m.article_id"
            " WHERE a.url LIKE '%/1' AND m.keyword_id = ?", (hidden_id,)
        ).fetchone()
    finally:
        con.close()
    assert row[0] != hidden_id, "the hidden word became the carried article's top keyword"
    assert row == (expected, top, tied), "the top is the lowest local id among the remaining words, as top_keyword_of"
    assert carried_hidden == (top + 5,), "the mention row itself is carried unchanged"


# --- R758 (row 210): a stamp written by a pre-R758 Windows install ---------- #

def _legacy_id() -> str:
    import src.analytics.engine_identity as ei

    ids = ei.baseline_engine_ids()
    assert len(ids) == 2, "this repo's stoplists are matched by globs, so the pre-R758 Windows id must differ"
    assert ids[0] == baseline_engine_id()
    return ids[1]


def _restamped(src: Path, dst: Path, engine: str) -> Path:
    shutil.copyfile(src, dst)
    con = sqlite3.connect(dst)
    con.execute("UPDATE article_index_stamps SET engine = ?", (engine,))
    con.commit()
    con.close()
    return dst


def test_a_backup_stamped_by_the_pre_r758_windows_id_carries_and_is_restamped_canonical(backup, tmp_path, monkeypatch):
    """The same engine on the same bytes, named the old Windows way: it carries everything (no re-index), the stamps the carry
    writes name the CANONICAL id only, and the backlog counts a legacy-stamped article as certified."""
    windows = _restamped(backup, tmp_path / "windows.db", _legacy_id())
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(windows, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    plan = out["counts"]["_derived_carry"]
    assert plan["stamped"] == len(_ARTICLES) and plan["carried"]["articles"] == len(_ARTICLES), plan
    assert plan["engine"] == baseline_engine_id() and plan["engine_also_accepted"] == [_legacy_id()]
    assert out["reindexed"] == [] and out["status"] == _STATUS_REINDEXED
    con = sqlite3.connect(tmp_path / "w.db")
    try:
        assert {r[0] for r in con.execute("SELECT engine FROM article_index_stamps")} == {baseline_engine_id()}
        # The backlog read accepts a stamp naming either id: put the legacy one back and nothing is owed.
        con.execute("UPDATE article_index_stamps SET engine = ?", (_legacy_id(),))
        con.execute("UPDATE merge_batches SET status = ?", (_STATUS_MERGED,))
        row = con.execute(
            _BACKLOG_SQL,
            {"s": _STATUS_MERGED, "engine": baseline_engine_id(), "kw_legacy": _legacy_id(), "www_engine": www_engine_id()},
        ).fetchone()
        assert row[2] == row[3] == len(_ARTICLES), row
    finally:
        con.close()


def test_a_legacy_named_id_of_different_bytes_carries_nothing(backup, tmp_path, monkeypatch):
    """The legacy acceptance is the old NAMES of the same BYTES: a stoplist that differs by one word changes the legacy id too, so a
    backup stamped by that engine is foreign whatever its names."""
    import src.analytics.engine_identity as ei

    real = ei._read

    def _edited(rel):
        data = real(rel)
        return (data or b"") + b"\nzzzextra" if rel == "configs/stopwords_iso/de.txt" else data

    monkeypatch.setattr(ei, "_read", _edited)
    ei.data_digest.cache_clear()
    ei._stamp_for.cache_clear()
    try:
        other = ei.engine_id(extractor_name="baseline", legacy=True)
    finally:
        monkeypatch.setattr(ei, "_read", real)
        ei.data_digest.cache_clear()
        ei._stamp_for.cache_clear()
    assert other not in ei.baseline_engine_ids()
    foreign = _restamped(backup, tmp_path / "foreign.db", other)
    target = tmp_path / "t.db"
    _schema(target)
    out = _restore(foreign, target, tmp_path / "w.db", carry=True, monkeypatch=monkeypatch)
    assert out["counts"]["_derived_carry"]["stamped"] == 0
    assert out["counts"]["keyword_mentions"]["new"] == 0


@pytest.mark.parametrize("spelling", ["upper(country)", "CASE country WHEN 'es' THEN 'ESP' WHEN 'de' THEN 'DEU' END"])
def test_the_carry_reads_the_country_as_the_in_place_conversion_left_it(backup, tmp_path, monkeypatch, spelling):
    """Row 439: the country-code step no longer rewrites the staged copy, and the carry reads the converted value instead. A backup whose
    articles spell their country another way (``ES``, ``ESP``) must carry and refuse exactly as it did when the staged copy was rewritten."""
    from src.backup import merge as merge_mod
    from src.backup.country_codes import normalise_staged_country_codes

    variant = _variant(backup, tmp_path, "s.db", f"UPDATE articles SET country = {spelling}")
    new_counts, _, new_path = _merge_only(variant, tmp_path, monkeypatch)
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    old_variant = old_dir / "s.db"
    shutil.copyfile(variant, old_variant)

    def _old_step(con, batch_id, results):
        results["_country_codes"] = normalise_staged_country_codes(con, schema="inc")

    monkeypatch.setattr(merge_mod, "_normalise_country_codes", _old_step)
    old_counts, _, old_path = _merge_only(old_variant, old_dir, monkeypatch)
    assert new_counts["_derived_carry"] == old_counts["_derived_carry"]
    assert _snapshot(new_path) == _snapshot(old_path)


# Row 444: an encrypted merge refuses below the memory it needs (check_memory_for_encrypted_merge), and this file's
# tests are not about that refusal (tests/test_merge_encrypted_temp.py is). Pin the reading so a loaded runner does not
# decide the outcome.
pytestmark = pytest.mark.usefixtures("roomy_memory")
