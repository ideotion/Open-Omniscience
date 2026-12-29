"""Row 1647: the error log (``data/app_errors.jsonl``) names nothing a person typed or chose, and past records lose it."""

from __future__ import annotations

import ast
import json
import logging
import re
import time
from pathlib import Path

import pytest

from src.monitoring import errorlog, secret_scrub
from src.monitoring.errorlog_typed import REMOVED, without_paths

ROOT = Path(__file__).resolve().parents[1]
SECRET = "Zed Quarrel"
TAIL = (f'secret end of a line {SECRET}\n  File "/app/src/x.py", line 3, in find\n    page = _read(path)\n           ^^^^^^^^^^^\n'
        f"ValueError: cannot read '{SECRET}'\n    {SECRET} again")

OLD = [
    ("src.api.search_omni", "WARNING", f"omni dump search failed for '{SECRET}': ValueError: {SECRET}"),
    ("src.api.search_omni", "WARNING", f"omni lane search failed for '{SECRET}'"),
    ("src.api.search_omni", "WARNING", f"omni fts search failed for '{SECRET}'\nTraceback (most recent call last):\n{SECRET}"),
    ("src.wiki.dump_index", "WARNING", f"dump FTS search failed for '{SECRET}'"),
    ("src.wiki.dumpread", "WARNING", f"dump block read failed for en:{SECRET}: OSError: x"),
    ("src.wiki.corpus", "WARNING", f"corpus sync failed for en:{SECRET}"),
    ("src.wiki.corpus", "WARNING", f"dump corpus ingest failed for en:{SECRET}"),
    ("src.wiki.track", "WARNING", f"revision-text fetch failed for {SECRET}"),
    ("src.wiki.track", "WARNING", f"wiki tracking failed for en:{SECRET}"),
    ("src.wiki.track", "WARNING", f"category fetch failed for {SECRET}"),
    ("src.wiki.track", "WARNING", f"compare failed for {SECRET} rev 12"),
    ("src.wiki.track", "WARNING", f"ORES scoring failed for {SECRET} rev 12"),
    ("src.wiki.track", "WARNING", f"latest-text refresh failed for {SECRET}"),
    ("src.wiki.track", "WARNING", f"corpus sync failed for {SECRET}"),
    ("versioned.pipeline", "WARNING", f"fetching en:{SECRET} failed: FetchError: x"),
    ("versioned.pipeline", "WARNING", f"storing en:{SECRET} failed (UNIQUE), 3 in a row"),
    ("versioned.pipeline", "ERROR", f"en:{SECRET}: the savepoint rollback failed after a failure: X"),
    ("versioned.pipeline", "ERROR", f"en:{SECRET}: the failure the savepoint rollback followed: X"),
    ("wiki.runner", "WARNING", f"the wiki lane drain failed (2 in a row): en:{SECRET}: E; then the savepoint rollback failed: F"),
    ("wiki.runner", "ERROR",
     f"the wiki lane stopped after 3 consecutive failed drains: LaneTransactionLost: en:{SECRET}: E; then the savepoint rollback failed: F"),
    ("src.any", "WARNING", f"something failed: ValueError: not a wiki lane external id: '{SECRET}'"),
    ("src.any", "WARNING", f"fetch failed: ConnectionError: Max retries exceeded with url: /w/api.php?action=query&titles={SECRET}"),
    ("src.any", "WARNING", f'search failed: OperationalError: fts5: syntax error near "{SECRET}"'),
    ("src.ingest.pdf_import", "WARNING", f"pdf import failed for {SECRET}.pdf"),
    ("src.ingest.pdf_import", "WARNING", f"pdf import failed reading /home/x/{SECRET}.pdf"),
    ("src.backup.export_folder", "WARNING", f"export folder: could not record the request in /media/{SECRET}"),
    ("src.backup.export_summary", "WARNING", f"export summary: could not write SUMMARY.html in /media/{SECRET}"),
    ("src.backup.folder_backup", "WARNING", f"export summary: not rewritten after the copy into /media/{SECRET}"),
    ("src.backup.export_folder", "WARNING", f"export folder: the request record in {SECRET} is a link; it was not rewritten"),
    ("src.utils.url_utils", "ERROR", f"Error canonicalizing URL https://x.org/s?q={SECRET}: ValueError"),
    ("src.any", "WARNING", f"fetch failed: ConnectionError: Max retries exceeded with url: /html/?q={SECRET}"),
    # row 1241's and row 1237's shapes, which this file held too
    ("api.wiki", "WARNING", f"could not pin en:{SECRET} to the HOT tier"),
    ("duckduckgo", "ERROR", f"Unexpected error discovering sources for topic {SECRET}: x"),
    ("source_manager", "WARNING", f"Group with name {SECRET} already exists"),
    ("api", "WARNING", f"data-dir persistence: /home/{SECRET} may not survive"),
    ("api", "ERROR", f"unhandled error on GET /api/search?q={SECRET}: ValueError"),
    ("api", "WARNING", f"Rate limit exceeded for 127.0.0.1: http://127.0.0.1:8000/api/search?q={SECRET}"),
]
_WITHHELD = "ValueError: its text is withheld"
NEW = [
    ("src.api.search_omni", f"omni dump search failed: {_WITHHELD}"),
    ("src.wiki.dumpread", f"dump block read failed for a page of zh-yue (title length=5): {_WITHHELD}"),
    ("src.wiki.dumpread", "dump block read failed for en at offset 5512: zlib.error: incorrect header check"),
    ("src.wiki.corpus", f"corpus sync failed for tracked page 7: {_WITHHELD}"),
    ("src.wiki.track", f"compare failed for tracked page 7 rev 12: {_WITHHELD}"),
    ("versioned.pipeline", f"storing entity 7 failed (UNIQUE), 3 in a row: the catch-up asks for it again after 3 min: {_WITHHELD}"),
    ("wiki.runner", "the wiki lane drain failed (2 in a row): src.versioned.pipeline.LaneTransactionLost: entity 7: E; then the savepoint rollback failed: F"),
    ("src.ingest.pdf_import", f"pdf import failed for a file (name length=9): {_WITHHELD}"),
    ("src.backup.export_folder", f"export folder: could not record the request in the chosen folder: {_WITHHELD}"),
    ("src.other", "database is locked"),
    ("src.utils.url_utils", "Error canonicalizing URL https://x.org/s?q=***&page=2: ValueError: bad port"),
    ("safety.data_volume", "data drive: disconnected {'during': 'fetch'}"),
    ("src.any", "fetch failed: ConnectionError: Max retries exceeded with url: /html/?q=***"),
]


