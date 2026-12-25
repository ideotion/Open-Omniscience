"""
The recorded data folder, read by the app itself: one reader for every way in.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A data folder chosen at first launch, or given to the installer, is recorded in ``oo.env`` at the install root. Until now only
``scripts/launch.sh`` read that file, so everything started another way (the ``open-omniscience`` command and its ``panic``,
``doctor`` and ``migrate-countries``, the Windows launchers, the installer's own questions, the scripts) used the default folder.
``src/paths.py`` now calls :func:`settle` when it is first imported, before it answers any folder.

THE RULES. The file is read, never run: a line this module cannot read exactly as the shell would is refused, not guessed.

* ``OO_DATA_DIR`` in the environment always wins. When it names the file's own folder, the other recorded names are taken too
  (the drive's id); when it names another folder, nothing is taken from the file.
* Otherwise the file's folder is used. ONE exception (``two-libraries``): the default folder already holds a library. A start that
  never read the file made it there, so following the file now would open another library in its place. The app goes on with the
  default folder and says so on screen; nothing is moved, merged or deleted. ``migrate-countries`` and ``scripts/encrypt_db.py``
  refuse until they are told which one, and the terminal erase asks (or erases both when told to).
* The file's other places (:data:`NAMES`) are taken by the same rule: never when the default folder already holds a library, so no
  start opens another library than the one it opened before.
* A file that names a folder and cannot be read is ``unreadable``: the default folder is never used in its place.
* A path that is not absolute is meant from the file's own folder, as it is for ``scripts/launch.sh``, which goes there first.
* ``scripts/launch.sh`` runs the file in a shell and says so (:data:`BY_SHELL`): what it exported is what counts, not a second reading.

A process started by the app does not read the file again (:data:`READ_MARK`): a folder chosen while the app runs counts from the
next start, for the whole app at once.

Standard library only, no import from ``src``: this runs before anything else does.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

ENV_FILE = "oo.env"
MAIN_DB = "open_omniscience.db"
DATA_DIR = "OO_DATA_DIR"
#: What decides where the app's data is. The file's other lines are the launcher's business.
NAMES = (DATA_DIR, "OO_DATA_VOLUME_ID", "OO_COLUMNAR_DIR", "DATABASE_URL", "XDG_DATA_HOME")
#: Set once a process has settled its folder, so the processes it starts keep it.
READ_MARK = "OO_LAUNCH_ENV_READ"
#: Its value when ``scripts/launch.sh`` has already run the file.
BY_SHELL = "shell"
#: ``src/safety/data_volume.py`` MARKER_NAME: the file that says a drive's folder is the one recorded.
DRIVE_MARKER = ".oos-volume"

_SET = re.compile(r"[ \t]*(?:(export)[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)
_MENTION = re.compile(rf"(?<![A-Za-z0-9_])(?:{'|'.join(NAMES)})(?![A-Za-z0-9_])")
#: What may follow a ``=`` on the file's other lines when it is not one plain word: quoted text and plain ``$NAME`` values, nothing that
#: starts, joins or ends a command. ``\$\w`` takes one letter of the name and the plain characters take the rest: only one way to read a line.
_HARMLESS = re.compile(r"""(?:[^\s;&|(){}<>`\\$"']|\$\w|\$\{\w+\}|'[^']*'|"(?:[^"`\\$]|\$\w|\$\{\w+\})*")*(?:[ \t]+#.*)?[ \t]*""")
_ANSI = {"a": 7, "b": 8, "e": 27, "E": 27, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, "'": 39, '"': 34, "?": 63}


class DataFolderUnreadable(OSError):
    """``oo.env`` says where the data is and cannot be read: the default folder is never answered in its place."""


class _NotPlain(ValueError):
    """A line only a shell could evaluate."""


