"""The AI part of the live statistics, and their daily history (R1256): what is counted, what is read, what is kept."""

from __future__ import annotations

import datetime
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from src.llm.ollama import GenerationResult, LLMError, LLMUnavailable, OllamaClient
from src.monitoring import live_ai, live_history, tasks
from src.monitoring import live_stats as ls

MODEL = "tiny:1b"
S = 1_000_000_000


class Clock:
    t = 1200.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch, tmp_path):
    c = Clock()
    monkeypatch.setattr(ls, "_clock", c)
    monkeypatch.setattr(live_history, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(live_history, "_today", lambda: "2026-01-03")
    ls._reset()
    live_ai.reset()
    live_history._reset_for_tests()
    yield c
    monkeypatch.undo()
    ls._reset()
    live_ai.reset()
    live_history._reset_for_tests()


@pytest.fixture
def no_watch(monkeypatch):
    monkeypatch.setattr(live_ai, "_watch", lambda: None)


def _rows(group: str) -> dict:
    return {r["key"]: r for g in ls.snapshot()["groups"] if g["key"] == group for r in g["rows"]}


def _ollama(answer) -> OllamaClient:
    """A client whose daemon answers ``answer`` to every generation and lists the one model."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "model": MODEL}]})
        return answer(request)

    return OllamaClient(client=httpx.Client(base_url="http://ollama.test", transport=httpx.MockTransport(handle)))


def _said(**extra) -> dict:
    return {"response": "Three cats.", "prompt_eval_count": 600, "eval_count": 40, "total_duration": 7 * S, "load_duration": S,
            "prompt_eval_duration": 2 * S, "eval_duration": 4 * S, **extra}


def test_an_answer_of_ollama_gives_every_speed_from_its_own_times(clock, no_watch, monkeypatch):
    wall = iter((100.0, 108.0))
    monkeypatch.setattr(live_ai, "time", SimpleNamespace(monotonic=lambda: next(wall), time=lambda: 0.0))
    got = _ollama(lambda r: httpx.Response(200, json=_said())).generate("Summarise.", model=MODEL)
    assert got.text == "Three cats."
    now = {k: r["now"] for k, r in _rows("ai_speed").items()}
    assert now == {"ai_write": 10.0, "ai_read": 300.0, "ai_answer_s": 8.0, "ai_wait_s": 1.0, "ai_load_s": 1.0, "ai_read_s": 2.0,
                   "ai_write_s": 4.0}
    assert _rows("ai_work")["ai_answers"]["now"] == 1
    model = _rows("ai_model")
    assert (model["ai_model"]["now"], model["ai_context"]["now"]) == (MODEL, 640)
    clock.t += 61
    row = _rows("ai_speed")["ai_write"]
    assert (row["now"], row["avg"], row["max"], row["why"]) == (None, 10.0, 10.0, live_ai.WHY_NO_ANSWER)


def test_an_engine_that_reports_no_times_says_so_and_nothing_is_made_up(clock, no_watch):
    class Served:
        @live_ai.measured("vllm")
        def generate(self, prompt, *, model=""):
            return GenerationResult(model=model, text="Ok", prompt_eval_count=10, eval_count=5)

    Served().generate("Hello", model=MODEL)
    speed = _rows("ai_speed")
    assert speed["ai_answer_s"]["now"] is not None
    for key in ("ai_write", "ai_read", "ai_wait_s", "ai_load_s", "ai_read_s", "ai_write_s"):
        assert (speed[key]["now"], speed[key]["why"]) == (None, live_ai.WHY_NOT_REPORTED)


def test_loading_a_model_is_no_answer_and_an_empty_answer_is_counted_as_one(clock, no_watch):
    client = _ollama(lambda r: httpx.Response(200, json=_said(response="  ")))
    client.generate("", model=MODEL)
    assert _rows("ai_work")["ai_answers"]["total"] == 0
    client.generate("Hello", model=MODEL)
    work = _rows("ai_work")
    assert (work["ai_answers"]["total"], work["ai_empty"]["total"]) == (1, 1)


def _refuse(kind):
    def answer(request):
        raise kind("a secret address", request=request)

    return answer


@pytest.mark.parametrize(("answer", "model", "error", "reason"), [
    (_refuse(httpx.ConnectError), MODEL, LLMUnavailable, live_ai.REASON_UNREACHABLE),
    (_refuse(httpx.ReadTimeout), MODEL, LLMUnavailable, live_ai.REASON_SLOW),
    (lambda r: httpx.Response(500, json={"error": "a secret address"}), MODEL, LLMError, live_ai.REASON_ERROR),
    (lambda r: httpx.Response(500, json={"error": "context length exceeded"}), MODEL, LLMError, live_ai.REASON_TOO_LONG),
    (lambda r: httpx.Response(404, json={"error": "gone"}), MODEL, LLMUnavailable, live_ai.REASON_MISSING),
    (lambda r: httpx.Response(200, json=_said()), "other:1b", LLMUnavailable, live_ai.REASON_MISSING),
    (lambda r: httpx.Response(200, json=_said()), "big:cloud", LLMError, live_ai.REASON_OTHER),
])
def test_a_failure_is_raised_unchanged_and_kept_as_a_fixed_sentence(clock, no_watch, answer, model, error, reason):
    with pytest.raises(error):
        _ollama(answer).generate("Hello", model=model)
    work = _rows("ai_work")
    assert (work["ai_failed"]["total"], work["ai_failed"]["last_reason"], work["ai_answers"]["total"]) == (1, reason, 0)
    assert "secret" not in json.dumps(ls.snapshot())


def test_a_broken_counter_never_breaks_an_answer(clock, no_watch, monkeypatch):
    monkeypatch.setattr(ls, "bump", lambda *a, **k: 1 / 0)
    assert _ollama(lambda r: httpx.Response(200, json=_said())).generate("Hello", model=MODEL).text == "Three cats."


@pytest.fixture
def run():
    """Start background tasks for the test; every one of them ends with it."""
    tokens = []

    def start(kind: str, left: int) -> int:
        tokens.append(tasks.register("llm", "Summarizing", total=1000))
        live_ai.follow(tokens[-1], kind, left)
        return tokens[-1]

    yield start
    for token in tokens:
        tasks.finish(token)


def _wait(kind: str = "summary"):
    row = _rows("ai_work")[f"ai_{kind}"]
    return row.get("left"), row.get("eta_seconds")


def test_the_time_left_comes_from_articles_the_model_worked_on(clock, no_watch, run):
    token = run("summary", 20)
    assert _wait() == (20, None)  # no article done yet: no time
    clock.t += 180  # a slow computer: three minutes an article
    live_ai.settled(token)
    assert _wait() == (19, 19 * 180.0)
    clock.t += 170
    assert _wait() == (19, 19 * 180.0)  # the article in hand is still one of those left
    clock.t += 400
    assert _wait() == (19, None)  # paused, or that speed is over
    clock.t = 1200.0 + 360
    live_ai.settled(token)
    live_ai.settled(token, 8, worked=False)  # dropped without the model: no speed
    assert _wait() == (10, 1800.0)
    assert _wait("translation") == (None, None)
    tasks.finish(token)
    assert _wait() == (None, None)


def test_a_standstill_is_no_part_of_the_speed(clock, no_watch, run):
    token = run("summary", 20)
    for step in (30, 30, 3600):
        clock.t += step
        live_ai.settled(token)
    assert _wait() == (17, None)
    clock.t += 30
    live_ai.settled(token)
    assert _wait() == (16, 480.0)


def test_articles_done_several_at_once_count_as_one_step(clock, no_watch, run):
    token = run("summary", 100)
    for _ in range(3):
        clock.t += 40
        live_ai.settled(token, 4)
    assert _wait() == (88, 880.0)


def test_two_runs_at_once_share_the_engine_so_the_longest_time_is_the_time(clock, no_watch, run):
    a, b = run("summary", 11), run("summary", 21)
    clock.t += 10
    live_ai.settled(a)
    live_ai.settled(b)
    assert _wait() == (30, 200.0)


def test_a_keyword_run_says_what_is_left_without_what_they_skip(clock, no_watch, run, monkeypatch):
    from contextlib import nullcontext

    from src.ai_layer import jobs

    known = SimpleNamespace(execute=lambda _q: SimpleNamespace(all=lambda: [(1,), (2,)]), commit=lambda: None)
    monkeypatch.setattr(jobs, "session_scope", lambda: nullcontext(known))
    monkeypatch.setattr(jobs.ai_store, "record_keywords", lambda *a, **k: 1)
    seen = []

    def extract(*a, **k):
        seen.append(_wait("keywords")[0])
        clock.t += 30
        return ["x"]

    monkeypatch.setattr(jobs, "extract_terms", extract)
    work = [jobs.ArticleWork(n, "a", "b", "en") for n in (1, 2, 3, 4, 5)]
    token = run("prompts", 0)
    list(jobs.extract_for_articles(work, None, model=MODEL, run=token))
    assert seen == [3, 2, 1]
    assert _wait("keywords") == (None, None)


# --------------------------------------------------------------------------- #
# Ollama's list of loaded models
# --------------------------------------------------------------------------- #
class Daemon:
    """Stands in for the client of the watch: counts the reads, and answers or fails."""

    n_cards = 1

    def __init__(self, monkeypatch, loaded=None):
        self.reads, self.cards, self.loaded, self.threads = 0, 0, loaded, []
        monkeypatch.setattr("src.llm.ollama.OllamaClient", lambda **k: self)
        monkeypatch.setattr("src.monitoring.llm_throughput._read_gpu_once", self.card)
        real = threading.Thread

        def start(target, args, **k):
            t = real(target=target, args=args)
            self.threads.append(t)
            return t

        monkeypatch.setattr(live_ai.threading, "Thread", start)

    def loaded_models(self, *, strict):
        assert strict
        self.reads += 1
        if self.loaded is None:
            raise httpx.ConnectError("no daemon")
        return self.loaded

    def card(self):
        self.cards += 1
        return {"utilization_pct": 80.0, "memory_used_mb": 1000.0, "memory_total_mb": 8000.0, "cards": self.n_cards}

    def close(self):
        pass

    def look(self):
        ls.snapshot()
        for t in self.threads:
            t.join(10)
        return ls.snapshot()


def _answered(backend="ollama"):
    live_ai._LAST.update(backend=backend, model=MODEL, at=ls._clock(), times=True)


def test_the_loaded_model_is_read_at_most_every_five_seconds_and_only_near_an_answer(clock, monkeypatch):
    soon = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=4)).isoformat()
    daemon = Daemon(monkeypatch, [{"model": "other", "size_bytes": 1, "vram_bytes": 1, "context_length": 1, "expires_at": None},
                                  {"model": MODEL.upper(), "size_bytes": 4000, "vram_bytes": 1000, "context_length": 8192, "expires_at": soon}])
    daemon.look()
    assert (daemon.reads, daemon.cards) == (0, 0)  # no answer yet: nothing is asked
    _answered("vllm")
    daemon.look()
    assert (daemon.reads, daemon.cards) == (0, 0)
    _answered()
    daemon.look()
    machine, model = _rows("ai_machine"), _rows("ai_model")
    assert (machine["ai_size"]["now"], machine["ai_share"]["now"], machine["ai_vram"]["now"]) == (4000, 25.0, 1000 * 1024 * 1024)
    assert machine["ai_gpu"]["now"] is None  # no answer in progress: the card's load is not the AI's
    assert model["ai_limit"]["now"] == 8192 and 230 < model["ai_stays"]["now"] <= 240
    for _ in range(4):
        daemon.look()
    assert (daemon.reads, daemon.cards) == (1, 1)
    clock.t += 5
    daemon.look()
    assert (daemon.reads, daemon.cards) == (2, 2)
    clock.t += live_ai.WATCH_AFTER_ANSWER_S + 1
    daemon.look()
    assert (daemon.reads, daemon.cards) == (2, 2)
    assert _rows("ai_machine")["ai_size"]["why"] == live_ai.WHY_NOT_LOADED


@pytest.mark.parametrize(("entry", "want"), [
    ({"tokens": 8192, "backend": "vllm", "served": True}, 8192),
    ({"tokens": 3072, "backend": "vllm"}, None),  # what a start now would choose: an estimate
    ({"tokens": 4096}, None),  # the length set in Settings
])
def test_the_length_of_a_vllm_model_is_the_server_s_own_word(clock, monkeypatch, entry, want):
    import time

    from src.ai_layer import coverage

    monkeypatch.setattr(coverage, "_window_cache", {"backend:auto": (time.monotonic(), entry)})
    _answered("vllm")
    row = _rows("ai_model")["ai_limit"]
    assert (row["now"], row.get("why")) == (want, None if want else live_ai.WHY_NOT_ASKED)
    monkeypatch.setattr(coverage, "_window_cache", {"backend:auto": (time.monotonic() - coverage.WINDOW_TTL_S - 1, entry)})
    assert _rows("ai_model")["ai_limit"]["now"] is None


def test_a_failed_read_is_not_measured_and_waits_a_minute(clock, monkeypatch):
    daemon = Daemon(monkeypatch)
    _answered()
    for _ in range(11):
        daemon.look()
        clock.t += 5
    assert daemon.reads == 1
    assert _rows("ai_machine")["ai_size"] | {"trend": 0} == {
        "key": "ai_size", "label": "Memory used by the model", "unit": "bytes", "now": None, "avg": None, "max": None, "total": None,
        "trend": 0, "why": live_ai.WHY_NOT_LOADED}
    clock.t += 5
    daemon.look()
    assert daemon.reads == 2


def test_one_reading_at_a_time(clock, monkeypatch):
    started = []
    monkeypatch.setattr(live_ai.threading, "Thread", lambda **k: SimpleNamespace(start=lambda: started.append(1)))
    _answered()
    for _ in range(3):
        ls.snapshot()
        clock.t += 60
    assert started == [1]


def test_nothing_but_the_page_asks_ollama(clock, monkeypatch):
    daemon = Daemon(monkeypatch, [])
    _answered()
    ls.tick()
    live_history.days()
    assert (daemon.reads, daemon.threads) == (0, [])


@pytest.mark.parametrize(("said", "why"), [
    ("2318-01-01T00:00:00Z", live_ai.WHY_STAYS), ("nonsense", live_ai.WHY_NOT_LOADED), (None, live_ai.WHY_NOT_LOADED)])
def test_a_model_that_is_never_put_away_has_no_time(said, why):
    assert live_ai._stays({"expires_at": said}) == (None, why)


def test_the_time_a_model_stays_is_not_zero_while_it_works(monkeypatch):
    past = {"expires_at": "2020-01-01T00:00:00Z"}
    assert live_ai._stays(past) == (0.0, "")
    monkeypatch.setattr("src.llm.inflight.inflight", lambda: {"n": 1})
    assert live_ai._stays(past) == (None, live_ai.WHY_AT_WORK)


def test_with_several_cards_none_is_taken_for_the_model_s(clock, monkeypatch):
    daemon = Daemon(monkeypatch, [])
    daemon.n_cards = 2
    _answered()
    daemon.look()
    rows = _rows("ai_machine")
    assert {(rows[k]["now"], rows[k]["max"], rows[k]["why"]) for k in ("ai_gpu", "ai_vram")} == {(None, None, live_ai.WHY_SEVERAL_CARDS)}


def test_an_odd_answer_of_the_engine_never_breaks_the_figures(clock, monkeypatch):
    daemon = Daemon(monkeypatch, [{"model": MODEL, "size_bytes": 10**400, "vram_bytes": -5, "context_length": 1, "expires_at": None}])
    _answered()
    daemon.look()
    machine = _rows("ai_machine")
    assert machine["ai_size"]["now"] is None and machine["ai_share"]["now"] is None
    live_ai._LAST["model"] = {"a": 1}
    assert _rows("ai_model")["ai_model"]["now"] == "(name not shown)"


# --------------------------------------------------------------------------- #
# The three figures of a row agree
# --------------------------------------------------------------------------- #
def test_the_highest_is_never_below_what_the_row_showed_nor_the_average(clock):
    """Ten seconds of a slow answer, then a fast one: when the slow one is a minute old, the fast one's speed is the figure."""
    per = live_ai.Per()
    per.add(100, 10)
    clock.t += 50
    per.add(1000, 1)
    assert per.read()["now"] == pytest.approx(100.0)
    clock.t += 20
    got = per.read()
    assert (got["now"], got["max"]) == (1000.0, 1000.0) and got["avg"] == pytest.approx(100.0)
    batches = ls.Batches()
    batches.add(100, 100.0)
    clock.t += 50
    batches.add(1000, 10.0)
    clock.t += 20
    got = batches.read(True)
    assert got["now"] == got["max"] == 6000.0


@pytest.mark.parametrize("seed", range(20))
def test_no_order_of_answers_puts_the_average_or_the_last_minute_above_the_highest(clock, seed):
    import random

    rnd = random.Random(seed)
    per, shown = live_ai.Per(), 0.0
    for _ in range(80):
        per.add(rnd.uniform(1, 100), rnd.uniform(0.1, 30))
        clock.t += rnd.choice((0, 3, 25, 59, 61, 200))
        got = per.read()
        shown = max(shown, got["now"] or 0.0)
        assert max(shown, got["avg"]) <= got["max"] * (1 + 1e-9)


def test_answers_too_short_to_time_say_so(clock, no_watch):
    clock.t += 5
    _ollama(lambda r: httpx.Response(200, json=_said(prompt_eval_duration=S // 100, eval_duration=S // 20))).generate("x", model=MODEL)
    speed = _rows("ai_speed")
    assert {(speed[k]["now"], speed[k]["avg"], speed[k]["max"], speed[k]["why"]) for k in ("ai_read", "ai_write")} == {
        (None, None, None, live_ai.WHY_TOO_FAST)}
    clock.t += 61
    assert _rows("ai_speed")["ai_read"]["why"] == live_ai.WHY_NO_ANSWER
    _ollama(lambda r: httpx.Response(200, json=_said(prompt_eval_count=None))).generate("x", model=MODEL)
    assert _rows("ai_speed")["ai_read"]["why"] == _rows("ai_model")["ai_context"]["why"] == live_ai.WHY_NOT_REPORTED


def test_a_batch_that_left_before_it_made_a_speed_counts_for_no_average(clock):
    batches = ls.Batches()
    batches.add(10_000, 0.5)
    clock.t += 61
    batches.add(10_000, 61.0)
    got = batches.read(True)
    assert got["now"] == got["avg"] == got["max"] == pytest.approx(10_000 * 60 / 61) and got["total"] == 20_000


def test_before_the_first_look_is_back_nothing_is_said_to_be_missing(clock, monkeypatch):
    """The reasons are what the last look found, never a guess: not "no card" before one was looked for."""
    machine = _rows("ai_machine")
    assert (machine["ai_gpu"]["why"], machine["ai_size"]["why"]) == (ls.WHY_NO_READING, live_ai.WHY_NOT_LOADED)
    monkeypatch.setattr(live_ai.threading, "Thread", lambda **k: SimpleNamespace(start=lambda: None))
    _answered()
    machine = _rows("ai_machine")
    assert machine["ai_gpu"]["why"] == machine["ai_size"]["why"] == ls.WHY_NO_READING


def test_a_computer_without_a_card_says_none_was_found(clock, monkeypatch):
    daemon = Daemon(monkeypatch, [])
    daemon.card = lambda: None
    monkeypatch.setattr("src.monitoring.llm_throughput._read_gpu_once", daemon.card)
    _answered()
    daemon.look()
    assert _rows("ai_machine")["ai_gpu"]["why"] == live_ai.WHY_NO_CARD


def test_a_burst_of_work_has_the_processor_s_highest_too(clock, no_watch, monkeypatch):
    monkeypatch.setattr("src.llm.inflight.inflight", lambda: {"n": 1})
    for level, times in ((95.0, 8), (20.0, 14)):
        clock.t += 300
        for _ in range(times):
            clock.t += 5
            ls._GAUGES["cpu_all"].put(level)
            live_ai.tick()
    row = _rows("ai_machine")["ai_cpu"]
    assert (row["now"], row["max"]) == (20.0, 95.0) and 20.0 < row["avg"] < 95.0


def test_the_card_s_tool_is_never_taken_from_the_current_folder(tmp_path, monkeypatch):
    import os
    import sys

    from src.monitoring import llm_throughput

    name = "nvidia-smi.bat" if sys.platform == "win32" else "nvidia-smi"
    planted, real = tmp_path / "planted", tmp_path / "real"
    for folder in (planted, real):
        folder.mkdir()
        (folder / name).write_text("exit 1\n", encoding="utf-8")
        (folder / name).chmod(0o755)
    monkeypatch.chdir(planted)
    monkeypatch.setenv("PATH", os.pathsep.join(["", "."]))
    assert llm_throughput._nvidia_smi() is None
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(real)]))
    found = llm_throughput._nvidia_smi()
    assert found is not None and os.path.dirname(found) == str(real)


def test_the_real_client_reads_the_list_and_strict_raises():
    listed = {"models": [{"name": MODEL, "size": 9, "size_vram": 3, "context_length": 4096, "expires_at": "2026-12-27T10:00:00.123456789Z"}]}
    client = OllamaClient(client=httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=listed) if r.url.path == "/api/ps" else httpx.Response(404))))
    assert client.loaded_models(strict=True) == [
        {"model": MODEL, "vram_bytes": 3, "size_bytes": 9, "context_length": 4096, "expires_at": "2026-12-27T10:00:00.123456789Z"}]
    down = OllamaClient(client=httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(_refuse(httpx.ConnectError))))
    assert down.loaded_models() == []
    with pytest.raises(httpx.ConnectError):
        down.loaded_models(strict=True)


