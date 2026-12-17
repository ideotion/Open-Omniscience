"""DB-8: align_stamp_to_head advances a lagging stamp ONLY when the schema is at head AND
the stamp is at or after the data floor.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The boot self-heals bring an old store's SCHEMA to head without moving the alembic stamp,
leaving a "lying stamp" (behind head, schema ahead) that breaks the next migration and the
cross-version restore's `alembic upgrade`. align_stamp_to_head fixes the lie — but must
NEVER advance (a) a store genuinely behind at the schema level (a missing column still needs
to migrate), NOR (b) a store stamped before a pure-DATA migration that would leave fabricated
or wrong data (compare_metadata is blind to data-only migrations). All directions are pinned.
"""

from __future__ import annotations

import warnings

from alembic import command
from sqlalchemy import text

from src.database.fts import ensure_fts
from src.database.maintenance import ensure_hot_indexes, ensure_keyword_counter_columns
from src.database.migrate import (
    _FLOOR_SKIPPED_STEPS,
    _SAFE_ADVANCE_FLOOR,
    _alembic_config,
    _current_stamp,
    _head_revision,
    _stamp_at_or_after_floor,
    align_stamp_to_head,
    known_revisions,
)
from src.database.models import Base
from tests._app_engine import app_sqlite_engine

_BELOW_FLOOR = "6ae5766d3136"  # the 0.0.8 baseline (before the fabricated-score data migration)
_AT_FLOOR = _SAFE_ADVANCE_FLOOR  # the floor itself: at-or-after -> eligible to advance


def _healed_engine(tmp_path, *, stamp: str | None):
    """A file-backed DB at the CURRENT (head) schema, optionally stamped at `stamp`."""
    eng = app_sqlite_engine(tmp_path / 'oo.db', future=True)
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    ensure_keyword_counter_columns(eng)
    ensure_hot_indexes(eng)
    if stamp is not None:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with eng.begin() as conn:
                cfg = _alembic_config()
                cfg.attributes["connection"] = conn
                command.stamp(cfg, stamp)
    return eng


def test_at_head_schema_past_the_floor_is_advanced(tmp_path):
    """The fix: a store stamped at the data floor but self-healed to head gets its stamp
    advanced to head (no longer lies)."""
    eng = _healed_engine(tmp_path, stamp=_AT_FLOOR)
    assert _current_stamp(eng) == _AT_FLOOR
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "advanced"
    assert verdict["from"] == _AT_FLOOR
    assert verdict["to"] == _head_revision()
    assert _current_stamp(eng) == _head_revision()  # truly advanced on disk
    eng.dispose()


def _add_old_source(eng, *, score=5, country="USA", domain="old.example.com"):
    with eng.begin() as c:
        c.execute(
            text("INSERT INTO sources (name, domain, reliability_score, country) VALUES (:n, :d, :r, :c)"),
            {"n": "Old S", "d": domain, "r": score, "c": country},
        )


def _old_source(eng, domain="old.example.com"):
    with eng.connect() as c:
        return tuple(c.execute(text("SELECT reliability_score, country FROM sources WHERE domain = :d"), {"d": domain}).one())


