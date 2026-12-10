"""Row 553 (R880 point 4 as ruled 2026-11-29): the app says when the text-analysis libraries on this computer changed.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

On the live store a library change re-extracts nothing, so the corpus mixed two analyses silently. Ruling point 8's tests, each
against a real store file (or the real source, for the two structural ones):

* a planted old-engine stamp gives the EXACT count;
* an old engine with articles whose record cannot be read, while a change is known, gives "could not be read" (S2), never a sum;
* equal libraries give no notice, and neither does a library the engine's extractor never reads (spacy under baseline);
* the notice endpoint starts no job (source guard);
* the boot statement is recorded before the drain is asked for.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from src.analytics import engine_change as ec
from src.analytics.engine_identity import STAMP_PREFIX, baseline_engine_ids, engine_components
from src.database import models as m
from tests._app_engine import app_sqlite_engine

_ROOT = Path(__file__).resolve().parent.parent


def _record(**dists) -> tuple[str, str]:
    """An engine id and its components: this machine's keyword engine with ``dists`` as other library versions."""
    comps = engine_components(extractor_name="baseline")
    comps["distributions"] = {**comps["distributions"], **dists}
    blob = json.dumps(comps, sort_keys=True, separators=(",", ":"))
    return STAMP_PREFIX + hashlib.sha256(blob.encode()).hexdigest()[:32], blob


def _current() -> dict:
    return engine_components(extractor_name="baseline")


def _store(tmp_path: Path, stamps: list[tuple[int, str]], records: list[tuple[str, str]], batches: dict[int, list[int]] | None = None):
    """A store file with the stamp, engine-record and merge tables only, filled by plain sqlite3 (no foreign keys), and a session on
    it opened the way the app opens its store."""
    path = tmp_path / "store.db"
    eng = app_sqlite_engine(path)
    m.Base.metadata.create_all(
        eng, tables=[m.Article.__table__, m.ArticleIndexStamp.__table__, m.IndexEngine.__table__, m.MergeBatch.__table__, m.MergedRow.__table__]
    )
    eng.dispose()
    con = sqlite3.connect(path)
    con.executemany(
        "INSERT INTO article_index_stamps (article_id, engine, inputs, stage_version) VALUES (?, ?, 'i', 3)", stamps
    )
    con.executemany("INSERT INTO index_engines (engine, stage, components) VALUES (?, 'kw', ?)", records)
    for bid, rows in (batches or {}).items():
        con.execute("INSERT INTO merge_batches (id, artifact_kind, origin_fingerprint, status) VALUES (?, 'x', 'x', 'merged')", (bid,))
        con.executemany("INSERT INTO merged_rows (batch_id, table_name, row_id) VALUES (?, 'articles', ?)", [(bid, r) for r in rows])
    con.commit()
    con.close()
    engine = app_sqlite_engine(path)
    return engine, Session(engine)


@pytest.fixture
def lib():
    """A library this machine's record names, and a version it does not have."""
    now = _current()["distributions"]
    name = "simplemma"
    assert name in now
    return name, ("0.0.1" if now[name] != "0.0.1" else "0.0.2")


def test_a_planted_old_engine_stamp_gives_the_exact_count(tmp_path, lib):
    name, old = lib
    current = baseline_engine_ids()[0]
    engine, blob = _record(**{name: old})
    eng, s = _store(tmp_path, [(i, engine) for i in range(1, 8)] + [(i, current) for i in range(8, 20)], [(engine, blob)])
    try:
        out = ec.read_live_library_change(s)
    finally:
        s.close()
        eng.dispose()
    assert out["available"] is True and out["changed"] is True
    assert out["articles"] == 7, "the seven articles stamped by the earlier engine, measured"
    assert out["libraries"] == [{"name": name, "before": old, "after": _current()["distributions"][name]}]
    assert out["feeds"] == ["keywords"]


