"""
Companion backup of the local Ollama model store (maintainer-asked 2026-06-17:
"there should be an option to integrate [LLM models in the backup] to avoid
re-downloading models").

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

DESIGN (ledger, the wiki-dump-inclusion family):
  * Models live in OLLAMA's OWN store (``$OLLAMA_MODELS`` or ``~/.ollama/models``),
    OUTSIDE the app's data_dir — so this is a SEPARATE, OPT-IN companion artifact,
    never woven into the signed oo-backup-2 (which stays small + quick).
  * Ollama's store is content-addressed: ``manifests/<host>/<ns>/<model>/<tag>`` is
    a JSON manifest referencing ``blobs/sha256-<hex>`` files. Newer versions (seen in
    0.40.26) record a pulled model under ``manifests-v2/`` instead, as a link to its
    manifest among the blobs (a plain copy on Windows), and take the old entry away;
    a name in both folders is the newer one's. So DEDUP BY CHECKSUM is
    INHERENT (a blob shared by two models is stored once, by its sha256 name) and
    "never overwrite a differing blob" is automatic (same name ⇒ identical content).
  * Restore = copy the manifests + the missing blobs into the target store; existing
    blobs are skipped (already identical). Bit-identical, never destructive.

This module is pure filesystem + zipfile (no network, no Ollama process); the
caller decides WHICH models and WHEN (opt-in). Bandit/zip-slip safe: every archive
member is validated before extraction.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

_MANIFESTS = "manifests"
_MANIFESTS_V2 = "manifests-v2"
#: The folders that name models, in the order Ollama looks a name up: the newer one wins.
TREES = (_MANIFESTS_V2, _MANIFESTS)
_BLOBS = "blobs"

# The Linux systemd default. The official `curl | sh` install runs Ollama as a
# dedicated ``ollama`` SYSTEM USER, so the store is that user's home —
# /usr/share/ollama/.ollama/models — NOT ~/.ollama/models, and it is owned by the
# ollama user (mode 0700), so the app (running as the human user) cannot read it.
# Backing models up then needs OLLAMA_MODELS pointed at a path the user owns
# (systemctl edit ollama.service -> Environment="OLLAMA_MODELS=/your/path").
_LINUX_SERVICE_STORE = Path("/usr/share/ollama/.ollama/models")


def candidate_stores() -> list[Path]:
    """Ordered, de-duplicated candidate model-store locations, most authoritative
    first: ``$OLLAMA_MODELS`` (explicit), THE APP'S OWN STORE, the per-user default
    ``~/.ollama/models``, and (on Linux) the protected systemd-service location. Used
    to FIND models even when the user installed Ollama as a service, and to explain
    where they are.

    THE APP'S OWN STORE WAS MISSING HERE, and its absence was the whole defect
    (2026-08-11 field report: "ollama models did download into ~/.ollama, yet there is
    another folder containing ollama models in .../data/models/ollama"). Since
    2026-08-04 a daemon this app spawns is pointed at ``data/models/ollama``, so that
    folder is where our own pulls land — and nothing in this list knew about it. The
    consequences were not cosmetic:

      * :func:`default_store` fell through to ``~/.ollama/models`` even when the app
        folder was the ONLY populated store, so the model BACKUP enumerated the wrong
        directory and silently carried none of the operator's models;
      * ``model_store.store_report()`` compared its configured path against that same
        wrong answer and reported a split that did not exist, pointing the operator at
        a migration they did not need.

    It is listed AFTER ``$OLLAMA_MODELS`` because an explicit operator choice still
    wins, and BEFORE ``~/.ollama`` because when both hold models the app-owned one is
    the one our daemon reads.
    """
    out: list[Path] = []
    env = os.getenv("OLLAMA_MODELS")
    if env:
        out.append(Path(env))
    try:
        from src.llm.model_store import ollama_store

        out.append(ollama_store())
    except Exception:  # noqa: BLE001 - a store list must never fail to build
        pass
    out.append(Path.home() / ".ollama" / "models")
    if sys.platform.startswith("linux"):
        out.append(_LINUX_SERVICE_STORE)
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        if str(p) not in seen:
            seen.add(str(p))
            uniq.append(p)
    return uniq


def has_models(store: Path) -> bool:
    """True if the store holds at least one manifest we can SEE (readable). A
    PermissionError (the protected service store) reads as 'not here for us'."""
    for tree in TREES:
        try:
            if (store / tree).is_dir() and any((store / tree).iterdir()):
                return True
        except (OSError, PermissionError):
            continue
    return False


def default_store() -> Path:
    """The Ollama model store path (may not exist yet). A restore writes there too, unless this app cannot
    (``folder_backup.models_target``).

    ``$OLLAMA_MODELS`` always wins (explicit operator intent). Otherwise we pick the
    first candidate that actually holds READABLE models — so a service install whose
    models live in /usr/share/ollama is found, not silently missed — and fall back to
    the APP'S OWN store. We never bundle models in the repo; this only reads/writes
    the user's OWN store.

    THE FALLBACK IS THE APP FOLDER, not ``~/.ollama``, and that is a change of
    destination rather than of detection: it is reached only when NO candidate holds
    any model, i.e. on a machine with nothing to find, where the value's real job is
    to be the target a model restore writes into. Writing those into the folder a
    daemon we spawn already reads is the point of the store move; the old fallback put
    them somewhere our own daemon would not look.
    """
    env = os.getenv("OLLAMA_MODELS")
    if env:
        return Path(env)
    for p in candidate_stores():
        if has_models(p):
            return p
    try:
        from src.llm.model_store import ollama_store

        return ollama_store()
    except Exception:  # noqa: BLE001 - never fail to name a store
        return Path.home() / ".ollama" / "models"


def _read_refused(mroot: Path) -> bool:
    """True when reading a manifests folder (any folder, any manifest) is refused, as the service install's store is."""
    if not os.access(mroot, os.R_OK | os.X_OK):
        return True
    refused: list[OSError] = []
    try:
        for _ in mroot.iterdir():
            break
        for dirpath, _dirs, files in os.walk(mroot, onerror=refused.append):
            # A manifest we can list but not open is refused too (files owned by the service user).
            # A dangling link is not a refusal (os.path.exists follows it and says False).
            if refused or any(
                os.path.exists(fp) and not os.access(fp, os.R_OK)
                for fp in (os.path.join(dirpath, f) for f in files)
            ):
                return True
    except OSError:
        return True
    return bool(refused)


def is_protected(store: Path) -> bool:
    """True when the store names models in a folder this app is refused to read."""
    for tree in TREES:
        mroot = store / tree
        try:
            present = mroot.is_dir()
        except OSError:
            present = True  # a stat error usually means a permission wall
        if present and _read_refused(mroot):
            return True
    return False


def store_status(store: Path | None = None) -> dict:
    """Honest status of the model store for the backup UI.

    Reports the chosen store, the readable models, AND — crucially — whether a
    PROTECTED store exists that we cannot read (the Linux service install). When
    models can't be reached we degrade LOUDLY with an actionable hint (set
    OLLAMA_MODELS to a path you own), never a silent "no models". No network.
    """
    store = store or default_store()
    models = named_models(store)
    # Look for a candidate that exists but is unreadable to us (protected), so we can
    # explain WHERE the models are and HOW to make them backup-able.
    protected_path: str | None = None
    for p in candidate_stores():
        # Protected means a read was REFUSED, never merely empty: a readable store with no models
        # (an empty manifests folder, or every model removed) is a real zero, not a protected one
        # (row 277 -- the Library counts a protected store as "not read").
        if not is_protected(p) or (str(p) == str(store) and models):
            continue
        protected_path = str(p)
        break
    hint = None
    if not models:
        if protected_path:
            hint = (
                f"Ollama's models appear to be in a protected location ({protected_path}) "
                "that this app can't read. On Linux the service install runs as the "
                "'ollama' user. To back them up, point OLLAMA_MODELS at a path you own "
                "(systemctl edit ollama.service → Environment=\"OLLAMA_MODELS=/your/path\", "
                "then daemon-reload + restart ollama), or copy the store somewhere readable."
            )
        else:
            hint = (
                "No Ollama models found. Pull a model first, or set OLLAMA_MODELS if your "
                "store is in a custom location."
            )
    return {
        "store": str(store),
        "store_present": any((store / tree).is_dir() for tree in TREES),
        "models": [m.to_dict() for m in models],
        "total_bytes": sum(m.bytes for m in models),
        "protected_store": protected_path,
        "candidates": [str(p) for p in candidate_stores()],
        "hint": hint,
    }


_DIGEST = re.compile(r"sha256:([0-9a-fA-F]{1,64})")


def _digest_to_blob(digest: str) -> str | None:
    """``sha256:<hex>`` -> the blob filename ``sha256-<hex>`` (None if malformed, or longer than a sha256: a name no
    folder can hold would otherwise stop the whole listing)."""
    fit = _DIGEST.fullmatch(digest or "")
    return f"sha256-{fit[1]}" if fit else None


@dataclass
class ModelEntry:
    ref: str                       # host/ns/model:tag (display)
    manifest_rel: str              # POSIX path under its manifests folder (``tree``)
    blobs: list[str] = field(default_factory=list)   # blob filenames (sha256-...)
    bytes: int = 0
    #: How many blob entries of the manifest (its config, a layer) gave no blob name: no digest, or one this module
    #: does not map. Such a model's files are not all known. Not part of ``to_dict``.
    unmapped: int = 0
    tree: str = _MANIFESTS         # the folder that names it: ``manifests`` or ``manifests-v2``
    digest: str = ""               # sha256 of the manifest's bytes: two entries of one name agree when it is the same
    #: The manifest's own blob, which a ``manifests-v2`` entry leads to (also in ``blobs``). None: it has none.
    manifest_blob: str | None = None
    #: The blobs that are manifests themselves, which a list of manifests names (also in ``blobs``). While the entry is there
    #: they say which files are its own.
    children: list[str] = field(default_factory=list)
    missing: int = 0               # blobs it lists that are not in the store
    shadowed: bool = False         # the newer folder holds the same name: Ollama does not see this entry

    @property
    def path_rel(self) -> str:
        """POSIX path under the store."""
        return f"{self.tree}/{self.manifest_rel}"

    @property
    def key(self) -> str:
        """The name as Ollama LISTS models: with case, and one name for its two public hosts."""
        return self.ref

    def to_dict(self) -> dict:
        return {"ref": self.ref, "manifest_rel": self.manifest_rel, "blobs": self.blobs, "bytes": self.bytes}


#: The name the app's copies give a file while it is being placed: ``<name>.<8 lower hex>.oopart`` (the form of
#: ``folder_backup._temp_for``). The plain ``<name>.oopart`` is NOT taken here: a model tag may end that way.
_PER_COPY_TEMP = re.compile(r"(?s).+\.[0-9a-f]{8}\.oopart")


def _never_a_tag(name: str) -> bool:
    """A file name under ``manifests/`` that is no model tag: a copy's per-copy temporary name, a name that starts
    with a dot (a file manager's own file) or ends with ``~`` (an editor's backup)."""
    return name.startswith(".") or name.endswith("~") or _PER_COPY_TEMP.fullmatch(name) is not None


_PUBLIC_HOSTS = ("registry.ollama.ai", "ollama.com")  # Ollama's old and new spelling of its own registry
_MANIFEST_LIST = "application/vnd.ollama.manifest.list.v2+json"
_NAME_PARTS = 4  # <host>/<namespace>/<model>/<tag>
_MANIFEST_MAX_BYTES = 16 << 20  # far above a real one, which is a few kilobytes


def _ref_of(parts: tuple[str, ...]) -> str:
    """``<host>/<ns>/<model>/<tag>`` as ``host/ns/model:tag``. Its public registry has one spelling here, whichever folder
    names the model; a port is written ``%3A`` in the newer one."""
    if len(parts) < 2:
        return "/".join(parts)
    host = parts[0].replace("%3A", ":").replace("%3a", ":")
    if len(parts) == 4 and host.lower() in _PUBLIC_HOSTS:
        host = _PUBLIC_HOSTS[0]
    return "/".join((host, *parts[1:-1])) + ":" + parts[-1]


def _is_file(p: Path) -> bool:
    """``p.is_file()``, and False for one entry the system cannot look at (a link it refuses to follow), so that it never
    takes the rest of its folder with it."""
    try:
        return p.is_file()
    except OSError:
        return False


def _one_name(parts: tuple[str, ...]) -> tuple[str, ...]:
    """The parts of :func:`_ref_of` as Ollama LOOKS a model up: without case (asked for ``m``, it may open ``M``). The first
    of them, for a folder on the way to it."""
    if not parts:
        return ()
    host = parts[0].lower().replace("%3a", ":")
    return (_PUBLIC_HOSTS[0] if host in _PUBLIC_HOSTS else host, *(p.lower() for p in parts[1:]))


def places_by_name(store: Path) -> dict[tuple[str, ...], set[str]]:
    """Every place in the store that names a model, readable or not, by the name Ollama looks up (:func:`_one_name`): the
    POSIX paths under the store, in both manifests folders, through a linked folder too. A folder this app may not look
    into is there under the parts of its own name: what it names is not known. See :func:`other_places`."""
    out: dict[tuple[str, ...], set[str]] = {}
    ways: list[tuple[str, ...]] = [(tree,) for tree in TREES]
    while ways:
        way = ways.pop()
        at = "/".join(way)
        try:
            names = os.listdir(store / at)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            out.setdefault(_one_name(way[1:]), set()).add(at)
            continue
        for name in names:
            whole = len(way) == _NAME_PARTS  # a tag, not a folder on the way to one
            if whole and _never_a_tag(name):
                continue
            try:
                mode = os.stat(store / at / name).st_mode
            except FileNotFoundError:
                continue  # gone, or a link to nothing: Ollama finds no model there either
            except OSError:
                mode = None  # a link that loops, a folder that may not be entered: there, and not known
            if mode is None or (whole and stat.S_ISREG(mode)):
                out.setdefault(_one_name((*way[1:], name)), set()).add(f"{at}/{name}")
            elif not whole and stat.S_ISDIR(mode):
                ways.append((*way, name))
    return out


def other_places(names: dict[tuple[str, ...], set[str]], path_rel: str) -> set[str]:
    """Where a store (``names``: its :func:`places_by_name`) already names the model that ``path_rel`` (POSIX, under the
    store) would name, ``path_rel`` itself apart, and the folders it may be named in that this app may not look into.
    Empty for anything that is not a manifest."""
    tree, *parts = path_rel.split("/")
    if tree not in TREES or len(parts) != _NAME_PARTS:
        return set()
    name = _one_name(tuple(parts))
    return set().union(*(names.get(name[:n], set()) for n in range(_NAME_PARTS + 1))) - {path_rel}


def model_name(path_rel: str) -> tuple[str, ...]:
    """The name Ollama looks up (:func:`_one_name`) for a manifest's POSIX path under its store."""
    return _one_name(tuple(path_rel.split("/")[1:]))


def names_a_model(path_rel: str) -> bool:
    """Whether a path of :func:`other_places` is a model's own place, not a folder that could not be looked into."""
    return path_rel.count("/") == _NAME_PARTS


def _is_named_as_ollamas(real: str) -> bool:
    """Whether a file's real path is a blob's, or an entry's in a manifests folder."""
    parts = PurePosixPath(real).parts
    return bool(re.fullmatch(r"sha256-[0-9a-f]{64}", parts[-1])) or len(parts) > _NAME_PARTS and parts[-_NAME_PARTS - 1] in TREES


def _read_manifest(path: Path) -> tuple[bytes, dict] | None:
    """The manifest at ``path``, or None when it is not one: a manifest is small, and a file that is not is never read whole."""
    from src.database.connect import open_looked_at

    try:
        # To close a file opened plainly drops this process's locks on it, and this one may be the library, by a second name or a link (R789).
        with open_looked_at(path, _is_named_as_ollamas) as f:
            raw = f.read(_MANIFEST_MAX_BYTES + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= _MANIFEST_MAX_BYTES else None
    except Exception:  # noqa: BLE001 - unreadable, partial or not JSON
        return None
    return (raw, data) if isinstance(data, dict) else None


def _digests(data: dict, broot: Path) -> tuple[list, int, list] | None:
    """The blob digests a manifest names, how many entries gave none, and the digests of the manifests a list of them names;
    None when it is no manifest Ollama would run. A
    list of manifests (one model for several runners) names its children: those that are here, with what they name. A child
    that was never downloaded is not here, and Ollama does without it, but not without all of them; it refuses a list
    inside a list."""
    if data.get("mediaType") != _MANIFEST_LIST:
        plain = _own_digests(data)
        return (*plain, []) if plain is not None else None
    children = data.get("manifests") or []
    if not isinstance(children, list):
        return None
    named: list = []  # the children's own blobs, each once
    out: list = []
    unmapped = usable = 0
    for child in children:
        if not isinstance(child, dict) or child.get("mediaType") == _MANIFEST_LIST:
            return None
        cfg, digest = child.get("config"), child.get("digest")
        if digest and not (isinstance(cfg, dict) and cfg.get("digest")) and not child.get("layers"):
            if digest in named:
                continue
            name = _digest_to_blob(digest) if isinstance(digest, str) else None
            if name is None:
                return None
            if not _is_file(broot / name):
                continue
            named.append(digest)
            read = _read_manifest(broot / name)
            if read is None or read[1].get("mediaType") == _MANIFEST_LIST:
                return None
            child = read[1]
        got = _own_digests(child)
        if got is None:
            return None
        usable += 1
        out += got[0]
        unmapped += got[1]
    return (out, unmapped, named) if usable else None


def lacks_files(manifest: Path, store: Path) -> bool:
    """Whether a file that ``manifest`` names is not in ``store``, or cannot be told (it is no manifest this module reads)."""
    read = _read_manifest(manifest)
    got = _digests(read[1], store / _BLOBS) if read is not None else None
    if got is None or got[1]:
        return True
    return any(not (isinstance(d, str) and (fn := _digest_to_blob(d)) and _is_file(store / _BLOBS / fn)) for d in got[0])


def differs(ours: Path, theirs: Path) -> bool:
    """Whether the manifest ``theirs`` names another model than ``ours``: anything but the spacing is not the same. False when
    ``theirs`` cannot be read or is no manifest Ollama would run: it names no model then, as far as this app can tell. An ``ours``
    that cannot be read differs."""
    a, b = _read_manifest(ours), _read_manifest(theirs)
    if b is None or (a is not None and a[1] == b[1]):
        return False
    return b[1].get("mediaType") == _MANIFEST_LIST or _own_digests(b[1]) is not None


def _own_digests(data: dict) -> tuple[list, int] | None:
    """:func:`_digests` of one manifest that is not a list of them."""
    # A manifest is a JSON object whose layers, when it has any, are a list: anything else is skipped like a
    # manifest that does not parse (``[]`` used to raise here).
    layers = data.get("layers") or []
    if not isinstance(layers, list):
        return None
    digests: list = []
    unmapped = 0
    cfg = data.get("config") or {}
    if isinstance(cfg, dict):
        if cfg.get("digest"):
            digests.append(cfg["digest"])
    else:
        unmapped += 1
    for layer in layers:
        if isinstance(layer, dict) and layer.get("digest"):
            digests.append(layer["digest"])
        else:
            unmapped += 1
    return digests, unmapped


def _entry(mf: Path, mroot: Path, broot: Path) -> ModelEntry | None:
    """The model ``mf`` names, or None when it names none this module can read."""
    rel = mf.relative_to(mroot)
    if len(rel.parts) != _NAME_PARTS:
        return None  # Ollama looks nowhere else in these folders
    read = _read_manifest(mf)
    if read is None:
        return None
    raw, data = read
    got = _digests(data, broot)
    if got is None:
        return None
    digests, unmapped, listed = got
    digest = hashlib.sha256(raw).hexdigest()
    own: str | None = None
    if mroot.name == _MANIFESTS_V2:
        own = f"sha256-{digest}"
        try:
            here = (broot / own).is_file()
            if mf.is_symlink() and not (here and os.path.samefile(mf, broot / own)):
                return None  # a link that does not lead to the blob of its own bytes: Ollama refuses it
        except OSError:
            return None
        own = own if here else None
    children = [fn for d in listed if (fn := _digest_to_blob(d))]
    total = missing = 0
    names: dict[str, None] = {}  # each once, in this order: the model's files, then the manifests that name them
    for d in digests:
        fn = _digest_to_blob(d) if isinstance(d, str) else None
        if fn:
            names[fn] = None
        else:
            unmapped += 1
    names = {fn: None for fn in names if fn not in children and fn != own} | dict.fromkeys((*children, *((own,) if own else ())))
    for fn in names:
        bp = broot / fn
        try:
            total += bp.stat().st_size if bp.is_file() else 0
            missing += 0 if bp.is_file() else 1
        except OSError:
            missing += 1
    return ModelEntry(ref=_ref_of(rel.parts), manifest_rel=rel.as_posix(), blobs=list(names), bytes=total, unmapped=unmapped,
                      tree=mroot.name, digest=digest, manifest_blob=own, children=children, missing=missing)


def list_models(store: Path) -> list[ModelEntry]:
    """Enumerate installed models by walking both manifests folders; resolve each one's blobs
    + total size. Malformed/half-written manifests are skipped (best-effort, never
    raises; :func:`left_out` counts them). Returns [] when the store has no manifests. A file named like a copy's
    per-copy temporary file (``<name>.<8 hex>.oopart``: a manifest that was being
    placed), or whose name starts with a dot or ends with ``~``, is not a model and is
    passed over (:func:`_never_a_tag`). A tag that ends in a plain ``.oopart`` is a model.

    EVERY entry is here, one that the newer folder's entry of the same name hides included (``shadowed``): a move must know
    all of them. :func:`named_models` is the list a person is shown."""
    out: list[ModelEntry] = []
    seen: set[str] = set()
    for tree in TREES:
        mroot = store / tree
        try:
            if not mroot.is_dir():
                continue
            files = sorted(p for p in mroot.rglob("*") if _is_file(p) and not _never_a_tag(p.name))
        except (OSError, PermissionError):
            # A protected store (e.g. the ollama-user-owned service dir): we can see the
            # directory but not its contents. Report nothing here; store_status() turns
            # this into honest, actionable guidance rather than a silent empty result.
            continue
        found = [m for mf in files if (m := _entry(mf, mroot, store / _BLOBS)) is not None]
        # Under one name Ollama takes its old host's entry first.
        for m in sorted(found, key=lambda m: not m.manifest_rel.startswith(_PUBLIC_HOSTS[0] + "/")):
            m.shadowed = m.key in seen
            seen.add(m.key)
        out += found
    return out


def named_models(store: Path) -> list[ModelEntry]:
    """The models Ollama itself would list: :func:`list_models` without the entries a newer one of the same name hides."""
    return [m for m in list_models(store) if not m.shadowed]


def _unlisted(store: Path, listed: list[ModelEntry]) -> list[str]:
    """The names in the store's manifests folders that :func:`list_models` (``listed``) could not read as a model."""
    known = {m.path_rel for m in listed}
    out: list[str] = []
    for tree in TREES:
        for dirpath, _dirs, files in os.walk(store / tree):
            for f in files:
                rel = (Path(dirpath) / f).relative_to(store)
                parts = rel.parts[1:]
                if len(parts) == _NAME_PARTS and not _never_a_tag(f) and rel.as_posix() not in known:
                    out.append(_ref_of(parts))
    return out


def unknown_indexes(store: Path) -> bool:
    """Whether models may be named here where this module does not look: in another folder with such a name (a later
    Ollama's), or below a linked folder, which Ollama follows. What is named there is not known."""
    try:
        if any(p.name.startswith(_MANIFESTS) and p.name not in TREES for p in store.iterdir()):
            return True
    except OSError:
        return False
    return any(os.path.islink(os.path.join(at, d)) for tree in TREES for at, dirs, _files in os.walk(store / tree) for d in dirs)


def left_out(store: Path | None = None) -> dict:
    """What a backup of ``store`` (the one a backup takes) does not carry, so that it can be said before it is made:
    ``models``, how many are only in another readable store (or another version of one is), name nothing this app could
    read, or have files that are not there (None: a store has a folder this app does not read, so it cannot be said);
    ``protected``, whether some store may not be read at all."""
    store = store or default_store()
    taken = list_models(store)
    carried = {(m.key, m.digest) for m in taken if not m.shadowed}
    left = {(m.key, m.digest) for m in taken if not m.shadowed and (m.missing or m.unmapped)}
    unread = set(_unlisted(store, taken))
    protected, unknown = is_protected(store), unknown_indexes(store)
    for other in candidate_stores():
        if str(other) == str(store):
            continue
        protected = protected or is_protected(other)
        unknown = unknown or unknown_indexes(other)
        there = list_models(other)
        left |= {(m.key, m.digest) for m in there if not m.shadowed} - carried
        unread |= set(_unlisted(other, there))
    unread -= {name for name, _digest in left | carried}  # a model that is read somewhere is counted there
    return {"models": None if unknown else len(left) + len(unread), "protected": protected}
