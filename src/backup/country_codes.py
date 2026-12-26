"""The ONE registry of country-bearing columns, and the restore-path normaliser.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY THIS EXISTS (Q310 = a, gate row K). The restore merge keys on the VALUE, not on
an id: ``_merge_sources`` adopts ``country`` as an adoptable column and
``_merge_statistics`` joins ``COALESCE(t.country,'') = COALESCE(i.country,'')``. An
old backup's ``fr`` and a migrated ``FRA`` are unequal strings, so an unnormalised
restore across the alpha-2 -> alpha-3 move (Q301 = c, storage half in 0.5) would
DUPLICATE every affected row instead of deduplicating it. The fix is to normalise the
INCOMING staged copy to the store's canonical form BEFORE any of those joins run.

TWO CONSUMERS, ONE REGISTRY. :func:`normalise_staged_country_codes` (the merge step)
and the duplicate-key scan diagnostic both read :data:`COUNTRY_COLUMNS`. A second copy
is how two surfaces come to disagree about one quantity -- the same principle S04-13's
own ruling (Q1012 = a) was built on, one subsystem over.

WHAT IT REFUSES TO DO, and why each refusal is the safe direction:

* **An unrecognised value is left EXACTLY as it is.** ``to_iso2``/``to_iso3`` fail
  closed and answer ``None`` for junk, for a statistical aggregate (``WLD``, ``HIC``,
  ``EUU``) and for the app's own non-ISO jurisdictions (``uk``, ``int``) -- measured,
  not assumed. Writing that ``None`` back would DELETE the operator's data to make a
  code table happy. Unchanged loses nothing, and the scan reports the value so a human
  can see it.
* **NULL stays NULL.** An absent country is a gap; inventing a value for it is the
  fabrication this project refuses everywhere else.
* **A collision is REPORTED, never fatal.** Several of these columns sit inside UNIQUE
  constraints (``ix_lawdoc_jurisdiction_url``), so converting ``fr`` and ``FRA`` to one
  form can collide two rows that the incoming corpus itself held separately. Each
  per-value UPDATE runs in its own SAVEPOINT: a collision rolls back that one value and
  is published under ``collisions``, leaving every other value converted. Aborting the
  whole restore over a duplicate inside somebody else's corpus would strand them.

WHAT IS EXEMPT, and why it is not an oversight (see :data:`COUNTRY_COLUMNS_EXEMPT`).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from typing import Literal

from src.backup.staged_key import _DEFINITION_UNKNOWN_KIND, StagedSchemaRefused
from src.catalog.countries import to_iso2, to_iso3
from src.monitoring import sentence
from src.monitoring.secret_scrub import record_text

#: The form a store is MIGRATED to and a NEW store is created in (Q301 = c, brief ``S05-02``): alpha-3, flipped
#: 2026-10-16 (0.5 row B, PR B1). It is the TARGET, not the answer to "what form is THIS store in?": a store that
#: predates the flip is still alpha-2 until ``open-omniscience migrate-countries`` has run, and a restore must follow the
#: store it is merging INTO, never the constant, or it would write the other form into a corpus that holds this one and
#: land every value-keyed join as a duplicate. That question is answered by :func:`store_form_of` (the marker in the
#: working copy, read in ONE place), and :func:`_converter` takes the form it is handed. Both converters accept EITHER
#: input form and fail closed, so the normaliser stays direction-agnostic.
CANONICAL_COUNTRY_FORM: Literal["alpha2", "alpha3"] = "alpha3"

#: table -> the columns on it that hold a country (or country-like) code, for the
#: tables the merge actually COPIES. A table nothing copies cannot contribute a
#: duplicate to the local corpus, so normalising it would be work with no subject --
#: but promoting such a table to a merge handler must bring it here. Enforced against
#: the live model metadata, never against this list's own good intentions, by
#: ``tests/test_country_code_normaliser.py``'s
#: ``test_every_country_bearing_column_of_a_MERGED_table_is_registered_or_exempt``.
COUNTRY_COLUMNS: dict[str, tuple[str, ...]] = {
    "sources": ("country",),
    "source_metadata": ("country",),
    "articles": ("country",),
    "external_sources": ("country",),
    "keyword_mentions": ("country",),
    # Both columns, and `jurisdiction` is the one the brief names explicitly. In 0.4
    # every shipped jurisdiction value normalises to itself (`fr` -> `fr`) or is
    # refused by the converter and left alone (`uk`, `eu`, `int` -- measured), so this
    # entry is a no-op today and live the moment the target flips.
    "law_documents": ("jurisdiction", "country"),
    # 2026-09-30, R71 (b): a Place's own country column (the gazetteer's alpha-2). The keys
    # are OSM object ids, so it can never collide two rows, but it must reach the store in the
    # store's form so a carried place and a locally materialised one compare like with like.
    "places": ("country",),
    # 2026-10-15, row B1: the derived-row carry (src/backup/merge.py, `_carry_derived_rows`) copies a certified
    # article's mentioned places straight from the staged table, so the column now reaches the store from a
    # backup. It was exempt while "no handler copies it" was true; the carry made that false, and a carried
    # place read back through the column type would otherwise differ from the one a re-index writes.
    "article_mentioned_places": ("country",),
}

#: The country-bearing columns deliberately NOT normalised, each with the reason.
#: Both are the PUBLISHER's vocabulary replayed verbatim into an external contract,
#: which Q311 rules stays as it is; both also sit inside a UNIQUE constraint, so
#: rewriting them would change a key rather than a display value.
COUNTRY_COLUMNS_EXEMPT: dict[str, str] = {
    "stat_figures.ref_area": (
        "the area code AS PUBLISHED by the statistics agency, stored alpha-3 by "
        "convention (src/api/governments.py reads it back in that form) and part of "
        "uq_stat_figure_vintage -- normalising it to alpha-2 would corrupt the "
        "Governments surface and split one observation's vintages in two"
    ),
    "stat_subscriptions.country": (
        "the World Bank API's own `country` PARAMETER, replayed verbatim on the next "
        "fetch and carrying non-codes such as the literal 'all' "
        "(src/api/governments.py:614); it is part of uq_stat_subscription, so "
        "rewriting it would make a re-subscribe duplicate instead of dedupe (Q311: "
        "external contracts stay alpha-2 behind converters). EXEMPT FROM THE REWRITE, "
        "NOT FROM THE PROBLEM: the value arrives through a free-text box that folds "
        "neither case nor form, so `_merge_statistics`' subscription key compares it "
        "case-insensitively -- the comparison is merge.py's own business and rewrites "
        "nothing the World Bank will ever be sent"
    ),
    "conflict_events.country": (
        "UCDP's own country NAME for the event, as published in the release file (row 1149): a "
        "name, never a code, kept verbatim beside the dataset version it came from; the event's "
        "country code is `conflict_events.iso2`, which is always alpha-2 by its name and derived "
        "from the Gleditsch-Ward number, never rewritten by a restore"
    ),
    "conflict_events.country_gw": (
        "the Gleditsch-Ward state NUMBER UCDP publishes (row 1149), not an ISO code: rewriting it "
        "would turn a number from the release into something the release never said"
    ),
    "places.country_alpha3": (
        "alpha-3 BY DESIGN (Q312 = a: a Place carries both forms from birth, for the alpha-3 "
        "display surfaces); normalising it toward the store's alpha-2 would overwrite the very "
        "form the column exists to hold. It is derived from `country` and never a join key"
    ),
}


def store_form_of(con: sqlite3.Connection, schema: str = "main") -> Literal["alpha2", "alpha3"]:
    """The country form of the database in ``schema`` of ``con`` (the working copy: ``main``) -- the ONE read of it.

    A restore normalises the incoming copy toward THIS, so the answer is a fact about the file being merged into
    (``src/database/country_form.py``: absent marker = alpha-2, which is every store that predates it)."""
    from src.database.country_form import read_form_in

    return read_form_in(con, schema)


def _converter(form: Literal["alpha2", "alpha3"] | None = None) -> Callable[[str | None], str | None]:
    """The single decision between the two converters.

    Both accept EITHER input form and both fail closed, which is what makes the normaliser direction-agnostic rather than
    a one-way alpha-2 -> alpha-3 migration. ``form`` is the form of the store being written to; absent, the target
    form new stores are created in (:data:`CANONICAL_COUNTRY_FORM`)."""
    return to_iso3 if (form or CANONICAL_COUNTRY_FORM) == "alpha3" else to_iso2


def canonical_country(value: str | None, form: Literal["alpha2", "alpha3"] | None = None) -> str | None:
    """The canonical form of ``value`` in ``form``, or ``None`` when it is not a country code.

    ``None`` here means "this module has nothing to say about that value" -- it is
    never written back. Callers leave such a value exactly as they found it.
    """
    return _converter(form)(value)


#: What reads as a CODE in a law document's ``jurisdiction``: two or three ASCII letters (``fr``, ``FRA``, ``uk``, ``eu``, ``int``), the shapes
#: the wire converts. Anything else is a word the operator typed (``france``, ``georgia``, ``congo``) or a sub-national code (``us-ca``) and is
#: never guessed into a code: the country-name index chooses between a country and a US state, and between the two Congos.
LAW_JURISDICTION_CODE = re.compile(r"[A-Za-z]{2,3}")


def law_jurisdiction_key(value: str | None) -> str | None:
    """The spelling two ``law_documents.jurisdiction`` values are COMPARED in: the catalogue's own form for a code (``FRA``, ``fra``
    and ``fr`` are ``fr``; ``GBR``, ``gb`` and ``uk`` are ``uk``; ``EUU`` is ``eu``), the string exactly as stored for anything else.

    The restore matches a document by (jurisdiction, url). The staged copy is converted toward the store's form first (``normalise_staged_country_codes``),
    but that conversion is ``to_iso2``/``to_iso3``, which refuses the app's own codes (``uk``, ``eu``, ``int``) and which a store written by an older
    route did not apply to what an operator typed, so two spellings of one jurisdiction stayed two strings to the match and a restore added a second
    row. Both sides of the match are read through this, so it does not matter which spelling either side holds. It names a KEY, not a stored form:
    nothing is rewritten with it.

    ``None`` stays ``None``: an absent jurisdiction matches nothing, as ``=`` never matched it."""
    if isinstance(value, str) and LAW_JURISDICTION_CODE.fullmatch(value):
        from src.law.catalog import law_jurisdiction

        return law_jurisdiction(value.lower())
    return value


def _table_exists(con: sqlite3.Connection, schema: str, table: str) -> bool:
    row = con.execute(
        f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=? LIMIT 1",  # noqa: S608  # nosec B608 # `schema` is a module-internal literal alias ("inc"/"main"), never input
        (table,),
    ).fetchone()
    return row is not None


def _columns_of(con: sqlite3.Connection, schema: str, table: str) -> set[str]:
    return {
        r[1]
        for r in con.execute(f'PRAGMA {schema}.table_info("{table}")').fetchall()  # noqa: S608  # nosec B608 # `schema` is a module-internal literal; `table` comes from COUNTRY_COLUMNS, a fixed map
    }


def _live_corpus_in_target_form(con: sqlite3.Connection, form: Literal["alpha2", "alpha3"] | None = None) -> dict:
    """Read-only: does the LIVE corpus already store the form this normaliser targets?

    Answers with counts, never a verdict. ``off_form`` is the number of distinct stored
    spellings in ``main`` that the converter WOULD rewrite -- so 0 means the live corpus
    is already in the target form and a restore cannot create a form mismatch, and any
    other number is the size of the gap. Values the converter refuses are not counted
    either way: they have no canonical form, so they are not evidence about which form
    the corpus uses.
    """
    form = form or store_form_of(con)
    off: dict[str, list[str]] = {}
    checked = 0
    for table in sorted(COUNTRY_COLUMNS):
        if not _table_exists(con, "main", table):
            continue
        present = _columns_of(con, "main", table)
        for column in COUNTRY_COLUMNS[table]:
            if column not in present:
                continue
            checked += 1
            try:
                rows = con.execute(
                    f'SELECT DISTINCT "{column}" FROM main."{table}" '  # noqa: S608  # nosec B608 # identifiers from the fixed COUNTRY_COLUMNS map
                    f'WHERE "{column}" IS NOT NULL AND "{column}" <> \'\''
                ).fetchall()
            except Exception:  # noqa: BLE001 - a read-only measurement never fails a restore
                continue
            for (value,) in rows:
                target = canonical_country(value, form)
                if target is not None and target != value:
                    off.setdefault(f"{table}.{column}", []).append(str(value))
    out: dict = {
        "columns_checked": checked,
        "off_form": sum(len(v) for v in off.values()),
        "method": (
            "distinct stored spellings in the LIVE corpus that this normaliser would "
            f"rewrite to {form}. 0 = the live corpus is already in "
            "the target form. Codes with no canonical form are not counted: they say "
            "nothing about which form the corpus uses"
        ),
    }
    if off:
        out["spellings"] = {k: sorted(set(v)) for k, v in sorted(off.items())}
        out["caveat"] = (
            f"the store says it is in {form}, but still holds values of the other form, so a restore normalised "
            "toward that form can miss a value-keyed join and land a duplicate. This is the ordering S05-02 owns: "
            "the marker flips only inside the last transaction of `open-omniscience migrate-countries`, after it "
            "verified nothing was left to convert, so a store in this state was not migrated by it"
        )
    return out


#: A damaged value longer than this many bytes is spelled by its beginning and a hash: a country is a few letters, and a spelling is
#: up to four times as long as its bytes.
_SPELLED_BYTES = 64


def _spelled(raw: bytes, *, every_byte: bool = False) -> str:
    """Readable text for a value that is not text: each byte that is no text written out (``f\\xff``), or every byte."""
    head = raw[:_SPELLED_BYTES]
    text = "".join(f"\\x{b:02x}" for b in head) if every_byte else head.decode("utf-8", "backslashreplace")
    return text if len(raw) <= _SPELLED_BYTES else f"{text}...{hashlib.sha256(raw).hexdigest()[:16]}"


def _distinct_spellings(con: sqlite3.Connection, schema: str, table: str, column: str) -> list[tuple[str, str, bytes | None]]:
    """``(spelling, SQL for the stored value, its bytes)`` of every distinct value of the column but NULL and the empty one.

    Read as BYTES (row 1369): a value that is not UTF-8 text raises where the driver decodes it, and stopped the whole import. A value
    that is text has ``?`` and no bytes, as before. A damaged one is spelled with each byte that is not text written out (``f\\xff``), so
    that two damaged values stay two (:func:`_spelled`); a value stored as a blob is spelled the same way. ``COLLATE BINARY``: a file
    that declares the column NOCASE would name one of two damaged values and leave the other as it is."""
    out: list[tuple[str, str, bytes | None]] = []
    for kind, raw in con.execute(
        f'SELECT typeof(v), CAST(v AS BLOB) FROM (SELECT DISTINCT "{column}" COLLATE BINARY AS v FROM {schema}."{table}" '  # noqa: S608  # nosec B608 # both identifiers come from COUNTRY_COLUMNS (or its in-memory copy's fixed name), and `schema` is a module-internal literal
        f'WHERE "{column}" IS NOT NULL AND "{column}" <> \'\')'
    ).fetchall():
        try:
            if kind != "blob":
                out.append((raw.decode("utf-8"), "?", None))
                continue
        except UnicodeDecodeError:
            pass
        out.append((_spelled(raw), "?" if kind == "blob" else "CAST(? AS TEXT)", raw))
    return out


def _convert_row_by_row(
    con: sqlite3.Connection, schema: str, table: str, column: str, value: str | bytes, target: str, stored: str = "?"
) -> tuple[int, list[str]]:
    """Retry one spelling row at a time after the bulk UPDATE hit a constraint.

    The rare path, and the reason it exists: SQLite's default ON CONFLICT ABORT undoes
    the ENTIRE statement, so one colliding pair silently reverts every other row that
    happened to share that spelling -- including rows with no conflict of their own.
    Those rows then miss their own value-keyed join downstream and land as duplicates,
    which is the exact failure this whole module exists to prevent.

    Each row gets its OWN savepoint, so a row that genuinely cannot be converted is
    rolled back alone. Returns (rows converted, the distinct collision reasons), and the
    reasons are what the caller reports -- a collision is never swallowed.
    """
    ids = [
        r[0]
        for r in con.execute(
            f'SELECT rowid FROM {schema}."{table}" WHERE "{column}" = {stored}',  # noqa: S608  # nosec B608 # identifiers from the fixed COUNTRY_COLUMNS map; `stored` is one of two literals; the VALUE is bound
            (value,),
        ).fetchall()
    ]
    done = 0
    reasons: list[str] = []
    for rid in ids:
        con.execute("SAVEPOINT oo_country_norm_row")
        try:
            con.execute(
                f'UPDATE {schema}."{table}" SET "{column}" = ? WHERE rowid = ?',  # noqa: S608  # nosec B608 # identifiers from the fixed COUNTRY_COLUMNS map; the VALUES are bound
                (target, rid),
            )
        except Exception as exc:  # noqa: BLE001 - one row's collision is not the restore's
            con.execute("ROLLBACK TO oo_country_norm_row")
            con.execute("RELEASE oo_country_norm_row")
            said = record_text(exc)
            if said not in reasons:
                reasons.append(said)
            continue
        con.execute("RELEASE oo_country_norm_row")
        done += 1
    return done, reasons


def alternate_country_keys(table: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The keys of an alternate's ``identity`` and ``fields`` JSON that hold a country code, for the table it is about.

    Derived from the two registries that already say it (``ALTERNATE_SPECS``: what a swap shows and how a law item is
    identified; :data:`COUNTRY_COLUMNS`: which columns hold a country), so a third list cannot disagree with them."""
    from src.backup.provenance import ALTERNATE_SPECS

    spec = ALTERNATE_SPECS.get(table)
    if spec is None:
        return (), ()
    fields = tuple(c for c in COUNTRY_COLUMNS.get(table, ()) if c in spec["shown"] or c in spec["differs"])
    # A law item is identified by (jurisdiction, document url, revision hash, model): the jurisdiction is the value of
    # ``law_documents.jurisdiction`` at the moment the difference was captured.
    return (("jurisdiction",) if spec["scope"] == "law" else ()), fields


