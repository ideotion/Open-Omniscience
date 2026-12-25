"""Row 1341: a feed is read in a process of its own, held to time, memory and size limits.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The limits are tried on the real child script beside a stand-in ``feed_text.py`` that does what the "feed" says (sleep, use
memory, answer too much, end), so no test depends on how fast a parser is.
"""

from __future__ import annotations

import ast
import json
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import pytest

from src.database.feed_key import feed_key
from src.database.models import FeedFetchState, Source
from src.database.session import SessionLocal, init_db
from src.ingest import (
    FetchResult,
    clear_kill_switch,
    feed_reader,
    feed_text,
    kill_switch_active,
    outcome_history,
)
from src.ingest.feed_reader import read_feed
from src.ingest.pipeline import FEED_STATUS_NOT_READ, ingest_source

_ROOT = Path(__file__).resolve().parents[1]

_RSS = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title><item><title>Zürich</title>'
    "<link>https://example.org/a</link><pubDate>Mon, 01 Jun 2026 10:00:00 GMT</pubDate></item></channel></rss>"
)

_STAND_IN = '''
import os
import socket
import subprocess
import time


def parse_feed_text(text):
    what, _, value = text.partition(" ")
    if what == "sleep":
        time.sleep(float(value))
    elif what == "busy":
        while True:
            pass
    elif what == "memory":
        held = bytearray(int(value))
        held[::4096] = b"x" * len(held[::4096])
        time.sleep(60)
    elif what == "end":
        os._exit(3)
    elif what == "raise":
        raise KeyError(value)
    elif what == "open":
        open(value).close()
    elif what == "connect":
        socket.create_connection(("127.0.0.1", int(value)), timeout=5)
    elif what == "write":
        os.close(os.open(value + ".py", os.O_WRONLY | os.O_CREAT))
    elif what == "remove":
        os.remove(value)
    elif what == "run":
        subprocess.Popen([value])
    elif what == "large":
        return {"version": "x", "entries": [{"link": "y" * 1000}] * (int(value) // 1000)}
    elif what == "environment":
        return {"version": "x", "entries": [{"link": k} for k in os.environ]}
    elif what == "odd":
        return {"version": "x", "entries": [
            {"link": 5, "published_parsed": "no"}, {"link": "\\ud800x", "updated_parsed": [1, 2]},
            {"link": "z" * 9000, "published_parsed": (99999, 1, 1, 0, 0, 0)}]}
    return {"version": "x", "entries": [{"link": text}]}
'''


@pytest.fixture(autouse=True)
def _no_child_left():
    feed_reader.stop_all()
    assert _wait(lambda: not feed_reader._LIVE)
    yield
    feed_reader.stop_all()
    assert _wait(lambda: not feed_reader._LIVE)


@pytest.fixture
def stand_in(tmp_path, monkeypatch) -> None:
    feed_reader.stop_all()
    code = _STAND_IN + textwrap.dedent('''
        class _Result(dict):
            __getattr__ = dict.__getitem__


        _parse = parse_feed_text


        def parse_feed_text(text):
            return _Result(_parse(text))
    ''')
    (tmp_path / "feed_text.py").write_text(code, encoding="utf-8")
    shutil.copy(_ROOT / "src/ingest/feed_child.py", tmp_path)
    monkeypatch.setattr(feed_reader, "_CHILD_SCRIPT", str(tmp_path / "feed_child.py"))


def _wait(done, seconds: float = 20.0) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if done():
            return True
        time.sleep(0.05)
    return bool(done())


def _pids() -> set[int]:
    return {c.pid for c in list(feed_reader._LIVE) if c.pid}


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


# ---- ordinary feeds


def test_a_feed_reads_as_the_parser_reads_it():
    read = read_feed(_RSS, titles=True)
    direct = feed_text.parse_feed_text(_RSS)
    assert (read.version, read.not_read) == ("rss20", None)
    (entry,), (want,) = read.entries, direct.entries
    assert (entry["link"], entry["title"]) == (want.link, want.title) == ("https://example.org/a", "Zürich")
    assert entry["published_parsed"] == tuple(want.published_parsed)[:6] == (2026, 6, 1, 10, 0, 0)
    assert "title" not in read_feed(_RSS).entries[0]


@pytest.mark.parametrize("text", ["", "no markup", "<html><body>a page</body></html>"])
def test_what_is_not_a_feed_has_no_entries_and_is_not_a_failure(text):
    read = read_feed(text)
    assert (read.entries, read.not_read, read.version) == ([], None, "")