def test_the_list_of_loaded_models_is_read_within_a_size_and_a_time(monkeypatch):
    """Whatever listens at the address is asked every few seconds while the section is open."""
    from src.llm import ollama

    sent: list[int] = []

    def pieces(size: int):
        for _ in range(200):
            sent.append(size)
            yield b" " * size

    def ask(answer: httpx.Response, *, strict: bool = True):
        sent.clear()
        return OllamaClient(client=httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(lambda r: answer))).loaded_models(strict=strict)

    with pytest.raises(httpx.ReadError, match="larger than"):
        ask(httpx.Response(200, content=pieces(65536)))
    assert sum(sent) <= ollama._LIST_MAX_BYTES + 2 * 65536, "the rest is not read"
    assert ask(httpx.Response(200, content=pieces(65536)), strict=False) == []
    with pytest.raises(httpx.DecodingError, match="packed"):
        ask(httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=pieces(10)))
    assert not sent
    assert ask(httpx.Response(200, content=iter([b'{"models": [', b'{"name": "a"}]}'])))[0]["model"] == "a"
    now = [0.0]
    monkeypatch.setattr(ollama.time, "monotonic", lambda: now[0])

    def client(body, before: float):
        def answer(request: httpx.Request) -> httpx.Response:
            assert request.headers["accept-encoding"] == "identity"
            now[0] += before
            return httpx.Response(200, content=body)

        return OllamaClient(client=httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(answer)))

    def slowly():
        while True:
            now[0] += 2.0
            yield b" "

    with pytest.raises(httpx.ReadTimeout, match="longer than 5 s"):
        client(slowly(), 0.0).loaded_models(strict=True)
    assert now[0] == 6.0
    assert client(b'{"models": [{"name": "a"}]}', 60.0).loaded_models(strict=True)[0]["model"] == "a", "a busy Ollama begins late"