@dataclass(frozen=True)
class Settled:
    """What :func:`settle` found. ``state``: ``none`` (no folder recorded) · ``recorded`` (the file's folder is used) ·
    ``explicit`` (the environment names another folder) · ``two-libraries`` · ``unreadable`` · ``inherited``."""

    state: str = "none"
    file: Path | None = None
    recorded: Path | None = None
    default: Path | None = None
    file_unreadable: bool = False
    taken: tuple[str, ...] = field(default=())
    #: Names the file sets that were left aside because the default folder holds a library.
    left_aside: tuple[str, ...] = field(default=())
    #: Where those lead, each with its name: a database's file, a columnar store's folder, a default folder under another ``XDG_DATA_HOME``.
    elsewhere: tuple[tuple[str, Path], ...] = field(default=())
    #: The recorded folder's drive id, when the file has one.
    drive_id: str | None = None


def _ansi_c(text: str, i: int) -> tuple[str, int]:
    """The inside of ``$'...'`` from ``i`` (bash's ``%q`` writes a name it cannot print this way); bytes as latin-1."""
    out: list[str] = []
    while i < len(text):
        c = text[i]
        if c == "'":
            return "".join(out), i + 1
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if m := re.compile(r"\\([0-7]{1,3})").match(text, i):
            out.append(chr(int(m[1], 8) & 0xFF))
        elif m := re.compile(r"\\x([0-9A-Fa-f]{1,2})").match(text, i):
            out.append(chr(int(m[1], 16)))
        elif i + 1 < len(text) and text[i + 1] in _ANSI:
            out.append(chr(_ANSI[text[i + 1]]))
            i += 2
            continue
        else:
            raise _NotPlain
        i = m.end()
    raise _NotPlain


def _word(text: str) -> str:
    """The one shell word ``text`` starts with, and nothing after it but a comment."""
    out: list[str] = []
    i = 0
    if text == "~" or text.startswith(("~/", "~ ", "~\t")):  # the shell puts the home folder here; every other bare ~ is refused
        out.append(os.fsencode(os.path.expanduser("~")).decode("latin-1"))
        i = 1
    while i < len(text):
        c = text[i]
        if c in " \t":
            rest = text[i:].lstrip(" \t")
            if rest and not rest.startswith("#"):
                raise _NotPlain
            break
        if c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise _NotPlain
            out.append(text[i + 1:end])
            i = end + 1
        elif c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                if text[i] in "$`":
                    raise _NotPlain
                if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in '$`"\\':
                    i += 1
                out.append(text[i])
                i += 1
            if i >= len(text):
                raise _NotPlain
            i += 1
        elif c == "\\":
            if i + 1 >= len(text):
                raise _NotPlain
            out.append(text[i + 1])
            i += 2
        elif text.startswith("$'", i):
            part, i = _ansi_c(text, i + 2)
            out.append(part)
        elif c in "$`;&|()<>{\r" or (c == "~" and (i == 0 or text[i - 1] == ":")):
            raise _NotPlain
        else:
            out.append(c)
            i += 1
    word = "".join(out)
    if "\0" in word:
        raise _NotPlain
    return word


def _one_line(line: str) -> bool:
    """A line that sets one value and ends there. Anything else (``if``, ``return``, a text over several lines, a line that goes on
    in the next) can decide whether the lines around it run, which only a shell can say."""
    m = _SET.fullmatch(line)
    if m is None or m[2] == "HOME":  # another home folder changes what ~ means on the lines after it
        return False
    try:
        _word(m[3])
        return True
    except _NotPlain:
        return _HARMLESS.fullmatch(m[3]) is not None


def _place(name: str, value: str, folder: Path) -> str:
    """``value`` as an absolute place: what is not absolute is meant from ``folder``. Control characters and an unknown ``~name``
    are refused: no folder of the app's is called that, and a message or a script could not say it back."""
    if name == "OO_DATA_VOLUME_ID":
        return value
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise _NotPlain
    if name == "DATABASE_URL":
        head, rest = value[:10], value[10:]
        if head != "sqlite:///" or not rest or rest.startswith((":memory:", "file:")) or Path(rest).is_absolute():
            return value
        return head + _full(folder / rest)
    path = Path(value)
    first = path.parts[0] if path.parts else ""
    if first.startswith("~") and (not value.startswith("~") or os.name == "nt" and first != "~"):
        # "./~x" is a folder called "~x" to the shell and an account's home once Python drops the "./"; and for any "~name" Python
        # on Windows answers a folder beside this account's own, without knowing that account
        raise _NotPlain
    try:
        path = path.expanduser()
    except RuntimeError:
        raise _NotPlain from None
    return _full(path if path.is_absolute() else folder / path)


