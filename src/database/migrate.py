"""
Alembic integration helpers.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Fresh installs build the schema with ``init_db()`` (create_all) for speed/simplicity;
this module marks such databases at the current migration baseline so future
schema changes apply cleanly via ``alembic upgrade head``. Stamping happens ONLY
when a database has no alembic version yet, so an in-progress migration state is
never clobbered.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import inspect

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ALEMBIC_INI = _REPO_ROOT / "alembic.ini"


def _alembic_config():
    from alembic.config import Config

    # A wheel install carries the migrations/ scripts but not the repo-root
    # alembic.ini (only logging prefs live there); Config() without a file is
    # fully functional once script_location is set explicitly below.
    cfg = Config(str(_ALEMBIC_INI)) if _ALEMBIC_INI.is_file() else Config()
    cfg.set_main_option("script_location", str(_REPO_ROOT / "migrations"))
    return cfg


def file_revision(path: Path) -> str | None:
    """Read the alembic revision stamped in a SQLite file (None if unstamped).

    Read-only URI open: safe on a staged/untrusted file.
    """
    import sqlite3

    from src.backup.staged_key import _driver, is_keyed, open_staged

    conn = open_staged(path)  # keyed when an import sealed the file (R829 A), else the plaintext read it always was
    missing: tuple[type[BaseException], ...] = (sqlite3.OperationalError,)
    if is_keyed(path):
        missing = (sqlite3.OperationalError, _driver().OperationalError)
    try:
        try:
            row = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
        except missing:
            return None  # no alembic_version table
        return row[0] if row else None
    finally:
        conn.close()


def known_revisions() -> list[str]:
    """All revision ids in the migration script directory (history order not needed
    by callers; membership checks only)."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic_config())
    return [rev.revision for rev in script.walk_revisions()]


def pending_revisions(from_rev: str, target: str = "head") -> list[str]:
    """The revisions ``alembic upgrade`` would run on a file stamped ``from_rev``, oldest first (``from_rev`` itself
    excluded; empty when it is the target): the target's ancestors minus the file revision's own, so the sibling
    branch of a merge revision the file never ran is included. Read from the script directory only, nothing is
    opened."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic_config())
    done = {r.revision for r in script.iterate_revisions(from_rev, "base")}
    order = [r.revision for r in script.iterate_revisions(target, "base")]
    return [rev for rev in reversed(order) if rev not in done]


def schema_head() -> str | None:
    """The migration SCRIPT DIRECTORY's head revision -- the schema version the CODE
    expects, as distinct from ``file_revision`` (what a given database FILE is actually
    stamped at). Read via alembic's own ``ScriptDirectory`` API (equivalent metadata to
    ``alembic heads`` -- no subprocess, no regex-scan of migration filenames). Returns
    None if the history has more than one head (a branched, unmerged migration set) or
    exactly one head's revision id otherwise; raises only if alembic/migrations itself
    is unavailable (the caller decides how to report that)."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic_config())
    heads = script.get_heads()
    return heads[0] if len(heads) == 1 else None


def upgrade_database_file(path: Path, target: str = "head") -> str | None:
    """Run ``alembic upgrade`` against an ARBITRARY SQLite file -- never the live DB.

    This is the staged-copy path of the backup/restore pipeline (design §3): an
    older-schema artifact is upgraded on its staged copy before any merge, so a
    failure here is consequence-free. Returns the file's revision afterwards.
    Raises on migration failure (the caller treats the staged copy as disposable).
    """
    from alembic import command
    from sqlalchemy import create_engine

    from src.backup.staged_key import is_keyed, open_staged

    # An import's staged copy, keyed (R829 A): every connection the migration opens is the keyed one, its key given to
    # the engine through the C API, never in SQL text or the URL. One engine either way, as the corpus engine: no values
    # in an error.
    keyed = {"creator": lambda: open_staged(path, read_only=False, check_same_thread=False)} if is_keyed(path) else {}
    eng = create_engine("sqlite://" if keyed else f"sqlite:///{path}", future=True, hide_parameters=True, **keyed)
    try:
        if target == "head":
            _align_staged_copy(eng)
        with eng.begin() as conn:
            cfg = _alembic_config()
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, target)
    finally:
        eng.dispose()
    return file_revision(path)


