"""Row 1532 (R1199): the panic wipe and a ``corpus`` folder that is a link (on Windows, a junction to another drive).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The app opens its library parts through such a link. The wipe removed the junction, left the parts on the other drive and said the
data folder was removed. Now a part the at-rest record names by its own identity is erased where it is, with the files the app keeps
beside it, everything else there is left untouched, the link is kept and named, and the result is never a clean one.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.database import at_rest_state
from src.database.connect import have_driver
from src.safety import crypto_erase
from tests.test_erase_copies_r823 import _encrypted, _Kept, _plaintext, _segment_entry
from tests.test_erase_hard_links_r839 import _run_watcher

pytestmark = pytest.mark.skipif(not have_driver(), reason="sqlcipher3 not installed")

_HEX = "0123456789abcdef"
SAID = "mounted inside the data folder from another place"


def _link(at: Path, to: Path) -> None:
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(to)], check=True, capture_output=True)
    else:
        at.symlink_to(to, target_is_directory=True)


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    b = tmp_path / "OOS data"
    b.mkdir()
    monkeypatch.setenv("OO_DATA_DIR", str(b))
    _encrypted(b / "open_omniscience.db")
    return b


def _behind(base: Path, tmp_path: Path, *, named: bool = True) -> Path:
    """The library's parts on "another drive": the folder is made in the data folder, its part named by the record as the app
    names it, then moved away whole (its files keep their identity) and linked."""
    corpus = base / "corpus"
    corpus.mkdir()
    _encrypted(corpus / "seg-1.db")
    if named:
        _segment_entry(base, corpus / "seg-1.db")
    away = tmp_path / "other drive"
    os.rename(corpus, away)
    _link(corpus, away)
    return away


def _erase(base: Path) -> dict:
    return crypto_erase.quick_crypto_erase(confirm=True, data_dir=base)


def _never_clean(report: dict, base: Path) -> None:
    assert report["mounts_left"] == [str(base / "corpus")]
    assert report["removed"] is False and SAID in report["limit"] and "permanently unrecoverable" not in report["limit"]


def test_a_part_the_record_names_is_erased_where_it_is(base, tmp_path):
    away = _behind(base, tmp_path)
    (away / "seg-1.db-wal").write_bytes(b"w" * 9000)
    (away / "seg-1.db-shm").write_bytes(b"s" * 9000)
    _plaintext(away / f"seg-1.db.old-{_HEX}")
    (away / "recovery").mkdir()
    _plaintext(away / "recovery" / "seg-1.check.db")
    (away / "thesis.txt").write_bytes(b"mine")
    (away / "recovery" / "mine.txt").write_bytes(b"mine")
    names = ["seg-1.db", "seg-1.db-wal", f"seg-1.db.old-{_HEX}", "recovery/seg-1.check.db"]
    kept = {n: _Kept(away / n) for n in names} if os.name == "posix" else {}
    report = _erase(base)
    assert sorted(p.relative_to(away).as_posix() for p in away.rglob("*")) == ["recovery", "recovery/mine.txt", "thesis.txt"]
    assert (away / "thesis.txt").read_bytes() == b"mine" and (away / "recovery" / "mine.txt").read_bytes() == b"mine"
    for n, k in kept.items():
        after = k.read()
        assert after[:4096] != k.before[:4096], n
        assert b"plaintext-row" not in after and (n == "seg-1.db" or after != k.before), n
    seg = report["corpus_segments"]
    assert (seg["destroyed"], seg["overwritten"], seg["left"]) == (3, 2, 0)
    assert crypto_erase._kind(base / "corpus") == "link"
    assert not (base / "open_omniscience.db").exists()
    _never_clean(report, base)


def test_a_recovery_folder_that_is_a_link_is_left_and_counted(base, tmp_path):
    away = _behind(base, tmp_path)
    (tmp_path / "third").mkdir()
    (tmp_path / "third" / "mine.txt").write_text("mine", encoding="utf-8")
    _link(away / "recovery", tmp_path / "third")
    without = crypto_erase._corpus_behind_link(base / "corpus", 0, [])["left"]
    assert without == 2, "the part no record was given for, and the recovery name"
    _never_clean(_erase(base), base)
    assert (tmp_path / "third" / "mine.txt").read_text(encoding="utf-8") == "mine" and (away / "recovery").exists()


def test_a_log_is_rewritten_whole_where_a_descriptor_cannot_say_the_free_space(base, tmp_path, monkeypatch):
    """Windows: without the folder's own answer the rewrite would stop after the first page."""
    asked: list = []
    real = crypto_erase._rewrite_fd
    monkeypatch.setattr(crypto_erase, "_rewrite_fd", lambda fd, **k: asked.append((k.get("where"), real(fd, **k))) or asked[-1][1])
    monkeypatch.setattr(crypto_erase, "_fd_free_bytes", lambda _fd: None)
    away = _behind(base, tmp_path)
    (away / "recovery").mkdir()
    (away / "seg-1.db-wal").write_bytes(b"w" * 90000)
    _erase(base)
    mine = [got for where, got in asked if where == str(away)]
    assert mine and all(stop is None and written == total for written, total, stop in mine)