def _full(path: Path) -> str:
    """``path``, which must be a full one by now: a Windows drive without a root (``D:x``) is meant from wherever a process happens
    to be on that drive."""
    if not path.is_absolute():
        raise _NotPlain
    return str(path)


def read(file: Path) -> dict[str, str]:
    """The names in :data:`NAMES` that ``file`` exports; ``{}`` when there is no file. Raises ``OSError`` or ``ValueError`` when
    it is there and cannot be read exactly. An empty value counts as not set, as it does for the app."""
    try:
        raw = file.read_bytes()
    except FileNotFoundError:
        return {}
    text = raw.decode("latin-1")  # byte for byte: a folder's name need not be UTF-8
    if not _MENTION.search(text):
        return {}
    found: dict[str, str] = {}
    lines = [line for line in text.split("\n") if line.strip(" \t\r") and not line.lstrip(" \t").startswith("#")]
    if not any(_MENTION.search(line) for line in lines):
        return {}
    for line in lines:
        if os.name == "nt":
            line = line.removesuffix("\r")
        m = _SET.fullmatch(line)
        if m is None or not _one_line(line):
            raise _NotPlain
        if m[2] not in NAMES:
            if _MENTION.search(line):
                _word(m[3])  # one of the names in a comment is nothing; in a second assignment on the line it is refused here
            continue
        if not m[1]:
            raise _NotPlain
        value = _word(m[3]).encode("latin-1")
        found[m[2]] = value.decode("utf-8") if os.name == "nt" else os.fsdecode(value)
    return {name: _place(name, value, file.parent) for name, value in found.items() if value}


def same_folder(a: str | Path, b: str | Path) -> bool:
    x, y = Path(a).expanduser(), Path(b).expanduser()
    try:
        return os.path.samefile(x, y)
    except (OSError, ValueError):
        return os.path.normcase(os.path.realpath(x)) == os.path.normcase(os.path.realpath(y))


def holds_library(folder: Path | None) -> bool:
    """A library file is there, by name. A folder that cannot be looked into is not claimed to hold one."""
    try:
        return folder is not None and (folder / MAIN_DB).exists()
    except OSError:
        return False


def may_hold_library(folder: Path | None, drive_id: str | None = None) -> bool:
    """:func:`holds_library`, or a folder that is not there or cannot be looked into: a drive that is not connected may hold one.
    With ``drive_id``, a folder without the drive's marker is that too: the empty place where the drive is mounted."""
    if folder is None:
        return False
    try:
        os.listdir(folder)
    except OSError:
        return True
    if holds_library(folder):
        return True
    return drive_id is not None and not (folder / DRIVE_MARKER).exists()


def inside(inner: Path | None, outer: Path | None) -> bool:
    """``inner`` is a folder somewhere under ``outer``, by where both really are: what erases ``outer`` whole erases it too."""
    if inner is None or outer is None or same_folder(inner, outer):
        return False
    a, b = (Path(os.path.normcase(os.path.realpath(p))) for p in (inner, outer))
    return b in a.parents


def _elsewhere(names: tuple[str, ...], values: dict[str, str], base: Path, default: Callable[[str | None], Path],
               ) -> tuple[tuple[str, Path], ...]:
    """Where the file's ``names`` lead, for what an erase or an uninstall did not reach."""
    out: list[tuple[str, Path]] = []
    for name in names:
        value = values[name]
        if name == "DATABASE_URL" and value.startswith("sqlite:///"):
            out.append((name, Path(value[10:])))
        elif name == "OO_COLUMNAR_DIR":
            out.append((name, Path(value)))
        elif name == "XDG_DATA_HOME" and not same_folder(default(value), base):
            out.append((name, default(value)))
    return tuple(out)


def own_command(argv: list[str]) -> bool:
    """``argv`` (``sys.orig_argv``) starts the app or one of its commands, and not a worker process of it."""
    return any(Path(a).name.startswith("open-omniscience") for a in argv[1:4]) or any(a.startswith("src.api.main") for a in argv[1:])