def test_an_unreadable_old_engine_makes_the_count_could_not_be_read(tmp_path, lib):
    name, old = lib
    engine, blob = _record(**{name: old})
    unknown = STAMP_PREFIX + "0" * 32  # stamped, but no record says what it was
    eng, s = _store(tmp_path, [(1, engine), (2, engine), (3, unknown)], [(engine, blob)])
    try:
        out = ec.read_live_library_change(s)
    finally:
        s.close()
        eng.dispose()
    assert out["changed"] is True
    assert out["articles"] is None, "a partial sum is never shown as the count (S2)"


def test_equal_libraries_give_no_notice(tmp_path):
    current = baseline_engine_ids()[0]
    other, blob = _record()  # the same libraries; recompute differs from current only if something else differs
    comps = json.loads(blob)
    comps["indexer"] = -1  # a different engine, but NOT in a library
    blob = json.dumps(comps, sort_keys=True, separators=(",", ":"))
    other = STAMP_PREFIX + hashlib.sha256(blob.encode()).hexdigest()[:32]
    eng, s = _store(tmp_path, [(1, other), (2, current)], [(other, blob)])
    try:
        out = ec.read_live_library_change(s)
    finally:
        s.close()
        eng.dispose()
    assert out["changed"] is False and out["articles"] == 0 and out["libraries"] == []


def test_no_other_engine_record_means_the_stamps_are_not_read(tmp_path, monkeypatch):
    current = baseline_engine_ids()[0]
    eng, s = _store(tmp_path, [(1, current)], [])
    seen: list[str] = []
    real = s.execute

    def _execute(stmt, *a, **k):
        seen.append(str(stmt))
        return real(stmt, *a, **k)

    monkeypatch.setattr(s, "execute", _execute)
    try:
        out = ec.read_live_library_change(s)
    finally:
        s.close()
        eng.dispose()
    assert out["changed"] is False and out["earlier_articles"] == 0 and out["current_articles"] == 1
    # row 1003: the stamps table is read once, as one pass of sums; the per-engine read is still skipped
    stamp_reads = [q for q in seen if "article_index_stamps" in q]
    assert len(stamp_reads) == 1 and "SUM(" in stamp_reads[0] and "GROUP BY" not in stamp_reads[0], seen


def test_spacy_under_baseline_feeds_nothing_and_each_library_names_what_it_feeds():
    now = _current()
    accepted = baseline_engine_ids()
    for libname, feeds in (("spacy", []), ("vaderSentiment", ["sentiment"]), ("py3langid", ["languages"]), ("jieba", ["keywords"])):
        engine, blob = _record(**{libname: "0.0.0-test"})
        out = ec.classify([(engine, 5)], {engine: blob}, now, accepted)
        if feeds:
            assert out["changed"] and out["articles"] == 5 and out["feeds"] == feeds, (libname, out)
        else:
            assert out == {"changed": False, "articles": 0, "libraries": [], "feeds": []}, (libname, out)


def test_a_version_that_is_not_a_plain_version_is_never_copied_out():
    engine, blob = _record(simplemma="<script>alert(1)</script>")
    out = ec.classify([(engine, 1)], {engine: blob}, _current(), baseline_engine_ids())
    assert out["libraries"][0]["before"] == "?"
    engine, blob = _record(simplemma=None)
    out = ec.classify([(engine, 1)], {engine: blob}, _current(), baseline_engine_ids())
    assert out["libraries"][0]["before"] is None, "not installed is worded by the screen, x12"


