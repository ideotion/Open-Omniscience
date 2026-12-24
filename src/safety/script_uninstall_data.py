"""Which folder holds the app's data, asked by the installer scripts' uninstall before it removes anything (rows 1324, 1325, 1333).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``install.sh --uninstall`` and ``install.ps1 -Uninstall`` may delete the data folder after the operator says yes. They used to
guess it: a folder chosen on the first-launch page was never found (the default one was deleted and "Deleted" said, while the
library stayed), and a folder shared with the operator's own files was deleted whole. Both now run this, in the app's own Python,
and delete only a folder it answers ``own``:

* the folder is the one the APP opens (row 1403): ``src/paths.py`` has settled it by ``src/launch_env.py``'s rules before this module
  is read, the environment first, then the folder recorded in ``oo.env``, then the default place. The file is always read again here,
  also in a terminal the app opened, and never run;
* a file that cannot be read exactly, or a second library in the default place, makes the answer ``unresolved``: which folder is meant
  is the person's to say, with ``OO_DATA_DIR``;
* a folder that holds another data folder of this install is ``shared``;
* nothing is created, opened or deleted. A folder that is not there, or a drive that is not the one chosen, is said as that;
* a folder the app shares with other files, by the app's own test (``data_scope.folder_scope``) and, for a folder the app chose, by
  name, is ``shared``: the scripts never delete it;
* every other place that may hold the app's data is listed, so that the scripts can name what they leave.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.launch_env import Settled

#: What the scripts say about a shared folder, by :func:`src.safety.data_scope.folder_scope`'s reason.
_SHARED_WHY = {
    "shared_folder": "it holds entries the app cannot tell are its own",
    "unlistable": "it cannot be listed",
}


def _others(base: Path) -> list[str]:
    """Up to five entries at the top of ``base`` whose names are not the app's; for a folder the app chose, which
    ``folder_scope`` takes as the app's by where it is. Raises ``OSError`` when it cannot be listed."""
    from src.safety.data_scope import _OS_CLUTTER, is_app_owned, owned_spec

    spec = owned_spec()
    return sorted(n for n in os.listdir(base) if n not in _OS_CLUTTER and not is_app_owned(n, spec=spec))[:5]


def _clutter(p: Path) -> bool:
    """A file an operating system or a file manager leaves in a folder it shows (``.DS_Store``...)."""
    from src.safety.data_scope import _OS_CLUTTER

    return p.name in _OS_CLUTTER and p.is_file() and not p.is_symlink()


def _inside_not_the_apps(base: Path) -> str | None:
    """Words for the first of the app's folders in ``base`` that holds something the app's own erase would leave as not the app's:
    ``keys``, judged by its content (R806), and the folders judged by the shape of each entry (row 378). None when there is none."""
    from src.safety import crypto_erase, data_scope

    keys = base / "keys"
    state = data_scope.keys_folder_state(keys, ignore=_clutter)
    if state not in ("absent", "app"):
        foreign = sorted(n for n in os.listdir(keys) if n not in data_scope.APP_KEY_NAMES and not _clutter(keys / n)) if keys.is_dir() else []
        return _inside("keys", [n for n in foreign if n != data_scope.KEYS_PENDING] or foreign)  # .pending only when it is the reason
    for name in sorted(data_scope.SHAPED_DIRS):
        mine, left, state = crypto_erase._shaped_folder(base, None, name, shared=False)
        if state == "absent" or state == "dir" and not left:
            continue
        if state != "dir":
            return _inside(name, [])
        others = sorted(n for n in os.listdir(base / name)
                        if base / name / n not in mine and not _clutter(base / name / n) and not _fits_but_for_clutter(base / name / n))
        if others:
            return _inside(name, others)
    return None