def _entry(logger: str, level: str, message: str, tail: str | None = TAIL) -> dict:
    out = {"at": "2026-12-01T00:00:00+00:00", "level": level, "logger": logger, "message": message}
    return out if tail is None else {**out, "traceback_tail": tail}


@pytest.fixture
def journal(tmp_path, monkeypatch):
    path = tmp_path / "app_errors.jsonl"
    monkeypatch.setattr(errorlog, "_log_path", lambda: path)
    return path


@pytest.mark.parametrize("logger,level,message", OLD)
def test_a_past_record_loses_the_text_and_keeps_its_frames(logger, level, message):
    got = errorlog._without_typed(_entry(logger, level, message))
    assert SECRET not in json.dumps(got), got
    assert (got["at"], got["level"], got["logger"]) == ("2026-12-01T00:00:00+00:00", level, logger)
    if not message.startswith("Rate limit"):
        assert 'File "/app/src/x.py", line 3, in find\n    page = _read(path)\n           ^^^' in got["traceback_tail"]
    assert errorlog._without_typed(got) == got, "a rewritten record never changes again"


@pytest.mark.parametrize("logger,message", NEW)
def test_a_record_in_the_new_words_is_left_as_it_is(logger, message):
    entry = _entry(logger, "WARNING", message, 'Traceback\n  File "/a.py", line 1, in f\nValueError: plain words')
    assert errorlog._without_typed(entry) == entry


def test_bound_values_go_from_any_record():
    got = errorlog._without_typed(_entry("src.other", "ERROR", "x failed", f"E: near\n[parameters: ('{SECRET}',)]\n(Background)"))
    assert SECRET not in json.dumps(got) and "E: near" in got["traceback_tail"]


def test_what_the_summary_counts_survives():
    got = errorlog._without_typed(_entry("src.wiki.track", "WARNING", f"corpus sync failed for {SECRET}", "OperationalError: database is locked"))
    assert got["locked"] is True and "locked" not in got["traceback_tail"]