def test_one_child_serves_many_feeds_and_is_replaced_in_time(monkeypatch):
    read_feed(_RSS)
    (pid,) = _pids()
    read_feed(_RSS)
    assert _pids() == {pid}
    monkeypatch.setattr(feed_reader, "_FEEDS_PER_CHILD", 3)
    assert read_feed(_RSS).not_read is None
    assert _wait(lambda: _gone(pid))
    assert read_feed(_RSS).not_read is None
    assert _pids() - {pid}


def test_an_idle_child_ends(monkeypatch):
    monkeypatch.setattr(feed_reader, "_IDLE_S", 0.3)
    read_feed(_RSS)
    assert _wait(lambda: not feed_reader._LIVE and not feed_reader._IDLE)
    assert read_feed(_RSS).not_read is None


def test_many_callers_at_once_all_get_their_own_answer(stand_in):
    got: dict[str, str] = {}

    def _one(name: str) -> None:
        got[name] = read_feed(name).entries[0]["link"]

    threads = [threading.Thread(target=_one, args=(f"feed-{i}",)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert got == {f"feed-{i}": f"feed-{i}" for i in range(12)}
    assert len(feed_reader._LIVE) <= feed_reader.MAX_CHILDREN


# ---- the limits


def test_the_time_limit_ends_the_child(stand_in, monkeypatch):
    monkeypatch.setenv("OO_FEED_MAX_SECONDS", "1")
    read_feed("first")
    (pid,) = _pids()
    started = time.monotonic()
    assert read_feed("busy").not_read == "time"
    assert time.monotonic() - started < 10
    assert _wait(lambda: _gone(pid))
    assert read_feed("again").entries[0]["link"] == "again"


def test_the_memory_limit_is_held_from_the_apps_side(stand_in, monkeypatch, tmp_path):
    # The child's own limit is left out here, as on a system that does not hold it.
    child = tmp_path / "feed_child.py"
    code = child.read_text(encoding="utf-8")
    assert code.count("    _limit_system(int(first[") == 1
    child.write_text(code.replace("    _limit_system(int(first[", "    0 and _limit_system(int(first["), encoding="utf-8")
    monkeypatch.setenv("OO_FEED_MAX_MEMORY_MB", "150")
    assert read_feed(f"memory {400 * 1024 * 1024}").not_read == "memory"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux holds the child's own limit")
def test_the_system_holds_the_memory_limit_too(stand_in, monkeypatch):
    monkeypatch.setenv("OO_FEED_MAX_MEMORY_MB", "300")
    monkeypatch.setattr(feed_reader._Child, "_in_use", lambda self: 0)
    assert read_feed(f"memory {400 * 1024 * 1024}").not_read == "memory"


def test_an_answer_past_its_size_is_not_taken(stand_in, monkeypatch):
    monkeypatch.setattr(feed_reader, "_MAX_ANSWER", 100_000)
    assert read_feed("large 200000").not_read == "size"


@pytest.mark.parametrize("what", ["end now", "raise x"])
def test_a_child_that_fails_is_a_feed_not_read(stand_in, what):
    assert read_feed(what).not_read == ("ended" if what.startswith("end") else "unreadable")
    assert read_feed("next").not_read is None


def test_a_child_that_ended_while_it_waited_costs_the_next_feed_nothing(stand_in):
    read_feed("first")
    (child,) = feed_reader._LIVE
    child._process.kill()
    assert _wait(lambda: not child.alive())
    assert read_feed("next").entries[0]["link"] == "next"


def test_an_answer_the_app_cannot_take_leaves_no_child(stand_in, monkeypatch):
    def _none(answer, titles):
        raise MemoryError

    with monkeypatch.context() as m:
        m.setattr(feed_reader, "_checked", _none)
        assert read_feed("first").not_read == "start"
    assert _wait(lambda: not feed_reader._LIVE)


def test_an_answer_with_too_many_entries_is_not_taken(monkeypatch):
    monkeypatch.setattr(feed_reader, "_MAX_ENTRIES", 1)
    row = ["a", None, None, None]
    assert feed_reader._checked(json.dumps({"entries": [row]}).encode(), False).not_read is None
    assert feed_reader._checked(json.dumps({"entries": [row, row]}).encode(), False).not_read == "size"
    child = (_ROOT / "src/ingest/feed_child.py").read_text(encoding="utf-8")
    assert "_MAX_ENTRIES = 20_000" in child and "_MAX_ENTRIES = 20_000" in Path(feed_reader.__file__).read_text(encoding="utf-8")


def test_a_large_feed_gives_its_first_entries(monkeypatch):
    long = "https://example.org/" + "новости-" * 60
    items = "".join(f"<item><link>{long}{i}</link></item>" for i in range(6000))
    read = read_feed(f'<rss version="2.0"><channel>{items}</channel></rss>')
    assert read.not_read is None
    assert 1000 < len(read.entries) < 6000
    assert [e["link"] for e in read.entries[:2]] == [long + "0", long + "1"]


def test_one_oversized_link_takes_no_other_entry_with_it():
    items = f"<item><link>https://example.org/{'a' * 3_600_000}</link></item>"
    items += "".join(f"<item><link>https://example.org/{i}</link></item>" for i in range(5))
    read = read_feed(f'<rss version="2.0"><channel>{items}</channel></rss>')
    assert [e["link"] for e in read.entries if e["link"]] == [f"https://example.org/{i}" for i in range(5)]


def test_the_wipe_refuses_feeds_until_the_switch_does(monkeypatch):
    import src.safety.crypto_erase as crypto_erase
    from src.database import after_shutdown
    from src.safety import panic_wipe
    from src.scheduler import runner

    during: list = []
    monkeypatch.setattr(runner, "pause_for_exclusive_operation", lambda *a, **k: None)
    monkeypatch.setattr(after_shutdown, "stop_jobs_and_close", lambda timeout: [])
    monkeypatch.setattr("src.database.session.dispose_engine", dict)
    monkeypatch.setattr(crypto_erase, "quick_crypto_erase",
                        lambda **_k: during.append((kill_switch_active(), read_feed(_RSS).not_read)) or {"files_wiped": 0})
    panic_wipe(confirm=True)
    assert during == [(False, "stopped")]
    assert kill_switch_active() and read_feed(_RSS).not_read == "stopped"
    clear_kill_switch()
    assert read_feed(_RSS).not_read is None


def test_a_reader_that_fails_while_starting_leaves_no_child(monkeypatch):
    pids: list[int] = []

    def _none(pid, limit):
        pids.append(int(pid))
        raise MemoryError

    with monkeypatch.context() as m:
        m.setattr(feed_reader.child_job, "limit_child_memory", _none)
        assert read_feed(_RSS).not_read == "start"
    assert _wait(lambda: not feed_reader._LIVE)
    assert pids and _wait(lambda: _gone(pids[0]))
    assert read_feed(_RSS).not_read is None


def test_every_field_of_an_answer_is_checked(stand_in):
    empty = {"published_parsed": None, "updated_parsed": None, "created_parsed": None}
    assert read_feed("odd").entries == [{"link": None, **empty}, {"link": "?x", **empty}, {"link": None, **empty}]


@pytest.mark.parametrize(
    "answer", [b"", b"nonsense", b"[]", b"{}", b'{"entries": 3}', b'{"entries": [3]}', b'{"entries": [["a", null]]}']
)
def test_an_answer_of_another_shape_is_a_feed_not_read(answer):
    assert feed_reader._checked(answer, False).not_read == "ended"


def test_the_time_allowed_grows_with_the_feed(monkeypatch):
    monkeypatch.delenv("OO_FEED_MAX_SECONDS", raising=False)
    assert feed_reader.allowed_seconds(0) == 15
    assert 55 < feed_reader.allowed_seconds(10_000_000) <= 60.5
    monkeypatch.setenv("OO_FEED_MAX_SECONDS", "5")
    assert feed_reader.allowed_seconds(10_000_000) == 5
    assert feed_reader._MAX_CHARS == feed_text.MAX_FEED_CHARS


# ---- what the child is given


@pytest.mark.parametrize("what", ["open", "write", "remove", "connect", "run"])
def test_the_child_opens_and_starts_nothing(stand_in, tmp_path, what):
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")
    with socket.create_server(("127.0.0.1", 0)) as here:
        value = {"run": sys.executable, "connect": here.getsockname()[1]}.get(what, target)
        assert read_feed(f"{what} {value}").not_read == "unreadable"
    assert target.exists() and not (tmp_path / "file.txt.py").exists()


def test_the_child_gets_none_of_the_apps_environment(stand_in, monkeypatch):
    monkeypatch.setenv("OO_SOME_SETTING", "x")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    names = {e["link"] for e in read_feed("environment").entries}
    assert names <= {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "__CF_USER_TEXT_ENCODING"}


def test_only_the_child_script_uses_the_parser():
    """No module of the app loads ``feed_text`` or calls the parser (``tests/test_machine_floor.py`` holds the same for the
    child script itself)."""
    users = []
    for path in sorted((_ROOT / "src").rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel in ("src/ingest/feed_text.py", "src/ingest/feed_child.py") or "feed_text" not in text:
            continue
        for n in ast.walk(ast.parse(text)):
            names = [a.name for a in n.names] + [getattr(n, "module", None) or ""] if isinstance(n, (ast.Import, ast.ImportFrom)) else []
            if any(x.split(".")[-1] == "feed_text" for x in names):
                users.append(f"{rel}:{n.lineno}")
    assert users == []


# ---- the end of a child


def _busy_read(out: list) -> threading.Thread:
    before = _pids()
    thread = threading.Thread(target=lambda: out.append(read_feed("busy")), daemon=True)
    thread.start()
    assert _wait(lambda: _pids() - before)
    time.sleep(0.3)
    return thread


def test_going_offline_ends_a_read_at_once_and_a_later_one_works(stand_in):
    from src.ingest import activate_kill_switch

    was = kill_switch_active()
    out: list = []
    thread = _busy_read(out)
    pids = _pids()
    started = time.monotonic()
    try:
        activate_kill_switch()
        thread.join(10)
        assert time.monotonic() - started < 5
        assert [r.not_read for r in out] == ["stopped"]
        assert _wait(lambda: all(_gone(p) for p in pids))
    finally:
        if not was:
            clear_kill_switch()
    assert read_feed("again").not_read is None


def test_no_read_starts_while_offline(monkeypatch):
    monkeypatch.setattr(feed_reader, "kill_switch_active", lambda: True)
    assert read_feed(_RSS).not_read == "stopped"
    assert not feed_reader._LIVE


def test_no_read_starts_while_a_wipe_runs():
    try:
        feed_reader.stop_all(refuse=True)
        assert read_feed(_RSS).not_read == "stopped"
        feed_reader.stop_all()
        assert read_feed(_RSS).not_read == "stopped"
    finally:
        feed_reader.stop_all(refuse=False)
    assert read_feed(_RSS).not_read is None


def test_an_accepted_wipe_ends_the_reader_and_none_starts_again(stand_in):
    """The wipe's own list of child processes (row 1337) holds the feed readers too."""
    from src.safety import children

    out: list = []
    thread = _busy_read(out)
    children.start_no_more()  # conftest clears it after the test
    try:
        children.end_every_child()
        thread.join(20)
        assert not thread.is_alive() and out[0].not_read == "stopped"
        assert read_feed(_RSS).not_read == "stopped"
        assert _wait(lambda: not feed_reader._LIVE)  # the ended reader's own thread takes it out, a moment later
    finally:
        children._NO_MORE.clear()


def test_the_shutdown_ends_the_readers_before_and_after_the_scheduler():
    text = (_ROOT / "src/api/main.py").read_text(encoding="utf-8")
    first, last = text.index("_stop_feed_readers()"), text.rindex("_stop_feed_readers()")
    assert first < text.index("get_scheduler().stop()\n    except Exception as exc:  # noqa: BLE001 - best-effort shutdown") < last


def test_the_panic_wipe_lets_go_of_the_reader_before_anything_else():
    tree = ast.parse((_ROOT / "src/safety/panic.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "panic_wipe")
    lines = {ast.unparse(n.func): n.lineno for n in ast.walk(fn) if isinstance(n, ast.Call)}
    assert lines["reader.stop_all"] < lines["_latch"]


def test_a_reader_that_cannot_start_is_said(monkeypatch):
    feed_reader.stop_all()

    def _none(*a, **k):
        raise OSError("no more processes")

    monkeypatch.setattr(feed_reader.subprocess, "Popen", _none)
    assert read_feed(_RSS).not_read == "start"


@pytest.mark.parametrize("state", ["idle", "busy"])
def test_no_child_outlives_the_app(stand_in, state):
    """The app is ended with no chance to tidy up; the child it left goes by itself."""
    code = textwrap.dedent(f'''
        import os, sys, threading, time
        sys.path.insert(0, {str(_ROOT)!r})
        os.environ["OO_FEED_MAX_SECONDS"] = "2"
        from src.ingest import feed_reader
        feed_reader._CHILD_SCRIPT = {feed_reader._CHILD_SCRIPT!r}
        feed_reader.read_feed("first")
        (child,) = feed_reader._LIVE
        if {state!r} == "busy":
            threading.Thread(target=feed_reader.read_feed, args=("busy",), daemon=True).start()
            time.sleep(0.5)
        print(child.pid, flush=True)
        os._exit(1)
    ''')
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, cwd=_ROOT)
    pid = int(done.stdout.split()[-1])
    assert _wait(lambda: _gone(pid), 30)


# ---- the collector


class _Fetcher:
    def __init__(self, body: str):
        self.body = body
        self.asked: list[str] = []

    def fetch(self, url, **kwargs):
        self.asked.append(url)
        return FetchResult(
            requested_url=url, final_url=url, status_code=200, content=self.body, content_type="application/rss+xml",
            fetched_at=datetime.now(UTC), etag='"new"',
        )


def _pass(body: str, *, before: dict | None = None):
    init_db()
    host = f"feed-{uuid.uuid4().hex[:10]}.example.org"
    with SessionLocal() as s:
        src = Source(name=host, domain=host, rss_url=f"https://{host}/feed.xml", enabled=True, status="qualified")
        s.add(src)
        s.commit()
        if before:
            s.add(FeedFetchState(source_id=src.id, **before))
            s.commit()
        fetcher = _Fetcher(body)
        tally = ingest_source(s, src, fetcher=fetcher)
        s.refresh(src)
        state = s.get(FeedFetchState, src.id)
        row = None if state is None else (state.last_status, state.consecutive_unchanged, state.skip_until, state.etag,
                                               outcome_history.summary(state.recent_outcomes))
        return tally, row, (src.enabled, src.status), fetcher.asked


def test_a_feed_stopped_at_a_limit_is_a_failed_read_and_nothing_more(stand_in, monkeypatch):
    monkeypatch.setenv("OO_FEED_MAX_SECONDS", "1")
    tally, row, source, asked = _pass("busy", before={"etag": '"old"', "last_status": 200, "consecutive_unchanged": 2})
    assert tally["feed_not_read"] == 1 and tally["entries"] == 0 and "skipped_offline" not in tally
    status, unchanged, skip_until, etag, outcomes = row
    named = dict(zip(outcome_history.summary_columns(), outcomes, strict=True))
    assert (named["passes"], named["feed_http_none"], named["feed_read"]) == (1, 1, 0)
    assert (status, unchanged, etag) == (FEED_STATUS_NOT_READ, 3, '"old"')
    assert skip_until.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(seconds=30)
    assert source == (True, "qualified")
    assert len(asked) == 1  # the feed only


def test_a_feed_the_parser_gives_up_on_is_recorded_the_same_way(stand_in):
    tally, row, source, _asked = _pass("raise x")
    assert tally["feed_not_read"] == 1
    assert row[:2] == (FEED_STATUS_NOT_READ, 1) and row[2] is not None
    assert source == (True, "qualified")


def test_a_reader_that_cannot_start_is_not_held_against_the_feed(monkeypatch):
    monkeypatch.setattr(feed_reader, "_take", lambda stops: None)
    tally, row, _source, _asked = _pass(_RSS)
    assert tally["feed_not_read"] == 1
    assert row[0] == FEED_STATUS_NOT_READ and not row[1] and row[2] is None


def test_a_trial_keeps_no_lock_and_no_address_while_it_runs(monkeypatch):
    """A feedless candidate's trial: another writer gets through meanwhile, and the address is stored only once it is kept."""
    from types import SimpleNamespace

    from src.catalog.qualification import _trial_feed_ingest

    init_db()
    host = f"trial-{uuid.uuid4().hex[:10]}.example.org"
    url = f"https://{host}/feed.xml"
    monkeypatch.setattr("src.ingest.feed_find.find_trial_feed", lambda fetcher, domain: SimpleNamespace(feeds=[url]))
    seen: list = []

    class _Watching(_Fetcher):
        def fetch(self, asked, **kwargs):
            def _other_writer():
                with SessionLocal() as other:
                    seen.append(other.query(Source.rss_url).filter(Source.domain == host).scalar())
                    other.add(Source(name=f"o-{uuid.uuid4().hex}", domain=f"{uuid.uuid4().hex}.example.org"))
                    other.commit()

            thread = threading.Thread(target=_other_writer, daemon=True)
            thread.start()
            thread.join(5)
            seen.append("waiting" if thread.is_alive() else "written")
            return super().fetch(asked, **kwargs)

    with SessionLocal() as s:
        src = Source(name=host, domain=host)
        s.add(src)
        s.commit()
        fetcher = _Watching('<rss version="2.0"><channel><title>t</title></channel></rss>')
        assert _trial_feed_ingest(s, src, fetcher, max_items=3) is None
        s.refresh(src)
        assert src.rss_url is None and s.get(FeedFetchState, src.id) is None
    assert fetcher.asked == [url]
    assert seen == [None, "written"]


def test_an_address_set_during_a_trial_is_never_replaced(monkeypatch):
    from types import SimpleNamespace

    from src.catalog.qualification import _trial_feed_ingest

    init_db()
    host = f"trial-{uuid.uuid4().hex[:10]}.example.org"
    monkeypatch.setattr("src.ingest.feed_find.find_trial_feed",
                        lambda fetcher, domain: SimpleNamespace(feeds=[f"https://{host}/found.xml"]))
    tally = {"stored": 0}

    def _meanwhile(session, source, **kwargs):
        with SessionLocal() as other:
            other.query(Source).filter(Source.domain == host).update({"rss_url": f"https://{host}/chosen.xml"})
            other.commit()
        return dict(tally)

    monkeypatch.setattr("src.ingest.pipeline.ingest_source", _meanwhile)
    with SessionLocal() as s:
        src = Source(name=host, domain=host)
        s.add(src)
        s.commit()
        for stored in (0, 1):  # not kept, then worth keeping
            tally["stored"] = stored
            found = _trial_feed_ingest(s, src, _Fetcher(""), max_items=3)
            assert (found is None) is (stored == 0)
            s.expire_all()
            assert src.rss_url == f"https://{host}/chosen.xml"
            assert s.get(FeedFetchState, src.id) is None


def test_a_feed_another_row_took_during_a_trial_is_left_to_it():
    from src.catalog.qualification import _keep_feed

    init_db()
    host = f"trial-{uuid.uuid4().hex[:10]}.example.org"
    url = f"https://{host}/feed.xml"
    with SessionLocal() as s:
        first, second = Source(name=f"{host}-1", domain=host), Source(name=f"{host}-2", domain=host, rss_url=f"https://{host}/b.xml")
        s.add_all([first, second])
        s.commit()
        with SessionLocal() as other:
            other.get(Source, second.id).rss_url = url
            other.commit()
        assert _keep_feed(s, first, url) is False
        assert first.rss_url is None
        assert _keep_feed(s, second, f"https://{host}/c.xml") is False  # it has an address
        assert second.rss_url == url
        assert _keep_feed(s, first, f"https://{host}/c.xml") is True
        assert first.rss_url == f"https://{host}/c.xml" and first.feed_key == feed_key(first.rss_url)


def test_a_stop_during_the_read_records_nothing(stand_in, monkeypatch):
    real = feed_reader.read_feed

    def _stopped(text):
        threading.Timer(0.5, feed_reader.stop_all).start()
        return real(text)

    monkeypatch.setattr("src.ingest.pipeline.read_feed", _stopped)
    tally, row, _source, _asked = _pass("busy")
    assert tally["skipped_offline"] == 1 and "feed_not_read" not in tally
    assert row is None


def test_a_stop_cleared_again_during_the_pass_records_nothing(stand_in, monkeypatch):
    monkeypatch.setattr("src.ingest.pipeline.kill_switch_engaged_since", lambda epoch: True)
    tally, row, _source, _asked = _pass("raise x")
    assert tally["skipped_offline"] == 1 and row is None


def test_the_page_names_the_case_in_every_language():
    hover = "{n} answered but not read by the app (unreadable, or past its own time, memory or size limit)"
    line = "answered but not read by the app (unreadable, or past its own time, memory or size limit)"
    static = _ROOT / "src/static"
    # row 1468: Coverage is drawn by the task manager's own page
    assert f'tf("{hover}", {{ n: v.not_parsed }})' in (static / "taskmanager.js").read_text(encoding="utf-8")
    assert f'feed_not_read: "{line}"' in (static / "app-sources.js").read_text(encoding="utf-8")
    locales = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((static / "locales").glob("*.json"))]
    assert len(locales) == 12
    assert all("{n}" in words[hover] and words[line] for words in locales)
