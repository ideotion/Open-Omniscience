"""
Large-data "Copy to a folder/drive" backup (brief §2.A; maintainer 2026-06-21).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The signed oo-backup-2 artifact is in-memory + 2 GiB-capped + browser-delivered, so it
PHYSICALLY cannot carry the big public re-downloadable blobs: Wikipedia dumps (enwiki
~20 GB), OSM maps (planet ~72 GB) and the Ollama model store. The maintainer chose a
SERVER-SIDE "copy to a folder/drive": the app STREAMS those files (never the browser),
file-by-file, into a destination DIRECTORY the user picks (e.g. an external drive
mounted on the machine), with a manifest + dedup so a second run re-copies nothing
unchanged, and restores them BACK ADDITIVELY: a restore adds files and never overwrites or
removes a file that is there. The one removal a restore makes (row 731, R950) is of old
temporary files of the app's own ``.oopart`` ending in the folders it copies into.

Design decisions (binding):
  * These blobs are PUBLIC + re-downloadable ⇒ copied AS-IS, NOT whole-file encrypted —
    that is what makes 100 GB feasible. The encrypted CORPUS backup (oo-backup-2) is
    unchanged and stays the private-data path.
  * DEDUP: models live in Ollama's content-addressed store (``blobs/sha256-<hex>``), so a
    blob's NAME *is* its sha256 — presence ⇒ identical, skip is inherent + safe. Wiki
    dumps + OSM extracts are immutable (date/region-named), so name+size is the honest,
    practical dedup (re-hashing tens of GB every run would defeat the point).
  * NEVER overwrite a DIFFERING local file on restore (skip-if-present), so a restore can
    never clobber a dump/blob the user already has.
  * SKIP non-``done`` downloads (a partial file must never ride into a backup) — the
    caller passes only completed files (read from the download managers' own state).
  * Copies are ATOMIC (temp + rename), so a paused mid-file copy never leaves a corrupt
    destination file. Each copy has its own ``<name>.<random>.oopart`` temp and removes only
    that one; a temp left by a killed run is never in a backup and never restored.

Pure filesystem (no network); the caller decides WHEN + drives pause via ``should_stop``
and progress via ``progress_cb``. The pausable task-manager job + endpoints wrap this.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import unicodedata
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, NamedTuple

from src.backup.bounded_hash import LongerThanListed, sha256_read
from src.backup.hf_layout import (
    HF_CHANGED_AFTER_PLACING,
    HF_CORRUPT,
    HF_LAYOUT,
    HF_NOT_READ_BACK,
    HF_NOT_RESTORED,
    HF_NOT_YET_VERIFIED,
    HF_REFUSED_BINARY,
    HF_REFUSED_NAME,
    HF_REFUSED_UNREAD,
    hf_file_refusal,
    hf_live_rel,
    hf_member_allowed,
    record_hf_left_out,
)
from src.backup.links import is_link, is_link_stat, link_on_the_way, stays_inside
from src.backup.manifest_file import read_manifest_json
from src.backup.member_shapes import member_shape_ok
from src.backup.regular_file import (
    NotARegularFile,
    adopt_fd,
    create_new,
    open_regular,
    open_regular_fd,
)
from src.backup.windows_names import name_unsafe_here
from src.monitoring import sentence
from src.monitoring.secret_scrub import log_failure, record_text
from src.shared_text import said
from src.utils.drive_flush import drive_flush
from src.utils.unique_json import REPEATED_FIELD, RepeatedFieldError, gives_a_field_twice

MANIFEST_NAME = "oo-folder-backup.json"
BACKUP_SCHEMA = "oo-folder-backup-1"
_CATEGORIES = ("wiki_dumps", "osm_regions", "models", "hf_models")
_COPY_BUF = 4 * 1024 * 1024  # 4 MiB streaming buffer
_PART_SUFFIX = ".oopart"  # in-progress temp; cleaned + never backed up
#: A recorded checksum is 64 hex characters or it is not one. Manifest values are
#: untrusted external-drive input, so a malformed one is DISCARDED (unverifiable),
#: never compared against and never reported as a match.
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #
class OneFolder:
    """A folder as it was when it was listed. Its handle stays open for as long as something of the listing is kept, so that its number
    stays the same (some drives make up a new one for a folder that nothing holds) and another folder in its place is not taken for it."""

    def __init__(self, path: Path, top: str = "hub") -> None:
        self.path = path
        self.top = (top,) if top else ()  # the folder that stands for it in a backup's names
        self.names: dict[str, list[tuple[str, str]]] = {}  # Ollama's files: the models each belongs to, and each model's own entry
        self.fd: int | None = os.open(_real(path), _WAY) if _FD_RELATIVE else None
        if self.fd is not None:
            weakref.finalize(self, os.close, self.fd)
        self.ident = _ident(os.stat(_real(path)) if self.fd is None else os.fstat(self.fd))

    def still(self) -> None:
        """``OSError`` when the folder is gone or another one is in its place (a drive that dropped out): the backup stops there and can
        be started again, it does not go on without the files."""
        if _ident(os.stat(_real(self.path))) != self.ident:
            raise OSError(errno.ESTALE, "the folder of the models changed while the backup ran")


#: How a folder on the way to a file is opened: through no link, and where the system can, without the right to list it.
_WAY = getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _ident(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


@dataclass
class BackupItem:
    """One file to copy: a category root + a relative path under it + the source file."""

    category: str  # wiki_dumps | osm_regions | models | hf_models
    rel: str  # POSIX path under <dest>/<category>/
    src: Path
    size: int
    within: OneFolder | None = None  # the folder its file must lie in when it is opened (:func:`_open_within`)

    def to_dict(self, *, sha256: str | None = None) -> dict:
        """The manifest entry. ``sha256`` is OMITTED when unknown rather than written as
        an empty string: "not hashed" and "hashed to nothing" are different facts, and a
        reader that cannot tell them apart reports an unverifiable file as verified."""
        d = {"category": self.category, "rel": self.rel, "size": self.size}
        if sha256:
            d["sha256"] = sha256
        return d


def human_bytes(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{f:.1f} TB"


def free_bytes(path: Path) -> int:
    """Free bytes on the filesystem holding ``path`` (or its nearest existing parent)."""
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return 0


def validate_dest(dest: str | os.PathLike) -> Path:
    """Resolve + validate a destination directory: it must be an existing, writable
    directory (or a creatable one). Raises ValueError with an actionable message."""
    if not str(dest).strip():
        raise ValueError("Choose a destination folder (e.g. an external drive's mount path).")
    p = Path(dest).expanduser()
    try:
        p = p.resolve()
    except OSError:
        pass
    if p.exists():
        if not p.is_dir():
            raise ValueError(sentence.said("{p} exists but is not a folder.", p=p))
        if not os.access(p, os.W_OK):
            raise ValueError(sentence.said("{p} is not writable. Pick a folder you can write to.", p=p))
        return p
    parent = p.parent
    if not parent.exists() or not os.access(parent, os.W_OK):
        raise ValueError(sentence.said("Cannot create {p} — its parent folder is missing or not writable.", p=p))
    return p


# --------------------------------------------------------------------------- #
# Collecting what to back up
# --------------------------------------------------------------------------- #
def collect_dir_items(root: Path, category: str, done_files: Iterable[Path] | None) -> list[BackupItem]:
    """Items for a category directory (wiki_dumps / osm_regions).

    ``done_files`` is the set of COMPLETED files (the caller reads the download
    managers' state — a download writes resumably into its dest, so there is no
    on-disk partial marker; only the manager knows what is finished). When
    ``done_files`` is None every regular file under ``root`` is taken (used in
    tests / when no manager state is available); a ``*.oopart`` temp is never
    included."""
    if not root.is_dir():
        return []
    done = {Path(f).resolve() for f in done_files} if done_files is not None else None
    out: list[BackupItem] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.endswith(_PART_SUFFIX):
            continue
        if done is not None and p.resolve() not in done:
            continue
        out.append(BackupItem(category, p.relative_to(root).as_posix(), p, p.stat().st_size))
    return out


def _done_download_files(get_mgr: Callable[[], object]) -> list[Path]:
    """Completed (status='done') file paths from a download manager. A download writes
    resumably into its dest, so ONLY the manager knows what is finished — never a
    filename heuristic. Best-effort: a manager hiccup yields no files, never raises."""
    try:
        mgr = get_mgr()
        return [
            Path(e["dest"])
            for e in mgr.list()  # type: ignore[attr-defined]
            if e.get("status") == "done" and e.get("dest")
        ]
    except Exception:
        return []


def collect_items(
    *,
    include_wiki: bool = True,
    include_osm: bool = True,
    include_models: bool = True,
    include_hf: bool = True,
    left_out: list[dict] | None = None,
) -> list[BackupItem]:
    """The completed wiki dumps + OSM extracts + local model weights eligible for a
    folder backup. Wiki/OSM come from their download managers' DONE state (partials
    skipped). Model weights come from BOTH stores — Ollama's and the Hugging Face cache
    vLLM serves from — because "my models" means the ones this machine can run, not the
    ones one backend happens to keep. ``left_out`` receives what is there and is not taken."""
    from src.paths import data_dir

    items: list[BackupItem] = []
    if include_wiki:
        from src.wiki.dumps import get_manager as _wiki_mgr

        items += collect_dir_items(
            data_dir() / "wiki_dumps", "wiki_dumps", _done_download_files(_wiki_mgr)
        )
    if include_osm:
        from src.geo.osm_downloads import get_manager as _osm_mgr

        items += collect_dir_items(
            data_dir() / "osm_regions", "osm_regions", _done_download_files(_osm_mgr)
        )
    if include_models:
        items += collect_model_items(left_out=left_out)
    if include_hf:
        items += collect_hf_model_items(left_out=left_out)
    return items


def needed_bytes(dest_root: str | os.PathLike, items: list[BackupItem]) -> int:
    """Bytes that WOULD be copied (items not already present at the same size) — the
    free-disk preflight figure. Cheap (a stat per item, no hashing)."""
    root = Path(dest_root)
    total = 0
    for it in items:
        dst = root / it.category / it.rel
        try:
            if dst.exists() and dst.stat().st_size == it.size:
                continue
        except OSError:
            pass
        total += it.size
    return total


def collect_model_items(store: Path | None = None, *, left_out: list[dict] | None = None) -> list[BackupItem]:
    """Items for the Ollama model store: every model's manifest + its referenced blobs,
    DEDUPED by blob filename (= by sha256). Reuses the models-backup enumerator. A model's entry
    under ``manifests-v2`` is a link in Ollama's store and a plain file in the backup, which Ollama
    reads the same. What is NOT taken is counted by ``ollama_models.left_out``.

    ONLY WHAT LIES IN THE STORE IS TAKEN: a model with a file whose link leads out of it, or to nothing, goes to ``left_out``."""
    from src.backup.ollama_models import TREES, _ref_of, default_store, list_models

    store = store or default_store()
    if not store.is_dir():
        return []
    items: dict[str, BackupItem] = {}
    said = left_out if left_out is not None else []

    def why_not(p: Path) -> str | None:
        """Why the file ``p`` is not taken; a file that is simply not there is ``ollama_models.left_out``'s."""
        why = _leads_out(store, p)
        try:
            return why if why is None or why == "outside" or is_link(p) or is_link(p.parent) else None
        except OSError:
            return why

    try:
        folder = OneFolder(store, top="")
    except OSError:
        if not _process_can_open():
            raise
        return []
    listed = list_models(store)
    for m in (m for m in listed if not m.shadowed):
        rel = m.path_rel
        if (there := _listed(folder, rel, store / rel)) != rel:  # listed through a link: its name may come from another folder
            if (entry := _left_out("models", there, _leads_out(store, store / there) or "missing", there)) not in said[-1:]:
                said.append(entry)
            continue
        mf = store / Path(rel)
        if why := next((w for p in (mf, *(store / "blobs" / fn for fn in m.blobs)) if (w := why_not(p))), None):
            said.append(_left_out("models", m.ref, why, rel))
            continue
        for member in (rel, *(f"blobs/{fn}" for fn in m.blobs)):
            folder.names.setdefault(member, []).append((m.ref, rel))
        if mf.is_file():
            items[rel] = BackupItem("models", rel, mf, mf.stat().st_size, within=folder)
        for fn in m.blobs:  # content-addressed: dedup by filename
            bp = store / "blobs" / fn
            if bp.is_file():
                rel = f"blobs/{fn}"
                items[rel] = BackupItem("models", rel, bp, bp.stat().st_size, within=folder)
    # What Ollama would list and list_models does not: an entry, or a folder of entries, behind a link that leads out or to nothing.
    # A second entry of a model that is taken, a link to nothing, takes nothing from it.
    def linked(p: Path) -> bool:
        try:
            return is_link(p)
        except OSError:
            return False  # in a folder this app may not enter, which ollama_models.left_out says

    known = {m.path_rel for m in listed} | {e["rel"] for e in said}
    whole = {m.ref for m in listed if m.path_rel in items and not m.missing}
    for tree in TREES:
        for p in (store / tree, *(() if linked(store / tree) else _files_below(store / tree, lambda closed: None))):
            rel = p.relative_to(store).as_posix()
            if rel not in known and linked(p) and (why := _leads_out(store, p)) and _there(folder, rel) == rel:
                parts = PurePosixPath(rel).parts[1:]
                ref = _ref_of(parts) if len(parts) == 4 else rel
                if why != "missing" or ref not in whole:
                    said.append(_left_out("models", ref, why, rel))
    return list(items.values())


class _ModelNames:
    """What a restore must know of the names a store ALREADY held when it began. Listed once, at its first model."""

    def __init__(self) -> None:
        self._by_store: dict[Path, tuple[dict[tuple[str, ...], set[str]], set[str]]] = {}

    def held(self, store: Path, rel: str) -> str | None:
        """Why a backup's entry for a model is not placed, or None: ``"taken"`` when the store names that model already, here or
        in another place (its other manifests folder, Ollama's other public host, other letters' case), ``"closed"`` when it
        may, in a folder this app may not look into. Placed beside it, the backup's entry could be opened in its place.
        Asked before anything else looks at the entry's place, which would fail in such a folder."""
        from src.backup.ollama_models import names_a_model, other_places, places_by_name

        if rel.startswith("blobs/") or not member_shape_ok("models", rel):
            return None
        if store not in self._by_store:
            listed = places_by_name(store)
            self._by_store[store] = (listed, set().union(*listed.values()))
        names, places = self._by_store[store]
        if rel in places:
            return "taken"
        try:
            os.lstat(store / rel)
            return "taken"  # in a folder that may be entered and not listed, or placed since
        except PermissionError:
            return "closed"
        except OSError:
            pass  # not there
        there = other_places(names, rel)
        if any(names_a_model(p) for p in there):
            return "taken"
        return "closed" if there else None


#: Files huggingface_hub leaves behind mid-download or for locking. Never model data.
_HF_SKIP_SUFFIXES = (".incomplete", ".lock", _PART_SUFFIX)


def _real(path: Path) -> Path:
    """``path`` with every link followed; ``OSError`` when it cannot be followed to its end."""
    try:
        return Path(os.path.realpath(path, strict=True))
    except OSError:
        if os.name != "nt" or not os.path.exists(path):
            raise
        return Path(os.path.realpath(path))  # a drive whose final paths Windows cannot give (some RAM disks)


def _where_within(root: Path, path: Path) -> PurePosixPath | None:
    """Where ``path`` lies in the folder ``root`` once every link is followed, or ``None`` when it leads out of it. ``OSError`` when
    it cannot be followed to its end."""
    top, real = _real(root), _real(path)
    return PurePosixPath(real.relative_to(top).as_posix()) if real.is_relative_to(top) else None


def _way_in(base: int, parts: tuple[str, ...]) -> int:
    """A handle of the folder ``parts`` below ``base``, opened one name at a time and through no link. ``SourceChanged`` when a name on
    the way is not such a folder; any other ``OSError`` only when this process has no handle left."""
    fd = os.dup(base)
    try:
        for part in parts:
            try:
                below = os.open(part, _WAY, dir_fd=fd)
            except OSError:
                if not _process_can_open():
                    raise
                raise SourceChanged("a folder on the way changed after it was looked at") from None
            os.close(fd)
            fd = below
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_from(folder: int | None, at: Path) -> BinaryIO:
    """The regular file ``at``, by its name in ``folder`` where folders have handles, open for reading and never through a link. It is
    looked at before it is opened, where the system can (``O_PATH``) by a handle that leads to that very file: closing a file that was
    opened drops this process's locks on it, and it may be a second name of the library (R789, ``connect.held_from``).
    LIMIT: on Linux without ``/proc`` no file can be opened this way, and each is named as not taken."""
    from src.database.connect import held_again, held_from, room_for_a_reader

    no_link = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    name = at if folder is None else at.name
    seen = os.open(name, os.O_PATH | no_link, dir_fd=folder) if folder is not None and hasattr(os, "O_PATH") else None
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False) if seen is None else os.fstat(seen)
        if not stat.S_ISREG(st.st_mode):
            raise SourceChanged("the file changed after it was looked at")
        if (own := held_again(st)) is not None:
            return own
        if st.st_nlink != 1:
            room_for_a_reader()
        # Through /proc it is the very file, and without O_NOFOLLOW, which the descriptors that are kept do not have.
        fd = os.open(name, flags | no_link, dir_fd=folder) if seen is None else os.open(f"/proc/self/fd/{seen}", flags)
    finally:
        if seen is not None:
            os.close(seen)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise SourceChanged("the file changed after it was looked at")
    return held_from(fd, at)


def _open_within(root: OneFolder, path: Path) -> BinaryIO:
    """Open the file ``path`` leads to, only if it lies in the folder ``root``: found first, then opened from that folder's handle one
    name at a time and through no link, so what is read lies in the folder that was listed. Closing what is returned never drops a lock
    this process holds on the file, which may be a second name of the library (R789). LIMIT: without handles for folders (Windows)
    the file is opened by its path, then judged again."""
    root.still()
    try:
        rel = _where_within(root.path, path)
    except (OSError, RuntimeError):
        rel = None
    if rel is None or not rel.name:
        raise SourceChanged("the file is not in its folder")
    folder = None if root.fd is None else _way_in(root.fd, rel.parent.parts)
    try:
        own = _open_from(folder, _real(root.path) / rel)
    except SourceChanged:
        raise
    except OSError:
        if not _process_can_open():
            raise
        raise SourceChanged("the file cannot be opened, or became a link after it was looked at") from None
    finally:
        if folder is not None:
            os.close(folder)
    try:
        if folder is None:
            root.still()
            if _where_within(root.path, path) != rel or not _same_file(os.fstat(own.fileno()), os.stat(_real(root.path) / rel)):
                raise SourceChanged("the file changed after it was looked at")
    except BaseException:
        own.close()
        raise
    return own


def _leads_out(root: Path, path: Path) -> str | None:
    """Why a backup does not take ``path``, or ``None``: what it leads to is ``"outside"`` the folder ``root``, or ``"missing"``."""
    try:
        return None if _where_within(root, path) is not None else "outside"
    except (OSError, RuntimeError, ValueError):
        return "missing"


def _there(root: OneFolder, rel: str) -> str:
    """``rel`` (its place in the backup) as far as it is really in the folder ``root``, looked at by handle: a name listed while a folder on the way
    was exchanged may come from another folder, and is not written anywhere."""
    root.still()
    parts = PurePosixPath(rel).parts[len(root.top):]
    for n in range(len(parts), 0, -1):
        if root.fd is None:
            if n == 1 or not _leads_out(root.path, root.path.joinpath(*parts[: n - 1])):
                return "/".join((*root.top, *parts[:n]))
            continue
        try:
            folder = _way_in(root.fd, parts[: n - 1])
        except SourceChanged:
            continue
        try:
            os.lstat(parts[n - 1], dir_fd=folder)
            return "/".join((*root.top, *parts[:n]))
        except OSError:
            continue
        finally:
            os.close(folder)
    return "/".join(root.top) or "."


def _listed(root: OneFolder, rel: str, path: Path) -> str:
    """:func:`_there`; ``rel`` whole also where a folder link leads to another folder of ``root`` and the name is there."""
    if (there := _there(root, rel)) == rel:
        return rel
    try:
        at = _where_within(root.path, path.parent)
    except (OSError, RuntimeError):
        return there
    if at is None:
        return there
    real = PurePosixPath(*root.top, at, path.name).as_posix()
    return rel if _there(root, real) == real else there


def not_taken_now(root: OneFolder, rel: str, path: Path) -> list[dict]:
    """What a backup says of a listed file that is not in its folder any more when it is to be copied."""
    why = _leads_out(root.path, path)
    if rel in root.names:
        return [_left_out("models", ref, why, own) for ref, own in root.names[rel]]
    return [_hf_left_out(_listed(root, rel, path), why)]


def add_left_out(said: list[dict], entries: list[dict]) -> None:
    """Add ``entries`` to ``said``, without what the last file said already."""
    said += [e for e in entries if e not in said[-2 * len(entries):]]


def _hf_left_out(rel: str, why: str | None) -> dict:
    """What a backup says of a file or folder of the Hugging Face cache it did not take. ``rel``: its place in the backup; ``why``:
    :func:`_leads_out`, or ``None`` for a file that is there and could not be opened."""
    repo, _, rest = rel.removeprefix("hub/").partition("/")
    name = f"{repo.removeprefix('models--').replace('--', '/', 1)}{': ' if rest else ''}{rest.rpartition('/')[2]}"
    return _left_out("hf_models", name, why, rel)


def _left_out(category: str, name: str, why: str | None, rel: str) -> dict:
    name, rel = ("".join(c if c.isprintable() else "\ufffd" for c in text) for text in (name, rel))
    return {"category": category, "name": name, "why": why or "read-failed", "rel": rel}


def _files_below(root: Path, closed: Callable[[Path], None]) -> list[Path]:
    """Every name below ``root``, through no link, in order. A folder that cannot be listed goes to ``closed``."""
    found: list[Path] = []
    for at, dirs, files in os.walk(root, onerror=lambda refused: closed(Path(refused.filename))):
        found += [Path(at, n) for n in (*dirs, *files)]
    return sorted(found)