# --------------------------------------------------------------------------- #
# The daily history
# --------------------------------------------------------------------------- #
def _cell(day: dict, key: str):
    return day["cells"][[c[0] for c in live_history.COLUMNS].index(key)]


def test_a_day_keeps_its_total_and_its_highest_minute_across_restarts(clock, tmp_path):
    ls.bump("articles_stored", 40)
    clock.t += 120
    ls.bump("articles_stored", 10)
    live_history.flush()
    ls._reset()  # a restart
    live_history._reset_for_tests()
    ls.bump("articles_stored", 5)
    [day] = live_history.days()["days"]
    assert _cell(day, "articles_stored") == [55, 40]
    assert _cell(day, "keywords_new") is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live_stats_days.json", "live_stats_days.json.lock"]


def test_midnight_starts_a_new_day_and_ninety_are_kept(clock, monkeypatch):
    for n in range(100):
        monkeypatch.setattr(live_history, "_today", lambda n=n: (datetime.date(2026, 1, 1) + datetime.timedelta(days=n)).isoformat())
        live_history.tick()
        ls.bump("articles_stored", n + 1)
        clock.t += 90
    ls.bump("articles_stored", 7)
    monkeypatch.setattr(live_history, "_today", lambda: "2026-04-11")
    live_history.tick()  # what was counted before midnight stays in the day that ended
    days = live_history.days()["days"]
    assert (days[0]["day"], _cell(days[0], "articles_stored")) == ("2026-04-10", [107, 100])
    # The last ninety days of the calendar, today's (still empty) among them; days the app did not run in count too.
    assert (len(days), days[-1]["day"]) == (live_history.KEEP_DAYS - 1, "2026-01-12")
    monkeypatch.setattr(live_history, "_today", lambda: "2026-07-08")
    live_history.tick()
    ls.bump("articles_stored")
    live_history.flush()
    assert [d["day"] for d in live_history.days()["days"]] == ["2026-07-08", "2026-04-10"]


