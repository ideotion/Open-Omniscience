"""Row 598 (lane I's reproduction, ruled 2026-12-01): an erase may skip the plaintext overwrite only on positive evidence that
predates its own actions. ``_keyed_evidence_kept`` asks ``opened_with_key`` and then keeps the erase's OWN descriptor on the main
store; asking ``opened_with_key`` again afterwards is answered by that descriptor, so a stale keyed identity on a reused inode (an
older encrypted file's (device, inode), now a plaintext store's) read as "encrypted" and the body rewrite was skipped. Reached when
the erase does not dispose the app's pool: a folder that is not the app's live store, so no disposal forgets the keyed reads.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from src.database import connect as connect_module
from src.safety import crypto_erase

WITNESS = b"ROW598-WITNESS-" * 64
posix_only = pytest.mark.skipif(not crypto_erase.plaintext_body_rewrite_supported(), reason="the R817 path is POSIX only")


@pytest.fixture(autouse=True)
def _isolated_evidence():
    with connect_module._lock:
        saved, saved_plain = set(connect_module._opened_with_key), set(connect_module._opened_plain)
        connect_module._opened_with_key.clear()
        connect_module._opened_plain.clear()
    yield
    with connect_module._lock:
        connect_module._opened_with_key.clear()
        connect_module._opened_with_key.update(saved)
        connect_module._opened_plain.clear()
        connect_module._opened_plain.update(saved_plain)


def _plain_store(data: Path, *, random_head: bool) -> Path:
    main = data / crypto_erase._MAIN_DB
    con = sqlite3.connect(main)
    con.execute("create table t(x blob)")
    for _ in range(40):
        con.execute("insert into t values (?)", (WITNESS,))
    con.commit()
    con.close()
    if random_head:   # a plaintext store a failed earlier erase left with page 1 random: no header says what it is
        with open(main, "r+b") as fh:
            fh.write(os.urandom(4096))
    return main


@posix_only
@pytest.mark.parametrize("random_head", [False, True], ids=["sqlite-header", "random-head"])
def test_a_stale_keyed_identity_is_never_made_evidence_by_the_erase_s_own_descriptor(tmp_path, random_head):
    """MUTATION TARGET: the encrypted verdict at the pin asking ``opened_with_key`` after ``_keyed_evidence_kept`` kept its descriptor."""
    data = tmp_path / "OOS data"
    data.mkdir()
    main = _plain_store(data, random_head=random_head)
    st = os.stat(main)
    with connect_module._lock:   # an older encrypted file read under a key had this (device, inode); nothing of the app holds it now
        connect_module._opened_with_key.add((st.st_dev, st.st_ino))
    assert not connect_module.opened_with_key((st.st_dev, st.st_ino)), "no descriptor of the app: no evidence before the erase"
    kept = tmp_path / "kept"
    os.link(main, kept)
    report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    assert report["corpus_encryption"] != "encrypted" and report["encrypted_corpus"] is not True, report["corpus_encryption"]
    assert WITNESS[:30] not in kept.read_bytes(), "no evidence that predates the erase: the body is rewritten as if plaintext"


@posix_only
def test_evidence_that_predates_the_erase_still_keeps_the_encrypted_path(tmp_path):
    """The other side: the app's own descriptor on the store, held before the erase, is the evidence the verdict may rest on."""
    data = tmp_path / "OOS data"
    data.mkdir()
    # Row 617 (R905 as amended): the stand-in is noise throughout, as an encrypted store is; a plaintext body behind a random head
    # (what this test used before) is now itself evidence against the keyed path.
    main = data / crypto_erase._MAIN_DB
    main.write_bytes(os.urandom(16 * 4096))
    st = os.stat(main)
    with connect_module._lock:
        connect_module._opened_with_key.add((st.st_dev, st.st_ino))
    held = os.open(main, os.O_RDONLY)   # stands for the app's pool, open on the store before the erase starts
    try:
        assert connect_module.opened_with_key((st.st_dev, st.st_ino))
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
    finally:
        os.close(held)
    assert report["corpus_encryption"] == "encrypted"
