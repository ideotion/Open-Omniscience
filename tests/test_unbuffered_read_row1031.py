"""Row 1031 (R1025): on Windows the verify-after-write reads each volume with FILE_FLAG_NO_BUFFERING, past the file cache.

The read needs a sector-aligned buffer and lengths that are multiples of the sector size; a file whose size is not one still
reads to its end (the last read returns short). These run the real Windows calls on the Windows CI job; elsewhere the module
must answer None so the caller reads through the cache and never says "Verified" on its account.
"""

from __future__ import annotations

import hashlib
import sys

import pytest

from src.backup import unbuffered_read
from src.backup.bounded_hash import LongerThanListed

_WIN = pytest.mark.skipif(sys.platform != "win32", reason="the Windows unbuffered read")


def test_off_windows_the_module_answers_none_and_reads_nothing(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Windows has the read")
    p = tmp_path / "v"
    p.write_bytes(b"abc")
    with open(p, "rb") as f:
        assert unbuffered_read.unbuffered_sha256(p, f, 3) is None
        assert f.tell() == 0
    assert unbuffered_read.possible() is False


@_WIN
@pytest.mark.parametrize("size", [0, 1, 511, 4095, 4096, 5000, unbuffered_read.CHUNK, unbuffered_read.CHUNK + 7, 3 * unbuffered_read.CHUNK + 1])
def test_the_unbuffered_digest_is_the_file_digest_at_any_size(tmp_path, size):
    data = bytes((i * 7 + 3) % 251 for i in range(size))
    p = tmp_path / "v"
    p.write_bytes(data)
    with open(p, "rb") as f:
        assert unbuffered_read.unbuffered_sha256(p, f, size) == hashlib.sha256(data).hexdigest()


@_WIN
def test_a_file_longer_than_listed_is_refused_before_it_is_read(tmp_path):
    p = tmp_path / "v"
    p.write_bytes(b"x" * 9000)
    with open(p, "rb") as f, pytest.raises(LongerThanListed):
        unbuffered_read.unbuffered_sha256(p, f, 8999)


@_WIN
def test_a_path_that_names_another_file_than_the_one_held_is_never_hashed(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"one")
    b.write_bytes(b"two")
    with open(a, "rb") as f:
        assert unbuffered_read.unbuffered_sha256(b, f, 3) is None


@_WIN
def test_a_missing_file_answers_none(tmp_path):
    a = tmp_path / "a"
    a.write_bytes(b"one")
    with open(a, "rb") as f:
        assert unbuffered_read.unbuffered_sha256(tmp_path / "gone", f, 3) is None


@_WIN
def test_a_fresh_export_on_windows_is_verified_past_the_cache(tmp_path):
    import src.backup.volumes as vol
    from src.backup.export_folder import allocate_export_folder
    from tests.test_export_folder import _export

    dest = allocate_export_folder(tmp_path / "drive")
    _export(tmp_path, dest)
    res = vol.verify_volume_set(dest, past_cache=True)
    assert res["ok"] is True and res["past_cache"] is True
    assert vol.uncached_reread_possible() is True


@_WIN
def test_a_compressed_or_sparse_file_is_not_claimed_read_past_the_cache(tmp_path, monkeypatch):
    import os as _os

    p = tmp_path / "v"
    p.write_bytes(b"abc")
    real = _os.fstat

    class _St:
        def __init__(self, st):
            self._st = st
            self.st_file_attributes = st.st_file_attributes | 0x800  # FILE_ATTRIBUTE_COMPRESSED

        def __getattr__(self, n):
            return getattr(self._st, n)

    calls: list[int] = []

    def fstat(fd):
        calls.append(fd)
        st = real(fd)
        return _St(st) if len(calls) == 2 else st  # the second fstat is the unbuffered handle's

    from tests.os_scope import scope_os

    scope_os(monkeypatch, unbuffered_read, fstat=fstat)
    with open(p, "rb") as f:
        assert unbuffered_read.unbuffered_sha256(p, f, 3) is None