def _law_document_holds(
    con: sqlite3.Connection, schema: str, jurisdiction: str, url: object, table: str = "law_documents"
) -> bool:
    """Whether ``schema.table`` (the law documents, or their converted copy) holds a document spelled exactly ``jurisdiction`` at ``url``
    (the caller has checked that the table and its two columns exist)."""
    if not isinstance(url, str):
        return False
    return (
        con.execute(
            f'SELECT 1 FROM {schema}."{table}" WHERE jurisdiction = ? AND url = ? LIMIT 1',  # noqa: S608  # nosec B608 # `schema` and `table` are module-internal literals; the values are bound
            (jurisdiction, url),
        ).fetchone()
        is not None
    )


def convert_alternate_countries(
    con: sqlite3.Connection, *, schema: str, form: Literal["alpha2", "alpha3"], keep_with_unconverted_document: bool = False,
    before_write: Callable[[], None] | None = None, table: str = "metadata_alternates", law_table: str = "law_documents",
) -> dict:
    """Write the country codes inside ``metadata_alternates`` identities and field sets in ``form``.

    An alternate records the values of a row (``fields``) and the natural identity of the item it differs from
    (``identity``) as JSON text, so a code inside it is NOT a column and no column rewrite reaches it. Left in the old
    form, a captured ``fr`` swaps back into an alpha-3 store as ``fr``, a law identity stops matching its document ("the row
    is gone"), and a restore of the same backup records the difference a second time. The same walk serves the migration
    (``schema="main"``, in its last transaction) and the restore (the staged copy, toward the store it merges into).

    The JSON is edited by SQLite (``json_set``), so it comes out minified the way ``json_object`` writes it and stays
    byte-comparable with what a capture writes. A value with no ISO meaning stays as it is; a row whose JSON is not valid is
    left untouched and counted. Idempotent.

    ``keep_with_unconverted_document`` (the restore passes it for the staged copy; the migration does not): a law identity follows its
    document. The column conversion leaves a document in the spelling it was stored in where it collides with the same document under the
    store's own spelling (a backup holding ``gbr`` and ``gb`` of one url, in an alpha-2 store: the two rows would become one key), and an
    identity that named that row would, converted alone, name its sibling instead: the alternate would then be placed on, and later shown
    against, the other row. So an identity whose exact spelling and document url the staged copy still holds is left as recorded, and
    counted under ``kept_with_document`` (the key is absent when none was).

    ``table`` and ``law_table`` name the two tables in ``schema`` (row 439: the restore converts in-memory copies of them, so the staged
    file is never written)."""
    out: dict = {"converted": 0, "left_unreadable": 0, "left_as_stored": {}}
    alternates = table
    if not _table_exists(con, schema, alternates):
        return out
    present = _columns_of(con, schema, alternates)
    if not {"id", "table_name", "identity", "fields"} <= present:
        return out
    # Asked once: the table and its columns can be missing from an old backup, which then simply has no document to follow.
    follow_documents = keep_with_unconverted_document and {"jurisdiction", "url"} <= _columns_of(con, schema, law_table)
    kept = 0
    from src.backup.provenance import ALTERNATE_SPECS

    for table in sorted(ALTERNATE_SPECS):
        ident_keys, field_keys = alternate_country_keys(table)
        for column, keys in (("identity", ident_keys), ("fields", field_keys)):
            for key in keys:
                path = f"$.{key}"
                rows = con.execute(
                    f'SELECT id, "{column}" FROM {schema}."{alternates}" '  # noqa: S608  # nosec B608 # `schema` and `alternates` are module-internal literals; `column` is one of two literals
                    f'WHERE table_name = ? AND CASE WHEN json_valid("{column}") THEN json_type("{column}", ?) END = \'text\'',
                    (table, path),
                ).fetchall()
                for rid, raw in rows:
                    try:
                        parsed = json.loads(raw)
                        value = parsed.get(key)
                    except (TypeError, ValueError, AttributeError):
                        out["left_unreadable"] += 1
                        continue
                    if not isinstance(value, str):
                        continue
                    target = canonical_country(value, form)
                    if target is None:
                        seen = out["left_as_stored"].setdefault(f"{table}.{column}.{key}", {})
                        seen[value] = seen.get(value, 0) + 1
                        continue
                    if target == value:
                        continue
                    if (
                        follow_documents
                        and column == "identity"  # a law identity's jurisdiction is the only identity key that holds a code
                        and _law_document_holds(con, schema, value, parsed.get("document_url"), law_table)
                    ):
                        kept += 1
                        continue  # its document kept this spelling (see above): the identity stays with it
                    if before_write is not None:
                        before_write()
                    con.execute(
                        f'UPDATE {schema}."{alternates}" SET "{column}" = json_set("{column}", ?, ?) WHERE id = ?',  # noqa: S608  # nosec B608 # as above; the path, the value and the id are bound
                        (path, target, rid),
                    )
                    out["converted"] += 1
    bad = con.execute(
        f'SELECT COUNT(*) FROM {schema}."{alternates}" WHERE NOT json_valid(identity) OR NOT json_valid(fields)'  # noqa: S608  # nosec B608 # `schema` and `alternates` are module-internal literals
    ).fetchone()[0]
    out["left_unreadable"] += int(bad)
    if kept:
        out["kept_with_document"] = kept
    return out


