"""Row 821: bulk downloads (Wikipedia dumps, map regions) retry a TRANSIENT failure by themselves, never resume what the user or
a safety switch holds, and offer ONE "Resume all" over every paused, failed or held download.

Offline: every HTTP answer is a fake; the retry timer and the clock are injected, so no test waits out a backoff.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest
import requests

from src.ingest import download_retry as dr
from src.safety import transport_watch as tw

_ROOT = Path(__file__).resolve().parents[1]
_PROXY = "socks5h://127.0.0.1:9050"
KINDS = ["dump", "osm"]


def _settings(monkeypatch, **kw):
    import src.safety.settings as settings

    st = settings.SafetySettings(**kw)
    monkeypatch.setattr(settings, "load_settings", lambda: st)
    return st


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    from src.ingest import clear_kill_switch

    monkeypatch.setattr(tw, "RECHECK_S", 0.0)
    _settings(monkeypatch)
    clear_kill_switch()
    yield
    clear_kill_switch()


def _http_error(code: int, headers: dict | None = None) -> requests.HTTPError:
    resp = requests.Response()
    resp.status_code = code
    resp.headers.update(headers or {})
    return requests.HTTPError(f"{code}", response=resp)


class _Resp:
    def __init__(self, *, status_code=200, length=0, chunks=(), error: BaseException | None = None, mid: BaseException | None = None):
        self.status_code = status_code
        self.headers = {"Content-Length": str(length)}
        self._chunks = list(chunks)
        self._error = error
        self._mid = mid

    def raise_for_status(self):
        if self._error is not None:
            raise self._error

    def iter_content(self, _n):
        yield from self._chunks
        if self._mid is not None:
            raise self._mid


class _Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def _manager(kind, tmp_path, http_get=None, cap=1):
    if kind == "dump":
        from src.wiki.dumps import DumpDownloadManager

        m = DumpDownloadManager(base_dir=tmp_path, http_get=http_get, max_concurrent=cap)
    else:
        from src.geo.osm_downloads import OsmDownloadManager

        m = OsmDownloadManager(base_dir=tmp_path, http_get=http_get, max_concurrent=cap)
    m._clock = _Clock()
    m.timers = []
    m._start_timer = lambda delay, fn, *args: m.timers.append((delay, fn, args))
    return m


_NAMES = {"dump": ("en", "fr", "de", "es", "it"), "osm": ("monaco", "andorra", "malta", "cyprus", "luxembourg")}


def _entry(kind, m, i=0):
    name = _NAMES[kind][i]
    e = m._entry_for(name, "pages-articles") if kind == "dump" else m._entry_for(name)
    e.queued_mode = tw.mode_now()  # approved under the transport now in force
    return e


def _record_launches(monkeypatch, m):
    launched: list[str] = []

    def launch(entry):
        launched.append(entry.key)

    monkeypatch.setattr(m, "_launch", launch)
    return launched


# --------------------------------------------------------------------------- what is transient


@pytest.mark.parametrize(
    "exc",
    [
        requests.ConnectionError("reset"),
        requests.Timeout("read timed out"),
        requests.exceptions.ChunkedEncodingError("cut"),
        ConnectionResetError(errno.ECONNRESET, "reset by peer"),
        TimeoutError("timed out"),
        dr.IncompleteDownload("short"),
        _http_error(429),
        _http_error(500),
        _http_error(502),
        _http_error(503),
        _http_error(504),
        _http_error(408),
    ],
    ids=lambda e: f"{type(e).__name__}-{dr.http_status_of(e)}",
)
def test_transient_failures_are_retried(exc):
    assert dr.is_transient(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        _http_error(404),
        _http_error(410),
        _http_error(403),
        _http_error(416),
        _http_error(501),
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EROFS, "Read-only file system"),
        ValueError("the reassembled file does not match its checksum"),
        RuntimeError("anything this module does not know"),
    ],
    ids=lambda e: f"{type(e).__name__}-{dr.http_status_of(e)}",
)
def test_permanent_failures_are_not_retried(exc):
    assert dr.is_transient(exc) is False


def test_the_guarded_session_refusals_are_not_retried():
    from src.safety.fetcher import ConnectTargetRefused, RedirectRefused, TransportUnavailable

    # TransportUnavailable IS a ConnectionError (by design), but it means "protected mode has no proxy": a setting, not a moment.
    for exc in (TransportUnavailable("no proxy"), RedirectRefused("refused"), ConnectTargetRefused("refused")):
        assert dr.is_transient(exc) is False, type(exc).__name__


def test_the_backoff_doubles_is_capped_and_bounded_to_about_a_day():
    delays = [dr.backoff_delay(n) for n in range(1, dr.MAX_ATTEMPTS + 1)]
    assert delays[:4] == [60.0, 120.0, 240.0, 480.0]
    assert max(delays) == dr.RETRY_CAP_S and all(a <= b for a, b in zip(delays, delays[1:], strict=False))
    total_h = sum(delays) / 3600
    assert 18 <= total_h <= 30, total_h


def test_retry_after_is_honoured_and_capped():
    assert dr.backoff_delay(1, dr.retry_after_s(_http_error(503, {"Retry-After": "900"}))) == 900.0
    assert dr.backoff_delay(1, dr.retry_after_s(_http_error(429, {"Retry-After": "99999999"}))) == dr.RETRY_AFTER_CAP_S
    assert dr.backoff_delay(5, dr.retry_after_s(_http_error(429, {"Retry-After": "5"}))) == 960.0  # never shorter than our own
    from datetime import UTC, datetime

    now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)
    when = _http_error(503, {"Retry-After": "Tue, 08 Dec 2026 12:30:00 GMT"})
    assert dr.retry_after_s(when, now=now) == 1800.0
    assert dr.retry_after_s(_http_error(503, {"Retry-After": "soon"})) is None
    assert dr.retry_after_s(_http_error(503)) is None


# --------------------------------------------------------------------------- the managers retry by themselves


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "make",
    [
        lambda: _Resp(error=requests.ConnectionError("reset")),
        lambda: _Resp(error=_http_error(503)),
        lambda: _Resp(error=_http_error(429)),
        lambda: _Resp(status_code=200, length=8, chunks=[b"abcd"], mid=requests.exceptions.ChunkedEncodingError("cut")),
        lambda: _Resp(status_code=200, length=8, chunks=[b"abcd"]),  # a body shorter than announced, ended cleanly
    ],
    ids=["connection-reset", "http-503", "http-429", "cut-mid-body", "short-body"],
)
def test_a_transient_failure_retries_from_the_partial_file(monkeypatch, tmp_path, kind, make):
    calls: list[dict] = []
    answers = [make()]

    def http_get(url, headers):
        calls.append(dict(headers))
        if answers:
            r = answers.pop(0)
            if isinstance(r._error, BaseException) and not isinstance(r._error, requests.HTTPError):
                raise r._error
            return r
        # the retry: continue the partial file by Range
        have = int(headers["Range"].split("=")[1].rstrip("-")) if "Range" in headers else 0
        rest = b"abcdefgh"[have:]
        return _Resp(status_code=206 if have else 200, length=len(rest), chunks=[rest])

    m = _manager(kind, tmp_path, http_get)
    e = _entry(kind, m)
    m._download(e)
    assert e.status == "error" and e.retry_at == m._clock.now + 60.0 and e.attempts == 1
    assert [round(d) for d, _fn, _a in m.timers] == [60]
    row = next(d for d in m.list() if d["key"] == e.key)
    assert row["retry_in_s"] == 60 and row["max_attempts"] == dr.MAX_ATTEMPTS and row["resume_token"] == tw.display_token()

    kept = Path(e.dest).stat().st_size if Path(e.dest).exists() else 0
    launched: list = []
    monkeypatch.setattr(m, "_launch", lambda entry: (launched.append(entry.key), m._download(entry)))
    m._clock.now += 60
    _d, fn, args = m.timers[0]
    assert fn(*args) is True
    assert launched == [e.key] and e.status == "done"
    assert Path(e.dest).read_bytes() == b"abcdefgh"
    assert calls[-1].get("Range") == (f"bytes={kept}-" if kept else None)  # the partial file is continued, not fetched again
    assert e.attempts == 0 and e.retry_at is None


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(
    "exc", [_http_error(404), _http_error(410), OSError(errno.ENOSPC, "No space left on device")], ids=["404", "410", "disk-full"]
)
def test_a_permanent_failure_stays_failed_with_its_reason(tmp_path, kind, exc):
    def http_get(url, headers):
        if isinstance(exc, requests.HTTPError):
            return _Resp(error=exc)
        raise exc

    m = _manager(kind, tmp_path, http_get)
    e = _entry(kind, m)
    m._download(e)
    assert e.status == "error" and e.retry_at is None and m.timers == []
    assert e.error
    if isinstance(exc, requests.HTTPError) and kind == "dump":
        assert e.error == f"HTTPError {exc.response.status_code}"  # the reason, with its status
    row = next(d for d in m.list() if d["key"] == e.key)
    assert row.get("retry_in_s") is None


@pytest.mark.parametrize("kind", KINDS)
def test_the_attempts_are_bounded_and_progress_starts_them_again(tmp_path, kind):
    m = _manager(kind, tmp_path, lambda url, headers: _Resp(error=_http_error(503)))
    e = _entry(kind, m)
    e.attempts = dr.MAX_ATTEMPTS - 1
    m._download(e)
    assert e.attempts == dr.MAX_ATTEMPTS and e.retry_at is not None
    m._download(e)
    assert e.status == "error" and e.retry_at is None and len(m.timers) == 1  # used up: it stays failed until the user resumes it
    # A failure after progress is a fresh run of attempts.
    m._http_get = lambda url, headers: _Resp(status_code=200, length=10, chunks=[b"abc"], mid=requests.ConnectionError("reset"))
    m._download(e)
    assert e.attempts == 1 and e.retry_at is not None


# --------------------------------------------------------------------------- never resumed by itself when something holds it


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_due_under_airplane_mode_fetches_nothing_and_shows_paused_by_airplane(monkeypatch, tmp_path, kind):
    from src.ingest import activate_kill_switch

    m = _manager(kind, tmp_path, lambda url, headers: _Resp(error=_http_error(503)))
    e = _entry(kind, m)
    m._download(e)
    launched = _record_launches(monkeypatch, m)
    activate_kill_switch()
    _d, fn, args = m.timers[0]
    fn(*args)
    assert launched == [] and e.status == "paused" and e.paused_by == "airplane"


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_due_under_another_transport_is_held_for_the_click(monkeypatch, tmp_path, kind):
    """R768/R772: approved over the direct connection, protected mode now on: HELD with the reason, never started."""
    m = _manager(kind, tmp_path, lambda url, headers: _Resp(error=_http_error(503)))
    e = _entry(kind, m)
    m._download(e)
    launched = _record_launches(monkeypatch, m)
    _settings(monkeypatch, fetch_mode="protected", http_proxy=_PROXY)
    tw.bump()
    _d, fn, args = m.timers[0]
    fn(*args)
    assert launched == [] and e.status == "queued" and e.held_by == "protected"


@pytest.mark.parametrize("kind", KINDS)
def test_the_operator_pause_or_resume_cancels_a_planned_retry(monkeypatch, tmp_path, kind):
    m = _manager(kind, tmp_path, lambda url, headers: _Resp(error=_http_error(503)))
    e = _entry(kind, m)
    m._download(e)
    launched = _record_launches(monkeypatch, m)
    assert m.pause(e.key) is True and e.status == "paused" and e.paused_by == "operator" and e.retry_at is None
    _d, fn, args = m.timers[0]
    assert fn(*args) is False and launched == [] and e.status == "paused"
    # Deleted while waiting: the timer finds nothing.
    m2 = _manager(kind, tmp_path / "b", lambda url, headers: _Resp(error=_http_error(503)))
    e2 = _entry(kind, m2)
    m2._download(e2)
    m2.delete(e2.key)
    _d, fn, args = m2.timers[0]
    assert fn(*args) is False


@pytest.mark.parametrize("kind", KINDS)
def test_a_retry_waits_its_turn_at_capacity_and_goes_first_when_a_slot_frees(monkeypatch, tmp_path, kind):
    m = _manager(kind, tmp_path, lambda url, headers: _Resp(error=_http_error(503)))
    e = _entry(kind, m, 0)
    m._download(e)
    launched = _record_launches(monkeypatch, m)
    busy = _entry(kind, m, 1)
    busy.status = "downloading"
    waiting = _entry(kind, m, 2)
    waiting.status = "queued"
    m._order.append(waiting.key)
    _d, fn, args = m.timers[0]
    fn(*args)
    assert launched == [] and m.queue_order() == [e.key, waiting.key]  # the cap holds; the retry is first in line
    busy.status = "done"
    m._pump()
    assert launched == [e.key]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("where", ["connect", "midstream", "short-body"])
def test_an_operator_pause_during_a_blocked_read_wins_over_the_failure_that_ends_it(tmp_path, kind, where):
    """The click lands while the request or a read is blocked; the transient failure arrives after it. Paused by the operator,
    never "error", never a retry (it would fetch again against the click)."""
    import threading

    stop = threading.Event()

    def get(url, headers):
        if where == "connect":
            stop.set()
            raise requests.ConnectionError("timed out")

        def it(_n):
            yield b"x" * 10
            stop.set()
            if where == "midstream":
                raise requests.exceptions.ChunkedEncodingError("reset")

        r = _Resp(length=100)
        r.iter_content = it
        return r

    m = _manager(kind, tmp_path, http_get=get)
    e = _entry(kind, m)
    e.status = "downloading"
    m._download(e, stop)
    assert m.timers == [] and e.retry_at is None
    assert e.status == "paused" and e.paused_by == "operator" and e.error is None


@pytest.mark.parametrize("kind", KINDS)
def test_a_server_that_ignores_range_and_drops_at_the_same_place_runs_out_of_attempts(tmp_path, kind):
    """Only NET growth past the most bytes ever on disk restarts the count: a 200 that always drops at 100 bytes is bounded."""
    calls: list = []

    def get(url, headers):
        calls.append(dict(headers))
        return _Resp(status_code=200, length=1000, chunks=[b"x" * 100], mid=requests.exceptions.ChunkedEncodingError("cut"))

    m = _manager(kind, tmp_path, http_get=get)
    e = _entry(kind, m)
    for _ in range(dr.MAX_ATTEMPTS + 5):
        m._download(e)
        assert e.status == "error"
    assert e.retry_at is None and e.attempts == dr.MAX_ATTEMPTS and e.high_water == 100
    assert len(m.timers) == dr.MAX_ATTEMPTS


@pytest.mark.parametrize("kind", KINDS)
def test_a_full_answer_without_a_length_is_not_judged_against_an_older_total(tmp_path, kind):
    seq = [_Resp(status_code=200, length=1000, chunks=[b"a" * 400], mid=requests.exceptions.ChunkedEncodingError("cut"))]

    def get(url, headers):
        if seq:
            return seq.pop(0)
        r = _Resp(status_code=200, chunks=[b"b" * 900])
        r.headers = {}
        return r

    m = _manager(kind, tmp_path, http_get=get)
    e = _entry(kind, m)
    m._download(e)
    m._download(e)
    assert e.status == "done" and e.total_bytes == 0 and e.downloaded_bytes == 900


@pytest.mark.parametrize("kind", KINDS)
def test_a_416_saying_the_partial_file_is_the_whole_file_is_done(tmp_path, kind):
    def get(url, headers):
        assert headers.get("Range") == "bytes=8-"
        r = _Resp(status_code=416, error=_http_error(416))
        r.headers = {"Content-Range": "bytes */8"}
        return r

    m = _manager(kind, tmp_path, http_get=get)
    e = _entry(kind, m)
    Path(e.dest).write_bytes(b"12345678")
    m._download(e)
    assert e.status == "done" and e.downloaded_bytes == e.total_bytes == 8 and m.timers == []
    # Another size in Content-Range: a permanent failure, kept for the user.
    m2 = _manager(kind, tmp_path / "b", http_get=lambda url, headers: _Resp(status_code=416, error=_http_error(416)))
    e2 = _entry(kind, m2)
    Path(e2.dest).write_bytes(b"12345678")
    m2._download(e2)
    assert e2.status == "error" and e2.retry_at is None


@pytest.mark.parametrize("kind", KINDS)
def test_a_pause_landing_after_the_handler_read_the_stop_event_still_wins(monkeypatch, tmp_path, kind):
    import threading

    m = _manager(kind, tmp_path)
    e = _entry(kind, m)
    e.status, e.error = "error", "ConnectionError"
    stop = threading.Event()
    stop.set()
    assert m._plan_retry(e, requests.ConnectionError("reset"), stop) is None
    assert e.status == "paused" and e.paused_by == "operator" and e.retry_at is None
    # And once planned: the run's stop event, set after the plan, stops the due retry.
    m2 = _manager(kind, tmp_path / "b", lambda url, headers: _Resp(error=_http_error(503)))
    e2 = _entry(kind, m2)
    m2._download(e2)
    launched = _record_launches(monkeypatch, m2)
    late = threading.Event()
    late.set()
    m2._stops[e2.key] = late
    _d, fn, args = m2.timers[0]
    assert fn(*args) is False and launched == [] and e2.status == "paused" and e2.paused_by == "operator"


def test_a_certificate_error_is_permanent_and_a_proxy_error_retries_fewer_times():
    assert dr.is_transient(requests.exceptions.SSLError("certificate verify failed")) is False
    assert dr.is_transient(requests.exceptions.ProxyError("cannot connect to proxy")) is True
    assert dr.attempt_limit(dr.download_failure_label(requests.exceptions.ProxyError("x"))) == dr.PROXY_MAX_ATTEMPTS
    assert dr.attempt_limit("ConnectionError") == dr.MAX_ATTEMPTS


@pytest.mark.parametrize("kind", KINDS)
def test_a_proxy_failure_stops_retrying_after_its_lower_cap(tmp_path, kind):
    def get(url, headers):
        raise requests.exceptions.ProxyError("cannot connect to proxy")

    m = _manager(kind, tmp_path, http_get=get)
    e = _entry(kind, m)
    for _ in range(dr.PROXY_MAX_ATTEMPTS + 3):
        m._download(e)
    assert e.attempts == dr.PROXY_MAX_ATTEMPTS and e.retry_at is None and len(m.timers) == dr.PROXY_MAX_ATTEMPTS
    row = next(d for d in m.list() if d["key"] == e.key)
    assert row["max_attempts"] == dr.PROXY_MAX_ATTEMPTS
    assert "proxy" in str(row["error"]).lower()  # the reason is shown (the dump: "ProxyError"; a map region: the scrubbed words)


@pytest.mark.parametrize("kind", KINDS)
def test_pausing_a_retrying_download_clears_the_failure_text(tmp_path, kind):
    m = _manager(kind, tmp_path, lambda url, headers: _Resp(error=_http_error(503)))
    e = _entry(kind, m)
    m._download(e)
    assert e.error
    m.pause(e.key)
    row = next(d for d in m.list() if d["key"] == e.key)
    assert row["status"] == "paused" and row["error"] is None


# --------------------------------------------------------------------------- restart


@pytest.mark.parametrize("kind", KINDS)
def test_a_restart_fetches_nothing_and_shows_what_was_running_or_retrying_as_stopped_by_it(tmp_path, kind):
    m = _manager(kind, tmp_path)
    a, b = _entry(kind, m, 0), _entry(kind, m, 1)
    a.status = "downloading"
    b.status, b.error, b.retry_at, b.attempts = "error", "ConnectionError", 123.0, 2
    m._save()
    m2 = _manager(kind, tmp_path, http_get=lambda url, headers: pytest.fail("a fetch at boot"))
    rows = {d["key"]: d for d in m2.list()}
    for k in (a.key, b.key):
        assert rows[k]["status"] == "paused" and rows[k]["paused_by"] == "restart" and rows[k]["retry_at"] is None
    assert m2.timers == []


# --------------------------------------------------------------------------- Resume all


def _stuck_set(kind, m):
    """One of each: paused by the operator, paused by a restart, failed, held, and one simply waiting."""
    p_op, p_rs, err, held, wait = (_entry(kind, m, i) for i in range(5))
    p_op.status, p_op.paused_by = "paused", "operator"
    p_rs.status, p_rs.paused_by = "paused", "restart"
    err.status, err.error, err.attempts = "error", "HTTPError 404", 3
    held.status, held.held_by = "queued", "protected"
    wait.status = "queued"
    m._order[:] = [held.key, wait.key]
    return p_op, p_rs, err, held, wait


@pytest.mark.parametrize("kind", KINDS)
def test_resume_all_covers_paused_failed_and_held_in_order_and_keeps_the_cap(monkeypatch, tmp_path, kind):
    m = _manager(kind, tmp_path)
    launched: list[str] = []

    def launch(entry):
        launched.append(entry.key)
        entry.status = "done"  # the slot frees at once

    monkeypatch.setattr(m, "_launch", launch)
    p_op, p_rs, err, held, wait = _stuck_set(kind, m)
    busy = m._entry_for("zz", "pages-articles") if kind == "dump" else m._entry_for("liechtenstein")
    busy.status = "downloading"  # the one slot is taken
    assert m.resume_held(tw.mode_now(), everything=True) == 4  # three back in the queue + one hold lifted
    assert launched == []  # the cap holds
    assert m.queue_order() == [p_op.key, p_rs.key, err.key, held.key, wait.key]
    assert err.attempts == 0 and all(m._entries[k].held_by is None for k in m.queue_order())
    busy.status = "done"
    for _ in range(5):
        m._pump()
    assert launched == [p_op.key, p_rs.key, err.key, held.key, wait.key]


@pytest.mark.parametrize("kind", KINDS)
def test_resume_the_queue_alone_still_touches_only_the_held(monkeypatch, tmp_path, kind):
    m = _manager(kind, tmp_path)
    _record_launches(monkeypatch, m)
    p_op, p_rs, err, held, wait = _stuck_set(kind, m)
    assert m.resume_held(tw.mode_now()) == 1
    assert (p_op.status, p_rs.status, err.status) == ("paused", "paused", "error")


@pytest.mark.parametrize("kind", KINDS)
def test_resume_all_under_airplane_mode_resumes_nothing_paused(monkeypatch, tmp_path, kind):
    from src.ingest import activate_kill_switch

    m = _manager(kind, tmp_path)
    launched = _record_launches(monkeypatch, m)
    p_op, p_rs, err, held, wait = _stuck_set(kind, m)
    air = _entry(kind, m, 4)
    air.status, air.paused_by = "paused", "airplane"
    activate_kill_switch()
    m.resume_held(tw.mode_now(), everything=True)
    assert launched == []
    assert (p_op.status, p_rs.status, err.status, air.status) == ("paused", "paused", "error", "paused")
    assert air.paused_by == "airplane"


@pytest.mark.parametrize("kind", KINDS)
def test_resume_all_restamps_the_transport_the_button_named(monkeypatch, tmp_path, kind):
    """R772: a paused download approved over the direct connection, resumed by "Resume all" under protected mode, goes through
    the proxy the button named, never on the old transport; its own Resume button would hold it instead."""
    m = _manager(kind, tmp_path)
    launched = _record_launches(monkeypatch, m)
    e = _entry(kind, m)
    e.status, e.paused_by = "paused", "operator"
    _settings(monkeypatch, fetch_mode="protected", http_proxy=_PROXY)
    tw.bump()
    row = next(d for d in m.list() if d["key"] == e.key)
    assert row["resume_transport"] == "proxy" and row["resume_token"] == tw.display_token()
    m.resume_held(tw.mode_now(), everything=True)
    assert launched == [e.key] and e.queued_mode == tw.mode_now()


def test_the_jobs_route_sends_all_to_both_managers_and_refuses_a_changed_transport(monkeypatch):
    from fastapi import HTTPException

    import src.api.jobs as jobs
    import src.geo.osm_downloads as osm
    import src.osm.update_job as update_job
    import src.wiki.dumps as dumps

    seen: list = []

    class _M:
        def __init__(self, name):
            self.name = name

        def resume_held(self, mode=None, *, everything=False):
            seen.append((self.name, everything))
            return 2

    monkeypatch.setattr(dumps, "get_manager", lambda: _M("dump"))
    monkeypatch.setattr(osm, "get_manager", lambda: _M("osm"))
    monkeypatch.setattr(update_job, "resume_held", lambda mode=None: 0)
    assert jobs.resume_held_queue(jobs.ResumeQueueBody(transport=tw.display_token(), all=True)) == {"resumed": 4}
    assert seen == [("dump", True), ("osm", True)]
    seen.clear()
    jobs.resume_held_queue(jobs.ResumeQueueBody(transport=tw.display_token()))
    assert seen == [("dump", False), ("osm", False)]
    seen.clear()
    assert jobs.resume_held_queue(jobs.ResumeQueueBody(transport=tw.display_token(), all=True, scope="wiki")) == {"resumed": 2}
    assert seen == [("dump", True)]  # the Wikipedia panel's button: its dumps only
    with pytest.raises(HTTPException) as exc:
        jobs.resume_held_queue(jobs.ResumeQueueBody(transport="0" * 16, all=True))
    assert exc.value.status_code == 409


def test_a_waiting_retry_offers_pause_and_resume_in_the_task_manager():
    from src.api.jobs import _dl_actions

    assert _dl_actions("failed", retrying=True) == ["pause", "resume"]
    assert _dl_actions("failed") == ["resume"]


# --------------------------------------------------------------------------- the pages


def test_the_pages_draw_resume_all_and_the_retry_line():
    core = (_ROOT / "src/static/app-core.js").read_text(encoding="utf-8")
    tm = (_ROOT / "src/static/taskmanager.js").read_text(encoding="utf-8")
    mp = (_ROOT / "src/static/app-map.js").read_text(encoding="utf-8")
    boot = (_ROOT / "src/static/app-boot.js").read_text(encoding="utf-8")
    for src in (core, tm):
        assert "Retrying in {n} min (attempt {k} of {max})" in src
        assert "Resume all through your proxy" in src and "Resume all over the direct connection" in src
        assert "all: true" in src  # the same R768 route, with "all"
    assert "ensureOnline(t(\"Resume all\"))" in core  # the consent popup first (invariant #14)
    assert "_resumeAllButton(tr, stuck, \"wiki\")" in mp and "_retryLine(tr, e)" in mp  # the Wikipedia downloads panel
    assert "/^all:[0-9a-f]{0,16}$/" in boot and "jobResumeAll(token)" in boot  # the task manager's offline hand-over
    en = json.loads((_ROOT / "src/static/locales/en.json").read_text(encoding="utf-8"))
    for key in (
        "Resume all",
        "Resume all through your proxy",
        "Resume all over the direct connection",
        "Resume every paused, failed or held download, in queue order, through the transport now in force.",
        "Retrying in {n} min (attempt {k} of {max})",
        "Resume every paused, failed or held Wikipedia download, in queue order, through the transport now in force.",
    ):
        assert en.get(key) == key
