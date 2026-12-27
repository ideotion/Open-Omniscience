"""Where a link of the anchor book leads is asked late in an erase, and never waited for beyond a moment."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.safety import crypto_erase
from tests.os_scope import scope_os

STAMP = "20261201T000000Z"


def _data(tmp_path: Path) -> tuple[Path, Path]:
    data, away = tmp_path / "data", tmp_path / "away"
    (data / "keys").mkdir(parents=True)
    away.mkdir()
    (data / "open_omniscience.db").write_bytes(b"\x07" * 8192)
    (data / "keys" / "custody_ed25519.pem").write_bytes(b"key")
    try:
        (data / "anchors.db").symlink_to(away / "book.db")
    except OSError:
        pytest.skip("this system does not let the test make a link")
    return data, away


def _gone(data: Path) -> bool:
    return not (data / "open_omniscience.db").exists() and not (data / "keys" / "custody_ed25519.pem").exists()


@pytest.mark.skipif(os.name == "nt", reason="the slow drive is made of POSIX calls")
@pytest.mark.parametrize("how", ["absolute", "relative", "chain"])
def test_a_place_that_does_not_answer_holds_nothing_up(tmp_path, how):
    data, away = _data(tmp_path)
    if how != "absolute":
        (data / "anchors.db").unlink()
        (data / "anchors.db").symlink_to("../away/book.db" if how == "relative" else "mid")
        if how == "chain":
            (data / "mid").symlink_to(away / "book.db")
    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(root), "OO_DATA_DIR": str(data), "OO_AUDIT_DIR": str(tmp_path / "logs"),
           "OO_AUDIT_EARLIER_DIR": str(tmp_path / "logs"), "HOME": str(tmp_path / "home")}
    env.pop("DATABASE_URL", None)
    run = subprocess.run([sys.executable, str(root / "tests" / "slow_drive_child.py"), str(data), str(away)], env=env, cwd=root,
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert run.returncode == 0, run.stderr[-3000:]
    got = json.loads(run.stdout.splitlines()[-1])
    report, calls = got["report"], got["calls"]
    assert got["took"] < 15 and _gone(data)
    assert calls and all(gone and not on_main for on_main, gone in calls), "only the thread asks, and only once the keys are gone"
    assert report["unlisted_folders"] == 1, "what was not looked at is said"
    assert report["not_overwritten"] >= 1 or report["anchor_book_left"], "never a clean result while the book stays"


def test_a_copy_beside_the_real_book_still_goes(tmp_path):
    data, away = _data(tmp_path)
    (away / "book.db").write_bytes(b"the book")
    (away / f"pre-encrypt-{STAMP}-book.db").write_bytes(b"SQLite format 3\0" + b"x" * 4096)
    (away / "other.txt").write_bytes(b"theirs")
    crypto_erase.quick_crypto_erase(data_dir=data, confirm=True)
    assert sorted(os.listdir(away)) == ["book.db", "other.txt"] and _gone(data)


@pytest.mark.skipif(os.name == "nt", reason="kept descriptors are POSIX only")
def test_a_kept_descriptor_of_the_book_is_not_asked_about_once_an_erase_started(tmp_path, monkeypatch):
    from src import paths
    from src.database import connect

    data, away = _data(tmp_path)
    book, inside = away / "book.db", data / "wiki.db"
    for f in (book, inside):
        f.write_bytes(b"SQLite format 3\0" + b"x" * 4096)
    names = [str(data / "anchors.db"), str(book), str(book) + "-wal"]
    assert not any(connect._leads_out_of_an_erase(n) for n in [*names, str(inside)]), "nothing is being erased"
    monkeypatch.setattr(paths, "_ERASED", (os.path.normcase(str(data)),))
    assert all(connect._leads_out_of_an_erase(n) for n in names)
    assert not connect._leads_out_of_an_erase(str(inside)) and not connect._leads_out_of_an_erase(str(inside) + "-wal")
    looked: list[str] = []
    real_lstat = os.lstat
    scope_os(monkeypatch, connect, lstat=lambda p, *a, **kw: looked.append(str(p)) or real_lstat(p, *a, **kw))
    assert connect._leads_out_of_an_erase(str(book)) and looked == [], "a name outside is judged by its text alone"
    monkeypatch.undo()
    monkeypatch.setattr(paths, "_ERASED", (os.path.normcase(str(data)),))
    kept = os.open(book, os.O_RDONLY)
    mine = os.open(inside, os.O_RDONLY)
    asked: list[int] = []
    real_fstat = os.fstat
    try:
        for held, there in (({(1, 1): [kept], (1, 2): [mine]}, True), ({(1, 2): [mine]}, False)):
            asked.clear()
            with monkeypatch.context() as m:
                m.setattr(connect, "_hdr_fds", dict(held))
                m.setattr(connect, "_hdr_names", {(1, 1): names[0], (1, 2): str(inside)})
                m.setattr(connect, "_hdr_uses", {})
                m.setattr(connect, "_foreign_fd_keys", lambda ours: asked.append(-1))  # None: cannot tell, all kept
                scope_os(m, connect, fstat=lambda fd: asked.append(fd) or real_fstat(fd))
                connect._sweep()
            assert (asked == []) is there, "with the book kept, no descriptor is asked about"
    finally:
        os.close(kept)
        os.close(mine)


def test_the_text_of_a_link_is_read_without_the_long_form_of_windows(tmp_path, monkeypatch):
    data, away = _data(tmp_path)
    assert crypto_erase._link_text(data / "anchors.db") == str(away / "book.db")
    assert crypto_erase._link_text(data / "keys" / "custody_ed25519.pem") is None
    for text, plain in ((r"\\?\C:\x\book.db", r"C:\x\book.db"), (r"\\?\Volume{1}\x\book.db", r"\\?\Volume{1}\x\book.db"),
                        (r"\\?\UNC\server\share\book.db", r"\\server\share\book.db")):
        scope_os(monkeypatch, crypto_erase, name="nt", readlink=lambda _p, text=text: text)
        assert crypto_erase._link_text(Path("anchors.db")).endswith(plain)