def collect_hf_model_items(home: Path | None = None, *, left_out: list[dict] | None = None) -> list[BackupItem]:
    """Items for the Hugging Face weights cache — the models vLLM serves.

    THE GAP THIS CLOSES (field report 2026-08-11: "vLLM models were not saved, only
    ollama models"). The ``models`` category above enumerates the OLLAMA store and
    nothing else, so on a machine that serves with vLLM the large-data backup carried
    no weights at all — and said "Backup complete", because from its own point of view
    it had copied everything it knew about. Same shape as the 2026-08-11 lesson one
    store over: an enumerator that does not list a location the app itself writes to
    makes the app blind to its own data.

    WHY THE SNAPSHOT FILES AND NOT ``blobs/``. An HF repo keeps its bytes once, in
    ``blobs/<sha>``, and ``snapshots/<rev>/<name>`` is a SYMLINK to it. Backing up both
    would store every multi-GB weight file TWICE, because :func:`_atomic_copy` opens its
    source and therefore follows the link. Backing up ``blobs/`` alone would restore
    bytes nothing can find. So the snapshot entries are copied (resolving the link) and
    ``blobs/`` is skipped: one copy, and the restored tree is a cache of plain files —
    which is exactly the layout ``huggingface_hub`` itself produces where symlinks are
    unavailable, not one invented here.

    THAT CHOICE IS ALSO WHAT KEEPS THE RESTORE SAFE. :func:`restore_folder_backup`
    REFUSES symlinks outright — a 2026-07-25 fix for a live-reproduced arbitrary-file
    copy out of an editable backup folder — so storing links and recreating them would
    have meant reopening that hole for the convenience of a cache layout. Nothing here
    writes a link, and nothing on the way back reads one.

    HONEST LIMIT: two revisions of one repo that share a blob are stored once per
    revision. A cache normally holds one revision per model, and the alternative costs
    the symlink guard, so the duplication is accepted rather than hidden.

    ONLY WHAT LIES IN THE CACHE FOLDER IS TAKEN: a file or folder whose link leads out of it, or to nothing, goes to ``left_out``,
    and so does one that cannot be opened.
    """
    from src.llm.model_store import hf_hub_cache

    # R784: the hub cache folder ITSELF (HF_HUB_CACHE when set, whatever it is named). The old
    # ``hf_home() / "hub"`` named the PARENT of HF_HUB_CACHE plus "hub": a cache folder named
    # anything else was never backed up. ``home`` (tests, callers with their own home) keeps HF's
    # own layout below it. The backup still writes it as ``hub/...``: that folder name is the
    # cache folder, recorded in the manifest as ``hf_layout``.
    hub = home / "hub" if home is not None else hf_hub_cache()
    if not hub.is_dir():
        return []
    items: list[BackupItem] = []
    said = left_out if left_out is not None else []

    def name(p: Path, why: str | None) -> None:
        entry = _hf_left_out(_listed(cache, f"hub/{p.relative_to(hub).as_posix()}", p), why)
        if entry not in said[-1:]:
            said.append(entry)

    def taken(p: Path) -> bool:
        """Whether ``p`` lies in the cache; if not, it is named."""
        if (why := _leads_out(hub, p)) is not None:
            name(p, why)
        return why is None

    def usable(folder: Path) -> bool:
        """Whether ``folder`` is there and in the cache; one that is not in it, or cannot be looked at, is named."""
        try:
            return (not is_link(folder) or taken(folder)) and folder.is_dir()
        except OSError:
            name(folder, None)
            return False

    try:
        cache = OneFolder(hub)
        repos = sorted(d for d in hub.iterdir() if d.name.startswith("models--"))
    except OSError:
        if not _process_can_open():
            raise
        return []
    for repo in repos:
        if not usable(repo):
            continue
        # refs/ names which revision is current -- tiny, real files, and without them a
        # restored cache has weights that nothing resolves to.
        for sub in ("refs", "snapshots"):
            root = repo / sub
            if not usable(root):
                continue
            for p in _files_below(root, lambda closed: name(closed, None)):
                if p.name.endswith(_HF_SKIP_SUFFIXES):
                    continue
                try:
                    if (is_link(p) or p.is_file()) and not taken(p):
                        continue
                    if not p.is_file():
                        if not p.is_dir():
                            name(p, "missing")  # gone since it was listed, or no file (a pipe)
                        continue
                    size = p.stat().st_size  # the TARGET's size, which is what gets copied
                except OSError:
                    name(p, None)
                    continue
                rel = f"hub/{p.relative_to(hub).as_posix()}"
                if _listed(cache, rel, p) != rel:
                    name(p, "missing")
                    continue
                items.append(BackupItem("hf_models", rel, p, size, within=cache))
    return items


# --------------------------------------------------------------------------- #
# Copy + restore (atomic, idempotent, skip-if-present)
# --------------------------------------------------------------------------- #
def _write_manifest_atomically(path: Path, text: str) -> None:
    """Write the folder backup's manifest through a temp file, fsync and rename (audit recheck P5).

    Written in place, a crash mid-write left the folder backup with no readable manifest, and
    the previous one already gone; now a reader sees the old manifest or the new one, whole."""
    import secrets

    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}{_PART_SUFFIX}")
    try:
        with create_new(tmp) as fh:  # never through a link at the temporary name (row 313)
            fh.write(text.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
            drive_flush(fh.fileno())  # row 1074: on macOS, the drive's own cache too
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:  # the rename itself is durable only once its directory is (POSIX; not available on Windows)
        fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
        drive_flush(fd)  # row 1074: on macOS, the drive's own cache too
    except OSError:
        pass
    finally:
        os.close(fd)


def _restore_copy(src: Path, dst: Path, *, name_root: Path, **kw: Any) -> bool:
    """:func:`_atomic_copy` for a restore. A failure anywhere in the copy, its folders included, that says the
    destination's NAME cannot exist on this system (:func:`_is_name_error`, judged against the live folder ``name_root``'s
    drive) raises :class:`NameUnusable`, a fixed class that carries nothing of the failure, so the caller gives up that one
    member; the source refusals and any other failure (a full disk) are raised as they were."""
    try:
        return _atomic_copy(src, dst, **kw)
    except (SourceChanged, SourceUnreadable):
        raise
    except OSError as exc:
        if not _is_name_error(exc.errno, getattr(exc, "winerror", None), name_root, temp_create=isinstance(exc, _TempCreateRefused)):
            raise
        raise NameUnusable() from None


def _atomic_copy(
    src: Path,
    dst: Path,
    *,
    should_stop: Callable[[], bool] | None = None,
    digest: "hashlib._Hash | None" = None,
    nofollow_src: bool = False,
    expect: os.stat_result | None = None,
    opener: Callable[[], int | BinaryIO] | None = None,
    accept: Callable[[Path], str | None] | None = None,
    want_digest: str | None = None,
    no_replace: bool = False,
    made_dirs: list[Path] | None = None,
) -> bool:
    """Stream ``src`` to ``dst`` via a temp file + rename (so a paused copy never leaves
    a corrupt destination). Returns True if it completed, False if ``should_stop`` fired
    mid-copy (the temp is removed). Never partially overwrites an existing ``dst``.

    ``digest`` is updated with every byte written. Hashing HERE is what makes recorded
    checksums affordable at a hundred gigabytes: the bytes are already in the buffer, so
    the copy that has to happen anyway pays for the integrity value -- as against a
    separate pass, which would double the read and is exactly the cost this module's own
    design notes give as the reason wiki dumps and OSM extracts had no checksum at all.
    A stopped copy leaves the digest partial; the caller discards it with the temp.

    ``accept`` (row 607) looks at the finished temp file before it takes ``dst``'s name: a reason back means the
    copy is removed and :class:`RefusedFormat` raised, so the refused bytes never appear under the live name.

    ``want_digest`` is the sha256 the backup recorded: the finished temp file whose bytes do not hash to it is removed
    and :class:`CopyMismatch` raised, so a member that does not match never appears under the live name.

    ``no_replace`` (a restore) places the file only where nothing is at ``dst`` (:func:`_place_new`): a file that
    appeared there during the copy is never overwritten, the temp is removed and :class:`AlreadyPresent` raised. The
    backup side keeps the replacing rename: a re-copy there replaces its own older copy on purpose.

    ``made_dirs`` receives the folders this call created for ``dst`` (deepest last), so a caller that gives the member
    up can remove them again while they are empty (:func:`_remove_made_dirs`)."""
    if made_dirs is not None:
        up = dst.parent
        while not os.path.lexists(up) and up != up.parent:
            made_dirs.insert(0, up)
            up = up.parent
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Each copy uses its own temporary file, ``<name>.<random>.oopart`` (the shape of ``regular_file.replace_with``),
    # CREATED (never opened if it is there, never through a link: R779) and removed only by the copy that made it. A
    # name already there is never removed: it may be another copy's.
    tmp = _temp_for(dst)
    made = False
    binary = getattr(os, "O_BINARY", 0)
    try:
        # A restore reads from an untrusted folder: where the system can, the source is opened without
        # following a link, so a member swapped for one after it was checked is refused, not read.
        try:
            # O_NONBLOCK too: a member swapped for a named pipe would otherwise block this open for
            # ever, before the fstat below could refuse it. It changes nothing for a regular file.
            guard = (getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)) if nofollow_src else 0
            # R783: where the system can, the caller hands an opener that walks to the file by folder
            # handle (``_open_member_fd``); it raises the refusals itself.
            source = opener() if opener is not None else os.open(src, os.O_RDONLY | binary | guard)
        except (SourceChanged, SourceUnreadable):
            raise
        except OSError as exc:
            if nofollow_src and _now_a_link(src):  # the name is now a link: refused, never read
                raise SourceChanged("the file became a link after it was checked") from None
            if not nofollow_src or not _process_can_open():
                raise  # a backup's own copy, or the whole process out of files or memory: stop, as before
            # R778: the SOURCE could not be opened. Raised as one of the fixed classes below, so the
            # restore counts it as not read and goes on; the system's own words are never kept.
            raise _unread_of(type(exc)) from None
        with os.fdopen(source, "rb") if isinstance(source, int) else source as r:
            if expect is not None:
                # The file opened must be the one that was checked: a regular file with the same
                # device and inode. This also catches a FOLDER on the way swapped for a link, which
                # O_NOFOLLOW alone does not (it only guards the last name).
                try:
                    got = os.fstat(r.fileno())
                except OSError as exc:
                    if not _process_can_open():
                        raise
                    raise _unread_of(type(exc)) from None
                if not stat.S_ISREG(got.st_mode) or not (_same_file(got, expect) or _same_file_again(got, expect, Path(src))):
                    raise SourceChanged("the file changed after it was checked")
                if nofollow_src and hasattr(os, "set_blocking"):
                    # Opened with O_NONBLOCK so a pipe could not hang the open; a regular file is read
                    # blocking, so a file system that honours the flag can never end a read early (an
                    # empty read is taken as the end of the file).
                    try:
                        os.set_blocking(r.fileno(), True)
                    except OSError:
                        pass
            for attempt in range(_TEMP_TRIES):
                try:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | binary, 0o666)
                    break
                except FileExistsError:
                    # another file has this copy's temporary name: never touched, a new random name is drawn
                    if attempt + 1 == _TEMP_TRIES:
                        raise TempNameTaken() from None
                    tmp = _temp_for(dst)
                except OSError as exc:
                    num, code = exc.errno, getattr(exc, "winerror", None)
                    if not _crt_errno_only() or code is not None or num not in _NAME_CRT_ERRNOS_NT:
                        raise
                    # row 776: the create's own failure, marked so the restore alone may read it as a name (never a write's);
                    # it keeps the errno only, never the system's words or the file name
                    raise _TempCreateRefused(num) from None
            made = True
            with os.fdopen(fd, "wb") as w:
                while True:
                    if should_stop is not None and should_stop():
                        w.close()
                        tmp.unlink(missing_ok=True)
                        return False
                    try:
                        chunk = r.read(_COPY_BUF)
                    except OSError as exc:
                        if not nofollow_src or not _process_can_open():
                            raise
                        # R778: a read that fails part-way (a bad sector, a drive pulled) leaves no
                        # partial file: the temp is removed below and the live name never appears.
                        raise _unread_of(type(exc)) from None
                    if not chunk:
                        break
                    w.write(chunk)
                    if digest is not None:
                        digest.update(chunk)
                w.flush()
                os.fsync(w.fileno())
                drive_flush(w.fileno())  # row 1074: on macOS, the drive's own cache too
        if want_digest is not None and (digest is None or digest.hexdigest() != want_digest):
            raise CopyMismatch()  # the temp is removed below; the live name never appears
        if accept is not None:
            why = accept(tmp)
            if why is not None:
                raise RefusedFormat(why)  # the temp is removed below
        if no_replace:
            _place_new(tmp, dst)
        else:
            os.replace(tmp, dst)  # atomic on the same filesystem
        return True
    except BaseException:
        if made:  # only the temporary file this copy created
            tmp.unlink(missing_ok=True)
        raise


#: A file name's limit on the common file systems (255 bytes; Windows counts 255 UTF-16 units, never fewer than the
#: UTF-8 bytes), less the per-copy ending ``.<8 hex>.oopart`` (16 bytes): the longest name prefix a temp file keeps.
_TEMP_PREFIX_MAX = 255 - 16


#: How many random temporary names a copy draws before it gives the member up (each is new; none is ever removed).
_TEMP_TRIES = 4


def _remove_made_dirs(made: list[Path]) -> None:
    """Remove the folders a copy created (``made_dirs``), deepest first, each only while it is empty (``rmdir``, never
    recursive); the first that cannot be removed (it holds something, or another copy is using it) stops the walk."""
    for d in reversed(made):
        try:
            os.rmdir(d)
        except OSError:
            return


def _temp_for(dst: Path) -> Path:
    """This copy's own temp file beside ``dst``: ``<name>.<8 random hex>.oopart``, where ``<name>`` is ``dst``'s name
    cut to at most :data:`_TEMP_PREFIX_MAX` bytes, never inside a multi-byte character, so any name that can exist
    has a temp name that can too."""
    raw = os.fsencode(dst.name)
    if len(raw) > _TEMP_PREFIX_MAX:
        cut = _TEMP_PREFIX_MAX
        while cut > 0 and (raw[cut] & 0xC0) == 0x80:  # the first byte left out continues a character: cut before it
            cut -= 1
        raw = raw[:cut]
    return dst.with_name(f"{os.fsdecode(raw)}.{secrets.token_hex(4)}{_PART_SUFFIX}")


#: errno values with which ``os.link`` says the file system has no hard links (FAT, exFAT, some network and FUSE mounts).
_NO_HARD_LINKS = frozenset({errno.EPERM, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP), errno.ENOSYS})


#: Pauses before the second and third try at removing the temp name after the file took its live name.
_UNLINK_PAUSES = (0.05, 0.1)


def _place_new(tmp: Path, dst: Path) -> None:
    """Give the finished temp file ``dst``'s name only if nothing is there: a file is never overwritten by a restore.

    POSIX: ``os.link`` without following a link (``follow_symlinks=False``; where the platform cannot take that
    argument, a plain ``os.link``, which is the same here since ``tmp`` is this copy's own regular file), refused when
    the name exists; then the temp name is removed (three tries; a temp name that stays is counted with the leftovers).
    Windows: ``os.rename``, refused when the name exists (a folder there answers PermissionError: counted as present
    when something is at the name after the failure). Where ``os.link`` answers one of :data:`_NO_HARD_LINKS`, the name
    is looked at first and the temp then renamed with ``os.replace``: such a file system has no single step that refuses
    an existing name. STATED LIMIT of that fallback: a file that appears at the name between the look and the rename is
    overwritten. A name that is there raises :class:`AlreadyPresent`; the caller removes the temp."""
    if os.name == "nt":
        try:
            os.rename(tmp, dst)
        except FileExistsError:
            raise AlreadyPresent() from None
        except PermissionError:
            if os.path.lexists(dst):
                raise AlreadyPresent() from None
            raise
        return
    try:
        try:
            os.link(tmp, dst, follow_symlinks=False)
        except NotImplementedError:
            os.link(tmp, dst)
    except FileExistsError:
        raise AlreadyPresent() from None
    except OSError as exc:
        if exc.errno not in _NO_HARD_LINKS:
            raise
        if os.path.lexists(dst):
            raise AlreadyPresent() from None
        os.replace(tmp, dst)
        return
    for attempt in range(len(_UNLINK_PAUSES) + 1):
        try:
            os.unlink(tmp)  # the file keeps its live name; only the temp name goes
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt < len(_UNLINK_PAUSES):
                time.sleep(_UNLINK_PAUSES[attempt])


def _sign_folder_manifest(m: dict) -> dict:
    """Ed25519 over the manifest minus its signature — the SAME machinery, key and
    canonicalisation the volume manifest uses (``stream_backup._sign_manifest``), so a
    folder backup and a volume backup written to one destination are signed by one key
    and a reader has one thing to check."""
    from src.backup.stream_backup import _sign_manifest

    return _sign_manifest(m)


def folder_manifest_signature_state(m: dict) -> str:
    """verified | bad-signature | unsigned.

    ``unsigned`` is the honest verdict for a backup written before signing existed, not a
    failure: those manifests are real backups and refusing them would strand data. It is
    reported, never silently upgraded."""
    from src.backup.stream_backup import _manifest_signature_state

    return _manifest_signature_state(m)


def _recorded_digests(root: Path) -> dict[tuple[str, str, int], str]:
    """``(category, rel, size) -> sha256`` from the destination's existing manifest.

    Keyed on the SIZE too: the skip that reuses a checksum is itself a size match, so a
    file whose size differs from the recorded one is not the file that was hashed and its
    old digest must not travel. A missing, damaged or foreign manifest is simply an empty
    map — this is a best-effort carry-forward, never a gate."""
    m = read_manifest_json(root / MANIFEST_NAME)  # a link, a pipe, a huge or deeply nested file: none
    cats = m.get("categories") if isinstance(m, dict) else None
    if not isinstance(cats, dict):
        return {}
    out: dict[tuple[str, str, int], str] = {}
    for c, lst in cats.items():
        if not isinstance(lst, list):
            continue
        for e in lst:
            if not isinstance(e, dict):
                continue
            sha = e.get("sha256")
            rel = e.get("rel")
            try:
                size = int(e.get("size", -1))
            except (TypeError, ValueError):
                continue
            if isinstance(sha, str) and _SHA256_RE.match(sha) and isinstance(rel, str):
                out[(str(c), rel, size)] = sha.lower()
    return out


def folder_manifest_refusal(root: str | os.PathLike) -> str | None:
    """Why a restore from this folder, or another backup into it, is refused whatever else it holds, or ``None`` (row
    1489): its manifest gives a field twice. A missing or unreadable manifest is no refusal: its files restore as before
    and are counted as unverified."""
    try:
        m = read_manifest_json(Path(root) / MANIFEST_NAME, name_repeated=True)
        if isinstance(m, dict) and gives_a_field_twice(m.get("signature")):  # nothing signs the signature's own fields
            raise RepeatedFieldError
    except RepeatedFieldError:
        return sentence.said("the manifest of this folder backup is refused: {why}", why=sentence.judged(REPEATED_FIELD))
    return None


def _manifest_listing(root: Path) -> dict[str, set[str]] | None:
    """``category -> {rel}`` for every file the backup's CURRENT manifest lists, or ``None`` when there
    is no manifest that can be read (R780). Unlike :func:`_recorded_digests` it keeps an entry with no
    checksum too: the question here is only "is this file listed", never "is it verified".

    The manifest is signed with a key it carries itself, so it is tamper-EVIDENCE, never proof of
    where a file came from: a file it does not list is still restored, and counted as unlisted."""
    m = read_manifest_json(root / MANIFEST_NAME)  # a link, a pipe, a huge or deeply nested file: none
    cats = m.get("categories") if isinstance(m, dict) else None
    if not isinstance(cats, dict):
        return None
    out: dict[str, set[str]] = {}
    for c, lst in cats.items():
        if isinstance(lst, list):
            out[str(c)] = {e["rel"] for e in lst if isinstance(e, dict) and isinstance(e.get("rel"), str)}
    return out


def write_folder_backup(
    dest_root: str | os.PathLike,
    items: list[BackupItem],
    *,
    progress_cb: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    left_out: Iterable[dict] = (),
) -> dict:
    """Copy ``items`` into ``dest_root/<category>/<rel>`` with dedup + a manifest.

    Dedup: an existing destination file of the SAME SIZE is skipped (models are
    content-addressed so same-name ⇒ identical; dumps/maps are immutable). Atomic
    per-file. ``progress_cb`` gets a live tally after each file; ``should_stop``
    pauses cleanly between (and within) files — a paused run leaves a partial backup
    that the NEXT run resumes (already-copied files are skipped). Returns a summary.

    ``left_out``: what the collection did not take. It is written into the list of the backup, with each file whose name leads
    somewhere else by the time it is copied."""
    from src.database.connect import open_held

    root = Path(dest_root)
    root.mkdir(parents=True, exist_ok=True)
    total_bytes = sum(it.size for it in items)
    copied = skipped = copied_bytes = 0
    stopped = False
    # Checksums recorded by the PREVIOUS complete pass, so a refresh that skips an
    # unchanged file keeps its integrity value instead of losing it or re-reading a
    # hundred gigabytes to recover it (the same reuse discipline the volume writer's
    # pool applies to slices). Keyed on (category, rel, size): a size change means the
    # file is not the one that was hashed.
    refusal = folder_manifest_refusal(root)
    if refusal:  # row 1489: before anything is written
        raise ValueError(refusal)
    prior = _recorded_digests(root)
    digests: dict[tuple[str, str], str] = {}
    root_real = os.path.realpath(root)
    not_taken = list(left_out)
    gone: set[tuple[str, str]] = set()  # the files that led somewhere else when they were to be copied
    # Row 313: the backup folder is a place someone else may have prepared. A category or sub folder
    # there that is a link would carry the copy (and its folder creation) to wherever the link points,
    # so EVERY item's way is checked before the first byte is copied, and a link stops the backup with
    # the folder, where it points and what to do. Checked again per item below, against a folder
    # swapped for a link while the copy runs. A link AT a file's own name is not followed either: it
    # never counts as the file already present, and the copy's rename replaces the link itself.
    for it in items:
        if (found := _linked_way(root, root_real, it)) is not None:
            raise LinkedBackupFolder(
                sentence.said(
                    "The large-data backup stopped before copying anything: the folder {value} inside the backup folder "
                    "is a link to {value_b}, and a backup never writes through a link. Replace the link with a real "
                    "folder, or choose a backup folder on that other drive.",
                    value=found[0],
                    value_b=found[1],
                )
            )

    def tell() -> None:
        if progress_cb is not None:
            progress_cb(
                {
                    "files_total": len(items) - len(gone),
                    "files_done": copied + skipped,
                    "bytes_total": total_bytes,
                    "bytes_copied": copied_bytes,
                    "copied": copied,
                    "skipped": skipped,
                }
            )

    for it in items:
        dst = root / it.category / it.rel
        if (found := _linked_way(root, root_real, it)) is not None:
            raise LinkedBackupFolder(
                sentence.said(
                    "The large-data backup stopped: the folder {value} inside the backup folder became a link to "
                    "{value_b} while it ran, and nothing was written through it. Replace the link with a real folder, or "
                    "choose a backup folder on that other drive.",
                    value=found[0],
                    value_b=found[1],
                )
            )
        if not is_link(dst) and dst.exists() and dst.stat().st_size == it.size:
            skipped += 1
            if (carried := prior.get((it.category, it.rel, it.size))) is not None:
                digests[(it.category, it.rel)] = carried
        else:
            h = hashlib.sha256()
            try:
                whole = _atomic_copy(it.src, dst, should_stop=should_stop, digest=h,
                                     opener=functools.partial(_open_within, it.within, it.src) if it.within is not None
                                     else functools.partial(open_held, it.src))
            except SourceChanged:
                if it.within is None:
                    raise
                add_left_out(not_taken, not_taken_now(it.within, it.rel, it.src))
                gone.add((it.category, it.rel))
                total_bytes -= it.size
                tell()
                continue
            if not whole:
                stopped = True
                break
            digests[(it.category, it.rel)] = h.hexdigest()
            copied += 1
            copied_bytes += it.size
        tell()
    if gone:
        items = [it for it in items if (it.category, it.rel) not in gone]
    by_cat: dict[str, list[dict]] = {c: [] for c in _CATEGORIES}
    for it in items:
        by_cat.setdefault(it.category, []).append(
            it.to_dict(sha256=digests.get((it.category, it.rel)))
        )
    unhashed = sum(
        1 for it in items if digests.get((it.category, it.rel)) is None
    )
    manifest = {
        "schema": BACKUP_SCHEMA,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "categories": {c: by_cat.get(c, []) for c in _CATEGORIES},
        "total_bytes": total_bytes,
        "files": len(items),
        # A gap is published as a gap: an entry with no sha256 is one this pass skipped
        # and whose checksum the previous manifest did not carry (a backup written before
        # checksums existed). Verify reports those as unverifiable rather than counting
        # them as content-checked.
        "files_without_checksum": unhashed,
        # R784: ``hf_models/hub/`` is the Hugging Face hub cache folder itself; a restore places it in
        # the hub cache folder of the computer it runs on. A manifest without it was written when the
        # backup read ``<parent of HF_HUB_CACHE>/hub``, which missed a cache folder named otherwise.
        "hf_layout": HF_LAYOUT,
        **({"left_out": not_taken} if not_taken else {}),
        "note": (
            "Public, re-downloadable blobs copied as-is (NOT encrypted) — the private "
            "corpus stays in the encrypted oo-backup-2 backup. Restore is additive. "
            "Each entry carries the sha256 of the bytes written, so verify and restore "
            "can check content, not only size."
        ),
    }
    if not stopped:  # only finalise the manifest on a complete pass
        # SIGNED, like the volume manifest and for the same reason: this file lives on an
        # external drive and is editable there, so the checksums it carries are worth
        # exactly as much as the evidence that they are the ones we wrote. The signature
        # proves internal consistency with the EMBEDDED key -- anyone can self-sign, so it
        # is tamper-EVIDENCE against a drive, never trust in an origin -- which is why
        # every name->path field is still traversal-guarded before anything is touched.
        manifest["signature"] = _sign_folder_manifest(manifest)
        _write_manifest_atomically(root / MANIFEST_NAME, json.dumps(manifest, indent=2))
    return {
        "dest": str(root),
        "files": len(items),
        "copied": copied,
        "skipped": skipped,
        "bytes_total": total_bytes,
        "bytes_copied": copied_bytes,
        "stopped": stopped,
        "complete": not stopped,
        "left_out": len(not_taken),
    }