def test_stamped_below_the_data_floor_gets_the_skipped_data_steps_once_then_advances(tmp_path):
    """Row 1029 (audit D3-2): a store stamped before the fabricated-score/normalize migrations, its schema healed to head,
    used to keep its stamp "so those migrations run" -- and nothing on the live store ever ran them, so the fabricated
    ``reliability_score = 5`` and the raw ``'USA'`` survived every boot. Now those steps run (the migrations' own code),
    the stamp moves to the floor in the same transaction, and the ordinary alignment advances it to head."""
    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng)
    _add_old_source(eng, score=7, country="DE", domain="zeitung.de")  # a real rating and an upper-case code
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "advanced", verdict
    assert verdict["data_steps"] == list(_FLOOR_SKIPPED_STEPS)
    assert _current_stamp(eng) == _head_revision()
    assert _old_source(eng) == (None, None)  # the fabricated score is gone; 'USA' on a gTLD is the old default, cleared
    assert _old_source(eng, "zeitung.de") == (7, "de")  # an asserted rating stays; the code is canonicalised
    # Once: a rating of 5 an operator sets AFTERWARDS (CSV import accepts 1..10) is never cleared by a later boot.
    with eng.begin() as c:
        c.execute(text("UPDATE sources SET reliability_score = 5 WHERE domain = 'zeitung.de'"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        again = align_stamp_to_head(eng)
    assert again["action"] == "at-head" and "data_steps" not in again
    assert _old_source(eng, "zeitung.de") == (5, "de")
    eng.dispose()


def test_the_steps_run_atomically_with_the_stamp(tmp_path, monkeypatch):
    """A step that fails leaves the data AND the stamp as they were: the next boot tries again, never half-done."""
    import src.database.migrate as migrate

    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng)
    real = migrate._write_floor_record

    def _fail_after_the_record(conn, items, from_stamp):
        real(conn, items, from_stamp)  # every UPDATE and the record are written by now
        raise RuntimeError("disk full")

    monkeypatch.setattr(migrate, "_write_floor_record", _fail_after_the_record)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "error"
    assert _current_stamp(eng) == _BELOW_FLOOR
    assert _old_source(eng) == (5, "USA")  # rolled back with the stamp
    assert _floor_record(eng) is None  # and the record with them
    eng.dispose()


def _floor_record(eng):
    import json

    from src.database.migrate import FLOOR_CLEARED_KEY

    with eng.connect() as c:
        row = c.execute(text("SELECT value FROM app_state WHERE key = :k"), {"k": FLOOR_CLEARED_KEY}).first()
    return None if row is None else json.loads(row[0])


def _align(eng):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return align_stamp_to_head(eng)


def test_every_cleared_value_is_recorded_first_and_once(tmp_path):
    """Row 1029, coordinator ruling 2026-12-16: a rating of 5 or a country "us" may have been the operator's own, so each
    value the steps clear is written to the kept record first, with what it was, in the same transaction; an untouched
    source is not in it, and a second boot writes nothing more."""
    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng)  # 5 and USA on a gTLD: both cleared
    _add_old_source(eng, score=5, country="DE", domain="zeitung.de")  # the 5 cleared, the country only canonicalised
    _add_old_source(eng, score=8, country="us", domain="nyt.example.org")  # an 8 stays; "us" on a gTLD cleared
    _add_old_source(eng, score=3, country="fr", domain="lemonde.fr")  # untouched
    verdict = _align(eng)
    assert verdict["action"] == "advanced", verdict
    rec = _floor_record(eng)
    assert rec is not None and rec["dismissed"] is False and rec["from_stamp"] == _BELOW_FLOOR and rec["at"]
    got = sorted((i["domain"], i["field"], i["old"], i["new"], i["step"]) for i in rec["items"])
    assert got == [
        ("nyt.example.org", "country", "us", None, "a3b4c5d6e7f8"),
        ("old.example.com", "country", "USA", None, "a3b4c5d6e7f8"),  # the value the operator saw, not the canonical "us"
        ("old.example.com", "reliability_score", 5, None, "f4b5c6d7e8a9"),
        ("zeitung.de", "reliability_score", 5, None, "f4b5c6d7e8a9"),
    ]
    assert all(i["name"] == "Old S" and isinstance(i["source_id"], int) for i in rec["items"])
    assert _align(eng)["action"] == "at-head"
    assert _floor_record(eng) == rec  # nothing re-recorded, nothing re-cleared
    eng.dispose()


def test_no_record_when_nothing_was_cleared(tmp_path):
    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng, score=7, country="de", domain="zeitung.de")
    assert _align(eng)["action"] == "advanced"
    assert _floor_record(eng) is None
    eng.dispose()


def test_an_alpha3_store_keeps_its_countries(tmp_path):
    """The country steps canonicalise to alpha-2. A store that holds (or is moving to) alpha-3 codes must not be turned
    back: the country steps are skipped there, the rating step still runs."""
    from src.database.country_form import KEY

    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng, score=5, country="usa")
    with eng.begin() as c:
        c.execute(text("INSERT INTO app_state (key, value) VALUES (:k, :v)"), {"k": KEY, "v": '{"form": "alpha3"}'})
    verdict = _align(eng)
    assert verdict["action"] == "advanced", verdict
    assert _old_source(eng) == (None, "usa")
    assert [i["field"] for i in _floor_record(eng)["items"]] == ["reliability_score"]
    eng.dispose()


