"""Model-download queue: pulls run one at a time, cancellable (brief §2.C1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import threading

import pytest

from src.llm.pull_queue import ModelPullManager


class _FakeClient:
    """Yields Ollama-style progress; a "block" model waits on a release event so the
    test can deterministically observe the active pull + cancel it."""

    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()
        self._active = 0
        self.max_concurrent = 0
        self.pulled = []

    def pull(self, model):
        self._active += 1
        self.max_concurrent = max(self.max_concurrent, self._active)
        if model == "block":
            self.started.set()
        yield {"status": "pulling", "total": 100, "completed": 50}
        if model == "block":
            self.release.wait(2)
        yield {"status": "success", "total": 100, "completed": 100}
        self._active -= 1
        self.pulled.append(model)


@pytest.fixture(autouse=True)
def _no_daemon_placement(monkeypatch):
    """Where a pull lands is not what these tests measure. Left real, it asks the loopback port whether a daemon is
    running, and on Windows a refused loopback connect takes about two seconds: three pulls then outlast the join."""
    monkeypatch.setattr("src.llm.model_store.prepare_ollama_pull", lambda: {})


def _mgr(fake):
    return ModelPullManager(client_factory=lambda: fake)


def _join(mgr, t=3.0):
    if mgr._thread is not None:
        mgr._thread.join(t)


def test_pulls_run_one_at_a_time():
    fake = _FakeClient()
    mgr = _mgr(fake)
    for m in ("a:1", "b:1", "c:1"):
        mgr.enqueue(m)
    _join(mgr)
    assert fake.max_concurrent == 1
    assert fake.pulled == ["a:1", "b:1", "c:1"]  # sequential, in order
    done = {h["model"]: h["status"] for h in mgr.status()["history"]}
    assert done == {"a:1": "done", "b:1": "done", "c:1": "done"}


def test_cancel_queued_removes_it():
    fake = _FakeClient()
    mgr = _mgr(fake)
    mgr.enqueue("block")
    fake.started.wait(2)  # the pump is now busy pulling "block"
    mgr.enqueue("later")
    assert "later" in mgr.status()["queue"]
    mgr.cancel("later")  # removed from the queue while block is active
    assert "later" not in mgr.status()["queue"]
    fake.release.set()
    _join(mgr)
    hist = {h["model"]: h["status"] for h in mgr.status()["history"]}
    assert hist.get("later") == "cancelled" and hist.get("block") == "done"
    assert "later" not in fake.pulled


def test_cancel_active_aborts():
    fake = _FakeClient()
    mgr = _mgr(fake)
    mgr.enqueue("block")
    fake.started.wait(2)
    assert mgr.status()["active"]["model"] == "block"
    mgr.cancel("block")  # aborts the active pull (Ollama pull is not resumable)
    fake.release.set()
    _join(mgr)
    hist = {h["model"]: h["status"] for h in mgr.status()["history"]}
    assert hist.get("block") == "cancelled"


def test_bad_model_name_rejected():
    mgr = ModelPullManager()
    with pytest.raises(ValueError, match="invalid model name"):
        mgr.enqueue("../etc/passwd")


def test_idempotent_enqueue_and_status_shape():
    fake = _FakeClient()
    mgr = _mgr(fake)
    mgr.enqueue("block")
    fake.started.wait(2)
    mgr.enqueue("block")  # already active -> not queued twice
    assert mgr.status()["queue"] == []
    fake.release.set()
    _join(mgr)
    s = ModelPullManager().status()
    assert s == {"active": None, "queue": [], "history": []}


# --- what the percentage is of, and why it can go down (field report 2026-12-27: "from 30% to 24%") -------------------------------------

def _read(*progs):
    from src.llm.pull_queue import _PullReading

    reading = _PullReading("m:1")
    return [reading.of(p) for p in progs]


def _layer(digest, completed, total=1000):
    return {"status": f"pulling {digest}", "digest": f"sha256:{digest}", "total": total, "completed": completed}


def test_a_fall_is_shown_as_it_is_and_explained_until_the_count_is_back():
    from src.llm import pull_queue as pq

    up, down, still, back = _read(_layer("aa", 300), _layer("aa", 240), _layer("aa", 290), _layer("aa", 310))
    assert [r["percent"] for r in (up, down, still, back)] == [30.0, 24.0, 29.0, 31.0]
    assert [r["fetching_again"] for r in (up, down, still, back)] == [False, True, True, False]
    assert down["detail_i18n"] == pq.FETCHING_AGAIN and back["detail_i18n"] == pq.DOWNLOADING_FILE
    assert down["status"] == pq.FETCHING_AGAIN.format(n=1)


def test_the_percentage_says_which_file_it_is_of():
    one, two, one_again = _read(_layer("aa", 1000), _layer("bb", 50), _layer("aa", 1000))
    assert (one["file"], two["file"], one_again["file"]) == (1, 2, 1)
    assert two["percent"] == 5.0 and two["fetching_again"] is False, "a new file starts from zero: that is no fall"
    assert two["status"] == "Downloading file 2 of the model"


def test_a_model_counted_as_one_whole_is_not_called_a_file():
    from src.llm import pull_queue as pq

    # server/images.go: tensor layers are pulled under one digest, "sha256:model", with the whole model's bytes
    up, down = _read({**_layer("model", 300), "status": "pulling model"}, {**_layer("model", 240), "status": "pulling model"})
    assert up["status"] == pq.DOWNLOADING_WHOLE and up["file"] is None and up["detail_vars"] == {}
    assert down["status"] == pq.FETCHING_WHOLE_AGAIN and down["percent"] == 24.0


def test_a_step_that_counts_no_bytes_has_no_percentage():
    from src.llm import pull_queue as pq

    first, check, last, other = _read({"status": "pulling manifest"}, {"status": "verifying sha256 digest"}, {"status": "success"}, {"status": "new step"})
    assert [r["percent"] for r in (first, check, last, other)] == [None] * 4
    assert [r["status"] for r in (first, check, last, other)] == [pq.READING_LIST, pq.CHECKING, pq.FINISHING, "new step"]
    assert "detail_i18n" not in other, "a step this app does not know keeps Ollama's own words"


def test_numbers_that_cannot_be_read_give_no_percentage():
    (r,) = _read({"status": "pulling aa", "total": "many", "completed": 5})
    assert r["percent"] is None


def test_every_pull_line_is_a_key_in_every_locale():
    import json
    from pathlib import Path

    from src.llm import pull_queue as pq

    for path in (Path(__file__).resolve().parents[1] / "src" / "static" / "locales").glob("??.json"):
        loc = json.loads(path.read_text(encoding="utf-8"))
        for text in (pq.READING_LIST, pq.DOWNLOADING_FILE, pq.FETCHING_AGAIN, pq.CHECKING, pq.FINISHING, pq.DOWNLOADING_WHOLE, pq.FETCHING_WHOLE_AGAIN):
            assert loc.get(text), (path.name, text)


def test_the_followed_line_and_the_job_carry_the_same_reading(monkeypatch):
    from src.api import llm as api
    from src.api.jobs import _model_pull_jobs

    (_, down) = _read(_layer("aa", 300), _layer("aa", 240))
    queue = {"active": down, "queue": [], "history": []}
    monkeypatch.setattr("src.llm.pull_queue.get_pull_manager", lambda: type("M", (), {"status": lambda self: queue})())
    monkeypatch.setattr(api, "_download_backend", lambda _b=None: {"backend": "ollama"})
    got = api.model_install_status()
    assert got["state"] == "running" and got["percent"] == 24.0 and got["detail_vars"] == {"n": 1}
    assert got["detail_model"] == "m:1" and got["detail"].startswith("m:1: 24.0% · Downloading file 1")
    assert api._pull_queue_state("m:1", queue, None)["detail"].startswith("24.0% · ")
    (job,) = _model_pull_jobs()
    assert job["progress"]["percent"] == 24.0 and job["detail_i18n"] == down["detail_i18n"]