def _convert_spellings(
    con: sqlite3.Connection, schema: str, table: str, column: str, form: Literal["alpha2", "alpha3"], *, key: str,
    before_write: Callable[[], None] | None, converted: dict[str, int], refused: dict[str, list[str]], collisions: list[dict],
    unreadable: dict[str, list[str]],
) -> None:
    """Convert every spelling of ``schema.table.column`` to ``form``, in place, reporting under ``key``.

    The one conversion algorithm, shared by the staged copy's in-place pass (:func:`normalise_staged_country_codes`) and the
    restore's in-memory copy of a table that can collide (:func:`plan_staged_country_codes`), so the two cannot answer
    differently: a bulk UPDATE per spelling, and row by row when it hits a unique constraint."""
    # DISTINCT over the column, not a walk over the rows: every one of these
    # columns carries an index, and a corpus with a million articles still has
    # at most a couple of hundred distinct country codes. The work is bounded
    # by the CODE SET, never by the corpus.
    rows: int | None = None
    for value, stored, raw in _distinct_spellings(con, schema, table, column):
        target = canonical_country(value, form)
        if raw is not None:
            target = target or value  # written as readable text: left as it is, no later step could read the row
        if target is None:
            # The converter refused it: an aggregate, a non-ISO jurisdiction,
            # or junk. LEFT EXACTLY AS IT IS -- see the module docstring.
            refused.setdefault(key, []).append(str(value))
            continue
        if raw is None and target == value:
            continue  # already canonical: the common case in 0.4
        # ONE statement for the whole spelling: the fast, overwhelmingly common
        # path, bounded by the code set rather than the corpus.
        if before_write is not None:
            before_write()  # R834: the staged copy's integrity walk has its verdict before anything writes it
        con.execute("SAVEPOINT oo_country_norm")
        try:
            cur = con.execute(
                f'UPDATE {schema}."{table}" SET "{column}" = ? '  # noqa: S608  # nosec B608 # identifiers from the fixed COUNTRY_COLUMNS map; the VALUES are bound
                f'WHERE "{column}" = {stored}',
                (target, value if raw is None else raw),
            )
        except Exception as exc:  # noqa: BLE001 - a collision must not abort a restore
            con.execute("ROLLBACK TO oo_country_norm")
            con.execute("RELEASE oo_country_norm")
            # AND THEN ROW BY ROW, because SQLite's default ABORT undoes the
            # WHOLE statement, not the offending row. Measured: with rows A and
            # B colliding at one url and an unrelated row C sharing A's
            # spelling at another, the bulk rollback left C unconverted -- and
            # C then failed its own value-keyed join and landed as a DUPLICATE
            # document. A collision must cost exactly the rows that collide.
            n_rows, row_collisions = _convert_row_by_row(con, schema, table, column, value if raw is None else raw, target, stored)
            if raw is not None:
                # A damaged value must not stay: its rows that collide are written byte by byte, and numbered where a row has that too.
                written = [target] if n_rows else []
                plain = _spelled(raw, every_byte=True)
                # One number more than the table has rows: one of them is free, unless the file has a rule of its own that refuses them all.
                if rows is None:
                    rows = int(con.execute(f'SELECT count(*) FROM {schema}."{table}"').fetchone()[0])  # noqa: S608  # nosec B608 # identifiers from the fixed COUNTRY_COLUMNS map
                left = row_collisions
                for n in range(1, rows + 3):
                    if not left:
                        break
                    spelling = plain if n == 1 else f"{plain}~{n}"
                    n_more, left = _convert_row_by_row(con, schema, table, column, raw, spelling, stored)
                    n_rows += n_more
                    if n_more:
                        written.append(spelling)
                if left:
                    raise StagedSchemaRefused(_DEFINITION_UNKNOWN_KIND) from None
                unreadable.setdefault(key, []).extend(written)
                target = written[-1] if written else target
            converted[key] = converted.get(key, 0) + n_rows
            for reason in row_collisions or [record_text(exc)]:
                collisions.append({"column": key, "from": str(value), "to": target, "reason": reason})
            continue
        con.execute("RELEASE oo_country_norm")
        if raw is not None:
            unreadable.setdefault(key, []).append(target)
        converted[key] = converted.get(key, 0) + int(cur.rowcount or 0)


