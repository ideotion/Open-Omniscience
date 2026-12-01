"""The uninstall watcher's source as a script FILE for the tests that run it directly.

``python -c <source>`` puts the whole watcher (about 87,000 characters) in the command line, and Windows refuses a command line over
32,767 characters (WinError 206) before the child starts. The app itself always runs the watcher from a file; these tests now do the
same. One file per distinct source, in one temporary folder that is removed when the test process ends.
"""
from __future__ import annotations

import atexit
import hashlib
import shutil
import tempfile
from pathlib import Path

_DIR: Path | None = None


def watcher_file(src: str) -> str:
    """Write ``src`` to a script file (once per distinct source) and return its path, to stand where ``"-c", src`` stood."""
    global _DIR
    if _DIR is None:
        _DIR = Path(tempfile.mkdtemp(prefix="oo-test-watcher-"))
        atexit.register(shutil.rmtree, _DIR, True)
    path = _DIR / f"watcher_{hashlib.sha256(src.encode('utf-8')).hexdigest()[:16]}.py"
    if not path.exists():
        path.write_text(src, encoding="utf-8")
    return str(path)