def test_a_part_no_record_names_is_left_untouched_and_counted(base, tmp_path):
    away = _behind(base, tmp_path, named=False)
    (away / "seg-1.db-wal").write_bytes(b"w" * 9000)
    before = {p.name: p.read_bytes() for p in away.iterdir()}
    report = _erase(base)
    assert {p.name: p.read_bytes() for p in away.iterdir()} == before
    assert report["corpus_segments"]["left"] == 2 and report["corpus_segments"]["corpus"] == "not_overwritten"
    assert str(base / "corpus") in report["overwrite_failures"]
    _never_clean(report, base)


def test_another_file_at_a_named_part_s_name_is_left_untouched(base, tmp_path):
    """The record names a file by its identity, never by its name: a copy put there later is not written."""
    away = _behind(base, tmp_path)
    body = (away / "seg-1.db").read_bytes()
    os.replace(away / "seg-1.db", tmp_path / "moved.db")  # still there, so its file number is not given again
    (away / "seg-1.db").write_bytes(body)
    report = _erase(base)
    assert (away / "seg-1.db").read_bytes() == body and (tmp_path / "moved.db").read_bytes() == body
    assert report["corpus_segments"]["left"] == 1 and report["corpus_segments"]["destroyed"] == 0
    _never_clean(report, base)


def test_a_link_among_the_parts_is_never_followed(base, tmp_path):
    away = _behind(base, tmp_path)
    mine = tmp_path / "mine.bin"
    mine.write_bytes(b"m" * 9000)
    try:
        (away / "seg-1.db-wal").symlink_to(mine)
    except OSError:
        pytest.skip("this account may not make a symbolic link")
    report = _erase(base)
    assert mine.read_bytes() == b"m" * 9000 and (away / "seg-1.db-wal").is_symlink()
    assert report["corpus_segments"]["left"] == 1 and not (away / "seg-1.db").exists()
    _never_clean(report, base)


def test_a_drive_that_is_away_is_never_said_clean(base, tmp_path):
    away = _behind(base, tmp_path)
    os.rename(away, tmp_path / "unplugged")
    report = _erase(base)
    assert (tmp_path / "unplugged" / "seg-1.db").exists()
    assert report["corpus_segments"]["corpus"] == "not_overwritten"
    _never_clean(report, base)


def test_a_folder_that_is_not_the_app_s_own_keeps_the_same_rule(base, tmp_path):
    """App-only scope: a data folder with the person's own files in it."""
    base = base.rename(tmp_path / "Documents")
    away = _behind(base, tmp_path)
    (base / "my thesis.txt").write_bytes(b"mine")
    report = _erase(base)
    assert not (away / "seg-1.db").exists() and crypto_erase._kind(base / "corpus") == "link"
    assert (base / "my thesis.txt").read_bytes() == b"mine" and report["scope"] != "data-folder"
    _never_clean(report, base)


def test_a_name_a_handle_kept_goes_once_it_is_closed(base, tmp_path, monkeypatch):
    """Windows removes no open file: the part's name is tried again after the pool is closed, on the very file recorded only."""
    away = _behind(base, tmp_path)
    (away / "seg-1.db-wal").write_bytes(b"w" * 9000)
    monkeypatch.setattr(crypto_erase, "_open_names_stay", lambda: True)
    held = {away / "seg-1.db", away / "seg-1.db-wal"}
    real = crypto_erase._unlink_same
    monkeypatch.setattr(crypto_erase, "_unlink_same", lambda p, ident, dfd=None: p not in held and real(p, ident, dfd))
    seen: dict = {}
    retry = crypto_erase._retry_linked

    def closed(generation):
        seen["names"] = sorted(p.name for p in away.iterdir())
        os.rename(away / "seg-1.db-wal", tmp_path / "gone.wal")
        (away / "seg-1.db-wal").write_bytes(b"another file")
        held.clear()
        retry(generation)

    monkeypatch.setattr(crypto_erase, "_retry_linked", closed)
    _erase(base)
    assert seen["names"] == ["seg-1.db", "seg-1.db-wal"]
    assert [p.name for p in away.iterdir()] == ["seg-1.db-wal"]
    assert (away / "seg-1.db-wal").read_bytes() == b"another file"


@pytest.mark.skipif(sys.platform != "win32", reason="a junction is Windows's")
def test_the_app_names_a_part_it_opens_through_a_real_junction(base, tmp_path):
    """What the erase relies on: the record names the part by its own identity when the app reads it through the junction."""
    away = tmp_path / "other drive"
    away.mkdir()
    _link(base / "corpus", away)
    assert at_rest_state._segment_entry(base / "corpus" / "seg-1.db", must_exist=False) == "corpus:seg-1"
    _encrypted(base / "corpus" / "seg-1.db")
    assert at_rest_state._segment_entry(base / "corpus" / "seg-1.db", must_exist=True) == "corpus:seg-1"
    _segment_entry(base, base / "corpus" / "seg-1.db")
    report = _erase(base)
    assert list(away.iterdir()) == []
    assert report["corpus_segments"]["destroyed"] == 1
    _never_clean(report, base)


@pytest.mark.skipif(sys.platform != "win32", reason="a junction is Windows's")
def test_the_uninstall_s_watcher_never_calls_a_junction_clean(base, tmp_path):
    """The Secure uninstall does not go through it, and says the erase may be incomplete or that the folder was kept."""
    away = _behind(base, tmp_path)
    before = (away / "seg-1.db").read_bytes()
    said = _run_watcher(tmp_path, base)
    assert (away / "seg-1.db").read_bytes() == before
    assert "INCOMPLETE" in said or "KEPT" in said, said