def test_two_of_the_app_on_one_folder_lose_no_count(clock, monkeypatch):
    """The second one read the file before the first wrote its last counts; each adds only what it counted itself."""
    ls.bump("articles_stored", 100)
    live_history.flush()
    other = dict(live_history._DAYS or {})
    ls.bump("articles_stored", 900)
    live_history.flush()
    ls._reset()
    live_history._reset_for_tests()
    monkeypatch.setattr(live_history, "_DAYS", {d: {k: list(v) for k, v in c.items()} for d, c in other.items()})
    clock.t += 61
    ls.bump("articles_stored", 5)
    live_history.flush()
    live_history.flush()  # and none twice
    [day] = live_history.days()["days"]
    assert _cell(day, "articles_stored") == [1005, 1000]


def test_the_file_holds_days_counters_and_whole_numbers_only(clock, tmp_path):
    ls.bump("sources_new", 2)
    ls.import_batch("articles", 100, 2.0)
    live_history.flush()
    doc = json.loads((tmp_path / "live_stats_days.json").read_text(encoding="utf-8"))
    [(day, got)] = doc["days"].items()
    assert datetime.date.fromisoformat(day)
    assert got == {"sources_new": [2, 2], "import_articles": [100, 0]}  # a batch has no highest minute


def test_the_highest_minute_of_a_day_is_never_more_than_the_day(clock, monkeypatch):
    monkeypatch.setattr(live_history, "_today", lambda: "2026-01-01")
    live_history.tick()
    ls.bump("articles_stored", 500)
    monkeypatch.setattr(live_history, "_today", lambda: "2026-01-02")
    live_history.tick()
    clock.t += 20
    ls.bump("articles_stored")
    assert [_cell(d, "articles_stored") for d in live_history.days()["days"]] == [[1, 1], [500, 500]]


