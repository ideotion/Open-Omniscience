"""What an uninstall does with a library kept outside the data folder (row 1499).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``DATABASE_URL``, or a link under the library's own name, can put the library file somewhere the wipe of the data folder does not
reach. Looked at in-process, deleting nothing; the detached watcher (``uninstall.py``) acts on the plan made here:

* ``erase``: the data is wiped, the user ticked the box for this file (R1208: off by default, and only for the path the page showed),
  and it is the very file (device and inode) this process opened as its library: that file and its ``-wal``, ``-shm`` and
  ``-journal`` are overwritten and removed, as the panic wipe does. Never on the setting's text alone.
* ``not_erased``: the data is wiped but the box was not ticked, or the library is a database server, or the file is not there, or could
  not be confirmed (the app is locked, so it has not opened it): named before the user confirms and after, with the reason, and kept.
* ``keep``: the data is kept, so the library is, inside the app folder too (row 1506), and the whole ``.venv`` when it is in there.
  A ``.venv`` with a file of the library that is not erased in it (the library, or a copy) is kept whole in every mode.
* ``copies``: the library shares the data folder's fate, but the app made copies of it beside a link to it that is elsewhere.

Nothing else in the library's folder is touched, the app's record of the file's encryption state (no key and nothing of the
articles) included. Copies of the library the app made beside it (the plaintext copy kept by an encryption, a
repair's, a rebuild's: the exact names the panic wipe goes by) are counted and named as not erased, and never go with the app folder.
``files`` says it per file when the data is wiped: each path, and whether it is to be erased (R1208).
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

SIDES = ("-wal", "-shm", "-journal")

NOTE_LIBRARY = {
    "erase": "Your library file {path} is outside the data folder: it and its log files will be overwritten and deleted too.",
    "keep": "Your library file {path} is outside the data folder and is kept.",
    "not_ticked": ("Your library file {path} is outside the data folder and will NOT be erased, because this was not "
                   "asked for. You can delete the file by hand."),
    "not_opened": ("Your library file {path} is outside the data folder and will NOT be erased: the app has not opened it since it "
                   "started, so it cannot confirm that this is your library. Unlock the app and try again, or delete the file by "
                   "hand."),
    "other_name": ("Your library file {path} is outside the data folder and will NOT be erased: it also has another name on the disk "
                   "(a hard link), and your articles would stay readable under that name. Delete the file by hand under each of its "
                   "names."),
    "not_found": ("The library file {path} was not found or could not be looked at, so it will NOT be erased. If it is on a drive that "
                  "is not connected, connect the drive, start the app again and come back here, or delete the file by hand."),
    "venv_kept": "Your library file {path} is inside the app's .venv folder: that folder is kept, with everything in it.",
    "not_local": ("Your library is not a file on this computer (DATABASE_URL names a database server): this uninstall does not "
                  "erase it."),
    "not_known": ("The app could not find out where its library file is: if it is outside the data folder, it will NOT be erased."),
}
NOTE_LIBRARY_COPIES = "Copies of your library beside {path} will NOT be erased: {n}. The uninstall log names them."
#: R1208: each file of the library, in the preview and in the answer; the log says the same once it is done.
NOTE_FILE_ERASED = "Will be erased: {path}"
NOTE_FILE_LEFT = "Not erased, still at {path}"
#: How many files the page and the answer name one by one (the copies are counted, and the log names twenty of them).
FILES_NAMED = 24


def _covered(real: str, data: str | None, *, wiping: bool, broad: bool, by_name: bool = False) -> bool:
    """Whether the data folder's own fate is the library's: inside it, where the wipe reaches it. ``by_name``: a file that cannot be
    looked at, or a link, whose place only its name tells."""
    from src.safety.data_scope import SHAPED_DIRS, WHOLE_DIRS, is_app_owned
    from src.safety.uninstall import _inside

    if not data or not (_named_under(real, data) if by_name else os.path.isdir(data) and _inside(real, data)):
        return False
    parts = os.path.relpath(real, os.path.realpath(data)).split(os.sep)
    if len(parts) == 1 and wiping and broad:   # only the app's own names go there: a link's target may have another
        return is_app_owned(parts[0], shared=True)
    if not wiping or len(parts) == 1:
        return True
    return parts[0] in WHOLE_DIRS if broad else parts[0] not in SHAPED_DIRS and parts[0] != "keys"


def _named_under(real: str, folder: str | None) -> bool:
    """For a file that is not there, where no identity can be read: by the resolved names alone."""
    top = os.path.normcase(os.path.realpath(folder)).rstrip(os.sep) + os.sep if folder else None
    return bool(top and os.path.normcase(real).startswith(top))


def _copies(real: str, unchecked: list[str] | None = None) -> list[str]:
    """The files beside the library that the app gives its copies of it, by the panic wipe's own patterns, and a replaced store a
    crash left there. ``real`` may be the link the library is reached by (the app names a copy after the path it was given).
    ``unchecked`` takes a folder that could not be looked at in time (row 1623)."""
    from src.database.at_rest_state import _RETIRED
    from src.safety.crypto_erase import _copy_patterns
    from src.safety.data_scope import kept_copies

    lib = Path(os.path.realpath(os.path.dirname(real)), os.path.basename(real))
    pats = _copy_patterns(lib.parent, Path(), [lib])
    try:
        beside = sorted(os.listdir(lib.parent))
    except OSError:
        return []
    # row 1623: and the whole copy migrate-countries keeps in a folder of its own beside it, by its real place (it may be behind a link)
    found, unseen = kept_copies(lib.parent, {lib.stem})
    if unchecked is not None:
        unchecked += [u for u in unseen if u not in unchecked]
    kept = [c.real for c in found]
    return [str(lib.parent / n) for n in beside
            if any(p.fullmatch(n) for p in pats) or ((m := _RETIRED.match(n)) and m.group("store") == lib.name)] + kept


def plan_library(data: str | None, *, wiping: bool, broad: bool, venv: str | None = None, app: str | None = None,
                 ticked: bool | str = False) -> dict[str, Any] | None:
    """``{"what", "why", "path", "form", "ident", "copies", "in_app", "files", "can_erase"}``, or None when the library is part of the data
    folder, or there is none. ``ticked``: the box for it, as True, or as the path the user was shown: another path is not ticked."""
    lib = _plan(data, wiping=wiping, broad=broad, venv=venv, app=app, ticked=ticked)
    if lib is None:
        return None
    # what stays of it (one that was not found is not there: ``_plan`` itself says when one that cannot be looked at is in the .venv)
    left = lib["copies"] + ([lib["path"]] if lib["path"] and lib["what"] not in ("erase", "copies") and lib["why"] != "not_found" else [])
    if venv and "venv" not in lib and any(_named_under(f, venv) for f in left):
        lib["venv"] = os.path.realpath(venv)
    if wiping:
        main = [] if not lib["path"] or lib["what"] == "copies" else [lib["path"] + side for side in ("", *SIDES)]
        lib["files"] = [[f, lib["what"] == "erase"] for f in main if os.path.lexists(f)] + [[c, False] for c in lib["copies"]]
    return lib


def _plan(data: str | None, *, wiping: bool, broad: bool, venv: str | None, app: str | None, ticked: bool | str) -> dict[str, Any] | None:
    from src.api.unlock import main_db_path
    from src.database.connect import last_open_of
    from src.paths import erased_folder_of, from_start
    from src.safety.uninstall import _inside

    none: dict[str, Any] = {"why": None, "path": None, "form": None, "ident": None, "copies": [], "in_app": False, "files": [],
                            "can_erase": False, "unchecked": []}
    main = main_db_path()
    if main is None:
        return {**none, "what": "not_erased", "why": "not_local"} if wiping else None
    if str(main) in ("", ".", ":memory:"):
        return None
    # more than a drive letter: an address of another shape, which may hold a password, is never shown as a path
    if re.match(r"[A-Za-z][\w+.-]+:[/\\]", str(main)):
        return {**none, "what": "not_erased", "why": "not_known"} if wiping else None
    real = os.path.realpath(from_start(Path(main)))
    named = os.path.abspath(from_start(Path(main)))
    link = os.path.join(os.path.realpath(os.path.dirname(named)), os.path.basename(named))
    goes = link == real or _covered(link, data, wiping=wiping, broad=broad, by_name=True)
    unseen: list[str] = none["unchecked"]   # filled below, before any answer is given
    by_link = [] if goes else _copies(link, unseen)   # beside a link to the library; those in the data folder share its fate
    besides_link = bool(unseen)
    copies = [*_copies(real, unseen), *by_link]
    only = {**none, "path": link, "copies": by_link, "what": "copies"} if by_link or besides_link else None
    try:
        st = os.lstat(real)
    except FileNotFoundError:
        app_in_data = not wiping and _named_under(real, app) and not (data and _named_under(data, app))
        if _named_under(real, data) and not app_in_data or erased_folder_of(real):   # or erased earlier in this run
            return only
        if not wiping:   # its copies may be all there is left of it
            return {**none, "path": real, "copies": copies, "what": "copies"} if copies else None
        return {**none, "path": real, "copies": copies, "what": "not_erased", "why": "not_found"}
    except OSError:   # there, perhaps, and not to be looked at: only its name can tell where it is
        st = None

    def inside(folder: str | None) -> bool:
        return bool(folder) and (_named_under(real, folder) if st is None else os.path.isdir(str(folder)) and _inside(real, str(folder)))

    out = {**none, "path": real, "copies": copies, "in_app": inside(app)}
    if venv and not wiping and inside(venv):
        return {**out, "what": "keep", "why": "venv_kept", "venv": os.path.realpath(venv)}
    # row 1506: a data folder that is kept keeps nothing of the app folder in it (the home folder as the data folder, the app below it)
    app_in_data = not wiping and out["in_app"] and not (data and app and _inside(data, app))
    if _covered(real, data, wiping=wiping, broad=broad, by_name=st is None) and not app_in_data:
        return only
    if not wiping:
        return {**out, "what": "keep"}

    def left(why: str) -> dict[str, Any]:
        return {**out, "what": "not_erased", "why": why, **({"venv": os.path.realpath(str(venv))} if venv and inside(venv) else {})}

    if st is None:
        return left("not_found")
    ident = (st.st_dev, st.st_ino) if stat.S_ISREG(st.st_mode) and st.st_ino else None
    form = last_open_of(ident) if ident is not None else None
    if ident is None or form is None:
        return left("not_opened")
    if form == "plain" and st.st_nlink > 1:   # the watcher never writes one it does not hold alone: said now, and no box for it
        return left("other_name")
    if ticked is not True and ticked != real:
        return {**left("not_ticked"), "can_erase": True}
    return {**out, "what": "erase", "form": form, "ident": list(ident), "can_erase": True}


def note_key(lib: dict) -> str:
    return NOTE_LIBRARY[lib["why"] or lib["what"]]


def left_behind(plan: dict) -> bool:
    """The data is wiped and a file of the library is not, or may not be: "your data will be overwritten" is then never said."""
    lib = plan.get("library")
    return bool(plan.get("wipe_data") and lib and (lib["what"] == "not_erased" or lib["copies"]))


def _ident(path: str) -> list[int]:
    try:
        st = os.stat(path)
    except OSError:
        return [-1, -1]
    return [st.st_dev, st.st_ino]


def keep_entries(lib: dict | None) -> list[list]:
    """The library file for the watcher's list of what is never removed with the app folder (a ``.venv`` kept for it: the plan's
    ``venv_data``)."""
    if not lib or not lib["path"] or lib["what"] == "copies":
        return []
    return [["library", lib["path"], *_ident(lib["path"])]]


def watcher_library(lib: dict | None) -> dict | None:
    """The library for the watcher: its file, its folder's identity, and whether it is to be erased."""
    if not lib:
        return None
    copies = [[c, *_ident(os.path.dirname(c))] for c in lib["copies"]]   # each with its folder's identity: never known by spelling
    if not lib["path"] or lib["what"] == "copies":
        return {"path": None, "why": lib["why"], "copies": copies, "unchecked": lib.get("unchecked") or []}
    folder = os.path.dirname(lib["path"])
    try:
        st = os.stat(folder)
        fid: list | None = [st.st_dev, st.st_ino]
    except OSError:
        fid = None
    return {"path": lib["path"], "folder": folder, "folder_ident": fid, "ident": lib["ident"], "form": lib["form"],
            "now": _ident(lib["path"]),   # a library that is kept is known by this under any other name it has
            "erase": lib["what"] == "erase", "why": lib["why"], "copies": copies, "unchecked": lib.get("unchecked") or []}
