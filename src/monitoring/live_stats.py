"""Live statistics for the task manager: what the app is getting done, minute by minute.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Asked by the maintainer on 2026-12-27 (R1256): articles downloaded per minute, new keywords and sources, map download
speed and the rest, each as the last 60 seconds, the average while active since the app started, and the highest.

THE RULES (R1256).
  * Every figure is COUNTED where the work is done, never estimated. A figure that cannot be measured is ``None`` with a
    ``why``; it is never a zero.
  * The counters live in memory only: nothing here is written to disk or leaves the process (the totals by day are
    src/monitoring/live_history.py's). They hold numbers. No article, title, address, search word or source name is ever
    passed in.
  * Counting costs next to nothing: one call per article, per batch or per downloaded chunk, never per keyword.
  * A count that belongs to a database write is taken when the write is COMMITTED (:func:`stage`), so work that was rolled
    back is not counted.

WHAT THE THREE FIGURES MEAN.
  * ``now``  the last 60 seconds: a count per minute, or bytes per second averaged over them.
  * ``avg``  the average over the time in which something was counted: whole minutes with at least one, or the 60-second
    figures (for the "right now" counts the readings) that were not zero. Idle time is left out. ``None`` until there is some. Processor and memory: the average of every reading.
  * ``max``  the highest 60-second figure since the app started; for the two "right now" counts, the highest reading.
A backup import inserts in batches that can each take minutes, so its two rows are read differently: see :class:`Batches`.
"""

from __future__ import annotations

import logging
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable
from typing import Any

_LOG = logging.getLogger("monitoring.live_stats")

WINDOW_S = 60
TREND_S = 900
TREND_STEP_S = 10
FRESH_S = 30  # a reading is taken every 5 seconds
_SLOTS = TREND_S + WINDOW_S  # the oldest trend point still needs the 60 s before it
_PENDING = "oo_live_stats"

_clock: Callable[[], float] = time.monotonic


class Rate:
    """Things counted as they happen. One slot per second; adding costs a lock and a few integer operations."""

    __slots__ = ("_lock", "_slots", "_sec", "_born", "_win", "_peak", "_total", "_cur", "_act_n", "_act_sum", "_took", "_since")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._slots = array("q", bytes(8 * _SLOTS))
        self._sec = self._born = int(_clock())
        self._win = self._peak = self._total = 0
        self._took = self._since = 0  # for take(): the total it last gave, and the highest minute since
        self._cur = self._act_n = self._act_sum = 0  # this minute's count; the minutes that counted something; their sum

    def _advance(self, sec: int) -> None:
        if sec <= self._sec:
            return
        if sec // WINDOW_S != self._sec // WINDOW_S and self._cur:
            self._act_n += 1
            self._act_sum += self._cur
            self._cur = 0
        if sec - self._sec >= _SLOTS:
            self._slots = array("q", bytes(8 * _SLOTS))
            self._win = 0
        else:
            slots = self._slots
            for s in range(self._sec + 1, sec + 1):
                self._win -= slots[(s - WINDOW_S) % _SLOTS]
                slots[s % _SLOTS] = 0
        self._sec = sec

    def add(self, n: int) -> None:
        with self._lock:
            self._advance(int(_clock()))
            self._slots[self._sec % _SLOTS] += n
            self._win += n
            self._total += n
            self._cur += n
            if self._win > self._peak:
                self._peak = self._win
            if self._win > self._since:
                self._since = self._win

    def take(self) -> tuple[int, int]:
        """What was counted since the last call, and the highest 60 seconds seen in it (the daily history's)."""
        with self._lock:
            n, peak = self._total - self._took, self._since
            self._took, self._since = self._total, 0
            return n, peak

    def read(self) -> dict[str, Any]:
        with self._lock:
            self._advance(int(_clock()))
            sec, born = self._sec, self._born
            avg = self._act_sum / self._act_n if self._act_n else None
            out: dict[str, Any] = {"now": self._win, "avg": avg, "max": self._peak, "total": self._total}
            slots = self._slots[:]
        out["trend"] = _trend(slots, sec, born)
        return out