def _align_staged_copy(eng) -> dict:
    """Before a staged copy is upgraded: tell its stamp the truth, as the boot does for the live store (row 1029).

    A backup carries the stamp its store had. A store a boot healed while its stamp stayed behind (below the data floor,
    or past it with the stamp left behind, row 708) holds tables later migrations create, and replaying those
    migrations failed the restore ("table market_extraction_rules already exists"). :func:`align_stamp_to_head` runs
    the floor's skipped data steps and advances the stamp when the schema is verified at head. A copy whose only
    remaining difference is head indexes it lacks (the live boot builds some of them later, in the background) gets
    them here, which the upgrade would otherwise have built, and is aligned again. Anything else is left to the
    upgrade exactly as before. Never raises: a failure here leaves the upgrade to say what is wrong."""
    try:
        verdict = align_stamp_to_head(eng)
        if verdict.get("action") != "schema-behind":
            return verdict
        entries = _schema_diff_entries(eng)
        if not entries or any(op != "add_index" for op, _n, _o in entries):
            return verdict
        with eng.begin() as conn:
            for _op, _name, index in entries:
                index.create(conn, checkfirst=True)  # type: ignore[attr-defined]
        return align_stamp_to_head(eng)
    except Exception:  # noqa: BLE001 - the upgrade below reports what is wrong
        return {"action": "error"}


def stamp_if_unstamped(engine) -> bool:
    """Stamp the DB at the latest migration if it has no alembic version yet.

    Returns True if a stamp was applied. Best-effort and guarded: never raises,
    so it cannot block app startup.
    """
    try:
        if "alembic_version" in inspect(engine).get_table_names():
            return False  # already managed by alembic; leave it alone
        from alembic import command

        command.stamp(_alembic_config(), "head")
        return True
    except Exception:
        return False


def _head_revision() -> str | None:
    """The single alembic head revision id (None if it can't be resolved)."""
    from alembic.script import ScriptDirectory

    try:
        heads = ScriptDirectory.from_config(_alembic_config()).get_heads()
    except Exception:  # noqa: BLE001 - a guarded helper degrades, never raises
        return None
    return heads[0] if len(heads) == 1 else None


def _current_stamp(engine) -> str | None:
    """The revision stamped on an OPEN engine's DB (None if unstamped/unreadable)."""
    from sqlalchemy import text

    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).fetchone()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - no alembic_version table -> unstamped
        return None


# FTS5 external-content shadow tables (article_fts + its _data/_idx/_docsize/_config) are
# created by ensure_fts, NOT the ORM, so compare_metadata always reports them as "extra"
# (remove_table). They are the only benign schema difference on an at-head store, so we
# filter them and treat every OTHER diff as evidence the schema is not at head. An EXACT
# set (not a prefix) so a future ORM table happening to start with "article_fts" could
# never be silently swallowed as benign (skeptic hardening).
_FTS_SHADOW_TABLES = frozenset(
    {
        "article_fts",
        "article_fts_data",
        "article_fts_idx",
        "article_fts_docsize",
        "article_fts_config",
        # Not an FTS5 shadow table but ensure_fts's own: the mask each document was indexed
        # under (Q506/Q507, src/database/fts_norm.py). Created beside the index, never by
        # the ORM, so it is benign in exactly the same way.
        "article_fts_norm",
        # The titles-only prefix index (src/database/fts_title.py): its FTS5 table and shadow tables,
        # the fts5vocab view over it and its one-row backfill state. ensure_fts creates them, never the ORM.
        "article_fts_title",
        "article_fts_title_data",
        "article_fts_title_idx",
        "article_fts_title_docsize",
        "article_fts_title_config",
        "article_fts_title_vocab",
        "article_fts_title_state",
    }
)

