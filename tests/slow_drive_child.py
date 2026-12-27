"""Runs as a CHILD process of tests/test_erase_anchor_book_link_answer.py, never inside pytest: ``python slow_drive_child.py DATA AWAY``.

It erases the throwaway data folder DATA while every look at AWAY, or through a link that leads there, waits as on a network drive that does
not answer. The calls are replaced in ``os`` itself, so ``realpath``, ``Path.resolve`` and ``exists`` wait too. Prints what happened as JSON.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path


def _slow_drive(away: str, calls: list, gone) -> threading.Event:
    never = threading.Event()
    real = {n: getattr(os, n) for n in ("lstat", "stat", "open", "scandir", "listdir", "readlink")}

    def _leads_there(path, follows: bool) -> bool:
        if not isinstance(path, str | os.PathLike):
            return False
        text = os.path.normpath(os.fspath(path))
        for _hop in range(5):
            if text.startswith(away):
                return True
            if not follows:
                return False
            try:
                text = os.path.normpath(os.path.join(os.path.dirname(text), real["readlink"](text)))
            except OSError:
                return False
        return False

    def _wrap(name):
        def call(path=".", *a, **kw):
            follows = name in ("stat", "open", "scandir", "listdir") and kw.get("follow_symlinks", True) is True and kw.get("dir_fd") is None
            if name == "open" and a and a[0] & getattr(os, "O_NOFOLLOW", 0):
                follows = False
            if _leads_there(path, follows):
                calls.append((threading.current_thread() is threading.main_thread(), gone()))
                never.wait(20)
            return real[name](path, *a, **kw)
        return call

    for n in real:
        setattr(os, n, _wrap(n))
    return never


def main() -> None:
    from src.safety import crypto_erase

    data, away = Path(sys.argv[1]), sys.argv[2]
    calls: list = []
    held = [data / "open_omniscience.db", data / "keys" / "custody_ed25519.pem"]
    crypto_erase._BOOK_ANSWER_S = 0.2
    never = _slow_drive(away, calls, lambda: not any(p.exists() for p in held))
    started = time.monotonic()
    try:
        report = crypto_erase.quick_crypto_erase(data_dir=data, confirm=True)
        took = time.monotonic() - started
    finally:
        never.set()
    print(json.dumps({"took": took, "calls": calls, "report": {k: report.get(k) for k in ("unlisted_folders", "not_overwritten", "anchor_book_left")}}))


if __name__ == "__main__":
    main()
