"""
Ending the app's child processes at once, for the emergency wipe (row 1337).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A child holds what the wipe is there to remove: articles in memory, a file of the library open, the passphrase in a restore check's environment. So the wipe ends every one
the app started, beside the erase, which waits for none of them. Two things the app launched are not its children in this sense and are left alone: the reader's own web
browser, and an uninstall's watcher, which is itself the deletion.

Each kind is ended by the module that starts it, named here, and only when that module was ever loaded: nothing is imported to find out that nothing runs.

Ending what runs is half of it: an import of many files would start a reader for the next one. So from the moment a wipe is accepted no such child starts again
(:func:`start_no_more`), whether or not the erase then succeeds, until the app is opened again. A starter asks :func:`may_start` AFTER it has registered its child, so a wipe
that comes in between finds the child and one that came before is seen here.
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

_WORDS = "a child process could not be ended"

#: (module, how it ends its children) of every kind of child. Each may be called twice.
_ENDERS: tuple[tuple[str, Callable[[Any], object]], ...] = (
    ("src.analytics.reindex_parallel", lambda module: module.terminate_live_pools()),  # re-index and import-analysis workers
    ("src.ingest.pdf", lambda module: module.end_children()),  # the PDF readers, a person's own files included
    ("src.ingest.feed_reader", lambda module: module.stop_all()),  # the feed readers (row 1341)
    ("src.osm.block_read", lambda module: module.kill_live_readers()),  # the map readers (row 1365)
    ("src.monitoring.release_run", lambda module: module.end_children()),  # a backup check's restore into a fresh folder
    ("src.llm.vllm_lifecycle", lambda module: module.end_children()),  # the model servers this app started: they hold article text
    ("src.llm.ollama_lifecycle", lambda module: module.end_children()),
    ("src.analytics.reindex_parallel", lambda module: module.stop_forkserver()),  # the workers' parent: last, as it is asked to stop and waited for up to 5 s
)
_NO_MORE = threading.Event()
#: Why a child, or an import that needs one, was refused.
WIPED = "an emergency wipe was started: open the app again"


def start_no_more() -> None:
    """A wipe was accepted: no child that would hold the library's text or a key starts in this process any more."""
    _NO_MORE.set()


def may_start() -> bool:
    return not _NO_MORE.is_set()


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
        log_failure(_LOG, _WORDS, exc, level=logging.DEBUG)


def _kill_quietly(child: Any) -> None:
    try:
        child.kill()  # psutil checks that the number is still the process it listed
    except Exception as exc:  # noqa: BLE001 - as above
        log_failure(_LOG, _WORDS, exc, level=logging.DEBUG)


def end_every_child() -> None:
    """End every child process the app started. Never raises."""
    for module, end in _ENDERS:
        loaded = sys.modules.get(module)
        if loaded is None:
            continue
        try:
            end(loaded)
        except Exception as exc:  # noqa: BLE001 - the next kind is ended all the same
            log_failure(_LOG, _WORDS, exc, level=logging.DEBUG)
    try:
        import psutil

        for child in psutil.Process().children():
            try:
                if child.name().lower().startswith(_BY_NAME):
                    child.kill()
            except psutil.Error:
                continue  # it ended meanwhile, as those ended above do, or may not be looked at: the others are ended all the same
    except Exception as exc:  # noqa: BLE001 - a process that ended while it was looked at
        log_failure(_LOG, _WORDS, exc, level=logging.DEBUG)