def live_targets(overrides: dict[str, Path] | None = None) -> dict[str, Path]:
    """The live directory each category is restored INTO.

    Hoisted out of :func:`restore_folder_backup` when the volume artifact learned to carry
    the same files (S6.2): two restore paths resolving "where do models live" separately
    is how one of them ends up writing an older backup's ``manifests/`` somewhere new.
    One owner, both callers."""
    tgt = dict(overrides or {})
    if "wiki_dumps" not in tgt or "osm_regions" not in tgt:
        from src.paths import data_dir

        tgt.setdefault("wiki_dumps", data_dir() / "wiki_dumps")
        tgt.setdefault("osm_regions", data_dir() / "osm_regions")
    if "models" not in tgt:
        tgt.setdefault("models", models_target().path)
    if "hf_models" not in tgt:
        # The Hugging Face cache vLLM is spawned pointed at. A SEPARATE category rather
        # than a second root under "models": the existing category's on-disk layout IS
        # the Ollama store root, and folding a second store under it would send an
        # older backup's manifests/ and blobs/ somewhere new on the way back.
        # R784: the hub cache folder ITSELF, as it resolves on THIS computer; a member's leading
        # ``hub/`` is that folder (``hf_live_rel``).
        from src.llm.model_store import hf_hub_cache

        tgt.setdefault("hf_models", hf_hub_cache())
    return tgt


#: R784: why the Hugging Face cache folder cannot take a restore here. Fixed codes, never the system's
#: words; the page says each one in the person's language.
HF_TARGET_UNRESOLVED = "unresolved"  # no absolute folder could be worked out, or it could not be looked at
HF_TARGET_NOT_FOLDER = "not-a-folder"  # its path, or a folder above it, is taken by something that is not a folder
HF_TARGET_NOT_WRITABLE = "not-writable"  # the folder (or the nearest one above it that exists) cannot be written


def hf_target_refusal(target: Path | str | None) -> str | None:
    """Why the hub cache folder ``target`` cannot take a restore, or ``None`` (R784).

    Looked at before anything is placed, so a cache folder this computer cannot use is said as ONE
    named reason and the category is left out -- never one write error per model file. The folder may
    not exist yet (a computer that never downloaded a model): then the nearest folder above it that
    exists must be one this process can write into. The folder may be a link the person made (a cache
    moved to another disk); that is their choice and is followed, as the other live folders are. A
    write that still fails later stops the restore with an error, as before.

    STATED LIMIT: on Windows ``os.access`` does not read folder permissions (ACLs), so a folder it calls
    writable can still refuse the first write -- which then stops the restore with that error."""
    if target is None:
        return HF_TARGET_UNRESOLVED
    # Checked exactly as given, never expanded here: the path checked must be the path written to, and
    # ``hf_hub_cache`` already expands ``~`` the way Hugging Face does.
    raw = os.fspath(target)
    if not raw or not os.path.isabs(raw):
        return HF_TARGET_UNRESOLVED  # a relative HF_HUB_CACHE would mean whatever folder a process started in
    p = Path(raw)
    probe = p
    while True:
        try:
            st = os.stat(probe)
        except FileNotFoundError:
            if os.path.islink(probe):
                return HF_TARGET_NOT_FOLDER  # a link to nothing: the write would fail, so it is said now
            if probe.parent == probe:
                return HF_TARGET_UNRESOLVED
            probe = probe.parent
            continue
        except NotADirectoryError:
            return HF_TARGET_NOT_FOLDER
        except (OSError, ValueError):
            return HF_TARGET_UNRESOLVED
        break
    if not stat.S_ISDIR(st.st_mode):
        return HF_TARGET_NOT_FOLDER
    if not os.access(probe, os.W_OK | os.X_OK):
        return HF_TARGET_NOT_WRITABLE
    return None


#: Beside the codes above: the two ways a model file can fail to be written once the restore has begun.
MODELS_NO_SPACE = "no-space"
MODELS_WRITE_FAILED = "write-failed"


def models_target_refusal(store: Path) -> str | None:
    """Why the Ollama model folder ``store`` cannot take a restore, or ``None``: its ``blobs`` folder, or every folder that
    names models, cannot be written (:func:`hf_target_refusal`, with its stated limit on Windows). Where only one of the two
    naming folders can, the names in the other fail one by one."""
    from src.backup.ollama_models import TREES

    here = Path(os.path.abspath(store))
    why = [hf_target_refusal(here / tree) for tree in TREES]
    return hf_target_refusal(here / "blobs") or (why[0] if all(why) else None)


class ModelsTarget(NamedTuple):
    path: Path
    refused: str | None = None  # why ``path`` cannot be written, one of the codes above
    holds_all: bool = False  # every member to restore is there already: nothing is written
    #: ``path`` is the app's own folder and these, on this computer too, hold models and cannot be written. An Ollama that reads
    #: one of them does not see what is restored here.
    others: tuple[Path, ...] = ()
    beside_another: bool = False  # ``others``, or a folder of models that may not even be read


def models_target(to_restore: Callable[[], dict[str, Path]] | None = None) -> ModelsTarget:
    """The Ollama model folder a restore writes into: the one that holds the models of this computer, or the app's own when
    that one cannot be written (a recent Ollama's service folder can be read, and written by its own user only).

    A folder the person named in ``OLLAMA_MODELS`` is never exchanged for another: nothing would read the app's own then.
    ``to_restore`` gives what to restore, each name with its file: when the folder that cannot be written already holds every one
    of them it stays the target, so they count as already there and no second copy is made."""
    from src.backup.ollama_models import candidate_stores, default_store, has_models, is_protected
    from src.llm.model_store import ollama_store

    found = default_store()
    refused = models_target_refusal(found)
    if os.getenv("OLLAMA_MODELS"):
        return ModelsTarget(found, refused)
    own = ollama_store()
    if refused and found != own:
        if _all_there(found, to_restore() if to_restore is not None else {}):
            return ModelsTarget(found, holds_all=True)
        found, refused = own, models_target_refusal(own)
    if found != own:
        return ModelsTarget(found, refused)
    rest = [p for p in candidate_stores() if p != own]
    others = tuple(p for p in rest if has_models(p) and models_target_refusal(p))
    return ModelsTarget(own, refused, others=others, beside_another=bool(others) or any(is_protected(p) for p in rest))


def _all_there(store: Path, members: dict[str, Path]) -> bool:
    """Whether ``store`` already holds every model member (at least one), its names for the same models. The blob that a manifest
    itself is in the newer layout counts as there when the store names a model by those bytes in the older one."""
    from src.backup.ollama_models import differs, model_name, named_models, places_by_name

    theirs, places = named_models(store), places_by_name(store)
    names, bytes_of = {model_name(m.path_rel) for m in theirs}, {f"blobs/sha256-{m.digest}" for m in theirs}
    here = {rel: at for rel, at in members.items() if member_shape_ok("models", rel)}
    return bool(here) and all(
        rel in bytes_of or os.path.lexists(store / rel) if rel.startswith("blobs/")
        else model_name(rel) in names and not any(differs(at, p) for p in _seen_places(store, places, rel))
        for rel, at in here.items()
    )


def _seen_places(store: Path, places: dict[tuple[str, ...], set[str]], rel: str) -> list[Path]:
    """Where ``store`` (``places``: its ``places_by_name``) names the model of ``rel`` as Ollama sees it: the newer folder hides
    the older."""
    from src.backup.ollama_models import TREES, model_name

    named = places.get(model_name(rel), set())
    return [store / p for p in {p for p in named if p.startswith(TREES[0] + "/")} or named]


class _ModelsRestore:
    """The Ollama models of one restore, for both ways of restoring: where they go, which are not placed and why. A failure to
    write one is kept in ``why``, a fixed code, and never costs the other kinds of data."""

    def __init__(self, targets: dict[str, Path] | None, members: Callable[[], dict[str, Path]]) -> None:
        chosen = (targets or {}).get("models")
        self.to = models_target(members) if chosen is None else ModelsTarget(Path(chosen), models_target_refusal(Path(chosen)))
        self.why: str | None = None
        self.names_placed = 0
        self._names = _ModelNames()
        self._blob_failed = False
        self._theirs: list[tuple[Path, dict[tuple[str, ...], set[str]]]] | None = None  # ``to.others``, each with the names in it
        self.same_name = 0  # models placed whose name one of ``to.others`` gives to a different model
        self.same_name_list: list[dict] = []

    def held(self, rel: str) -> str | None:
        """Why the member ``rel`` is not placed, or None. ``"taken"`` and ``"closed"`` are :meth:`_ModelNames.held`'s;
        ``"refused"``: it cannot be written (``why``)."""
        to = self.to
        if to.holds_all and member_shape_ok("models", rel):
            return "taken"
        own = self._names.held(to.path, rel)
        if own is not None:
            return own
        failed = self._blob_failed and rel.startswith("blobs/")
        if (to.refused or failed) and not os.path.lexists(to.path / rel):
            self.why = self.why or to.refused
            return "refused"
        return None

    def accept(self, rel: str) -> Callable[[Path], str | None] | None:
        """After a file of a model could not be written, a name is placed only when every file it names is there: judged on the
        copy, before it takes its place."""
        from src.backup.ollama_models import lacks_files

        if not self._blob_failed or rel.startswith("blobs/"):
            return None
        return lambda copy: MODEL_LACKS_FILES if lacks_files(copy, self.to.path) else None

    def placed(self, rel: str) -> None:
        """Count a member that was placed. A name that one of ``to.others`` gives to a different model is noted: both are kept,
        and which one is opened depends on the folder an Ollama reads."""
        from src.backup.ollama_models import differs, places_by_name

        if rel.startswith("blobs/"):
            return
        self.names_placed += 1
        if self._theirs is None:
            self._theirs = [(p, places_by_name(p)) for p in self.to.others]
        if any(differs(self.to.path / rel, at) for p, places in self._theirs for at in _seen_places(p, places, rel)):
            self.same_name += 1
            if len(self.same_name_list) < _PROBLEM_CAP:
                self.same_name_list.append({"category": "models", "rel": rel.encode("utf-8", "surrogateescape").decode("utf-8", "replace")})

    @staticmethod
    def stops_all(exc: OSError) -> bool:
        """Whether a failure to write is the process's own (no file handle left): every file after it would fail too."""
        return exc.errno in (errno.EMFILE, errno.ENFILE) or not _process_can_open()

    def failed(self, rel: str, exc: OSError) -> str:
        """Keep, and return, the fixed code for a member that could not be written (never the system's words)."""
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            self.why = HF_TARGET_NOT_WRITABLE
        elif exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            self.why = MODELS_NO_SPACE
        else:
            self.why = MODELS_WRITE_FAILED
        self._blob_failed = self._blob_failed or rel.startswith("blobs/")
        return self.why

    def beside_another(self) -> bool:
        return self.to.beside_another and self.names_placed > 0


#: Why the copy of a model's name was not given its place (:meth:`_ModelsRestore.accept`), said in ``refused_targets``.
MODEL_LACKS_FILES = "lacks-files"


def hf_restore_target() -> dict:
    """The Hugging Face hub cache folder a restore would write to on THIS computer, and why it cannot
    when it cannot (R784) -- what the import checklist shows before the person chooses."""
    try:
        path: Path | None = live_targets().get("hf_models")
    except Exception:  # noqa: BLE001 - any failure to work the folder out is that, said as one reason
        path = None
    return {"path": None if path is None else os.fspath(path), "refused": hf_target_refusal(path)}


def _unsafe_placement_reason(name: str, rel: str) -> str | None:
    """Why this entry may not be placed, or None. Both fields become paths -- ``name``
    under the staging dir (an arbitrary READ), ``rel`` under a live directory (an
    arbitrary WRITE) -- so both are checked, and the answer says WHICH one was wrong."""
    for label, value in (("name", name), ("rel", rel)):
        if not value:
            return f"empty {label}"
        p = PurePosixPath(value.replace("\\", "/"))
        if (
            p.is_absolute()
            or ".." in p.parts
            or value.startswith("/")
            or "\\" in value
            or ":" in value.split("/", 1)[0]
            or name_unsafe_here(value)  # row 601: on Windows, a ":" (a stream), a device name or a trailing dot in ANY segment
        ):
            return f"unsafe {label}"
    return None


#: The errors that say a member's NAME cannot exist here, not that writing failed (R787 reads).
_NAME_ERRNOS = frozenset({errno.ENAMETOOLONG, errno.ENOTDIR, errno.EEXIST, errno.EISDIR})

#: Row 591: Windows says the same through its own codes, whose errno is the generic ENOENT or EINVAL: ERROR_PATH_NOT_FOUND (3, a
#: path past the length limit, inside folders this placement has just made), ERROR_INVALID_NAME (123, a character or a reserved
#: name such as CON), ERROR_BAD_PATHNAME (161) and ERROR_FILENAME_EXCED_RANGE (206). A full disk (112) is none of them.
_NAME_WINERRORS = frozenset({3, 123, 161, 206})

#: Row 776: ``os.open`` on Windows goes through the C runtime, whose failure carries only an errno (no ``winerror``), mapped
#: from those codes: 123 (and any code the runtime has no entry for) becomes EINVAL, 3, 161 and 206 become ENOENT; a full disk
#: (112) becomes ENOSPC. So a temporary file whose name or path this system cannot hold failed the whole restore there instead
#: of leaving that one member out. Read ONLY on the failure of the temp file's own CREATE (:class:`_TempCreateRefused`): a
#: write, a flush or a source read reports through the same runtime, and its EINVAL is any unmapped code (a disk quota, a
#: failing device), which must stop the restore as before (the two security reads of row 776).
_NAME_CRT_ERRNOS_NT = frozenset({errno.EINVAL, errno.ENOENT})


def _crt_errno_only() -> bool:
    """Whether this system's ``os.open`` reports a failure with only the C runtime's errno (Windows), for :func:`_is_name_error`."""
    return os.name == "nt"


class _TempCreateRefused(OSError):
    """The creation of a copy's temporary file failed with a C runtime errno only (row 776, Windows). An ``OSError`` with the
    same errno and a fixed sentence, never the system's words or the file name, so every other caller still stops on it as
    before; only :func:`_restore_copy` reads that errno as a name error, and only here."""

    def __init__(self, num: int) -> None:
        super().__init__(num, "the temporary file of this copy could not be created")


def _drive_present(root: Path) -> bool:
    """Whether the drive (the anchor) the destination ``root`` is on is still there. Never raises."""
    try:
        return Path(root.anchor or ".").is_dir()
    except OSError:
        return False


def _is_name_error(num: int | None, code: int | None, root: Path, *, temp_create: bool = False) -> bool:
    """Whether a failure's ``errno`` (``num``) and Windows code (``code``, ``winerror``) say a member's name cannot exist on
    this system (R787 reads; row 591 adds Windows' codes). Handed the two numbers only, never the failure itself. Windows' 3
    (path not found) is also what a destination whose drive is gone answers (pulled mid-restore), so it counts only while that
    drive is still there; a lost destination stops the restore, as a missing folder does on POSIX."""
    if code == 3:
        return _drive_present(root)
    if temp_create and code is None and _crt_errno_only() and num in _NAME_CRT_ERRNOS_NT:
        # row 776: the temp file's create carries no Windows code; ENOENT is code 3's (or 161's, 206's), so as code 3 it counts
        # only while the destination's drive is there
        return _drive_present(root)
    return num in _NAME_ERRNOS or code in _NAME_WINERRORS


def _name_key(name: str) -> str:
    """A folder name as a drive that ignores case and trailing dots or spaces (Windows, macOS) opens it.

    Upper-cased before it is folded: NTFS compares names through an upper-case table, so ``ı`` (dotless i) opens as
    ``I`` there, which case folding alone keeps apart from ``i``. Folded on every system, so on a drive that tells
    case apart two names differing only in case count as one: a refusal too many, never one too few."""
    return unicodedata.normalize("NFC", os.path.normcase(name)).upper().casefold().rstrip(". ") or name


def _place_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    if not st.st_ino:
        return None  # some network and FAT drives give every folder the number 0: no identity at all
    return (st.st_dev, st.st_ino)


#: The names right under a Hugging Face hub cache that its libraries read as their own (models, datasets, spaces,
#: and the download locks). Only the model cache category places anything there.
_HUB_OWN_NAMES = ("models--", "datasets--", "spaces--")
_HUB_OWN_EXACT = frozenset({".locks"})


def _hub_own_name(key: str) -> bool:
    return key.startswith(_HUB_OWN_NAMES) or key in _HUB_OWN_EXACT


#: Row 621: the names inside a Hugging Face home that hold what another program runs or trusts: the code model loaders
#: import (``modules``) and the sign-in tokens.
_HF_HOME_CODE_NAMES = ("modules", "token", "stored_tokens")


def _reserved_folders() -> list[tuple[str, Path, bool]]:
    """Row 621: folders whose contents another program RUNS, as ``(name, folder, whole)``.

    ``whole`` folders take nothing at all from a restore: the vLLM install (``vllm_venv``: its ``site-packages`` runs a
    ``.pth`` file at start; as ``src.llm.vllm_lifecycle.venv_dir`` names it, without making the data folder), and in a
    Hugging Face home the folders named in ``_HF_HOME_CODE_NAMES`` plus the one HF_MODULES_CACHE names (``hf_home``).

    A Hugging Face home itself (not ``whole``) takes nothing from a category whose own live folder is elsewhere. A
    category the person put INSIDE the home (one models drive for both stores: HF_HOME=/models, OLLAMA_MODELS=
    /models/ollama) still restores into its own folder there, since its members cannot leave it and the code folders
    above stay refused. The homes: the one HF_HOME names, the app's own (where vLLM is pointed when nothing is set), and
    Hugging Face's own default under the cache folder, which every other program using it reads. The model cache
    category is held to none of the ``hf_home`` folders: it places only into its own cache folder, wherever the person
    set it, in the cache's own layout (R777) and formats (row 607).
    Worked out from the environment only; a folder that does not exist is still reserved by its name."""
    from src.paths import data_dir_path

    out: list[tuple[str, Path, bool]] = []

    def _both(raw: str) -> list[Path]:
        # Hugging Face expands ``~`` and ``$VARS`` in these; the app's own readers expand ``~`` only. Both are reserved.
        return [Path(v) for v in sorted({os.path.expanduser(raw), os.path.expandvars(os.path.expanduser(raw))})]

    homes: list[Path] = []
    env_home = (os.getenv("HF_HOME") or "").strip()
    if env_home:
        homes += _both(env_home)
    homes.append(data_dir_path() / "models" / "huggingface")
    xdg = (os.getenv("XDG_CACHE_HOME") or "").strip()
    homes += _both(os.path.join(xdg or os.path.join("~", ".cache"), "huggingface"))
    for home in homes:
        out.append(("hf_home", home, False))
        out += [("hf_home", home / n, True) for n in _HF_HOME_CODE_NAMES]
    modules = (os.getenv("HF_MODULES_CACHE") or "").strip()
    if modules:
        out += [("hf_home", p, True) for p in _both(modules)]
    venv = (os.getenv("OO_VLLM_VENV_DIR") or "").strip()
    out.append(("vllm_venv", Path(venv) if venv else data_dir_path() / "vllm_venv", True))
    return out


class _Territories:
    """Row 613 (R904): every category's live folder, so that no member of one category is placed inside another's.

    The person can point two categories at overlapping places (the Ollama store and the Hugging Face cache each
    follow their own environment variable), and only the model cache's own category runs the model cache's checks
    (R777's layout, row 607's formats). So a member whose destination lies inside ANOTHER category's live folder is
    refused. A layout where one folder holds another still restores: when the member's own category folder is
    inside (or is) the other folder, the member is that category's own -- except under the model cache's
    ``models--*``, ``datasets--*``, ``spaces--*`` and ``.locks`` names, which only the model cache category places.

    Folders are compared where they really are (``realpath``), by their names as a drive that ignores case opens
    them, and by identity (device and number) where they exist, so a folder reached by two names is one folder.
    Every category with a live folder counts, whether this restore places it or not."""

    def __init__(self, tgt: dict[str, Path], reserved: list[tuple[str, Path, bool]] | None = None) -> None:
        self._homes: list[tuple[str, tuple[str, ...], tuple[int, int] | None]] = []
        for cat in _CATEGORIES:
            root = tgt.get(cat)
            if root is None:
                continue
            self._homes.append(self._home(cat, root))
        # Row 621: the folders where nothing is placed (``_reserved_folders``), measured the same two ways.
        self._reserved = [(*self._home(name, p), whole)
                          for name, p, whole in (_reserved_folders() if reserved is None else reserved)]

    @staticmethod
    def _home(name: str, root: Path) -> tuple[str, tuple[str, ...], tuple[int, int] | None]:
        real = os.path.realpath(root)
        return (name, tuple(_name_key(s) for s in Path(real).parts), _place_id(real))

    def reserved(self, cat: str, dst: Path) -> str | None:
        """Row 621: the reserved folder ``dst`` (a member of ``cat``) would land in, or None.

        Inside one by name OR by identity is inside: as in :meth:`into`, a wrong answer from one measure can only add
        a refusal. A Hugging Face home that is not ``whole`` lets in only a category whose own live folder is inside
        (or is) the home BY NAME; the model cache category is held to no ``hf_home`` folder (see
        :func:`_reserved_folders`)."""
        parts = Path(os.path.realpath(dst)).parts
        keys = tuple(_name_key(s) for s in parts)
        own_keys = next((k for c, k, _i in self._homes if c == cat), None)
        ids: list[tuple[int, int] | None] | None = None
        for name, home_keys, home_id, whole in self._reserved:
            if name == "hf_home" and cat == "hf_models":
                continue
            inside = keys[:len(home_keys)] == home_keys
            if not inside and home_id is not None:
                if ids is None:
                    ids = [_place_id(os.path.join(*parts[:n])) for n in range(1, len(parts) + 1)]
                inside = home_id in ids
            if not inside:
                continue
            if not whole and own_keys is not None and own_keys[:len(home_keys)] == home_keys \
                    and keys[:len(home_keys)] == home_keys:
                continue  # the person put this category's own folder in the home; the code folders are checked apart
            return name
        return None

    def into(self, cat: str, dst: Path) -> str | None:
        """The other category whose live folder ``dst`` (a member of ``cat``) would land in, or None.

        Measured twice, by name and by identity, and refused when EITHER says so: a wrong answer from one (an identity
        that every folder of a drive shares, a name a drive opens as another) can then only add a refusal, never let
        a category's folder look deeper than it is and so allow a placement."""
        parts = Path(os.path.realpath(dst)).parts
        keys = tuple(_name_key(s) for s in parts)
        by_name: dict[str, int] = {}  # category -> how many leading parts its folder takes
        by_id: dict[str, int] = {}
        for n in range(len(parts), 0, -1):
            here_id: tuple[int, int] | None = None
            looked = False
            for home_cat, home_keys, home_id in self._homes:
                if home_cat not in by_name and keys[:n] == home_keys:
                    by_name[home_cat] = n
                if home_id is not None and home_cat not in by_id:
                    if not looked:
                        here_id, looked = _place_id(os.path.join(*parts[:n])), True
                    if here_id == home_id:
                        by_id[home_cat] = n
        # The member's own folder may not exist yet (a first restore on a new computer), so it has no identity: its
        # depth then comes from its name. Where both say, the shallower is taken, which can only add a refusal.
        owns = [d for d in (by_name.get(cat), by_id.get(cat)) if d is not None]
        own = min(owns) if owns else None
        return self._other(cat, own, by_name, keys) or self._other(cat, own, by_id, keys)

    @staticmethod
    def _other(cat: str, own: int | None, found: dict[str, int], keys: tuple[str, ...]) -> str | None:
        for other, n in found.items():
            if other == cat:
                continue
            if own is None or n > own:
                return other  # inside another category's folder that is not around this category's own
            if other == "hf_models" and n < len(keys) and _hub_own_name(keys[n]):
                return other  # the hub cache's own names, which only the model cache category places
        return None