def test_the_notice_starts_no_job_and_writes_nothing():
    src = (_ROOT / "src/analytics/engine_change.py").read_text(encoding="utf-8")
    code = ast.unparse(ast.parse(src))  # docstrings and comments are not code
    for word in ("reindex_job", "get_reindex_manager", "request_reindex", "boot_sequence", ".start(", "Thread(", "commit("):
        assert word not in code, word
    for verb in ("INSERT", "UPDATE ", "DELETE", "REPLACE", "CREATE", "DROP"):
        assert verb not in code.upper().replace("UPDATED", ""), verb
    tree = ast.parse((_ROOT / "src/api/insights.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "insights_library_change")
    body = "\n".join(ast.unparse(x) for x in fn.body[1:])  # the code, not its docstring
    assert "live_library_change" in body
    for word in ("reindex", "start", "Thread", "commit"):
        assert word not in body.replace("library_change", ""), word
    dec = ast.unparse(fn.decorator_list[0])
    assert dec.startswith("router.get("), "a read, never a POST"


def test_the_boot_statement_is_recorded_before_the_drain_is_asked_for(monkeypatch):
    from src.api import main as app_main

    src = (_ROOT / "src/api/main.py").read_text(encoding="utf-8")
    block = src[src.index("_bk = reindex_backlog()"):]
    block = block[: block.index("_resume_counter_sweep_at_boot()")]
    assert block.index("_say_boot_library_change()") < block.index("_resume_reindex_backlog_at_boot("), (
        "the statement comes first, then the drain"
    )
    order: list[str] = []
    found = {"available": True, "changed": True, "articles": 4, "libraries": [{"name": "simplemma", "before": "1", "after": "2"}], "feeds": ["keywords"]}

    def _pending():
        order.append("read")
        return found

    monkeypatch.setattr("src.backup.merge.pending_library_change", _pending)
    ec.record_boot_library_change(None)
    try:
        app_main._say_boot_library_change()
        assert ec.boot_library_change() == found
        assert order == ["read"]
    finally:
        ec.record_boot_library_change(None)


def test_boot_with_unchanged_libraries_records_nothing(monkeypatch):
    from src.api import main as app_main

    monkeypatch.setattr("src.backup.merge.pending_library_change", lambda: {"available": True, "changed": False, "articles": 0})
    ec.record_boot_library_change({"changed": True})
    app_main._say_boot_library_change()
    assert ec.boot_library_change() is None


def test_pending_imports_count_only_their_own_carried_old_engine_articles(tmp_path, monkeypatch, lib):
    from src.backup import merge as M

    name, old = lib
    current = baseline_engine_ids()[0]
    engine, blob = _record(**{name: old})
    # articles 1-3 carried by batch 1 under the earlier engine; 4 under the current one; 9 is the live store's own, not pending
    eng, s = _store(tmp_path, [(1, engine), (2, engine), (3, engine), (4, current), (9, engine)], [(engine, blob)], {1: [1, 2, 3, 4]})

    @contextmanager
    def _scope():
        yield s

    monkeypatch.setattr("src.database.session.session_scope", _scope)
    try:
        out = M.pending_library_change()
    finally:
        s.close()
        eng.dispose()
    assert out["available"] is True and out["changed"] is True
    assert out["articles"] == 3


def test_the_resume_status_carries_the_boot_statement(monkeypatch):
    from src.api import backup_v2

    monkeypatch.setattr("src.backup.merge.reindex_backlog", lambda: {"available": True, "batches": []})
    ec.record_boot_library_change({"available": True, "changed": True, "articles": 2, "libraries": [], "feeds": []})
    try:
        st = backup_v2.reindex_backlog_resume_status()
        assert st["library_change"]["articles"] == 2
    finally:
        ec.record_boot_library_change(None)
    assert backup_v2.reindex_backlog_resume_status()["library_change"] is None


def test_the_live_read_is_cached_and_a_failure_is_not(monkeypatch):
    calls: list[int] = []

    @contextmanager
    def _scope():
        yield object()

    def _read(_s):
        calls.append(1)
        return {"available": True, "changed": False, "articles": 0, "libraries": [], "feeds": []}

    monkeypatch.setattr("src.database.session.session_scope", _scope)
    monkeypatch.setattr(ec, "read_live_library_change", _read)
    monkeypatch.setattr(ec, "_cache", {})
    ec.live_library_change()
    ec.live_library_change()
    assert len(calls) == 1
    ec.live_library_change(fresh=True)
    assert len(calls) == 2

    def _boom(_s):
        raise RuntimeError("locked")

    monkeypatch.setattr(ec, "_cache", {})
    monkeypatch.setattr(ec, "read_live_library_change", _boom)
    assert ec.live_library_change() == {"available": False}
    assert ec._cache == {}


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node not available")
def test_library_change_node_suite() -> None:
    import subprocess

    proc = subprocess.run(
        ["node", str(_ROOT / "tests" / "library_change_node_test.js")], capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "passed" in proc.stdout


# --- row 1003 (R1006): a store updated from 0.5.0 -----------------------------------------------------------------------------------
# 0.5.0 stamped every article it analysed (article_index_stamps exists since 0.4.0) but wrote NO index_engines record, so the library
# question above can name nothing. The stamps are the 0.5.0 engine's, an id this build does not accept.
V050_ENGINE = STAMP_PREFIX + "5" * 32


def _read(tmp_path, stamps, records=(), batches=None):
    eng, s = _store(tmp_path, list(stamps), list(records), batches)
    try:
        return ec.read_live_library_change(s)
    finally:
        s.close()
        eng.dispose()


def test_a_store_shaped_like_0_5_0s_reports_its_earlier_analysis_with_the_exact_count(tmp_path):
    current = baseline_engine_ids()[0]
    out = _read(tmp_path, [(i, V050_ENGINE) for i in range(1, 12)] + [(i, current) for i in range(12, 15)])
    assert out["available"] is True and out["changed"] is False and out["libraries"] == []
    assert (out["earlier_articles"], out["current_articles"]) == (11, 3), "counted, not estimated"
    assert out["current_engine"] == current


def test_right_after_the_update_no_article_carries_the_current_analysis_yet(tmp_path):
    out = _read(tmp_path, [(i, V050_ENGINE) for i in range(1, 6)])
    assert (out["earlier_articles"], out["current_articles"]) == (5, 0), "the page then says no mix yet"


def test_a_0_5_0_store_that_was_analysed_again_reports_nothing(tmp_path):
    current = baseline_engine_ids()[0]
    assert _read(tmp_path, [(i, current) for i in range(1, 6)])["earlier_articles"] == 0


def test_an_engine_with_a_record_is_left_to_the_library_question(tmp_path):
    """A recorded engine that differs in nothing that feeds a count (here: the indexer only) is never called an earlier analysis."""
    current = baseline_engine_ids()[0]
    comps = json.loads(_record()[1])
    comps["indexer"] = -1
    blob = json.dumps(comps, sort_keys=True, separators=(",", ":"))
    other = STAMP_PREFIX + hashlib.sha256(blob.encode()).hexdigest()[:32]
    out = _read(tmp_path, [(1, other), (2, other), (3, current)], [(other, blob)])
    assert out["changed"] is False and out["earlier_articles"] == 0


def test_with_a_known_library_change_only_the_unrecorded_engine_is_counted_as_earlier(tmp_path, lib):
    name, old = lib
    current = baseline_engine_ids()[0]
    engine, blob = _record(**{name: old})
    out = _read(tmp_path, [(1, engine), (2, engine), (3, V050_ENGINE), (4, current)], [(engine, blob)])
    assert out["changed"] is True and out["articles"] is None and out["earlier_articles"] == 1


def test_articles_of_a_pending_import_are_left_to_the_drain(tmp_path):
    current = baseline_engine_ids()[0]
    out = _read(tmp_path, [(i, V050_ENGINE) for i in range(1, 8)] + [(8, current)], batches={1: [5, 6, 7]})
    assert (out["earlier_articles"], out["current_articles"]) == (4, 1), "the three carried articles wait for the drain"


def test_the_earlier_count_starts_nothing_and_writes_nothing(tmp_path):
    current = baseline_engine_ids()[0]
    eng, s = _store(tmp_path, [(1, V050_ENGINE), (2, current)], [], {1: [1]})
    seen: list[str] = []
    real = s.execute

    def _execute(stmt, *a, **k):
        seen.append(str(stmt).lstrip().upper())
        return real(stmt, *a, **k)

    s.execute = _execute  # type: ignore[method-assign]
    try:
        ec.read_live_library_change(s)
    finally:
        s.close()
        eng.dispose()
    assert seen and all(q.startswith("SELECT") for q in seen), seen
