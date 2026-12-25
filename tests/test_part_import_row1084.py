"""Row 1084 (R1040 design B, R1051, R1053): an opt-in import writes the articles it can into a new library part.

THE ACCEPTANCE CRITERION IS A DIFFERENTIAL, as for the carry it builds on (tests/test_derived_carry.py): the same backup
is restored twice into two identical targets, once the normal way (every article into the main file, its analysis
carried) and once with the part path on. Every row a part-bound article has in the part must equal, by natural identity,
the row the normal path wrote for it in the main file. Then each placement rule (R1051) is made to fire, the screening
is shown to be the normal path's own verdict and to be recorded (R1053), and a failed load leaves no part behind."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from src.backup import part_import
from src.backup.merge import merge_corpus
from src.database import at_rest_state, segment_open, segment_write
from src.database import segments as sg
from tests.test_derived_carry import _BATCH_META, _backup, _schema, _snapshot

posix_only = pytest.mark.skipif(os.name != "posix", reason="segment files and inode checks (POSIX)")


@pytest.fixture()
def data(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "OOS data"
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    monkeypatch.setenv("OO_CARRY_DERIVED", "1")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    yield d
    segment_write._BULK_LOADING.clear()


@pytest.fixture(autouse=True)
def _parts_allowed_on_this_plaintext_main(monkeypatch):
    """Row 1109 (R1070) refuses parts on an unencrypted library (tests/test_part_import_refused_row1109.py proves it). These
    tests check what a load WRITES, on a plaintext main file read through the standard library only (their staged copies
    are not keyed, so no encrypting connection opens beside it): the guard is set aside here, and only here."""
    monkeypatch.setattr(part_import, "parts_refusal", lambda main: None)
    from src.database import connect as connect_mod

    real = connect_mod.connect
    hosted: list[str] = []

    def no_keyless_encrypting_open(path, *a, **kw):
        # The bypass holds only while no connection here is the mixed open the guard exists for (a keyed staged copy would
        # make the load read this plaintext main file through sqlcipher3, beside the standard library's connections).
        # Recorded and failed at teardown, since the load's own ``except Exception`` would swallow an assertion here.
        if kw.get("sqlcipher_host"):
            hosted.append(str(path))
            raise RuntimeError("a keyed staged copy reached the guard-less tests")
        return real(path, *a, **kw)

    monkeypatch.setattr(connect_mod, "connect", no_keyless_encrypting_open)
    yield
    assert not hosted, f"a keyed staged copy reached the guard-less tests (put it with the guard live): {hosted}"


@pytest.fixture(scope="module")
def backup(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("row1084") / "backup.db"
    _backup(path)
    return path


def _target(path: Path) -> None:
    _schema(path)


def _normal(backup: Path, target: Path) -> dict:
    working = target.with_name("normal-working.db")
    shutil.copyfile(target, working)
    counts, _ = merge_corpus(backup, working, _BATCH_META)
    os.replace(working, target)
    return counts


@pytest.fixture(autouse=True)
def _opened_from_main(data, monkeypatch):
    """The parts' start reads THIS test's main file (the app's own engine points elsewhere)."""
    real = segment_open.start_in_background
    main = data / "open_omniscience.db"

    def start(factory=None):
        real(factory or (lambda: sqlite3.connect(main, isolation_level=None, check_same_thread=False)))

    monkeypatch.setattr(segment_open, "start_in_background", start)
    yield
    assert segment_open.wait_started(30)
    segment_open.close_all()


def _into_part(backup: Path, main: Path) -> tuple[dict, dict, dict]:
    working = main.with_name("part-working.db")
    shutil.copyfile(main, working)
    sink: dict = {}
    counts, batch_id = merge_corpus(backup, working, _BATCH_META, library_part=sink)
    os.replace(working, main)
    report = part_import.load_library_parts(backup, sink, batch_id=batch_id, main_path=main)
    return counts, sink, report


def _part_files(data: Path) -> list[Path]:
    folder = data / at_rest_state.SEGMENT_DIR
    return sorted(folder.glob("seg-*.db")) if folder.exists() else []


def _part_snapshot(part: Path, main: Path) -> dict:
    """The part's rows copied beside the shared file's keywords and sources (a part has neither table)."""
    view = part.with_name("view.db")
    con = sqlite3.connect(view)
    try:
        con.execute("ATTACH DATABASE ? AS p", (str(part),))
        con.execute("ATTACH DATABASE ? AS sh", (str(main),))
        for t in ("articles", "keyword_mentions", "article_mentioned_places", "article_entities",
                  "article_mentioned_dates", "article_index_stamps", "article_www_stamps"):
            con.execute(f"CREATE TABLE {t} AS SELECT * FROM p.{t}")  # noqa: S608 - test-local literal names
        for t in ("keywords", "sources"):
            con.execute(f"CREATE TABLE {t} AS SELECT * FROM sh.{t}")  # noqa: S608 - test-local literal names
        con.commit()
    finally:
        con.close()
    try:
        return _snapshot(view)
    finally:
        view.unlink()


def _only(snap: dict, hashes: set[str]) -> dict:
    return {k: [r for r in v if r[0] in hashes] for k, v in snap.items() if k != "keywords"}


@posix_only
def test_a_part_holds_exactly_the_rows_the_normal_path_writes(data, backup):
    # The backup's mentioned places in the other country form (CI: a cached form made the fixture write alpha-3): both paths
    # must read them through the restore's conversion, so the part holds what the main file would.
    b = sqlite3.connect(backup)
    b.execute("UPDATE article_mentioned_places SET country = 'DEU' WHERE country = 'de'")
    b.execute("INSERT INTO source_metadata (source_id, city) SELECT id, 'Lyon' FROM sources WHERE domain = 'wire.example'")
    b.commit()
    b.close()
    normal = data / "normal.db"
    _target(normal)
    _normal(backup, normal)
    main = data / "open_omniscience.db"
    _target(main)
    counts, sink, report = _into_part(backup, main)
    plan = counts["_library_part"]
    assert plan["on"] and plan["planned"] == len(sink["ids"]) > 0, "the rule must fire on a carried backup"
    assert "ids" not in json.dumps(plan), "the part-bound ids never enter the merge report"
    assert report["loaded"] == plan["planned"] and report["not_imported"] == 0, report
    m0 = sqlite3.connect(main)
    assert part_import.owed_part_imports(m0) == [], "phase 2 ended: nothing is owed"
    m0.close()
    parts = _part_files(data)
    assert len(parts) == 1
    con = sqlite3.connect(parts[0])
    hashes = {r[0] for r in con.execute("SELECT hash FROM articles")}
    assert con.execute("SELECT screened_with FROM segment_meta").fetchone()[0] == report["screened_with"]
    con.close()
    m = sqlite3.connect(main)
    assert not {r[0] for r in m.execute("SELECT hash FROM articles")} & hashes, "a part-bound article never reaches the main file"
    m.close()
    mine = _only(_part_snapshot(parts[0], main), hashes)
    theirs = _only(_snapshot(normal), hashes)
    for key in mine:
        assert mine[key] == theirs[key], key  # both targets start empty, so the shared keyword ids agree too
    assert {k for k in ("mentions", "stamps", "www_stamps", "places", "entities", "dates") if not mine[k]} == set(), "real rows"
    # Audit R-COUNTRY: the source's country and city (columns 6 and 7 of the snapshot), not the article's empty ones.
    assert {r[6:8] for r in mine["mentions"] if r[9] == "wire.example"} == {("fr", "Lyon")}
    assert {r[6:8] for r in mine["mentions"] if r[9] == "dailytest.example"} == {("fr", None)}


@posix_only
def test_an_article_with_a_row_in_a_shared_table_goes_into_the_main_file(data, backup, tmp_path):
    marked = tmp_path / "marked.db"
    shutil.copyfile(backup, marked)
    con = sqlite3.connect(marked)
    first = con.execute("SELECT min(id) FROM articles").fetchone()[0]
    con.execute("INSERT INTO article_analyses (article_id, kind, result, model, created_at)"
                " VALUES (?, 'summary', 'x', 'm', '2024-01-01')", (first,))
    con.commit()
    h = con.execute("SELECT hash FROM articles WHERE id = ?", (first,)).fetchone()[0]
    con.close()
    main = data / "open_omniscience.db"
    _target(main)
    _counts, sink, _report = _into_part(marked, main)
    assert first not in sink["ids"]
    m = sqlite3.connect(main)
    assert m.execute("SELECT count(*) FROM articles WHERE hash = ?", (h,)).fetchone()[0] == 1
    assert m.execute("SELECT count(*) FROM article_analyses").fetchone()[0] == 1, "nothing is dropped"
    m.close()


def test_every_shared_table_keyed_to_articles_is_listed():
    assert set(part_import.keyed_elsewhere()) >= {
        "ai_keyword", "article_analyses", "article_keyword_association", "article_keywords",
        "article_source_relationships", "article_title_translations", "hazard_event_details", "places",
        "screening_pending",
    }


@posix_only
def test_off_by_default_nothing_goes_to_a_part(data, backup):
    main = data / "open_omniscience.db"
    _target(main)
    counts = _normal(backup, main)
    assert "_library_part" not in counts
    assert not _part_files(data)


@posix_only
def test_the_part_screening_is_the_normal_verdict_and_junk_is_stamped(data, backup, tmp_path, monkeypatch):
    from src.analytics import quarantine_job

    calls: list[str] = []
    real = quarantine_job.judge_one

    def judge(url, *a, **kw):
        calls.append(url)
        return "test_junk" if url.endswith("/0") else real(url, *a, **kw)

    monkeypatch.setattr(quarantine_job, "judge_one", judge)
    main = data / "open_omniscience.db"
    _target(main)
    _counts, sink, report = _into_part(backup, main)
    assert len(calls) == report["loaded"], "every part-bound article is judged, once"
    con = sqlite3.connect(_part_files(data)[0])
    junk = con.execute("SELECT url, quarantine_reason, quarantine_criteria_version FROM articles WHERE quarantined = 1").fetchall()
    con.close()
    assert report["junk"] == len(junk)
    assert all(r[1] == "test_junk" and r[2] == report["screened_with"] for r in junk)


@posix_only
def test_a_failed_load_leaves_no_part_and_says_so(data, backup, monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(part_import, "_write_chunk", boom)
    main = data / "open_omniscience.db"
    _target(main)
    _counts, sink, report = _into_part(backup, main)
    assert report["loaded"] == 0 and report["not_imported"] == len(sink["ids"]) and report["error"] == "RuntimeError"
    shared = sqlite3.connect(main)
    states = [s.state for s in sg.registry(shared) if s.file_name]
    owed = part_import.owed_part_imports(shared)
    shared.close()
    assert states and all(s == "abandoned" for s in states), states
    assert not [p for p in _part_files(data) if p.exists() and p.stat().st_size], "the abandoned part's file is removed"
    # Reader C (#2700): the record kept says how many no part took and why, not the planned count.
    assert len(owed) == 1 and owed[0]["articles"] == report["not_imported"]
    assert owed[0]["reason"] == report["not_imported_reason"]


@posix_only
def test_a_load_that_judged_fewer_articles_than_it_holds_is_never_sealed(data, backup, monkeypatch):
    real = part_import._write_chunk

    def short(t, reader, chunk, criteria):
        junk, n = real(t, reader, chunk, criteria)
        return junk, n - 1

    monkeypatch.setattr(part_import, "_write_chunk", short)
    main = data / "open_omniscience.db"
    _target(main)
    _counts, _sink, report = _into_part(backup, main)
    assert report["loaded"] == 0 and report["error"] == "PartImportError"


@posix_only
def test_a_second_import_of_the_same_backup_adds_nothing_to_a_part(data, backup):
    main = data / "open_omniscience.db"
    _target(main)
    _c, sink, first = _into_part(backup, main)
    assert first["loaded"] > 0
    assert segment_open.wait_started(30)
    counts, sink2, second = _into_part(backup, main)
    assert sink2["ids"] == [], "every article is already in a part"
    assert counts["_library_part"]["already_in_a_part"] == first["loaded"]
    con = sqlite3.connect(main)
    con2 = sqlite3.connect(_part_files(data)[0])
    in_part = {r[0] for r in con2.execute("SELECT hash FROM articles")}
    assert not in_part & {r[0] for r in con.execute("SELECT hash FROM articles")}, "never a second copy in the main file"
    con.close()
    con2.close()
    assert len(_part_files(data)) == 1, "no second part with the same articles"


@posix_only
def test_with_the_switch_off_every_article_goes_into_the_main_file(data, backup, monkeypatch):
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", False)
    main = data / "open_omniscience.db"
    _target(main)
    counts, sink, report = _into_part(backup, main)
    assert sink["ids"] == [] and report["loaded"] == 0 and "writes no library part" in counts["_library_part"]["reason"]
    assert not _part_files(data)


@posix_only
def test_a_crash_after_the_swap_leaves_the_owed_record(data, backup):
    main = data / "open_omniscience.db"
    _target(main)
    working = main.with_name("part-working.db")
    shutil.copyfile(main, working)
    sink: dict = {}
    _counts, batch_id = merge_corpus(backup, working, _BATCH_META, library_part=sink)
    os.replace(working, main)  # the process dies here, before phase 2
    con = sqlite3.connect(main)
    owed = part_import.owed_part_imports(con)
    con.close()
    assert owed and owed[0]["batch"] == batch_id and owed[0]["articles"] == len(sink["ids"])


@posix_only
def test_a_duplicate_keyword_row_makes_the_part_refused_never_a_claim_of_success(data, backup, monkeypatch):
    """Row 1084 (Plan): the keyword rows' unique index is built at the seal; a duplicate there abandons the part and the
    report counts every article of it as not imported, with the reason."""
    real = part_import._Reader._mentions

    def doubled(self, new_of, now):
        rows = real(self, new_of, now)
        return rows + rows[:1]

    monkeypatch.setattr(part_import._Reader, "_mentions", doubled)
    main = data / "open_omniscience.db"
    _target(main)
    _counts, sink, report = _into_part(backup, main)
    assert report["loaded"] == 0 and report["parts"] == []
    assert report["not_imported"] == len(sink["ids"]) and report["error"] and report["not_imported_reason"]
    assert not [p for p in _part_files(data) if p.exists()]


def test_a_copied_row_with_a_null_required_column_sends_its_article_to_the_main_file():
    """Opus read on #2700: a NULL in a column the part requires would refuse the part after the commit, so phase 1 lists
    every such column from the part's own schema."""
    req = part_import._required_columns()
    assert req["keyword_mentions"] == ("count",)
    assert {"url", "normalized_url"} <= set(req["article_links"])
    assert {"mentioned_on", "precision", "status"} <= set(req["article_mentioned_dates"])


def test_every_incoming_copy_of_a_hash_a_part_holds_is_skipped():
    by_hash = part_import._ids_by_hash([(1, "h"), (2, "h"), (3, "g")])
    assert by_hash == {"h": [1, 2], "g": [3]}


def test_an_article_fetched_between_the_swap_and_the_load_is_not_stored_twice(data, backup):
    """Row 1313: the load pairs its articles with the live main file again, so one stored there since is a duplicate."""
    main = data / "open_omniscience.db"
    _target(main)
    working = main.with_name("pw.db")
    shutil.copyfile(main, working)
    sink: dict = {}
    _, batch = merge_corpus(backup, working, _BATCH_META, library_part=sink)
    os.replace(working, main)
    con = sqlite3.connect(main)
    from src.database.fts_norm import register

    register(con)
    con.execute("ATTACH ? AS b", (str(backup),))
    names = "title, content, hash, language, created_at, updated_at"
    con.execute(f"INSERT INTO articles (url, canonical_url, source_id, {names}) SELECT url, canonical_url, 1, {names}"
                " FROM b.articles WHERE id = ?", (sink["ids"][0],))
    con.commit()
    held = con.execute("SELECT hash FROM b.articles WHERE id = ?", (sink["ids"][0],)).fetchone()[0]
    con.close()
    report = part_import.load_library_parts(backup, sink, batch_id=batch, main_path=main)
    assert report["already_in_main"] == 1 and report["loaded"] == len(sink["ids"]) - 1
    part = sqlite3.connect(_part_files(data)[0])
    assert part.execute("SELECT COUNT(*) FROM articles WHERE hash = ?", (held,)).fetchone()[0] == 0
    part.close()


def test_an_article_with_another_texts_hash_never_goes_to_a_part(data, backup, tmp_path):
    """Row 1313: the plan of the part runs after the identity step and must not lose what it decided."""
    from src.database.fts_norm import register

    main = data / "open_omniscience.db"
    _target(main)
    forged = tmp_path / "forged.db"
    shutil.copyfile(backup, forged)
    con = sqlite3.connect(forged)
    register(con)
    con.execute("UPDATE articles SET hash = 'h-forged' WHERE id = 1")
    con.commit()
    con.close()
    working = main.with_name("pw.db")
    shutil.copyfile(main, working)
    sink: dict = {}
    counts, _ = merge_corpus(forged, working, _BATCH_META, library_part=sink)
    assert sink["ids"] and 1 not in sink["ids"] and counts["_article_hashes"]["unmatched_added"] == 1
    con = sqlite3.connect(working)
    assert con.execute("SELECT content_multihash FROM articles WHERE hash LIKE 'unmatched:%'").fetchall() == [("claimed:h-forged",)]
    con.close()
