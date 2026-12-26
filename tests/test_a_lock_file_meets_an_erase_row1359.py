"""Row 1359: a wipe that begins while a lock file is being made leaves neither that file nor its folder behind.

``file_lock`` looks whether an erase has begun, then makes ``<name>.lock``. A wipe that began between the two had already listed the folder, so an empty ``keys.lock`` and
the folder with it stayed after a wipe pressed during a restore.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from src import paths
from src.paths import DataFolderErased, erase_owned, latch_erased
from src.safety import file_lock as fl
from tests.os_scope import scope_os


@pytest.fixture(autouse=True)
def _reset():
    yield
    paths._reset_erased_for_tests()


def _erase_between(monkeypatch, folder: Path, *, content: bytes = b"") -> None:
    """The erase begins after the lock's first look and before its open returns, on another thread, as it does in the app."""
    real = os.open

    def opened(p, flags, *a, **k):
        if not str(p).endswith(".lock") or paths._ERASED:
            return real(p, flags, *a, **k)
        fd = real(p, flags, *a, **k)
        if content:
            Path(p).write_bytes(content)
        t = threading.Thread(target=latch_erased, args=(folder,))
        t.start()
        t.join()
        return fd

    scope_os(monkeypatch, fl, open=opened)


@pytest.mark.parametrize("removed", [False, True], ids=["the folder still there", "the folder gone, and made by the lock"])
def test_nothing_is_left_and_the_writer_is_refused(tmp_path, monkeypatch, removed):
    folder = tmp_path / "data"
    if not removed:
        folder.mkdir()
    _erase_between(monkeypatch, folder)
    with pytest.raises(DataFolderErased), fl.file_lock(folder / "keys"):
        raise AssertionError("the section must not run")
    assert not folder.exists() if removed else list(folder.iterdir()) == [], "a folder the lock did not make is not its to remove"
    monkeypatch.undo()
    paths._reset_erased_for_tests()
    with fl.file_lock(folder / "keys") as held:  # the refusal left no lock behind in this process
        assert held.locked


def test_what_is_not_the_empty_file_just_made_stays(tmp_path, monkeypatch):
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "mine.txt").write_text("mine", encoding="utf-8")
    _erase_between(monkeypatch, folder, content=b"not ours")
    with pytest.raises(DataFolderErased), fl.file_lock(folder / "keys"):
        pass
    assert sorted(p.name for p in folder.iterdir()) == ["keys.lock", "mine.txt"]


def test_an_erase_begun_while_waiting_for_the_lock_refuses_instead_of_running_without_it(tmp_path, capsys):
    folder = tmp_path / "data"
    folder.mkdir()
    ran: list[object] = []
    inside, go = threading.Event(), threading.Event()

    def holder() -> None:
        with fl.file_lock(folder / "keys"):
            inside.set()
            go.wait(20)

    def waiter() -> None:
        try:
            with fl.file_lock(folder / "keys") as held:
                ran.append(held)
        except DataFolderErased:
            ran.append("refused")

    first, second = threading.Thread(target=holder), threading.Thread(target=waiter)
    first.start()
    assert inside.wait(20)
    second.start()
    second.join(0.3)
    latch_erased(folder)
    (folder / "keys.lock").unlink()
    go.set()
    first.join(20)
    second.join(20)
    assert ran == ["refused"] and list(folder.iterdir()) == []
    assert "UNLOCKED" not in capsys.readouterr().err


def test_the_erases_own_section_still_runs(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    latch_erased(folder)
    with erase_owned(), fl.file_lock(folder / "keys") as held:
        assert held.locked
    assert (folder / "keys.lock").exists()