def normalise_staged_country_codes(
    con: sqlite3.Connection, *, schema: str = "inc", before_write: Callable[[], None] | None = None
) -> dict:
    """Normalise every registered country column of the ATTACHED staged corpus.

    Runs as the FIRST merge step, before any handler joins on one of these values.
    Writes only to ``schema`` (the disposable staged copy), never to the working copy
    and never to the live corpus.

    NO ``should_stop`` PARAMETER, deliberately: the merge wraps every step in
    ``_step_watch``, whose VDBE progress handler interrupts the running statement and
    raises -- the same stop mechanism every other step relies on. A second stop channel
    that no caller passes would be a control nothing exercises.

    Returns a report block: what was converted, what was left alone because the
    converter refused it, what collided with a unique constraint, and (under
    ``alternates``) which carried law identities stayed with a document that kept its
    spelling. Every one of the four is a fact a reader needs -- "nothing changed" and "we could not change it"
    are different answers, and only a report tells them apart.
    """
    converted: dict[str, int] = {}
    refused: dict[str, list[str]] = {}
    collisions: list[dict] = []
    unreadable: dict[str, list[str]] = {}
    scanned = 0
    form = store_form_of(con)  # the store being merged INTO decides; read once, used for the arithmetic AND every sentence about it

    for table in sorted(COUNTRY_COLUMNS):
        if not _table_exists(con, schema, table):
            continue  # an older artifact predating the table; nothing to normalise
        present = _columns_of(con, schema, table)
        for column in COUNTRY_COLUMNS[table]:
            if column not in present:
                continue  # an older artifact predating the column
            scanned += 1
            _convert_spellings(
                con, schema, table, column, form, key=f"{table}.{column}", before_write=before_write,
                converted=converted, refused=refused, collisions=collisions, unreadable=unreadable,
            )

    alternates = convert_alternate_countries(
        con, schema=schema, form=form, keep_with_unconverted_document=True, before_write=before_write
    )

    return _conversion_report(
        con, form, scanned, alternates, converted, refused, collisions, unreadable,
    )


