"""What a link in the data folder leads to, when that is inside the app folder an uninstall removes (row 1652).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A person can put a link under the name of one of the app's stores (``custody_log.db``, ``law.db``), its keys or its folders, to keep the
real file somewhere else. A wipe removes such a link as a link and never follows it, and an uninstall that keeps the data does not look
at it, so a real file inside the app folder went with that folder. It is now kept in every mode, and named: before the person confirms,
in the answer and in the log. The library itself has rules of its own (``uninstall_library.py``).

Looked at in-process, deleting nothing. Each look is on a thread of its own (row 1603), so a drive that does not answer never holds the
plan. When a link that names a place in the app folder cannot be followed in time, the app folder and its ``.venv`` stay whole.
"""

from __future__ import annotations

import contextlib
import functools
import os
import stat
from pathlib import Path
from typing import Any, NamedTuple

#: A folder somebody filled with links must not start a thread for each: past this many, the threads share the rest.
_ASKERS = 200
#: How many links in a row are followed for their own places.
_HOPS = 40
#: Folders that hold the app's own data and that no wipe takes by their name alone: the library's parts, the backups, the logs.
_ALSO = ("corpus", "backups", "audit")


class Found(NamedTuple):
    """A file or folder of the app's data inside the app folder, reached by a link in a data folder."""

    path: str
    in_venv: bool
    names: list[list]   # [name, device, inode of its folder]: a file, the logs a database has beside it, and the links on the way to it


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _links_in(folder: str) -> list[str]:
    with os.scandir(folder) as entries:
        return sorted(e.path for e in entries if e.is_symlink() or e.is_junction())


def _links(folder: str) -> list[str]:
    """The links among the app's own entries of ``folder``, and one level down in its real folders (``keys``, ``corpus``). The names of
    a folder of its own also where the app shares one: a common name kept once too often costs nothing."""
    from src.safety.data_scope import is_app_owned, owned_spec

    spec = owned_spec()
    try:
        names = [n for n in sorted(os.listdir(folder)) if n in _ALSO or is_app_owned(n, spec=spec)]
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:   # it can be entered, perhaps, and not listed: its files are asked for by name
        names = [*_ALSO, *spec["names"]]
    out = []
    for name in names:
        path = os.path.join(folder, name)
        if _is_link(path):
            out.append(path)
        elif os.path.isdir(path):
            with contextlib.suppress(FileNotFoundError, NotADirectoryError):   # gone since; one that cannot be read is said by the caller
                out += _links_in(path)
    return out


def _on_the_way(link: str) -> list[str]:
    """Where each link of a chain that starts at ``link`` is, without ``link`` itself and without the file at the end."""
    out: list[str] = []
    at = link
    while len(out) < _HOPS and _is_link(at):
        to = os.path.join(os.path.dirname(at), os.readlink(at))
        at = os.path.join(os.path.realpath(os.path.dirname(to)), os.path.basename(to))
        if _is_link(at):
            out.append(at)
    return out


def _look(link: str, app: str, venv: str | None, apart: list[str], own: set[str]) -> tuple[Found | None, list[str]]:
    """What ``link`` leads to when it is inside ``app``, and the links in it when it is a folder, wherever it is. Runs on a thread of its
    own: everything about the place is asked for here, so nobody waits for its drive later."""
    from src.safety.uninstall import _inside
    from src.safety.uninstall_library import SIDES, _ident

    real = os.path.realpath(link)
    try:
        folder = stat.S_ISDIR(os.lstat(real).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return None, []   # nothing is there to keep
    inner = _links_in(real) if folder else []
    if real in own or not _inside(real, app) or any(_inside(real, f) for f in apart):
        return None, inner
    hops = _on_the_way(link)
    at = _ident(os.path.dirname(real))
    names = [] if folder else [[os.path.basename(real) + side, *at] for side in ("", *SIDES)]
    names += [[os.path.basename(hop), *_ident(os.path.dirname(hop))] for hop in hops]
    return Found(real, bool(venv and any(_inside(p, venv) for p in (real, *map(os.path.dirname, hops)))), names), inner


def _by_name(link: str) -> str:
    """Where ``link`` says it leads, read from the link alone."""
    try:
        return os.path.normpath(os.path.join(os.path.realpath(os.path.dirname(link)), os.readlink(link)))
    except OSError:
        return ""


def linked_into(app: str, venv: str | None, folders: list[str], *, apart: list[str], library: str | None) -> list[Found] | None:
    """What a link in one of ``folders`` leads to inside ``app``, and a link in a folder such a link leads to. None when that cannot be
    told: one of ``folders`` could not be read in time, a link was never looked at, or one that names a place inside ``app`` could not be
    followed; the caller then keeps ``app`` and ``venv`` whole. Left out: ``library`` with its logs, which has rules of its own, and what
    lies in one of ``apart``, the folders this uninstall keeps, or wipes, with everything in them."""
    from src.safety.crypto_erase import _all_in_time
    from src.safety.data_scope import data_folder_stems, kept_copies
    from src.safety.uninstall import _inside
    from src.safety.uninstall_library import SIDES, _named_under

    listed = _all_in_time([functools.partial(_links, f) for f in folders])
    if any(got is None for got in listed):
        return None
    apart = [f for f in apart if not _inside(app, f)]
    own = {library + side for side in ("", *SIDES)} if library else set()
    links = list(dict.fromkeys(link for got in listed for link in got))
    for folder in folders:   # two folders down: a copy migrate-countries kept that is itself a link (row 1623 names it by where it leads)
        copies, unseen = kept_copies(Path(folder), data_folder_stems())
        if any(not _is_link(place) for place in unseen):
            return None
        links += [link for c in copies if _is_link(link := os.path.join(folder, *c.name.split("/"))) and link not in links]
    found: dict[str, Found] = {}
    for _level in range(2):   # the links of the data folder, then those in the folders they lead to
        answers = _followed(links, functools.partial(_look, app=app, venv=venv, apart=apart, own=own), _all_in_time)
        if answers is None:
            return None
        further: list[str] = []
        for link in links:
            if link not in answers:   # it did not answer, or cannot be read: only its own words tell where it leads
                if any(_named_under(_by_name(link), a) for a in (app, os.path.abspath(app))):
                    return None
                continue
            one, inner = answers[link]
            further += inner
            if one is not None:
                first = found.get(one.path)
                found[one.path] = one if first is None else first._replace(
                    in_venv=first.in_venv or one.in_venv, names=first.names + [n for n in one.names if n not in first.names])
        links = [link for link in dict.fromkeys(further) if link not in answers]
    return list(found.values())


def _followed(links: list[str], look: Any, all_in_time: Any) -> dict[str, tuple[Found | None, list[str]]] | None:
    """``look`` of each of ``links``, those that answered; None when one was never asked, because the one before it on its thread did not
    answer."""
    asked: set[str] = set()
    answers: dict[str, tuple[Found | None, list[str]]] = {}

    def ask(mine: list[str]) -> None:
        for link in mine:
            asked.add(link)
            with contextlib.suppress(OSError, ValueError):
                answers[link] = look(link)

    all_in_time([functools.partial(ask, links[i::_ASKERS]) for i in range(min(_ASKERS, len(links)))])
    got = dict(answers)   # a thread left behind may still write to the other
    return got if len(asked) == len(links) else None