def _trend(slots: array, sec: int, born: int) -> list[int]:
    """The 60-second figure as it stood every ten seconds over the last 15 minutes, oldest first, never from before the start."""
    first = max(sec - TREND_S + TREND_STEP_S, born)
    ends = list(range(sec, first - 1, -TREND_STEP_S))[::-1]
    return [sum(slots[s % _SLOTS] for s in range(max(e - WINDOW_S + 1, born), e + 1)) for e in ends]


class Gauge:
    """A reading taken every few seconds by :func:`tick` (memory, processor). ``now`` is the mean of the last 60 seconds.
    ``idle_zero``: a zero means nothing was going on, so the average leaves it out. ``single``: the highest is the highest
    reading (a count as it stands), not the highest mean."""

    def __init__(self, idle_zero: bool = False, single: bool = False) -> None:
        self._idle_zero = idle_zero
        self._single = single
        self._born = _clock()
        self._lock = threading.Lock()
        self._seen: deque[tuple[float, float]] = deque(maxlen=400)
        self._n = 0
        self._sum = 0.0
        self._max: float | None = None

    def put(self, value: float | None) -> None:
        if value is None:
            return
        with self._lock:
            self._seen.append((_clock(), float(value)))
            top = float(value) if self._single else self._mean_locked()
            each = top if self._idle_zero else float(value)  # with idle time left out, the same measure as the highest
            if each or (each is not None and not self._idle_zero):
                self._n += 1
                self._sum += each
            if top is not None:
                self._max = top if self._max is None else max(self._max, top)

    def _mean_locked(self) -> float | None:
        """The mean of the last 60 seconds, once the readings cover them: the first ones after a start are not a minute."""
        now = _clock()
        cut, n, total, first = now - WINDOW_S, 0, 0.0, now
        for at, v in reversed(self._seen):
            if at < cut:
                break
            n += 1
            total += v
            first = at
        return total / n if now - first >= WINDOW_S - 10 else None

    def last(self) -> float | None:
        """The newest reading, or ``None`` when it is too old to be called now."""
        with self._lock:
            return self._seen[-1][1] if self._seen and _clock() - self._seen[-1][0] <= FRESH_S else None

    def why(self) -> str:
        """Why there is no reading: it was read before or has not had its first turns yet, or this computer never gives it."""
        with self._lock:
            return WHY_NO_READING if self._seen or _clock() - self._born < FRESH_S else WHY_SYSTEM

    def read(self) -> dict[str, Any]:
        with self._lock:
            now, seen = _clock(), list(self._seen)
            n, total, top = self._n, self._sum, self._max
        last = [v for t, v in seen if now - t <= WINDOW_S]
        return {
            "now": sum(last) / len(last) if last else None,
            "avg": total / n if n else None,
            "max": top,
            "total": None,
            "trend": [v for t, v in seen if now - t <= TREND_S][::-2][::-1],  # one reading in two: about every ten seconds
        }