#: Row 439: the temp objects the restore leaves on the merge connection when it converts WITHOUT writing the staged copy.
#: ``oo_country_plan`` names, per ``table.column`` that has anything to convert, how its converted value is read (``map``: one
#: spelling at a time through ``oo_country_map``; ``copy``: per row, from an in-memory copy of the table's key columns, for a
#: table whose conversion can collide on a unique index). :func:`staged_country_sql` turns that into the SQL a copy step reads.
_PLAN = "oo_country_plan"
_MAP = "oo_country_map"
_ALTERNATES_COPY = "oo_country_alternates"
_SQL_ALIAS = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _copy_name(table: str) -> str:
    """The in-memory copy of ``table``'s key columns (``table`` is a key of :data:`COUNTRY_COLUMNS`)."""
    return f"oo_country_{table}"


class StagedKeysDiffer(ValueError):
    """The staged file's unique keys over a country column are not the ones this version makes (row 439)."""


#: The restore's words for :class:`StagedKeysDiffer`: fixed, naming no column or index of the file (a backup's text).
STAGED_KEYS_DIFFER = (
    "the backup's country-code columns are not keyed the way this version keys them, so the backup was not merged; "
    "your corpus was not changed"
)


def _app_unique_sets(table: str) -> list[tuple[str, ...]]:
    """The unique keys THIS VERSION declares on ``table`` (constraints and unique indexes, from the app's own models), as column
    tuples. The plan builds its copies from these fixed names, never from the staged file's catalogue."""
    from sqlalchemy import UniqueConstraint

    from src.database.models import Base

    tbl = Base.metadata.tables.get(table)
    if tbl is None:
        return []
    out = [tuple(c.name for c in u.columns) for u in tbl.constraints if isinstance(u, UniqueConstraint)]
    out += [tuple(c.name for c in ix.columns) for ix in tbl.indexes if ix.unique]
    return sorted(set(out))


def _staged_unique_sets(con: sqlite3.Connection, schema: str, table: str) -> list[tuple[object, ...]]:
    """The staged file's unique keys on ``table``, read through the table-valued pragmas with every name BOUND, so no name from the
    file's catalogue is ever part of SQL text. Names are case-folded as SQLite folds them; a column over an expression reads as
    None and a partial index carries a ``("partial",)`` marker, so either one differs from every key the app declares and the file
    is refused, never copied as text. A key column compared under any collation but BINARY (declared on the column or on the
    index) carries a ``("collation",)`` marker for the same reason: the copy decides collisions as BINARY, as the app's store does."""
    out: list[tuple[object, ...]] = []
    for name, unique, partial in con.execute(
        'SELECT name, "unique", partial FROM pragma_index_list(?, ?)', (table, schema)
    ).fetchall():
        if not int(unique or 0):
            continue
        cols: list[object] = []
        for col, coll in con.execute(
            "SELECT name, coll FROM pragma_index_xinfo(?, ?) WHERE key = 1 ORDER BY seqno", (name, schema)
        ).fetchall():
            cols.append(col.lower() if isinstance(col, str) else None)
            if str(coll or "BINARY").upper() != "BINARY":
                cols.append(("collation",))  # the copy compares BINARY, as the app's own store does
        if int(partial or 0):
            cols.append(("partial",))
        out.append(tuple(cols))
    return out


_ROWID_NAMES = frozenset({"rowid", "_rowid_", "oid"})


def _require_rowid(con: sqlite3.Connection, schema: str, table: str) -> None:
    """Refuse a staged ``table`` whose rows the copy cannot follow by row id: a WITHOUT ROWID table, or one with a column that
    takes a row id's name (it would shadow the real one). The copies are joined back to the file's rows by ``rowid``; every table
    the app makes has one. ``table`` is one of the app's own names."""
    if {c.lower() for c in _columns_of(con, schema, table)} & _ROWID_NAMES:
        raise StagedKeysDiffer(STAGED_KEYS_DIFFER)
    try:
        con.execute(f'SELECT rowid FROM {schema}."{table}" LIMIT 0').fetchall()  # noqa: S608  # nosec B608 # the app's own table name
    except Exception:  # noqa: BLE001 - sqlite3's or the cipher driver's "no such column": the table has no row id
        raise StagedKeysDiffer(STAGED_KEYS_DIFFER) from None


def _check_staged_keys(con: sqlite3.Connection, schema: str, table: str, columns: list[str]) -> list[tuple[str, ...]]:
    """The app's unique keys over a country column of ``table``, once the staged file is shown to hold exactly those.

    The conversion's collisions are decided by these keys, so a key the copy did not reproduce would convert a row the file itself
    would have refused, and one the copy added would refuse a row the file converts. Any difference -- a key more or fewer, a partial
    one, one over an expression, a key column the table lacks -- raises :class:`StagedKeysDiffer` (the restore's normal refusal).
    The staged file is at the schema head by now, so a backup the app made always matches."""
    wanted = {c.lower() for c in columns}
    app = [u for u in _app_unique_sets(table) if wanted & {c.lower() for c in u}]
    staged = [u for u in _staged_unique_sets(con, schema, table) if None in u or wanted & {c for c in u if isinstance(c, str)}]
    if sorted(repr(tuple(c.lower() for c in u)) for u in app) != sorted(repr(u) for u in staged):
        raise StagedKeysDiffer(STAGED_KEYS_DIFFER)
    present = {c.lower() for c in _columns_of(con, schema, table)}
    if any(c.lower() not in present for u in app for c in u):
        raise StagedKeysDiffer(STAGED_KEYS_DIFFER)
    return app


