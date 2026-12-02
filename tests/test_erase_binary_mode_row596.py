"""Row 596 (lane F's Windows sweep, after #2528's connect._copy_fd): on Windows ``os.open`` opens in TEXT mode unless the flags carry
``O_BINARY``. Measured on windows-latest, CPython 3.13 (run 46670868285): ``os.write`` of 1,121 bytes holding 1,010 LF bytes RETURNED
1,121 and put 2,131 on disk, every LF written as CR LF; ``os.read`` of that file returned 1,020 bytes, CR LF collapsed and stopped at a
Ctrl-Z byte. ``os.fdopen(fd, "wb")`` wrote the bytes exactly: the file object sets the descriptor binary, so only the raw ``os.write``
and ``os.read`` paths carry the hazard. An overwrite of random bytes through ``os.write`` on such a descriptor writes more than it
counts and runs past the region it means to cover, and a header read through ``os.read`` is not the header. No such path runs on
Windows today: the raw ``os.write``/``os.read`` sites are POSIX-only by an explicit guard, and the one opened site that does run
there (the watcher's free-space scrub) writes through ``os.fdopen``. The flag is defence in depth, and the guard keeps a future
Windows path from inheriting the hazard.

Every regular file the erase, the panic wipe and the uninstall watcher open by descriptor carries ``O_BINARY`` (0, so nothing, off
Windows). The guard reads the sources, so it holds on every platform; the Windows tests show the hazard and the fix on a real
descriptor.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

from src.safety import uninstall

ROOT = Path(__file__).resolve().parents[1]
_MODULES = ("src/safety/crypto_erase.py", "src/safety/panic.py", "src/safety/uninstall.py")
_DIR_MARKS = ("O_DIRECTORY", "DIR_FLAGS", "DIRF")   # a folder's descriptor: no bytes are read or written through it


def _opens(tree: ast.AST, text: str) -> list[tuple[int, str]]:
    """Each ``os.open(...)`` / ``open_at(...)`` call with the source of its flags, a flags NAME resolved to its assignment in the
    same function (or module)."""
    assigned: dict[tuple[int, str], str] = {}
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module))]
    for scope in scopes:
        for node in ast.walk(scope):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        assigned[(id(scope), tgt.id)] = (assigned.get((id(scope), tgt.id), "") + " "
                                                         + (ast.get_source_segment(text, node.value) or ""))
    out = []
    for scope in scopes:
        for node in ast.walk(scope):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id == "os" else \
                fn.id if isinstance(fn, ast.Name) else None
            if name not in ("open", "open_at") or (name == "open" and not isinstance(fn, ast.Attribute)):
                continue
            kw = [k.value for k in node.keywords if k.arg == "flags"]
            flags = node.args[1] if len(node.args) > 1 else kw[0] if kw else None
            if flags is None:
                out.append((node.lineno, ""))   # no flags the guard can read: never taken as binary
                continue
            src = ast.get_source_segment(text, flags) or ""
            if isinstance(flags, ast.Name):
                src = assigned.get((id(scope), flags.id)) or assigned.get((id(tree), flags.id)) or flags.id
            out.append((node.lineno, src))
    return out


def _file_opens_without_binary(text: str, where: str) -> list[str]:
    tree = ast.parse(text)
    return sorted({f"{where}:{line}" for line, src in _opens(tree, text)
            if not any(m in src for m in _DIR_MARKS) and "O_BINARY" not in src and src not in ("flags",)})


def test_every_file_the_erase_paths_open_by_descriptor_is_opened_binary():
    """MUTATION TARGET: drop ``O_BINARY`` from any of them (the watcher's free-space scrub, a held descriptor, a rewrite)."""
    missing: list[str] = []
    for rel in _MODULES:
        missing += _file_opens_without_binary((ROOT / rel).read_text(encoding="utf-8"), rel)
    missing += _file_opens_without_binary(uninstall._WATCHER_SRC.replace("__PID_PROBE__", "pass"), "uninstall._WATCHER_SRC")
    assert not missing, "opened in text mode on Windows: " + ", ".join(missing)


def test_the_guard_sees_the_opens_it_is_about():
    """The guard dies quietly if it stops finding calls: it must see the watcher's opens and the erase's."""
    w = _opens(ast.parse(uninstall._WATCHER_SRC.replace("__PID_PROBE__", "pass")), uninstall._WATCHER_SRC)
    c = (ROOT / "src/safety/crypto_erase.py").read_text(encoding="utf-8")
    assert len(w) >= 3 and len(_opens(ast.parse(c), c)) >= 15
    assert _file_opens_without_binary("import os\nfd = os.open('x', os.O_RDWR)\n", "probe") == ["probe:2"]
    assert _file_opens_without_binary("import os\nfd = os.open('x', os.O_RDWR | getattr(os, 'O_BINARY', 0))\n", "probe") == []
    assert _file_opens_without_binary("import os\nfd = os.open('x', flags=os.O_RDWR)\n", "probe") == ["probe:2"]
    for rel in _MODULES:   # an aliased os would hide its opens from the guard
        assert "import os as" not in (ROOT / rel).read_text(encoding="utf-8") and "from os import open" not in (ROOT / rel).read_text(encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="the C runtime's text mode exists only on Windows")
@pytest.mark.parametrize("binary", [False, True])
def test_on_windows_os_write_puts_on_disk_exactly_what_it_counts_only_when_binary(tmp_path, binary):
    """The held-file rewrite pattern (``os.open`` then ``os.write`` of random bytes): without O_BINARY the call reports
    every byte written while each LF lands as CR LF, so the file grows past the region; with it, the file holds exactly the bytes."""
    data = b"\n" * 1000 + os.urandom(3000)
    p = tmp_path / "held.bin"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | (os.O_BINARY if binary else 0))
    try:
        assert os.write(fd, data) == len(data)   # the count is the same either way: the hazard is silent
    finally:
        os.close(fd)
    got = p.read_bytes()
    if binary:
        assert got == data
    else:
        assert len(got) == len(data) + data.count(b"\n"), "text mode: every LF written as CR LF"


@pytest.mark.skipif(os.name != "nt", reason="the C runtime's text mode exists only on Windows")
@pytest.mark.parametrize("binary", [False, True])
def test_on_windows_os_read_returns_the_bytes_on_disk_only_when_binary(tmp_path, binary):
    """A header read (the watcher reads 16 bytes to bind the evidence): without O_BINARY CR LF collapses and a Ctrl-Z byte ends it."""
    data = b"SQLite\r\nfo\x1armat 3\x00" + os.urandom(64)
    p = tmp_path / "head.db"
    p.write_bytes(data)
    fd = os.open(p, os.O_RDONLY | (os.O_BINARY if binary else 0))
    try:
        got = os.read(fd, len(data))
    finally:
        os.close(fd)
    if binary:
        assert got == data
    else:
        assert got == b"SQLite\nfo", "text mode: CR LF collapsed, Ctrl-Z ends the read"


@pytest.mark.skipif(os.name != "nt", reason="the C runtime's text mode exists only on Windows")
def test_on_windows_a_file_object_is_binary_whatever_the_descriptor(tmp_path):
    """Measured, so the guard's reason stays honest: ``os.fdopen(fd, "wb")`` writes exactly even without O_BINARY. The free-space
    scrub writes this way, so its O_BINARY is consistency, not a fix; the ``os.write``/``os.read`` sites above are the fix."""
    data = b"\n" * 1000 + os.urandom(3000)
    p = tmp_path / "scrub.bin"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    with os.fdopen(fd, "wb", buffering=0) as f:
        f.write(data)
    assert p.read_bytes() == data
