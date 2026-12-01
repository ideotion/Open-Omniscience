"""Collect a test folder as Windows would see its POSIX-only names: absent (row 599).

Run as a CHILD process, never inside pytest: ``python tests/collect_without_posix.py <tests folder> [pytest args...]``.

Windows has no ``os.mkfifo``, ``os.pread`` and their siblings, and no ``fcntl``, ``pwd``, ``grp``, ``resource`` or ``termios``.
A test module that names one of them where it runs at import (the module body, a decorator, a parametrize list) does not
collect there, and an import error in one module took a whole Windows shard down with it: shard 1 ran no test at all while
``tests/test_restore_key_member_reads_row384.py`` called ``os.mkfifo`` in a parametrize list (fixed by row 470).

So this child removes those ``os`` names from the whole process and refuses those modules to code that lives under the
given test folder, then runs ``pytest --collect-only``. The modules are refused only to test code: ``src`` imports
``fcntl`` behind ``os.name != "nt"``, which is right on Windows and must keep working here, where ``os.name`` is still
"posix". Only names a test cannot reasonably guard by ``os.name`` are removed: the check is for what Windows would
actually trip on, not for every name Windows lacks (``os.geteuid`` behind ``os.name != "posix" or ...`` is fine there).
"""

from __future__ import annotations

import builtins
import os
import sys
from pathlib import Path

#: ``os`` names Windows does not have, which a test reaches directly
ABSENT_OS_NAMES = ("mkfifo", "mknod", "pread", "pwrite", "preadv", "pwritev")
#: modules Windows does not have
ABSENT_MODULES = frozenset({"fcntl", "pwd", "grp", "resource", "termios"})


def main(argv: list[str]) -> int:
    folder = str(Path(argv[0]).resolve()) + os.sep
    real_import = builtins.__import__

    def windows_import(name, globals=None, locals=None, fromlist=(), level=0):
        # by the importing module's file, not by whether it is cached: src may already have imported fcntl
        if (
            level == 0
            and name.split(".")[0] in ABSENT_MODULES
            and globals
            and str(globals.get("__file__") or "").startswith(folder)
        ):
            raise ModuleNotFoundError(f"No module named {name!r} (absent on Windows)", name=name)
        return real_import(name, globals, locals, fromlist, level)

    builtins.__import__ = windows_import
    for name in ABSENT_OS_NAMES:
        if hasattr(os, name):
            delattr(os, name)  # the whole child's: nothing else runs in it

    import pytest

    return int(pytest.main(["--collect-only", "-q", "-p", "no:cacheprovider", *argv[1:], argv[0]]))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