def _fits_but_for_clutter(entry: Path) -> bool:
    """Whether a folder one of the app's shapes describes by what it holds (``models/ollama``) fits it once the files a file manager
    left in it are passed over."""
    from src.safety import data_scope
    from src.safety.crypto_erase import _kind, _mounts_below

    if _kind(entry) != "dir" or entry in _mounts_below(entry.parent):
        return False
    shape = data_scope.shaped_match(data_scope.shaped_spec(shared=False)[entry.parent.name], entry.name, "dir")
    return shape is not None and data_scope.second_level_ok(
        shape, [(n, _kind(entry / n)) for n in os.listdir(entry) if not _clutter(entry / n)])


def _inside(folder: str, names: list[str]) -> str:
    return f"its {folder} folder holds entries the app cannot tell are its own" + (": " + _said(", ".join(names[:5])) if names else "")


def _said(text: str) -> str:
    """``text`` with every character a terminal could act on written as ``?``."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _judge(folder: Path) -> tuple[str, str]:
    from src.safety import data_scope, data_volume

    if os.path.islink(folder) or os.path.isjunction(folder):
        return "link", ""
    volume = data_volume.probe()["state"]
    if volume == "mismatch":
        return "missing", "another drive is at its place"
    if not os.path.lexists(folder):
        return "missing", ""
    if not folder.is_dir():
        return "missing", "it is not a folder"
    if volume == "missing":
        return "missing", "the marker of the drive you chose cannot be read in it"
    scope = data_scope.folder_scope(folder)
    if scope["broad"]:
        why = _SHARED_WHY.get(scope["reason"]) or "it is " + data_scope.REASON_TEXT.get(scope["reason"], "not a folder of its own")
        return "shared", why
    try:
        others = _others(folder)
    except OSError:
        return "shared", _SHARED_WHY["unlistable"]
    if others:
        return "shared", _SHARED_WHY["shared_folder"] + ": " + _said(", ".join(others))
    try:
        inside = _inside_not_the_apps(folder)
    except OSError:
        return "shared", _SHARED_WHY["unlistable"]
    if inside is not None:
        return "shared", inside
    return "own", ""


def _exists_with_content(p: Path) -> bool:
    try:
        return p.is_file() or p.is_dir() and any(os.scandir(p))
    except OSError:
        return os.path.lexists(p)


def _only_holds(folder: Path, name: str) -> bool:
    try:
        return os.listdir(folder) == [name]
    except OSError:
        return False


def _led_to(main: Path) -> list[Path]:
    """Where the links at the top of the data folder that carry one of the app's names lead: a link goes as a link, so a library kept
    on another disk behind one stays, and is named."""
    from src.safety.data_scope import is_app_owned, owned_spec

    try:
        links = [n for n in sorted(os.listdir(main)) if (main / n).is_symlink()]
        if not links:  # nor may the names be asked for a folder that is not there: finding the library's own name makes it (R86)
            return []
        spec = owned_spec()
        return [Path(os.path.realpath(main / n)) for n in links if is_app_owned(n, spec=spec)]
    except OSError:
        return []


def _without_options(place: Path) -> Path:
    """A database's file as its URL names it, without the options a ``?`` begins (a file may have one in its own name)."""
    return place if os.path.lexists(place) else Path(str(place).split("?", 1)[0])


