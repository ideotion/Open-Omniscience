"""Row 1241 (R1112, R1131): the app's other logs say a length, a count or an id for what a person typed or chose (a source
search, a discovery topic, group and source names, tag patterns, tags, metadata, a Wikipedia page's title, the data folder's
path, the addresses discovery found, the words of an error over typed text), never the text; and the lines 0.2.0 to 0.6.0
wrote are rewritten at the server's start, keeping each line's time and the file's line count."""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import os
from pathlib import Path

import pytest

from src.utils import log_typed_scrub as typed
from src.utils.log_typed_scrub import MARKER_NAME, REMOVED, scrub_typed_logs, scrubbed
from src.utils.log_typed_text import body_said, text_said

REPO = Path(__file__).resolve().parent.parent
MARK = "kingfisher-typed-4411"
_R = REMOVED.decode()


def _line(logger: str, level: str, msg: str) -> str:
    return f"2026-11-02 09:00:00 - {logger} - {level} - {msg}\n"


# Each version's own shapes (0.2.0 to 0.6.0), the typed value MARK in every one.
OLD = {
    "source_management_api.log": [
        _line("source_management_api", "INFO", f"List sources: enabled=None tags={MARK} langs=None countries=None types=None q=None"),
        _line("source_management_api", "INFO", f"Search sources: query={MARK}"),
        _line("source_management_api", "INFO", f"Discover sources by topic: {MARK}"),
        _line("source_management_api", "INFO", f"Add discovered sources: 3 sources, group={MARK}"),
        _line("source_management_api", "INFO", f"Create group request: {{'name': '{MARK}'}}"),
        _line("source_management_api", "INFO", f"Update group request: group_id=4, data={{'name': '{MARK}'}}"),
        _line("source_management_api", "INFO", f"Create tag-based group: {MARK} with pattern {MARK}"),
        _line("source_management_api", "INFO", f"Create metadata request: source_id=2, data={{'{MARK}': 1}}"),
        _line("source_management_api", "INFO", f"Update metadata request: source_id=2, data={{'note': '{MARK}'}}"),
        _line("source_management_api", "INFO", f"Batch add tags: ['{MARK}'] to [1, 2]"),
        _line("source_management_api", "INFO", f"Batch remove tags: ['{MARK}'] from [1, 2]"),
        _line("source_management_api", "INFO", f"Create source request: {{'name': '{MARK}', 'domain': 'x.org'}}"),
        _line("source_management_api", "INFO", f"Update source request: source_id=9, data={{'name': '{MARK}'}}"),
    ],
    "source_manager.log": [
        _line("source_manager", "INFO", f"Created new group: {MARK}"),
        _line("source_manager", "WARNING", f"Group with name {MARK} already exists"),
        _line("source_manager", "INFO", f"Updated group: {MARK} (ID: 4)"),
        _line("source_manager", "INFO", f"Deleted group: {MARK} (ID: 4)"),
        _line("source_manager", "INFO", f"Added 3 sources to group {MARK}"),
        _line("source_manager", "INFO", f"Removed 3 sources from group {MARK}"),
        _line("source_manager", "INFO", f"Created tag-based group: {MARK} with pattern {MARK}"),
        _line("source_manager", "INFO", f"Updated tag-based group {MARK} with new pattern {MARK}"),
        _line("source_manager", "INFO", f"Added tags ['{MARK}'] to 2 sources"),
        _line("source_manager", "INFO", f"Removed tags ['{MARK}'] from 2 sources"),
        _line("source_manager", "INFO", f"Created new source: {MARK} ({MARK}.org)"),
        _line("source_manager", "INFO", f"Updated source: {MARK} (ID: 9)"),
        _line("source_manager", "INFO", f"Deleted source: {MARK} (ID: 9)"),
        _line("source_manager", "INFO", f"Added source {MARK} to 2 groups"),
        _line("source_manager", "INFO", f"Removed source {MARK} from 2 groups"),
        _line("source_manager", "WARNING", f"Source with domain {MARK}.org already exists"),
        _line("source_manager", "WARNING", f"Source with domain {MARK}.org and this feed already exists"),
        _line("source_manager", "INFO", f"Exported 4 sources to /home/{MARK}/s.yml"),
    ],
    "duckduckgo.log": [
        _line("duckduckgo", "INFO", f"Searching DuckDuckGo for: {MARK} site:news OR site:media OR site:journal"),
        _line("duckduckgo", "INFO", f"Found 7 results for query: {MARK} site:news OR site:media OR site:journal"),
        _line("duckduckgo", "INFO", f"Discovered 2 sources for topic: {MARK}"),
        _line("duckduckgo", "INFO", f"Discovered 1 potential RSS feeds for https://{MARK}.org/"),
        _line("duckduckgo", "INFO", f"Valid RSS feed found: https://{MARK}.org/rss"),
        _line("duckduckgo", "INFO", f"Found RSS feed for {MARK}.org: https://{MARK}.org/rss"),
        _line("duckduckgo", "WARNING", f"No RSS feed found for {MARK}.org"),
        _line("duckduckgo", "INFO", f"Ethical fetch refused or failed for https://{MARK}.org/: timed out"),
        _line("duckduckgo", "ERROR", f"Unexpected error discovering sources for topic '{MARK}'")
        + "Traceback (most recent call last):\n"
        + '  File "/app/src/services/duckduckgo.py", line 660, in discover_sources_by_topic\n'
        + "    results = self.search(query)\n"
        + f"ValueError: bad {MARK}\n",
        _line("duckduckgo", "ERROR", f"DuckDuckGo search failed: HTTPError for {MARK}"),
    ],
    "api.keyword.log": [
        _line("api.keyword", "ERROR", f"Error processing text: KeyError: '{MARK}'")
        + "Traceback (most recent call last):\n"
        + '  File "/app/src/api/keyword_management.py", line 190, in process_text\n'
        + "    out = processor.process(text, language)\n"
        + f"KeyError: '{MARK}'\n",
        _line("api.keyword", "ERROR", f"Error extracting keywords: {MARK}"),
    ],
    "api.log": [
        _line("api", "INFO", f"List sources request (limit=50 offset=0 fields={MARK})"),
        _line("api.wiki", "INFO", f"the wiki lane has no database file yet; enwiki:{MARK} was not pinned"),
        _line("api.wiki", "WARNING", f"could not pin enwiki:{MARK} to the HOT tier: ValueError: x")
        + "ValueError: x\n"
        + '  File "/app/src/api/wiki.py", line 230, in _pin_to_hot\n',
        _line("api.unlock", "INFO", f"data location recorded: /home/{MARK}/data"),
        _line("api.keyword", "ERROR", f"Error getting word frequencies: {MARK}"),
        _line("api", "WARNING", f"data-dir persistence: Your corpus is being written to /home/{MARK}/data: it is a RAM disk."),
        _line("api", "WARNING", f"data folder: The data folder (/home/{MARK}) is your home folder. The app keeps working."),
        _line("api", "WARNING", f"data folder: The library in the default folder, /home/{MARK}/a, is the one opened. Another folder, /b, is"),
    ],
}

