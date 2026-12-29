"""Row 1497, second part: an unencrypted copy an encryption left can be encrypted where it is, instead of being erased.

It is the only copy of what it holds, so every case that fails must leave it readable: whole and unencrypted, or whole and encrypted under
the held passphrase, never neither and never both without being listed.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

pytest.importorskip("sqlcipher3")

from src.backup import own_net  # noqa: E402
from src.database import connect, encrypt_tool  # noqa: E402
from src.safety import leftovers  # noqa: E402
from tests.os_scope import scope_os  # noqa: E402
from tests.test_leftovers_row1497 import KEY, STAMP, WORD, _db, _listed, home  # noqa: E402,F401

PRE = f"pre-encrypt-{STAMP}-open_omniscience.db"
#: Windows cannot flush a folder, so the replaced file is deleted there and not overwritten (said to the person).
WHOLE = leftovers.ENCRYPTED_WHOLE if sys.platform != "win32" else leftovers.ENCRYPTED_NOT_OVERWRITTEN


def _encrypt(f: dict, busy=lambda: []) -> dict:
    return leftovers.encrypt(f["place"], f["name"], f["id"], busy)


def _rows(p: Path, key: str | None) -> list:
    c = connect.connect(p, key=key, check_same_thread=False) if key else sqlite3.connect(p)
    try:
        return [tuple(r) for r in c.execute("select t from articles")]
    finally:
        c.close()


def _still_plain(folder: Path, p: Path) -> None:
    assert _rows(p, None) == [(WORD.decode(),)]
    assert [n for n in os.listdir(folder) if ".enc-" in n or ".replaced-" in n] == []


@pytest.mark.parametrize("name", [
    PRE, f"pre-encrypt-{STAMP}-custody_log.db", f"open_omniscience.pre-rebuild-{STAMP}.db"])
def test_a_copy_is_encrypted_under_its_name_and_leaves_no_readable_file(home, name):  # noqa: F811
    p = _db(home / name)
    before = set(os.listdir(home))
    f = _listed(home)[name]
    assert f["encrypt"] is True
    got = _encrypt(f)
    assert got["encrypted"] is True and got["message"] == WHOLE and got["note"] == leftovers.LIMIT
    assert _rows(p, KEY) == [(WORD.decode(),)]
    assert set(os.listdir(home)) - before <= {own_net.RECORD_NAME, own_net.RECORD_NAME + ".lock"}
    assert not any(WORD in q.read_bytes() for q in home.iterdir() if q.is_file())
    assert name not in _listed(home)


def test_a_copy_kept_as_the_only_complete_one_can_be_encrypted_and_stays_kept(home):  # noqa: F811
    _db(home / PRE)
    assert own_net.note_complete_copy(PRE)
    f = _listed(home)[PRE]
    assert f["erase"] is False and f["why"] == leftovers.COMPLETE_COPY and f["encrypt"] is True
    assert _encrypt(f)["encrypted"] is True and own_net.may_be_the_complete_copy(PRE)


def test_a_safety_copy_keeps_its_record_and_its_rules(home):  # noqa: F811
    name = f"pre-restore-{STAMP}.db"
    p = _db(home / name)
    assert _listed(home)[name]["encrypt"] is False, "a copy the record does not name is left alone"
    own_net.note_made(p)
    before = own_net.list_copies()["copies"][0]
    assert before["deletable"] is False
    assert _encrypt(_listed(home)[name])["encrypted"] is True
    after = own_net.list_copies()
    assert after["unrecorded"] == 0 and _rows(p, KEY) == [(WORD.decode(),)]
    assert {**after["copies"][0], "bytes": 0} == {**before, "bytes": 0, "plaintext": False}
    own_net.note_run_verified(own_net.current_seq())
    assert own_net.remove_copy(name)["removed"] is True


@pytest.mark.parametrize("step", ["_export", "_table_counts", "_table_counts_safe", "_flush", "replace"])
def test_a_failure_at_any_step_leaves_the_copy_as_it_was(home, monkeypatch, step):  # noqa: F811
    p = _db(home / PRE)
    f = _listed(home)[PRE]

    def fail(*a, **k):
        raise OSError(28, "no")

    with monkeypatch.context() as m:
        if step == "_flush":
            m.setattr(encrypt_tool, "drive_flush", fail)
        elif step == "replace":
            real = os.replace
            scope_os(m, encrypt_tool, replace=lambda a, b: fail() if ".enc-" in str(a) else real(a, b))
        else:
            m.setattr(encrypt_tool, step, fail)
        assert _encrypt(f)["message"] == leftovers.NOT_ENCRYPTED
    _still_plain(home, p)
    assert _encrypt(_listed(home)[PRE])["encrypted"] is True, "and it can be tried again"


def test_a_damaged_file_is_never_encrypted(home):  # noqa: F811
    """It can hold rows SQLite no longer reaches: an encrypted copy would lose them, and the row counts would agree."""
    for name in (f"open_omniscience.damaged-{STAMP}.db", PRE):
        p = home / name
        c = sqlite3.connect(p)
        c.execute("create table articles(id integer primary key, t text)")
        c.executemany("insert into articles(t) values (?)", [("x" * 900,)] * 300)
        c.commit()
        root = c.execute("select rootpage from sqlite_master where name='articles'").fetchone()[0]
        size = c.execute("pragma page_size").fetchone()[0]
        c.close()
        raw = bytearray(p.read_bytes())
        at = (root - 1) * size
        cells = int.from_bytes(raw[at + 3:at + 5], "big")
        raw[at + 3:at + 5] = (cells - 1).to_bytes(2, "big")  # one page of rows cut loose from the table's root
        p.write_bytes(raw)
        f = _listed(home)[name]
        assert f["encrypt"] is (name == PRE), "a file the app set aside as damaged is not offered"
        got = leftovers.encrypt(f["place"], f["name"], f["id"], lambda: [])
        assert got["encrypted"] is False and p.read_bytes() == raw, name


def test_a_table_name_in_a_planted_file_is_only_a_name(home):  # noqa: F811
    name = 't" WHERE (SELECT count(*) FROM nowhere) AND "a'
    p = home / PRE
    c = sqlite3.connect(p)
    c.execute('create table "{}"(t text)'.format(name.replace('"', '""')))
    c.execute("create table articles(t text)")
    c.commit()
    assert set(encrypt_tool._table_counts(c)) == {name, "articles"} == set(encrypt_tool._table_digests(c))
    c.close()
    assert leftovers.encrypt("data", PRE, _listed(home)[PRE]["id"], lambda: [])["encrypted"] is True


def test_a_drive_without_second_names_refuses_before_anything_goes(home, monkeypatch):  # noqa: F811
    p = _db(home / PRE)
    monkeypatch.setattr(encrypt_tool, "_link_retired", lambda *a: None)
    assert _encrypt(_listed(home)[PRE]) == {"encrypted": False, "name": PRE, "message": leftovers.NO_SECOND_NAME}
    _still_plain(home, p)


def test_an_unencrypted_version_that_stays_is_said(home, monkeypatch):  # noqa: F811
    p = _db(home / PRE)
    f = _listed(home)[PRE]
    with monkeypatch.context() as m:
        m.setattr(encrypt_tool, "_shred_retired", lambda *a: False)
        m.setattr(encrypt_tool, "_drop_name", lambda *a: None)  # what Windows does in its place
        got = _encrypt(f)
    assert got["encrypted"] is False and got["message"] == leftovers.UNENCRYPTED_LEFT and _rows(p, KEY)
    assert [n for n in _listed(home) if ".replaced-" in n], "and the list shows it"


def test_the_record_follows_a_failed_try_and_a_record_that_fails_does_not_change_the_answer(home, monkeypatch):  # noqa: F811
    name = f"pre-restore-{STAMP}.db"
    p = _db(home / name)
    own_net.note_made(p)
    with monkeypatch.context() as m:
        m.setattr(encrypt_tool, "_table_counts_safe", lambda *a: (_ for _ in ()).throw(OSError(5, "no")))
        assert _encrypt(_listed(home)[name])["message"] == leftovers.NOT_ENCRYPTED
    _still_plain(home, p)
    f = _listed(home)[name]
    assert own_net.list_copies()["unrecorded"] == 0 and f["encrypt"] is True
    with monkeypatch.context() as m:
        m.setattr(own_net, "_set_state", lambda *a: (_ for _ in ()).throw(OSError(28, "no")))
        assert _encrypt(f)["message"] == WHOLE
    assert _rows(p, KEY) and own_net.list_copies()["unrecorded"] == 1, "encrypted, kept, no longer named"


def test_a_safety_copy_waits_for_the_check_still_owed(home, monkeypatch):  # noqa: F811
    p = _db(home / f"pre-restore-{STAMP}.db")
    own_net.note_made(p)
    monkeypatch.setattr("src.backup.merge.unverified_activation", lambda: {"since": None, "safety_net": str(p)})
    f = _listed(home)[p.name]
    assert f["encrypt"] is False and _encrypt(f)["message"] == leftovers.NOT_ENCRYPTED
    _still_plain(home, p)


def test_a_copy_that_cannot_be_flushed_to_its_folder_is_not_overwritten_and_said(home, monkeypatch):  # noqa: F811
    p = _db(home / PRE)
    monkeypatch.setattr("src.custody.keyfile.flush_key_folder", lambda *a: False)
    monkeypatch.setattr(encrypt_tool, "_shred_retired", lambda *a: pytest.fail("overwritten though a power cut could bring it back"))
    assert _encrypt(_listed(home)[PRE])["message"] == leftovers.ENCRYPTED_NOT_OVERWRITTEN
    assert _rows(p, KEY) and not list(home.glob("*.replaced-*"))


def test_what_a_stop_leaves_is_listed_and_can_be_erased(home):  # noqa: F811
    _db(home / PRE, KEY)
    for name in (f"{PRE}.replaced-{STAMP}", f"pre-restore-{STAMP}.db.replaced-{STAMP}"):
        _db(home / name)
        f = _listed(home)[name]
        assert (f["kind"], f["state"], f["store"], f["erase"], f["encrypt"]) == (leftovers.REPLACED, "plaintext", "corpus", True, False)
        assert leftovers.erase(f["place"], f["name"], f["id"], lambda: [])["removed"] is True
    half = home / f"{PRE}.enc-{STAMP}"
    half.write_bytes(os.urandom(5000))
    assert _listed(home)[half.name]["kind"] == leftovers.COPY_WORK


def test_the_panic_erase_knows_what_a_stop_leaves(tmp_path):
    from src.safety.crypto_erase import _copy_patterns

    pats = _copy_patterns(tmp_path, tmp_path, [tmp_path / "open_omniscience.db"])
    for base in (PRE, f"pre-restore-{STAMP}.db", f"open_omniscience.damaged-{STAMP}.db"):
        for tail in ("", f".enc-{STAMP}", f".enc-{STAMP}.held", f".replaced-{STAMP}"):
            assert any(r.fullmatch(base + tail) for r in pats), base + tail
        assert not any(r.fullmatch(base + ".replaced-mine") for r in pats)


def test_an_erase_in_a_shared_folder_takes_the_replaced_file_and_not_a_note_named_like_it():
    from src.safety.data_scope import is_app_owned

    assert is_app_owned(f"wiki.db.replaced-{STAMP}", shared=True)
    assert not is_app_owned("wiki.db.replaced-notes.md", shared=True)


def test_it_is_refused_and_nothing_changes(home, monkeypatch):  # noqa: F811
    p = _db(home / PRE)
    f = _listed(home)[PRE]
    assert _encrypt(f, lambda: ["an import"])["message"] == leftovers.BUSY_TO_ENCRYPT
    assert _encrypt({**f, "id": "0" * 32})["message"] == leftovers.NOT_THE_FILE
    assert _encrypt({**f, "name": "open_omniscience.db"})["message"] == leftovers.NOT_THE_FILE
    with monkeypatch.context() as m:
        m.setattr(encrypt_tool, "_disk_free", lambda w: 1000)
        assert _encrypt(f)["message"] == leftovers.NO_ROOM
    with monkeypatch.context() as m:
        m.setattr(connect, "get_passphrase", lambda: None)
        assert _encrypt(f)["message"] == leftovers.NOT_ENCRYPTED
    other = home / "second-name"
    try:
        os.link(p, other)
    except OSError:
        pytest.skip("no hard links here")
    assert _listed(home)[PRE]["encrypt"] is False
    assert _encrypt(_listed(home)[PRE])["message"] == leftovers.NOT_ENCRYPTED
    other.unlink()
    _still_plain(home, p)


def test_a_copy_with_a_log_beside_it_or_already_being_overwritten_is_not_offered(home):  # noqa: F811
    p = _db(home / PRE)
    side = home / (PRE + "-wal")
    side.write_bytes(b"x")
    assert _listed(home)[PRE]["encrypt"] is False
    side.unlink()
    assert own_net.note_overwritten(PRE, p.stat(), "pending", True)
    assert _listed(home)[PRE]["encrypt"] is False


def test_the_route_asks_for_the_confirmation(home):  # noqa: F811
    from fastapi import HTTPException

    from src.api.backup_v2 import UnencryptedEraseBody, unencrypted_file_encrypt

    p = _db(home / PRE)
    f = _listed(home)[PRE]
    with pytest.raises(HTTPException) as no:
        unencrypted_file_encrypt(UnencryptedEraseBody(place=f["place"], name=f["name"], id=f["id"]))
    assert no.value.status_code == 400
    _still_plain(home, p)


def test_a_signing_key_that_is_encrypted_is_not_listed(home):  # noqa: F811
    from src.custody import signing

    at = home / "keys" / "custody_ed25519.pem"
    at.parent.mkdir(exist_ok=True)
    at.write_bytes(signing._wrap(b"k" * 32, KEY.encode()))
    assert at.name not in _listed(home)
    at.write_bytes(b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n")
    assert _listed(home)[at.name]["state"] == "plaintext"


@pytest.mark.skipif(sys.platform == "win32", reason="the locks are POSIX's")
def test_a_copy_refused_while_another_program_reads_it_is_encrypted_at_the_next_try(home, monkeypatch):  # noqa: F811
    """Row 1678: what the refusal keeps open on the copy is no connection of this app, so the next try is not refused for it."""
    from src.database import shut_out
    from tests.test_swap_shuts_others_out_row1678 import _Other

    monkeypatch.setattr(shut_out, "WAIT_S", 0.3)
    p = _db(home / PRE)
    f = _listed(home)[PRE]
    st = os.stat(p)
    there = _Other(p, None)
    real = encrypt_tool._retired_name

    def read_meanwhile(*a, **k):  # right before the swap
        there("open")
        there("sql BEGIN")
        there("sql SELECT count(*) FROM articles")
        return real(*a, **k)

    monkeypatch.setattr(encrypt_tool, "_retired_name", read_meanwhile)
    try:
        with pytest.raises(encrypt_tool.EncryptToolError) as refused:
            encrypt_tool.encrypt_copy(p, KEY, (st.st_dev, st.st_ino))
        assert str(refused.value) == shut_out.OPEN_ELSEWHERE, "never 'at the next unlock': nothing tries a copy again there"
    finally:
        there.end()
    _still_plain(home, p)
    monkeypatch.setattr(encrypt_tool, "_retired_name", real)
    assert _encrypt(f)["encrypted"] is True
