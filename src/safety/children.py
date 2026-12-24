"""
Ending the app's child processes at once, for the emergency wipe (row 1337).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A child holds what the wipe is there to remove: articles in memory, a file of the library open, the passphrase in a restore check's environment. So the wipe ends every one
the app started, beside the erase, which waits for none of them. Two things the app launched are not its children in this sense and are left alone: the reader's own web
browser, and an uninstall's watcher, which is itself the deletion.

Each kind is ended by the module that starts it, named here, and only when that module was ever loaded: nothing is imported to find out that nothing runs.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

_LOG = logging.getLogger(__name__)

#: (module, function) of every kind of child. Each may be called twice.
_ENDERS: tuple[tuple[str, str], ...] = (
    ("src.analytics.reindex_parallel", "terminate_live_pools"),  # re-index and import-analysis workers
    ("src.ingest.pdf", "end_children"),  # the PDF readers, a person's own files included
    ("src.monitoring.release_run", "end_children"),  # a backup check's restore into a fresh folder
    ("src.llm.vllm_lifecycle", "end_children"),  # the model servers this app started: they hold article text
    ("src.llm.ollama_lifecycle", "end_children"),
    ("src.analytics.reindex_parallel", "stop_forkserver"),  # the workers' parent: last, as it is asked to stop and waited for up to 5 s
)
#: Programs a library starts for us, known by name only: the OCR engine.
_BY_NAME = ("tesseract",)


def kill_tree(proc: Any) -> None:
    """SIGKILL ``proc`` (a ``Popen``) and what it started, without waiting. Never raises. A child already ended and reaped is left alone: its number may be another program's."""
    try:
        if proc is None or proc.poll() is not None:
            return
        import psutil

        try:
            below = psutil.Process(proc.pid).children(recursive=True)
        except psutil.Error:
            below = []
        proc.kill()
        for child in below:
            _kill_quietly(child)
    except Exception as exc:  # noqa: BLE001 - one child must not keep the others alive
        _said(exc)


def _kill_quietly(child: Any) -> None:
    try:
        child.kill()  # psutil checks that the number is still the process it listed
    except Exception as exc:  # noqa: BLE001 - as above
        _said(exc)


def _said(exc: BaseException) -> None:
    from src.monitoring.secret_scrub import log_failure

    log_failure(_LOG, "a child process could not be ended", exc, level=logging.DEBUG)


def end_every_child() -> None:
    """End every child process the app started. Never raises."""
    for module, name in _ENDERS:
        loaded = sys.modules.get(module)
        if loaded is None:
            continue
        try:
            getattr(loaded, name)()
        except Exception as exc:  # noqa: BLE001 - the next kind is ended all the same
            _said(exc)
    try:
        import psutil

        for child in psutil.Process().children():
            if child.name().lower().startswith(_BY_NAME):
                _kill_quietly(child)
    except Exception as exc:  # noqa: BLE001 - a process that ended while it was looked at
        _said(exc)