NEW = {
    "source_management_api.log": [
        _line("source_management_api", "INFO",
              "List sources: enabled=None tags=none langs=length=2 countries=none types=none q=length=4"),
        _line("source_management_api", "INFO", "Search sources: query=length=9"),
        _line("source_management_api", "INFO", "Batch add tags: n=2 to [1, 2]"),
        _line("source_management_api", "INFO", "Create source request: fields=3"),
        _line("source_management_api", "INFO", "Update source request: source_id=9, data=fields=1"),
        _line("source_management_api", "INFO", "Create tag-based group: name length=3 with pattern length=5"),
        _line("source_management_api", "INFO", "Get source request: source_id=3"),
    ],
    "source_manager.log": [
        _line("source_manager", "INFO", "Added 3 sources to group (ID: 4)"),
        _line("source_manager", "INFO", "Updated tag-based group (ID: 4): new pattern length=5"),
        _line("source_manager", "INFO", "Added tags (n=2) to 2 sources"),
        _line("source_manager", "INFO", "Added source (ID: 9) to 2 groups"),
        _line("source_manager", "INFO", "Created new source (ID: 9): name length=4, domain length=7"),
        _line("source_manager", "INFO", "Exported 4 sources to a file"),
    ],
    "duckduckgo.log": [
        _line("duckduckgo", "INFO", "Searching DuckDuckGo: query length=40"),
        _line("duckduckgo", "WARNING", "No RSS feed found for a source"),
        _line("duckduckgo", "WARNING", "No RSS feed found for a source (2 of 5)"),
        _line("duckduckgo", "INFO", "Found an RSS feed for a source (1 of 5)"),
        _line("duckduckgo", "ERROR", "DuckDuckGo search failed: HTTPError: its text is withheld")
        + "HTTPError: its text is withheld\n",
    ],
    "api.keyword.log": [
        _line("api.keyword", "ERROR", "Error processing text: KeyError: its text is withheld")
        + "KeyError: its text is withheld\n"
        + '  File "/app/src/api/keyword_management.py", line 190, in process_text\n',
    ],
    "api.log": [
        _line("api", "INFO", "List sources request (limit=50 offset=0 fields=none)"),
        _line("api.wiki", "INFO", "the wiki lane has no database file yet; a page (length=12) was not pinned"),
        _line("api.wiki", "WARNING", "could not pin a page (length=12) to the HOT tier: ValueError: its text is withheld"),
        _line("api.unlock", "INFO", "data location recorded"),
        _line("api", "INFO", "Search request: length=4, kind=words, limit=20, offset=0"),
        _line("api", "WARNING", "data-dir persistence: " + typed.PERSISTENCE_SAID.decode()),
        _line("api", "WARNING", "data folder: " + typed.SCOPE_SAID.decode()),
        _line("api", "WARNING", "data folder: " + typed.LEFT_ASIDE_SAID.decode()),
    ],
}