def place_artifact_file_members(
    staging_dir: str | os.PathLike,
    file_members: Iterable[dict],
    *,
    targets: dict[str, Path] | None = None,
    should_stop: Callable[[], bool] | None = None,
    place_hf: bool = False,
) -> dict:
    """Put an oo-volumes-2 artifact's large public files back into their live homes.

    R787: the Hugging Face models an artifact carries are placed only when ``place_hf`` is true -- the
    person ticked them on the import checklist, which showed the folder they go to on this computer.
    Otherwise they stay in the artifact, counted in ``hf_not_chosen``, and nothing of them is written.
    When the cache folder here cannot take them, the restore says so (``refused_targets``) and is
    ``incomplete``, never complete.

    The counterpart of :func:`restore_folder_backup` for the files that rode INSIDE the
    signed artifact (S6.2). Same additive rule -- an existing destination file is kept and
    counted in ``skipped``; a model that cannot be written never stops the rest (``refused_targets``); each copy
    uses its own temporary file and is placed without overwriting (``_place_new``, with its stated fallback where there
    are no hard links), so an interrupted placement leaves no half-written dump for the app to read as its own. There is
    no recorded checksum here and no read again from the live name: ``placed`` counts files
    placed, not files verified at their live name.

    IT DOES NOT RE-HASH, and that is a statement about where the check happened rather
    than a gap: ``read_stream_backup`` reassembles every member from its volumes and
    refuses the whole restore unless the bytes match the ``plaintext_sha256`` the manifest
    recorded, so a file reaching ``staging_dir`` has already been verified against a
    SIGNED index. The folder backup hashes here because its files are copied as-is onto an
    editable drive and nothing verified them earlier; these were verified earlier.

    THE PATH GUARDS ARE THE POINT (the 2026-07-10 lesson). ``category`` and ``rel`` come
    from a manifest anyone can self-sign and are composed into the LIVE data directory --
    a field not called "name" becoming a path is exactly how that class failed before.
    ``_require_safe_manifest_names`` refuses traversal in ``rel``/``name`` and an unknown
    ``category`` before a restore ever reaches here -- and this function re-checks all of
    it anyway, because a guard that has to be reached from somewhere else is not a guard
    on this function, and this one is public. ``name`` matters as much as ``rel``: it is
    joined onto the staging dir to find the bytes, so an unguarded one is an arbitrary
    READ copied into the live data directory under an innocuous destination name. The
    composed destination is then checked for CONTAINMENT (``is_relative_to``, never a
    string prefix -- a sibling directory shares one).

    Every refusal carries its OWN reason. Reporting "unknown category" for an entry whose
    category was fine and whose path was hostile sends a reader looking for the wrong
    thing -- the same mislabelling the pre-swap barriers were fixed for."""
    staging = Path(staging_dir)
    file_members = list(file_members)
    # Among the models' own places in the list, a name comes after the files, so that a failure leaves no name without its files.
    models = [fm for fm in file_members if str(fm.get("category") or "") == "models"]
    by_files_first = iter(sorted(models, key=lambda fm: not str(fm.get("rel") or "").startswith("blobs/")))
    file_members = [next(by_files_first) if str(fm.get("category") or "") == "models" else fm for fm in file_members]
    ours = _ModelsRestore(targets, lambda: {
        rel: staging / name for fm in models
        if _unsafe_placement_reason(name := str(fm.get("name") or ""), rel := str(fm.get("rel") or "")) is None})
    tgt = live_targets({**(targets or {}), "models": ours.to.path})
    placed = skipped = 0
    placed_bytes = 0
    refused: list[dict] = []
    missing: list[dict] = []
    stopped = False
    hf_refused: str | None = None  # R784: looked at once, the first time a model-cache member comes up
    hf_not_chosen = 0  # R787
    refused_format = 0  # row 607: model-cache files in a format a restore does not place
    refused_targets: dict[str, str] = {}
    hf_left: list[tuple[str, str]] = []  # row 612: as in restore_folder_backup
    hf_plan: list[tuple[str, str]] = []
    hf_record_failed = 0
    hf_weights_restored = 0  # row 615
    territories = _Territories(tgt)
    refused_overlap = 0  # row 613
    refused_shape = refused_reserved = 0  # row 621
    refused_closed = 0  # models a closed folder of the live store may already hold
    if place_hf and tgt.get("hf_models") is not None and not hf_target_refusal(tgt["hf_models"]):
        hf_plan = [(r, HF_NOT_RESTORED) for fm in file_members
                   if str(fm.get("category") or "") == "hf_models" and hf_live_rel(r := str(fm.get("rel") or ""))]
    plan_by_repo = _plan_by_repo(hf_plan)
    planned_repos: set[str] = set()
    for fm in file_members:
        if should_stop is not None and should_stop():
            stopped = True
            break
        category, rel, name = (
            str(fm.get("category") or ""),
            str(fm.get("rel") or ""),
            str(fm.get("name") or ""),
        )
        root = tgt.get(category)
        if root is None:
            refused.append({"category": category, "rel": rel, "why": "unknown category"})
            continue
        why = _unsafe_placement_reason(name, rel)
        if why is not None:
            refused.append({"category": category, "rel": rel, "why": why})
            continue
        src_path = staging / name
        place_rel = rel
        if category == "hf_models":
            if not place_hf:
                # R787: never placed unasked. Counted, so the result can say what stayed in the artifact.
                hf_not_chosen += 1
                continue
            # R784: ``hub/`` is the hub cache folder itself, and only the cache's own shape is placed
            # (R777's rule, which this path now applies too).
            live_rel = hf_live_rel(rel)
            if live_rel is None:
                refused.append({"category": category, "rel": rel, "why": "outside the model cache's layout"})
                continue
            place_rel = live_rel
            if hf_refused is None:
                hf_refused = hf_target_refusal(root) or ""
            if hf_refused:
                # R787: one fixed code for the whole category, said once on screen in the person's language.
                refused_targets["hf_models"] = hf_refused
                refused.append({"category": category, "rel": rel, "why": f"model cache folder {hf_refused}"})
                continue
        dst = root / place_rel
        try:
            contained = dst.resolve().is_relative_to(root.resolve())
        except (OSError, ValueError):  # pragma: no cover - defensive
            contained = False
        if not contained:
            refused.append({"category": category, "rel": rel, "why": "outside its category"})
            continue
        # R779's destination rule, on this path too (R784 security read): a link anywhere between the live
        # folder and the file is never written through. A real Hugging Face cache is made of links, and a
        # DANGLING one (a deleted blob) reads as absent to ``exists()``, so it would have been replaced.
        # R787 reads: a link AT the file's own name is that file already present here (a cache's
        # snapshot entries are links into its blobs), so it is kept and counted as skipped; a link in a
        # folder on the way is still refused. A name the system cannot look at (too long, a file where
        # a folder is needed) refuses that one member and never stops the others.
        held = ours.held(rel) if category == "models" else None
        if held == "closed":
            refused_closed += 1
            refused.append({"category": category, "rel": rel, "why": "perhaps in a closed model folder"})
            continue
        if held == "refused":
            refused.append({"category": category, "rel": rel, "why": f"model folder {ours.why}"})
            continue
        try:
            parent_link = link_on_the_way(root, Path(place_rel).parent)
            own_link = not parent_link and os.path.islink(dst)
        except (OSError, ValueError):
            refused.append({"category": category, "rel": rel, "why": "a name that cannot be used here"})
            continue
        if parent_link:
            refused.append({"category": category, "rel": rel, "why": "a link on the way in your data folder"})
            continue
        if own_link:
            skipped += 1  # never overwrite a local file, and never write through a link
            continue
        # After the link checks, so a link on the way is refused with its own reason.
        into = territories.into(category, dst)
        if into is not None:
            # Row 613 (R904): never through one category into another's live folder.
            refused_overlap += 1
            refused.append({"category": category, "rel": rel, "why": f"inside the {into} folder"})
            continue
        # Row 621: as in the folder restore, only the category's own shapes, and never into a reserved folder.
        if not member_shape_ok(category, rel):
            refused_shape += 1
            refused.append({"category": category, "rel": rel, "why": "not a file this kind of data has"})
            continue
        reserved = territories.reserved(category, dst)
        if reserved is not None:
            refused_reserved += 1
            refused.append({"category": category, "rel": rel, "why": f"inside a reserved folder ({reserved})"})
            continue
        if not src_path.is_file():
            # The member is named in the index but its bytes are not in staging. The
            # reassembly would have raised on a checksum failure, so this is an index
            # that names a member the artifact does not carry -- reported, never invented.
            missing.append({"category": category, "rel": rel})
            continue
        if held == "taken" or dst.exists():
            skipped += 1  # never overwrite a local file
            continue
        # Row 607 (R899): in the model cache, the COPIED bytes are judged before they take the live name (the same
        # hook as the folder path), and a file that cannot be judged is never placed.
        fmt_why: list[str | None] = [None]
        accept = functools.partial(_hf_accept, rel, fmt_why) if category == "hf_models" else ours.accept(rel) if category == "models" else None
        if category == "hf_models":
            hf_record_failed += _record_plan_once(tgt, rel, plan_by_repo, planned_repos)
        made_dirs: list[Path] = []
        try:
            copied = _restore_copy(src_path, dst, name_root=root, should_stop=should_stop, accept=accept, no_replace=True,
                                   made_dirs=made_dirs)
        except AlreadyPresent:
            skipped += 1  # placed without overwriting (see ``_place_new`` for file systems without hard links)
            continue
        except RefusedFormat:
            if category == "models":
                _remove_made_dirs(made_dirs)
                refused.append({"category": category, "rel": rel, "why": f"model folder {ours.why}"})
                continue
            refused_format += 1
            refused.append({"category": category, "rel": rel, "why": f"model file format: {fmt_why[0]}"})
            hf_left.append((rel, str(fmt_why[0])))
            continue
        except NameUnusable:
            # R787 reads: a NAME this system cannot hold (too long, or a file where the artifact needs a
            # folder) refuses that one member; any other failure (a full disk) still stops, as before.
            refused.append({"category": category, "rel": rel, "why": "a name that cannot be used here"})
            if category == "hf_models":
                hf_left.append((rel, HF_REFUSED_NAME))
            continue
        except OSError as exc:
            if category != "models" or ours.stops_all(exc):
                raise
            # The models never cost the rest of the restore: said by a fixed code, and what comes after them is placed.
            _remove_made_dirs(made_dirs)
            refused.append({"category": category, "rel": rel, "why": f"model folder {ours.failed(rel, exc)}"})
            continue
        if not copied:
            stopped = True
            break
        placed += 1
        if category == "models":
            ours.placed(rel)
        placed_bytes += src_path.stat().st_size
        if category == "hf_models" and _hf_weight(rel):
            hf_weights_restored += 1
    hf_record_failed += _record_hf_left(tgt, _for_repos(hf_left + hf_plan, planned_repos))
    if ours.why:
        refused_targets["models"] = ours.why
    return {
        "placed": placed,
        # Row 615: model weight files placed from the backup; their contents are checked for format only.
        "hf_weights_restored": hf_weights_restored,
        "hf_record_failed": hf_record_failed,  # row 612
        "placed_bytes": placed_bytes,
        "skipped": skipped,
        "refused": refused[:_PROBLEM_CAP],
        "refused_total": len(refused),
        # Row 607 (R899): of those, model-cache files left out for their format (each listed in ``refused``).
        "refused_format_total": refused_format,
        # Row 613 (R904): of those, members whose place lies inside another category's live folder.
        "refused_overlap_total": refused_overlap,
        # Row 621: of those, members not of their category's own shape, and members whose place is a reserved folder.
        "refused_shape_total": refused_shape,
        "refused_reserved_total": refused_reserved,
        # Of those, models that a folder of the live store, which this app may not look into, may already hold.
        "refused_closed_total": refused_closed,
        "missing": missing[:_PROBLEM_CAP],
        "missing_total": len(missing),
        "stopped": stopped,
        # R787: what the person did not tick stays in the artifact; a cache folder that could not take
        # the models makes the restore incomplete, as does any refused or missing member.
        "hf_not_chosen": hf_not_chosen,
        "refused_targets": refused_targets,
        # Models went to the app's own folder, because this app cannot write to another one with models.
        "models_beside_another": ours.beside_another(),
        # Of those, the models whose name that other folder gives to a different model. Both are kept.
        "models_same_name": ours.same_name,
        "models_same_name_list": ours.same_name_list,
        "incomplete": bool(refused or missing or stopped),
        "method": (
            "Files carried inside the artifact are placed additively: an existing local "
            "file is kept and counted in `skipped`, never replaced. Their bytes were "
            "checksum-verified against the signed manifest during reassembly, so they "
            "are not re-hashed here."
        ),
    }


def _same_file(opened: os.stat_result, checked: os.stat_result) -> bool:
    """Whether the file opened is the one that was checked.

    Device and inode on POSIX. On Windows ``lstat`` and ``fstat`` can read the file id by two routes
    that need not agree on every file system (ReFS, Dev Drive), and a mismatch there would refuse every
    member of a sound backup, so the size stands in; the real-path and link-on-the-way checks made just
    before the open carry the rest there."""
    if os.name == "nt":
        return opened.st_size == checked.st_size
    return (opened.st_dev, opened.st_ino) == (checked.st_dev, checked.st_ino)


def _same_file_again(opened: os.stat_result, checked: os.stat_result, src: Path) -> bool:
    """A second look by name when the inode moved (POSIX): FAT32, exFAT, a CIFS share mounted
    ``noserverino`` or a FUSE file system without ``use_ino`` make an inode number up when a file is
    loaded, and it can change if the kernel drops the file in between -- likely while tens of GB are
    copied. A sound member would then be refused at random. So the name is looked at again: it must
    still not be a link, be a regular file on the same device as the one checked, with the size
    checked, and now carry the inode that was opened. A swap would have to win this look too, which
    is the same race as the stated limit, never a wider one."""
    if os.name == "nt" or opened.st_dev != checked.st_dev or opened.st_size != checked.st_size:
        return False
    try:
        now = os.lstat(src)
    except OSError:
        return False
    return (stat.S_ISREG(now.st_mode) and not is_link_stat(now)
            and (now.st_dev, now.st_ino) == (opened.st_dev, opened.st_ino))


def _linked_way(root: Path, root_real: str, it: BackupItem) -> tuple[str, str] | None:
    """The first folder below ``root`` on ``it``'s way that is a link, or that leads out of ``root``:
    ``(its path inside the backup folder, where it really points)``. ``None`` when the way is plain."""
    rel_parent = Path(it.category) / Path(it.rel).parent
    if not link_on_the_way(root, rel_parent) and stays_inside(root / rel_parent, root_real):
        return None
    cur = root
    for part in rel_parent.parts:
        cur = cur / part
        if is_link(cur) or not stays_inside(cur, root_real):
            break
    return (cur.relative_to(root).as_posix(), os.path.realpath(cur))


def _hf_accept(rel: str, why: list[str | None], tmp: Path) -> str | None:
    """Row 607: the reason code a finished model-cache copy may not take its live name, or ``None`` (also kept in
    ``why[0]``, so the caller names it without reading the exception)."""
    try:
        why[0] = hf_file_refusal(tmp, rel)
    except Exception:  # noqa: BLE001 - a crafted file (JSON nested past the recursion limit) refuses itself, never the restore
        why[0] = HF_REFUSED_BINARY
    return why[0]


def _repo_of(rel: str) -> str:
    live = hf_live_rel(rel)
    return live.split("/", 1)[0] if live else ""


