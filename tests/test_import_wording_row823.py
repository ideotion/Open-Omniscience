"""Row 823: three import sentences made true after row 819, in all 12 languages.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

1. The import dialog's hover listed "Wikipedia updates" as not paused. Since row 819 the Wikipedia lane's drain waits while an
   import holds the machine, so the hover lists their saving as paused (the node twin is ``tests/import_tail_phase_node_test.js``).
2. While the swap waits for another job (row 819's long wait) the dialog said only "swap". The swap loop now beats
   ``src/backup/swap_wait.py`` while it really waits on another job, the queue status serves ``swap_wait``, and the dialog says so.
3. The encrypted merge's memory refusal said "Close other programs" even when the app itself held the memory that was missing. When
   the app's resident memory is at least the shortfall it says so and asks for a restart; otherwise the old sentence stays.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.backup import merge as merge_mod
from src.backup import swap_wait
from src.backup.merge import MergeError, check_memory_for_encrypted_merge
from tests.node_program import node_file

_ROOT = Path(__file__).resolve().parents[1]
_LOCALES = _ROOT / "src" / "static" / "locales"
_LANGS = ("ar", "bn", "de", "en", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh")
_MB = 1024 * 1024

SWAP_WAIT = "Waiting for another job to finish writing before the import is put in place. You can stop the import at any time."
MEM_APP = (
    "Not enough free memory to merge into an encrypted corpus: needs about {needed}, only {free} available, and Open Omniscience "
    "itself holds {held} of this computer's memory. Restart the app and import again. Nothing was written to your corpus."
)
MEM_OLD = (
    "Not enough free memory to merge into an encrypted corpus: needs about {needed}, only {free} available. Close other programs "
    "and import again. Nothing was written to your corpus."
)
HOVER_START = "Paused: the collection loop, the Collect now button, the saving of Wikipedia updates, and the index and count builds and the AI language detection the app starts by itself (the builds start again after the import, the language detection with the next collection pass). Not paused: "  # row 1110


def _table(lang: str) -> dict:
    return json.loads((_LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def _hover_key() -> str:
    keys = [k for k in _table("en") if k.startswith("Paused: the collection loop")]
    assert len(keys) == 1, keys
    return keys[0]


# --------------------------------------------------------------------------- #
#  3. the memory refusal, both branches
# --------------------------------------------------------------------------- #
def _short_by_100mb() -> float:
    """Available memory 100 MB below the need (no incoming rows, no floor): the shortfall is exactly 100 MB."""
    return merge_mod._ENCRYPTED_TEMP_NEED_BYTES / _MB - 100.0


def _refusal(**kw) -> str:
    with pytest.raises(MergeError) as err:
        check_memory_for_encrypted_merge(available_mb=_short_by_100mb(), floor_mb=0.0, **kw)
    return str(err.value)


def test_when_the_app_holds_at_least_the_shortfall_the_refusal_says_so_and_asks_for_a_restart() -> None:
    msg = _refusal(app_rss_mb=100.0)  # exactly the shortfall: "most" is RSS >= what is missing
    assert "and Open Omniscience itself holds 100.0 MB of this computer's memory." in msg, msg
    assert "Restart the app and import again. Nothing was written to your corpus." in msg
    assert "Close other programs" not in msg
    assert re.fullmatch(
        re.escape(MEM_APP).replace(r"\{needed\}", r"\S+ \S+").replace(r"\{free\}", r"\S+ \S+").replace(r"\{held\}", r"\S+ \S+"), msg
    ), msg


def test_when_the_app_holds_less_than_the_shortfall_the_old_sentence_stays() -> None:
    msg = _refusal(app_rss_mb=99.0)
    assert "Close other programs and import again. Nothing was written to your corpus." in msg
    assert "Open Omniscience itself" not in msg


def test_an_unreadable_app_memory_keeps_the_old_sentence(monkeypatch) -> None:
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(hygiene, "_rss_mb", lambda: None)
    assert "Close other programs" in _refusal()
    assert "Close other programs" in _refusal(app_rss_mb=0.0)


def test_the_apps_own_memory_is_read_when_not_given(monkeypatch) -> None:
    import src.scheduler.hygiene as hygiene

    monkeypatch.setattr(hygiene, "_rss_mb", lambda: 2048.0)
    assert "itself holds 2.0 GB of this computer's memory" in _refusal()


def test_enough_memory_is_never_refused_whatever_the_app_holds() -> None:
    need_mb = merge_mod._ENCRYPTED_TEMP_NEED_BYTES / _MB
    assert check_memory_for_encrypted_merge(available_mb=need_mb, floor_mb=0.0, app_rss_mb=50_000.0) == "memory"


def _page_reads(sentence: str) -> tuple[str, dict]:
    """The real ``ooServerText`` against a stub translator that marks the key it was handed (see test_merge_encrypted_temp)."""
    from tests.test_clickthrough_b13_leftovers import (
        app_js,
        array_literal,
        function_source,
        object_literal,
    )

    js = app_js()
    size_re = re.search(r'const _OO_SIZE_RE = "[^"\n]*";', js)
    assert size_re
    prog = "\n".join([
        "const OOI18N = { t: (x) => 'T:' + x, tf: (x, v) => 'FRAME<' + x + '>' + JSON.stringify(v) };",
        "const window = { OOI18N };",
        function_source(js, "_sizeText"),
        "const _OO_SPACE_WHAT = " + object_literal(js, "_OO_SPACE_WHAT") + ";",
        size_re.group(0),
        "const _OO_SPACE_RES = " + array_literal(js, "_OO_SPACE_RES") + ";",
        function_source(js, "ooServerText"),
        "process.stdout.write(JSON.stringify(ooServerText(" + json.dumps(sentence) + ")));",
    ])
    proc = subprocess.run(["node", node_file(prog)], capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    frame, _, rest = out.partition(">")
    return frame.removeprefix("FRAME<"), json.loads(rest)


def test_the_page_reads_both_refusals_back_into_their_own_keys_with_every_placeholder_filled() -> None:
    key, sizes = _page_reads(_refusal(app_rss_mb=100.0))
    assert key == MEM_APP, key
    assert set(sizes) == {"needed", "free", "held"} and all("MB" in v or "GB" in v for v in sizes.values()), sizes
    assert "100" in sizes["held"], sizes
    key, sizes = _page_reads(_refusal(app_rss_mb=1.0))
    assert key == MEM_OLD, key
    assert set(sizes) == {"needed", "free"}, sizes


# --------------------------------------------------------------------------- #
#  the 12 locales
# --------------------------------------------------------------------------- #
def test_every_locale_has_the_three_sentences_translated_with_the_same_placeholders() -> None:
    hover = _hover_key()
    assert hover.startswith(HOVER_START)
    for lang in _LANGS:
        table = _table(lang)
        for key in (SWAP_WAIT, MEM_APP, hover):
            assert key in table, f"{lang}: missing {key[:50]}"
            value = table[key]
            assert set(re.findall(r"\{\w+\}", value)) == set(re.findall(r"\{\w+\}", key)), f"{lang}: placeholders differ in {key[:50]}"
            if lang != "en":
                assert value != key and len(value) > 20, f"{lang}: left in English: {key[:50]}"
        assert "Open Omniscience" in table[MEM_APP], f"{lang}: the app's name is kept as it is"
        old = [k for k in table if k.startswith("Paused: the collection loop and the Collect now button.")]
        assert not old, f"{lang}: the old, now untrue hover is still there"
        # Row 1110: the hover that said "other background jobs" were not paused is gone too (the app's builds pause now).
        older = [k for k in table if k.startswith("Paused: the collection loop, the Collect now button and the saving of Wikipedia")]
        assert not older, f"{lang}: the row 823 hover, now untrue, is still there"


def test_the_dialog_looks_the_sentences_up_by_their_exact_keys() -> None:
    from tests.test_clickthrough_b13_leftovers import app_js

    js = app_js()
    assert f't("{SWAP_WAIT}")' in js
    assert f'tf("{MEM_APP}"' in js
    assert f't("{_hover_key()}")' in js


# --------------------------------------------------------------------------- #
#  2. the swap wait: the heartbeat, the status, the call sites
# --------------------------------------------------------------------------- #
@pytest.fixture
def clocks(monkeypatch):
    now = {"mono": 1000.0, "wall": 5000.0}
    monkeypatch.setattr(swap_wait, "_mono", lambda: now["mono"])
    monkeypatch.setattr(swap_wait, "_wall", lambda: now["wall"])
    swap_wait.clear()
    yield now
    swap_wait.clear()


def test_a_wait_is_shown_only_while_beats_keep_coming(clocks) -> None:
    assert swap_wait.wait_state() is None, "nothing said before the swap waits"
    swap_wait.beat(4900.0)
    assert swap_wait.wait_state() == {"since": 4900.0}, "since is when the swap began, the time a refusal would name"
    clocks["mono"] += swap_wait.STALE_S - 0.1
    assert swap_wait.wait_state() is not None
    clocks["mono"] += 0.2
    assert swap_wait.wait_state() is None, "a wait that ended by any path (refused, stopped, raised) stops being said"


def test_without_a_start_time_the_first_beat_of_a_run_is_the_start(clocks) -> None:
    swap_wait.beat()
    clocks["mono"] += 1.0
    clocks["wall"] += 1.0
    swap_wait.beat()
    assert swap_wait.wait_state() == {"since": 5000.0}
    clocks["mono"] += swap_wait.STALE_S + 1
    clocks["wall"] += swap_wait.STALE_S + 1
    swap_wait.beat()
    assert swap_wait.wait_state() == {"since": clocks["wall"]}, "a new wait after a gap starts again"


def test_clear_ends_the_wait_at_once(clocks) -> None:
    swap_wait.beat(4990.0)
    swap_wait.clear()
    assert swap_wait.wait_state() is None


def test_the_queue_status_serves_the_swap_wait_only_while_a_run_is_running(tmp_path) -> None:
    from tests.test_restore_collector_exit import _running_queue

    swap_wait.clear()
    q = _running_queue(tmp_path)
    try:
        assert q.status()["swap_wait"] is None
        swap_wait.beat(time.time() - 12.0)
        got = q.status()["swap_wait"]
        assert got is not None and 11.0 <= got["elapsed_s"] <= 20.0, got
        q._state = "done"
        assert q.status()["swap_wait"] is None, "a finished run is not waiting"
    finally:
        swap_wait.clear()


def test_the_checkpoint_says_it_waits_only_once_another_job_was_seen_holding_the_gate(monkeypatch, tmp_path) -> None:
    """``on_busy`` is the beat. A clean first try never calls it (a slow fold of a free log is not "another job"); a try that met a
    busy gate does, for as long as the wait goes on."""
    import src.backup.sqlite_backup as sqlite_backup
    import src.scheduler.hygiene as hygiene
    from tests.test_swap_keeps_finished_import_row819 import (
        _gate_bounded_checkpoint,
        _hold_gate_for,
    )

    monkeypatch.setattr(sqlite_backup, "live_db_path", lambda: tmp_path / "live.db")
    checkpoint, tries = _gate_bounded_checkpoint(0.3)
    monkeypatch.setattr(hygiene, "checkpoint_wal", checkpoint)
    beats: list[float] = []
    assert merge_mod._checkpoint_before_swap(20.0, on_busy=lambda: beats.append(time.monotonic())) is True
    assert beats == [] and len(tries) == 1, "a free gate: nothing to say"

    holder, _taken, release = _hold_gate_for(2.0)
    try:
        assert merge_mod._checkpoint_before_swap(20.0, on_busy=lambda: beats.append(time.monotonic())) is True
    finally:
        release.set()
        holder.join(20.0)
    assert len(tries) >= 3, "anti-vacuity: a try met the busy gate"
    assert len(beats) >= 4, f"the wait beat while it lasted: {len(beats)}"
    assert max(b - a for a, b in zip(beats, beats[1:], strict=False)) < swap_wait.STALE_S, "no gap long enough to read as over"


def test_the_swap_loop_beats_from_the_barrier_and_the_checkpoint_and_clears_before_the_swap() -> None:
    import inspect

    src = inspect.getsource(merge_mod.run_restore)
    assert "stop_or_say=_stop_or_say_waiting" in src  # row 833: the barrier helper gets the beating stop callable
    assert "should_stop=should_stop, on_busy=_say_waiting)" in src
    loop_end = src.index("first_round = False  # a batch began in the gap")
    assert src.index("swap_wait.clear()", loop_end) < src.index("target = live_db_path()", loop_end)


# --------------------------------------------------------------------------- #
#  end to end, on synthetic stores: the sentence is served while the swap waits on a lease, and not after
# --------------------------------------------------------------------------- #
_SCRIPT = r'''
import json, sys, threading, time
sys.path.insert(0, %(repo)r)
from src.backup import swap_wait
from src.backup.artifact import read_artifact
from src.backup.merge import run_restore
from src.database.corpus_lease import corpus_lease
from src.database.session import init_db

mode, artifact, passphrase = sys.argv[1], sys.argv[2], sys.argv[3]
init_db()
seen, done, held = [], threading.Event(), threading.Event()

def batch():
    with corpus_lease("row823-batch"):
        held.set()
        time.sleep(2.0)

def sample():
    while not done.is_set():
        seen.append(swap_wait.wait_state())
        time.sleep(0.05)

def on_stage(name):
    if name == "swap":
        threading.Thread(target=sample, daemon=True).start()
        if mode == "lease-at-swap":
            threading.Thread(target=batch, daemon=True).start()
            held.wait(10)

staged = read_artifact(open(artifact, "rb").read(), passphrase=passphrase)
began = time.time()
report = run_restore(staged, commit=True, reindex_imported=False, exclusive=True, stage_progress_cb=on_stage,
                     should_stop=lambda: False)
done.set()
shown = [s for s in seen if s]
print(json.dumps({"committed": report.get("committed"), "shown": len(shown), "samples": len(seen),
                  "since_ok": all(began <= s["since"] <= time.time() for s in shown),
                  "after": swap_wait.wait_state()}), flush=True)
'''


def _run(tmp_path: Path, mode: str) -> dict:
    from tests.test_swap_keeps_finished_import_row819 import _env

    helper = str(_ROOT / "tests" / "torture_helper.py")
    src_dir, data = tmp_path / "src", tmp_path / "data"
    src_dir.mkdir()
    data.mkdir()
    art = tmp_path / "incoming.oobak.ooenc"
    build = subprocess.run(
        [sys.executable, helper, "build", "B", "--artifact", str(art), "--passphrase", "row823-pw"],
        capture_output=True, text=True, env=_env(src_dir), timeout=300,
    )
    assert build.returncode == 0, build.stderr[-2000:]
    seed = subprocess.run([sys.executable, helper, "build", "A"], capture_output=True, text=True, env=_env(data), timeout=300)
    assert seed.returncode == 0, seed.stderr[-2000:]
    script = tmp_path / "scenario.py"
    script.write_text(_SCRIPT % {"repo": str(_ROOT)}, encoding="utf-8")
    run = subprocess.run(
        [sys.executable, str(script), mode, str(art), "row823-pw"], capture_output=True, text=True, env=_env(data), timeout=300,
    )
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_swap_that_waits_on_a_leased_batch_is_said_while_it_waits_and_not_after(tmp_path) -> None:
    out = _run(tmp_path, "lease-at-swap")
    assert out["committed"] is True, out
    assert out["shown"] >= 5 and out["since_ok"], f"the wait was not served while the swap waited on the lease: {out}"
    assert out["after"] is None, f"the sentence outlived the wait: {out}"


@pytest.mark.skipif(sys.platform == "win32", reason="the subprocess store harness is POSIX-shaped")
def test_a_swap_with_nothing_to_wait_for_says_nothing(tmp_path) -> None:
    out = _run(tmp_path, "free")
    assert out["committed"] is True and out["samples"] >= 1, out
    assert out["shown"] == 0, f"a swap that waited on nothing said it was waiting: {out}"


def test_waiting_and_clearing_from_two_threads_never_raises() -> None:
    swap_wait.clear()
    errors: list[BaseException] = []

    def hammer():
        try:
            for _ in range(2000):
                swap_wait.beat()
                swap_wait.wait_state()
                swap_wait.clear()
        except BaseException as exc:  # noqa: BLE001 - collected for the assert
            errors.append(exc)

    ts = [threading.Thread(target=hammer) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert not errors
    swap_wait.clear()