class Batches:
    """Rows a backup import inserted, one finished batch at a time.

    SQLite says how many rows a statement inserted only when it ends, and one statement can run for minutes on a slow disk, so
    "the last 60 seconds" would read zero during it and a spike after it. ``now`` is therefore the rows of the batches of the
    copy in progress that ended in the last 60 seconds (at least the last one) over the time those batches took, once they add
    up to a second: a few milliseconds of tiny batches are no speed. A batch whose whole time is not known (``seconds`` is
    ``None``: a small copy made in one go) adds to the total and to no speed. The rows count what was copied, whether or not the import
    was finished after it. No trend: a batch is not a point in time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (ended at, rows, seconds) of the copy in progress, and how many of the newest wait for a speed: a batch counts for the
        # average once it was part of one, and never when it left the 60 seconds before that.
        self._done: deque[tuple[float, int, float]] = deque(maxlen=400)
        self._waiting = 0
        self._total = self._took = 0
        self._rows = 0  # of the batches that made a speed
        self._secs = 0.0
        self._max: float | None = None

    def begin(self) -> None:
        """A new copy of this table begins: the last one's speed is not its speed."""
        with self._lock:
            self._done.clear()
            self._waiting = 0

    def add(self, rows: int, seconds: float | None) -> None:
        with self._lock:
            self._total += rows
            if seconds is None:
                return
            seconds = max(float(seconds), 1e-3)
            self._expire()
            self._done.append((_clock(), rows, seconds))
            self._waiting += 1
            self._expire()  # the one kept until now, because it was the last
            if self._now_locked() is not None:
                for _at, n, s in list(self._done)[-self._waiting:]:
                    self._rows += n
                    self._secs += s
                self._waiting = 0

    def take(self) -> tuple[int, int]:
        """As :meth:`Rate.take`, with no highest minute: a batch can take longer than one, so none was counted."""
        with self._lock:
            n, self._took = self._total - self._took, self._total
            return n, 0

    def _expire(self) -> None:
        """Let go of the batches that ended over 60 seconds ago, but the last. What is left after each was the figure for a
        while, looked at or not, so it counts for the highest: ``now`` is never above it."""
        cut = _clock() - WINDOW_S
        while len(self._done) > 1 and self._done[0][0] < cut:
            self._done.popleft()
            self._now_locked()

    def _now_locked(self) -> float | None:
        secs = sum(s for _at, _n, s in self._done)
        if secs < 1.0:
            return None
        now = sum(n for _at, n, _s in self._done) * 60.0 / secs
        self._max = now if self._max is None else max(self._max, now)
        return now

    def read(self, running: bool) -> dict[str, Any]:
        with self._lock:
            if running:
                self._expire()
            return {
                "now": self._now_locked() if running else None,
                "avg": self._rows * 60.0 / self._secs if self._max is not None else None,
                "max": self._max,
                "total": self._total,
                "trend": [],
            }


# --------------------------------------------------------------------------- #
# The counters
# --------------------------------------------------------------------------- #
_RATES: dict[str, Rate] = {}
_GAUGES: dict[str, Gauge] = {}
_BATCHES: dict[str, Batches] = {}


def _reset() -> None:
    """Every counter back to a fresh start (at import, and for tests)."""
    global _CPU_LAST, _IO_LAST, _STEP, _PULL
    for name in ("articles_stored", "fetches_failed", "articles_analysed", "keywords_new", "names_found", "sources_new",
                 "bytes_map", "bytes_wiki", "bytes_model", "bytes_collected"):
        _RATES[name] = Rate()
    for name in ("cpu_app", "cpu_all", "mem_app", "disk_read", "disk_write", "sources_reading", "writes_waiting"):
        _GAUGES[name] = Gauge(
            idle_zero=name not in ("cpu_app", "cpu_all", "mem_app"), single=name in ("sources_reading", "writes_waiting")
        )
    for name in ("articles", "keywords"):
        _BATCHES[name] = Batches()
    _CPU_LAST = _IO_LAST = _STEP = _PULL = None


def take() -> dict[str, tuple[int, int]]:
    """Every counter's :meth:`Rate.take`, for the daily history (src/monitoring/live_history.py), its only caller."""
    return {**{k: r.take() for k, r in _RATES.items()}, **{f"import_{k}": b.take() for k, b in _BATCHES.items()}}


def bump(name: str, n: int = 1) -> None:
    """Count ``n`` of ``name`` now. Never raises: counting must not break the work it counts."""
    try:
        if n > 0:
            _RATES[name].add(int(n))
    except Exception:  # noqa: BLE001 - see above
        _LOG.debug("live statistics: a count was dropped", exc_info=False)