def settle(file: Path, default: Callable[[str | None], Path], env: MutableMapping[str, str] | None = None, *,
           command: bool = False) -> Settled:
    """Read ``file`` and put what it records into ``env`` by the module's rules. ``default`` answers the default folder for an
    ``XDG_DATA_HOME``. ``command``: this is a start of the app or one of its commands (:func:`own_command`), which reads the file even
    when the mark of another process reached it, through a browser or a terminal the app opened."""
    env = os.environ if env is None else env
    explicit = env.get(DATA_DIR)
    mark = env.get(READ_MARK)
    usual = default(env.get("XDG_DATA_HOME"))  # what a start that knows nothing of the file uses
    if mark == BY_SHELL:
        env[READ_MARK] = "1"
        recorded = Path(explicit).expanduser() if explicit else None
        return Settled("recorded" if recorded else "none", file, recorded, usual, drive_id=env.get("OO_DATA_VOLUME_ID") or None)
    if mark and not explicit and not command:
        return Settled("inherited", file, default=usual)
    try:
        values = read(file)
    except (OSError, ValueError):
        return Settled("explicit" if explicit else "unreadable", file, default=usual, file_unreadable=True)
    env[READ_MARK] = "1"
    named, drive_id = values.get(DATA_DIR), values.get("OO_DATA_VOLUME_ID")
    recorded = Path(named) if named else None
    base = usual if holds_library(usual) else default(env.get("XDG_DATA_HOME") or values.get("XDG_DATA_HOME"))
    others = tuple(name for name, value in values.items() if env.get(name) != value)
    away = _elsewhere(others, values, base, default)
    if explicit and (recorded is None or not same_folder(explicit, recorded)):
        return Settled("explicit", file, recorded, base, left_aside=others, elsewhere=away, drive_id=drive_id)
    if not explicit and recorded is not None and holds_library(base) and not same_folder(base, recorded):
        return Settled("two-libraries", file, recorded, base, left_aside=others, elsewhere=away, drive_id=drive_id)
    if not explicit and recorded is None and values and holds_library(base):
        return Settled("none", file, None, base, left_aside=others, elsewhere=away)
    taken = tuple(name for name in values if not env.get(name))
    others = tuple(name for name in others if name not in taken and name != DATA_DIR)  # the environment names another
    for name in taken:
        env[name] = values[name]
    return Settled("recorded" if recorded is not None else "none", file, recorded, base, taken=taken, left_aside=others,
                   elsewhere=_elsewhere(others, values, base, default), drive_id=drive_id)


def without_data_location(env: MutableMapping[str, str]) -> dict[str, str]:
    """``env`` for a process that must run on a folder of its own: none of the names that lead to this install's data."""
    return {k: v for k, v in env.items() if k not in NAMES or k == "XDG_DATA_HOME"}


def refusal(settled: Settled) -> str | None:
    """Why a command that erases or changes a library must not go on, or None. English, like the rest of the command line."""
    if settled.state == "unreadable":
        return (f"This install records where its data is in {settled.file}, and that file could not be read exactly, so the data "
                "folder is not known. Correct the file, or name the folder yourself: set OO_DATA_DIR to it and run this again.")
    if settled.state == "two-libraries" and may_hold_library(settled.recorded, settled.drive_id):
        return (f"This install records {settled.recorded} as its data folder (in {settled.file}), and there is also a library in "
                f"the default folder, {settled.default}. The open-omniscience command, and every start on Windows, opens the default one; "
                "scripts/launch.sh and the desktop icon on Linux and macOS open the recorded one. Name the one you mean: set OO_DATA_DIR to its folder "
                "and run this again.")
    return None


def notice(settled: Settled) -> str | None:
    """What a start of the app says when the recorded folder is not the one it uses, or None."""
    if settled.state != "two-libraries":
        return None
    return (f"The library in the default folder, {settled.default}, is the one opened. Another folder, {settled.recorded}, is recorded "
            f"in {settled.file}. To use that one, set OO_DATA_DIR to it before starting the app.")