# SAFE-ADVANCE FLOOR (skeptic finding): compare_metadata verifies SCHEMA parity but is blind
# to pure-DATA migrations. Two migrations transform data into a state the boot self-heals do
# NOT re-achieve AND that would leave FABRICATED or WRONG data if skipped:
#   * f4b5c6d7e8a9 — NULLs the fabricated ``reliability_score=5`` rows (the no-fabricated-
#     score non-negotiable). Skipping it leaves a fabricated score in the export.
#   * a3b4c5d6e7f8 — normalizes country values to lowercase ISO-2. Skipping it leaves a
#     wrong-format country ('USA') that breaks that source's country matching.
# ``a5b6c7d8e9f0`` is the child of the NEWER of the two (f4b5c6d7e8a9), so any store stamped
# AT OR AFTER it has already applied both. We advance the stamp ONLY for such stores. A store
# stamped BELOW the floor whose schema a boot has healed first gets the steps no heal redoes
# (:data:`_FLOOR_SKIPPED_STEPS`, row 1029: nothing on the live store ever ran ``alembic upgrade``,
# so the old "keeps its stamp and migrates properly instead" never happened), run once with the
# stamp's move to the floor; one whose schema still lacks a table or column keeps its stamp
# (verdict ``behind-data-floor``) and migrates the ordinary way. Data migrations NEWER than the
# floor leave only gracefully-MISSING values (e.g. NULL keyword_mentions.source_id — the
# flood/bury card degrades on NULL), never fabricated/wrong data, so advancing past them is an
# acceptable, disclosed bound. Guarded by
# tests/test_alembic_stamp_align.py::test_data_floor_matches_the_data_migrations.
_SAFE_ADVANCE_FLOOR = "a5b6c7d8e9f0"


def _stamp_at_or_after_floor(current: str, floor: str = _SAFE_ADVANCE_FLOOR) -> bool | None:
    """Is ``current`` at or after ``floor`` in the migration ancestry?

    Robust to branching: ``floor`` is an ancestor-or-self of ``current`` iff it appears when
    walking ``current`` down to base. ``None`` if the ancestry can't be resolved (caller must
    then NOT advance — never advance on doubt)."""
    from alembic.script import ScriptDirectory

    try:
        script = ScriptDirectory.from_config(_alembic_config())
        ancestry = {r.revision for r in script.iterate_revisions(current, "base")}
        return floor in ancestry
    except Exception:  # noqa: BLE001 - unresolved ancestry -> caller declines to advance
        return None


def compare_type(context, inspected_column, metadata_column, inspected_type, metadata_type):
    """Alembic's type comparison, except that a ``CountryCode`` column is the string column it sits on.

    ``CountryCode`` (``src/database/country_form.py``) is a bind/result adapter over ``String``: it changes what is written
    to the file and read from it, never the column's DDL, and the form a store holds is a fact the migration owns, not a
    schema revision. Without this, the baseline's ``VARCHAR(2)`` reads as drift against the declared length (8) that no
    migration ``ALTER``s. ``None`` is alembic's own default comparison for everything else.

    ONE rule for the two readers of schema parity: ``migrations/env.py`` (``alembic check``, every migration run) and
    :func:`_schema_diffs_vs_head` (the boot's stamp alignment). Row 1029: the alignment compared without it, so every
    store whose country columns were made by the baseline read as ``schema-behind`` for good and its stamp never moved."""
    from sqlalchemy.types import String

    from src.database.country_form import CountryCode

    if isinstance(metadata_type, CountryCode) and isinstance(inspected_type, String):
        return False
    return None


def _schema_diff_entries(engine) -> list[tuple[str, str, object]] | None:
    """``(op, name, object)`` for each real schema difference between ``engine``'s DB and the ORM head.

    Uses alembic's own ``compare_metadata`` (its drift detector) with the migrations' own type rule
    (:func:`compare_type`) and filters ONLY the FTS5 shadow tables it cannot know about. CONSERVATIVE by construction:
    any diff we cannot classify as benign counts AGAINST parity, so we never falsely claim head. ``None`` if the
    comparison itself failed (treated as "cannot verify" -> do not advance)."""
    try:
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext

        from src.database.models import Base

        real: list[tuple[str, str, object]] = []
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": compare_type})
            for diff in compare_metadata(ctx, Base.metadata):
                entries = diff if isinstance(diff, list) else [diff]
                for entry in entries:
                    op = str(entry[0])
                    obj = entry[-1]
                    name = str(getattr(obj, "name", obj))
                    if op == "remove_table" and name in _FTS_SHADOW_TABLES:
                        continue  # ensure_fts's shadow table, not an ORM object
                    real.append((op, name, obj))
        return real
    except Exception:  # noqa: BLE001 - cannot verify parity -> caller must not advance
        return None


