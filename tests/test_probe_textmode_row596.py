"""TEMP probe (row 596, never merged): what a descriptor opened without O_BINARY does on Windows, measured."""
import os

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_probe(tmp_path):
    data = b"\n" * 1000 + b"\r\n" * 10 + b"\x1a" + b"x" * 100
    out = {}
    for binary in (False, True):
        flag = os.O_BINARY if binary else 0
        p = tmp_path / f"w{binary}.bin"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flag)
        n = os.write(fd, data)
        os.close(fd)
        out[f"os.write b={binary} returned"] = n
        out[f"os.write b={binary} on disk"] = len(p.read_bytes())
        q = tmp_path / f"f{binary}.bin"
        fd = os.open(q, os.O_WRONLY | os.O_CREAT | os.O_EXCL | flag)
        with os.fdopen(fd, "wb", buffering=0) as f:
            f.write(data)
        out[f"fdopen b={binary} on disk"] = len(q.read_bytes())
        fd = os.open(p, os.O_RDONLY | flag)
        got = b""
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            got += chunk
        os.close(fd)
        out[f"os.read b={binary} got"] = len(got)
        fd = os.open(p, os.O_RDWR | flag)
        os.lseek(fd, 0, 0)
        os.write(fd, b"\n" * 10)
        out[f"rdwr overwrite b={binary} size after"] = os.fstat(fd).st_size
        os.close(fd)
    import msvcrt  # noqa: F401
    out["len(data)"] = len(data)
    pytest.fail(repr(out))