@pytest.mark.parametrize("name", sorted(OLD))
def test_every_old_shape_loses_its_text_and_keeps_its_lines(name):
    data = "".join(OLD[name]).encode()
    new, n = scrubbed(data, name)
    text = new.decode()
    assert MARK not in text, text
    assert n >= len(OLD[name]), (n, text)
    assert new.count(b"\n") == data.count(b"\n")  # R1131: the line count is kept
    for old_line, new_line in zip(data.decode().splitlines(), text.splitlines(), strict=True):
        if old_line.startswith("2026-"):
            assert new_line[:19] == old_line[:19]  # each record keeps its time
    assert scrubbed(new, name) == (new, 0)  # a rewritten line is never matched again


def test_a_value_that_held_a_line_break_loses_every_line_it_spilled_onto():
    data = (_line("source_management_api", "INFO", f"Discover sources by topic: first {MARK}")
            + f"second {MARK}\nthird {MARK}\n"
            + _line("source_management_api", "INFO", "Get source request: source_id=3")).encode()
    new, n = scrubbed(data, "source_management_api.log")
    assert MARK not in new.decode() and n == 3
    assert new.decode().splitlines()[1:3] == [_R, _R]
    assert new.decode().endswith("Get source request: source_id=3\n")


def test_an_error_keeps_its_frames():
    data = OLD["api.keyword.log"][0].encode()
    new, _ = scrubbed(data, "api.keyword.log")
    lines = new.decode().splitlines()
    assert lines[1] == "Traceback (most recent call last):"
    assert lines[2].startswith('  File "/app/src/api/keyword_management.py", line 190')
    assert lines[3] == "    out = processor.process(text, language)"
    assert lines[4] == _R


@pytest.mark.parametrize("name", sorted(NEW))
def test_the_new_shapes_are_left_as_they_are(name):
    data = "".join(NEW[name]).encode()
    assert scrubbed(data, name) == (data, 0)