def test_a_new_day_s_highest_minute_holds_nothing_of_yesterday(clock, monkeypatch):
    monkeypatch.setattr(live_history, "_today", lambda: "2026-01-01")
    live_history.tick()
    ls.bump("articles_stored", 500)
    monkeypatch.setattr(live_history, "_today", lambda: "2026-01-02")
    for _ in range(60):  # ten articles every five seconds, for five minutes
        live_history.tick()
        clock.t += 5
        ls.bump("articles_stored", 10)
    assert _cell(live_history.days()["days"][0], "articles_stored") == [600, 120]


def test_a_file_that_cannot_be_read_now_is_not_written_over(clock, tmp_path, monkeypatch):
    from pathlib import Path

    from fastapi.testclient import TestClient

    from src.api.main import app

    old = json.dumps({"schema": 1, "days": {"2026-01-01": {"sources_new": [3, 2]}}})
    (tmp_path / "live_stats_days.json").write_text(old, encoding="utf-8")
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, **k: (_ for _ in ()).throw(PermissionError("busy")) if self.parent == tmp_path else real(self, **k))
    ls.bump("sources_new")
    live_history.flush()
    assert TestClient(app).get("/api/system/live-stats/days").status_code == 503
    monkeypatch.setattr(Path, "read_text", real)
    assert (tmp_path / "live_stats_days.json").read_text(encoding="utf-8") == old
    live_history.flush()
    assert [_cell(d, "sources_new") for d in live_history.days()["days"]] == [[1, 1], [3, 2]]


