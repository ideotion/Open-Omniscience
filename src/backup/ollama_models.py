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
    a JSON manifest referencing ``blobs/sha256-<hex>`` files. So DEDUP BY CHECKSUM is
    INHERENT (a blob shared by two models is stored once, by its sha256 name) and
    "never overwrite a differing blob" is automatic (same name ⇒ identical content).
  * Restore = copy the manifests + the missing blobs into the target store; existing
    blobs are skipped (already identical). Bit-identical, never destructive.

This module is pure filesystem + zipfile (no network, no Ollama process); the
caller decides WHICH models and WHEN (opt-in). Bandit/zip-slip safe: every archive
member is validated before extraction.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

_MANIFESTS = "manifests"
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


def _has_manifests(store: Path) -> bool:
    """True if the store holds at least one manifest we can SEE (readable). A
    PermissionError (the protected service store) reads as 'not here for us'."""
    mroot = store / _MANIFESTS
    try:
        return mroot.is_dir() and any(mroot.iterdir())
    except (OSError, PermissionError):
        return False


def default_store() -> Path:
    """The Ollama model store path (may not exist yet — used as a restore target too).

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
        if _has_manifests(p):
            return p
    try:
        from src.llm.model_store import ollama_store

        return ollama_store()
    except Exception:  # noqa: BLE001 - never fail to name a store
        return Path.home() / ".ollama" / "models"


def _read_refused(mroot: Path) -> bool:
    """True when reading ``manifests/`` (any folder, any manifest) is refused, as the service install's store is."""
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


def store_status(store: Path | None = None) -> dict:
    """Honest status of the model store for the backup UI.

    Reports the chosen store, the readable models, AND — crucially — whether a
    PROTECTED store exists that we cannot read (the Linux service install). When
    models can't be reached we degrade LOUDLY with an actionable hint (set
    OLLAMA_MODELS to a path you own), never a silent "no models". No network.
    """
    store = store or default_store()
    models = list_models(store)
    # Look for a candidate that exists but is unreadable to us (protected), so we can
    # explain WHERE the models are and HOW to make them backup-able.
    protected_path: str | None = None
    for p in candidate_stores():
        mroot = p / _MANIFESTS
        try:
            present = mroot.is_dir()
        except OSError:
            present = True  # a stat error usually means a permission wall
        if not present:
            continue
        # Protected means a read was REFUSED, never merely empty: a readable store with no models
        # (an empty manifests folder, or every model removed) is a real zero, not a protected one
        # (row 277 -- the Library counts a protected store as "not read").
        if not _read_refused(mroot) or (str(p) == str(store) and models):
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
        "store_present": (store / _MANIFESTS).is_dir(),
        "models": [m.to_dict() for m in models],
        "total_bytes": sum(m.bytes for m in models),
        "protected_store": protected_path,
        "candidates": [str(p) for p in candidate_stores()],
        "hint": hint,
    }


def _digest_to_blob(digest: str) -> str | None:
    """``sha256:<hex>`` -> the blob filename ``sha256-<hex>`` (None if malformed)."""
    if not digest or ":" not in digest:
        return None
    algo, hexv = digest.split(":", 1)
    if not algo.isalnum() or not hexv or not all(c in "0123456789abcdefABCDEF" for c in hexv):
        return None
    return f"{algo}-{hexv}"


@dataclass
class ModelEntry:
    ref: str                       # host/ns/model:tag (display)
    manifest_rel: str              # POSIX path under manifests/
    blobs: list[str] = field(default_factory=list)   # blob filenames (sha256-...)
    bytes: int = 0
    #: How many blob entries of the manifest (its config, a layer) gave no blob name: no digest, or one this module
    #: does not map. Such a model's files are not all known. Not part of ``to_dict``.
    unmapped: int = 0

    def to_dict(self) -> dict:
        return {"ref": self.ref, "manifest_rel": self.manifest_rel, "blobs": self.blobs, "bytes": self.bytes}


#: The name the app's copies give a file while it is being placed: ``<name>.<8 lower hex>.oopart`` (the form of
#: ``folder_backup._temp_for``). The plain ``<name>.oopart`` is NOT taken here: a model tag may end that way.
_PER_COPY_TEMP = re.compile(r"(?s).+\.[0-9a-f]{8}\.oopart")


def _never_a_tag(name: str) -> bool:
    """A file name under ``manifests/`` that is no model tag: a copy's per-copy temporary name, a name that starts
    with a dot (a file manager's own file) or ends with ``~`` (an editor's backup)."""
    return name.startswith(".") or name.endswith("~") or _PER_COPY_TEMP.fullmatch(name) is not None


def list_models(store: Path) -> list[ModelEntry]:
    """Enumerate installed models by walking ``manifests/``; resolve each one's blobs
    + total size. Malformed/half-written manifests are skipped (best-effort, never
    raises). Returns [] when the store has no manifests. A file named like a copy's
    per-copy temporary file (``<name>.<8 hex>.oopart``: a manifest that was being
    placed), or whose name starts with a dot or ends with ``~``, is not a model and is
    passed over (:func:`_never_a_tag`). A tag that ends in a plain ``.oopart`` is a model."""
    mroot = store / _MANIFESTS
    broot = store / _BLOBS
    out: list[ModelEntry] = []
    if not mroot.is_dir():
        return out
    try:
        files = sorted(p for p in mroot.rglob("*") if p.is_file() and not _never_a_tag(p.name))
    except (OSError, PermissionError):
        # A protected store (e.g. the ollama-user-owned service dir): we can see the
        # directory but not its contents. Report nothing here; store_status() turns
        # this into honest, actionable guidance rather than a silent empty result.
        return out
    for mf in files:
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - skip unreadable/partial manifests
            continue
        rel_parts = mf.relative_to(mroot).parts
        # <host>/<ns>/<model>/<tag>  ->  host/ns/model:tag
        ref = "/".join(rel_parts[:-1]) + ":" + rel_parts[-1] if len(rel_parts) >= 2 else "/".join(rel_parts)
        # A manifest is a JSON object whose layers, when it has any, are a list: anything else is skipped like a
        # manifest that does not parse (``[]`` used to raise here).
        if not isinstance(data, dict):
            continue
        layers = data.get("layers") or []
        if not isinstance(layers, list):
            continue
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
        blobs, total = [], 0
        for d in digests:
            fn = _digest_to_blob(d) if isinstance(d, str) else None
            if not fn:
                unmapped += 1
                continue
            if fn not in blobs:
                blobs.append(fn)
                bp = broot / fn
                if bp.is_file():
                    total += bp.stat().st_size
        out.append(ModelEntry(ref=ref, manifest_rel=mf.relative_to(mroot).as_posix(), blobs=blobs, bytes=total, unmapped=unmapped))
    return out