def _schema_diffs_vs_head(engine) -> list[str] | None:
    """Real schema differences between the live DB and the ORM head (empty == at head), as ``"op:name"`` strings.
    ``None`` if the comparison itself failed. See :func:`_schema_diff_entries`."""
    entries = _schema_diff_entries(engine)
    return None if entries is None else [f"{op}:{name}" for op, name, _obj in entries]


# THE STEPS BELOW THE FLOOR THAT NO BOOT SELF-HEAL REDOES (row 1029, audit D3-2). Every other migration below the floor
# creates a table, a column or an index, which the boot's ``create_all`` and ``ensure_*`` self-heals build too; these
# three do something else, so a store stamped below the floor and healed by a boot (a store made in the 0.0.8 window,
# about 2026-06-04 to 06-12, and never ``make migrate``d) never got them:
#   * f1a2b3c4d5e6 -- drops ``idx_article_content``, an index over every article's whole text (``DROP INDEX IF EXISTS``);
#   * a3b4c5d6e7f8 -- canonicalises country values and clears the fabricated default US (UPDATEs only);
#   * f4b5c6d7e8a9 -- NULLs the fabricated ``reliability_score = 5`` (one UPDATE).
# They are run as the migrations themselves (their own ``upgrade()``), in chain order, only those above the store's
# stamp, and in ONE transaction with the stamp's move to the floor -- so they run once: a second boot finds the stamp at
# the floor and runs nothing. Guarded by tests/test_alembic_stamp_align.py::test_the_skipped_steps_are_every_step_below_the_floor_no_heal_redoes.
_FLOOR_SKIPPED_STEPS = ("f1a2b3c4d5e6", "a3b4c5d6e7f8", "f4b5c6d7e8a9")


def _steps_to_floor(current: str) -> list[str] | None:
    """The :data:`_FLOOR_SKIPPED_STEPS` above ``current`` and at or below the floor, oldest first (``None`` on doubt)."""
    from alembic.script import ScriptDirectory

    try:
        script = ScriptDirectory.from_config(_alembic_config())
        chain = [r.revision for r in script.iterate_revisions(_SAFE_ADVANCE_FLOOR, current)]
    except Exception:  # noqa: BLE001 - unresolved ancestry -> the caller runs nothing
        return None
    return [rev for rev in reversed(chain) if rev in _FLOOR_SKIPPED_STEPS and rev != current]