@pytest.mark.parametrize("wrong", ["1970-01-01", "2022-01-01", "2027-06-01"])
@pytest.mark.parametrize("counted", [False, True])
def test_a_start_with_a_wrong_clock_does_not_empty_the_history(clock, tmp_path, monkeypatch, wrong, counted):
    path = tmp_path / "live_stats_days.json"
    good = [(datetime.date(2026, 1, 3) - datetime.timedelta(days=n)).isoformat() for n in range(1, 90)]
    path.write_text(json.dumps({"schema": 1, "days": {d: {"sources_new": [3, 2]} for d in good}}), encoding="utf-8")
    monkeypatch.setattr(live_history, "_today", lambda: wrong)
    if counted and wrong < "2026":  # a clock behind: what is counted meanwhile goes to the wrong day, and costs no other
        ls.bump("sources_new")
    live_history.tick()
    assert [d["day"] for d in live_history.days()["days"]] == ([wrong] if counted and wrong < "2026" else [])
    monkeypatch.setattr(live_history, "_today", lambda: "2026-01-03")
    live_history.tick()
    ls.bump("sources_new")
    live_history.flush()
    assert set(good) <= {d["day"] for d in live_history.days()["days"]}
    assert set(json.loads(path.read_text(encoding="utf-8"))["days"]) == {*good, "2026-01-03"}