def _plan_by_repo(plan: list[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for rel, why in plan:
        if repo := _repo_of(rel):
            out.setdefault(repo, []).append((rel, why))
    return out


def _hf_weight(rel: str) -> bool:
    """Row 615: whether a model-cache member is a weight file (safetensors or GGUF), whose contents a restore checks
    for format only."""
    return rel.lower().endswith((".safetensors", ".gguf"))


def _record_plan_once(tgt: dict[str, Path], rel: str, plan_by_repo: dict, planned_repos: set[str]) -> int:
    """Row 612: before the first file of a model is copied, record every file of that model the restore means to
    place (its folder is made if missing). Once per model; a model the restore never reaches is never touched."""
    repo = _repo_of(rel)
    if not repo or repo in planned_repos:
        return 0
    planned_repos.add(repo)
    return _record_hf_left(tgt, plan_by_repo.get(repo) or [(rel, HF_NOT_RESTORED)], create=True)


def _for_repos(entries: list[tuple[str, str]], repos: set[str]) -> list[tuple[str, str]]:
    """Only the models this restore began to place: a model it never reached keeps its folder and record untouched."""
    return [(r, w) for r, w in entries if _repo_of(r) in repos]


def _record_hf_left(tgt: dict[str, Path], hf_left: list[tuple[str, str]], *, create: bool = False,
                    done: Iterable[tuple[str, str]] = ()) -> int:
    """Row 612 (R903): write each model's record of the files this restore means to place (``create``, before) or
    left out (after; see :func:`~src.backup.hf_layout.record_hf_left_out`). A record that cannot be written is logged
    and counted per model folder; the restore result lists the files either way."""
    import logging

    root = tgt.get("hf_models")
    if not hf_left or root is None:
        return 0
    try:
        failed = record_hf_left_out(root, hf_left, create=create, done=[r for r, _w in done])
    except Exception as exc:  # noqa: BLE001 - a record must never fail the restore; say so instead
        log_failure(logging.getLogger(__name__), "model cache record: not written", exc, level=logging.WARNING)
        return len({(hf_live_rel(r) or "").split("/", 1)[0] for r, _w in hf_left})
    if failed:
        log_failure(logging.getLogger(__name__), "model cache record: not written", OSError(f"{failed} model folder(s)"),
                    level=logging.WARNING)
    return failed


class RefusedFormat(Exception):
    """Row 607 (R899): a model-cache file whose format a restore does not place (the reason code is the accept hook's)."""


class CopyMismatch(Exception):
    """The copied bytes do not hash to the sha256 the backup recorded: the copy is removed before it takes its name."""


class NameUnusable(Exception):
    """The destination's name cannot exist on this system (too long, or a name the drive refuses): that one member is
    given up. Raised in place of the failure, so nothing of its words travels."""


class TempNameTaken(Exception):
    """Every temporary name a copy drew was already taken by another file (none of them is touched): the member is
    given up and counted as not read, reason ``temp-name-taken``."""


class AlreadyPresent(Exception):
    """A file appeared at the live name during the copy: it is kept, and the copy is removed (counted as skipped)."""


class LinkedBackupFolder(OSError):
    """A folder inside the chosen backup folder is a link: the backup stops rather than write through it."""


class SourceChanged(OSError):
    """A restore member is no longer the file that was checked (R779): it was swapped after the look."""


class SourceUnreadable(OSError):
    """A restore member that could not be READ (R778). Never a destination failure: a full disk or a
    live folder that cannot be written still stops the restore with an error, because every file after
    it would fail the same way. Each subclass is one fixed reason; the system's own words are dropped."""


class UnreadDenied(SourceUnreadable):
    """The system refused to let the file be read (permissions, or a file another program holds locked)."""


class UnreadGone(SourceUnreadable):
    """The file was listed, then was no longer there when it was read."""


class UnreadNotAFile(SourceUnreadable):
    """The name no longer stands for a regular file."""


class UnreadFailed(SourceUnreadable):
    """Reading failed part-way, or for another reason (a damaged drive, a disconnected device)."""


#: R778's fixed reason codes, by class. A folder that could not be listed has its own code.
UNREAD_WHY: dict[type, str] = {
    UnreadDenied: "denied",
    UnreadGone: "gone",
    UnreadNotAFile: "not-a-file",
    UnreadFailed: "read-failed",
}
UNREAD_FOLDER = "folder-unlisted"
#: A member whose name this system cannot hold (too long, or a name the drive refuses): never placed, the restore goes on.
UNREAD_NAME = "name"
#: A member given up because every temporary name drawn for it was taken (:class:`TempNameTaken`).
UNREAD_TEMP_TAKEN = "temp-name-taken"


def _unread_of(cls: type) -> SourceUnreadable:
    """The fixed R778 class for an ``OSError`` class met while READING a member."""
    if issubclass(cls, PermissionError):
        return UnreadDenied("permission denied")
    if issubclass(cls, FileNotFoundError):
        return UnreadGone("no longer there")
    if issubclass(cls, (IsADirectoryError, NotADirectoryError)):
        return UnreadNotAFile("not a file")
    return UnreadFailed("could not be read")


def _process_can_open() -> bool:
    """Whether this process can still open a file at all. Asked only after a source failed: when the
    process itself is out of file handles, every file after this one would fail the same way, so the
    restore stops with that error instead of marking the rest unread one by one. Answered by trying,
    since the error's own number is not read (the sink rule). Stated limit: an open refused for lack of
    memory is not told apart this way (opening the null device usually still succeeds), so it is
    counted against that one file."""
    try:
        fd = os.open(os.devnull, os.O_RDONLY)
    except OSError:
        return False
    os.close(fd)
    return True


def _now_a_link(path: Path) -> bool:
    """``is_link`` for a name whose open just failed; a name that cannot even be looked at is not
    known to be a link, and its open failure is reported as such."""
    try:
        return is_link(path)
    except OSError:
        return False


#: R783: whether this system can walk a folder by handle and open every name relative to its folder
#: without following a link (the pieces ``os.fwalk`` and ``openat`` stand on: handle-relative open, stat
#: and listing, O_NOFOLLOW, O_DIRECTORY). Decided by what the system offers, never by its name: where any
#: piece is missing (Windows has no ``dir_fd``), the restore keeps R779's checks by path and their stated
#: limit.
_FD_RELATIVE = bool(
    os.open in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.scandir in os.supports_fd
    and os.stat in os.supports_follow_symlinks
    and getattr(os, "O_NOFOLLOW", 0)
    and getattr(os, "O_DIRECTORY", 0)
)


def _fd_open_error(name: str, dir_fd: int, cls: type) -> OSError | None:
    """What a failed fd-relative open of ``name`` (raising ``cls``) means for the restore: a link there is
    refused, as R779 refuses it (``SourceChanged``); anything else is counted as not read with R778's fixed
    reason; ``None`` when the process itself is out of file handles, and the restore stops with the error."""
    try:
        if is_link_stat(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)):
            return SourceChanged("a name on the way became a link after it was checked")
    except OSError:
        pass
    if not _process_can_open():
        return None
    return _unread_of(cls)


def _open_member_fd(backup_root: Path, cat: str, cat_st: os.stat_result, rel: PurePosixPath) -> int:
    """R783: open one restore member ONE NAME AT A TIME from the category folder, each name opened relative
    to the folder handle before it and never followed if it is a link (``O_NOFOLLOW``; ``O_DIRECTORY`` for
    the folders on the way). A folder swapped for a link between the walk and this open is refused here, by
    the system, at the moment of the open -- not by a look made before it, which is the window R779 could
    only narrow.

    The category folder is opened by its path, without following it, and must be the folder that was
    walked (the backup folder above it is the place the person chose and may be a link, as R779 measures
    it; only passing through it is needed). At most two handles are held at once, whatever the depth, and
    every one but the returned one is closed."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        cur = os.open(backup_root / cat, dir_flags)
    except OSError as exc:
        if _now_a_link(backup_root / cat):
            raise SourceChanged("the category folder became a link after it was walked") from None
        if not _process_can_open():
            raise
        raise _unread_of(type(exc)) from None
    try:
        try:
            same = os.path.samestat(os.fstat(cur), cat_st)
        except OSError:
            same = False
        if not same and not _same_folder_again(cur, cat_st, backup_root / cat):
            raise SourceChanged("the category folder changed after it was walked")
        for name in rel.parent.parts:
            try:
                nxt = os.open(name, dir_flags, dir_fd=cur)
            except OSError as exc:
                err = _fd_open_error(name, cur, type(exc))
                if err is None:
                    raise
                raise err from None
            os.close(cur)
            cur = nxt
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            return os.open(rel.name, flags, dir_fd=cur)
        except OSError as exc:
            err = _fd_open_error(rel.name, cur, type(exc))
            if err is None:
                raise
            raise err from None
    finally:
        os.close(cur)


def _same_folder_again(fd: int, walked: os.stat_result, path: Path) -> bool:
    """The category folder's second look when its inode moved, as ``_same_file_again`` does for a file:
    FAT32, exFAT, a CIFS share mounted ``noserverino`` or FUSE without ``use_ino`` make a folder's inode
    number up again when the kernel drops it, likely during a long copy, which would refuse every member of
    a sound backup. Accepted only on the same device, with the name still a folder and not a link, carrying
    the inode of the folder just opened. A swap would have to win this look too."""
    try:
        opened = os.fstat(fd)
        now = os.lstat(path)
    except OSError:
        return False
    return (opened.st_dev == walked.st_dev and stat.S_ISDIR(now.st_mode) and not is_link_stat(now)
            and (now.st_dev, now.st_ino) == (opened.st_dev, opened.st_ino))


def _open_dir_chain(root_fd: int, parts: tuple[str, ...]) -> int | None:
    """The folder ``parts`` below ``root_fd``, opened one name at a time without following a link, holding
    at most two handles; ``None`` when any name on the way cannot be opened as a folder (a link included)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    cur = root_fd
    try:
        for p in parts:
            nxt = os.open(p, flags, dir_fd=cur)
            if cur != root_fd:
                os.close(cur)
            cur = nxt
    except OSError:
        if cur != root_fd:
            os.close(cur)
        return None
    return cur


def _fd_walk(top: str):
    """R783: ``os.walk``'s shape (top-down, ``dirnames`` pruned in place), walked BY HANDLE. Every folder is
    reached from the category folder's handle one name at a time with ``O_NOFOLLOW | O_DIRECTORY`` and
    listed through its own handle. Yields ``(dirpath, dirnames, names, dir_fd)``; ``dir_fd`` is valid until
    the next item.

    Written here rather than taken from ``os.fwalk`` (the reads of this change): ``os.fwalk`` RAISES where
    ``os.walk`` passes over -- a category folder that cannot be opened, a listing that fails part-way on a
    damaged drive, a folder nested deeper than the process has handles for, since it holds one handle per
    level. Here, as with ``os.walk``, a folder that cannot be opened or listed is never handed back and the
    caller counts it as not listed (R778); and each folder is reopened from the category folder's handle
    rather than kept open below its parent, so at most three handles are open whatever the depth. An entry
    is sorted by its own type, never by what a link points at, so a link always lands in ``names``, where
    the caller counts it; an entry whose type cannot be read lands there too and is counted as unread by
    the caller's look."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        root = os.open(top, flags)
    except OSError:
        return
    try:
        stack: list[tuple[str, ...]] = [()]
        while stack:
            parts = stack.pop()
            fd = root if not parts else _open_dir_chain(root, parts)
            if fd is None:
                if not _process_can_open():  # asked while the walk still holds its handles
                    raise OSError("this process could not open any file while listing the backup")
                continue  # never handed back: the caller counts it as not listed
            try:
                dirnames: list[str] = []
                names: list[str] = []
                try:
                    with os.scandir(fd) as it:
                        for entry in it:
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                            except OSError:
                                is_dir = False
                            (dirnames if is_dir else names).append(entry.name)
                except OSError:
                    if not _process_can_open():
                        raise OSError("this process could not open any file while listing the backup") from None
                    continue  # could not be listed: never handed back, as os.walk does
                yield os.path.join(top, *parts), dirnames, names, fd
                stack.extend(parts + (n,) for n in reversed(dirnames))
            finally:
                if fd != root:
                    os.close(fd)
    finally:
        os.close(root)


def _category_swapped(cat_root: Path, cat_real: str) -> bool:
    """Whether the category folder is now a link, or (where the system gives folders a stable identity)
    no longer the folder its resolved path names. A folder that cannot be looked at counts as swapped."""
    try:
        st = os.lstat(cat_root)
        if is_link_stat(st):
            return True
        return os.name != "nt" and not os.path.samestat(st, os.stat(cat_real))
    except OSError:
        return True


def _category_members(
    cat_root: Path, unread: list[tuple[str, str]] | None = None, linked_files: list[str] | None = None
) -> tuple[list[tuple[Path, os.stat_result]], int]:
    """The regular files a restore may copy from one category folder, each with the ``lstat`` it was
    checked by, sorted, and the number of links met on the way (R779).

    Walked with ``os.walk`` (or, R783, by handle with ``_fd_walk``) and PRUNED here rather than by the walker's own rule, because ``rglob`` and
    ``os.walk`` both treat a Windows junction as a plain folder and would walk into it. A ``.oopart`` is
    skipped before its link check (a copy in progress, never a member), and a plain folder is entered
    whatever its name. Mirrors ``import_scan._dir_totals``, so the preview and the restore agree.

    R778: what could not be looked at is appended to ``unread`` as ``(relative path, reason code)`` --
    a folder that could not be listed (its files are unknown, so it is one entry), a sub-folder or a
    file whose own look was refused -- and the walk goes on. Row 612: ``linked_files`` receives the relative
    path of each FILE that is a link (never followed, never copied), so a restore can name what it left out."""
    members: list[tuple[Path, os.stat_result]] = []
    links = 0

    def _note(path: str, why: str) -> None:
        if unread is not None:
            unread.append((Path(path).relative_to(cat_root).as_posix(), why))

    # A folder the walk was told to enter but never handed back is one it could not list. Worked out
    # from the walk's own output rather than its error, so nothing of the system's words is read.
    to_enter: list[str] = [os.fspath(cat_root)]
    listed: set[str] = set()
    # R783: where the system can, the folders are walked BY HANDLE (``_fd_walk``) and every name is
    # looked at relative to its folder's handle, so a folder swapped for a link during the walk cannot
    # send it somewhere else. The files are opened the same way later (``_open_member_fd``).
    walk = (
        _fd_walk(os.fspath(cat_root))
        if _FD_RELATIVE
        else ((dp, dn, fn, None) for dp, dn, fn in os.walk(cat_root, followlinks=False))
    )

    def _look(dirpath: str, n: str, dir_fd: int | None) -> os.stat_result:
        if dir_fd is None:
            return os.lstat(os.path.join(dirpath, n))
        return os.stat(n, dir_fd=dir_fd, follow_symlinks=False)

    try:
        for dirpath, dirnames, names, dir_fd in walk:
            listed.add(dirpath)
            enter: list[str] = []
            for n in dirnames:
                try:
                    if dir_fd is None:
                        linked = is_link(os.path.join(dirpath, n))
                    else:
                        try:
                            linked = is_link_stat(_look(dirpath, n, dir_fd))
                        except FileNotFoundError:
                            linked = False
                except OSError:
                    if not _process_can_open():
                        raise
                    _note(os.path.join(dirpath, n), UNREAD_FOLDER)
                    continue
                if linked:
                    if not n.endswith(_PART_SUFFIX):
                        links += 1  # never follow -- see restore_folder_backup's docstring
                else:
                    enter.append(n)
            dirnames[:] = enter
            to_enter.extend(os.path.join(dirpath, n) for n in enter)
            for n in names:
                if n.endswith(_PART_SUFFIX):
                    continue
                fp = os.path.join(dirpath, n)
                try:
                    st = _look(dirpath, n, dir_fd)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if not _process_can_open():
                        raise
                    _note(fp, UNREAD_WHY[type(_unread_of(type(exc)))])
                    continue
                if is_link_stat(st):
                    links += 1
                    if linked_files is not None:
                        linked_files.append(Path(fp).relative_to(cat_root).as_posix())
                elif stat.S_ISREG(st.st_mode):
                    members.append((Path(fp), st))
    finally:
        walk.close()  # every folder handle is closed, even when the walk stops part-way
    for d in to_enter:
        if d not in listed:
            # One rule for what disappears while the folder is being LISTED: it was never a member, so
            # it is not counted (a file gone before its look is passed over the same way above). What
            # is gone after it was listed is counted as "no longer there" when its copy is tried.
            try:
                os.lstat(d)
            except FileNotFoundError:
                continue
            except OSError:
                pass
            # Out of file handles, ``os.walk`` passes over every folder it cannot open: that is the
            # process, not the backup, and every folder after it would read the same way. Stop.
            if not _process_can_open():
                raise OSError("this process could not open any file while listing the backup")
            rel = Path(d).relative_to(cat_root).as_posix()
            if unread is not None:
                unread.append(("" if rel == "." else rel, UNREAD_FOLDER))
    members.sort(key=lambda m: m[0])
    return members, links


def restore_folder_backup(
    src_root: str | os.PathLike,
    *,
    categories: Iterable[str] | None = None,
    targets: dict[str, Path] | None = None,
    progress_cb: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    sweep_under: Any = None,
) -> dict:
    """Copy a folder backup BACK into the live locations, ADDITIVELY: no file that is there is overwritten or removed,
    except the old temporary files of the next paragraph.

    LEFTOVER TEMPORARY FILES (row 731, R950). ``sweep_under`` is the restore claim this call runs under
    (:mod:`src.backup.restore_claim`). With it, and only while it holds the restore lock, each folder is swept once
    before the first copy into it: a regular file there whose name ends in the copy's ``.oopart``, last written more
    than 24 hours ago, is removed (:func:`_sweep_leftover_temps` states every rule). Without it nothing is removed. The
    result says what was found before, what was removed, what was kept and why, and what is there at the end.

    skip-if-present: a destination file that already EXISTS is never overwritten (so a
    differing local dump/blob is preserved). ``targets`` maps a category to its live
    directory (defaults: data_dir/wiki_dumps, data_dir/osm_regions, the Ollama store).
    Only ``categories`` (default: all present) are restored. Atomic per-file.

    CONTENT-VERIFIED WHILE COPYING (2026-09-07). Each file is hashed as it streams and
    the result matched against the sha256 the backup recorded when it WROTE those bytes;
    a mismatch is discarded with its temp file and reported in ``corrupt``, so a member
    that rotted on the external drive is never handed to the live data directory. The
    bytes are read either way, so that check costs nothing, and it is made BEFORE the copy takes
    its live name: a mismatching member never appears there. A file is then called verified only
    after it is read again from its live name and matches (:func:`_read_back`): that second read
    is the one cost. A file appearing at the live name during the copy is never overwritten (it is
    counted as skipped). Where no checksum was recorded
    (a backup written before they were), the file restores as before and is counted in
    ``restored_unverified`` -- an honest gap, not a silent pass.

    SYMLINKS ARE ALWAYS REFUSED, NEVER FOLLOWED (fixed 2026-07-25, transversal audit
    09): the backup source is untrusted input — the module's own top docstring states
    "a folder backup on an external drive... can be edited" — and ``write_folder_
    backup``/``_atomic_copy`` above NEVER create a symlink (every entry is a plain
    file written via a temp-file-then-rename). So a symlink discovered here is never
    something WE wrote; it can only be a hostile plant (or filesystem oddity), and
    ``Path.is_file()``/``open()`` both silently FOLLOW a symlink to whatever it points
    at — previously letting an attacker-controlled symlink inside e.g. ``wiki_dumps/``
    have an arbitrary locally-readable file's CONTENT copied into the live data
    directory under an innocuous filename (live-reproduced). ``Path.is_symlink()``
    uses ``lstat`` (never follows), so checking it first costs nothing and touches
    the symlink target not at all — mirroring the sibling ``verify_folder_backup``'s
    own ``_safe_member_path`` guard for the identical untrusted-input threat model.

    ONE UNREADABLE FILE DOES NOT STOP THE RESTORE (R778). A member the restore cannot READ -- refused
    by the system, gone since it was listed, no longer a file, a read that fails part-way, or a folder
    that cannot be listed -- is left out, counted in ``unread`` with one fixed reason code (never the
    system's words), and the restore goes on; ``incomplete`` is then true. Nothing of it reaches the
    live folder: the copy goes through a temp file that is removed, and an existing live file is never
    touched, so running the import again restores exactly what was missed. A failure on the WRITING
    side still stops the restore with an error, since every file after it would fail the same way,
    except among the Ollama models (:class:`_ModelsRestore`): theirs is said in ``refused_targets``. A
    folder backup holds no critical member: its four categories (``_CATEGORIES``) are wiki dumps, map
    extracts and AI models, never the main store or key material, so nothing here needs to stop the
    whole restore before anything is placed."""
    src = Path(src_root)
    cats = set(categories) if categories is not None else set(_CATEGORIES)
    ours = _ModelsRestore(targets, lambda: {
        p.relative_to(src / "models").as_posix(): p for p, _st in _category_members(src / "models")[0]})
    tgt = live_targets({**(targets or {}), "models": ours.to.path})

    refusal = folder_manifest_refusal(src)
    if refusal:  # row 1489: before anything is placed
        raise ValueError(refusal)
    # The checksums this backup recorded when it wrote the bytes. Empty for a backup
    # written before they existed, and for one whose manifest is missing or damaged --
    # in which case every file restores as before and is COUNTED as unverifiable, never
    # silently called sound.
    recorded = _recorded_digests(src)
    # R780: which files the current manifest lists at all. A file it does not list is restored as
    # before and counted per category, apart from "not content-verified".
    listing = _manifest_listing(src)
    unlisted: dict[str, int] = {}

    restored = skipped = refused_symlinks = refused_dest_links = refused_layout = 0
    refused_format_total = 0  # row 607: model-cache files left out for their format
    refused_format: list[dict] = []
    refused_categories: list[str] = []
    # R784: categories whose LIVE folder cannot take a restore on this computer, with one fixed reason.
    refused_targets: dict[str, str] = {}
    corrupt: list[dict] = []
    # Row 497 (R861): EVERY checksum refusal is counted; only the named list is capped.
    corrupt_total = 0
    # R778: what could not be READ. Counted and named like ``corrupt``, and the restore goes on.
    unread: list[dict] = []
    unread_total = 0
    unread_by_why: dict[str, int] = {}

    unread_folders = 0

    def _shown(rel: str) -> str:
        # A name that is not valid UTF-8 (a foreign drive) comes back from the system with lone surrogates,
        # which the JSON status responses cannot encode: replace them, so the result always renders.
        return rel.encode("utf-8", "surrogateescape").decode("utf-8", "replace")

    def _unread(cat: str, rel: str, why: str) -> None:
        # A folder that could not be listed is ONE entry whose files are unknown: counted apart, so
        # "N files not restored" never counts a folder of forty dumps as one file.
        nonlocal unread_total, unread_folders
        if why == UNREAD_FOLDER:
            unread_folders += 1
        else:
            unread_total += 1
        unread_by_why[why] = unread_by_why.get(why, 0) + 1
        if len(unread) < _PROBLEM_CAP:
            unread.append({"category": cat, "rel": _shown(rel), "why": why})

    unverifiable = 0
    stopped = False
    # Row 612 (R903): model-cache files that were meant to come back and did not, recorded in each model's folder so
    # the cache check never calls that model complete.
    hf_left: list[tuple[str, str]] = []
    # Every model file this restore means to place. A model's share is recorded just before its first file is copied
    # (never for a model the restore does not reach), so a stop, a refusal or a crash part-way leaves it recorded.
    hf_plan: list[tuple[str, str]] = []
    plan_by_repo: dict[str, list[tuple[str, str]]] = {}
    planned_repos: set[str] = set()
    hf_record_failed = 0
    hf_weights_restored = 0  # row 615
    territories = _Territories(tgt)
    refused_overlap = 0  # row 613
    refused_overlap_list: list[dict] = []
    refused_shape = 0  # row 621
    refused_shape_list: list[dict] = []
    refused_reserved = refused_closed = 0
    refused_reserved_list: list[dict] = []
    refused_closed_list: list[dict] = []
    changed_after_placing = 0  # placed, then found with other bytes when read again: never removed by this restore
    changed_after_placing_list: list[dict] = []
    placed_not_read_back = 0  # placed (its bytes matched before the rename), but it could not be read again
    placed_not_read_back_list: list[dict] = []
    placed_not_read_back_by_why: dict[str, int] = {}
    # The folders a copy was made into, each with its restore target: where leftover temp files are swept and counted.
    visited: dict[Path, Path] = {}
    leftovers = _new_leftover_tally()  # row 731: found, removed and kept by the sweeps of those folders
    hf_done: list[str] = []  # model files this restore placed (verified where it could) or found placed during the copy
    for cat in _CATEGORIES:
        if cat not in cats:
            continue
        cat_root = src / cat
        dest_dir = tgt.get(cat)
        if dest_dir is None:
            continue
        # R779: the CATEGORY FOLDER ITSELF is checked without following it. ``is_dir()`` and
        # ``rglob`` both follow a link at this level, so a backup whose ``wiki_dumps`` was a link
        # to some other place on the machine had that place's files copied into the live data
        # folder. A junction or other reparse point counts as a link too (Windows).
        try:
            linked_cat = is_link(cat_root)
            is_folder = linked_cat or stat.S_ISDIR(os.stat(cat_root).st_mode)
        except FileNotFoundError:
            continue
        except OSError:
            if not _process_can_open():
                raise  # the process, not the backup: stop
            # R778: the category folder itself could not be looked at. Nothing in it was restored.
            _unread(cat, "", UNREAD_FOLDER)
            continue
        if linked_cat:
            refused_categories.append(cat)
            continue
        if not is_folder:
            continue
        if cat == "hf_models":
            # R784: the hub cache folder as it resolves HERE; one that cannot be used leaves the whole
            # category out with its reason, and the restore is incomplete.
            why_target = hf_target_refusal(dest_dir)
            if why_target is not None:
                refused_targets[cat] = why_target
                continue
        # Containment is measured from where the folders really are: the backup folder the person
        # picked may itself be a link (their choice), and so may a live data folder they moved.
        cat_real = os.path.realpath(cat_root)
        dest_real = os.path.realpath(dest_dir)
        # The folder measured must be the folder that was checked: a drive that swaps the category
        # folder for a link between the check above and the line before would otherwise have the
        # containment measured from the link's target. Checked again after the walk, and the category
        # folder is part of every member's way below (the check-then-open window stays narrowed, not closed).
        if _category_swapped(cat_root, cat_real):
            refused_categories.append(cat)
            continue
        try:
            cat_st = os.lstat(cat_root)
            cat_dev = cat_st.st_dev
        except OSError:
            refused_categories.append(cat)
            continue
        not_listed: list[tuple[str, str]] = []
        linked_files: list[str] = []
        members, linked_here = _category_members(cat_root, not_listed, linked_files)
        if _category_swapped(cat_root, cat_real):
            refused_categories.append(cat)
            continue
        refused_symlinks += linked_here
        for rel_s, why in not_listed:
            _unread(cat, rel_s, why)
        if cat == "hf_models":
            # Row 612: recorded BEFORE anything is placed, so a restore that is stopped, refuses a file for any
            # reason, or dies part-way leaves each file it did not place on its model's record.
            planned = [p.relative_to(cat_root).as_posix() for p, _s in members]
            planned += linked_files + [r for r, why in not_listed if why != UNREAD_FOLDER]
            hf_plan = [(r, HF_NOT_RESTORED) for r in planned if hf_member_allowed(r)]
            # Written before a model's first file is placed with a reason kept while the file is on the disk, so a
            # restore killed after placing a file and before reading it again leaves the file on the record.
            plan_by_repo = _plan_by_repo([(r, HF_NOT_YET_VERIFIED) for r, _w in hf_plan])
        for p, seen in members:
            rel = p.relative_to(cat_root)
            if name_unsafe_here(rel.as_posix()):
                # row 601: a drive another system wrote (ntfs-3g, a network share) can list "a:b" or "name." on Windows,
                # which reads and writes a stream or another file there; said as not restored, never placed
                _unread(cat, rel.as_posix(), "not-a-file")
                continue
            if cat == "hf_models" and not hf_member_allowed(rel.as_posix()):
                refused_layout += 1  # R777: only the model cache's own layout is ever placed
                continue
            # Belt and braces: whatever the walk handed back, no part of the way from the BACKUP folder
            # to the member -- the category folder included -- may be a link, and its real path may not
            # leave the folder.
            # A member on ANOTHER device than the category folder was reached through something that
            # is not a plain folder of the backup: a drive that answers "folder" to the checks and
            # "link" to the walk or the open (a hostile FUSE device can) would otherwise hand over a
            # file from the machine itself, with the open's own identity check agreeing, since both
            # looked at that same file. Refused. R783: where the system can (``_FD_RELATIVE``), the open
            # itself goes from the category folder one name at a time by handle with O_NOFOLLOW, so a folder swapped for a
            # link after these checks is refused AT the open. STATED LIMIT, where it cannot (Windows):
            # a racer on the SAME file system as the files it wants read (any local program) can still
            # swap a folder on the way between these checks and the open.
            if seen.st_dev != cat_dev:
                refused_symlinks += 1
                continue
            try:
                linked_way = link_on_the_way(src, Path(cat) / rel.parent)
            except OSError as exc:
                if not _process_can_open():
                    raise
                _unread(cat, rel.as_posix(), UNREAD_WHY[type(_unread_of(type(exc)))])
                continue
            if linked_way or not stays_inside(p, cat_real):
                refused_symlinks += 1
                continue
            # R784: in the model cache, the leading ``hub/`` is the hub cache folder itself.
            if cat == "hf_models":
                live_rel = hf_live_rel(rel.as_posix())
                if live_rel is None:  # pragma: no cover - hf_member_allowed refused it above
                    refused_layout += 1
                    continue
                rel_live = Path(live_rel)
            else:
                rel_live = rel
            dst = dest_dir / rel_live
            # R779, the destination side: never write THROUGH a link. A link anywhere between the
            # live folder and the file (a sub-folder, or the file's own name) is refused, and the
            # resolved destination must stay inside the live folder.
            # R787 reads: a link AT the file's own name is that file already present (a Hugging Face
            # cache's snapshot entries are links into its blobs): kept and counted as skipped, never
            # written through. A link in a folder on the way is still refused.
            held = ours.held(rel.as_posix()) if cat == "models" else None
            if held == "closed":
                refused_closed += 1
                if len(refused_closed_list) < _PROBLEM_CAP:
                    refused_closed_list.append({"category": cat, "rel": _shown(rel.as_posix())})
                continue
            if held == "refused":
                continue  # why is said once for all of them, in ``refused_targets``
            if link_on_the_way(dest_dir, rel_live.parent) or not stays_inside(dst.parent, dest_real):
                refused_dest_links += 1
                continue
            into = territories.into(cat, dst)
            if into is not None:
                # Row 613 (R904): never through one category into another's live folder. Checked before anything
                # is made, so not even a folder of the other category is created.
                refused_overlap += 1
                if len(refused_overlap_list) < _PROBLEM_CAP:
                    refused_overlap_list.append({"category": cat, "rel": _shown(rel.as_posix()), "into": into})
                continue
            # Row 621: only a file of the category's own shape, and never into a folder another program runs from.
            # Checked before anything is made, as the row 613 check above.
            if not member_shape_ok(cat, rel.as_posix()):
                refused_shape += 1
                if len(refused_shape_list) < _PROBLEM_CAP:
                    refused_shape_list.append({"category": cat, "rel": _shown(rel.as_posix())})
                continue
            reserved = territories.reserved(cat, dst)
            if reserved is not None:
                refused_reserved += 1
                if len(refused_reserved_list) < _PROBLEM_CAP:
                    refused_reserved_list.append({"category": cat, "rel": _shown(rel.as_posix()), "into": reserved})
                continue
            if held == "taken" or os.path.islink(dst) or dst.exists():
                skipped += 1  # never overwrite a local file
                continue
            want = recorded.get((cat, rel.as_posix(), seen.st_size))
            # VERIFY WHILE COPYING, and only commit the copy if it matches. The bytes
            # are read either way, so the check is free; the temp file is what makes
            # "refuse" possible at all -- a corrupt member is discarded before it can
            # land in the live data directory. Without this a dump that rotted on the
            # external drive was restored silently, and the app then read it as its own.
            h = hashlib.sha256() if want is not None else None
            made_dirs: list[Path] = []
            try:
                opener: Callable[[], int] | None = None
                if _FD_RELATIVE:  # R783: opened by folder handle, never by the path checked above
                    opener = functools.partial(_open_member_fd, src, cat, cat_st, PurePosixPath(rel.as_posix()))

                # Row 607 (R899): in the model cache, the COPIED bytes are what is judged (never a second read of
                # the backup drive, which could answer differently), before the copy takes its live name.
                fmt_why: list[str | None] = [None]
                accept = functools.partial(_hf_accept, rel.as_posix(), fmt_why) if cat == "hf_models" else ours.accept(rel.as_posix()) if cat == "models" else None
                if cat == "hf_models":
                    hf_record_failed += _record_plan_once(tgt, rel.as_posix(), plan_by_repo, planned_repos)
                if dst.parent not in visited:
                    visited[dst.parent] = dest_dir
                    # Row 731 (R950): once per folder, before the first copy into it, so its own temp files are never met.
                    _sweep_leftover_temps(dest_dir, dst.parent, sweep_under, leftovers)
                done = _restore_copy(p, dst, name_root=dest_dir, should_stop=should_stop, digest=h, nofollow_src=True,
                                     expect=seen, opener=opener, accept=accept, want_digest=want, no_replace=True,
                                     made_dirs=made_dirs)
            except AlreadyPresent:
                skipped += 1  # never overwrite a local file, even one that appeared during the copy
                if cat == "hf_models":
                    hf_done.append(rel.as_posix())
                continue
            except TempNameTaken:
                _unread(cat, rel.as_posix(), UNREAD_TEMP_TAKEN)
                if cat == "hf_models":
                    hf_left.append((rel.as_posix(), HF_NOT_RESTORED))
                continue
            except CopyMismatch:
                corrupt_total += 1  # never placed: the live name did not appear
                if len(corrupt) < _PROBLEM_CAP:
                    corrupt.append({"category": cat, "rel": _shown(rel.as_posix())})
                if cat == "hf_models":
                    hf_left.append((rel.as_posix(), HF_CORRUPT))
                continue
            except RefusedFormat:
                if cat == "models":
                    _remove_made_dirs(made_dirs)
                    continue  # its files are not all there: said in ``refused_targets``
                refused_format_total += 1
                if len(refused_format) < _PROBLEM_CAP:
                    refused_format.append({"category": cat, "rel": _shown(rel.as_posix()), "why": str(fmt_why[0])})
                hf_left.append((rel.as_posix(), str(fmt_why[0])))
                continue
            except SourceChanged:
                refused_symlinks += 1  # swapped for something else after it was looked at: not read
                if cat == "hf_models":
                    hf_left.append((rel.as_posix(), HF_REFUSED_UNREAD))
                continue
            except SourceUnreadable as exc:
                # R778: this one file could not be read. Nothing of it reached the live folder (the
                # temp is gone, the live name never appeared), so a later run restores exactly it.
                _unread(cat, rel.as_posix(), UNREAD_WHY.get(type(exc), "read-failed"))
                if cat == "hf_models":
                    hf_left.append((rel.as_posix(), HF_REFUSED_UNREAD))
                continue
            except NameUnusable:
                # A NAME this system cannot hold refuses that one member, as in the artifact path; any other failure
                # on the writing side (a full disk) still stops the restore.
                _remove_made_dirs(made_dirs)  # only the folders this member's copy created, and only while empty
                _unread(cat, rel.as_posix(), UNREAD_NAME)
                if cat == "hf_models":
                    hf_left.append((rel.as_posix(), HF_REFUSED_NAME))
                continue
            except OSError as exc:
                if cat != "models" or ours.stops_all(exc):
                    raise
                # The models never cost the rest of the restore: said by a fixed code, and the next category goes on.
                _remove_made_dirs(made_dirs)
                ours.failed(rel.as_posix(), exc)
                continue
            if not done:
                stopped = True
                break
            if want is not None:
                # A file is called verified only after it is read again from its live name. That read never removes
                # anything: the bytes matched the recorded checksum before the file took its name.
                status, why = _read_back(dst, want, seen.st_size, should_stop)
                if status == "changed":
                    changed_after_placing += 1
                    if len(changed_after_placing_list) < _PROBLEM_CAP:
                        changed_after_placing_list.append({"category": cat, "rel": _shown(rel.as_posix())})
                    if cat == "hf_models":
                        hf_left.append((rel.as_posix(), HF_CHANGED_AFTER_PLACING))
                    continue
                if status in ("not-read", "stopped"):
                    placed_not_read_back += 1
                    placed_not_read_back_by_why[why] = placed_not_read_back_by_why.get(why, 0) + 1
                    if len(placed_not_read_back_list) < _PROBLEM_CAP:
                        placed_not_read_back_list.append({"category": cat, "rel": _shown(rel.as_posix()), "why": why})
                    if cat == "hf_models":
                        hf_left.append((rel.as_posix(), HF_NOT_READ_BACK))
                    if status == "stopped":
                        stopped = True
                        break
                    continue
            if want is None:
                unverifiable += 1  # an unlisted file has no recorded checksum either, so it counts here too
            if listing is None or rel.as_posix() not in listing.get(cat, ()):
                unlisted[cat] = unlisted.get(cat, 0) + 1
            restored += 1
            if cat == "models":
                ours.placed(rel.as_posix())
            if cat == "hf_models":
                hf_done.append(rel.as_posix())  # placed, and read again where a checksum was recorded
                if _hf_weight(rel.as_posix()):
                    hf_weights_restored += 1
            if progress_cb is not None:
                progress_cb({"restored": restored, "skipped": skipped})
        if stopped:
            break
    if ours.why:
        refused_targets["models"] = ours.why
    hf_record_failed += _record_hf_left(tgt, _for_repos(hf_left + hf_plan, planned_repos),
                                        done=_for_repos([(r, "") for r in hf_done], planned_repos))
    leftovers_uncounted: dict[str, int] = {}
    leftover_temps, leftover_temp_bytes = _count_leftover_temps(visited, leftovers_uncounted)
    return {
        "src": str(src),
        # Row 612: models whose folder could not be told which files are missing (each logged).
        "hf_record_failed": hf_record_failed,
        "restored": restored,
        # Row 615: of those, model weight files (safetensors, GGUF); their contents are checked for format only.
        "hf_weights_restored": hf_weights_restored,
        "skipped": skipped,
        "refused_symlinks": refused_symlinks,
        # R779: category folders that are links. NOTHING in them was restored, so the restore is
        # incomplete -- the person restores them by copying the real folder into the backup.
        "refused_categories": refused_categories,
        # R784: categories whose live folder cannot take a restore here, ``{category: reason code}``
        # (HF_TARGET_*). Nothing of them was restored.
        "refused_targets": refused_targets,
        # Models went to the app's own folder, because this app cannot write to another one with models.
        "models_beside_another": ours.beside_another(),
        # Of those, the models whose name that other folder gives to a different model. Both are kept.
        "models_same_name": ours.same_name,
        "models_same_name_list": ours.same_name_list,
        # R779: files not placed because a link sat on the way to their place in the live folder.
        "refused_dest_links": refused_dest_links,
        # A member link was never written by a backup, but its place in the restore is still empty:
        # any link refusal means the restore did not bring back everything the folder showed.
        # Row 497 (R861, R778): a file refused for its checksum was not restored either, so it makes the restore incomplete.
        "incomplete": bool(refused_categories or refused_targets or refused_dest_links or refused_symlinks or unread_total or unread_folders
                           or refused_layout or corrupt_total or refused_format_total or refused_overlap
                           or refused_shape or refused_reserved or refused_closed or changed_after_placing or placed_not_read_back),
        # Row 613 (R904): members whose place lies inside ANOTHER category's live folder (the person pointed two of
        # them at overlapping places). Never placed there; each named with the folder it would have entered.
        "refused_overlap": refused_overlap,
        "refused_overlap_list": refused_overlap_list,
        # Row 621: members whose name is not a file the app writes in their category (a wiki dump's official name, a
        # map region's extract, an Ollama blob or manifest), and members whose place lies in a folder another program
        # runs from (a Hugging Face home outside its hub, the vLLM install), each with that folder's name.
        "refused_shape": refused_shape,
        "refused_shape_list": refused_shape_list,
        "refused_reserved": refused_reserved,
        "refused_reserved_list": refused_reserved_list,
        # Models that a folder of the live store, which this app may not look into, may already hold: never placed.
        "refused_closed": refused_closed,
        "refused_closed_list": refused_closed_list,
        # R777: files in the model-cache folder outside the shape the backup writes there (hidden names,
        # anything outside hub/models--*/refs|snapshots). Never placed in the Hugging Face home.
        "refused_layout": refused_layout,
        # Row 607 (R899): model-cache files that are not safetensors, GGUF or text (told by bytes and name), never
        # placed, each named with its reason code (hf_layout.HF_REFUSED_*); the true count past the list's cap.
        "refused_format_total": refused_format_total,
        "refused_format": refused_format,
        # R778: files (or folders, whose files are unknown) that could not be READ, each with one fixed
        # reason code. Not restored; the rest of the restore went on. Names stay on this machine: the
        # run journal and the diagnostics carry the count only.
        "unread_total": unread_total,  # FILES that could not be read
        "unread_folders": unread_folders,  # folders that could not be listed: their files are unknown
        "unread_by_why": unread_by_why,  # every one counted, past the named list's cap
        "unread": unread,
        # A file whose bytes did not match the checksum this backup recorded for it. NOT
        # restored: the copy is removed before it takes its live name, so the live data
        # directory never receives it. Named, so the operator can re-download exactly those.
        # Row 497 (R861): the true count, past the named list's cap (``corrupt`` holds at most _PROBLEM_CAP names).
        "corrupt_refused": corrupt_total,
        "corrupt": corrupt,
        # Restored, but with no recorded checksum to check against (a pre-2026-09-07
        # backup, or a manifest that could not be read). A gap, published as a gap:
        # these were NOT content-verified and must not be counted as if they were.
        "restored_unverified": unverifiable,
        # R780: restored, but not listed in this backup's CURRENT manifest, per category. They may come
        # from an earlier or interrupted backup pass (a stopped pass keeps the previous manifest, and a
        # file removed from the live folder since an earlier pass stays on the drive); counted apart
        # from "not content-verified", never refused, since the manifest proves no origin.
        "restored_unlisted": unlisted,
        # A file is called verified (and counted in ``restored``) only after it is read again from its live name and
        # matches. Placed, then found holding other bytes there (something else wrote it after this restore placed
        # it): never removed by this restore, never counted as restored.
        "changed_after_placing": changed_after_placing,
        "changed_after_placing_list": changed_after_placing_list,
        # Placed (its bytes matched the recorded checksum before it took its name) but it could not be read again
        # (``why``: vanished, not-a-file, unreadable, stopped); left in place, never counted as restored or verified.
        "placed_not_read_back": placed_not_read_back,
        "placed_not_read_back_list": placed_not_read_back_list,
        "placed_not_read_back_by_why": placed_not_read_back_by_why,
        # Temp files (``*.oopart``) found at the END beside the files this restore copied: from a copy that was killed,
        # a copy still running, or a temp name that could not be removed. A count of what is there after the sweep.
        "leftover_temps": leftover_temps,
        "leftover_temp_bytes": leftover_temp_bytes,
        # Row 731 (R950): what the sweep found in those folders BEFORE the copies, what it removed (regular files whose
        # name ends in the copy's ``.oopart``, older than 24 hours, under the restore lock), and what it kept, by
        # fixed reason (LEFTOVER_KEPT_WHY). Numbers and fixed words only, never a name.
        "leftover_temps_before": leftovers["before"],
        "leftover_temp_bytes_before": leftovers["before_bytes"],
        "leftover_temps_removed": leftovers["removed"],
        # The summed SIZE of the names removed, not a promise of space freed: a file another process still holds open
        # frees nothing until it is closed.
        "leftover_temp_bytes_removed": leftovers["removed_bytes"],
        "leftover_temps_kept_by_why": dict(leftovers["kept"]),
        # FOLDERS whose temp files could not be looked at, by fixed reason (LEFTOVER_FOLDER_UNREAD_WHY): how many
        # files they hold is NOT KNOWN, so they are in none of the counts above and ``before`` is a lower bound
        # whenever this is not empty. A count of folders, never of files.
        "leftover_temp_folders_unread_by_why": dict(leftovers["unread"]),
        # Row 747: FOLDERS the count at the END could not look at, by the same fixed words. They are in neither
        # ``leftover_temps`` nor ``leftover_temp_bytes``, which are lower bounds whenever this is not empty. Its own
        # field: the one above is about the look BEFORE the copies (it bounds ``before``), and a folder missed at both
        # moments would be counted twice in one "count of folders".
        "leftover_temp_folders_uncounted_by_why": leftovers_uncounted,
        "stopped": stopped,
    }


# --------------------------------------------------------------------------- #
# Verify (A6): does the folder backup still match its manifest?
# --------------------------------------------------------------------------- #
VERIFY_SCHEMA = "oo-folder-verify-1"
_PROBLEM_CAP = 200
# Ollama content-addressed blob names embed their own sha256: `sha256-<64 hex>` on disk
# (`sha256:<hex>` in some manifests). That is the ONE stored integrity value in a folder
# backup, so a model blob's bytes are verified against its name.
_BLOB_SHA_RE = re.compile(r"^sha256[-:]([0-9a-fA-F]{64})$")


def _plain_rel(rel: str) -> bool:
    """R791: whether a manifest ``rel`` is a plain member name, the only shape a folder backup writes: forward
    slashes, no empty, ``.`` or ``..`` part, no backslash, no NUL, not absolute (and, on Windows, no segment Windows reads as another name: row 601). Anything else is refused by
    its name before any look, so a ``..`` that would resolve back inside the folder cannot lead a check, or a
    read, through a link on its way."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return False
    parts = rel.split("/")
    # A drive or stream name (``C:x``, ``f:stream``), a device name (``NUL``, ``con.txt``) or a trailing dot or space means
    # something else on Windows (row 601, :mod:`src.backup.windows_names`); elsewhere each is a plain name.
    return all(p not in ("", ".", "..") for p in parts) and not name_unsafe_here(rel)


def _member_link(root: Path, category: str, rel: str) -> str | None:
    """R791: the name a restore would refuse this member by, as a path below the category folder (``""`` for
    the category folder itself), or ``None``: the category folder, a folder below it, or the file itself is a
    link, or the file sits on another device than its category folder (a mount point, a FUSE folder: restore
    refuses those with its links). A name that cannot be looked at is not called a link here; the checks
    that follow report it. ``rel`` must already be a plain name (``_plain_rel``)."""
    parts = rel.split("/")
    try:
        if is_link(root / category):
            return ""
        cat_dev = os.lstat(root / category).st_dev
        for i in range(1, len(parts) + 1):
            here = root / category / Path(*parts[:i])
            if is_link(here) or os.lstat(here).st_dev != cat_dev:
                return "/".join(parts[:i])  # the first such name, as the category walk names it
    except (OSError, ValueError):
        return None
    return None


def _linked_member(root: Path, category: str, rel: str) -> bool:
    """Whether ``_member_link`` names a link for this member (a name that is not plain is never one: the
    traversal guard refuses it by its own name)."""
    return _plain_rel(rel) and _member_link(root, category, rel) is not None


def _links_in_category(cat_root: Path, should_stop: Callable[[], bool] | None = None) -> list[str]:
    """R791: every link inside a category folder, as a path below it, found without following any (a link
    to a folder is listed and not entered), and every name on another device than the category folder (a
    mount point or a subvolume: restore refuses what it holds as it refuses a link; listed, not entered). A
    ``.oopart`` is passed over, as restore passes it over. A folder that cannot be listed is passed over too:
    its files are reported by the entries that name them. ``should_stop`` ends the walk between folders."""
    found: list[str] = []
    try:
        cat_dev = os.lstat(cat_root).st_dev
    except OSError:
        return found
    stack = [""]
    while stack:
        if should_stop is not None and should_stop():
            break
        sub = stack.pop()
        try:
            with os.scandir(cat_root / sub if sub else cat_root) as it:
                names = sorted(e.name for e in it)
        except OSError:
            continue
        for n in names:
            if n.endswith(_PART_SUFFIX):
                continue
            rel = f"{sub}/{n}" if sub else n
            try:
                st = os.lstat(cat_root / rel)
            except OSError:
                continue
            if is_link_stat(st) or st.st_dev != cat_dev:
                found.append(rel)
            elif stat.S_ISDIR(st.st_mode):
                stack.append(rel)
    return sorted(found)


def _safe_member_path(root: Path, category: str, rel: str) -> Path | None:
    """Resolve ``<root>/<category>/<rel>``, refusing any path that escapes ``<root>/<category>``.

    A manifest is untrusted input (a folder backup on an external drive can be edited): every
    name->path field is traversal-guarded before we stat/hash it (the ledger's binding rule)."""
    if category not in _CATEGORIES or not rel:
        return None
    base = root / category
    candidate = base / rel
    try:
        base_r = base.resolve()
        cand_r = candidate.resolve()
    except OSError:
        return None
    if cand_r != base_r and base_r not in cand_r.parents:
        return None
    return candidate


#: The read again after placing: tries, and the pauses between them (0.35 s at most in all).
_READ_BACK_PAUSES = (0.05, 0.1, 0.2)


def _read_back(dst: Path, want: str, size: int, should_stop: Callable[[], bool] | None = None) -> tuple[str, str]:
    """Read the file at its live name again and compare it with the sha256 the backup recorded: a file is called
    verified only then. ``("verified", "")``; ``("changed", "")`` when it holds other bytes (or more or fewer than
    listed); ``("not-read", why)`` when it cannot be read again: ``vanished``, ``not-a-file`` (a link is never
    followed), or ``unreadable`` after one try and three more spaced by :data:`_READ_BACK_PAUSES`; ``("stopped",
    "stopped")`` when ``should_stop`` fires, which is looked at between chunks. Nothing is ever removed here."""
    for attempt in range(len(_READ_BACK_PAUSES) + 1):
        if should_stop is not None and should_stop():
            return "stopped", "stopped"
        try:
            fd = open_regular_fd(dst)  # never through a link
            with adopt_fd(fd, "rb") as f:  # closed exactly once, whatever happens
                h = hashlib.sha256()
                n = 0
                while True:
                    if should_stop is not None and should_stop():
                        return "stopped", "stopped"
                    chunk = f.read(_COPY_BUF)
                    if not chunk:
                        break
                    n += len(chunk)
                    if n > size:
                        return "changed", ""
                    h.update(chunk)
        except FileNotFoundError:
            return "not-read", "vanished"
        except NotARegularFile:
            return "not-read", "not-a-file"
        except OSError:
            if attempt < len(_READ_BACK_PAUSES):
                time.sleep(_READ_BACK_PAUSES[attempt])
                continue
            return "not-read", "unreadable"
        return ("verified", "") if n == size and h.hexdigest() == want else ("changed", "")
    return "not-read", "unreadable"  # not reached


def _count_leftover_temps(folders: dict[Path, Path], uncounted: dict[str, int] | None = None) -> tuple[int, int]:
    """How many temp files (the name rule of :func:`_is_leftover_temp_name`) sit in ``folders`` (``{folder: its
    restore target}``), and their bytes. Regular files only, nothing opened or removed: a count for the result, never a
    sweep (the sweep is :func:`_sweep_leftover_temps`). Where the system can (:data:`_SWEEP_BY_HANDLE`), each folder is
    reached from its target by handle and no link is followed, so a folder that became a link counts nothing; elsewhere
    it is listed by path. Row 747: a folder that cannot be reached or listed adds no file figure and is counted in
    ``uncounted`` as ONE folder under a word of :data:`LEFTOVER_FOLDER_UNREAD_WHY`; a folder that is not there holds
    nothing and is not counted there."""
    count = size = 0
    missed: dict[str, int] = {} if uncounted is None else uncounted
    for d in sorted(folders):
        if _SWEEP_BY_HANDLE:
            fd = _open_target_folder(folders[d], d)
            if fd is None:
                why = _folder_unopened_why(d)
                if why is not None:
                    missed[why] = missed.get(why, 0) + 1
                continue
            try:
                seen = _new_leftover_tally()
                _sweep_folder_by_handle(fd, seen, remove=False)
            finally:
                os.close(fd)
            count += seen["before"]
            size += seen["before_bytes"]
            for why, n in seen["unread"].items():
                missed[why] = missed.get(why, 0) + n
            continue
        n, b = _count_leftover_temps_by_path(d, missed)
        count += n
        size += b
    return count, size


def _count_leftover_temps_by_path(d: Path, unread: dict[str, int] | None = None) -> tuple[int, int]:
    """The count of one folder where it cannot be worked by handle (Windows). STATED LIMIT: the folder is listed by its
    path, so a folder swapped for a link after the restore checked it is listed where the link leads (counted, never
    removed). Entries are looked at without following a link. Row 747: a folder that is there and cannot be listed, or
    whose listing fails part way, gives NO file figure and is counted in ``unread`` as one folder, ``not-listed``; a
    folder that is not there holds nothing and is not counted. STATED LIMIT: one entry that cannot be looked at is
    passed over (the figure is then low by that entry, with no reason)."""
    count = size = 0
    try:
        with os.scandir(d) as it:
            for e in it:
                if not _is_leftover_temp_name(e.name):
                    continue
                try:
                    if e.is_file(follow_symlinks=False):
                        count += 1
                        size += e.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except FileNotFoundError:
        return 0, 0
    except OSError:
        if unread is not None:
            unread["not-listed"] = unread.get("not-listed", 0) + 1
        return 0, 0
    return count, size


def _folder_unopened_why(folder: Path) -> str | None:
    """Row 747: the word for a folder :func:`_open_target_folder` could not open, from one look at its name without
    following a link at the last step. ``None``: nothing is at the name (or under a parent that is not a folder), so
    it holds nothing and is not reported. ``folder-not-opened``: something is there. ``folder-not-seen``: the look
    itself failed (a parent this process may not search, for one), so whether a folder is there is not known."""
    try:
        os.lstat(folder)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None
    except OSError:
        return "folder-not-seen"
    return "folder-not-opened"


# --------------------------------------------------------------------------- #
# Row 731 (R950): the leftover sweep. The ONLY removal a restore makes of a file it did not create in this run.
#
# WHAT MAY BE REMOVED, as rules. A directory entry is removed only when ALL of these hold; anything else is left as found:
#   1. PLACE. It sits directly in a folder of a restore target that THIS restore is about to copy a file into (never
#      the backup side, never a folder this restore copies nothing into, never deeper than that folder). The folder is
#      reached from the target folder by handle, one name at a time, never through a link, and the entry is looked at
#      and removed by its name RELATIVE TO THAT HANDLE: a folder swapped for a link during the sweep cannot lead the
#      removal anywhere else. A target folder that is itself a link is not swept.
#   2. NAME. Its whole name is at least one character followed by ``.oopart`` in lower case, with or without
#      ``.<8 lowercase hex>`` before it, and holds no control or format character (Unicode categories Cc and Cf). It is
#      ONE pattern (:data:`_LEFTOVER_TEMP_RE`): it takes both names the copy creates, ``<name>.<8 hex>.oopart``
#      (:func:`_temp_for`) and the fixed ``<name>.oopart`` of earlier versions, and equally any other name of that shape.
#   3. KIND. ``lstat`` says a regular file. A link, a folder, a pipe or a device with such a name is never a leftover:
#      not counted, not touched.
#   4. ONE NAME. Its link count is 1. A file that has a second name is kept: removing this name would free nothing, and
#      the figure "bytes removed" would be false.
#   5. AGE. Its own modification time is MORE than 24 hours before now. A time in the future is kept (a clock that
#      moved says nothing about age).
#   6. LOCK. This restore holds the restore lock (R907) with its operating-system half, so no other restore of this
#      data folder runs, in this process or another. No lock, a lock given back, or a filesystem that cannot lock: no
#      sweep.
#   7. SAME FILE. Looked at again just before the removal, it is still that file (device, inode, size, time, one name).
# A removal that fails is counted, never raised. Only numbers and the fixed words of :data:`LEFTOVER_KEPT_WHY` and
# :data:`LEFTOVER_FOLDER_UNREAD_WHY` are recorded: never a name or a path. A folder that could not be reached by handle
# or listed is counted as a FOLDER with its reason; its files are in no count, because their number is not known.
#
# WHAT PROTECTS A COPY THAT IS STILL RUNNING. The lock keeps every other restore of THIS DATA FOLDER out; it does not
# reach another user of a model store two data folders share. This
# restore's own copies have not started in the folder when it is swept (the sweep runs once per folder, before the first
# copy into it), and their names are new random ones. A copy by a process the lock does not reach (another data
# folder that shares a model store) writes its temp file as it goes, so its modification time is fresh: rule 5 keeps
# it. STATED LIMIT: such a copy that has written nothing for more than 24 hours and is still alive loses its temp
# name on POSIX; it then fails at placing and places nothing (its file never takes a live name). And rule 7's window:
# a file put under that exact name between the last look and the removal is removed.
#
# Where a folder cannot be worked by handle (:data:`_SWEEP_BY_HANDLE`; Windows), nothing is removed: counted only.
# --------------------------------------------------------------------------- #
#: Rule 2, the shape: any name of at least one character followed by ``.oopart`` in lower case, with or without
#: ``.<8 lowercase hex>`` before it (the optional group changes nothing in what matches; it names the per-copy form).
#: Matched against the WHOLE name (``fullmatch``). The control and format characters are refused in the function.
_LEFTOVER_TEMP_RE = re.compile(r"(?s).+(?:\.[0-9a-f]{8})?" + re.escape(_PART_SUFFIX))
#: Rule 5: a leftover is removed only when last written more than this many seconds ago.
_LEFTOVER_MIN_AGE_S = 24 * 3600
#: Why a leftover temporary file was found and NOT removed: the only words the result carries about one.
LEFTOVER_KEPT_WHY: tuple[str, ...] = (
    "young",  # rule 5: written within the last 24 hours
    "future-dated",  # rule 5: its time is ahead of the clock
    "hard-linked",  # rule 4
    "changed",  # rule 7: not the same file at the second look
    "gone",  # no longer there when the sweep came to it (not removed by this restore)
    "not-removed",  # the system refused the removal
    "no-lock",  # rule 6
    "not-supported",  # this system cannot work a folder by handle
)
#: Why a FOLDER's temp files could not be looked at (their number is not known): the words of
#: ``leftover_temp_folders_unread_by_why`` (the look before the copies) and of
#: ``leftover_temp_folders_uncounted_by_why`` (the count at the end).
LEFTOVER_FOLDER_UNREAD_WHY: tuple[str, ...] = (
    "folder-not-opened",  # rule 1: it is there, and could not be reached from the target by handle without a link
    "not-listed",  # it was opened and the system could not list it
    # row 747: whether it is there could not be told (a parent this process may not search, for one)
    "folder-not-seen",
)
#: Whether the sweep can run here: the handle-relative walk of R783 plus a handle-relative removal.
_SWEEP_BY_HANDLE = bool(_FD_RELATIVE and os.unlink in os.supports_dir_fd)


def _is_leftover_temp_name(name: str) -> bool:
    """Rule 2 of the leftover sweep: whether ``name`` is, in full, at least one character followed by ``.oopart`` in
    lower case (with or without ``.<8 lowercase hex>`` before it) and holds no control or format character (Unicode
    categories Cc and Cf: a newline, a tab, a zero-width or direction mark)."""
    if _LEFTOVER_TEMP_RE.fullmatch(name) is None:
        return False
    return not any(unicodedata.category(ch) in ("Cc", "Cf") for ch in name)


def _sweep_now() -> float:
    """The clock rule 5 measures age against."""
    return datetime.now(UTC).timestamp()


def _new_leftover_tally() -> dict:
    """What one restore's sweeps found (``before``), removed and kept (``{why: files}``), and the folders they could not
    look at (``unread``: ``{why: folders}``): numbers and fixed words only."""
    return {"before": 0, "before_bytes": 0, "removed": 0, "removed_bytes": 0, "kept": {}, "unread": {}}


def _leftover_kept_why(st: os.stat_result, now: float) -> str | None:
    """Rules 4 and 5 for a regular file's ``lstat``: the reason it is kept, or ``None`` when it may be removed."""
    if st.st_nlink != 1:
        return "hard-linked"
    if st.st_mtime > now:
        return "future-dated"
    if now - st.st_mtime <= _LEFTOVER_MIN_AGE_S:
        return "young"
    return None


def _open_target_folder(target_root: Path, folder: Path) -> int | None:
    """Rule 1: ``folder`` (``target_root`` or a folder below it) opened BY HANDLE from the target folder, one name at a
    time, never through a link (the target folder's own name included). ``None`` when it is not the target or below
    it by plain names, or cannot be opened that way. The caller closes the handle."""
    try:
        parts = folder.relative_to(target_root).parts
    except ValueError:
        return None
    if any(p in ("", ".", "..") or "/" in p or os.sep in p for p in parts):
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        root_fd = os.open(target_root, flags)
    except OSError:
        return None
    if not parts:
        return root_fd
    try:
        return _open_dir_chain(root_fd, parts)
    finally:
        os.close(root_fd)


def _sweep_leftover_temps(target_root: Path, folder: Path, claim: Any, tally: dict) -> None:
    """Row 731 (R950): remove the leftover temporary files in ``folder`` (``target_root`` or a folder below it) that
    meet every rule in the block above, and add what was found, removed and kept to ``tally``. Never raises.

    Nothing is counted through a link: where the folder cannot be reached by handle it is counted as ONE folder not
    looked at, and no file figure is given for it."""
    from src.backup import restore_claim

    if not _SWEEP_BY_HANDLE:
        # Counted by path (the stated limit of ``_count_leftover_temps_by_path``); nothing is removed.
        n, size = _count_leftover_temps_by_path(folder, tally["unread"])
        tally["before"] += n
        tally["before_bytes"] += size
        if n:
            tally["kept"]["not-supported"] = tally["kept"].get("not-supported", 0) + n
        return
    fd = _open_target_folder(target_root, folder)
    if fd is None:
        unopened = _folder_unopened_why(folder)  # a folder that is not there yet holds nothing and is not reported
        if unopened is not None:
            tally["unread"][unopened] = tally["unread"].get(unopened, 0) + 1
        return
    try:
        removed, removed_bytes = _sweep_folder_by_handle(fd, tally, remove=restore_claim.os_locked(claim))  # rule 6
    finally:
        os.close(fd)
    if removed:
        import logging

        logging.getLogger(__name__).info(
            "restore: %d leftover temporary file(s) older than 24 hours removed (%d bytes)", removed, removed_bytes)


def _sweep_folder_by_handle(fd: int, tally: dict, *, remove: bool) -> tuple[int, int]:
    """The sweep of ONE folder, open as ``fd``: every look and the removal go by name relative to that handle, never
    by a path. With ``remove`` false (no lock, or a count only) nothing is removed and every file found is kept as
    ``no-lock``. Returns what it removed ``(count, bytes)``; ``tally`` takes the rest. A folder that cannot be listed
    is counted in ``tally["unread"]`` as one folder: its files are not known."""
    now = _sweep_now()
    try:
        with os.scandir(fd) as it:
            names = [e.name for e in it if _is_leftover_temp_name(e.name)]  # rule 2
    except OSError:
        tally["unread"]["not-listed"] = tally["unread"].get("not-listed", 0) + 1
        return 0, 0
    removed = removed_bytes = 0
    for name in names:
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):  # rule 3
            continue
        tally["before"] += 1
        tally["before_bytes"] += st.st_size
        why = _leftover_kept_why(st, now) if remove else "no-lock"  # rules 4, 5 and 6
        if why is None:
            # Rule 7. The window between this look and the removal is narrowed, not closed: a file put under this
            # exact name in it is removed. What the removal can do is bounded by the call itself: it removes one
            # NAME in this folder, never a folder and never what a link points at.
            try:
                again = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                why = "gone"
            except OSError:
                why = "changed"
            else:
                same = (stat.S_ISREG(again.st_mode) and (again.st_dev, again.st_ino) == (st.st_dev, st.st_ino)
                        and again.st_size == st.st_size and again.st_mtime_ns == st.st_mtime_ns and again.st_nlink == 1)
                if not same:
                    why = "changed"
        if why is None:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                why = "gone"
            except OSError:
                why = "not-removed"  # counted, never raised; the system's words are not kept
        if why is None:
            removed += 1
            removed_bytes += st.st_size
        else:
            tally["kept"][why] = tally["kept"].get(why, 0) + 1
    tally["removed"] += removed
    tally["removed_bytes"] += removed_bytes
    return removed, removed_bytes


def _blob_sha256_from_name(rel: str) -> str | None:
    """The embedded sha256 hex of a content-addressed Ollama blob, else None (a model
    manifest or an unexpected name has no stored checksum)."""
    m = _BLOB_SHA_RE.match(rel.rsplit("/", 1)[-1])
    return m.group(1).lower() if m else None


def _sha256_file(path: Path, max_bytes: int | None = None) -> str:
    """The SHA-256 of a regular file. The verify reaches a member through its name inside the backup folder, so a
    pipe or a device there raises :class:`NotARegularFile` without blocking or reading (row 312), and
    a link is never followed either (no backup we write holds one; one swapped in after the traversal guard looked
    could lead out of the folder), so it reads as a checksum mismatch. With ``max_bytes`` (the size the manifest
    lists, row 342) a file that holds more raises :class:`LongerThanListed`, read at most one byte past it."""
    with open_regular(path) as f:
        return sha256_read(f, max_bytes, chunk=_COPY_BUF)


def _hash_fd(fd: int, max_bytes: int | None = None) -> str:
    """The SHA-256 of an open file (the handle is closed), read no further than one byte past ``max_bytes`` (the size
    the manifest lists, row 342: a file that grew after its size was checked raises :class:`LongerThanListed`)."""
    with adopt_fd(fd, "rb") as f:  # row 344: closed exactly once, whatever is raised on the way
        return sha256_read(f, max_bytes, chunk=_COPY_BUF)


def _verify_member(
    root: Path, category: str, rel: str, size: int, entry: dict, verify_model_checksums: bool
) -> tuple[str, dict, bool]:
    """One manifest entry's verdict: ``(status, detail, hashed)``. Never raises (R791): what cannot be looked
    at or read is ``unreadable``, a failure, never a crash and never a pass.

    The order is restore's: a name that is not a plain member name is refused by its name; a link on its way
    (or another device) is "a link, not checked" and is never read; then, where the system can
    (``_FD_RELATIVE``), the file is opened with restore's own opener, one name at a time from the category
    folder by handle without following a link, and its size and bytes are read FROM THAT HANDLE, so a folder
    swapped for a link after the look is refused at the open rather than read through. Where it cannot
    (Windows), the path checks stand, with restore's stated limit."""
    if category not in _CATEGORIES or not _plain_rel(rel):
        return "traversal_refused", {}, False
    if _member_link(root, category, rel) is not None:
        return "link_not_checked", said("why", "a link, not checked"), False
    path = _safe_member_path(root, category, rel)
    if path is None:
        return "traversal_refused", {}, False
    # Two independent stored checksums, and they are not the same evidence. `sha256` is what THIS backup
    # recorded when it wrote the bytes (present since 2026-09-07, and signed with the manifest). The Ollama
    # blob's own name embeds its sha256, which is the publisher's value and is carried by a backup of any
    # age. Where both exist they must BOTH match: a recorded digest that disagrees with the name is exactly
    # the case where trusting either one alone reports a corrupted blob as sound.
    recorded = entry.get("sha256")
    recorded = recorded.lower() if (isinstance(recorded, str) and _SHA256_RE.match(recorded)) else None
    blob_hex = _blob_sha256_from_name(rel) if category == "models" else None
    want = [h for h in (recorded, blob_hex) if h is not None]
    hash_it = bool(want) and (blob_hex is None or verify_model_checksums)
    if _FD_RELATIVE:
        try:
            # Looked at before it is opened: a device node a crafted drive carries is never opened, since an
            # open alone can have effects (row 312's rule). A swap after this look still meets O_NOFOLLOW.
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return "missing", {}, False
        except FileNotFoundError:
            return "missing", {}, False
        except (OSError, ValueError):
            return "unreadable", {}, False
        try:
            cat_st = os.lstat(root / category)
            fd = _open_member_fd(root, category, cat_st, PurePosixPath(rel))
        except SourceChanged:
            return "link_not_checked", said("why", "a link, not checked"), False
        except (FileNotFoundError, UnreadGone, UnreadNotAFile, NotADirectoryError, IsADirectoryError):
            return "missing", {}, False
        except (OSError, ValueError):
            return "unreadable", {}, False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return "missing", {}, False
            if st.st_dev != cat_st.st_dev:
                return "link_not_checked", said("why", "a link, not checked"), False
            if st.st_size != size:
                return "size_mismatch", {"expected_size": size, "actual_size": st.st_size}, False
            if not hash_it:
                return "size_only", {}, False
            # The handle was opened O_NONBLOCK (a pipe never blocks the open); a regular file reads the same.
            owned, fd = fd, -1  # handed over before the call: _hash_fd closes it, whatever happens
            actual_hex = _hash_fd(owned, max_bytes=size)
        except LongerThanListed:
            return "checksum_mismatch", {}, True  # it grew past the size listed after the size was checked
        except OSError:
            return "unreadable", {}, hash_it
        finally:
            if fd >= 0:
                os.close(fd)
        return ("ok" if all(actual_hex == h for h in want) else "checksum_mismatch"), {}, True
    try:
        if not path.is_file():
            return "missing", {}, False
        actual = path.stat().st_size
        if actual != size:
            return "size_mismatch", {"expected_size": size, "actual_size": actual}, False
        if not hash_it:
            return "size_only", {}, False
        try:
            actual_hex = _sha256_file(path, size)
        except (NotARegularFile, LongerThanListed):
            actual_hex = ""  # a link, or swapped for a pipe or a device after the look: never a match
    except (OSError, ValueError):
        return "unreadable", {}, hash_it
    return ("ok" if actual_hex and all(actual_hex == h for h in want) else "checksum_mismatch"), {}, True


def verify_folder_backup(
    src_root: str | os.PathLike,
    *,
    verify_model_checksums: bool = True,
    progress_cb: Callable[[dict], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Verify a folder backup against its manifest — the standalone integrity check the
    volumes backup already has (``/volumes/verify``) but the folder backup lacked.

    HONEST BY DESIGN, matching what a folder backup actually stores:
      * EVERY manifest-listed file must be PRESENT with the exact SIZE recorded.
      * The content-addressed Ollama model blobs (``blobs/sha256-<hex>``) are ALSO
        content-verified: their bytes are streamed-hashed and compared to the sha256 in
        their name (bounded RAM). This is the only stored checksum in a folder backup.
      * EVERY file a 2026-09-07-or-later backup wrote carries a recorded ``sha256``
        (hashed during the copy, so it cost no extra read), and is content-verified
        against it. Wikipedia dumps and OSM extracts were SIZE-ONLY until then, which
        is why an older backup still reports ``size_only`` for them — stated per file
        and in the caveat, never dressed up as a content check.
      * The manifest's own Ed25519 signature is reported (``signature_state``). A
        ``bad-signature`` fails the verdict; ``unsigned`` does not, because a backup
        written before signing existed is a real backup.

    WHAT IT COSTS, stated rather than left to be discovered: a verify of a 2026-09-07-or-
    later backup READS EVERY BYTE it carries, because that is what a content check is. It
    used to read only the model blobs and `stat` the rest, so on a large folder backup this
    is now a full pass over the drive rather than a directory walk — minutes to hours at
    disk speed, bounded in RAM (streamed) and cancellable. That is the price of the check
    being real; there is no cheaper way to learn that a dump on an external drive still
    holds the bytes it was written with.

    ``should_stop`` cancels between files (a stopped run reports ``ok=False`` — an
    incomplete verify can never claim success); ``progress_cb`` gets a live tally.
    Counts only, no score. Never raises — a broken manifest is an honest verdict."""
    root = Path(src_root)
    out: dict = {
        "schema": VERIFY_SCHEMA,
        "dest": str(root),
        "manifest_found": False,
        "ok": False,
    }
    try:
        manifest = read_manifest_json(root / MANIFEST_NAME, name_repeated=True)  # a link, a pipe, a huge or deeply nested file: none
        if isinstance(manifest, dict) and gives_a_field_twice(manifest.get("signature")):
            raise RepeatedFieldError
    except RepeatedFieldError:  # row 1489
        out |= said("reason", "The file gives the same field twice, so two programs could read different content in it. "
                              "It is refused, whatever its signature says.")
        return out
    if manifest is None:
        try:
            present = os.path.lexists(root / MANIFEST_NAME)
        except (OSError, ValueError):
            present = False
        out["reason"] = (
            "a manifest is at this path but was refused: it is not a regular file, is too large, or is "
            "not readable JSON -- so there is nothing trustworthy to verify against."
            if present else
            "no finalized manifest at this path — an interrupted/incomplete folder backup "
            "never writes one, so there is nothing to verify against."
        )
        return out
    out["manifest_found"] = True
    out["backup_created_at"] = manifest.get("created_at") if isinstance(manifest, dict) else None
    # Reported, never enforced: an `unsigned` manifest is a backup written before signing
    # existed, and refusing it would strand real data. `bad-signature` is a finding the
    # operator must read -- it means the manifest's own contents (including every recorded
    # checksum) are not the ones this key wrote -- so it fails the verdict below.
    sig_state = (
        folder_manifest_signature_state(manifest) if isinstance(manifest, dict) else "unsigned"
    )
    out["signature_state"] = sig_state

    # The manifest is UNTRUSTED external-drive input: a damaged/foreign structure must yield an
    # honest ok=False verdict, NEVER a crash (skeptic finding) and NEVER a false ok=True (a
    # non-list category or a non-dict entry silently dropped would leave files_total=0 = a
    # fake "all clear"). So malformed structure is COUNTED, not ignored.
    cats = manifest.get("categories") if isinstance(manifest, dict) else None
    if not isinstance(cats, dict):
        out["reason"] = (
            "the manifest has no valid 'categories' object — it is not a folder-backup "
            "manifest, or it is damaged; nothing could be verified."
        )
        return out
    entries: list[tuple[str, dict]] = []
    malformed = 0
    for c, lst in cats.items():
        if not isinstance(lst, list):
            malformed += 1  # a category whose value is not a file list = a damaged manifest
            continue
        for e in lst:
            if isinstance(e, dict):
                entries.append((str(c), e))
            else:
                malformed += 1
    total = len(entries)
    summary = {
        "ok": 0,
        "size_only": 0,
        "missing": 0,
        "size_mismatch": 0,
        "checksum_mismatch": 0,
        "traversal_refused": 0,
        "link_not_checked": 0,
        "unreadable": 0,
    }
    problems: list[dict] = []
    # Row 497 (R861): how many problems of the LISTED kinds there were, so "N more not shown" counts only what was cut from
    # the list; malformed entries and a bad signature are never listed and are reported on their own.
    listable = 0
    checked = checksummed = 0
    stopped = False
    implicated: set[tuple[str, str]] = set()
    for category, e in entries:
        if should_stop is not None and should_stop():
            stopped = True
            break
        rel = str(e.get("rel", ""))
        try:
            size = int(e.get("size", -1))
        except (TypeError, ValueError):
            size = -1
        status, detail, hashed = _verify_member(root, category, rel, size, e, verify_model_checksums)
        if hashed:
            checksummed += 1
        if status == "link_not_checked":
            if (link := _member_link(root, category, rel)) is not None:
                implicated.add((category, link))
        summary[status] += 1
        checked += 1
        if status not in ("ok", "size_only"):
            listable += 1
            if len(problems) < _PROBLEM_CAP:
                problems.append({"category": category, "rel": rel, "status": status, **detail})
        if progress_cb is not None:
            progress_cb({"files_total": total, "files_done": checked, "checksummed": checksummed})

    if not stopped:
        # R791: a link anywhere in a category folder leaves a restore incomplete (restore counts every link
        # it meets on its walk, listed or not), so one no manifest entry leads to is found here too, without
        # following it, and fails the verdict the same way.
        for category in sorted(c for c in cats if c in _CATEGORIES):
            cat_root = root / category
            try:
                plain = not is_link(cat_root) and cat_root.is_dir()
            except OSError:
                plain = False
            if not plain:
                continue
            for link in _links_in_category(cat_root, should_stop):
                if (category, link) in implicated:
                    continue
                summary["link_not_checked"] += 1
                listable += 1
                if len(problems) < _PROBLEM_CAP:
                    problems.append({"category": category, "rel": link, "status": "link_not_checked",
                                     **said("why", "a link, not in the manifest")})
        if should_stop is not None and should_stop():
            stopped = True  # the walk was cut short: an incomplete verify never claims success
    summary["malformed_entries"] = malformed
    failures = (
        summary["missing"]
        + summary["size_mismatch"]
        + summary["checksum_mismatch"]
        + summary["traversal_refused"]
        + summary["link_not_checked"]  # R791: what a restore refuses is never counted as verified
        + summary["unreadable"]  # R791: a file that could not be read is not a file that was checked
        + malformed  # a structurally-damaged manifest is a failure, never a silent "all clear"
        # A manifest that does not verify against its own embedded key is not a manifest
        # to verify files against. `unsigned` is NOT counted: see above.
        + (1 if sig_state == "bad-signature" else 0)
    )
    out.update(
        {
            "ok": (not stopped) and failures == 0,
            "stopped": stopped,
            "files_total": total,
            "files_checked": checked,
            "files_checksummed": checksummed,
            "summary": summary,
            "problems": problems,
            "problems_truncated": listable - len(problems),
            # Row 497 (R861): the failures that are not files and so never appear in ``problems``.
            "unlisted_failures": {"malformed_entries": malformed, "bad_signature": 1 if sig_state == "bad-signature" else 0},
            **(
                said(
                    "links",
                    "Not checked: {n}. Each is a link in the backup, or a file reached through one, and "
                    "neither Verify nor a restore follows a link. To check and restore them, copy the real folder or "
                    "file into the backup in place of the link.",
                    n=summary["link_not_checked"],
                )
                if summary["link_not_checked"]
                else {}
            ),
            "method": (
                "Every manifest-listed file must be present with the exact recorded size; "
                "any file carrying a recorded sha256 is streamed-hashed and matched against "
                "it, and content-addressed Ollama model blobs (blobs/sha256-<hex>) are also "
                "matched against the sha256 in their name (both, where both exist). The "
                "manifest's own Ed25519 signature is reported. Manifest paths are "
                "traversal-guarded before any stat/hash. A file reached through a link (its category folder, a folder below it, "
                "or the file itself) is never read and counts as link_not_checked, a failure, because a restore never "
                "follows a link; so does a link in a category folder that no entry names. Where the system allows, each "
                "file is opened one name at a time from its category folder without following a link, and its size and "
                "bytes are read from that handle. A file that cannot be read counts as unreadable, a failure. Counts "
                "only, no score."
            ),
            "caveat": (
                "size_only means the manifest recorded no usable checksum for that file — a "
                "backup written before checksums were recorded, or an entry skipped by a "
                "refresh whose earlier manifest had none. A size match is NOT a proof of "
                "content. The signature proves the manifest is consistent with the key "
                "embedded in it; anyone can self-sign, so it is tamper-evidence against an "
                "edited drive, never proof of who wrote the backup."
            ),
        }
    )
    return out


# --------------------------------------------------------------------------- #
# The pausable job (one giant copy at a time, visible in the task manager)
# --------------------------------------------------------------------------- #
import contextlib  # noqa: E402  (kept local to the job section)
import threading  # noqa: E402  (kept local to the job section)
import time  # noqa: E402  (same)

from src.backup import restore_marker, runlog  # noqa: E402  (same, beside the manager it serves)
from src.monitoring import storage_events  # noqa: E402  (same)

#: The storage-events journal's kind for each mode: a folder ``backup`` is an ``export`` there, a ``restore`` an ``import``. (The run
#: journal calls them ``folder-export`` and ``folder-import``; the records here carry ``via: folder`` to be matched by.)
_RUN_OF = {"backup": "export", "restore": "import", "verify": "verify"}


def _free_readable(path: Path) -> bool:
    """Whether the free space of ``path``'s volume can be read at all (``free_bytes`` answers 0 when it cannot, which would make a
    backup look refused for want of space that was never measured)."""
    p = path
    try:
        while not p.exists() and p != p.parent:
            p = p.parent
        shutil.disk_usage(p)
    except OSError:
        return False
    return True


def _volume_probe(destp: Path) -> Path | None:
    """The path whose volume a backup to ``destp`` will write to: ``destp`` itself, or its nearest existing parent when the copy has yet
    to make it (``validate_dest`` refused a destination with none). ``None`` when the operating system refuses to look (a mount that
    dropped, a permission): the free-bytes figure is then absent, and the walk never raises into a run that has begun."""
    probe = destp
    try:
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
    except OSError:
        return None
    return probe


def _verify_counts(res: dict) -> tuple[int | None, int | None]:
    """``(checked, mismatches)`` of a verify's report, or ``(None, None)`` when it holds no counts (no manifest, a damaged one).
    ``verify_folder_backup`` names them ``files_checked`` and ``summary`` and has never had a ``checked`` or a ``mismatches`` key, so the
    run journal's closing line read ``None`` for both until now. A mismatch is a file the manifest lists that is missing, of another
    size, of another checksum, outside the folder, a link or reached through one, or unreadable (R791), a manifest entry that was not one, or a manifest whose signature is bad (the
    failures the verdict counts); a file that is only ``size_only`` is not one. ``mismatches`` can therefore exceed ``checked`` (a
    bad signature checks no file, and a malformed category counts as one entry and checks none)."""
    summary = res.get("summary")
    if not isinstance(summary, dict):
        return None, None
    bad = sum(
        int(summary.get(key) or 0)
        for key in (
            "missing", "size_mismatch", "checksum_mismatch", "traversal_refused", "link_not_checked", "unreadable",
            "malformed_entries",
        )
    )
    if res.get("signature_state") == "bad-signature":
        bad += 1
    return res.get("files_checked"), bad


def _write_export_summary(destp: Path) -> None:
    """Rewrite an export folder's ``BACKUP_SUMMARY.md`` once its large-data copy is done.

    The corpus phase wrote the file already, before this phase started; this rewrite is
    what adds the copied files to it, so the last writer carries both halves. The corpus
    half comes from the volume manager's record of THIS folder (``backup_status_for``),
    not from whatever job it ran last. Only for a dated export folder -- the older folder
    backup dialog writes wherever the operator points it -- and never raising: see
    :func:`src.backup.export_summary.write_summary_for_export_job`.
    """
    from src.backup.export_folder import is_export_folder_name

    if not is_export_folder_name(destp.name):
        return
    try:
        from src.backup.export_summary import write_summary_for_export_job
        from src.backup.volume_job import get_volume_manager

        write_summary_for_export_job(
            destp, volume_status=get_volume_manager().backup_status_for(destp)
        )
    except Exception as exc:  # noqa: BLE001 - a summary is never worth failing a finished copy
        import logging

        log_failure(logging.getLogger(__name__), "export summary: not rewritten after the copy into the chosen folder", exc, level=logging.WARNING, quotes_input=True)


def _released_after(work: Callable[..., None], claimed: Any) -> Callable[..., None]:
    """``work`` that gives back the restore claim (row 619) when it ends, whichever way it ends."""

    def run(*args: Any) -> None:
        try:
            work(*args)
        finally:
            claimed.release()

    return run


class FolderBackupManager:
    """ONE pausable folder backup/restore at a time (you don't run two giant copies at
    once). State is IN-MEMORY; the destination directory is the durable progress — a
    paused or interrupted run RESUMES by re-planning (already-copied files are skipped),
    so there is no fragile per-byte cursor to persist or corrupt. A module-level
    singleton (``get_folder_manager``) makes it visible across requests / in /api/jobs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state = "idle"  # idle|running|paused|done|error|cancelled
        self._mode = "backup"  # backup|restore|verify
        self._dest: str | None = None
        self._categories: list[str] = []
        self._left_out: list[dict] = []  # what the collection of the running backup did not take
        self._progress: dict = {}
        self._error: str | None = None
        self._cancelled = False
        self._targets: dict[str, Path] | None = None
        self._verify: dict | None = None
        #: Wall-clock start of the current/last job (J1): with the volume manager's own,
        #: it tells a reopened Export dialog which completed export is the later one.
        self._started_at: float | None = None

    def _alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _on_prog(self, p: dict) -> None:
        with self._lock:
            self._progress = p

    def _start_worker(self, thread: threading.Thread, claimed: Any = None) -> None:
        """Start the worker a start has just set the job to ``running`` for. Call under ``self._lock``.

        ``Thread.start()`` raises ``RuntimeError("can't start new thread")`` when the process or the machine is out of threads, and then no
        worker runs. Left alone the job stays ``running``: ``/api/jobs`` lists it with a Pause and a Cancel that act on nothing. It says
        ``error`` with the exception's CLASS (the dialog and ``resume`` both take that state, from the destination and mode the start
        recorded) and the error goes on. Only an ``Exception`` is taken (R393): an interrupt that lands while ``start()`` waits for the new
        thread leaves the OS thread created and about to run the worker."""
        try:
            thread.start()
        except Exception as exc:
            if claimed is not None:
                claimed.release()  # row 619: no worker will give the restore claim back
            self._state = "error"
            self._error = f"{type(exc).__name__}: could not start the worker thread"
            raise

    def start(
        self,
        dest: str,
        categories: list[str],
        *,
        mode: str = "backup",
        _items: list[BackupItem] | None = None,
        _targets: dict[str, Path] | None = None,
    ) -> dict:
        """Validate + preflight, then launch the worker. Raises ValueError on a bad
        destination / insufficient free space; RuntimeError if one is already running.
        ``_items``/``_targets`` are test seams (the production path collects them)."""
        # R712 (Plan's ruling): a large-data restore -- the import queue's ``blobs`` item and
        # /folder/restore alike -- is refused for the WHOLE time a backup export runs, in every
        # phase, naming it. Checked under the shared restore marker's lock, which the export's
        # own check-and-go holds too, so neither can start past the other; the worker then
        # holds the marker itself (``_run_restore``).
        gate = restore_marker.LOCK if mode == "restore" else contextlib.nullcontext()
        with gate, self._lock, storage_events.run_refusals_net(
            _RUN_OF.get(mode, ""), via="folder", refused_as=storage_events.NOT_A_FOLDER if mode in ("restore", "verify") else ()
        ):
            what = _RUN_OF.get(mode, "")  # "" for a mode that is not one: the journal records no refusal for a kind it does not have
            if mode == "restore":
                from src.backup.merge import export_refusal

                exporting = export_refusal()
                if exporting:
                    storage_events.run_refused(what, "export-running", via="folder")
                    raise RuntimeError(exporting)
            if self._alive():
                storage_events.run_refused(what, "folder-running", via="folder")
                raise RuntimeError("A folder backup is already running.")
            cats = [c for c in categories if c in _CATEGORIES] or (
                # R787 reads: a restore that names no category never places Hugging Face models; only
                # a request that names them (the person's own tick) does.
                [c for c in _CATEGORIES if c != "hf_models"] if mode == "restore" else list(_CATEGORIES)
            )
            items: list[BackupItem] = []
            left_out: list[dict] = []
            if mode == "backup":
                try:
                    destp = validate_dest(dest)
                except ValueError as exc:
                    storage_events.run_refused(what, "destination-unusable", failure=type(exc).__name__, via="folder")
                    raise
                items = (
                    _items
                    if _items is not None
                    else collect_items(
                        include_wiki="wiki_dumps" in cats,
                        include_osm="osm_regions" in cats,
                        include_models="models" in cats,
                        include_hf="hf_models" in cats,
                        left_out=left_out,
                    )
                )
                self._left_out = left_out
                need = needed_bytes(destp, items)
                free = free_bytes(destp)
                if need > free:
                    # ``free_bytes`` answers 0 when the free space cannot be read: that is not a shortage, and the record says which.
                    storage_events.run_refused(
                        what, "no-space" if _free_readable(destp) else "free-space-unreadable", via="folder"
                    )
                    raise ValueError(
                        sentence.said(
                            "Not enough free space at {destp}: needs {need}, only {free} free.",
                            destp=destp,
                            need=sentence.judged(human_bytes(need)),
                            free=sentence.judged(human_bytes(free)),
                        )
                    )
            elif mode in ("restore", "verify"):
                destp = Path(dest)
                if not destp.is_dir():
                    verb = "verify" if mode == "verify" else "restore from"
                    raise ValueError(sentence.said("{destp} is not a folder to {verb}.", destp=destp, verb=sentence.judged(verb)))
            else:
                raise ValueError(sentence.said("unknown folder-backup mode {mode!r}", mode=mode))
            claimed = None
            if mode == "restore":
                # Row 619 (R907): one restore at a time per data folder, across processes. Taken after every check that can
                # refuse and before the job reads as running, so a refused start holds and changes nothing; the worker gives
                # it back when it ends (``_released_after``).
                from src.backup import restore_claim

                try:
                    claimed = restore_claim.claim("folder")
                except restore_claim.RestoreBusy:
                    storage_events.run_refused(what, "restore-running", via="folder")
                    raise
            self._stop.clear()
            self._cancelled = False
            self._state = "running"
            self._mode = mode
            self._dest = str(destp)
            self._categories = cats
            self._error = None
            self._progress = {}
            self._targets = _targets
            self._restore_claim = claimed  # row 731: the restore sweeps leftover temp files only under this claim
            self._verify = None
            self._started_at = time.time()
            target = {
                "backup": self._run_backup,
                "restore": self._run_restore,
                "verify": self._run_verify,
            }[mode]
            work = _released_after(target, claimed) if claimed is not None else target
            self._thread = threading.Thread(
                target=work, args=(destp, items, cats), daemon=True, name="folder-backup"
            )
            self._start_worker(self._thread, claimed)
            return self.status()

    def _run_backup(self, destp: Path, items: list[BackupItem], _cats: list[str]) -> None:
        # The large-data (wiki dumps / OSM regions / model blobs) half of an
        # export. Journalled on the SAME terms as the encrypted one: it copies
        # tens of GB across a drive, so "it seems to be stuck" is exactly as
        # askable here, and until now it left nothing behind either.
        with runlog.run("folder-export", label=destp.name, dest=str(destp), items=len(items)):
            # Also kept in the storage-events journal, written OPEN (a process killed in the middle leaves "started, never ended"),
            # with the free bytes of the destination it writes to: numbers and the keys of fixed tables only, never a path.
            note = storage_events.run_started("export", via="folder", files=len(items))
            # A destination that does not exist yet is made by the copy: the volume it will be made on is the one of its nearest
            # existing parent (``validate_dest`` refused a destination with none), so that is stat-ed, never a path that is not there.
            probe = _volume_probe(destp)
            if probe is not None:
                storage_events.run_free_space(note, "dest_free_bytes", probe)
            try:
                res = write_folder_backup(
                    destp, items, progress_cb=self._on_prog, should_stop=self._stop.is_set,
                    **({"left_out": self._left_out} if self._left_out else {}),
                )
                if not res["stopped"]:
                    # BACKUP_SUMMARY.md again, now carrying the copied files too, and
                    # before "done" is published (J2) -- see _write_export_summary.
                    _write_export_summary(destp)
                with self._lock:
                    cancelled = self._cancelled  # read ONCE: the state, the run journal and the storage record must agree
                    if res["stopped"]:
                        self._state = "cancelled" if cancelled else "paused"
                    else:
                        self._state = "done"
                    self._progress = {**self._progress, **res}
                runlog.end(
                    ("cancelled" if cancelled else "paused") if res["stopped"] else "ok",
                    copied=res.get("copied"), skipped=res.get("skipped"),
                    bytes=res.get("bytes_copied"),
                )
                storage_events.run_ended(
                    note,
                    ("cancelled" if cancelled else "paused") if res["stopped"] else "ok",
                    copied=res.get("copied"), skipped=res.get("skipped"), bytes=res.get("bytes_copied"),
                )
            except Exception as exc:  # noqa: BLE001 - surface the failure, never crash the thread
                with self._lock:
                    self._state = "error"
                    self._error = record_text(exc)
                storage_events.run_ended(note, "error", failure=type(exc).__name__)
                raise
            finally:
                storage_events.run_ended(note, "ended-without-a-recorded-outcome")

    @restore_marker.marked  # R712: an export refuses to start or resume while this runs
    def _run_restore(self, srcp: Path, _items: list[BackupItem], cats: list[str]) -> None:
        with runlog.run("folder-import", label=srcp.name, dest=str(srcp), categories=cats):
            # No free-space figure: the files go to the live folders of each category, which can be on several volumes, and one number
            # for the data folder would read as the volume this restore writes to.
            note = storage_events.run_started("import", via="folder")
            try:
                res = restore_folder_backup(
                    srcp,
                    categories=cats,
                    targets=getattr(self, "_targets", None),
                    progress_cb=self._on_prog,
                    should_stop=self._stop.is_set,
                    sweep_under=getattr(self, "_restore_claim", None),
                )
                with self._lock:
                    cancelled = self._cancelled  # read ONCE: the state, the run journal and the storage record must agree
                    if res["stopped"]:
                        self._state = "cancelled" if cancelled else "paused"
                    else:
                        self._state = "done"
                    self._progress = {**self._progress, **res}
                runlog.end(
                    ("cancelled" if cancelled else "paused") if res["stopped"] else "ok",
                    # A restore RESTORES; it does not "copy". The field was `copied`
                    # here, which restore_folder_backup has never returned, so every
                    # restore journal carried `copied: null` -- a field that reads as
                    # "nothing was copied" when the truth is that the operation has no
                    # such number. The two refusal counts ride the SAME line as the
                    # successes for the same reason: a journal that records only what
                    # arrived cannot say what was turned away.
                    restored=res.get("restored"), skipped=res.get("skipped"),
                    refused_symlinks=res.get("refused_symlinks"),
                    corrupt_refused=res.get("corrupt_refused"),
                    restored_unverified=res.get("restored_unverified"),
                    refused_categories=len(res.get("refused_categories") or []),
                    refused_targets=len(res.get("refused_targets") or {}),  # R784: a count, never the path
                    refused_dest_links=res.get("refused_dest_links"),
                    unread=res.get("unread_total"),
                    unread_folders=res.get("unread_folders"),
                    refused_layout=res.get("refused_layout"),
                    refused_overlap=res.get("refused_overlap"),  # row 613: a count, never a path
                    refused_shape=res.get("refused_shape"),  # row 621: counts, never a path
                    refused_reserved=res.get("refused_reserved"),
                    refused_closed=res.get("refused_closed"),
                    restored_unlisted=sum((res.get("restored_unlisted") or {}).values()),
                    # counts and fixed reason codes only, never a name
                    changed_after_placing=res.get("changed_after_placing"),
                    placed_not_read_back=res.get("placed_not_read_back"),
                    placed_not_read_back_by_why=dict(res.get("placed_not_read_back_by_why") or {}),
                    leftover_temps=res.get("leftover_temps"),
                    leftover_temp_bytes=res.get("leftover_temp_bytes"),
                    # row 731: numbers and fixed reason codes only
                    leftover_temps_before=res.get("leftover_temps_before"),
                    leftover_temp_bytes_before=res.get("leftover_temp_bytes_before"),
                    leftover_temps_removed=res.get("leftover_temps_removed"),
                    leftover_temp_bytes_removed=res.get("leftover_temp_bytes_removed"),
                    leftover_temps_kept_by_why=dict(res.get("leftover_temps_kept_by_why") or {}),
                    leftover_temp_folders_unread_by_why=dict(res.get("leftover_temp_folders_unread_by_why") or {}),
                    # row 747: the same for the count at the end
                    leftover_temp_folders_uncounted_by_why=dict(res.get("leftover_temp_folders_uncounted_by_why") or {}),
                )
                storage_events.run_ended(
                    note,
                    ("cancelled" if cancelled else "paused") if res["stopped"] else "ok",
                    restored=res.get("restored"), skipped=res.get("skipped"),
                )
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._state = "error"
                    self._error = record_text(exc)
                storage_events.run_ended(note, "error", failure=type(exc).__name__)
                raise
            finally:
                storage_events.run_ended(note, "ended-without-a-recorded-outcome")

    def _run_verify(self, srcp: Path, _items: list[BackupItem], _cats: list[str]) -> None:
        # A verify is a full read of the whole set -- 1521 s of one field import
        # was verification alone -- so it belongs in the journal for the same
        # reason the copy does.
        with runlog.run("verify", label=srcp.name, dest=str(srcp)):
            note = storage_events.run_started("verify", via="folder")
            try:
                res = verify_folder_backup(
                    srcp, progress_cb=self._on_prog, should_stop=self._stop.is_set
                )
                with self._lock:
                    cancelled = self._cancelled  # read ONCE: the state, the run journal and the storage record must agree
                    if res.get("stopped"):
                        self._state = "cancelled" if cancelled else "paused"
                    else:
                        self._state = "done"
                    self._verify = res
                    self._progress = {**self._progress, "verify": res}
                checked, mismatches = _verify_counts(res)
                runlog.end(
                    ("cancelled" if cancelled else "paused") if res.get("stopped") else "ok",
                    checked=checked, mismatches=mismatches,
                )
                # The set's own verdict only for a verify that ran to its end: a stopped one has no verdict, and ``ok`` False there
                # would read as a bad set.
                storage_events.run_ended(
                    note,
                    ("cancelled" if cancelled else "paused") if res.get("stopped") else "ok",
                    checked=checked,
                    mismatches=mismatches,
                    set_ok=None if res.get("stopped") else bool(res.get("ok")),
                )
            except Exception as exc:  # noqa: BLE001 - surface the failure, never crash the thread
                with self._lock:
                    self._state = "error"
                    self._error = record_text(exc)
                storage_events.run_ended(note, "error", failure=type(exc).__name__)
                raise
            finally:
                storage_events.run_ended(note, "ended-without-a-recorded-outcome")

    def pause(self) -> None:
        self._stop.set()  # the worker stops between/within files; state -> paused

    def resume(self) -> dict:
        with self._lock:
            if self._state not in ("paused", "error", "cancelled"):
                raise RuntimeError("Nothing paused to resume.")
            dest, cats, mode = self._dest, list(self._categories), self._mode
        if dest is None:
            raise RuntimeError("No previous folder backup to resume.")
        return self.start(dest, cats, mode=mode)

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
        self._stop.set()

    def forget_paused(self, dest: str) -> None:
        """A PAUSED copy into ``dest`` that its owner (the backup export, R701) has cancelled
        reads ``cancelled`` from now on, so nothing offers to resume it. Nothing else changes."""
        with self._lock:
            if self._state != "paused" or self._mode != "backup" or self._dest is None or self._alive():
                return
            try:
                same = Path(self._dest).resolve() == Path(dest).resolve()
            except OSError:
                same = False
            if same:
                self._state = "cancelled"

    def status(self) -> dict:
        with self._lock:
            out = {
                "state": self._state,
                "mode": self._mode,
                "dest": self._dest,
                "categories": list(self._categories),
                "progress": dict(self._progress),
                "error": self._error,
                "running": self._alive(),
                "started_at": self._started_at,
            }
            if self._verify is not None:
                out["verify"] = self._verify  # the last verify verdict (read-only)
            return out


_FOLDER_MANAGER: FolderBackupManager | None = None
_FOLDER_MANAGER_LOCK = threading.Lock()


def get_folder_manager() -> FolderBackupManager:
    """Process-wide singleton so the job is visible across requests + in /api/jobs."""
    global _FOLDER_MANAGER
    with _FOLDER_MANAGER_LOCK:
        if _FOLDER_MANAGER is None:
            _FOLDER_MANAGER = FolderBackupManager()
        return _FOLDER_MANAGER