def test_the_start_rewrites_the_file_once_and_reading_never_shows_it(journal, monkeypatch):
    monkeypatch.setattr(errorlog._LOG, "warning", lambda *_a, **_k: None)  # the line that says how many: not one of the file's here
    kept = json.dumps(_entry("src.other", "WARNING", "plain", None))
    typed = [_entry(*o) for o in OLD]
    typed.append({"at": "x", "level": "FRONTEND", "logger": "frontend", "message": "e", "endpoint": f"/api/search?q={SECRET}"})
    typed.append({"at": "x", "level": "HTTP", "logger": "http", "status": 404, "method": "GET", "path": f"/wiki/{SECRET}", "message": f"HTTP 404 GET /wiki/{SECRET}"})
    journal.write_text("\n".join([kept, *map(json.dumps, typed)]) + "\n", encoding="utf-8")
    assert SECRET not in json.dumps(errorlog.recent_errors()) and SECRET not in json.dumps(errorlog.older_errors(0))
    assert errorlog.tidy_records() == len(typed)
    text = journal.read_text(encoding="utf-8")
    assert SECRET not in text and text.splitlines()[0] == kept and len(text.splitlines()) == len(typed) + 1
    assert errorlog.tidy_records() == 0 and journal.read_text(encoding="utf-8") == text


def test_a_failed_search_writes_none_of_its_words(journal, monkeypatch):
    from src.api import search_omni, wiki_lane_search

    def broken(*_a, **_k):
        raise ValueError(f"cannot read {SECRET}")

    handler = errorlog._JsonlErrorHandler(level=logging.WARNING)
    log = logging.getLogger("src.api.search_omni")
    log.addHandler(handler)
    try:
        monkeypatch.setattr(wiki_lane_search, "search_lane", broken)
        assert search_omni._lane_hits(SECRET)["reason"] == "lane-unreadable"
    finally:
        log.removeHandler(handler)
    text = journal.read_text(encoding="utf-8")
    assert "omni lane search failed: ValueError: its text is withheld" in text and SECRET not in text


# --- the guard ---------------------------------------------------------------------------------------------------------------

#: Names that hold what a person typed or chose, wherever a log call at WARNING or above writes one.
_TYPED = {"title", "query", "q", "topic", "term", "terms", "phrase", "external_id", "filename", "file_name", "path", "text", "destp", "dest", "d", "folder", "configured_folder"}
_LEVELS = {"warning", "error", "critical", "exception", "log", "log_failure"}
_SAFE = {"text_said", "body_said", "error_said", "len", "failure_url", "query_shape"}
#: (file, value): why it may stand.
_ALLOWED = {
    ("src/config/settings_store.py", "self.file_name"): "a settings file's fixed name",
    ("src/awareness/emotion.py", "path"): "the lexicon an environment variable names: the operator's set-up, not a typed value",
    ("src/legal/consent.py", "path"): "the app's own record in the data folder",
    ("src/legal/documents.py", "path"): "a document the app ships",
    ("src/database/repair.py", "text"): "the repair's own sentence",
    ("src/analytics/columnar.py", "path"): "an extension file the app ships",
    ("src/analytics/equivalence.py", "path"): "a ring file the app ships",
    ("src/ingest/__init__.py", "path"): "a cookie jar's or a lock's own name in the data folder; a debug line",
    ("src/osm/history.py", "path"): "a map extract by the name the app downloads it under",
    ("src/osm/ingest.py", "path"): "a map extract by the name the app downloads it under",
    ("src/safety/crypto_erase.py", "path"): "only whether there is one: what is written is its masked form (``_masked``)",
}


def _values(call: ast.Call):
    """What a log call writes: every interpolated value and every argument, but those inside a call that says a length."""
    todo: list[ast.AST] = [*call.args, *(k.value for k in call.keywords if k.arg in ("what", "msg"))]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in _SAFE or name == "_masked":
                continue
        if isinstance(node, ast.Attribute) and node.attr in ("name", "stem", "parent"):
            node = node.value   # a folder's or a file's own name is the person's too
        if isinstance(node, ast.Name | ast.Attribute):
            yield node
            continue
        todo.extend(ast.iter_child_nodes(node))


