"""The AI part of the task manager's live statistics: how fast the local model works, on what, and how well.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Asked by the maintainer on 2026-12-27 (R1256, second part): "the AI backend should be more detailed".

WHERE IT COUNTS. Every model answer passes one of the two clients' ``generate()``; :func:`measured` sits on both, so an answer
that is not counted here did not happen. The times are the engine's own (Ollama reports them with each answer; vLLM does not,
and its rows then say so). Articles done are counted where their result is stored.

THE RULES are those of :mod:`src.monitoring.live_stats`: counted, never estimated; ``None`` with a ``why`` where it cannot be
measured; memory only; numbers, and the model's own name, which the task manager already shows. No prompt, answer, title or
error text is read or kept: a failure is one of :data:`REASONS`.

WHAT IS READ FROM OLLAMA (:func:`_watch`): its list of loaded models, at most every five seconds, only while a page shows these
figures, only when Ollama gave the last answer, within the last ten minutes, and only on a loopback address. A failed read is not
repeated for a minute. The graphics card is read under the same conditions with ``nvidia-smi``, one reading at a time.
"""

from __future__ import annotations

import datetime
import functools
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from src.monitoring import live_stats as ls

_LOG = logging.getLogger("monitoring.live_ai")

#: The runs whose articles are counted, and the row of each.
KINDS = {
    "summary": "Summaries per minute",
    "translation": "Translations per minute",
    "keywords": "Articles read for AI keywords per minute",
    "prompts": "Articles read with your own prompts per minute",
}
RATES = ("ai_tokens_written", "ai_answers", "ai_failed", "ai_retried", "ai_in_parts", "ai_empty", "ai_bad_format",
         *(f"ai_{k}" for k in KINDS))

REASON_TOO_LONG = "The text was longer than the model can read."
REASON_MISSING = "The model is not installed."
REASON_SLOW = "The model took too long to answer."
REASON_UNREACHABLE = "The AI engine could not be reached."
REASON_ERROR = "The AI engine answered with an error."
REASON_OTHER = "The app refused or stopped the request."

WHY_NO_ANSWER = "No AI answer in the last minute."
WHY_NOT_REPORTED = "This AI engine does not report it."
WHY_NOT_LOADED = "No model is loaded, or the AI engine has not answered lately."
WHY_STAYS = "It stays loaded until the AI engine is stopped."
WHY_NO_CARD = "No graphics card was found, or it could not be read."
WHY_NOT_ASKED = "The app has not asked the AI engine for it lately."
WHY_NO_MODEL = "The AI has not answered since the start."
WHY_TOO_FAST = "It went too fast in the last answers to be measured."
WHY_AT_WORK = "The model is at work; this time starts again when it has answered."
WHY_SEVERAL_CARDS = "There are several graphics cards, and the app does not know which one the model uses."

WATCH_EVERY_S = 5
WATCH_AFTER_FAILURE_S = 60
WATCH_AFTER_ANSWER_S = 600


class Per:
    """An amount over what it took (tokens over seconds, seconds over answers): the last 60 seconds, all of it, the highest.

    ``least``: what took less counts for none of the three; a text the engine still had in memory is "read" in a few
    milliseconds, which is no speed. The highest is the highest figure the last 60 seconds ever had, looked at or not, so
    neither ``now`` nor the average can be above it."""

    def __init__(self, least: float = 0.0) -> None:
        self._lock = threading.Lock()
        self._least = least
        self._seen: deque[tuple[float, float, float]] = deque(maxlen=4000)
        self._amount = self._over = 0.0
        self._max: float | None = None

    def add(self, amount: float | None, over: float | None) -> None:
        if amount is None or not over or over < max(0.0, self._least) or amount < 0:
            return
        with self._lock:
            self._expire()
            self._seen.append((ls._clock(), amount, over))
            self._amount += amount
            self._over += over
            self._highest(*self._sums())

    def _sums(self) -> tuple[float, float]:
        return sum(a for _, a, _o in self._seen), sum(o for _, _a, o in self._seen)

    def _highest(self, amount: float, over: float) -> None:
        if self._seen:
            self._max = amount / over if self._max is None else max(self._max, amount / over)

    def _expire(self) -> None:
        cut, (a, o) = ls._clock() - ls.WINDOW_S, self._sums()
        while self._seen and self._seen[0][0] <= cut:
            _at, gone, took = self._seen.popleft()
            a, o = (a - gone, o - took) if len(self._seen) > 1 else self._sums()
            self._highest(a, o)  # what is left was the last 60 seconds until the next one went or came

    def read(self) -> dict[str, Any]:
        with self._lock:
            self._expire()
            a, o = self._sums()
            return {"now": a / o if o else None, "avg": self._amount / self._over if self._over else None, "max": self._max}


