"""Which folder holds the app's data, asked by the installer scripts' uninstall before it removes anything (rows 1324, 1325, 1333).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``install.sh --uninstall`` and ``install.ps1 -Uninstall`` may delete the data folder after the operator says yes. They used to
guess it: a folder chosen on the first-launch page was never found (the default one was deleted and "Deleted" said, while the
library stayed), and a folder shared with the operator's own files was deleted whole. Both now run this, in the app's own Python,
and delete only a folder it answers ``own``:

* the folder is the one the APP would open, read the way it reads it: on Linux and macOS ``oo.env`` (which ``scripts/launch.sh``
  loads) before the environment; on Windows, whose launcher never loads ``oo.env``, the environment alone; then the default place;
* ``oo.env`` is read as TEXT, never run: a line this cannot read with certainty makes the answer ``unresolved``;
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

#: What the scripts say about a shared folder, by :func:`src.safety.data_scope.folder_scope`'s reason.
_SHARED_WHY = {
    "shared_folder": "it holds entries the app cannot tell are its own",
    "unlistable": "it cannot be listed",
}
_READ = ("OO_DATA_DIR", "OO_DATA_VOLUME_ID", "DATABASE_URL", "OO_COLUMNAR_DIR", "XDG_DATA_HOME")
_PLAIN = re.compile(r"[A-Za-z0-9_@%+=:,./-]|[^\x00-\x7f]")


class Unreadable(ValueError):
    """An ``oo.env`` line whose value cannot be known without running it."""


def shell_word(raw: str) -> str:
    """The value a shell gives the ONE word ``raw`` (what ``shlex.quote``, bash's ``%q`` and a person write), or :class:`Unreadable`
    for anything that would expand, end the word or be left open."""
    out: list[str] = []
    i, n = 0, len(raw)
    if raw == "~" or raw.startswith("~/"):
        out.append(os.path.expanduser("~"))
        i = 1
    while i < n:
        c = raw[i]
        if c == "'":
            end = raw.find("'", i + 1)
            if end < 0:
                raise Unreadable("an open quote")
            out.append(raw[i + 1:end])
            i = end + 1
        elif c == '"':
            end = raw.find('"', i + 1)
            if end < 0 or any(x in raw[i + 1:end] for x in "$`\\!"):
                raise Unreadable("a quoted value that expands")
            out.append(raw[i + 1:end])
            i = end + 1
        elif c == "\\" and i + 1 < n:
            out.append(raw[i + 1])
            i += 2
        elif _PLAIN.match(c) and not c.isspace():
            out.append(c)
            i += 1
        elif raw[i:].strip(" \t") == "" or re.match(r"[ \t]+#", raw[i:]):
            break  # only blanks, or a comment, after the word
        else:
            raise Unreadable("a character with a meaning of its own")
    return "".join(out)


def read_env_file(path: Path, *, crlf: bool = False) -> dict[str, str]:
    """The variables of :data:`_READ` that ``oo.env`` sets (the last line wins, as in a shell). No file: empty. Raises
    :class:`Unreadable` when the file cannot be read, or holds one of them on a line that is not a plain assignment. ``crlf``: the
    lines may end as Windows writes them (a shell would keep the carriage return in the value)."""
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise Unreadable("the file cannot be read") from None
    out: dict[str, str] = {}
    for line in (text.replace("\r\n", "\n") if crlf else text).split("\n"):
        bare = line.strip(" \t")
        if not bare or bare.startswith("#"):
            continue
        m = re.fullmatch(r"(export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)", bare, flags=re.ASCII)
        if m and m.group(1) and m.group(2) in _READ:  # without ``export`` the app may never see it
            out[m.group(2)] = shell_word(m.group(3))
        elif m is None or any(name in bare for name in _READ):
            # a command, a continued line, a value that names one of them: what the shell makes of it is not known here
            raise Unreadable("a line that is not a plain setting")
        else:
            shell_word(m.group(3))  # another setting: read only so that an open quote cannot hide the lines after it
    return out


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

    spec = owned_spec()
    try:
        return [Path(os.path.realpath(main / n)) for n in sorted(os.listdir(main)) if (main / n).is_symlink() and is_app_owned(n, spec=spec)]
    except OSError:
        return []


def _elsewhere(main: Path | None, given: list[str | None]) -> list[str]:
    """Every other place that may hold the app's data and is there now, once each, none of them inside ``main``."""
    from src import paths

    root = paths.repo_root()
    xdg = os.getenv("XDG_DATA_HOME")
    places = [Path(g).expanduser() for g in given if g]
    places += [root / "data", (Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share") / paths.APP_DIRNAME]
    url = os.getenv("DATABASE_URL", "")
    m = re.fullmatch(r"sqlite(?:\+\w+)?:///(.+)", url, flags=re.DOTALL)
    if m:  # as written, and without the options a "?" begins
        places += [Path(m.group(1)), Path(m.group(1).split("?", 1)[0])]
    if os.getenv("OO_COLUMNAR_DIR"):
        places.append(Path(os.environ["OO_COLUMNAR_DIR"]).expanduser())
    top = Path(os.path.realpath(main)) if main is not None else None
    seen = [top] if top is not None else []
    out: list[str] = []
    led = _led_to(main) if main is not None else []
    for p in (*places, *led):
        real = Path(os.path.realpath(p))
        if any(real == s or real.is_relative_to(s) for s in seen):
            continue
        if not _exists_with_content(p):
            if p in led:  # its drive may be unplugged: the library is still on it, and the link that said where goes
                seen.append(real)
                out.append(f"{p} (nothing there now: its disk may not be connected)")
            continue
        if top is not None and top.is_relative_to(real) and _only_holds(real, top.relative_to(real).parts[0]):
            continue  # the folder the data folder is in, which holds nothing else
        seen.append(real)
        out.append(os.path.join(os.getcwd(), p))  # never normalised: ".." after a link is another folder
    return out


def answer(*, reads_env_file: bool | None = None) -> dict:
    """``{"state", "path", "why", "also"}``. ``state``: ``own`` (the scripts may offer to delete it), ``shared``, ``link``, ``missing``
    or ``unresolved`` (never deleted). ``also``: the other places that may hold the app's data. Never raises for a bad setting."""
    from src import paths
    from src.safety.data_location import env_file_path

    reads = os.name != "nt" if reads_env_file is None else reads_env_file
    env_file = env_file_path()
    shell = os.getenv("OO_DATA_DIR")
    unread: list[str] = []
    try:
        chosen = read_env_file(env_file, crlf=not reads)
    except Unreadable:
        if reads:
            also = _elsewhere(None, [shell])
            return {"state": "unresolved", "path": str(env_file), "why": f"{env_file.name} has a line that cannot be read with certainty", "also": also}
        chosen, unread = {}, [f"the folder named in {env_file}, which could not be read with certainty"]
    if reads:
        os.environ.update(chosen)
    raw = os.getenv("OO_DATA_DIR")
    folder = paths.data_dir_as_set()
    if not folder.is_absolute() or ".." in folder.parts:  # whatever set it (XDG_DATA_HOME can be relative too)
        # the app reads a relative one from the folder it is started in, which is not known here; ".." after a link leads to a
        # folder that this path, shortened, does not name
        return {"state": "unresolved", "path": str(folder), "why": "the folder set for it is not a plain full path", "also": _elsewhere(None, [raw])}
    state, why = _judge(folder)
    return {"state": state, "path": str(folder), "why": why, "also": _elsewhere(folder, [shell, chosen.get("OO_DATA_DIR")]) + unread}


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
