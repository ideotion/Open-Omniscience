"""Design C, SAMPLE-CHECKED CARRY (row 1085; R1041, R1054, R1055, R1056). Opt-in per import, default off.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Today an incoming article's analysis is carried only when its stamp names THIS machine's engine (``merge._plan_derived_carry``).
With this option an article whose stamp names ANOTHER engine gets a second chance, per half (keywords and dates; places and
entities) and per language:

* the other engine must be one an app recorded (its ``index_engines`` row recomputes to its id), its stage version this build's,
  and every component in which it differs from this machine's must be one listed in :data:`SAMPLED` -- a component in
  :data:`OUTPUT_CHANGING` is a declared change of output and is never carried this way, and a component in neither list
  refuses (R1056 (b));
* a random sample of the group's articles (:data:`SAMPLE_PER_GROUP`, ``secrets.SystemRandom`` each run) is re-analysed HERE by
  ``index_article``, the function the post-swap re-index calls, on a scratch database held in memory only (an encrypted store's
  text never reaches a file), and every row it writes for that half is compared with what the backup holds, on every column but
  the ones :data:`EXCLUDED` names with a reason (R1056 (a));
* a group whose every sampled article matches is carried; one difference, error or missing column sends the whole group to the
  re-index exactly as today.

What a sample cannot do is said wherever the result is shown: with 300 matching articles the share that differs is likely below
1 % (95 % confidence, the rule of three), per language and per engine. So every article carried this way is MARKED: its stamp's
``carried_from_batch`` is minus the batch id (Plan, 12-17: the stamp tells the truth on its own, even to a release that does not
know the mark table), and ``article_sample_checks`` records the engine seen and the sample. The background confirm re-analyses
marked articles and removes the mark (R1055).
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any

_LOG = logging.getLogger(__name__)

#: The merge option (``merge._set_merge_option``) that turns this on for one import.
OPTION = "sample_checked_carry"

#: Articles re-analysed per (half, language, engine) group: min(this, all). 300 matching articles bound the share that differs
#: below 1 % at 95 % confidence (rule of three); the hover says "per language".
SAMPLE_PER_GROUP = 300

#: The most groups one import samples; the articles of the rest go to the re-index (a crafted backup cannot make the import
#: re-analyse 300 articles for each of thousands of invented languages).
MAX_GROUPS = 400

#: The two halves, by the stamp table each is certified by.
HALVES: dict[str, str] = {"kw": "article_index_stamps", "www": "article_www_stamps"}

#: Engine components whose difference is a DECLARED change of output (R1056 (b)): never carried by a sample, whatever it shows.
#: Names as ``engine_identity.component_differences`` gives them (``key`` or ``key:sub``), per half.
OUTPUT_CHANGING: dict[str, dict[str, str]] = {
    "kw": {
        "schema": "the identity's own format changed, so nothing else in the record can be compared",
        "extractor": "another extractor writes other rows by design (the re-index always runs the baseline one)",
        "indexer": "the hand-bumped indexer version: a bump declares that the rows change",
        "data": "the digest of the bundled word lists and models the keyword stage reads",
        "gazetteer": "the place names the extractor recognises",
        "distributions:simplemma": "the lemma forms of keywords (R884)",
        "distributions:py3langid": "the deduced article language (R885)",
        "switches:lemma": "an operator switch that changes what a pass writes",
        "switches:segmentation": "an operator switch that changes what a pass writes",
        "switches:code_token_filter": "an operator switch that changes what a pass writes",
    },
    "www": {
        "schema": "the identity's own format changed, so nothing else in the record can be compared",
        "indexer": "the hand-bumped places-and-entities version: a bump declares that the rows change",
        "data": "the digest of the bundled data the places and entities stage reads",
    },
}

#: Engine components whose difference MAY leave the rows alone, so a sample decides (R1041). Each with what it can move.
SAMPLED: dict[str, dict[str, str]] = {
    "kw": {
        "python": "the interpreter version: string handling and regular expressions",
        "unicode": "the Unicode tables: case folding and word characters",
        "distributions:vaderSentiment": "English sentiment",
        "distributions:jieba": "Chinese word splitting",
        "distributions:janome": "Japanese word splitting",
        "distributions:pythainlp": "Thai word splitting",
        "distributions:spacy": "read only by the spaCy extractor, never by the baseline one",
    },
    "www": {
        "python": "the interpreter version: string handling and regular expressions",
        "unicode": "the Unicode tables: case folding and word characters",
    },
}

#: The columns the comparison leaves out, per table, each with its reason (R1056 (a)): row ids, write timestamps, and the values
#: the carry writes from THIS store rather than from the backup. Every other column of every table the re-index writes for a half
#: is compared, derived from the app's own schema (``tests/test_sample_check_row1085.py`` pins this list against the tables).
EXCLUDED: dict[str, dict[str, str]] = {
    "keyword_mentions": {
        "id": "row id",
        "article_id": "the article, matched by the comparison itself",
        "keyword_id": "row id of another table: compared as the keyword's normalized term instead",
        "created_at": "write timestamp",
        "observed_on": "written by the carry from the local article (merge._carry_derived_rows)",
        "country": "written by the carry from the local source (or the local article, when the source has none)",
        "city": "written by the carry from the local source",
        "language": "written by the carry from the local article",
        "source_id": "written by the carry from the local source",
        "extractor": "written by the carry as 'baseline', as a re-index writes it",
    },
    "article_mentioned_dates": {
        "id": "row id",
        "article_id": "the article, matched by the comparison itself",
        "created_at": "write timestamp",
    },
    "article_mentioned_places": {
        "id": "row id",
        "article_id": "the article, matched by the comparison itself",
        "created_at": "write timestamp",
    },
    "article_entities": {
        "id": "row id",
        "article_id": "the article, matched by the comparison itself",
        "created_at": "write timestamp",
    },
}

#: The ``articles`` columns ``index_article`` writes, and why each is or is not compared. Compared: ``True``.
ARTICLE_COLUMNS: dict[str, tuple[bool, str]] = {
    "sentiment_score": (True, "written by the keyword pass"),
    "sentiment_label": (True, "written by the keyword pass"),
    "language": (True, "the language resolution may clear a tag its own script refutes"),
    "detected_language": (True, "the language resolution may detect an untagged article"),
    "top_keyword_id": (False, "recomputed by the carry from the carried mentions and this store's hidden words"),
    "top_keyword_count": (False, "recomputed by the carry"),
    "top_keyword_tied_n": (False, "recomputed by the carry"),
    "keyword_indexed_at": (False, "write timestamp"),
    "updated_at": (False, "write timestamp"),
}

#: The tables each half's comparison reads (besides the article's own columns, which belong to the keyword half).
TABLES: dict[str, tuple[str, ...]] = {
    "kw": ("keyword_mentions", "article_mentioned_dates"),
    "www": ("article_mentioned_places", "article_entities"),
}

#: Tables the re-index also writes that are NOT compared, each with its reason (pinned by the same test).
NOT_COMPARED: dict[str, str] = {
    "keywords": "the vocabulary: each carried mention's keyword is resolved in THIS store by its term, as a re-index resolves it",
    "keyword_tags": "tags of a keyword row the vocabulary resolution creates, not of the article",
    "article_index_stamps": "the stamp, written by the carry with the sample mark",
    "article_www_stamps": "the stamp, written by the carry with the sample mark",
    "index_engines": "the engine record, written by the carry",
}

_LANG_SHAPE = re.compile(r"[a-z]{2,3}")


def language_key(language: str | None, detected: str | None) -> str:
    """The group an article is sampled in: its stored language, else its detected one, normalised; ``unknown`` for none, and
    ``other`` for a value that is not a plain language code (never copied from the backup into a report)."""
    from src.analytics.managed import normalize_lang

    known = (language or "").strip() or (detected or "").strip()
    code = normalize_lang(known) if known else ""
    if not code:
        return "unknown"
    return code if _LANG_SHAPE.fullmatch(code) else "other"


def judge(half: str, differing: Iterable[str]) -> str | None:
    """None when every differing component may be sampled; otherwise the first component that refuses, by name: one in
    :data:`OUTPUT_CHANGING`, or any component neither list names (``unnamed``). An empty difference refuses too: an engine with
    no named difference is either this one (carried the ordinary way) or one whose record could not be compared."""
    names = sorted(differing)
    if not names:
        return "no_difference_named"
    for name in names:
        if name in OUTPUT_CHANGING[half]:
            return name
        if name not in SAMPLED[half]:
            return "unnamed"
    return None


def compared_columns(table: str) -> list[str]:
    """Every column of the app's ``table`` but the ones :data:`EXCLUDED` names, in the schema's order."""
    from src.database.models import Base

    cols = [c.name for c in Base.metadata.tables[table].columns]
    return [c for c in cols if c not in EXCLUDED[table]]


def article_compared_columns() -> list[str]:
    return [c for c, (on, _why) in ARTICLE_COLUMNS.items() if on]


class SampleRefused(Exception):
    """A group cannot be judged: a column the comparison needs is missing from the backup, or the scratch pass failed."""


# --------------------------------------------------------------------------------------------------------------------------- #
#  The canonical rows of one article, read the same way from the backup and from the scratch pass
# --------------------------------------------------------------------------------------------------------------------------- #


def _num(v: Any) -> Any:
    # A float compared by its exact repr; a date or time column by its stored text (both sides are SQLite text).
    return repr(v) if isinstance(v, float) else v


def _rows(conn: Any, sql: str, params: tuple) -> list[tuple]:
    return sorted((tuple(_num(x) for x in r) for r in conn.execute(sql, params).fetchall()), key=repr)


def canonical(conn: Any, schema: str, aid: int, half: str, *, country_sql: Callable[[str, str, str], str],
              to_country: Callable[[Any], Any]) -> dict[str, Any]:
    """What ``index_article`` wrote for article ``aid`` in one half, in ``schema`` of ``conn`` (a DB-API connection): ids
    replaced by natural keys, the :data:`EXCLUDED` columns left out, countries in one form (``to_country``), each table's rows
    sorted. ``country_sql(table, column, alias)`` is the SQL a country column is read through (the staged copy's conversion for
    ``inc``, the column itself for the scratch file)."""
    out: dict[str, Any] = {}
    if half == "kw":
        cols = compared_columns("keyword_mentions")
        sel = ", ".join(f"m.{c}" for c in cols)
        out["keyword_mentions"] = _rows(
            conn,
            f"SELECT (SELECT k.normalized_term FROM {schema}.keywords k WHERE k.id = m.keyword_id), {sel}"  # noqa: S608  # nosec B608 # schema is "main" or "inc"; columns come from the app's own models
            f" FROM {schema}.keyword_mentions m WHERE m.article_id = ?",
            (aid,),
        )
        from src.timemap.datestore import _OWN_EXTRACTORS

        dcols = compared_columns("article_mentioned_dates")
        own = ",".join("?" * len(_OWN_EXTRACTORS))
        dsel = ", ".join(f"d.{c}" for c in dcols)
        # A re-index rewrites only its own candidate rows; a confirmed or rejected date, or another extractor's, stays as it is.
        out["article_mentioned_dates"] = _rows(
            conn,
            f"SELECT {dsel} FROM {schema}.article_mentioned_dates d WHERE d.article_id = ?"  # noqa: S608  # nosec B608 # as above
            f" AND d.status = 'candidate' AND d.extractor IN ({own})",
            (aid, *sorted(_OWN_EXTRACTORS)),
        )
        out["_kept_dates"] = sorted(
            (str(r[0]), str(r[1])) for r in conn.execute(
                f"SELECT d.mentioned_on, d.precision FROM {schema}.article_mentioned_dates d WHERE d.article_id = ?"  # noqa: S608  # nosec B608 # as above
                f" AND NOT (d.status = 'candidate' AND d.extractor IN ({own}))",
                (aid, *sorted(_OWN_EXTRACTORS)),
            ).fetchall()
        )
        acols = article_compared_columns()
        row = conn.execute(
            f"SELECT {', '.join('a.' + c for c in acols)} FROM {schema}.articles a WHERE a.id = ?",  # noqa: S608  # nosec B608 # as above
            (aid,),
        ).fetchone()
        out["articles"] = tuple(_num(x) for x in row) if row is not None else None
    else:
        pcols = [c for c in compared_columns("article_mentioned_places") if c != "country"]
        psel = ", ".join(f"p.{c}" for c in pcols)
        places = conn.execute(
            f"SELECT {psel}, {country_sql('article_mentioned_places', 'country', 'p')}"  # noqa: S608  # nosec B608 # as above
            f" FROM {schema}.article_mentioned_places p WHERE p.article_id = ?",
            (aid,),
        ).fetchall()
        out["article_mentioned_places"] = sorted(
            (tuple(_num(x) for x in r[:-1]) + (to_country(r[-1]),) for r in places), key=repr
        )
        ecols = compared_columns("article_entities")
        out["article_entities"] = _rows(
            conn,
            f"SELECT {', '.join('e.' + c for c in ecols)} FROM {schema}.article_entities e WHERE e.article_id = ?",  # noqa: S608  # nosec B608 # as above
            (aid,),
        )
    return out


def table_digest(rows: Any) -> bytes:
    """A table's canonical rows (as :func:`canonical` reads them and the scratch pass writes them), digested for an equality test."""
    return hashlib.sha256(repr(rows).encode("utf-8", "surrogatepass")).digest()


