"""Does a folder hold a Python environment or installation? Asked before the uninstall deletes an app folder whole (row 1302).

The app folder goes only when the one environment in it is the app's own: an environment somebody made there (``venv``, a conda
environment, ``.tox``, an unpacked Python) is theirs, and keeps the folder (coordinator ruling R1145).

STANDARD LIBRARY ONLY, for the system Pythons back to 3.9, and :func:`python_environment_in` refers to nothing outside its own
body but ``os``, ``re`` and ``stat``: the uninstall watcher runs after the app's environment is removed and cannot
import ``src``, so it carries this function's SOURCE (``inspect.getsource``, ``src/safety/uninstall.py``), as it does the
liveness probe's.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import re
import stat


def python_environment_in(top, skip, boundary):
    """The first folder in ``top`` (itself included) that is a Python environment or installation, or None.

    Told by what every kind leaves in it, whatever the folder is called: ``pyvenv.cfg`` (venv, virtualenv, uv, tox), a
    ``conda-meta`` folder (conda, mamba), a ``site-packages``, ``dist-packages`` or ``__pypackages__`` folder (an older
    virtualenv, an unpacked Python), an installed package's ``*.dist-info`` (``pip install --target``), the standard
    library's own ``os.py`` beside ``site.py``, or a ``*._pth`` file or ``python3*.dll``/``.zip`` (the embeddable Python for
    Windows). ``skip`` holds the ``(st_dev, st_ino)`` of the folders not looked into. ``boundary(path,
    lstat, device)`` says why a removal of ``top`` would not enter a folder (row 1289): those stay whatever is in them, and a
    link is removed as a link, so neither is entered. A folder this account may not list is passed over, since the removal cannot
    empty it either. Raises OSError when a folder cannot be looked at for another reason: the caller keeps the folder."""
    dev = os.stat(top).st_dev
    stack = [top]
    while stack:
        folder = stack.pop()
        try:
            names = os.listdir(folder)
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            if folder == top:
                raise
            continue
        low = {n.casefold() for n in names}
        if (low & {"pyvenv.cfg", "conda-meta", "site-packages", "dist-packages", "__pypackages__"} or {"os.py", "site.py"} <= low
                or any(n.endswith((".dist-info", "._pth")) or re.match(r"python3\d*t?(_d)?\.(dll|zip)$", n) for n in low)):
            return folder
        for name in names:
            path = os.path.join(folder, name)
            try:
                st = os.lstat(path)
            except (PermissionError, FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) not in skip and not boundary(path, st, dev):
                stack.append(path)
    return None
