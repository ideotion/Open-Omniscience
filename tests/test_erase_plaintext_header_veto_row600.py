"""Row 600 (R892), lane I's red test, red on main 31fef68f9 (lane I, for row 598 / R892): keyed-read evidence (opened_with_key True, as the Windows probe can
answer when SOME process holds a same-identity plaintext file) plus a plaintext SQLite header must end in a full overwrite,
never "encrypted" with only page 1 destroyed. Measured: report corpus_encryption "encrypted", the body still holds the marker."""

from __future__ import annotations

import os
import sqlite3

import pytest

from src.database import connect
from src.safety import crypto_erase


@pytest.mark.skipif(os.name != "posix", reason="reads the unlinked body back through a kept descriptor")
def test_keyed_evidence_never_outvotes_a_plaintext_header(tmp_path, monkeypatch):
    data = tmp_path / "d"
    data.mkdir()
    main = data / crypto_erase._MAIN_DB
    c = sqlite3.connect(main)
    c.execute("create table t(x)")
    c.execute("insert into t values ('SECRET-PLAINTEXT-MARKER')")
    c.commit()
    c.close()
    keep = os.open(main, os.O_RDONLY)  # the same inode after the unlink
    monkeypatch.setattr(connect, "opened_with_key", lambda ident: True)
    real_resolve = crypto_erase._resolve
    monkeypatch.setattr(crypto_erase, "_resolve", lambda d: {**real_resolve(d), "main_db": main})
    try:
        report = crypto_erase.quick_crypto_erase(confirm=True, data_dir=data)
        body = os.pread(keep, 1 << 20, 0)
    finally:
        os.close(keep)
    assert b"SECRET-PLAINTEXT-MARKER" not in body, "the plaintext body was left: keyed evidence outvoted the SQLite header"
    assert report["corpus_encryption"] != "encrypted", report["corpus_encryption"]