def _copy_key_columns(
    con: sqlite3.Connection, schema: str, table: str, columns: list[str], uniques: list[tuple[str, ...]], extra: tuple[str, ...]
) -> str:
    """``temp.oo_country_<table>``: the row id, the country columns, and every column of the app's unique keys over them, copied from
    the staged file, with those same unique indexes. Every name here is the app's own (:data:`COUNTRY_COLUMNS`, the models, ``url``),
    never one read from the file, and no declared type is copied. The conversion then runs on THIS copy, exactly as on the file."""
    present = {c.lower() for c in _columns_of(con, schema, table)}
    cols: list[str] = []
    for c in [*columns, *(c for u in uniques for c in u), *extra]:
        if c.lower() in present and c not in cols:
            cols.append(c)
    copy = _copy_name(table)
    names = ", ".join(f'"{c}"' for c in cols)
    con.execute(f'CREATE TEMP TABLE "{copy}" (rid INTEGER PRIMARY KEY, {names})')  # noqa: S608  # the app's own fixed names
    con.execute(f'INSERT INTO temp."{copy}" (rid, {names}) SELECT rowid, {names} FROM {schema}."{table}"')  # noqa: S608  # nosec B608 # as above
    for n, u in enumerate(uniques):
        con.execute(f'CREATE UNIQUE INDEX temp."{copy}_u{n}" ON "{copy}" ({", ".join(f"{chr(34)}{c}{chr(34)}" for c in u)})')  # noqa: S608  # as above
    for n, c in enumerate(columns):
        if not any(u[0] == c for u in uniques):  # each spelling is looked up in its column: a file may hold as many as it has rows
            con.execute(f'CREATE INDEX temp."{copy}_c{n}" ON "{copy}" ("{c}")')  # noqa: S608  # as above
    return copy


def _drop_plan(con: sqlite3.Connection) -> None:
    for table in sorted(COUNTRY_COLUMNS):
        con.execute(f'DROP TABLE IF EXISTS temp."{_copy_name(table)}"')  # noqa: S608  # fixed names
    for name in (_PLAN, _MAP, _ALTERNATES_COPY):
        con.execute(f"DROP TABLE IF EXISTS temp.{name}")  # noqa: S608  # fixed names


def _refuse_temp_on_disk_for_encrypted(con: sqlite3.Connection) -> None:
    """Refuse to build the plan's temp tables on an encrypted connection whose temp storage is not MEMORY (R825).

    SQLCipher writes a FILE temp database through the VFS without its codec, so the spelling map, the law_documents copy and the
    alternates copy (country codes, urls, JSON identities of the user's corpus) would sit in the clear in the temp directory. The
    merge sets MEMORY on an encrypted working copy (``merge._temp_store_for``); this does not set it itself, because changing
    ``temp_store`` drops every temp table the connection already holds -- it fails closed instead, naming the reason."""
    from src.database.connect import _is_sqlcipher_conn

    if not _is_sqlcipher_conn(con):
        return  # a plain store's rows are plaintext on disk already; FILE is its measured choice
    mode = con.execute("PRAGMA temp_store").fetchone()
    if mode is None or int(mode[0]) != 2:
        raise RuntimeError(
            sentence.said(
                "the country-code plan would put the corpus's codes and urls in a temp file outside the encryption "
                "(temp_store={value}, MEMORY required on an encrypted connection)",
                value=sentence.judged(mode[0] if mode else "unknown"),
            )
        )


