"""
Model-download QUEUE: pulls run ONE AT A TIME, the rest wait (brief §2.C1).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Pulling several models at once overlapped + started them all at once (field test
2026-06-20). This makes model pulls a QUEUED, task-manager-visible job: one active
pull, the rest queue, each cancellable. Ollama's ``/api/pull`` is NOT resumable, so
the action is CANCEL (abort) — never a fake "pause/resume" of a download we can't
resume (invariant #20: real bytes only, no fabricated progress).

TRANSPORT (maintainer Q9): a pull egresses through the Ollama PROCESS over CLEARNET,
not the app's Tor proxy — airplane (the kill switch) still refuses it (OllamaClient
checks it), and the UI discloses the clearnet egress at consent.
"""

from __future__ import annotations

import re
import threading
import time

from src.monitoring.secret_scrub import record_text

_VALID_MODEL = re.compile(r"^[a-zA-Z0-9._:/-]{1,128}$")


class ModelPullManager:
    """One active pull at a time; the rest queue. A single pump thread drains the
    queue. Cancel removes a queued model or aborts the active pull. State is in-memory
    (a process-wide singleton), surfaced read-only in /api/jobs."""

    def __init__(self, client_factory=None) -> None:
        self._lock = threading.RLock()
        self._queue: list[str] = []
        self._active: str | None = None
        self._progress: dict = {}
        self._history: list[dict] = []  # recent finished pulls (done/error/cancelled)
        self._cancel: set[str] = set()
        self._notes: dict[str, str] = {}  # R765: why a pull was stopped, shown in its history entry
        self._thread: threading.Thread | None = None
        self._client_factory = client_factory  # test seam

    def _client(self):
        if self._client_factory is not None:
            return self._client_factory()
        from src.llm.ollama import OllamaClient

        return OllamaClient()

    def enqueue(self, model: str) -> dict:
        """Add a model to the pull queue (idempotent — a model already active/queued is
        not added twice). Starts the pump if idle. Raises ValueError on a bad name."""
        model = (model or "").strip()
        # `/` is legit (registry/ns/model), but `..` (traversal) is never a real tag.
        if not _VALID_MODEL.match(model) or ".." in model:
            raise ValueError("invalid model name")
        from src.llm.remote_models import REFUSAL, is_cloud_name

        if is_cloud_name(model):  # R688: refused when it is submitted, not later when the queue reaches it (pull() refuses it too)
            raise ValueError(REFUSAL)
        with self._lock:
            if model == self._active or model in self._queue:
                return self.status()
            self._cancel.discard(model)
            self._queue.append(model)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._pump, daemon=True, name="model-pull")
                try:
                    self._thread.start()
                except Exception as exc:
                    # R393. This pump never runs, so the model would sit in the queue until another model's enqueue started a pump,
                    # and enqueueing the same model again would return at "already queued" without starting one. It leaves the queue
                    # and the history says why. Only an Exception is taken: an interrupt that lands while start() waits for the new
                    # thread leaves the OS thread created and about to run the pump, and taking the model out then would let it
                    # be pulled without a trace. The text is the class and nothing it said.
                    self._queue.remove(model)
                    self._history.append(
                        {
                            "model": model,
                            "status": "error",
                            "at": time.time(),
                            "error": f"{type(exc).__name__}: could not start the worker thread",
                        }
                    )
                    self._history = self._history[-20:]
                    raise
            return self.status()

    def cancel(self, model: str) -> dict:
        """Cancel a queued model (removed) or the active pull (aborted — Ollama's pull
        is not resumable, so cancel is the only stop)."""
        with self._lock:
            if model in self._queue:
                self._queue.remove(model)
                self._history.append({"model": model, "status": "cancelled"})
            elif model == self._active:
                self._cancel.add(model)  # the pump notices + aborts the stream
            return self.status()

    def stop_all(self, note: str) -> bool:
        """R765: stop the active pull and drop every queued one, each recorded with ``note``. True when anything was stopped.

        The active pull also stops on its own (``OllamaClient.pull`` reads the stop), so this only names why."""
        with self._lock:
            any_stopped = bool(self._queue) or self._active is not None
            for model in self._queue:
                self._history.append({"model": model, "status": "cancelled", "at": time.time(), "note": note})
            self._queue.clear()
            if self._active is not None:
                self._cancel.add(self._active)
                self._notes[self._active] = note
            self._history = self._history[-20:]
            return any_stopped

    def _pump(self) -> None:
        while True:
            with self._lock:
                nxt = None
                while self._queue:
                    cand = self._queue.pop(0)
                    if cand in self._cancel:
                        self._cancel.discard(cand)
                        continue
                    nxt = cand
                    break
                if nxt is None:
                    self._active = None
                    self._progress = {}
                    return
                self._active = nxt
                self._progress = {"model": nxt, "status": "starting", "percent": None}
                reading = _PullReading(nxt)
            # Where will this land? A pull writes into the store of whichever daemon
            # answers, so asking first is the only way the answer is known at all — and
            # when nothing is serving yet, asking is also what puts a daemon pointed at
            # the app folder there. Best-effort by construction: a model the operator
            # asked for downloads even when we could not place it where we prefer.
            dest: dict = {}
            try:
                from src.llm.model_store import prepare_ollama_pull

                dest = prepare_ollama_pull()
            except Exception:  # noqa: BLE001 - never let placement block a download
                dest = {}
            status, err = "done", None
            try:
                for prog in self._client().pull(nxt):
                    with self._lock:
                        if nxt in self._cancel:
                            status = "cancelled"
                            break
                        self._progress = reading.of(prog)
            except Exception as exc:  # noqa: BLE001 - surface, never crash the pump
                status, err = "error", record_text(exc)
                from src.llm.install_transport import (
                    AI_INSTALL_STOPPED_NOTE,
                    AI_INSTALL_UNREADABLE_NOTE,
                )

                with self._lock:
                    if nxt in self._cancel:  # R765: stopped on purpose, so it reads as cancelled with its reason, not as a failure
                        status, err = "cancelled", None
                    elif str(exc) in (AI_INSTALL_STOPPED_NOTE, AI_INSTALL_UNREADABLE_NOTE):
                        # R769: the pull's own watch stopped it (the settings could not be read): the same, with that reason
                        status, err = "cancelled", None
                        self._notes[nxt] = str(exc)
            # D6: what ARRIVED, against what was PINNED. Ollama's own /api/tags digest is
            # the only content commitment on this path -- a tag can be re-pointed, so a
            # pull "succeeding" says nothing about which bytes landed. Checked only on a
            # completed pull: a cancelled or failed one has no bytes to judge, and
            # reporting a mismatch there would name the wrong cause.
            integrity: dict | None = None
            if status == "done":
                try:
                    from src.llm.weights_pin import PinMismatch, check_pulled_digest

                    digest = next(
                        (
                            m.get("digest")
                            for m in self._client().list_installed_detailed()
                            if m.get("tag") == nxt
                        ),
                        None,
                    )
                    integrity = check_pulled_digest(nxt, digest)
                except PinMismatch as exc:
                    # Its own status, never folded into "error": a network failure is the
                    # operator's to retry, "the published image is not the bytes you
                    # pinned" is a supply-chain finding and must read as one.
                    status, err = "integrity-mismatch", record_text(exc)
                except Exception:  # noqa: BLE001 - an unreadable digest is a GAP, not a verdict
                    integrity = {
                        "pinned": None,
                        "verified": False,
                        "basis": "the installed digest could not be read after the pull",
                    }
            with self._lock:
                self._cancel.discard(nxt)
                self._active = None
                self._progress = {}
                entry = {"model": nxt, "status": status, "at": time.time()}
                if err:
                    entry["error"] = err
                note = self._notes.pop(nxt, None)
                if note and status == "cancelled":
                    entry["note"] = note
                # The store this model went into, recorded WITH the pull rather than
                # re-derived later: by the time anyone asks, the serving daemon may be a
                # different one, and "where did that model go" would have no answer.
                if dest.get("dest"):
                    entry["store"] = dest["dest"]
                if dest.get("reason"):
                    entry["store_note"] = dest["reason"]
                if integrity is not None:
                    entry["integrity"] = integrity
                self._history.append(entry)
                self._history = self._history[-20:]

    def status(self) -> dict:
        with self._lock:
            active = None
            if self._active is not None:
                active = {"model": self._active, **{k: v for k, v in self._progress.items() if k != "model"}}
            return {
                "active": active,
                "queue": list(self._queue),
                "history": list(self._history[-10:]),
            }


