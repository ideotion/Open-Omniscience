"""Row 1294: hand node a JavaScript program as a file, never through ``node -e``.

Windows caps a whole command line at 32,767 characters, and a program built from page code outgrows it (the
merge-refusal harness passed 34,350 characters and failed with WinError 206). :func:`node_file` writes the program
to a temporary ``.cjs`` file (CommonJS whatever ``package.json`` sits above the temp folder) and returns its path, to put where ``"-e", program`` stood. Its first line drops the
file's own path from ``process.argv``, so the arguments after it keep the indexes they had under ``-e``. The files
live in one folder per test process, removed at exit.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

_DIR: str | None = None


def node_file(program: str) -> str:
    """The path of a new file holding ``program``, run by ``node <path> [args...]`` as ``node -e`` would run it."""
    global _DIR
    if _DIR is None:
        _DIR = tempfile.mkdtemp(prefix="oo-node-")
        atexit.register(shutil.rmtree, _DIR, True)
    fd, path = tempfile.mkstemp(suffix=".cjs", dir=_DIR)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write("process.argv.splice(1, 1);\n" + program)
    return path