_PER: dict[str, Per] = {}
_LOCK = threading.Lock()
_LAST: dict[str, Any] = {}  # model, backend, at, times (does the engine report them), reason
_RUNS: dict[int, dict[str, Any]] = {}  # task token -> its kind, the articles left, and when the last ones were done
_CPU = Per()  # a reading every five seconds, and only while the AI works: the last 60 seconds of them, never a covered minute


def reset() -> None:
    """Every counter back to a fresh start (at import, and for tests)."""
    global _CPU
    for name in RATES:
        ls._RATES[name] = ls.Rate()
    for name in ("write", "read"):
        _PER[name] = Per(least=0.1)
    for name in ("answer_s", "wait_s", "load_s", "read_s", "write_s", "context"):
        _PER[name] = Per()
    _CPU = Per()
    with _LOCK:
        _LAST.clear()
        _RUNS.clear()
    _watch_reset()


# --------------------------------------------------------------------------- #
# One answer
# --------------------------------------------------------------------------- #
def measured[**P, R](backend: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Measure a client's ``generate``: its answer and its exception go on unchanged."""

    def around(generate: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(generate)
        def timed(*args: P.args, **kwargs: P.kwargs) -> R:
            began = time.monotonic()
            try:
                result = generate(*args, **kwargs)
            except Exception as failure:
                if _prompt(args, kwargs):
                    _failed(failure)
                raise
            _answered(backend, result, time.monotonic() - began, _prompt(args, kwargs))
            return result

        return timed

    return around


def _prompt(args: tuple, kwargs: dict) -> bool:
    """Whether there was a prompt: an empty one is how a model is loaded or put away, and has no answer."""
    return bool(kwargs.get("prompt") or (len(args) > 1 and args[1]))


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53 else None


def _answered(backend: str, result: Any, wall: float, asked: bool) -> None:
    try:
        if not asked:
            return
        ls.bump("ai_answers")
        if not (result.text or "").strip():
            ls.bump("ai_empty")
        read, written = _count(result.prompt_eval_count), _count(result.eval_count)
        ls.bump("ai_tokens_written", written or 0)
        whole, load, reading, writing = (
            None if (ns := _count(v)) is None else ns / 1e9
            for v in (result.total_duration, result.load_duration, result.prompt_eval_duration, result.eval_duration)
        )
        _PER["answer_s"].add(wall, 1)
        _PER["read"].add(read, reading)
        _PER["write"].add(written, writing)
        if read is not None and written is not None:
            _PER["context"].add(read + written, 1)
        if whole is not None:
            _PER["load_s"].add(load or 0.0, 1)
            _PER["read_s"].add(reading or 0.0, 1)
            _PER["write_s"].add(writing or 0.0, 1)
            _PER["wait_s"].add(max(0.0, wall - (load or 0.0) - (reading or 0.0) - (writing or 0.0)), 1)
        with _LOCK:
            _LAST.update(model=result.model, backend=backend, at=ls._clock(), times=whole is not None,
                         said={"read": None not in (read, reading), "write": None not in (written, writing),
                               "context": None not in (read, written)})
    except Exception:  # noqa: BLE001 - counting must not break the work it counts
        _LOG.debug("live AI statistics: an answer was not counted", exc_info=False)


def _failed(failure: Exception) -> None:
    try:
        ls.bump("ai_failed")
        with _LOCK:
            _LAST["reason"] = _reason(failure)
    except Exception:  # noqa: BLE001 - see above
        _LOG.debug("live AI statistics: a failure was not counted", exc_info=False)


def _reason(failure: Exception) -> str:
    """One of this module's fixed sentences, from the kind of failure; its own words are never kept."""
    from src.llm.ollama import is_context_overflow

    if is_context_overflow(failure):
        return REASON_TOO_LONG
    if "not installed" in str(failure):
        return REASON_MISSING
    # The clients wrap httpx's error; its class is told by name, so this module needs no HTTP library.
    kinds = {c.__name__ for c in type(failure.__cause__ or failure).__mro__}
    if kinds & {"HTTPStatusError", "JSONDecodeError", "AttributeError"}:  # a refusal, or an answer that is not an answer's form
        return REASON_ERROR
    if kinds & {"ReadTimeout", "WriteTimeout", "PoolTimeout"}:
        return REASON_SLOW
    return REASON_UNREACHABLE if "HTTPError" in kinds else REASON_OTHER


# --------------------------------------------------------------------------- #
# Articles, and the runs they belong to
# --------------------------------------------------------------------------- #
def article_done(kind: str) -> None:
    """One article's result of this kind is stored."""
    ls.bump(f"ai_{kind}")


def follow(token: int | None, kind: str, left: int) -> None:
    """The background task ``token`` now begins to send ``left`` articles of this kind to the model (the ones it skips are not
    among them): its row can say how many are left, and for how long."""
    if token is not None:
        with _LOCK:
            _RUNS[token] = {"kind": kind, "left": left, "marks": deque([(ls._clock(), 0)], maxlen=20)}


def settled(token: int | None, n: int = 1, *, worked: bool = True) -> None:
    """The model is through with ``n`` articles of the run at once, whether their result was stored or failed. Not ``worked``:
    they were dropped without the model, which says nothing of its speed."""
    with _LOCK:
        run = _RUNS.get(token) if token is not None else None
        if run is not None:
            run["left"] = max(0, run["left"] - n)
            if worked:
                now, marks = ls._clock(), run["marks"]
                if _standstill(list(marks), now):  # the run stood still: its speed is measured afresh
                    marks.clear()
                    n = 0
                marks.append((now, n))


def tick() -> None:
    """Called with live_stats.tick, every five seconds: the processor while the AI works."""
    from src.llm.inflight import inflight

    if inflight()["n"]:
        _CPU.add(ls._GAUGES["cpu_all"].last(), 1)


def _standstill(marks: list[tuple[float, int]], now: float) -> bool:
    """The step in hand takes over three times as long as the steps before it: the run is paused, or that speed is over."""
    steps = len(marks) - 1
    return steps > 0 and now - marks[-1][0] > max(30.0, 3 * (marks[-1][0] - marks[0][0]) / steps)


def _seconds_left(left: int, marks: list[tuple[float, int]], now: float) -> float | None:
    """The time for ``left`` articles at the speed of the run's last steps. ``None`` before its first step and at a standstill."""
    if len(marks) < 2 or _standstill(marks, now):
        return None
    return left * (marks[-1][0] - marks[0][0]) / sum(n for _at, n in marks[1:])


def _left(kind: str) -> dict[str, Any]:
    """The articles still to be done in this kind's runs, and the time they take. Runs at the same time share the engine, and
    each one's speed is what it got of it, so the longest of their times is the time."""
    from src.monitoring import tasks

    now = ls._clock()
    with _LOCK:
        running = {row["token"] for row in tasks.snapshot()}  # read in here: a run that starts meanwhile is not taken for an ended one
        for token in [t for t in _RUNS if t not in running]:
            del _RUNS[token]
        runs = [(run["left"], list(run["marks"])) for run in _RUNS.values() if run["kind"] == kind and run["left"]]
    if not runs:
        return {}
    times = [_seconds_left(left, marks, now) for left, marks in runs]
    return {"left": sum(left for left, _marks in runs), "eta_seconds": None if None in times else max(t for t in times if t is not None)}


# --------------------------------------------------------------------------- #
# Ollama's loaded model and the graphics card, only while someone is looking
# --------------------------------------------------------------------------- #
_WATCH_LOCK = threading.Lock()
_WATCHING = False
_NEXT = {"model": 0.0, "card": 0.0}
_SEEN: dict[str, tuple[float, dict[str, Any]]] = {}
_CARD = {"load": Per(), "memory": Per()}


def _watch_reset() -> None:
    global _WATCHING
    with _WATCH_LOCK:
        _WATCHING = False
        _NEXT.update(model=0.0, card=0.0)
        _SEEN.clear()
        for name in _CARD:
            _CARD[name] = Per()


def _watch() -> None:
    """Start one reading on a thread of its own, when one is due and none is running. Never waits for it."""
    global _WATCHING
    with _LOCK:
        backend, at = _LAST.get("backend"), _LAST.get("at")
    now = ls._clock()
    if backend != "ollama" or at is None or now - at > WATCH_AFTER_ANSWER_S:
        return
    with _WATCH_LOCK:
        due = [what for what in _NEXT if now >= _NEXT[what]]
        if _WATCHING or not due:
            return
        _WATCHING = True
    try:
        threading.Thread(target=_read_both, args=(due,), name="oo-live-ai", daemon=True).start()
    except RuntimeError:  # no thread to be had: the figures stay "not measured"
        with _WATCH_LOCK:
            _WATCHING = False


def _read_both(due: list[str]) -> None:
    global _WATCHING
    try:
        for what in due:
            try:
                got = _read_model() if what == "model" else _read_card()
            except Exception:  # noqa: BLE001 - an unreadable figure is "not measured"
                got = None
            with _WATCH_LOCK:
                _NEXT[what] = ls._clock() + (WATCH_AFTER_FAILURE_S if got is None else WATCH_EVERY_S)
                if got is None:
                    _SEEN.pop(what, None)
                else:
                    _SEEN[what] = (ls._clock(), got)
    finally:
        with _WATCH_LOCK:
            _WATCHING = False


def _read_model() -> dict[str, Any] | None:
    """The model that answered last, as Ollama's own list of loaded models has it. The client refuses an address that is not
    this computer's, and asking for the list neither starts Ollama nor loads or keeps a model."""
    from src.llm.ollama import OllamaClient
    from src.llm.remote_models import _key

    client = OllamaClient(timeout=2.0)
    try:
        with _LOCK:
            name = _key(_LAST.get("model") or "")
        return next((m for m in client.loaded_models(strict=True) if _key(m["model"]) == name), {})
    finally:
        client.close()


def _read_card() -> dict[str, Any] | None:
    from src.monitoring.llm_throughput import _read_gpu_once

    got = _read_gpu_once()
    if got is not None and got["cards"] == 1:  # with several, the first is not always the one the model is on
        from src.llm.inflight import inflight

        if inflight()["n"]:
            _CARD["load"].add(got["utilization_pct"], 1)
        _CARD["memory"].add(got["memory_used_mb"] * 1024 * 1024, 1)
    return got


def _stays(loaded: dict[str, Any]) -> tuple[float | None, str]:
    """The seconds until Ollama puts the model away, and the words for when there is no such time. Ollama says "never" with a
    date centuries ahead, and moves the time only when an answer is finished: during a long one it is over."""
    from src.llm.inflight import inflight

    try:
        left = datetime.datetime.fromisoformat(loaded["expires_at"]).timestamp() - time.time()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):  # OSError: Windows, for a date long ago
        return None, WHY_NOT_LOADED
    if left <= 0 and inflight()["n"]:
        return None, WHY_AT_WORK
    return (max(0.0, left), "") if left < 366 * 86400 else (None, WHY_STAYS)


def _loaded() -> dict[str, Any]:
    """The loaded model as Ollama last said it, or nothing when that is over half a minute old."""
    with _WATCH_LOCK:
        at, got = _SEEN.get("model", (0.0, {}))
    return got if got and ls._clock() - at <= ls.FRESH_S else {}


def _why_unread() -> tuple[str, str]:
    """Why there is nothing of the loaded model, and of the card: from what the last look at each found, or that none was made
    or is not back yet."""
    with _WATCH_LOCK:
        seen, looked, now = dict(_SEEN), dict(_NEXT), ls._clock()
        fresh = {what for what, (at, _got) in seen.items() if now - at <= ls.FRESH_S}
        looking = _WATCHING
    first_look = "model" in seen or not looked["model"]  # the last look is too old, or there was none
    model = ls.WHY_NO_READING if looking and "model" not in fresh and first_look else WHY_NOT_LOADED
    if "card" in fresh and seen["card"][1].get("cards", 1) > 1:
        return model, WHY_SEVERAL_CARDS
    return model, WHY_NO_CARD if looked["card"] and "card" not in seen else ls.WHY_NO_READING


# --------------------------------------------------------------------------- #
# What the task manager reads
# --------------------------------------------------------------------------- #
def _shown_model(name: Any) -> str | None:
    from src.api.llm import _label_model

    return _label_model(name if isinstance(name, str) else "(not a name)") if name else None


def _context_length(backend: str | None) -> int | None:
    """The tokens the model can read and write in one go: what Ollama says of the loaded model, or what the vLLM server said
    of itself when an AI run last asked it (src/ai_layer/coverage.py, which asks again after five minutes). Never the length
    set in Settings, nor an estimate. Nothing is asked of an engine here."""
    if backend != "vllm":
        return _count(_loaded().get("context_length")) or None
    from src.ai_layer.coverage import WINDOW_TTL_S, _window_cache

    now = time.monotonic()
    return next((out["tokens"] for at, out in list(_window_cache.values()) if out.get("served") and now - at < WINDOW_TTL_S), None)


def ai_groups() -> list[dict[str, Any]]:
    """The four AI groups of :func:`src.monitoring.live_stats.snapshot`. Asking is what keeps :func:`_watch` reading."""
    _watch()
    with _LOCK:
        last = dict(_LAST)
    backend = last.get("backend")
    lately = last.get("at") is not None and ls._clock() - last["at"] <= ls.WINDOW_S
    no_cpu = ls._GAUGES["cpu_all"].why() if ls._GAUGES["cpu_all"].last() is None else ls.WHY_NO_READING if lately else WHY_NO_ANSWER

    def per(key: str, label: str, unit: str) -> dict[str, Any]:
        reported = last.get("said", {}).get(key, last.get("times") is not False or key == "answer_s")
        return ls._row(f"ai_{key}", label, unit, _PER[key].read(),
                       WHY_NOT_REPORTED if not reported else WHY_TOO_FAST if lately else WHY_NO_ANSWER)

    def value(key: str, label: str, unit: str, now: Any, why: str) -> dict[str, Any]:
        return ls._row(f"ai_{key}", label, unit, {"now": now}, why)

    failed = ls._rate("ai_failed", "Failed AI answers per minute")
    if last.get("reason"):
        failed["last_reason"] = last["reason"]
    loaded = _loaded()
    unread, no_card = (WHY_NOT_REPORTED,) * 2 if backend == "vllm" else _why_unread()
    size, card = _count(loaded.get("size_bytes")), _count(loaded.get("vram_bytes"))
    stays, why_stays = _stays(loaded)
    model = _shown_model(last.get("model"))
    return [
        {"key": "ai_speed", "label": "AI speed", "rows": [
            per("write", "Tokens written per second", "per_second"),
            per("read", "Tokens read per second", "per_second"),
            per("answer_s", "Time per answer", "seconds"),
            per("wait_s", "Time waiting, per answer", "seconds"),
            per("load_s", "Time loading the model, per answer", "seconds"),
            per("read_s", "Time reading, per answer", "seconds"),
            per("write_s", "Time writing, per answer", "seconds"),
        ]},
        {"key": "ai_work", "label": "AI work", "rows": [
            ls._rate("ai_answers", "AI answers per minute"),
            *({**ls._rate(f"ai_{kind}", label), **_left(kind)} for kind, label in KINDS.items()),
            failed,
            ls._rate("ai_retried", "AI tasks tried again per minute"),
            ls._rate("ai_empty", "Empty AI answers per minute"),
            ls._rate("ai_bad_format", "AI answers in the wrong format per minute"),
        ]},
        {"key": "ai_model", "label": "AI model", "rows": [
            value("model", "Model used last", "text", model, WHY_NO_MODEL),
            value("limit", "Tokens the model can hold", "count", _context_length(backend),
                  WHY_NO_MODEL if not backend else WHY_NOT_ASKED if backend == "vllm" else WHY_NOT_REPORTED if loaded else unread),
            per("context", "Tokens used per answer", "count"),
            ls._rate("ai_in_parts", "Long articles read in parts per minute"),
            value("stays", "The model stays loaded for", "seconds", stays, unread if why_stays == WHY_NOT_LOADED else why_stays),
        ]},
        {"key": "ai_machine", "label": "AI on this computer", "rows": [
            value("size", "Memory used by the model", "bytes", size, unread),
            value("share", "Part of the model on the graphics card", "percent",
                  100.0 * card / size if size and card is not None and card <= size else None, unread),
            ls._row("ai_gpu", "Graphics card load while the AI works", "percent", _CARD["load"].read(), no_card),
            ls._row("ai_vram", "Graphics card memory in use", "bytes", _CARD["memory"].read(), no_card),
            ls._row("ai_cpu", "Processor, whole computer, while the AI works", "percent", _CPU.read(), no_cpu),
        ]},
    ]


reset()