def stage(session: Any, **counts: int) -> None:
    """Hold these counts until ``session`` commits; a rollback drops them, a rolled back SAVEPOINT its own. Never raises."""
    try:
        inside = session.get_nested_transaction() or session.get_transaction()
        _add(session.info.setdefault(_PENDING, {}).setdefault(inside, {}), counts)
    except Exception:  # noqa: BLE001 - see bump
        _LOG.debug("live statistics: a staged count was dropped", exc_info=False)


def _add(held: dict[str, int], counts: dict[str, int]) -> None:
    for name, n in counts.items():
        held[name] = held.get(name, 0) + int(n)


def _on_commit(session: Any) -> None:
    pending = session.info.get(_PENDING)
    if not pending:
        return
    # SQLAlchemy fires after_commit for a released SAVEPOINT too: its counts then go to the transaction around it.
    inside = session.get_nested_transaction()
    if inside is not None:
        _add(pending.setdefault(inside.parent, {}), pending.pop(inside, {}))
        return
    del session.info[_PENDING]
    for held in pending.values():
        for name, n in held.items():
            bump(name, n)


def _on_transaction_end(session: Any, transaction: Any) -> None:
    if transaction.parent is None:
        session.info.pop(_PENDING, None)
    elif session.info.get(_PENDING):
        session.info[_PENDING].pop(transaction, None)


def register(session_factory: Any) -> None:
    """Attach :func:`stage`'s commit and rollback listeners to the app's session factory (a scratch store's never count)."""
    from sqlalchemy import event

    # The mark is on the factory's own class: ``event.contains`` knows a factory by its address, which a new one can get from one that is gone.
    if "_oo_live_stats" not in vars(session_factory.class_):
        event.listen(session_factory, "after_commit", _on_commit)
        event.listen(session_factory, "after_transaction_end", _on_transaction_end)
        session_factory.class_._oo_live_stats = True


# --------------------------------------------------------------------------- #
# A backup import
# --------------------------------------------------------------------------- #
_STEP_LOCK = threading.Lock()
_STEP: dict[str, Any] | None = None

#: The tables an import copies in several batches -> what the step is called on screen (each a key in every locale).
STEP_LABELS = {
    "articles": "Copying articles",
    "keywords": "Filing keywords",
    "article_links": "Filing links",
    "article_mentioned_dates": "Filing dates",
}
STEP_OTHER = "Filing other records"


def import_batch(table: str, rows: int, seconds: float | None) -> None:
    """One finished batch of a backup import, with the time all of it took (its lookups, its insert, its commit)."""
    try:
        if table in _BATCHES:
            _BATCHES[table].add(int(rows), seconds)
    except Exception:  # noqa: BLE001 - see bump
        _LOG.debug("live statistics: an import batch was not counted", exc_info=False)