def test_days_dated_ahead_are_not_in_the_table_and_are_bounded(clock, tmp_path):
    path = tmp_path / "live_stats_days.json"
    path.write_text(json.dumps({"schema": 1, "days": {f"{y}-01-01": {"sources_new": [3, 2]} for y in range(2027, 2227)}}), encoding="utf-8")
    ls.bump("sources_new")
    live_history.flush()
    assert [d["day"] for d in live_history.days()["days"]] == ["2026-01-03"]
    assert len(json.loads(path.read_text(encoding="utf-8"))["days"]) == 1 + live_history.KEEP_DAYS


def test_what_is_not_a_file_of_the_app_is_not_opened(clock, tmp_path):
    import os

    path = tmp_path / "live_stats_days.json"
    if hasattr(os, "mkfifo"):
        os.mkfifo(path)
        assert live_history.days()["days"] == []
        path.unlink()
        live_history._reset_for_tests()
    with path.open("wb") as f:
        f.truncate(live_history._MOST_BYTES + 1)
    assert live_history.days()["days"] == []


@pytest.mark.parametrize("text", ["", "{", "[]", '{"schema":1,"days":{"x":{}}}', '{"schema":2,"days":{"2026-01-01":{"sources_new":[1,1]}}}'])
def test_a_damaged_file_is_no_history_and_no_error(clock, tmp_path, text):
    (tmp_path / "live_stats_days.json").write_text(text, encoding="utf-8")
    assert live_history.days()["days"] == []


def test_only_known_counters_and_plain_numbers_are_read_back(clock, tmp_path):
    (tmp_path / "live_stats_days.json").write_text(json.dumps({"schema": 1, "days": {"2026-01-01": {
        "sources_new": [3, 2], "articles_stored": [-1, 0], "keywords_new": [1.5, 1], "<b>": [1, 1], "ai_failed": [True, 1], "ai_empty": 7}, "2026-W01-1": {"sources_new": [1, 1]}, "2026-01-02": []}}), encoding="utf-8")
    [day] = live_history.days()["days"]
    assert [c for c in day["cells"] if c] == [[3, 2]]


def test_nothing_is_written_when_nothing_was_counted_or_the_folder_was_erased(clock, tmp_path, monkeypatch):
    live_history.flush()
    assert not list(tmp_path.iterdir())
    from src.paths import DataFolderErased

    def erased(path):
        raise DataFolderErased()

    monkeypatch.setattr("src.paths.refuse_if_erased", erased)
    ls.bump("sources_new")
    live_history.flush()
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(live_history, "_path", lambda: (_ for _ in ()).throw(OSError("the drive is away")))
    with pytest.raises(OSError):
        live_history.days()
    assert live_history._NEW  # not an erase: what was counted waits for the drive
    monkeypatch.setattr(live_history, "_path", lambda: tmp_path / "live_stats_days.json")
    monkeypatch.setattr(live_history, "refuse_if_erased", erased)
    with pytest.raises(OSError):
        live_history.days()
    assert live_history._DAYS is None and not live_history._NEW  # what the folder held is gone from memory too


@pytest.fixture(params=["the app's own folder", "a folder shared with a person's files"])
def counted_folder(request, clock, tmp_path, monkeypatch):
    """A data folder with the daily file in it as the app writes it, its lock file, and a copy a stopped write left."""
    folder = tmp_path / ("OOS data" if request.param.startswith("the app") else "projects")
    folder.mkdir()
    monkeypatch.setattr(live_history, "data_dir", lambda: folder)
    ls.bump("articles_stored", 5)
    live_history.flush()
    (folder / "live_stats_days.json.tmp.999999.1").write_text("{}", encoding="utf-8")
    assert len(_daily_files(folder)) == 3
    if folder.name == "projects":
        (folder / "thesis.docx").write_bytes(b"years of work")
    return folder


def _daily_files(folder):
    return sorted(p.name for p in folder.glob("live_stats_days*"))


def _only_the_person_s_file_is_left(folder):
    if folder.name == "projects":
        assert [p.name for p in folder.iterdir()] == ["thesis.docx"]
        assert (folder / "thesis.docx").read_bytes() == b"years of work"
    else:
        assert not folder.exists()


def test_the_emergency_wipe_erases_the_daily_file_and_nothing_writes_it_again(counted_folder):
    """It is not encrypted and shows when the app was used, so it must go with the rest (R1256)."""
    from src.safety.panic import panic_wipe

    report = panic_wipe(counted_folder, confirm=True)
    assert report["files_wiped"] == report["files_seen"] == 3  # each overwritten, then removed, and counted in the report
    _only_the_person_s_file_is_left(counted_folder)
    ls.bump("articles_stored", 5)
    live_history.flush()
    with pytest.raises(OSError):
        live_history.days()
    _only_the_person_s_file_is_left(counted_folder)


