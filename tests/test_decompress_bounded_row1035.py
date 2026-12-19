"""Row 1035 (audit D1-4): a stored compressed value inflates at most the size its header names, and a header naming more than
MAX_DECOMPRESSED_BYTES is refused before anything is inflated, for every codec the app can read. A crafted value in a restored
or merged backup (833 bytes of bz2 -> 2 GB in the audit) can no longer balloon the process.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import bz2
import gzip
import hashlib
import lzma
import tracemalloc
import zlib

import pytest

import src.utils.compression as C
from src.utils.compression import CompressionAlgorithm as Algo
from src.utils.compression import CompressionError

_BIG = 64 * 1024 * 1024  # what the crafted value really inflates to
_SMALL = 1024  # what its header claims


def _bomb_payload(algo: Algo) -> bytes:
    zeros = b"\0" * _BIG
    if algo is Algo.ZLIB:
        return zlib.compress(zeros, 9)
    if algo is Algo.BZ2:
        return bz2.compress(zeros, 9)
    if algo is Algo.LZMA:
        return lzma.compress(zeros, format=lzma.FORMAT_XZ)
    if algo is Algo.GZIP:
        return gzip.compress(zeros, 9)
    if algo is Algo.ZSTANDARD:
        zstd = pytest.importorskip("zstandard")
        return zstd.ZstdCompressor(level=3).compress(zeros)
    if algo is Algo.LZ4:
        lz4f = pytest.importorskip("lz4.frame")
        return lz4f.compress(zeros)
    if algo is Algo.BLOSC:
        blosc = pytest.importorskip("blosc")
        return blosc.compress(zeros, typesize=1)  # one blosc chunk (its limit is near 2 GB)
    if algo is Algo.SNAPPY:
        snappy = pytest.importorskip("snappy")
        return snappy.compress(zeros)
    raise AssertionError(algo)


def _value(comp: C.Compressor, algo: Algo, payload: bytes, claimed: int) -> bytes:
    header = comp._create_header(algo, 6, claimed, hashlib.sha256(b"").digest())
    return header + payload


_CODECS = [Algo.ZLIB, Algo.BZ2, Algo.LZMA, Algo.GZIP, Algo.ZSTANDARD, Algo.LZ4, Algo.BLOSC, Algo.SNAPPY]


@pytest.mark.parametrize("algo", _CODECS, ids=lambda a: a.value)
def test_a_value_that_inflates_past_its_header_is_refused_without_inflating_it(algo):
    comp = C.Compressor()
    payload = _bomb_payload(algo)
    if not comp.is_available(algo):
        pytest.skip(f"{algo.value} is not installed")
    value = _value(comp, algo, payload, _SMALL)
    tracemalloc.start()
    try:
        with pytest.raises(CompressionError):
            comp.decompress(value)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # the codec's own working memory stays (xz: its 8 MiB dictionary); the 64 MiB output is never made
    assert peak < 16 * 1024 * 1024, f"{algo.value}: peak {peak} bytes while refusing"


@pytest.mark.parametrize("algo", _CODECS, ids=lambda a: a.value)
def test_a_header_past_the_cap_is_refused_before_anything_is_inflated(algo, monkeypatch):
    comp = C.Compressor()
    if not comp.is_available(algo):
        pytest.skip(f"{algo.value} is not installed")
    called = []
    entry = dict(comp._ALGORITHMS[algo])
    entry["bounded"] = lambda data, config, n: called.append(n) or b""
    monkeypatch.setitem(comp._ALGORITHMS, algo, entry)
    value = _value(comp, algo, b"x" * 64, C.MAX_DECOMPRESSED_BYTES + 1)
    with pytest.raises(CompressionError, match="limit"):
        comp.decompress(value)
    assert called == []


@pytest.mark.parametrize("algo", [Algo.NONE, *_CODECS], ids=lambda a: a.value)
def test_every_codec_still_round_trips(algo):
    comp = C.Compressor()
    if not comp.is_available(algo):
        pytest.skip(f"{algo.value} is not installed")
    data = ("Climate change — βaseline ✓ " * 5000).encode()
    assert comp.decompress(comp.compress(data, algorithm=algo)) == data


def test_an_unknown_codec_entry_with_no_bounded_reader_is_refused(monkeypatch):
    comp = C.Compressor()
    entry = {"compress": comp._ALGORITHMS[Algo.ZLIB]["compress"], "decompress": lambda d, c: zlib.decompress(d), "available": True}
    blob = comp.compress(b"abc" * 100, algorithm=Algo.ZLIB)
    monkeypatch.setitem(comp._ALGORITHMS, Algo.ZLIB, entry)
    with pytest.raises(CompressionError, match="bounded"):
        comp.decompress(blob)


@pytest.mark.parametrize("algo", _CODECS, ids=lambda a: a.value)
def test_a_tiny_value_claiming_the_cap_does_not_allocate_the_cap(algo):
    """Read 2 on #2711: a codec that sizes its buffer from the request must be asked in chunks."""
    comp = C.Compressor()
    if not comp.is_available(algo):
        pytest.skip(f"{algo.value} is not installed")
    payload = comp.compress(b"x" * 100, algorithm=algo)[C.HEADER_SIZE:]
    value = _value(comp, algo, payload, C.MAX_DECOMPRESSED_BYTES)
    tracemalloc.start()
    try:
        with pytest.raises(CompressionError):
            comp.decompress(value)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024, f"{algo.value}: peak {peak} bytes for a value of {len(value)} bytes"


def test_a_gzip_value_of_many_members_is_refused_quickly():
    """Reads of #2711: thousands of empty gzip members made a member-by-member reader (and gzip.decompress) work for
    seconds; the app writes one member, so anything after it is refused at once."""
    import hashlib as _h
    import time

    comp = C.Compressor()
    payload = gzip.compress(b"a") + gzip.compress(b"") * 100_000
    value = comp._create_header(Algo.GZIP, 6, 1, _h.sha256(b"a").digest()) + payload
    t0 = time.monotonic()
    with pytest.raises(CompressionError):
        comp.decompress(value)
    assert time.monotonic() - t0 < 1.0


def test_a_value_past_the_cap_is_refused_when_written(monkeypatch):
    monkeypatch.setattr(C, "MAX_DECOMPRESSED_BYTES", 1000)
    with pytest.raises(CompressionError, match="limit"):
        C.Compressor().compress(b"x" * 1001, algorithm=Algo.ZLIB)
