"""Row 597: a key file's bytes on disk are the key's bytes, on Windows too, with and without O_BINARY.

``keyfile.write_new`` writes through ``os.fdopen(fd, "wb")``. CPython's binary file object puts the descriptor in binary mode,
so the bytes land exactly even when the descriptor was opened without ``O_BINARY`` (measured on Windows by lane D before this
row). The row adds ``O_BINARY`` anyway, as defence in depth against a future raw ``os.write`` on that descriptor, and these tests
prove both halves: the flag is passed, and on a real Windows machine a key holding 0A and 0D 0A reads back byte for byte whether
the flag is there or hidden (the hidden case is exactly the code that shipped before this row). No key file was ever damaged.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os

import pytest

from src.custody import keyfile as kf
from tests.os_scope import hide_os, scope_os

#: Every byte value, then the line endings a text-mode descriptor would have changed, then Ctrl-Z (text-mode end of file).
KEY = bytes(range(256)) * 2 + b"\n\r\n\x1a\n\r\r\n\n"


def test_a_key_file_is_opened_binary(tmp_path, monkeypatch):
    """The descriptor the key is written through carries O_BINARY (Windows' value, 0x8000, stood in here)."""
    seen: list[int] = []
    real_open = os.open

    def recording_open(path, flags, *args, **kwargs):
        seen.append(flags)
        return real_open(path, flags & ~0x8000, *args, **kwargs)

    scope_os(monkeypatch, kf, O_BINARY=0x8000, open=recording_open)
    kf.write_new(tmp_path / "k", b"a\nb")
    assert seen and all(f & 0x8000 for f in seen), "a key file is written through a descriptor without O_BINARY"
    assert (tmp_path / "k").read_bytes() == b"a\nb"


@pytest.mark.parametrize("o_binary", ["present", "hidden"])
def test_the_bytes_written_are_the_bytes_read(tmp_path, monkeypatch, o_binary):
    """On Windows the hidden case is the code before this row: it must read back exact too, or a key fault happened."""
    with pytest.MonkeyPatch.context() as mp:  # the write only: the read side asked for O_BINARY before this row
        if o_binary == "hidden":
            hide_os(mp, kf, "O_BINARY")
            assert getattr(kf.os, "O_BINARY", 0) == 0
        kf.write_new(tmp_path / "k", KEY)
    with open(tmp_path / "k", "rb") as fh:
        assert fh.read() == KEY
    assert kf.read_once(tmp_path / "k")[0] == KEY


@pytest.mark.skipif(os.name != "nt", reason="text mode is a Windows C runtime behaviour; POSIX descriptors have none")
def test_on_windows_a_raw_write_without_o_binary_is_what_the_flag_guards_against(tmp_path):
    """The control: the damage the flag prevents is real on this machine, so the exact reads above are not vacuous."""
    p = tmp_path / "raw"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, b"a\nb")
    finally:
        os.close(fd)
    assert p.read_bytes() == b"a\r\nb"