def test_the_mention_geography_is_rebuilt_only_for_the_sources_that_changed(tmp_path):
    """Phase C is bounded: a boot is never held for a rewrite of every mention row, and a mention of a source whose
    country did not change is left as it is."""
    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng, score=7, country="USA", domain="changed.example.com")
    _add_old_source(eng, score=7, country="de", domain="kept.de")
    with eng.begin() as c:
        ids = dict(c.execute(text("SELECT domain, id FROM sources")).all())
        c.execute(text("INSERT INTO keywords (term, normalized_term) VALUES ('w', 'w')"))
        kid = c.execute(text("SELECT id FROM keywords WHERE term = 'w'")).scalar()
        for dom, sentinel in (("changed.example.com", "zz"), ("kept.de", "yy")):
            c.execute(text("INSERT INTO articles (source_id, url, canonical_url, title, content, hash)"
                           " VALUES (:s, :u, :u, 't', 'body', :u)"), {"s": ids[dom], "u": f"https://{dom}/a"})
            aid = c.execute(text("SELECT id FROM articles WHERE url = :u"), {"u": f"https://{dom}/a"}).scalar()
            c.execute(text("INSERT INTO keyword_mentions (keyword_id, article_id, country, count) VALUES (:k, :a, :c, 1)"),
                      {"k": kid, "a": aid, "c": sentinel})
    assert _align(eng)["action"] == "advanced"
    with eng.connect() as c:
        rows = dict(c.execute(text(
            "SELECT s.domain, m.country FROM keyword_mentions m JOIN articles a ON a.id = m.article_id"
            " JOIN sources s ON s.id = a.source_id")).all())
    assert rows == {"changed.example.com": None, "kept.de": "yy"}
    eng.dispose()