def differs(half: str, theirs: dict[str, Any], mine: dict[str, Any]) -> str | None:
    """None when the scratch pass wrote what the backup holds for this half; else the name of the first table that differs."""
    if half == "kw":
        kept = set(theirs.get("_kept_dates") or ())
        mine = {**mine, "article_mentioned_dates": [
            r for r in mine["article_mentioned_dates"] if (str(r[0]), str(r[1])) not in kept
        ]}
    for table in (*TABLES[half], *(("articles",) if half == "kw" else ())):
        if theirs.get(table) != mine.get(table):
            return table
    return None


# --------------------------------------------------------------------------------------------------------------------------- #
#  The scratch pass: index_article on a database held in memory
# --------------------------------------------------------------------------------------------------------------------------- #


class Scratch:
    """An in-memory database with the app's schema, where one article at a time is analysed by ``index_article`` and rolled
    back. Memory only (``temp_store=MEMORY`` too), so an encrypted store's text is never written to a file."""

    def __init__(self) -> None:
        from sqlalchemy import create_engine, event
        from sqlalchemy.pool import StaticPool

        from src.analytics.extract import get_extractor
        from src.database.models import Base

        self.engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}, future=True, hide_parameters=True,
        )

        def _memory(dbapi_connection: Any, _record: Any) -> None:
            cur = dbapi_connection.cursor()
            cur.execute("PRAGMA temp_store=MEMORY")
            cur.close()

        event.listen(self.engine, "connect", _memory)
        Base.metadata.create_all(self.engine)
        with self.engine.connect() as c:
            raw = c.connection.dbapi_connection
            assert raw is not None
            self.columns = {
                t: [r[1] for r in raw.execute(f'PRAGMA main.table_info("{t}")')]  # noqa: S608  # nosec B608 # the app's own table names
                for t in ("articles", "sources")
            }
        self.extractor = get_extractor("baseline")

    def close(self) -> None:
        self.engine.dispose()

    def analyse(self, article: dict[str, Any], source: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Insert ``source`` and ``article`` (raw column values, countries already lowercase alpha-2), run ``index_article`` as the
        re-index does, read both halves' canonical rows, roll everything back."""
        from sqlalchemy.orm import Session

        from src.analytics.store import index_article
        from src.database.country_form import CountryCode, writing_in
        from src.database.models import Article

        to_country = CountryCode().process_result_value
        with writing_in("alpha2"), Session(self.engine, future=True) as s:
            try:
                for table, row in (("sources", source), ("articles", article)):
                    cols = list(filter(row.__contains__, self.columns[table]))
                    raw = s.connection().connection.dbapi_connection
                    assert raw is not None
                    raw.execute(
                        f"INSERT INTO main.{table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",  # noqa: S608  # nosec B608 # the app's own table and column names
                        tuple(row[c] for c in cols),
                    )
                art = s.get(Article, int(article["id"]))
                if art is None:
                    raise SampleRefused("scratch_insert")
                index_article(s, art, extractor=self.extractor, commit=False)
                s.flush()
                raw = s.connection().connection.dbapi_connection
                assert raw is not None
                return {
                    half: canonical(raw, "main", int(article["id"]), half,
                                    country_sql=lambda _t, col, alias: f"{alias}.{col}",
                                    to_country=lambda v: to_country(v, None))
                    for half in HALVES
                }
            finally:
                s.rollback()


# --------------------------------------------------------------------------------------------------------------------------- #
#  The plan: which foreign engines may be sampled, the groups, the verdicts
# --------------------------------------------------------------------------------------------------------------------------- #


def _reservoir(groups: dict[tuple[str, str], dict], key: tuple[str, str], aid: int, rng: secrets.SystemRandom) -> None:
    g = groups[key]
    g["articles"] += 1
    ids = g["ids"]
    if len(ids) < SAMPLE_PER_GROUP:
        ids.append(aid)
    else:
        j = rng.randrange(g["articles"])
        if j < SAMPLE_PER_GROUP:
            ids[j] = aid


def draw_groups(rows: Iterator[tuple[str, int, str | None, str | None]], rng: secrets.SystemRandom | None = None
                ) -> tuple[dict[tuple[str, str], dict], int]:
    """``(engine, article_id, language, detected_language)`` rows into groups keyed ``(engine, language_key)``, each
    ``{"articles": M, "ids": [a uniform random sample of min(SAMPLE_PER_GROUP, M)]}`` (reservoir sampling, one pass). At most
    :data:`MAX_GROUPS` groups; the second value counts the articles of groups past the cap (re-indexed)."""
    return draw_keyed(((engine, aid, language_key(lang, detected)) for engine, aid, lang, detected in rows), rng)


def draw_keyed(rows: Iterator[tuple[str, int, str]], rng: secrets.SystemRandom | None = None) -> tuple[dict[tuple[str, str], dict], int]:
    """:func:`draw_groups` over ``(engine, article_id, language_key)`` rows whose group key is already computed. The caller passes
    each article once (the merge draws from its carry plan, keyed by article id)."""
    rng = rng or secrets.SystemRandom()
    groups: dict[tuple[str, str], dict] = {}
    over = 0
    for engine, aid, lang_key in rows:
        key = (engine, lang_key)
        if key not in groups:
            if len(groups) >= MAX_GROUPS:
                over += 1
                continue
            groups[key] = {"articles": 0, "ids": []}
        _reservoir(groups, key, int(aid), rng)
    return groups, over


def run_groups(groups: dict[tuple[str, str], dict], half: str, check: Callable[[int], str | None],
               cache: dict[int, Any] | None = None) -> list[dict]:
    """Judge each group by its sample: ``check(article_id)`` is None for a match, else a short reason. The first difference ends
    the group (it is refused). Returns one report entry per group; ``passed`` says whether it carries."""
    out = []
    for (engine, lang), g in sorted(groups.items()):
        t0 = time.monotonic()
        entry: dict[str, Any] = {"half": half, "engine": engine, "language": lang, "articles": g["articles"],
                                 "sampled": 0, "passed": False}
        reason = None
        for aid in g["ids"]:
            entry["sampled"] += 1
            reason = check(aid)
            if reason is not None:
                break
        entry["passed"] = reason is None and entry["sampled"] == len(g["ids"]) and entry["sampled"] > 0
        if reason is not None:
            entry["reason"] = reason
        entry["seconds"] = round(time.monotonic() - t0, 3)
        out.append(entry)
    return out