def _elsewhere(main: Path | None, settled: Settled) -> list[str]:
    """Every other place that may hold the app's data, once each, none of them inside ``main``: those there now, and those
    ``oo.env`` or a setting names that are not there, whose drive may be away."""
    from src import launch_env, paths

    root = paths.repo_root()
    xdg = os.getenv("XDG_DATA_HOME")
    given = os.getenv("OO_DATA_DIR")
    recorded = [*([settled.recorded] if settled.recorded else []), *(_without_options(p) for _name, p in settled.elsewhere)]
    places = [*([Path(given).expanduser()] if given else []), *recorded, *([settled.default] if settled.default else [])]
    places += [root / "data", (Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share") / paths.APP_DIRNAME]
    url = os.getenv("DATABASE_URL", "")
    m = re.fullmatch(r"sqlite(?:\+\w+)?:///(.+)", url, flags=re.DOTALL)
    in_use = [_without_options(Path(m.group(1)))] if m and not m.group(1).startswith((":memory:", "file:")) else []
    if os.getenv("OO_COLUMNAR_DIR"):
        in_use.append(Path(os.environ["OO_COLUMNAR_DIR"]).expanduser())
    places += in_use
    top = Path(os.path.realpath(main)) if main is not None else None
    seen = [top] if top is not None else []
    out: list[str] = []
    led = _led_to(main) if main is not None else []
    away = [*led, *in_use, *(p for p in recorded if main is None or not launch_env.same_folder(p, main))]
    for p in (*places, *led):
        real = Path(os.path.realpath(p))
        if any(real == s or real.is_relative_to(s) for s in seen):
            continue
        if not _exists_with_content(p):
            if p in away:  # its drive may be unplugged: the library is still on it, and what said where may go
                seen.append(real)
                out.append(f"{p} (nothing there now: its disk may not be connected)")
            continue
        if top is not None and top.is_relative_to(real) and _only_holds(real, top.relative_to(real).parts[0]):
            continue  # the folder the data folder is in, which holds nothing else
        seen.append(real)
        out.append(os.path.join(os.getcwd(), p))  # never normalised: ".." after a link is another folder
    return out


def _unknown(settled: Settled) -> str | None:
    """Why nobody can say which folder is meant (:func:`src.launch_env.refusal`), in words that fit the scripts' sentence, or None."""
    from src.launch_env import refusal

    if (why := refusal(settled)) is None:
        return None
    file = _said(str(settled.file))
    ask = "set OO_DATA_DIR to the folder you mean and run this again"
    if settled.state == "unreadable":
        return f"{file} says where it is and cannot be read with certainty; {ask}"
    if settled.state == "two-libraries":
        return f"{file} names one folder and the default folder holds a library too; {ask}"
    return _said(why)


def _another_inside(base: Path, settled: Settled) -> str | None:
    """Words for another data folder of this install that lies inside ``base`` and holds something, or cannot be looked into."""
    from src.launch_env import inside
    from src.safety.data_scope import stores_in

    for folder in (settled.recorded, settled.default):
        if folder is not None and inside(folder, base) and stores_in(folder) != []:
            return f"it holds another data folder of this install: {_said(str(folder))}"
    return None


def answer() -> dict:
    """``{"state", "path", "why", "also"}``. ``state``: ``own`` (the scripts may offer to delete it), ``shared``, ``link``, ``missing``
    or ``unresolved`` (never deleted). ``also``: the other places that may hold the app's data. Never raises for a bad setting."""
    from src import paths

    settled = paths.LAUNCH
    if (unknown := _unknown(settled)) is not None:
        return {"state": "unresolved", "path": "", "why": unknown, "also": _elsewhere(None, settled)}
    unread = [f"the folder named in {settled.file}, which could not be read with certainty"] if settled.file_unreadable else []
    folder = paths.data_dir_as_set()
    if not folder.is_absolute() or ".." in folder.parts or any(ord(c) < 32 or ord(c) == 127 for c in str(folder)):
        # whatever set it (XDG_DATA_HOME can be relative too): the app reads a relative one from the folder it is started in, which is
        # not known here; ".." after a link leads to a folder that this path, shortened, does not name
        return {"state": "unresolved", "path": str(folder), "why": "the folder set for it is not a plain full path", "also": _elsewhere(None, settled) + unread}
    state, why = _judge(folder)
    if state == "own" and (nested := _another_inside(folder, settled)) is not None:
        state, why = "shared", nested
    return {"state": state, "path": str(folder), "why": why, "also": _elsewhere(folder, settled) + unread}


def main(argv: list[str]) -> int:
    """``--json`` (PowerShell: one ASCII line) or, by default, NUL-ended fields for the shell: state, path, why, then each other place."""
    got = answer()
    if "--json" in argv:
        print(json.dumps(got, ensure_ascii=True))
        return 0
    fields = [got["state"], got["path"], got["why"], *got["also"], "end"]
    sys.stdout.buffer.write(b"".join(os.fsencode(f) + b"\0" for f in fields))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
