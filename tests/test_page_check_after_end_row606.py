"""Row 606: bytes after the end of an encrypted database are not pages of it, so the page check never judges them.

A restore before 0.6 could append a log's lines to any file of the data folder, the database included (row 603, row 604). The engine
reads such a store as whole: the database ends where its header says, and ``integrity_check`` is ok. Both page checks counted pages by
FILE size: ``PRAGMA cipher_integrity_check`` answered "HMAC verification failed" for every full page of the added bytes and "has an
invalid size" for the last part one, and the app's own tag check (``page_auth``, past 4 GiB) failed each full one. A check that is
owed then filed a whole store as damaged.

Both now judge pages 1 to ``PRAGMA page_count`` only, and say how many pages lie after the end (``pages_after_end``): never as
failing, and never as verified (R898 (4)). The first three tests failed before row 606.
"""

from __future__ import annotations

import random
import shutil
from pathlib import Path

import pytest

from src.database import connect as connect_mod
from src.database import page_auth, verify

PASSPHRASE = "row-606-test-only-passphrase"
PAGE = 4096
_TAIL_HEAD = b'{"merged_from": "0123456789abcdef", "lines": 900}\n'


@pytest.fixture(scope="module", autouse=True)
def _driver():
    pytest.importorskip("sqlcipher3")
    previous = connect_mod.get_passphrase()
    connect_mod.set_passphrase(PASSPHRASE)
    yield
    connect_mod.set_passphrase(previous)


@pytest.fixture(scope="module")
def base(tmp_path_factory, _driver) -> Path:
    path = tmp_path_factory.mktemp("r606") / "base.db"
    con = connect_mod.connect(str(path), create_encrypted=True, check_same_thread=False, cipher_page_size=PAGE)
    try:
        con.execute("CREATE TABLE t(x BLOB)")
        rng = random.Random(6)
        for _ in range(200):
            con.execute("INSERT INTO t VALUES (?)", (rng.randbytes(1500),))
        con.commit()
    finally:
        con.close()
    return path


def _appended(tmp_path: Path, base: Path, nbytes: int) -> Path:
    path = tmp_path / "store.db"
    shutil.copy(base, path)
    body = _TAIL_HEAD + b"".join(b'{"at": %d, "msg": "a log line"}\n' % i for i in range(nbytes // 30 + 1))
    with open(path, "ab") as fh:
        fh.write(body[:nbytes])
    return path


def _db_pages(path: Path) -> int:
    con = verify._open(path)
    try:
        return int(con.execute("PRAGMA page_count").fetchone()[0])
    finally:
        con.close()


def _words(entry: dict) -> str:
    return " ".join(entry.get("detail") or []).lower()


@pytest.mark.parametrize("nbytes", [5_000, 41_000])
def test_the_engines_page_pass_does_not_judge_pages_after_the_end_of_the_database(tmp_path, base, nbytes):
    path = _appended(tmp_path, base, nbytes)
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_OK, entry
    assert entry.get("pages_after_end", 0) == nbytes // PAGE  # the whole pages, as page_auth counts them; a part page is not one
    assert "pages" not in entry and "pages_total" not in entry
    assert "not part of it" in _words(entry)
    assert "verified" not in _words(entry) and "damaged" not in _words(entry)


def test_the_apps_own_tag_pass_does_not_judge_pages_after_the_end_of_the_database(tmp_path, base, monkeypatch):
    path = _appended(tmp_path, base, 41_000)
    monkeypatch.setattr(verify, "PAGE_PASS_LIMIT_BYTES", 1)  # every file takes the own-tag pass
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_OK, entry
    assert entry["method"] == verify._OWN_METHOD
    assert entry["pages_after_end"] == 41_000 // PAGE  # the part page is a trailing fragment, as it always was
    assert "not part of it" in _words(entry)
    assert entry["pages_checked"] == _db_pages(path)
    assert "verified" not in _words(entry) and "damaged" not in _words(entry)


def test_page_auth_judges_only_up_to_the_last_page_it_is_given(tmp_path, base):
    path = _appended(tmp_path, base, 41_000)
    last = _db_pages(path)
    found = page_auth.check_path(path, PAGE, last_page=last)
    assert found["state"] == page_auth.STATE_CHECKED and found["failing"] == 0
    assert found["examined"] == last and found["pages_after_end"] == 41_000 // PAGE


def test_a_damaged_page_inside_the_database_is_still_found_beside_the_added_bytes(tmp_path, base):
    path = _appended(tmp_path, base, 41_000)
    last = _db_pages(path)
    with open(path, "r+b") as fh:  # one byte of the last page of the database inverted
        fh.seek((last - 1) * PAGE + PAGE // 2)
        b = fh.read(1)
        fh.seek((last - 1) * PAGE + PAGE // 2)
        fh.write(bytes([b[0] ^ 0xFF]))
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_DAMAGED and entry["pages"] == [last] and entry["pages_total"] == 1
    assert entry["pages_after_end"] == 41_000 // PAGE


def test_a_store_with_nothing_after_its_end_says_nothing_about_it(tmp_path, base):
    path = tmp_path / "plain.db"
    shutil.copy(base, path)
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_OK and "pages_after_end" not in entry
    assert page_auth.check_path(path, PAGE, last_page=_db_pages(path))["pages_after_end"] == 0


def test_a_part_page_after_the_end_is_recorded_as_trailing_bytes(tmp_path, base):
    path = _appended(tmp_path, base, 100)
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_OK and entry["trailing_bytes"] == 100 and "pages_after_end" not in entry


def test_pages_left_out_are_counted_even_when_the_page_size_cannot_be_read(tmp_path, base, monkeypatch):
    path = _appended(tmp_path, base, 41_000)
    monkeypatch.setattr(verify, "_whole_pages_after", lambda *a: (0, 0))
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_OK and entry["pages_after_end"] == 41_000 // PAGE


def test_the_line_about_pages_after_the_end_survives_beside_damage(tmp_path, base):
    path = _appended(tmp_path, base, 41_000)
    last = _db_pages(path)
    with open(path, "r+b") as fh:
        fh.seek((last - 1) * PAGE + PAGE // 2)
        b = fh.read(1)
        fh.seek((last - 1) * PAGE + PAGE // 2)
        fh.write(bytes([b[0] ^ 0xFF]))
    entry = verify.confirm_encrypted_damage(path)
    assert entry["verdict"] == verify.VERDICT_DAMAGED and "not part of it" in _words(entry)