def any_gap(next_after: Callable[[int], int | None], first: int, last: int) -> bool:
    """Whether the record numbers of ``first``..``last`` hold a gap of about a sixteenth of them or more: 32 lookups in the
    key's own index, spread evenly. Never raises."""
    try:
        span = last - first
        points = (first + span * i // 32 for i in range(32))
        return any((after if (after := next_after(p)) is not None else last) - p > max(1, span // 32) for p in points)
    except Exception:  # noqa: BLE001 - see bump
        return True


def import_step(table: str | None, done: int = 0, total: int = 0, batch: int = 0, gaps: bool = False) -> None:
    """Where the import's current table is: ``done`` of ``total`` record numbers read. ``None`` when the table is finished.

    Record numbers with a large gap (deleted rows) say neither how far the copy is nor how long it takes, so ``gaps``
    (:func:`any_gap`), or a batch that skips more than half of its numbers (``batch``: how many records one reads), leaves
    both unmeasured."""
    global _STEP
    with _STEP_LOCK:
        if table is None or done >= total:
            _STEP = None
        elif _STEP is None or _STEP["table"] != table or done == 0:
            _STEP = {"table": table, "total": total, "marks": deque([(_clock(), done)], maxlen=11), "gaps": gaps}
            if table in _BATCHES:
                _BATCHES[table].begin()
        else:
            if batch and done - _STEP["marks"][-1][1] > 2 * batch:
                _STEP["gaps"] = True
            _STEP["marks"].append((_clock(), done))


def step_now() -> dict[str, Any] | None:
    """The table a backup import is copying now, how far it is and the time left in it, or None when none is being copied.

    The one place this is measured: the task manager and the import screen (``src.backup.import_progress``) both show it."""
    with _STEP_LOCK:
        if _STEP is None:
            return None
        table, total, marks, gaps = _STEP["table"], _STEP["total"], list(_STEP["marks"]), _STEP["gaps"]
    (t0, d0), (t1, d1) = marks[0], marks[-1]
    eta, late = None, False
    if gaps:
        d1 = None
    elif d1 > d0 and t1 > t0:
        # At the speed of the last batches (up to ten), less the time already spent on the batch in hand. Once
        # the batch in hand has used up all of it, the time left is not known: never "0 s" for an hour.
        eta = (total - d1) * (t1 - t0) / (d1 - d0) - (_clock() - t1)
        if eta <= 0:
            eta, late = None, True
    return {"label": STEP_LABELS.get(table, STEP_OTHER), "done": d1, "total": total, "eta_seconds": eta, "late": late}


# --------------------------------------------------------------------------- #
# A model download (Ollama reports a running byte count per file)
# --------------------------------------------------------------------------- #
_PULL_LOCK = threading.Lock()
_PULL: dict[str, Any] | None = None


def model_progress(file: str, completed: int | None, total: int | None) -> None:
    """One progress line of a model download. ``file`` tells one file from the next; only a number made from it is kept.

    The first line of a file only sets where it starts: a resumed file opens with the bytes it already had. When Ollama
    fetches a part again its count goes back, and the bytes it then receives a second time are counted again: they are."""
    global _PULL
    try:
        have, size = int(completed or 0), int(total or 0)
        if completed is None or not (0 <= have < 2**63 and 0 <= size < 2**63):
            return
        now, which = _clock(), hash(file)
        with _PULL_LOCK:
            pull = _PULL
            if pull is None or pull["file"] != which:
                _PULL = {"file": which, "have": have, "total": size, "at": now, "got": 0, "marks": deque([(now, 0)], maxlen=64)}
                return
            came = max(0, have - pull["have"])
            pull.update(have=have, total=size, at=now, got=pull["got"] + came)
            marks = pull["marks"]
            if now - marks[-1][0] >= 1.0:
                marks.append((now, pull["got"]))
                while now - marks[0][0] > WINDOW_S:
                    marks.popleft()
        bump("bytes_model", came)
    except Exception:  # noqa: BLE001 - see bump
        _LOG.debug("live statistics: a model download line was not counted", exc_info=False)


def _model_eta() -> float | None:
    """The time left for the file under way at its own speed of the last minute, once it has been read for five seconds."""
    with _PULL_LOCK:
        if _PULL is None:
            return None
        left, got, at, (since, before) = _PULL["total"] - _PULL["have"], _PULL["got"], _PULL["at"], _PULL["marks"][0]
    now = _clock()
    if left <= 0 or got <= before or now - at > 20 or now - since < 5:
        return None
    return left * (now - since) / (got - before)


# --------------------------------------------------------------------------- #
# The machine, read on the session's five-second tick
# --------------------------------------------------------------------------- #
_PROC: Any = None
_CPU_LAST: tuple[float, float, float, float] | None = None  # (clock, this app's seconds, all busy seconds, all seconds)
_IO_LAST: tuple[float, int, int] | None = None


def _read_cpu(psutil: Any) -> None:
    global _CPU_LAST
    app = _PROC.cpu_times()
    every = psutil.cpu_times()
    idle = every.idle + getattr(every, "iowait", 0.0)
    # guest time is already inside user time on Linux
    whole = sum(every) - getattr(every, "guest", 0.0) - getattr(every, "guest_nice", 0.0)
    here = (_clock(), app.user + app.system, whole - idle, whole)
    before, _CPU_LAST = _CPU_LAST, here
    if before is None:
        return
    span, cores = here[0] - before[0], psutil.cpu_count() or 1
    if span > 0:
        _GAUGES["cpu_app"].put(min(100.0, max(0.0, 100.0 * (here[1] - before[1]) / span / cores)))
    if here[3] > before[3]:
        _GAUGES["cpu_all"].put(min(100.0, max(0.0, 100.0 * (here[2] - before[2]) / (here[3] - before[3]))))


def _read_io() -> None:
    global _IO_LAST
    io = _PROC.io_counters()  # absent on macOS: the two disk rows then read "not measured"
    here = (_clock(), int(io.read_bytes), int(io.write_bytes))
    before, _IO_LAST = _IO_LAST, here
    if before is not None and here[0] > before[0]:
        span = here[0] - before[0]
        _GAUGES["disk_read"].put(max(0, here[1] - before[1]) / span)
        _GAUGES["disk_write"].put(max(0, here[2] - before[2]) / span)


def tick() -> None:
    """Read the machine and the two "right now" counts, then let the AI's figures and the daily history take their turn.
    Called every five seconds by the session's own thread."""
    from src.database.writer import write_gate_waiters
    from src.monitoring import live_ai, live_history
    from src.monitoring.activity import activity_monitor

    _GAUGES["sources_reading"].put(activity_monitor.inflight_hosts())
    _GAUGES["writes_waiting"].put(write_gate_waiters())
    for step in (_read_machine, live_ai.tick, live_history.tick):
        try:
            step()
        except Exception:  # noqa: BLE001,S112 - each on its own: one failing leaves the others
            continue


def _read_machine() -> None:
    global _PROC
    try:
        import psutil
    except Exception:  # noqa: BLE001 - psutil is an optional extra: the machine rows then read "not measured"
        return
    if _PROC is None:
        _PROC = psutil.Process()
    for read in (lambda: _GAUGES["mem_app"].put(_PROC.memory_info().rss), lambda: _read_cpu(psutil), _read_io):
        try:
            read()
        except Exception:  # noqa: BLE001,S112 - each reading on its own: one failing leaves the others
            continue


# --------------------------------------------------------------------------- #
# What the task manager reads
# --------------------------------------------------------------------------- #
NOT_MEASURED = "not measured"
WHY_NO_IMPORT = "No backup import is copying records right now."
WHY_FIRST_BATCH = "Counted when the import's current batch ends."
WHY_NO_PASS = "No collection pass is running."
WHY_BACKLOG = "The library could not be read for this count."
WHY_SYSTEM = "This computer does not report it."
WHY_NO_READING = "No reading in the last minute."


def _row(key: str, label: str, unit: str, figures: dict[str, Any], why: str | None = None) -> dict[str, Any]:
    out = {"key": key, "label": label, "unit": unit, "now": None, "avg": None, "max": None, "total": None, "trend": [], **figures}
    if out["now"] is None:
        out["why"] = why or NOT_MEASURED
    return out


def _rate(key: str, label: str) -> dict[str, Any]:
    return _row(key, label, "per_minute", _RATES[key].read())


def _speed(key: str, label: str) -> dict[str, Any]:
    f = _RATES[key].read()
    for part in ("now", "avg", "max"):
        f[part] = None if f[part] is None else f[part] / WINDOW_S
    f["trend"] = [v / WINDOW_S for v in f["trend"]]
    return _row(key, label, "bytes_per_second", f)


def _right_now(key: str, label: str) -> dict[str, Any]:
    """A count as it stands: ``now`` is the last reading, not a mean of readings."""
    return _row(key, label, "count", {**_GAUGES[key].read(), "now": _GAUGES[key].last()}, WHY_NO_READING)


def _machine(key: str, label: str, unit: str) -> dict[str, Any]:
    return _row(key, label, unit, _GAUGES[key].read(), _GAUGES[key].why())


def _collection() -> list[dict[str, Any]]:
    from src.scheduler.runner import current_progress

    pg = current_progress()
    waiting = None
    if pg and pg.get("total") is not None:
        waiting = max(0, int(pg["total"]) - int(pg.get("done") or 0) - int(pg.get("active") or 0))
    return [
        _rate("articles_stored", "Articles downloaded per minute"),
        _rate("fetches_failed", "Failed downloads per minute"),
        _right_now("sources_reading", "Sources being read now"),
        _row("sources_waiting", "Sources waiting in this pass", "count", {"now": waiting}, WHY_NO_PASS),
        _speed("bytes_collected", "Collection speed"),
    ]


def _engine() -> list[dict[str, Any]]:
    owed = None
    try:
        from src.api.jobs import reindex_backlog_cached

        bk = reindex_backlog_cached()
        if bk.get("available"):
            owed = int(bk.get("articles_pending") or 0)
    except Exception:  # noqa: BLE001 - an unreadable library is "not measured", never a zero
        owed = None
    return [
        _rate("articles_analysed", "Articles analysed per minute"),
        _row("articles_owed", "Imported articles waiting for analysis", "count", {"now": owed}, WHY_BACKLOG),
        _rate("keywords_new", "New keywords per minute"),
        _rate("names_found", "People, places and organisations found per minute"),
        _rate("sources_new", "New sources per minute"),
        _right_now("writes_waiting", "Tasks waiting to write to the library"),
    ]


def snapshot() -> dict[str, Any]:
    """Every live figure but the daily history, grouped as the task manager shows them. Reads memory only, but for the one count
    of articles still owed, which comes from the reading the task manager already shares, and for the loaded AI model and the
    graphics card, which src/monitoring/live_ai.py reads on a thread of its own because someone is looking."""
    from src.monitoring import live_ai

    step = step_now()
    model = _speed("bytes_model", "AI models from Ollama")
    model["eta_seconds"] = _model_eta()
    at = step["label"] if step else None

    def copied(table: str) -> tuple[dict[str, Any], str | None]:
        here = at == STEP_LABELS[table]
        return _BATCHES[table].read(here), WHY_FIRST_BATCH if here else None if step else WHY_NO_IMPORT

    return {
        "window_s": WINDOW_S,
        "trend_s": TREND_S,
        "groups": [
            {"key": "collection", "label": "Collection", "rows": _collection()},
            {"key": "engine", "label": "Engine", "rows": _engine()},
            {
                "key": "downloads",
                "label": "Downloads",
                "rows": [_speed("bytes_map", "Maps"), _speed("bytes_wiki", "Wikipedia"), model],
            },
            {
                "key": "import",
                "label": "Backup import",
                "step": step,
                "rows": [
                    _row("import_articles", "Articles copied per minute", "per_minute", *copied("articles")),
                    _row("import_keywords", "Keywords filed per minute", "per_minute", *copied("keywords")),
                ],
            },
            {
                "key": "machine",
                "label": "This computer",
                "rows": [
                    _machine("cpu_app", "Processor used by the app", "percent"),
                    _machine("cpu_all", "Processor, whole computer", "percent"),
                    _machine("mem_app", "Memory used by the app", "bytes"),
                    _machine("disk_read", "Read from disk by the app", "bytes_per_second"),
                    _machine("disk_write", "Written to disk by the app", "bytes_per_second"),
                ],
            },
            *live_ai.ai_groups(),
        ],
    }


_reset()