def _found(source: str) -> list[str]:
    out = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name not in _LEVELS or (name != "log_failure" and not (isinstance(node.func, ast.Attribute) and re.search("log", ast.unparse(node.func.value), re.I))):
            continue
        out += [ast.unparse(v) for v in _values(node) if (v.attr if isinstance(v, ast.Attribute) else v.id) in _TYPED]
    return out


def test_no_warning_names_what_was_typed():
    found = {(p.relative_to(ROOT).as_posix(), v) for p in sorted((ROOT / "src").rglob("*.py")) for v in _found(p.read_text(encoding="utf-8"))}
    assert found - set(_ALLOWED) == set(), "say its length (src/utils/log_typed_text.text_said) or an id, with quotes_input=True"
    assert set(_ALLOWED) - found == set(), "an allowed value that is gone: take it off the list"


@pytest.mark.parametrize("line,caught", [
    ('log_failure(_LOG, f"x failed for {page.title}", exc)', True), ('_LOG.warning("x %s", query)', True),
    ('_LOG.warning("x %s", str(q)[:9])', True), ('_LOG.warning("x %s", text_said(query))', False), ('_LOG.info("x %s", query)', False),
])
def test_the_guard_sees_the_value(line, caught):
    assert bool(_found(line)) is caught


def test_a_failed_import_keeps_its_reason_and_not_the_folder(journal):
    log = logging.getLogger("oo.test.row1647.names")
    handler = errorlog._JsonlErrorHandler()
    log.propagate = False   # another test can have left the journal's own handler on the root logger
    log.addHandler(handler)
    try:
        for i, folder in enumerate((f"/media/{SECRET}", "/media/" + f"{SECRET}/" * 60)):   # the second is longer than a record's message
            try:
                raise ValueError(f"{folder} is not a folder on this machine.")
            except ValueError as exc:
                secret_scrub.log_failure(log, f"import item {i} failed", exc)
    finally:
        log.removeHandler(handler)
    text = journal.read_text(encoding="utf-8")
    first, second = (json.loads(x) for x in text.splitlines())
    assert "Zed" not in text and first["message"].startswith(f"import item 0 failed: ValueError: {REMOVED} is not a folder on this machine."), text
    assert second["message"].startswith(f"import item 1 failed: ValueError: {REMOVED}") and "in test_a_failed" in second["traceback_tail"], text


@pytest.mark.parametrize("said,left", [
    ("ValueError: {} is not a folder to restore from.", "ValueError: {} is not a folder to restore from."),
    ("ValueError: Not enough free space for the volume backup: needs about 9 GB, only 1 GB free at {}. Free up space or choose another location.",
     "ValueError: Not enough free space for the volume backup: needs about 9 GB, only 1 GB free at {}. Free up space or choose another location."),
    ("NotARegularFile: changed while it was being opened: {}", "NotARegularFile: changed while it was being opened: {}"),
    ("FileNotFoundError: [Errno 2] No such file or directory: '{}' -> '{}'", "FileNotFoundError: [Errno 2] No such file or directory: '{}' -> '{}'"),
    ("could not copy {} for a reason nobody listed", "could not copy {}"),
    ("data drive: disconnected {{'path': '{}', 'during': 'fetch'}}", "data drive: disconnected {{'path': '{}', 'during': 'fetch'}}"),
])
@pytest.mark.parametrize("folder", [f"/media/{SECRET}/it's a b", f"E:\\{SECRET}\\a b", f"\\\\nas\\{SECRET}\\a b", f"~/{SECRET}"])
def test_a_folder_goes_from_any_sentence(said, left, folder):
    assert without_paths(f"a job failed: {said.format(folder, folder)}") == f"a job failed: {left.format(REMOVED, REMOVED)}"
    again = without_paths(said.format(folder, folder))
    assert without_paths(again) == again


@pytest.mark.parametrize("folder", [f"/media/{SECRET}", f"E:\\{SECRET}\\x", f"\\\\nas\\{SECRET}\\x", f"//nas/{SECRET}/x"])
def test_a_folder_goes_from_an_operating_systems_error(folder):
    said = str(FileNotFoundError(2, "No such file or directory", folder))
    assert without_paths(f"x failed: {said}") == f"x failed: [Errno 2] No such file or directory: '{REMOVED}'"