def test_other_loggers_lines_in_api_log_are_kept():
    data = (_line("api.library", "INFO", f"data location recorded: {MARK}")  # another logger's words: not this rule's
            + _line("api", "INFO", f"Created new group: {MARK}")).encode()
    assert scrubbed(data, "api.log") == (data, 0)


def _folder(tmp_path: Path) -> Path:
    for name, lines in OLD.items():
        (tmp_path / name).write_text("".join(lines), encoding="utf-8")
    (tmp_path / "duckduckgo.log.1").write_text("".join(OLD["duckduckgo.log"]), encoding="utf-8")
    return tmp_path


def test_a_pass_rewrites_every_file_and_its_rotations_then_records_it(tmp_path: Path):
    folder = _folder(tmp_path)
    if os.name != "nt":
        os.chmod(folder / "api.log", 0o640)
    state = scrub_typed_logs(folder)
    assert state["done"] is True and state["left"] == [] and state["rewritten"] == 6, state
    for name in (*OLD, "duckduckgo.log.1"):
        assert MARK not in (folder / name).read_text(encoding="utf-8"), name
    if os.name != "nt":
        assert (folder / "api.log").stat().st_mode & 0o777 == 0o640
    marker = json.loads((folder / MARKER_NAME).read_text(encoding="utf-8"))
    assert marker["row"] == 1241 and MARK not in json.dumps(marker)
    again = scrub_typed_logs(folder)
    assert again["done"] is True and again["files"] == 0 and again["rewritten"] == 0  # read clean before: not read again


def test_a_file_that_changes_after_the_pass_is_read_again(tmp_path: Path):
    folder = _folder(tmp_path)
    scrub_typed_logs(folder)
    with (folder / "source_manager.log").open("a", encoding="utf-8") as fh:
        fh.write(_line("source_manager", "INFO", f"Created new group: {MARK}"))
    state = scrub_typed_logs(folder)
    assert state["rewritten"] == 1 and MARK not in (folder / "source_manager.log").read_text(encoding="utf-8")


def test_a_file_that_cannot_be_rewritten_is_named_and_the_marker_is_not_written(tmp_path: Path, monkeypatch):
    folder = _folder(tmp_path)

    def refuse(*_a, **_k):
        raise OSError("refused")

    monkeypatch.setattr(typed, "_replace_keeping_mode", refuse)
    state = scrub_typed_logs(folder)
    assert state["done"] is False and "source_manager.log" in state["left"], state
    assert not (folder / MARKER_NAME).exists()
    assert MARK in (folder / "source_manager.log").read_text(encoding="utf-8")  # the old bytes, whole: never half a rewrite


def test_a_rewrite_that_does_not_check_out_is_never_written(tmp_path: Path, monkeypatch):
    folder = _folder(tmp_path)
    real = typed.scrubbed
    monkeypatch.setattr(typed, "scrubbed", lambda d, n: (real(d, n)[0] + b"extra\n", 1) if MARK.encode() in d else real(d, n))
    state = scrub_typed_logs(folder)
    assert state["done"] is False and len(state["left"]) == 6, state
    assert MARK in (folder / "api.log").read_text(encoding="utf-8")


@pytest.mark.skipif(not hasattr(os, "link"), reason="no hard links")
def test_a_second_hard_link_is_named_not_rewritten(tmp_path: Path):
    folder = _folder(tmp_path)
    try:
        os.link(folder / "source_manager.log", tmp_path.parent / f"{tmp_path.name}-other-name")
    except OSError:
        pytest.skip("this volume refuses hard links")
    state = scrub_typed_logs(folder)
    assert "source_manager.log" in state["left"] and not (folder / MARKER_NAME).exists()