def plan_staged_country_codes(con: sqlite3.Connection, *, schema: str = "inc") -> dict:
    """Merge step 1 (Q310 = a) WITHOUT writing the staged copy (row 439): decide every conversion, and let the copy steps read it.

    :func:`normalise_staged_country_codes` rewrote the staged file in place, so its first UPDATE had to wait for the file's whole
    integrity walk (R834: nothing writes ``inc`` before the verdict), and every pre-0.5 backup restored into a new install paid that
    walk on the critical path. This makes the same decisions and writes only the connection's ``temp`` schema:

    * a column that cannot collide gets one ``(spelling -> canonical)`` row per spelling it converts (``oo_country_map``), read through
      :func:`staged_country_sql` wherever a step copies or compares the column;
    * a table whose conversion CAN collide (a unique index over a country column: ``law_documents``' (jurisdiction, url)) is copied to
      memory with those indexes, and :func:`_convert_spellings` runs on the copy -- the same bulk-then-row-by-row algorithm, in the
      same order, so the same rows convert and the same rows collide;
    * the law alternates' JSON is converted on an in-memory copy too, following the in-memory documents.

    The report has the shape :func:`normalise_staged_country_codes` publishes, and counts the same rows. ``before_write`` is never
    called: nothing here writes the staged copy, so the integrity walk is never waited for."""
    converted: dict[str, int] = {}
    refused: dict[str, list[str]] = {}
    collisions: list[dict] = []
    unreadable: dict[str, list[str]] = {}
    scanned = 0
    form = store_form_of(con)
    _refuse_temp_on_disk_for_encrypted(con)
    _drop_plan(con)
    con.execute(f"CREATE TEMP TABLE {_PLAN} (col TEXT PRIMARY KEY, how TEXT NOT NULL)")  # noqa: S608  # fixed names
    con.execute(f"CREATE TEMP TABLE {_MAP} (col TEXT NOT NULL, f TEXT NOT NULL, t TEXT NOT NULL, PRIMARY KEY (col, f)) WITHOUT ROWID")  # noqa: S608  # fixed names

    for table in sorted(COUNTRY_COLUMNS):
        if not _table_exists(con, schema, table):
            continue
        present = _columns_of(con, schema, table)
        columns = [c for c in COUNTRY_COLUMNS[table] if c in present]
        if not columns:
            continue
        scanned += len(columns)
        uniques = _check_staged_keys(con, schema, table, columns)
        if uniques or table == "law_documents":
            _require_rowid(con, schema, table)
            # law_documents always: the law alternates follow a document by (jurisdiction, url) as converted.
            copy = _copy_key_columns(con, schema, table, columns, uniques, ("url",) if table == "law_documents" else ())
            for column in columns:
                key = f"{table}.{column}"
                _convert_spellings(
                    con, "temp", copy, column, form, key=key, before_write=None,
                    converted=converted, refused=refused, collisions=collisions, unreadable=unreadable,
                )
                con.execute(f"INSERT INTO temp.{_PLAN} (col, how) VALUES (?, 'copy')", (key,))  # noqa: S608  # nosec B608 # fixed module names; values are bound
            continue
        for column in columns:
            key = f"{table}.{column}"
            changes: list[tuple[str, str | bytes, str]] = []  # (how the stored value is written in SQL, the stored value, the spelling it takes)
            for value, stored, raw in _distinct_spellings(con, schema, table, column):
                target = canonical_country(value, form)
                if raw is not None:
                    unreadable.setdefault(key, []).append(target or value)
                    changes.append((stored, raw, target or value))
                elif target is None:
                    refused.setdefault(key, []).append(value)
                elif target != value:
                    changes.append((stored, value, target))
            if not changes:
                continue
            for stored, f, t in changes:
                con.execute(f"INSERT INTO temp.{_MAP} (col, f, t) VALUES (?, {stored}, ?)", (key, f, t))  # noqa: S608  # nosec B608 # fixed module names, `stored` is one of two literals; values are bound
            con.execute(f"INSERT INTO temp.{_PLAN} (col, how) VALUES (?, 'map')", (key,))  # noqa: S608  # nosec B608 # fixed module names; values are bound
            # The rows each spelling covers: what the in-place UPDATE's row count was. One pass over the column, read only.
            counts = {
                (kind == "blob", raw): int(n)
                for kind, raw, n in con.execute(
                    f'SELECT typeof(v), CAST(v AS BLOB), n FROM (SELECT "{column}" AS v, COUNT(*) AS n FROM {schema}."{table}"'  # noqa: S608  # nosec B608 # as above
                    f' WHERE "{column}" IS NOT NULL GROUP BY "{column}" COLLATE BINARY)'
                )
            }
            converted[key] = converted.get(key, 0) + sum(
                counts.get((stored == "?" and isinstance(f, bytes), f if isinstance(f, bytes) else f.encode()), 0) for stored, f, _t in changes
            )

    alternates: dict = {"converted": 0, "left_unreadable": 0, "left_as_stored": {}}
    if _table_exists(con, schema, "metadata_alternates") and {"id", "table_name", "identity", "fields"} <= _columns_of(
        con, schema, "metadata_alternates"
    ):
        # Only the alternates of a table whose identity or field set CAN hold a country code are copied (the others are read as
        # stored, through the LEFT JOIN in staged_alternates_sql): the copy's memory is bounded by what can convert, not by the table.
        from src.backup.provenance import ALTERNATE_SPECS

        holders = sorted(t for t in ALTERNATE_SPECS if any(alternate_country_keys(t)))
        _require_rowid(con, schema, "metadata_alternates")
        con.execute(f"CREATE TEMP TABLE {_ALTERNATES_COPY} (rid INTEGER PRIMARY KEY, id, table_name, identity, fields)")  # noqa: S608  # fixed names
        if holders:
            marks = ", ".join("?" for _ in holders)
            con.execute(
                f"INSERT INTO temp.{_ALTERNATES_COPY} (rid, id, table_name, identity, fields)"  # noqa: S608  # nosec B608 # fixed names; `schema` is a module-internal literal; the names are bound
                f" SELECT rowid, id, table_name, identity, fields FROM {schema}.metadata_alternates WHERE table_name IN ({marks})",
                holders,
            )
        con.execute(f"CREATE INDEX temp.{_ALTERNATES_COPY}_id ON {_ALTERNATES_COPY} (id)")  # noqa: S608  # fixed names
        alternates = convert_alternate_countries(
            con, schema="temp", form=form, keep_with_unconverted_document=True,
            table=_ALTERNATES_COPY, law_table=_copy_name("law_documents"),
        )
        # The unreadable count is the whole table's, as the in-place walk published it, not only the copied rows'.
        bad_copy, bad_all = (
            con.execute(
                f"SELECT COUNT(*) FROM {where} WHERE NOT json_valid(identity) OR NOT json_valid(fields)"  # noqa: S608  # nosec B608 # two fixed names
            ).fetchone()[0]
            for where in (f"temp.{_ALTERNATES_COPY}", f"{schema}.metadata_alternates")
        )
        alternates["left_unreadable"] += int(bad_all) - int(bad_copy)

    return _conversion_report(
        con, form, scanned, alternates, converted, refused, collisions, unreadable,
    )


def staged_country_sql(con: sqlite3.Connection, table: str, column: str, alias: str = "i") -> str:
    """The SQL expression for ``alias.column`` of the staged ``table`` as the restore's conversion left it (row 439).

    ``alias`` must name the staged table itself (the copy is matched on its row id). Without a plan on this connection (a step run on its
    own), or for a column with nothing to convert, it is the column as stored."""
    if column not in COUNTRY_COLUMNS.get(table, ()) or not _SQL_ALIAS.fullmatch(alias):
        raise ValueError(sentence.said("not a registered country column: {table}.{column}", table=sentence.judged(table), column=sentence.judged(column)))
    raw = f'{alias}."{column}"'
    key = f"{table}.{column}"
    if not _table_exists(con, "temp", _PLAN):
        return raw
    row = con.execute(f"SELECT how FROM temp.{_PLAN} WHERE col = ?", (key,)).fetchone()  # noqa: S608  # nosec B608 # fixed module names; values are bound
    if row is None:
        return raw
    if row[0] == "map":
        # `key` is "table.column" from the fixed registry, checked above
        return f"COALESCE((SELECT m.t FROM temp.{_MAP} m WHERE m.col = '{key}' AND m.f = {raw}), {raw})"  # nosec B608 # `key` is a registry entry checked above, `raw` an alias checked by _SQL_ALIAS; no value is interpolated
    return f'(SELECT c."{column}" FROM temp."{_copy_name(table)}" c WHERE c.rid = {alias}.rowid)'  # nosec B608 # fixed names, the registry column, and the checked alias


def staged_alternates_sql(con: sqlite3.Connection, alias: str = "i") -> tuple[str, str, str]:
    """``(join, identity, fields)``: what a reader of the staged ``metadata_alternates`` (as ``alias``) appends to its FROM and selects,
    to read the identity and field set as the restore's conversion left them. Without a converted copy, the columns as stored."""
    if not _SQL_ALIAS.fullmatch(alias):
        raise ValueError("bad alias")
    if not _table_exists(con, "temp", _ALTERNATES_COPY):
        return "", f"{alias}.identity", f"{alias}.fields"
    # LEFT: only the rows that can hold a code were copied; every other row is read as stored.
    join = f" LEFT JOIN temp.{_ALTERNATES_COPY} oo_cc_alt ON oo_cc_alt.rid = {alias}.rowid"
    return (
        join,
        f"CASE WHEN oo_cc_alt.rid IS NULL THEN {alias}.identity ELSE oo_cc_alt.identity END",
        f"CASE WHEN oo_cc_alt.rid IS NULL THEN {alias}.fields ELSE oo_cc_alt.fields END",
    )