def test_a_damaged_record_does_not_stop_the_reading():
    entry = {"logger": ["x"], "message": "/media/x"}
    assert errorlog._without_typed(entry) == entry


def test_a_folder_cut_in_the_middle_goes_too():
    assert without_paths(f"data drive: disconnected {{'path': '/media/{SECRET}") == f"data drive: disconnected {{'path': '{REMOVED}"


@pytest.mark.parametrize("text", [
    "unhandled error on GET /api/articles/7: ValueError", "Max retries exceeded with url: /w/api.php?action=query", "fetch failed for https://x.org/a/b",
    "read 3/4 of the pages at 5 km/h", "n / a", "<b>x</b>", "ratio 1 / 2", "re-index 12:30:05", "HTTP 404 GET /x",
])
def test_what_is_not_a_folder_stays(text):
    assert without_paths(text) == text


def test_the_apps_own_files_keep_their_place(tmp_path, monkeypatch):
    monkeypatch.setattr("src.paths.data_dir_path", lambda: tmp_path)
    got = without_paths(f"[Errno 28] No space left on device: '{tmp_path}/keys/a.key'; {ROOT}/src/x.py; {tmp_path}2/b")
    assert got == f"[Errno 28] No space left on device: '<data>/keys/a.key'; <app>/src/x.py; {REMOVED}"


@pytest.mark.parametrize("unit", ["7", "a", "Error: ", "File: ", ": ", "/a ", "'/a", "/a is a link ", "\\\\", "\u4e00", "host1.org: ConnectionError: timed out; "])
def test_a_long_line_takes_no_time(unit):
    text = "ValueError: " + unit * (20_000 // len(unit))
    began = time.monotonic()
    without_paths(text)
    without_paths(text[::-1])
    assert time.monotonic() - began < 2


def test_a_frame_that_shows_such_a_raise_is_left():
    line = '  File "/app/x.py", line 3, in f\n    raise ValueError(f"{p} is not a folder on this machine.")\n'
    assert without_paths(line) == line


def test_the_marker_is_the_one_the_tests_look_for():
    assert REMOVED == "(text removed, row 1647)"


def test_a_browser_error_that_quotes_a_refusal_loses_the_folder(tmp_path, monkeypatch):
    """The page reports an error nobody caught with the server's own sentence, which can name a folder a person chose."""
    monkeypatch.setattr(errorlog, "_log_path", lambda: tmp_path / "app_errors.jsonl")
    said = "/media/Zed Quarrel is not a folder on this machine."
    errorlog.note_frontend_error("unhandledrejection", said, source="http://127.0.0.1:8000/static/app-core.js", endpoint="/api/backup/plan")
    raw = (tmp_path / "app_errors.jsonl").read_text(encoding="utf-8")
    assert "Quarrel" not in raw and "is not a folder on this machine." in raw and "/api/backup/plan" in raw, raw
    old = {"at": "x", "level": "FRONTEND", "logger": "frontend", "message": said, "endpoint": "/api/backup/plan"}
    new = errorlog._without_typed(old)
    assert "Quarrel" not in new["message"] and new["endpoint"] == "/api/backup/plan" and errorlog._without_typed(new) == new


def test_a_record_that_loses_a_folder_is_still_counted_as_locked():
    old = {"at": "x", "level": "ERROR", "logger": "src.x", "message": "copy failed at /media/u/x: database is locked"}
    new = errorlog._without_typed(old)
    assert "/media" not in new["message"] and new["locked"] is True and errorlog._without_typed(new) == new


@pytest.mark.parametrize("start", ["a/Zed Quarrel/b.oobak", "Quarrel case.oobak"])
def test_a_tail_cut_inside_a_folders_name_loses_that_line(start):
    rest = '\nTraceback (most recent call last):\n  File "/app/src/x.py", line 3, in f\n    g()\nValueError: 1'
    tail = f"{start} is not a folder to restore from." + "." * 2000
    tail = tail[: 1500 - len(rest)] + rest
    new = errorlog._without_typed({"at": "x", "level": "ERROR", "logger": "src.x", "message": "failed", "traceback_tail": tail})
    assert "Quarrel" not in new["traceback_tail"] and new["traceback_tail"].endswith(rest) and errorlog._without_typed(new) == new