def test_the_server_start_runs_both_passes(tmp_path: Path, monkeypatch):
    from src.utils import logging_config as lc

    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    _folder(tmp_path)
    name = "test_row1241_api"
    try:
        lg = lc.setup_logging(name, "api.log")
        lg.info("before")
        lc.scrub_api_log_for_server(name, "api.log")
        for f in OLD:
            assert MARK not in (tmp_path / f).read_text(encoding="utf-8"), f
        lg.info("after")  # the handler reopens its file
        assert "after" in (tmp_path / "api.log").read_text(encoding="utf-8")
    finally:
        for h in list(logging.getLogger(name).handlers):
            h.close()
        logging.getLogger(name).handlers.clear()


def test_health_names_files_left(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.main import app
    from src.utils import log_query_scrub

    monkeypatch.setitem(log_query_scrub.STATE, "done", True)  # the start's passes already ran: the lifespan does not run them again
    monkeypatch.setitem(typed.STATE, "done", False)
    monkeypatch.setitem(typed.STATE, "left", ["duckduckgo.log.2"])
    with TestClient(app) as client:
        body = client.get("/api/health").json()
    assert body.get("log_typed_text_left") == ["duckduckgo.log.2"]


def test_the_helpers_say_a_length_a_count_or_a_field_count_only():
    assert text_said(MARK) == f"length={len(MARK)}"
    assert text_said([MARK, MARK]) == "n=2" and text_said(None) == "none"
    assert body_said({MARK: MARK, "name": MARK}) == "fields=2" and body_said(None) == "fields=0"
    assert MARK not in text_said(MARK) + body_said({MARK: 1})


def test_an_error_over_typed_text_is_its_class_only(caplog):
    from src.monitoring.secret_scrub import log_failure

    lg = logging.getLogger("test_row1241_errors")
    try:
        raise KeyError(MARK)
    except KeyError as exc:
        with caplog.at_level(logging.ERROR, logger=lg.name):
            log_failure(lg, "Error processing text", exc, quotes_input=True)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert MARK not in text and "Error processing text: KeyError: its text is withheld" in text, text


def test_discovery_logs_no_topic_and_no_address(caplog, monkeypatch):
    from src.services import duckduckgo as ddg

    s = ddg.DuckDuckGoSearch.__new__(ddg.DuckDuckGoSearch)
    monkeypatch.setattr(ddg.DuckDuckGoSearch, "search", lambda self, q, *a, **k: [{"url": f"https://{MARK}.org/"}])
    monkeypatch.setattr(ddg.DuckDuckGoSearch, "discover_rss_feeds", lambda self, url, *a, **k: [f"https://{MARK}.org/rss"],
                        raising=False)
    with caplog.at_level(logging.DEBUG, logger="duckduckgo"), contextlib.suppress(Exception):
        s.discover_sources_by_topic(MARK)  # only the lines it wrote are under test
    assert caplog.records and MARK not in "\n".join(r.getMessage() for r in caplog.records)


# ---- the guard: a log call in these modules puts a typed value in only through the helpers ----------------------------

GUARDED = ("src/api/source_management.py", "src/database/source_manager.py", "src/services/duckduckgo.py",
           "src/api/keyword_management.py", "src/api/wiki.py", "src/api/unlock.py")
#: What a log call there may interpolate besides the helpers' answers, ``len(...)`` and an ``.id``: ids, counts, numbers,
#: booleans and the app's own words, each read in the code.
SAFE = {
    "source_id", "group_id", "source_ids", "group_ids", "priority", "rate_limit_ms", "result", "added_count", "removed_count",
    "updated_count", "added", "updated", "skipped", "tag_based", "enabled",
    "place",  # a source's place in the list discovery goes through
    "wiki",  # an edition code through _validated_wiki
    "payload.kind",  # a dump kind the request model limits
    "cls._REDIRECT_TARGET_PARAM",  # a constant
    "rec['busy']", "_said", "(said if said.startswith(name) else f'{name}: {said}').splitlines()[0][:200]",  # unlock's own records
}
_HELPERS = {"text_said", "body_said", "error_said", "len"}
_LEVELS = {"info", "warning", "error", "debug", "critical", "exception", "log"}
#: ``log_failure`` calls there that keep the error's words (no ``quotes_input``), each read: none of them runs over text a person
#: typed (a settings write, a dump of a validated edition, the unlock's own steps). A new one must choose.
WORDS_KEPT = {
    ("source_management.py", "'adopted the overlay but could not persist the preference'"),
    ("keyword_management.py", "'Error getting categories'"),
    ("wiki.py", "f'the {payload.kind} dump download for {wiki} was refused at start'"),
    ("wiki.py", "f'the dump index build for {wiki} was refused at start'"),
    *(("unlock.py", repr(w)) for w in (
        "could not engage airplane mode after a failed open at start", "the library did not open after the answer at start",
        "could not read the data folder's scope", "could not install the airplane socket guard at unlock",
        "post-unlock startup upkeep could not be started", "could not record the recovery notice",
        "encrypt in place: could not close the columnar serves", "could not clear the recovery notice",
        "could not engage airplane mode at unlock", "post-unlock startup upkeep failed", "could not read the init_db step record",
        "could not record unlock timing", "engine dispose after a failed open at start failed",
        "the encryption at start stopped after the library was encrypted", "engine dispose after a failed unlock finish failed")),
}


def _message_values(first: ast.expr) -> list[ast.expr]:
    """What a message puts in: an f-string's values; a constant nothing; anything else (``"..." % x``, ``"..." + x``,
    ``FMT.format(...)``, a name) is itself the value, read whole."""
    if isinstance(first, ast.JoinedStr):
        return [v.value for v in first.values if isinstance(v, ast.FormattedValue)]
    if isinstance(first, ast.Constant):
        return []
    return [first]


def _interpolated(tree: ast.AST, module: str = "", unchosen: list | None = None):
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr in _LEVELS and "log" in ast.unparse(f.value).lower():
            args = list(n.args)
            if f.attr == "log" and args:
                args = args[1:]  # logger.log(level, msg, ...)
        elif isinstance(f, ast.Name) and f.id == "log_failure" and len(n.args) > 1:
            args = [n.args[1]]
            quoted = any(k.arg == "quotes_input" and isinstance(k.value, ast.Constant) and k.value.value is True
                         for k in n.keywords)
            if unchosen is not None and not quoted and (module, ast.unparse(n.args[1])) not in WORDS_KEPT:
                unchosen.append(f"{module}:{n.lineno}: {ast.unparse(n.args[1])}")
        else:
            continue
        if not args:
            continue
        yield n.lineno, _message_values(args[0]) + list(args[1:])


def _allowed(v: ast.expr) -> bool:
    if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id in _HELPERS:
        return True
    if isinstance(v, ast.Attribute) and v.attr == "id":
        return True
    if isinstance(v, ast.Constant):
        return True
    if isinstance(v, ast.BinOp) and isinstance(v.op, ast.Add):  # the app's own words joined: each part read
        return _allowed(v.left) and _allowed(v.right)
    if isinstance(v, ast.IfExp):  # the condition is not written, only the chosen words
        return _allowed(v.body) and _allowed(v.orelse)
    return ast.unparse(v) in SAFE


@pytest.mark.parametrize("path", GUARDED)
def test_no_log_call_puts_typed_text_in_verbatim(path):
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    unchosen: list[str] = []
    bad = [f"{path}:{line}: {ast.unparse(v)}" for line, vals in _interpolated(tree, Path(path).name, unchosen) for v in vals
           if not _allowed(v)]
    assert not bad, ("a log line here interpolates a value that may be typed text: say it through text_said/body_said "
                     "(src/utils/log_typed_text.py), or add it to SAFE with why it is not typed (row 1241):\n" + "\n".join(bad))
    assert not unchosen, ("a log_failure here keeps the error's words: pass quotes_input=True when it runs over typed text, or "
                          "add it to WORDS_KEPT with why it does not (row 1241):\n" + "\n".join(unchosen))


def test_the_guard_finds_a_verbatim_value():
    tree = ast.parse('logger.info(f"Created group: {name}")\nlogger.info("x %s", topic)\nlog_failure(logger, f"pin {title}", e)\n'
                     'logger.warning(FEED_HELD.format(domain=domain))\nlogger.info("x %s" % q)\nself.logger.info("y " + tag)\n'
                     'log.error(f"{who}")\nlogger.log(20, "z %s", pattern)\n')
    unchosen: list[str] = []
    bad = [ast.unparse(v) for _, vals in _interpolated(tree, "x.py", unchosen) for v in vals if not _allowed(v)]
    assert bad == ["name", "topic", "title", "FEED_HELD.format(domain=domain)", "'x %s' % q", "'y ' + tag", "who", "pattern"], bad
    assert unchosen == ["x.py:3: f'pin {title}'"]


def test_the_list_route_logs_no_raw_fields():
    src = (REPO / "src/api/main.py").read_text(encoding="utf-8")
    assert 'logger.info("List sources request (limit=%s offset=%s fields=%s)", limit, offset, text_said(fields))' in src


def test_the_panic_wipe_takes_this_marker_as_the_apps(tmp_path: Path):
    """R1131: the wipe is unchanged: the new marker is erased with the logs, never kept and named as someone else's file."""
    from src.safety import crypto_erase
    from tests.test_panic_wipe_audit_logs_row1238 import _stub_track

    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "source_manager.log").write_bytes(b"x\n")
    (audit / MARKER_NAME).write_bytes(b"{}")
    a = crypto_erase._erase_audit_logs(audit, _stub_track, None, whole=False)
    assert a["kept"] == [] and a["overwritten"] == 2, a