def _run_revision_upgrade(conn, revision: str) -> None:
    """Run one migration's own ``upgrade()`` on ``conn``, as alembic itself would (no stamp is written here)."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    module = ScriptDirectory.from_config(_alembic_config()).get_revision(revision).module
    ctx = MigrationContext.configure(conn, opts={"render_as_batch": True})
    with Operations.context(ctx):
        module.upgrade()


def _bring_data_to_floor(engine, current: str) -> dict:
    """For a store stamped below the data floor whose schema a boot has healed: run the steps no heal redoes, then stamp
    the floor, in one transaction (row 1029).

    Runs only when the schema lacks no table and no column of the head (``add_table`` / ``add_column`` absent from the
    diffs): those are the objects the steps read and write, and a store that lacks one is genuinely old and migrates
    the ordinary way (a restore's staged copy). Returns ``{"ran": [...], "to": floor}``, or ``{"skipped": reason}``."""
    entries = _schema_diff_entries(engine)
    if entries is None:
        return {"skipped": "cannot-verify"}
    missing = [f"{op}:{name}" for op, name, _o in entries if op in ("add_table", "add_column")]
    if missing:
        return {"skipped": "schema-behind", "diffs": missing[:10]}
    steps = _steps_to_floor(current)
    if steps is None:
        return {"skipped": "cannot-verify"}
    from alembic import command

    with engine.begin() as conn:
        for rev in steps:
            _run_revision_upgrade(conn, rev)
        cfg = _alembic_config()
        cfg.attributes["connection"] = conn
        command.stamp(cfg, _SAFE_ADVANCE_FLOOR)
    return {"ran": steps, "to": _SAFE_ADVANCE_FLOOR}


def align_stamp_to_head(engine) -> dict:
    """Advance the alembic stamp to head IFF the live schema is verified fully at head (DB-8).

    The boot self-heals (``ensure_*`` + ``ensure_hot_indexes`` + ``ensure_fts``) bring an
    old store's SCHEMA to head without touching the alembic stamp, leaving a "lying stamp"
    — behind head while the schema is ahead. That lie breaks the next real migration and the
    cross-version restore's ``alembic upgrade`` (it re-adds already-present columns/indexes →
    "duplicate column"/"index already exists"). This aligns the stamp so the stamp tells the
    truth.

    SAFE BY CONSTRUCTION, TWO GATES: it advances ONLY when (1) ``compare_metadata``
    (FTS-shadow-filtered) reports the schema is fully at head — so a store GENUINELY behind
    (a missing column/index/table) keeps its stamp and still migrates — AND (2) the current
    stamp is at or after the DATA floor (:data:`_SAFE_ADVANCE_FLOOR`), so advancing can never
    skip a pure-DATA migration that would leave FABRICATED or WRONG data (compare_metadata is
    blind to data-only migrations). A store stamped below the floor whose healed schema has
    every head table and column gets those data migrations FIRST (row 1029,
    :func:`_bring_data_to_floor`), with its stamp moved to the floor in the same transaction; the
    verdict then carries ``data_steps``, the revisions that ran. Best-effort and never raises into boot. The cheap stamp
    check runs first, so the (metadata-only, corpus-size-independent) compare_metadata cost is
    paid only on the transient behind-stamp store, never at steady state.

    Returns a small verdict dict ``{"action": …}`` — one of ``unstamped`` (fresh; leave to
    stamp_if_unstamped), ``at-head``, ``unknown-revision`` (a newer/foreign fork; leave
    alone), ``no-head`` (couldn't resolve head), ``schema-behind`` (genuinely behind — the
    stamp is KEPT so it migrates), ``behind-data-floor`` (stamped before a fabricated/wrong-
    data migration — KEPT so that migration runs), ``cannot-verify`` (a check errored — KEPT),
    or ``advanced`` (the fix).

    HONEST RESIDUAL: data migrations NEWER than the floor leave only gracefully-MISSING values
    (e.g. NULL ``keyword_mentions.source_id``), never fabricated/wrong data, so advancing past
    them is an accepted, disclosed bound — never corruption or data loss."""
    try:
        current = _current_stamp(engine)
        if current is None:
            return {"action": "unstamped"}  # stamp_if_unstamped owns the fresh path
        head = _head_revision()
        if head is None:
            return {"action": "no-head"}
        if current == head:
            return {"action": "at-head", "rev": current}
        if current not in known_revisions():
            return {"action": "unknown-revision", "rev": current}  # newer/foreign: leave alone
        floor_ok = _stamp_at_or_after_floor(current)
        data_steps: list[str] | None = None
        if floor_ok is False:
            # Below the data floor: a fabricated/wrong-data migration is unapplied. Row 1029: no live boot ever runs
            # ``alembic upgrade``, so "keep the stamp so it migrates" meant "never" -- run the skipped steps here, once,
            # when the healed schema has every table and column they touch; otherwise KEEP the stamp.
            brought = _bring_data_to_floor(engine, current)
            if "skipped" in brought:
                return {"action": "behind-data-floor", "from": current, "floor": _SAFE_ADVANCE_FLOOR,
                        "why": brought["skipped"], **({"diffs": brought["diffs"]} if "diffs" in brought else {})}
            data_steps = brought["ran"]
        elif floor_ok is not True:
            # Ancestry unresolved -> never advance on doubt.
            return {"action": "behind-data-floor", "from": current, "floor": _SAFE_ADVANCE_FLOOR}
        steps = {"data_steps": data_steps} if data_steps is not None else {}
        diffs = _schema_diffs_vs_head(engine)
        if diffs is None:
            return {"action": "cannot-verify", "from": current, **steps}  # never advance on doubt
        if diffs:
            return {"action": "schema-behind", "from": current, "diffs": diffs[:10], **steps}
        # Verified at head AND past the data floor: safe to tell the truth in the stamp.
        from alembic import command

        with engine.begin() as conn:
            cfg = _alembic_config()
            cfg.attributes["connection"] = conn
            command.stamp(cfg, "head")
        return {"action": "advanced", "from": current, "to": head, **steps}
    except Exception:  # noqa: BLE001 - a stamp-alignment must never break app startup
        return {"action": "error"}