def test_the_secure_uninstall_erases_the_daily_file(counted_folder, tmp_path):
    """The uninstall's own program, with the list of names the uninstall hands it."""
    import subprocess
    import sys

    from src.safety.data_scope import folder_scope
    from src.safety.uninstall import _WATCHER_SRC, _app_only, _keys_spec
    from tests._watcher_script import watcher_file

    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    ended.wait()
    shared = counted_folder.name == "projects"
    scope = folder_scope(counted_folder)
    assert scope["broad"] is shared
    audit = tmp_path / "uninstall.log"
    plan = {"files": [], "venv": None, "app_folder": None, "wipe_data_dir": str(counted_folder), "audit_log": str(audit),
            "app_only": _app_only(scope), "keys_spec": _keys_spec()}
    subprocess.run([sys.executable, watcher_file(_WATCHER_SRC), str(ended.pid)], input=(json.dumps(plan) + "\n").encode("ascii"),
                   check=True, timeout=60)
    _only_the_person_s_file_is_left(counted_folder)
    assert "(3/3 files" in audit.read_text(encoding="utf-8")


def test_every_column_is_a_counter_and_no_backup_or_export_names_the_file():
    from pathlib import Path

    from src.backup import artifact
    from src.safety.data_scope import APP_FILES

    assert {c[0] for c in live_history.COLUMNS} <= {*ls._RATES, "import_articles"}
    assert "live_stats_days.json" in APP_FILES
    root = Path(artifact.__file__).resolve().parents[1]
    for folder in ("backup", "api/diagnostics"):
        for f in (root / folder).rglob("*.py"):
            assert "live_stats_days" not in f.read_text(encoding="utf-8"), f


def test_the_route_of_the_days(clock):
    from fastapi.testclient import TestClient

    from src.api.main import app

    ls.bump("articles_stored", 3)
    got = TestClient(app).get("/api/system/live-stats/days").json()
    assert got["keep_days"] == 90 and len(got["columns"]) == len(got["days"][0]["cells"])
    assert got["days"][0]["cells"][0] == [3, 3]


# --------------------------------------------------------------------------- #
# Where the rest is counted
# --------------------------------------------------------------------------- #
class Model:
    """A client that gives these answers, one after the other."""

    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)

    def generate(self, prompt, *, model, **_):
        return GenerationResult(model=model, text=self.texts.pop(0))


def test_a_long_article_read_in_parts_counts_once_for_a_sweep_and_for_a_summary(clock, monkeypatch):
    from src.ai_layer.coverage import split_for_sweep
    from src.api import llm

    split_for_sweep("One.\n\nTwo.", 1000)
    assert ls._RATES["ai_in_parts"].read()["total"] == 0
    parts, _ = split_for_sweep("One sentence here.\n\nTwo sentences here.\n\nThree of them here.", 25)
    assert len(parts) == 3 and ls._RATES["ai_in_parts"].read()["total"] == 1
    monkeypatch.setattr(llm, "_user_text_budget", lambda *_: (25, "latin"))
    llm._run_over_long_text(Model("a", "b", "c"), op="translate", title="", content="One sentence here.\n\nTwo sentences here.\n\nThree of them here.",
                            model=MODEL, system="", keep_alive=None)
    assert ls._RATES["ai_in_parts"].read()["total"] == 2


def test_a_verdict_that_is_no_verdict_counts_as_the_wrong_format(clock):
    from src.ai_layer.qualification_assist import classify_article_for_qualification

    client = Model("article", "well, it depends")
    assert classify_article_for_qualification(client, "t", "text", model=MODEL, budget_chars=1000) == "article"
    assert ls._RATES["ai_bad_format"].read()["total"] == 0
    assert classify_article_for_qualification(client, "t", "text", model=MODEL, budget_chars=1000) is None
    assert ls._RATES["ai_bad_format"].read()["total"] == 1


def test_a_stored_article_counts_for_the_run_it_belongs_to(clock, monkeypatch):
    from contextlib import nullcontext

    from src.ai_layer import jobs

    monkeypatch.setattr(jobs, "session_scope", lambda: nullcontext(SimpleNamespace(commit=lambda: None)))
    monkeypatch.setattr(jobs.ai_store, "record_keywords", lambda *a, **k: 1)
    monkeypatch.setattr(jobs, "extract_terms", lambda client, title, *a, **k: ["x"] if title else (_ for _ in ()).throw(LLMError("no")))
    work = [jobs.ArticleWork(1, "a", "b", "en"), jobs.ArticleWork(2, "", "b", "en")]
    list(jobs.extract_for_articles(work, None, model=MODEL, skip_existing=False))
    list(jobs.extract_for_articles(work[:1], None, model=MODEL, skip_existing=False, prompt_version="custom:7"))
    assert [ls._RATES[k].read()["total"] for k in ("ai_keywords", "ai_prompts")] == [1, 1]


def test_every_counter_of_the_ai_is_counted_somewhere():
    """A row nothing counts would read 0 for ever: a figure that says the opposite of "not measured"."""
    import re
    from pathlib import Path

    src = Path(live_ai.__file__).resolve().parents[1]
    said = "".join(f.read_text(encoding="utf-8") for f in src.rglob("*.py"))
    assert set(re.findall(r'bump\("(ai_\w+)"', said)) == {r for r in live_ai.RATES if r.removeprefix("ai_") not in live_ai.KINDS}
    assert set(re.findall(r'article_done\("(\w+)"', said)) == {"summary", "translation"}
    assert 'article_done(counted_as)' in said and 'article_done(kind)' in said
    assert (len(re.findall(r"live_ai\.follow\(", said)), len(re.findall(r"run=_tok", said))) == (2, 2)