def test_an_indented_line_that_is_not_a_frame_loses_its_words():
    data = (_line("api.keyword", "ERROR", f"Error processing text: {MARK}") + f"    {MARK} continued\n").encode()
    new, n = scrubbed(data, "api.keyword.log")
    assert MARK not in new.decode() and n == 2


def test_a_rewrite_whose_result_would_be_rewritten_again_is_never_written(tmp_path: Path, monkeypatch):
    folder = _folder(tmp_path)
    monkeypatch.setattr(typed, "scrubbed", lambda d, n: (d, 1))  # claims a change, changes nothing: the check catches it
    state = scrub_typed_logs(folder)
    assert state["done"] is False and len(state["left"]) == 6 and not (folder / MARKER_NAME).exists(), state


def test_a_file_that_changed_while_it_was_read_is_named(tmp_path: Path, monkeypatch):
    from tests.os_scope import scope_os

    folder = _folder(tmp_path)
    real = os.fstat

    def grown(fd):
        st = real(fd)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size + 1,
                               int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))

    scope_os(monkeypatch, typed, fstat=grown)
    state = scrub_typed_logs(folder)
    assert state["done"] is False and len(state["left"]) == 6, state
    assert MARK in (folder / "source_manager.log").read_text(encoding="utf-8")


def test_the_server_start_closes_the_other_loggers_files_too(tmp_path: Path, monkeypatch):
    """Windows refuses to replace an open file: the discovery logger's own handler is closed for the rewrite and reopens after."""
    from src.utils import logging_config as lc

    monkeypatch.setattr(lc, "AUDIT_DIR", tmp_path)
    _folder(tmp_path)
    lg = logging.getLogger("duckduckgo")
    h = logging.FileHandler(tmp_path / "duckduckgo.log", encoding="utf-8")
    lg.addHandler(h)
    try:
        lg.warning("held open")
        assert h.stream is not None
        lc.scrub_api_log_for_server("test_row1241_closing", "api.log")
        assert h.stream is None  # closed for the rewrite; the next record reopens it
        lg.warning("after the rewrite")
        text = (tmp_path / "duckduckgo.log").read_text(encoding="utf-8")
        assert MARK not in text and "after the rewrite" in text
    finally:
        lg.removeHandler(h)
        h.close()
        for x in list(logging.getLogger("test_row1241_closing").handlers):
            x.close()