def _conversion_report(
    con: sqlite3.Connection, form: Literal["alpha2", "alpha3"], scanned: int, alternates: dict, converted: dict[str, int],
    refused: dict[str, list[str]], collisions: list[dict], unreadable: dict[str, list[str]],
) -> dict:
    """The report block both conversions publish (``results["_country_codes"]``): one shape, whichever ran."""
    report: dict = {
        "target_form": form,
        "columns_scanned": scanned,
        "alternates": alternates,
        "rows_converted": sum(converted.values()),
        # THE 0.5 PRECONDITION, MEASURED ON EVERY RESTORE. This step normalises the
        # STAGED copy toward the form the STORE says it is in (`store_form_of`); it does
        # not and must not touch the live corpus. The store's marker flips only inside
        # the last transaction of the migration (`src/backup/country_migration.py`), so a
        # store that says alpha-3 but still holds alpha-2 was not migrated by it -- and
        # every value-keyed join then misses, turning one document into two. Reproduced
        # under simulation: a working copy claiming alpha-3 over alpha-2 law rows made
        # one document come out as two while this report cheerfully said "2 rows
        # converted". It is REPORTED rather than refused because no automatic verdict is
        # available: a real corpus legitimately holds values the converter refuses
        # (aggregates, the app's non-ISO jurisdictions, junk) and can be honestly mixed,
        # so a threshold would either refuse good restores or miss bad ones. This number
        # is how an operator sees it.
        "live_corpus_in_target_form": _live_corpus_in_target_form(con, form),
        # One sentence for both conversions (it is true of each: the values the joins compare are in the store's form);
        # row 439 did not add a second English one.
        "method": (
            "every registered country column of the incoming corpus is converted to "
            f"the store's canonical form ({form}) before the "
            "value-keyed joins; a code the converter does not recognise is left "
            "unchanged and listed, and NULL stays NULL"
        ),
    }
    if converted:
        report["converted"] = converted
    if refused:
        # Sorted + de-duplicated so the block is a set of CODES, not a row dump.
        report["left_unchanged"] = {k: sorted(set(v)) for k, v in sorted(refused.items())}
    if unreadable:
        # Row 1369: values that were not text, as they are written now (a byte that is no text is spelled out, ``\\xff``).
        report["unreadable_written_as_text"] = {k: sorted(set(v)) for k, v in sorted(unreadable.items())}
    if collisions:
        report["collisions"] = collisions
    return report


def scan_live_corpus(db) -> dict:
    """The scan, over the LIVE corpus behind an ORM Session.

    The one bridge from a Session to :func:`scan_country_code_duplicates`, shared by the
    diagnostics endpoint and the all-diagnostics bundle member. Two callers reaching for
    the raw connection their own way is how they come to disagree about which schema
    they scanned; and importing the ENDPOINT from the bundle would register its route at
    the bundle's import position, which the Q1139 split guard pins (it caught exactly
    that, by name, before this existed).
    """
    from src.database import damage

    conn = db.connection()
    # The scan drives the DRIVER's connection, so a damaged page raises past the engine's damage observer: the
    # guard discards the poisoned pooled connection and names the file, as the observer does for the ORM.
    with damage.guard_raw_driver(conn):
        return scan_country_code_duplicates(conn.connection, schema="main")


def scan_country_code_duplicates(con: sqlite3.Connection, *, schema: str = "main") -> dict:
    """READ-ONLY: find rows that differ only by the FORM of their country code.

    The artifact gate row K closes on ("the maintainer restores a real pre-migration
    backup and the duplicate-key scan reports 0 duplicates"). This is that scan.

    WHAT IT LOOKS FOR, stated because a number nobody can interpret is not evidence:
    for each country-bearing column it groups the DISTINCT stored spellings by their
    canonical form, and reports any canonical form reached by MORE THAN ONE spelling.
    ``fr`` and ``FRA`` in one column is exactly that; ``fr`` alone is not; ``WLD`` is
    not, because it has no canonical form and is counted as unresolved instead.

    It is direction- AND target-agnostic, so it says the same thing before the 0.5
    storage flip and after it, and a reader can compare two runs.

    IT SCANS THE EXEMPT COLUMNS TOO, labelled. They are not normalised, and a reader
    who sees a duplicate there needs to know the normaliser will NOT fix it -- that is
    a finding about a migration, not about the restore. Reporting only what we act on
    would make the scan agree with the normaliser by construction, which is a check
    that cannot fail.

    ``schema`` is ``main`` (the live corpus) for the operator's run and can be an
    attached alias for a test. Nothing is written.
    """
    form = store_form_of(con, schema)  # reported in the form the scanned file says it is in
    columns: dict[str, dict] = {}
    total = 0
    exempt_pairs = dict(COUNTRY_COLUMNS_EXEMPT)
    targets: list[tuple[str, str, bool]] = []
    for table, cols in COUNTRY_COLUMNS.items():
        targets.extend((table, c, False) for c in cols)
    for key in exempt_pairs:
        table, _, col = key.partition(".")
        targets.append((table, col, True))

    for table, column, exempt in sorted(targets):
        if not _table_exists(con, schema, table):
            continue
        if column not in _columns_of(con, schema, table):
            continue
        rows = con.execute(
            f'SELECT "{column}" AS v, COUNT(*) AS n FROM {schema}."{table}" '  # noqa: S608  # nosec B608 # identifiers come from the fixed COUNTRY_COLUMNS / COUNTRY_COLUMNS_EXEMPT maps
            f'WHERE "{column}" IS NOT NULL AND "{column}" <> \'\' GROUP BY "{column}"'
        ).fetchall()
        by_canonical: dict[str, list[tuple[str, int]]] = {}
        unresolved: list[str] = []
        for value, n in rows:
            canonical = canonical_country(value, form)
            if canonical is None:
                unresolved.append(str(value))
                continue
            by_canonical.setdefault(canonical, []).append((str(value), int(n)))
        groups = [
            {
                "canonical": canonical,
                "spellings": sorted(spellings),
                "rows": sum(n for _, n in spellings),
            }
            for canonical, spellings in sorted(by_canonical.items())
            if len(spellings) > 1
        ]
        entry: dict = {"duplicate_groups": len(groups)}
        if exempt:
            entry["normalised"] = False
            entry["reason"] = exempt_pairs[f"{table}.{column}"]
        if groups:
            entry["groups"] = groups
            if not exempt:
                total += len(groups)
        if unresolved:
            # Not duplicates and not a defect: aggregates, the app's own non-ISO
            # jurisdictions, and whatever junk a corpus has collected. Published so a
            # reader can see WHAT the scan could not judge rather than assuming the
            # answer covered everything.
            entry["unresolved_codes"] = sorted(set(unresolved))
        columns[f"{table}.{column}"] = entry

    return {
        "duplicates": total,
        "columns": columns,
        "target_form": form,
        "method": (
            "per country-bearing column, the distinct stored spellings are grouped by "
            "their canonical form; a group with more than one spelling is one "
            "duplicate. Codes with no canonical form (statistical aggregates, the "
            "app's non-ISO jurisdictions, junk) are listed as unresolved, never "
            "counted either way"
        ),
        "caveat": (
            "`duplicates` counts only the columns the restore normalises. A column "
            "marked normalised:false is scanned and REPORTED but excluded from the "
            "total; what a group there means differs per column, so each carries its "
            "own reason rather than one blanket claim -- an earlier single sentence "
            "said every such group was 'a question about a migration rather than "
            "about a restore', which was true of stat_figures.ref_area and false of "
            "stat_subscriptions.country, where two installs typing one country in two "
            "cases really did duplicate at restore until the merge key was folded"
        ),
    }