def test_below_the_floor_with_a_missing_column_is_not_touched(tmp_path):
    """A store genuinely behind (a head column absent) migrates the ordinary way: no step runs, the stamp is kept."""
    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng)
    with eng.begin() as c:
        c.execute(text("DROP INDEX idx_source_last_crawled"))
        c.execute(text("ALTER TABLE sources DROP COLUMN last_crawled_at"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "behind-data-floor" and verdict["why"] == "schema-behind", verdict
    assert any("last_crawled_at" in d for d in verdict["diffs"])
    assert _current_stamp(eng) == _BELOW_FLOOR
    assert _old_source(eng) == (5, "USA")
    eng.dispose()


def test_a_backup_of_a_healed_store_below_the_floor_restores(tmp_path):
    """Row 1029: the restore's staged upgrade replayed every migration over a schema a boot had already healed and failed
    ("table market_extraction_rules already exists"). The staged copy is now aligned first, like the live store."""
    from src.database.migrate import file_revision, upgrade_database_file

    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng)
    eng.dispose()
    path = tmp_path / "oo.db"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert upgrade_database_file(path) == _head_revision()
    assert file_revision(path) == _head_revision()
    eng = app_sqlite_engine(path, future=True)
    assert _old_source(eng) == (None, None)
    eng.dispose()


def test_a_staged_copy_missing_only_head_indexes_gets_them_and_restores(tmp_path):
    """The live boot builds some head indexes later, in the background; a backup taken before that holds a schema at head
    but for those indexes. The staged copy gets them (the upgrade would have built them) and is aligned."""
    from src.database.migrate import upgrade_database_file

    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    with eng.begin() as c:
        c.execute(text("DROP INDEX idx_article_language_published"))
    eng.dispose()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert upgrade_database_file(tmp_path / "oo.db") == _head_revision()
    eng = app_sqlite_engine(tmp_path / "oo.db", future=True)
    with eng.connect() as c:
        assert c.execute(text("SELECT 1 FROM sqlite_master WHERE name = 'idx_article_language_published'")).first()
    eng.dispose()


def test_the_baseline_country_column_type_is_not_drift(tmp_path):
    """Row 1029: ``CountryCode(8)`` over the baseline's ``VARCHAR(2)`` is no schema difference (``migrations/env.py`` has
    always said so); the alignment compared without that rule, so a baseline-made store never reached parity."""
    from src.database.migrate import _schema_diffs_vs_head

    eng = _healed_engine(tmp_path, stamp=_AT_FLOOR)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE sm2 AS SELECT * FROM source_metadata WHERE 0"))
        ddl = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'source_metadata'")).scalar_one()
        assert "country VARCHAR(8)" in ddl
        idx = [r[0] for r in c.execute(text("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='source_metadata' AND sql IS NOT NULL"))]
        c.execute(text("DROP TABLE source_metadata"))
        c.execute(text(ddl.replace("country VARCHAR(8)", "country VARCHAR(2)")))
        for sql in idx:
            c.execute(text(sql))
        c.execute(text("DROP TABLE sm2"))
    assert not any("modify_type" in d for d in _schema_diffs_vs_head(eng)), _schema_diffs_vs_head(eng)
    eng.dispose()


def test_genuinely_missing_column_is_not_stamped_forward(tmp_path):
    """The SCHEMA safety: a store past the floor but actually missing a head column keeps its
    stamp (so a real migration adds the column)."""
    eng = _healed_engine(tmp_path, stamp=_AT_FLOOR)
    with eng.begin() as c:
        # SQLite refuses DROP COLUMN while any index references the column, and
        # idx_article_created_lang carries detected_language. Clear them by
        # REFLECTION rather than by name, so the next index over this column does
        # not silently break a guard that is about stamping, not about indexes.
        # This also makes the fixture MORE faithful: a store old enough to lack the
        # column never had an index on it either.
        for (idx,) in c.execute(
            text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='articles'")
        ).fetchall():
            if not idx or idx.startswith("sqlite_autoindex"):
                continue
            info = c.execute(text(f"PRAGMA index_info({idx})")).fetchall()
            if any(r[2] == "detected_language" for r in info):
                c.execute(text(f"DROP INDEX {idx}"))
        c.execute(text("ALTER TABLE articles DROP COLUMN detected_language"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "schema-behind"
    assert any("detected_language" in d for d in verdict["diffs"])
    assert _current_stamp(eng) == _AT_FLOOR  # NOT advanced — it must migrate
    eng.dispose()


def test_already_at_head_is_a_noop(tmp_path):
    eng = _healed_engine(tmp_path, stamp=_head_revision())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "at-head"
    assert _current_stamp(eng) == _head_revision()
    eng.dispose()


def test_unstamped_is_left_to_stamp_if_unstamped(tmp_path):
    """A fresh unstamped DB is stamp_if_unstamped's job; align must not touch it."""
    eng = app_sqlite_engine(tmp_path / 'fresh.db', future=True)
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "unstamped"
    assert _current_stamp(eng) is None
    eng.dispose()


def test_unknown_revision_is_left_alone(tmp_path):
    """A stamp from a NEWER app / foreign fork (unknown revision) is never advanced."""
    eng = _healed_engine(tmp_path, stamp=None)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        c.execute(text("INSERT INTO alembic_version VALUES ('deadbeefcafe')"))
    verdict = align_stamp_to_head(eng)
    assert verdict["action"] == "unknown-revision"
    assert verdict["rev"] == "deadbeefcafe"
    assert _current_stamp(eng) == "deadbeefcafe"  # untouched
    eng.dispose()


def test_data_floor_matches_the_data_migrations():
    """Guard the floor invariant so a NEW fabricated/wrong-data migration forces a re-look:
    the two known data migrations must be at or BELOW the floor (already-applied by any store
    at/after the floor), and the floor itself must be a known revision that is not head."""
    at_after = _stamp_at_or_after_floor

    assert _SAFE_ADVANCE_FLOOR in known_revisions()
    assert _SAFE_ADVANCE_FLOOR != _head_revision()
    # The floor is at-or-after itself.
    assert at_after(_SAFE_ADVANCE_FLOOR) is True
    # The fabricated-score + normalize-country migrations are BELOW the floor: a store stamped
    # exactly at them is NOT eligible to advance (so those migrations always run).
    for rid in ("f4b5c6d7e8a9", "a3b4c5d6e7f8", _BELOW_FLOOR):
        assert rid in known_revisions()
        assert at_after(rid) is False, f"{rid} must be below the data floor"


def test_old_rev_is_a_known_ancestor():
    """Guard: the baseline id this test stamps must stay a known revision (not head)."""
    assert _BELOW_FLOOR in known_revisions()
    assert _BELOW_FLOOR != _head_revision()


def test_the_skipped_steps_are_every_step_below_the_floor_no_heal_redoes():
    """Row 1029: every migration below the floor that runs SQL of its own (an UPDATE, a DROP) rather than only creating
    tables, columns and indexes is in :data:`_FLOOR_SKIPPED_STEPS`; those are what no boot self-heal redoes."""
    import ast
    import re
    from pathlib import Path

    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(_alembic_config())
    below = [r for r in script.iterate_revisions(_SAFE_ADVANCE_FLOOR, "base") if r.revision != _SAFE_ADVANCE_FLOOR]
    def _without_downgrade(path: str) -> str:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        tree.body = [n for n in tree.body if not (isinstance(n, ast.FunctionDef) and n.name == "downgrade")]
        return ast.unparse(tree)

    own_sql = {r.revision for r in below if re.search(r"\.execute\(", _without_downgrade(r.path))}
    assert own_sql == set(_FLOOR_SKIPPED_STEPS)


def test_a_record_already_there_is_appended_to_never_written_over(tmp_path):
    import json

    from src.database.migrate import FLOOR_CLEARED_KEY

    eng = _healed_engine(tmp_path, stamp=_BELOW_FLOOR)
    _add_old_source(eng, score=5, country="de", domain="zeitung.de")
    with eng.begin() as c:
        c.execute(text("INSERT INTO app_state (key, value) VALUES (:k, :v)"),
                  {"k": FLOOR_CLEARED_KEY, "v": json.dumps({"items": [{"source_id": 99, "field": "country", "from_backup": True}]})})
    assert _align(eng)["action"] == "advanced"
    items = _floor_record(eng)["items"]
    assert [i.get("source_id") for i in items][0] == 99 and len(items) == 2
    eng.dispose()