#: What each step of a pull is called on screen (keyed x12). Ollama's own words for them are English and name a hash.
READING_LIST = "Reading the list of the model's files"
DOWNLOADING_FILE = "Downloading file {n} of the model"
FETCHING_AGAIN = (
    "Downloading file {n} of the model. Ollama is fetching part of it again, usually after a dropped connection, so the figure went down."
)
#: A model of many small files (Ollama's "tensor" layers) is counted by Ollama as one whole, under the digest "sha256:model".
DOWNLOADING_WHOLE = "Downloading the model"
FETCHING_WHOLE_AGAIN = (
    "Downloading the model. Ollama is fetching part of it again, usually after a dropped connection, so the figure went down."
)
CHECKING = "Checking the downloaded files"
FINISHING = "Finishing the model's installation"

_STEPS = {
    "pulling manifest": READING_LIST,
    "verifying sha256 digest": CHECKING,
    "writing manifest": FINISHING,
    "removing any unused layers": FINISHING,
    "removing unused layers": FINISHING,
    "success": FINISHING,
}


class _PullReading:
    """One pull's progress objects, read in order (real bytes only).

    Two things in what Ollama sends make a bare percentage jump backwards, and both are said rather than smoothed over:

    * A model is several files and each counts from zero, so the figure is always "of file n". The steps after the files count no bytes at
      all, so they have no percentage (they used to read 0 %).
    * Within one file the count can FALL. Ollama fetches a file in parts, counts a part's bytes as they arrive, and when that part's
      connection fails takes back what the attempt had added (``server/download.go``, "rollback progress"). ``fetching_again`` is true from
      such a fall until the count is back where it had been. The figure shown stays the real one: holding it at its highest would claim bytes
      that are not there.
    """

    def __init__(self, model: str) -> None:
        self.model = model
        self._files: dict[str, int] = {}  # digest -> its place in the order Ollama fetched them
        self._peak: dict[str, float] = {}

    def of(self, prog: dict) -> dict:
        status = prog.get("status") or "pulling"
        total, completed = prog.get("total"), prog.get("completed")
        out = {
            "model": self.model, "status": status, "total": total, "completed": completed,
            "percent": None, "file": None, "fetching_again": False,
        }
        frame = _STEPS.get(status)
        frame_vars: dict = {}
        try:
            whole, have = float(total or 0), float(completed or 0)
        except (TypeError, ValueError):
            whole = have = 0.0
        if whole > 0:
            key = str(prog.get("digest") or status)
            peak = self._peak[key] = max(self._peak.get(key, 0.0), have)
            out |= {"percent": round(100.0 * have / whole, 1), "fetching_again": have < peak}
            if key == "sha256:model":
                frame = FETCHING_WHOLE_AGAIN if have < peak else DOWNLOADING_WHOLE
            else:
                frame = FETCHING_AGAIN if have < peak else DOWNLOADING_FILE
                out["file"] = frame_vars["n"] = self._files.setdefault(key, len(self._files) + 1)
        if frame:
            out |= {"detail_i18n": frame, "detail_vars": frame_vars, "status": frame.format(**frame_vars)}
        return out


_MANAGER: ModelPullManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_pull_manager() -> ModelPullManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = ModelPullManager()
        return _MANAGER
