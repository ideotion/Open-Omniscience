"""Where local model weights live -- inside the app's own folder, by default.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Maintainer, 2026-08-04: "Make sure all local models are stored in the
Open-Omniscience directory. Currently Ollama models are stored in '.ollama' in
/user/home, move them to the app's folder."

Both backends already honour an environment variable for this -- Ollama reads
``OLLAMA_MODELS``, Hugging Face reads ``HF_HOME``/``HF_HUB_CACHE`` -- so the app does
not need to fight either one. It needs to set them, and to be honest about the one
case where setting them does nothing.

THE HONEST LIMIT, stated first because it is the thing most easily fabricated: an
environment variable reaches a process THIS APP SPAWNS. An Ollama daemon started by
systemd or launchd, or by the operator in their own terminal, has its own
environment and keeps using its own store. So:

  * models pulled through a daemon this app started land in the app folder;
  * a daemon someone else started keeps its own store, and :func:`store_report`
    says which store is ACTUALLY in effect rather than claiming the move happened.

Reporting the configured path as though it were the live one would be exactly the
"a setting that looks applied" defect -- the operator would see the app folder,
find their models still in ``~/.ollama``, and have no way to tell why.

AN EXPLICIT OPERATOR CHOICE ALWAYS WINS. If ``OLLAMA_MODELS`` or ``HF_HOME`` is
already set in the environment, that value is used untouched. Someone who has put
their weights on a second drive did so deliberately, and silently relocating several
GB because an app preferred its own folder is not a default, it is a surprise.

MIGRATION IS A COPY, NOT A MOVE, UNTIL IT IS VERIFIED. Nothing at the destination is
ever overwritten (a name that is taken is left as it is; a name alone proves nothing
about the bytes behind it), and a copy that is interrupted leaves the source intact.
Deleting the source is a separate, explicit step, and it only removes an original
whose copy was read again and matches (:func:`migrate_ollama_store`).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import logging
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, cast

from src.monitoring.secret_scrub import HELD_ENV_VARS, log_failure, record_text
from src.paths import data_dir

_LOG = logging.getLogger("llm.model_store")

_TREES = ("manifests-v2", "manifests")  # src/backup/ollama_models.py TREES: the folders that name models (held together by a test)
_BLOBS = "blobs"

# R114: ``scripts/launch.sh`` starts the app SERVER with ``MALLOC_ARENA_MAX=2`` when nobody chose a
# value, and sets this variable to "1" on that command and only then. The cap was ruled and measured
# for the server alone, so the engines the server starts do not take the launcher's default
# (:func:`launch_env`); the marker is the only way to tell that default from a value the operator
# chose, which they keep. A test ties the launcher's spelling of it to this one.
ARENA_DEFAULT_MARKER = "OO_ARENA_MAX_DEFAULTED"
_ARENA_VAR = "MALLOC_ARENA_MAX"

#: The variable that hands the app its passphrase (``src.database.connect`` reads it at import, and a scripted or headless start
#: sets it). It and the variable that wraps the signing keys (``OO_KEY_PASSPHRASE``) are the secrets the server's environment can
#: hold, and no child that is not the app's own code has a use for either: ``secret_scrub.HELD_ENV_VARS`` lists both, and
#: :func:`child_env` leaves both out.
PASSPHRASE_ENV = "OO_DB_PASSPHRASE"


def child_env(base: dict | None = None) -> dict:
    """A copy of the environment (``base``, default ``os.environ``) for a child that is not the app's own code, WITHOUT the
    passphrases (:data:`~src.monitoring.secret_scrub.HELD_ENV_VARS`: the store's, :data:`PASSPHRASE_ENV`, and the signing keys').

    The engines the app starts (Ollama, vLLM), their weights download and the installer script are third-party programs that
    run for a long time and can reach the network. An environment variable is in the memory of the process that holds it, in
    ``/proc/<pid>/environ`` and in anything a crash of it writes, and none of them can open the corpus or has a reason to try:
    the passphrase stays in the one process that opens it. The children the app starts that DO need it (the restore child and
    the OSM reference run) are given it by name, and not by inheritance.

    ``NETRC`` names an empty file (row 1534): pip, uv and the weights' downloader look in ``~/.netrc`` for a login for each host they
    contact and send it. None of the three reads that file here. A package mirror that needs a login
    takes it from the address in the person's own pip settings, or uv's for uv."""
    env = dict(base if base is not None else os.environ)
    for name in HELD_ENV_VARS:
        env.pop(name, None)
    env["NETRC"] = os.devnull
    return env


def app_models_root() -> Path:
    """The app-owned root for every locally downloaded model artifact."""
    return data_dir() / "models"


def ollama_store() -> Path:
    """Where Ollama should keep its models: the operator's ``OLLAMA_MODELS`` if they
    set one, else the app's own folder."""
    env = (os.getenv("OLLAMA_MODELS") or "").strip()
    if env:
        return Path(env)
    return app_models_root() / "ollama"


def hf_home() -> Path:
    """Where Hugging Face should cache weights for vLLM.

    ``HF_HOME`` rather than ``HF_HUB_CACHE`` because HF puts more than the hub cache
    under it (tokenizers, locks), and pointing the whole home at the app folder keeps
    those together instead of scattering half of it back into ``~/.cache``.
    """
    for var in ("HF_HUB_CACHE", "HF_HOME"):
        env = (os.getenv(var) or "").strip()
        if env:
            # HF_HUB_CACHE points AT the hub dir; HF_HOME contains it. Normalise to the
            # home so callers have one meaning.
            return Path(env).parent if var == "HF_HUB_CACHE" else Path(env)
    return app_models_root() / "huggingface"


def hf_hub_cache() -> Path:
    """The Hugging Face hub cache folder itself -- the folder that holds ``models--*`` (R784, R786).

    In HF's own precedence: ``HF_HUB_CACHE`` IS that folder, whatever it is named; otherwise it is
    ``hub`` under ``HF_HOME``; otherwise ``hub`` under the app's own Hugging Face home. NOT
    ``hf_home()``: that answers the PARENT of ``HF_HUB_CACHE``, which can be the app's data folder or a
    person's home folder -- and the uninstall offered to delete it as "the Hugging Face models" (R786).
    ``~`` is expanded as huggingface_hub expands it: left as is, "~/hf-cache" is a RELATIVE path."""
    explicit = (os.getenv("HF_HUB_CACHE") or "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    return Path(os.path.expanduser(os.fspath(hf_home() / "hub")))


def legacy_hf_home() -> Path | None:
    """Hugging Face's OWN default cache home -- where weights downloaded before
    2026-08-04 still are.

    Pointing ``HF_HOME`` at the app folder moved where NEW weights land. It also, and
    this was not thought through, made every EXISTING download invisible: the probe and
    the activation guard both read the app folder, so a vLLM whose weights had been
    fetched months ago reported "not in the local model cache" and refused to start --
    several GB of real data on the disk, and an operator told they had never downloaded
    it. The 2026-08-04 field report ("vLLM doesn't seem to start", on a machine that had
    just been reinstalled) is exactly the shape this produces.

    Returns None when the operator set ``HF_HOME``/``HF_HUB_CACHE`` themselves: their
    choice IS the location, so there is no "legacy" elsewhere to reconcile with.
    """
    if (os.getenv("HF_HOME") or "").strip() or (os.getenv("HF_HUB_CACHE") or "").strip():
        return None
    xdg = (os.getenv("XDG_CACHE_HOME") or "").strip()
    base = Path(xdg) if xdg else Path.home() / ".cache"
    legacy = base / "huggingface"
    # If the app folder IS the default (an OO_DATA_DIR pointed there), there is nothing
    # to distinguish and reporting a "legacy" copy would be noise.
    return None if str(legacy) == str(hf_home()) else legacy


def launch_env(base: dict | None = None) -> dict:
    """The environment to spawn a backend with, pointing both stores at the app folder.

    Returns a full environment (a copy of ``base``, default ``os.environ``) rather than
    just the overlay, because that is what ``subprocess`` wants and building it here
    keeps the "which variables matter" knowledge in one place.

    An operator-set value is preserved: :func:`ollama_store` and :func:`hf_home`
    already resolve to it, so re-exporting it is a no-op rather than an override.

    The launcher's DEFAULT malloc-arena cap is left out (R114): it was ruled and measured for the
    app server, nothing says what it does to an inference engine's many allocating threads, and the
    diagnostics read only the server's. The launcher marks its own default with
    :data:`ARENA_DEFAULT_MARKER`, so that default is dropped here and an operator's own
    ``MALLOC_ARENA_MAX`` (unmarked) still reaches the engine like any other environment variable.
    The marker itself means nothing to a child and is never passed on. Every spawner of an engine
    or of a download (Ollama, the vLLM server, the weights and installs) builds its environment here;
    the Ollama install SCRIPT (``installer.run_installer``) is deliberately not one: a short shell, not
    an engine, which inherits the server's environment as it is, less the passphrase (:func:`child_env`,
    which every environment built here starts from: no child has a use for the passphrase).
    """
    env = child_env(base)
    if env.pop(ARENA_DEFAULT_MARKER, None) == "1":
        env.pop(_ARENA_VAR, None)
    try:
        o_store = ollama_store()
        h_home = hf_home()
        o_store.mkdir(parents=True, exist_ok=True)
        # ``hub/`` too, not just HF_HOME: it is huggingface_hub's own subdirectory and
        # it would create it on the first download -- but the app ADVERTISES that path
        # as where weights belong (the activation blocker prints it, and an operator
        # moving an existing cache needs it to exist). A folder the app names should be
        # a folder the app has made.
        # R786: the hub cache folder HF will actually use -- with HF_HUB_CACHE set, ``h_home / "hub"``
        # was a stray folder beside it.
        hf_hub_cache().mkdir(parents=True, exist_ok=True)
        env["OLLAMA_MODELS"] = str(o_store)
        if not (env.get("HF_HUB_CACHE") or "").strip():
            # R786: with HF_HUB_CACHE set, ``h_home`` is only its PARENT; exporting it as HF_HOME would
            # override the person's own HF_HOME and move HF's token and other files beside their cache.
            env["HF_HOME"] = str(h_home)
    except OSError as exc:  # noqa: BLE001 - an unwritable data dir must not block a start
        # Falling back to the backend's own default is strictly better than refusing to
        # start. It is logged rather than silent, because the operator's models will
        # then land somewhere they did not choose either.
        log_failure(_LOG, "could not prepare the app model store; using backend defaults", exc, level=logging.WARNING)
    return env


def _ref_key(ref: str) -> str:
    """A manifest ref reduced to the name Ollama itself shows: ``model:tag``.

    On disk a manifest is ``<host>/<namespace>/<model>/<tag>``; ``/api/tags`` answers
    ``mistral:7b``. Comparing the two needs one common form, and the last component is
    the only part both always carry. Two models with the same name in different
    namespaces therefore collide — which is safe HERE, because a collision makes both
    stores claim the model and the caller's answer falls through to "cannot tell"
    rather than to a confident wrong store.
    """
    return ref.rsplit("/", 1)[-1].strip().lower()


def _store_keys(store: Path) -> set[str]:
    try:
        from src.backup.ollama_models import list_models

        return {_ref_key(m.ref) for m in list_models(store)}
    except Exception:  # noqa: BLE001 - a probe must never break the report
        return set()


def serving_store(*, timeout: float = 2.0) -> dict:
    """Which store the RUNNING daemon is actually reading — measured, not inferred.

    WHY THIS IS NOT A PATH COMPARISON. Ownership cannot answer it: a daemon this app
    spawned in an earlier run is still alive after a restart and is correctly reported
    as not-ours, yet it reads the app folder. Nor can "which directory has models",
    now that both usually do. And getting it wrong in the optimistic direction is the
    expensive one — claiming the app folder is in use while the operator's pulls land
    in ``~/.ollama`` is precisely the split this whole module exists to expose.

    So it is decided by EVIDENCE: ask the daemon what it has, and see which store
    holds a model the other one does not. That is conclusive when the stores differ
    and honestly inconclusive when they do not — a daemon serving two identical stores
    is a distinction without a difference, and an empty daemon proves nothing at all.

    ``{"store": str | None, "certain": bool, "basis": str}``.
    """
    app = ollama_store()
    others = []
    try:
        from src.backup.ollama_models import candidate_stores

        others = [p for p in candidate_stores() if str(p) != str(app)]
    except Exception:  # noqa: BLE001
        others = []

    try:
        from src.llm.ollama import OllamaClient

        served = {_ref_key(n) for n in OllamaClient(timeout=timeout).list_installed()}
    except Exception as exc:  # noqa: BLE001 - a stopped daemon is a normal answer
        return {
            "store": None,
            "certain": False,
            "basis": f"no running daemon to ask ({type(exc).__name__})",
        }
    if not served:
        return {
            "store": None,
            "certain": False,
            "basis": "the running daemon has no models, so it cannot say which store it reads",
        }

    # Every store paired with its keys, the app's included, so "unique to this one" is
    # one expression rather than two. Doing it as app-vs-the-rest got the arithmetic
    # wrong the moment two NON-app stores shared a model: subtracting a store's own
    # keys from the union of the others also removed the copy that made it non-unique,
    # so a model present in both ~/.ollama and the service store read as unique to each.
    all_stores: list[tuple[Path, set[str]]] = [(app, _store_keys(app))]
    all_stores += [(p, _store_keys(p)) for p in others]

    matches: list[Path] = []
    for i, (p, keys) in enumerate(all_stores):
        elsewhere: set[str] = set()
        for j, (_, other) in enumerate(all_stores):
            if j != i:
                elsewhere |= other
        if served & (keys - elsewhere):
            matches.append(p)

    if len(matches) == 1:
        store = matches[0]
        return {
            "store": str(store),
            "certain": True,
            "basis": (
                "the running daemon lists a model that only this store holds, so this "
                "is the store it is reading"
            ),
        }
    if len(matches) > 1:
        return {
            "store": None,
            "certain": False,
            "basis": (
                "the running daemon lists models unique to more than one store, which "
                "no single store explains"
            ),
        }
    return {
        "store": None,
        "certain": False,
        "basis": (
            "the stores hold the same models, so what the daemon lists cannot "
            "distinguish them"
        ),
    }


def _store_size(store: Path) -> int | None:
    """Total bytes under ``store``, or None when it cannot be walked."""
    try:
        if not store.is_dir():
            return 0
        return sum(f.stat().st_size for f in store.rglob("*") if f.is_file())
    except (OSError, PermissionError):
        return None


def store_report() -> dict:
    """Where model weights live, configured AND actual.

    The two differ exactly when a backend process was started by something other than
    this app, which is the common case for a systemd-managed Ollama. Saying so is the
    whole point of this function: an operator whose models are still in ``~/.ollama``
    needs to know it is because the daemon is not ours, not because the setting failed.
    """
    from src.backup.ollama_models import default_store as ollama_detected

    configured_ollama = ollama_store()
    # R786: the hub cache folder itself, sized alone. ``hf_home()`` is the PARENT of HF_HUB_CACHE, which
    # with HF_HUB_CACHE=/home/u/my-models measured all of /home/u as "Hugging Face".
    configured_hf = hf_hub_cache()
    try:
        on_disk = ollama_detected()
    except Exception:  # noqa: BLE001 - detection must never break the report
        on_disk = configured_ollama

    # Measured first, inferred second. The path heuristic answers "which store holds
    # models", which stopped being the same question as "which store is being read"
    # the moment the app folder became a candidate: with both populated it names the
    # app folder whatever the running daemon is doing, and reporting that as the live
    # answer would turn a real split into a clean bill of health.
    serving = serving_store()
    detected = Path(serving["store"]) if serving.get("store") else on_disk
    same = str(detected) == str(configured_ollama)
    out: dict = {
        "root": str(app_models_root()),
        "ollama": {
            "configured": str(configured_ollama),
            "detected": str(detected),
            "in_app_folder": same,
            "bytes": _store_size(configured_ollama),
            # The size of the store ACTUALLY IN USE, which is a different number
            # whenever a foreign daemon owns it -- and the interesting one, because
            # the configured folder is then near-empty while the real store holds
            # every model. Reporting only the configured size next to a path label
            # reads as "you have no models" to an operator who has twenty GB of them.
            "detected_bytes": _store_size(configured_ollama) if same else _store_size(detected),
            "legacy_bytes": None if same else _store_size(detected),
            "operator_override": bool((os.getenv("OLLAMA_MODELS") or "").strip()),
            # HOW the answer above was reached, published rather than implied. An
            # operator deciding whether to migrate several GB deserves to know whether
            # the app measured which store is in use or merely found models in one.
            "serving": serving,
            "on_disk": str(on_disk),
            "basis": (
                "measured — " + serving["basis"]
                if serving.get("store")
                else "inferred from which store holds models (" + serving["basis"] + ")"
            ),
        },
        "huggingface": {
            "configured": str(configured_hf),
            "bytes": _store_size(configured_hf),
            "operator_override": bool(
                (os.getenv("HF_HOME") or "").strip() or (os.getenv("HF_HUB_CACHE") or "").strip()
            ),
        },
    }
    # The background service Ollama's own installer sets up: why the daemon is not ours, and how to end it (field report 2026-12-27).
    try:
        from src.llm.ollama_lifecycle import system_service

        out["ollama"]["service"] = system_service()
    except Exception:  # noqa: BLE001 - detection must never break the report
        out["ollama"]["service"] = None
    # Weights downloaded before the store moved into the app folder are still on the
    # disk, and until this was reported nothing said so -- the probe read one directory
    # and answered "not downloaded" about the other.
    legacy_hf = legacy_hf_home()
    legacy_hf_bytes = _store_size(legacy_hf) if legacy_hf else 0
    if legacy_hf and legacy_hf_bytes:
        out["huggingface"]["legacy"] = str(legacy_hf)
        out["huggingface"]["legacy_bytes"] = legacy_hf_bytes
        out["huggingface"]["note"] = (
            f"There are also model weights at {legacy_hf}, from before the store moved "
            f"into the app folder. They are still usable — move them into "
            f"{configured_hf} (that is where the server looks), or set HF_HOME "
            f"back to {legacy_hf} and let future downloads land there too. Nothing is "
            "moved or deleted for you."
        )
    # Every store that actually holds models, so a split is VISIBLE rather than
    # something the operator has to notice in a file manager (which is how the
    # 2026-08-11 report reached us). One list, one look.
    stores: list[dict] = []
    try:
        from src.backup.ollama_models import candidate_stores, named_models

        for p in candidate_stores():
            models = named_models(p)
            if not models:
                continue
            stores.append(
                {
                    "path": str(p),
                    "models": len(models),
                    "bytes": _store_size(p),
                    "is_app_folder": str(p) == str(configured_ollama),
                }
            )
    except Exception:  # noqa: BLE001 - an inventory must never break the report
        stores = []
    out["ollama"]["stores"] = stores

    if len(stores) > 1:
        where = ", ".join(f"{s['path']} ({s['models']})" for s in stores)
        out["ollama"]["split_note"] = (
            f"Models are in more than one place: {where}. Copying them into the app "
            "folder puts every model where a daemon this app starts will find it; the "
            "copy leaves the originals untouched and removing them stays your own "
            "separate step."
        )
    if not same:
        # The EVIDENCE clause differs with how the answer was reached; the ADVICE does
        # not, and must not go quiet just because the measurement was inconclusive.
        # Splitting the whole note by certainty left the commonest case of all — a
        # foreign daemon and a store with no manifests we can read — saying nothing at
        # all, which is the one outcome an operator cannot act on.
        if serving.get("certain"):
            evidence = (
                f"Models are being read from {detected}, not the app folder — measured, "
                "not assumed: the running daemon lists a model only that store holds."
            )
        else:
            evidence = (
                f"Models were found at {detected} rather than in the app folder, and "
                "which store the daemon is reading could not be measured "
                f"({serving['basis']})."
            )
        out["ollama"]["note"] = evidence + (
            " That happens when the Ollama daemon was started by something other than "
            "this app (systemd, launchd, or a terminal) — its environment is its own, so "
            "the app's setting cannot reach it. Migrate the store, or stop that daemon "
            "and let the app start one."
        )
    return out


def prepare_ollama_pull() -> dict:
    """Make a pull land in the app folder — as far as that is ours to decide — and say
    where it will actually land when it is not.

    A pull is an HTTP call to whichever daemon answers the loopback port, and the store
    it writes into is that daemon's, decided by ITS environment when it started. So the
    only lever the app has is which daemon is serving, and there is exactly one case
    where it holds that lever: when none is running yet. Then it starts its own, which
    :func:`launch_env` points at the app folder, and every subsequent pull lands there.

    When a daemon someone else started is already serving, the app has no lever at all —
    ``ollama_lifecycle.stop`` refuses foreign daemons on purpose, and restarting the
    operator's service to change a download directory would be well outside what a model
    download is allowed to do. What it CAN do is stop the split being silent: this
    returns the store the pull will really use, so the caller records a destination
    rather than leaving the operator to find two folders later.

    Never raises, and never blocks a pull: every failure degrades to "we could not
    arrange it, here is what we know", because a model the operator asked for should
    download even when we cannot place it where we would prefer.
    """
    app = ollama_store()
    out: dict = {"app_store": str(app), "dest": None, "arranged": False}
    try:
        from src.llm import ollama_lifecycle as ol

        if not ol.is_running():
            if os.getenv("OO_LLM_AUTOSTART", "1").strip().lower() in ("0", "false", "no"):
                out["reason"] = (
                    "no Ollama daemon is running and automatic starts are off "
                    "(OO_LLM_AUTOSTART=0), so the pull will use whatever daemon you start"
                )
                return out
            started = ol.start()
            if started.get("ready"):
                # Ours, launched with OLLAMA_MODELS pointed at the app folder.
                out.update({"dest": str(app), "arranged": True, "started_daemon": True})
                return out
            out["reason"] = (
                "started an Ollama daemon for this pull, but it was not answering yet: "
                + str(started.get("note") or started.get("reason") or "no reason given")
            )
            return out
        if ol.owns_daemon():
            out.update({"dest": str(app), "arranged": True, "started_daemon": False})
            return out
    except Exception as exc:  # noqa: BLE001 - arranging is best-effort, pulling is not
        out["reason"] = f"could not arrange the store for this pull ({record_text(exc, typed=True)})"
        return out

    # A daemon we did not start is serving. Measure where it reads rather than assuming
    # the worst: one this app started in an EARLIER run is reported as not-ours (the
    # handle does not survive a restart) and is nonetheless pointed at the app folder.
    serving = serving_store()
    if serving.get("store"):
        out["dest"] = serving["store"]
        out["arranged"] = serving["store"] == str(app)
        if not out["arranged"]:
            out["reason"] = (
                f"the running Ollama daemon reads {serving['store']}, so this download "
                "lands there and not in the app folder. It was started outside this app "
                "(systemd, launchd, or a terminal), and its environment is its own. Stop "
                "it and let the app start one to keep every model in the app folder."
            )
        return out
    out["reason"] = (
        "an Ollama daemon this app did not start is serving, and which store it reads "
        f"could not be measured ({serving['basis']}), so where this download lands is "
        "not known here"
    )
    return out


class _Tally:
    """The sha256 of the bytes a copy wrote, and how many there were (what the placed file is read again against)."""

    def __init__(self) -> None:
        self._h = hashlib.sha256()
        self.size = 0

    def update(self, chunk: bytes) -> None:
        self._h.update(chunk)
        self.size += len(chunk)

    def hexdigest(self) -> str:
        return self._h.hexdigest()


def _original_digest(path: Path) -> _Tally:
    """Read an original in full: its sha256 and size."""
    tally = _Tally()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            tally.update(chunk)
    return tally


#: Why a move stopped or refused (the ``why`` of its result): fixed words, never a sentence and never shown as one.
MOVE_REFUSED_WHY: tuple[str, ...] = (
    "same-file",  # the two stores, their blobs or manifests folders, or one file, are the SAME on both sides: not a copy
    "not-verified",  # a file placed or already there does not read back as its original's bytes
    "manifest-differs",  # the destination has its own, different manifest under that name: never overwritten
    "changed-before-removal",  # a copy or its original was gone or was not the file that was read, before a removal
    "no-temp-name",  # no free temporary name beside the file
    "manifest-unread",  # the source holds a manifest the listing did not return: what it names is not known, no removal
    "nested",  # one store lies inside the other's blobs or manifests folder
    "blob-not-copied",  # a file a manifest lists is not a plain file at the source, or has no blob name: no removal
    "same-file-unknown",  # whether the two stores are one place could not be tested (no file can be made in the source)
    "not-removed",  # the system refused to remove an original that was to be removed
    "content-differs-before-removal",  # row 1004 (R1009): a copy's bytes no longer match its original's, read again just before removal
    "copy-not-held",  # row 1016 (R1060), Windows: a copy could not be held shut to writing and deleting before its check
)

#: Row 1004 (R1009). On Windows ``st_ctime`` is the creation time, so a placed copy rewritten in place and dated back keeps every
#: value :func:`_still_the_copy` compares. There, immediately before the first removal, every copy and its original are read again
#: in full and their bytes compared; any difference, unreadable file or error keeps ALL originals. (Python 3.12 deprecated
#: st_ctime as the creation time on Windows; when it becomes the change time there, this gate can be revisited.)
_CONTENT_CHECK_BEFORE_REMOVAL = os.name == "nt"

#: R1011 (b). On Linux the check runs too unless EVERY file the removal relies on sits on a filesystem known to keep a real change
#: time that a program cannot set back. A FAT or exFAT drive has none; an NTFS drive used through ntfs-3g or ntfs3, a network share
#: (SMB, NFS: the change time is the server's, through the client's cache) or a FUSE mount reports what its driver makes of it:
#: there the extra full read is paid. Overlay is not trusted: its change time is its upper layer's, which may be any of these. A
#: filesystem this list does not name, or whose type cannot be read, runs the check (fail safe). On macOS it always runs:
#: setattrlist(2) lists the change time among the settable attributes, and whether APFS and HFS+ honour that is not known here.
_KEEPS_CHANGE_TIME_LINUX = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "tmpfs", "f2fs", "bcachefs"})
#: Filesystems whose files report a device number of their own per subvolume, one that no mountinfo line carries: only there is
#: the mount the path lies under trusted when no line has the file's device (anywhere else that miss means the path leads into
#: another mount namespace, or into an overlay's lower layer, and the answer would be another filesystem's).
_PER_SUBVOLUME_DEVICE = frozenset({"btrfs", "bcachefs"})


def _unescape_mount_field(field: str) -> str:
    """A path field of /proc/self/mountinfo, its octal escapes (``\\040`` for a space) turned back into characters."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mount_type(lines: list[str], want: str, real: str) -> str | None:
    """From mountinfo ``lines``: the type of the last mount with device numbers ``want``; else, only when it is a filesystem with
    a device per subvolume, the type of the longest mount point ``real`` lies under (the last one mounted over that point).
    None otherwise."""
    by_dev: list[str] = []
    best: tuple[int, str] | None = None
    for line in lines:
        head, sep, tail = line.partition(" - ")
        fields, after = head.split(), tail.split()
        if not sep or len(fields) < 5 or not after:
            continue
        kind, mount = after[0], _unescape_mount_field(fields[4])
        if fields[2] == want:
            by_dev.append(kind)
        under = real == mount or real.startswith(mount.rstrip("/") + "/")
        if under and (best is None or len(mount) >= best[0]):
            best = (len(mount), kind)
    if by_dev:
        return by_dev[-1]
    return best[1] if best and best[1] in _PER_SUBVOLUME_DEVICE else None


def _keeps_change_time(path: Path, known: dict[int, bool]) -> bool:
    """Whether ``path`` (followed through links) is, on Linux, on a filesystem known to keep a real change time. The device and
    the path the type is looked up by come from one resolution, and the device is looked at again after the lookup: a link
    changed in between is not trusted. Remembered per device in ``known``. False for anything not known, for a file that cannot
    be looked at, and on every other system."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        real = os.path.realpath(path)
        dev = os.stat(real).st_dev
        if dev not in known:
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:  # as realpath decodes
                kind = _mount_type(f.read().splitlines(), f"{os.major(dev)}:{os.minor(dev)}", real)
            known[dev] = kind is not None and kind in _KEEPS_CHANGE_TIME_LINUX
        return known[dev] and os.stat(path).st_dev == dev
    except OSError:
        return False


def _content_check_needed(files: list[Path]) -> bool:
    """R1009 + R1011 (b): run the content check before removal on Windows and macOS, and on Linux unless every file it would
    compare (each original, followed through links, and each copy) is on a filesystem known to keep a real change time."""
    if _CONTENT_CHECK_BEFORE_REMOVAL:
        return True
    known: dict[int, bool] = {}
    return not all(_keeps_change_time(f, known) for f in files)


def _digest_of_the_seen_file(path: Path, seen: _Seen, *, through_links: bool) -> _Tally | None:
    """The bytes of ``path`` read now through one handle, and only when it is the file that was read and matched: the name,
    looked at once the handle is open and with the same call that made ``seen`` (device, inode, size, modification time),
    and the open file's own size and modification time. A name swapped for another file is not read as the one the removal
    will trust. Each value is compared with one taken the same way (on Windows the name and handle calls can fill the file
    id differently). None when it is not."""
    tally = _Tally()
    with open(path, "rb") as f:
        st = os.fstat(f.fileno())
        named = os.stat(path) if through_links else os.lstat(path)
        if (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns) != seen[:4] or (st.st_size, st.st_mtime_ns) != seen[2:4]:
            return None
        while chunk := f.read(1 << 20):
            tally.update(chunk)
    return tally


def _contents_match(original: Path, placed: Path, seen: _Seen, was: _Seen) -> bool:
    """Whether ``placed`` holds exactly ``original``'s bytes, both read now from the names the removal uses, each through
    a handle that is the file confirmed earlier (never from a stored digest). A read that fails, for any reason, is a
    mismatch. Says nothing to the log: no digest, no path."""
    try:
        copy = _digest_of_the_seen_file(placed, seen, through_links=False)
        orig = _digest_of_the_seen_file(original, was, through_links=True)
        return copy is not None and orig is not None and copy.size == orig.size and copy.hexdigest() == orig.hexdigest()
    except Exception:  # noqa: BLE001 - R1009: a failed comparison counts as a mismatch
        return False

#: Row 1016 (R1060). On Windows each copy the removal relies on is held open, from just before its content check until the
#: removal loop ends, through a handle that lets others only read it (no FILE_SHARE_WRITE, no FILE_SHARE_DELETE): in that time no
#: other program opening it through Windows on this computer's own drive or an SMB share can write to it, rename it, replace it
#: or delete it, so the bytes compared are the bytes kept. Not covered: a kernel driver that skips the share check, and programs
#: on the file server itself (a Samba or NFS server, WSL's own disk through \\wsl$), which do not see this computer's share
#: modes. Other computers reaching the same folder over NFS are not covered either. A copy held where the file system does not
#: enforce the share mode (some user-mode or shared-folder drivers) is caught by a probe right after the hold (``_honoured``) and
#: not counted as held. A copy that cannot be held so (another program has it open for changing or deleting, the open fails, a path too long
#: for the plain Windows call) keeps every original: fail safe. POSIX systems have no such share mode; there the look by change
#: time (and R1011 (b)'s content check) stands. Holding implies the content check (both on Windows; see the call).
_HOLD_COPIES = os.name == "nt"
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001  # and nothing else: no FILE_SHARE_WRITE (0x2), no FILE_SHARE_DELETE (0x4)
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000  # a link is opened as itself, as lstat looks at it; a placed copy is never one
#: The probe after the hold (security read S2 of #2744, R1060 "a filesystem that does not honour it"): an open for writing and
#: another for deleting, each sharing everything, must then both be refused with a sharing violation. A file system that ignores share modes (some
#: user-mode or guest shared-folder drivers) lets it through, and the copy is not counted as held. A copy the probe is refused for
#: another reason (an access check) is not shown held either: fail safe, every original kept.
_FILE_WRITE_DATA = 0x00000002
_DELETE = 0x00010000
_FILE_SHARE_ALL = 0x00000007
_ERROR_SHARING_VIOLATION = 32


class _HeldCopies:
    """The copies held shut to writing and deleting (Windows), closed together by :meth:`close` (always, in a ``finally``)."""

    def __init__(self) -> None:
        self._handles: list[int] = []
        self._k: Any = None

    def _kernel32(self) -> Any:
        if self._k is None:
            import ctypes
            from ctypes import wintypes

            c: Any = ctypes  # WinDLL exists on Windows only
            k = c.WinDLL("kernel32", use_last_error=True)
            k.CreateFileW.restype = wintypes.HANDLE
            k.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                wintypes.HANDLE,
            ]
            k.CloseHandle.restype = wintypes.BOOL
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            self._k = k
        return self._k

    def hold(self, placed: Path, seen: _Seen) -> bool:
        """Open ``placed`` so that others may only read it, and keep it open. True only when it is held AND its name, looked
        at once the handle is open, is still the file that was read and matched (device, inode, size, modification time):
        from then on that name can be neither replaced nor removed, so the held file is the named one. False, with nothing
        held for it, otherwise (any error included)."""
        try:
            import ctypes

            k = self._kernel32()
            invalid = ctypes.c_void_p(-1).value
            handle = k.CreateFileW(
                str(placed), _GENERIC_READ, _FILE_SHARE_READ, None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None
            )
            if handle in (None, 0, invalid):
                return False  # in use for writing or deleting by another program, or refused: not held
            self._handles.append(int(handle))
            named = os.lstat(placed)
            if (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns) == seen[:4] and self._honoured(placed):
                return True
            self._handles.pop()  # not the file that was read: let go of it at once
            k.CloseHandle(handle)
            return False
        except Exception:  # noqa: BLE001 - R1060: a copy that is not shown held is not held
            return False

    def _honoured(self, placed: Path) -> bool:
        """Whether the file system enforces the hold just taken: two more opens of ``placed``, sharing everything, one asking
        to write and one asking to delete, must each fail with a sharing violation (asked apart, so a driver that enforces one
        of the two and not the other is caught). Any other answer (it opens, or fails for another reason, such as a read-only
        copy answering "access denied") is not shown enforced: False, and the caller lets go of the hold, which keeps every
        original. A probe's own handle, if one is made, is closed at once and was never written through."""
        import ctypes

        k = self._kernel32()
        invalid = ctypes.c_void_p(-1).value
        for access in (_FILE_WRITE_DATA, _DELETE):
            probe = k.CreateFileW(str(placed), access, _FILE_SHARE_ALL, None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, None)
            if probe not in (None, 0, invalid):
                k.CloseHandle(probe)
                return False
            if ctypes.get_last_error() != _ERROR_SHARING_VIOLATION:  # type: ignore[attr-defined]
                return False
        return True

    def close(self) -> None:
        """Close every handle this holds (once each); errors are passed over, a close cannot change what was removed."""
        handles, self._handles = self._handles, []
        for h in handles:
            with contextlib.suppress(Exception):
                self._kernel32().CloseHandle(h)


#: What identifies the file that was read and matched: device, inode, size, modification time and change time (ns).
#: The change time cannot be set back by a program, so a file rewritten or swapped and then dated back still differs
#: (on POSIX; on Windows this field is the creation time).
_Seen = tuple[int, int, int, int, int]
#: A confirmed pair: what the copy was, and what its original was, when they were read and matched.
_Pair = tuple[_Seen, _Seen]


def _seen(path: Path, *, through_links: bool = False) -> _Seen:
    """The file at ``path`` itself (a link is not followed), or, for an original (``through_links``), the file its
    name leads to: the one whose bytes were read."""
    st = os.stat(path) if through_links else os.lstat(path)
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _one_file(a: Path, b: Path) -> bool:
    """Whether the two names reach ONE file (links followed: device and inode). Such a pair is not an original and
    its copy, whatever the bytes say, and removing one name can remove the only copy."""
    sa, sb = os.stat(a), os.stat(b)
    if not sa.st_ino and not sb.st_ino:
        return False  # no inode numbers here: nothing is concluded from them (the folders were tested by _second_view)
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _same_place(a: Path, b: Path) -> bool:
    """Whether two folder names are one folder: the same path once links are resolved, or the same folder to the
    system (a bind mount, an alias). A name that does not exist yet is compared by its resolved path. Where the system
    gives both the inode number 0, device and inode say nothing: only the resolved paths are compared here, and
    :func:`_second_view` tests the folders themselves."""
    try:
        sa, sb = os.stat(a), os.stat(b)
        if (sa.st_ino or sb.st_ino) and (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino):
            return True
    except OSError:
        pass
    try:
        return a.resolve() == b.resolve()
    except (OSError, RuntimeError):
        return False


def _inside(inner: Path, outer: Path) -> bool:
    """Whether ``inner`` is ``outer`` or lies below it, links resolved."""
    try:
        a, b = inner.resolve(), outer.resolve()
    except (OSError, RuntimeError):
        return False
    return a == b or b in a.parents


#: The one name form of the file :func:`_seen_from` makes: what a kill between its making and its removal leaves.
_CANARY_NAME = re.compile(r"oo-move-check\.[0-9a-f]{8}\.oopart")
#: A blob named by the sha256 of its bytes, as Ollama names them.
_SHA256_NAME = re.compile(r"sha256-([0-9a-fA-F]{64})")


def _own_test_file(path: str) -> bool:
    """Whether ``path`` is a leftover of :func:`_seen_from`: exactly its name form, a plain file (no link), and empty.
    Empty matters: the test file is never written to, and a manifest is never empty, so a model whose tag happens to
    have this name form is not passed over (it counts as a manifest the listing did not return)."""
    try:
        if _CANARY_NAME.fullmatch(os.path.basename(path)) is None:
            return False
        st = os.lstat(path)
        return stat.S_ISREG(st.st_mode) and st.st_size == 0
    except OSError:
        return False


def _linked_folder_under(root: Path) -> bool:
    """Whether any folder below ``root`` (not ``root`` itself) is a link or a junction: part of that tree is then
    another place, which may be the other store."""
    junction = getattr(os.path, "isjunction", None)
    for folder, dirs, _files in os.walk(root):
        for d in dirs:
            p = os.path.join(folder, d)
            if os.path.islink(p) or (junction is not None and junction(p)):
                return True
    return False


def _listing_state(src: Path, models: list) -> dict:
    """What a listing of the source says, to compare two of them: per manifest, the file it is (device, inode, size,
    times; None when it cannot be looked at), the blob names it lists, and how many entries gave none."""
    state: dict = {}
    for m in models:
        try:
            seen: _Seen | None = _seen(src / m.path_rel, through_links=True)
        except OSError:
            seen = None
        state[m.path_rel] = (seen, tuple(m.blobs), m.unmapped)
    return state


def _named_by_its_bytes(placed: Path) -> bool:
    """Whether ``placed`` is a plain file (no link) named ``sha256-<hex>`` whose bytes, read in full, have that
    sha256. Used ONLY for a destination blob whose original is no longer at the source: there is nothing else to
    read it against. Any other name form, a file that cannot be read, other bytes: no."""
    fit = _SHA256_NAME.fullmatch(placed.name)
    if fit is None:
        return False
    try:
        if not stat.S_ISREG(os.lstat(placed).st_mode):
            return False
        return _original_digest(placed).hexdigest() == fit.group(1).lower()
    except OSError:
        return False


def _seen_from(fb: Any, made_in: Path, looked_in: Path) -> bool | None:
    """Make one new, empty, uniquely named file in ``made_in`` and say whether that name shows in ``looked_in``: True
    means the two folders are one place. None when the file could not be made. The file has the app's own temporary
    name form (``oo-move-check.<8 hex>.oopart``), is created only where nothing has that name, and is removed again
    here: the only file this check ever removes is the one it made."""
    canary = fb._temp_for(made_in / "oo-move-check")
    try:
        fd = os.open(canary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    except OSError:
        return None
    try:
        os.close(fd)
        return bool(os.path.lexists(looked_in / canary.name))
    finally:
        with contextlib.suppress(OSError):  # one that stays is a leftover temporary file under a name the rules know
            os.unlink(canary)


def _second_view(fb: Any, src_dir: Path, dst_dir: Path) -> str:
    """Whether ``dst_dir`` is ``src_dir`` seen a second time (another mount of it, a share, a layered folder: the
    device numbers differ there, so device and inode do not tell). ``"same-file"``: a file made in one shows in the
    other. ``"same-file-unknown"``: no file could be made in the source, so it could not be tested. ``""``: two places.
    A source folder that is not there has nothing to remove and is two places. A file that cannot be made in the
    destination raises, as a copy into it would."""
    if not src_dir.is_dir():
        return ""
    there = _seen_from(fb, dst_dir, src_dir)
    if there is None:
        raise OSError(errno.EACCES, "no file can be made in the destination folder")
    if there:
        return "same-file"
    back = _seen_from(fb, src_dir, dst_dir)
    if back is None:
        return "same-file-unknown"
    return "same-file" if back else ""


def _manifests_not_listed(src: Path, models: list) -> int:
    """How many entries under the source's manifests folders the listing did NOT return as a model: a manifest that
    could not be read or parsed, a link to a folder, a pipe, a temporary file, a folder that could not be listed. What
    such a manifest names is not known, so a blob it shares with a listed model must not be removed. A FILE whose name
    starts with a dot or ends with ``~`` is passed over: no model tag has such a name (a file manager's or an editor's
    own file). A folder with such a name is walked and counted like any other. A plain file with exactly the name
    form of this module's own test file (:data:`_CANARY_NAME`; a kill leaves one) is passed over too, and never
    removed."""
    listed = {os.path.normpath(src / m.path_rel) for m in models}
    unlistable: list[OSError] = []
    count = 0
    for tree in _trees_of(src):
        for folder, dirs, files in os.walk(src / tree, onerror=unlistable.append):
            count += sum(1 for d in dirs if os.path.islink(os.path.join(folder, d)))
            count += sum(
                1
                for f in files
                if os.path.normpath(os.path.join(folder, f)) not in listed
                and not (f.startswith(".") or f.endswith("~") or _own_test_file(os.path.join(folder, f)))
            )
    return count + len(unlistable)


def _trees_of(store: Path) -> list[str]:
    """The manifests folders the store has, a link included (what it leads to is tested apart)."""
    return [tree for tree in _TREES if os.path.lexists(store / tree)]


def _another_of_that_name(entry: Any, names: dict[tuple[str, ...], set[str]], ours: dict[str, str], theirs: dict[str, str]) -> bool:
    """Whether the destination already named ``entry``'s model in another place (``names``, listed before the first copy: its
    other manifests folder, Ollama's other public host, the same name in other letters' case) by a manifest that this store
    does not hold there, by one that cannot be read, or perhaps in a folder that cannot be: placed beside it, one of the two
    would hide the other from Ollama.
    ``ours`` and ``theirs``: the manifest digests by place.

    A copy that is already at its own place changes nothing there, so that a move that stopped part-way goes on. LIMIT: when
    another entry at the destination hid that copy before this move, it still does (nothing is lost: both stay)."""
    from src.backup.ollama_models import other_places

    if theirs.get(entry.path_rel) == entry.digest:
        return False
    return any(theirs.get(p) not in (entry.digest, ours.get(p, entry.digest)) for p in other_places(names, entry.path_rel))


def _already_there(fb: Any, original: Path, placed: Path) -> tuple[_Pair | None, str]:
    """A file already at the destination name, read in full on both sides. ``((the copy, the original) as seen, "")``
    when it holds the original's bytes and is another file than the original, and neither changed while it was read;
    ``(None, why)`` otherwise. Nothing is written or removed."""
    try:
        if _one_file(original, placed):
            return None, "same-file"
        before = _seen(placed)
        was = _seen(original, through_links=True)
        want = _original_digest(original)
        status, _why = fb._read_back(placed, want.hexdigest(), want.size)
        if status == "verified" and _seen(placed) == before and _seen(original, through_links=True) == was:
            return (before, was), ""
    except OSError:
        pass
    return None, "not-verified"


def _copy_verified(fb: Any, original: Path, placed: Path) -> tuple[str, _Pair | None, int]:
    """Copy ``original`` to ``placed`` the way a restore copies (rows 735, 740a): through its own
    ``<name>.<8 hex>.oopart`` written with the time of the copy, placed only where nothing is at the live name, then
    read again from that name. ``("copied", (the copy, the original) as seen, bytes)``; ``("present", None, 0)`` when the name was taken (nothing
    overwritten); ``("not-verified" | "same-file", None, 0)`` when the placed file is not the bytes written. A failure
    of the copy itself is raised as the copy raised it."""
    was = os.stat(original)
    was_seen = _seen(original, through_links=True)
    tally = _Tally()
    try:
        fb._atomic_copy(original, placed, digest=cast(Any, tally), no_replace=True)
    except fb.AlreadyPresent:
        return "present", None, 0
    try:
        before = _seen(placed)
        status, _why = fb._read_back(placed, tally.hexdigest(), tally.size)
        if status != "verified" or _seen(placed) != before:
            return "not-verified", None, 0
        if _one_file(original, placed):
            return "same-file", None, 0
        if _seen(original, through_links=True) != was_seen:
            return "not-verified", None, 0  # the original changed while it was read: what was copied is not it
    except OSError:
        return "not-verified", None, 0
    _stamp_like_original(placed, was)
    try:
        after = _seen(placed)  # read AFTER the times were put on it: this is what the last look compares
    except OSError:
        return "not-verified", None, 0
    if after[:3] != before[:3]:
        return "not-verified", None, 0
    return "copied", (after, was_seen), tally.size


def _still_the_copy(original: Path, placed: Path, seen: _Seen, was: _Seen) -> bool:
    """Before an original is removed: its copy is still the file that was read and matched (same device, inode, size
    and times), the original is still the file that was read (the same five values), and the two are not one file."""
    try:
        return (
            _seen(placed) == seen
            and _seen(original, through_links=True) == was
            and not _one_file(original, placed)
        )
    except OSError:
        return False


def _stamp_like_original(dst: Path, original: os.stat_result) -> None:
    """Give the placed blob its original's permission bits and times (what ``copy2`` gave it), on the FINAL file only
    (row 740a): the temporary file is written with the time of the copy, so the rules that judge a leftover by its age
    never see a running copy as old. The file is reached without following a link, and it is left as written when it
    still has a second name (a temporary name the placement could not remove would be dated back with it)."""
    from src.backup.regular_file import open_regular_fd

    times = (original.st_atime_ns, original.st_mtime_ns)
    mode = stat.S_IMODE(original.st_mode)
    by_handle = os.utime in os.supports_fd and hasattr(os, "fchmod")
    fd = open_regular_fd(dst)
    try:
        if os.fstat(fd).st_nlink != 1:
            return
        if by_handle:
            os.fchmod(fd, mode)
            os.utime(fd, ns=times)
    finally:
        os.close(fd)
    if not by_handle:  # no handle form here (Windows): by name, after the look above
        os.chmod(dst, mode)
        os.utime(dst, ns=times)


def migrate_ollama_store(
    source: Path | None = None,
    dest: Path | None = None,
    *,
    delete_source: bool = False,
) -> dict:
    """Copy an existing Ollama store into the app folder.

    NOTHING AT THE DESTINATION IS EVER OVERWRITTEN. A blob whose name is taken is
    skipped; a manifest whose name is taken is compared: the same bytes is "already
    there", other bytes means the two stores disagree about that model, which is then
    not copied (``why`` ``manifest-differs``, ``ok`` false) and nothing is removed.

    EVERY FILE IS COPIED THE WAY A RESTORE COPIES (rows 735, 740a): through its own
    temporary file ``<name>.<8 hex>.oopart`` (``folder_backup._atomic_copy``), placed
    only where nothing is at the live name, and counted as copied only after it is
    read again from that name and matches the bytes written (``_read_back``). The
    original's times and permission bits are put on the final file after that, never
    on the temporary file. A file that does not read back the same stops the run
    (``not_verified``, ``ok`` false); the placed file is left where it is.

    THE SAME FILE ON BOTH SIDES IS NOT A COPY. Two stores, blobs folders or manifests
    folders that are one folder (a link, a mount, a second name) are refused before
    anything is copied, and a single file reached under both names is never counted
    as verified: removing "the original" there would remove the only copy. Device and
    inode do not show a second view of one folder through another file system, so
    before any copy a new, empty, uniquely named file is made in each destination
    folder and must not show in the source folder, and the reverse (``_second_view``;
    the file is removed again). Showing either way: refused, ``same-file``. No file
    can be made in the source: copying goes on, nothing is removed
    (``same-file-unknown``). The same test is made in every folder that holds a
    manifest, and a folder below either manifests folder that is a link is refused.

    ``delete_source`` removes ONLY originals whose copy this call read again and found
    identical -- copied now, or already there and then read in full on both sides
    before anything is removed -- and only after the whole copy succeeded with no
    refusal. No removal at all when the source holds a manifest the listing did not
    return (unreadable, not parsed, not a plain file: ``manifest-unread``), because the
    blobs it names are not known; nor when a file some manifest lists is not a plain
    file of its own at the source (a link, another name form, nothing) or a listed
    entry gives no blob name (``blob-not-copied``): that model is not whole at the
    destination, and its manifest must stay where its files are. An original that is
    a link is never removed, a ``manifests-v2`` entry apart (below). A listed file with nothing at its source name counts only
    when the destination file under that name is the bytes its ``sha256-<hex>`` name
    says. The source is listed again just before the first removal: any difference
    from the first listing, and nothing is removed. Every copy AND its original are looked at again, all
    of them before the first removal and each once more just before its own: gone, or
    no longer the file that was read, and the removal stops there. A model's blobs go first and
    its manifest last, and only once none of its blobs is left, so a stop part-way
    never leaves an original blob that no manifest lists (a blob two models share goes
    with the first of them). A ``manifests-v2`` entry is a link to its manifest among the blobs: it is copied
    as a plain file, and that blob (like the manifests that a list of them names) goes after every entry that leads
    to it, so a stop between the two leaves a small blob behind, never a model's files. An original the system refuses to remove stays, is not
    counted, and the run is not ok (``not-removed``). A partial copy leaves the source completely intact; that
    is deliberate, because "move" on a multi-GB store interrupted halfway is how an
    operator loses both copies.

    Never raises for an ordinary problem: an unreadable source (the protected
    systemd store) comes back as a refusal with a reason.
    """
    from src.backup.ollama_models import list_models, places_by_name, unknown_indexes

    dst = Path(dest) if dest else ollama_store()

    if source is None:
        # EVERY other store that holds models, not ``default_store()``.
        #
        # It used to be ``default_store()``, and promoting the app folder to the front
        # of the candidate list turned that into a silent no-op in the one case this
        # button exists for: with models in both places the heuristic now names the app
        # folder, so source == dest and the answer became "nothing to do" while the
        # operator's other folder sat there untouched. Consolidating means reading every
        # store that is not the destination, which is also what the ask asked for —
        # "I'd prefer if all models were in the same place".
        from src.backup.ollama_models import candidate_stores

        sources = [p for p in candidate_stores() if str(p) != str(dst) and list_models(p)]
        if not sources:
            return {
                "source": None,
                "dest": str(dst),
                "copied": 0,
                "skipped": 0,
                "bytes": 0,
                "removed": 0,
                "ok": True,
                "reason": "every model is already in the app folder — nothing to copy",
            }
        merged: dict = {
            "dest": str(dst),
            "copied": 0,
            "skipped": 0,
            "bytes": 0,
            "removed": 0,
            "not_verified": 0,
            "ok": True,
            "sources": [],
            "models": [],
        }
        for s in sources:
            one = migrate_ollama_store(s, dst, delete_source=delete_source)
            merged["sources"].append({"source": str(s), **one})
            for k in ("copied", "skipped", "bytes", "removed", "not_verified"):
                merged[k] += one.get(k, 0)
            merged["models"].extend(one.get("models") or [])
            if one.get("why") and "why" not in merged:
                merged["why"] = one["why"]  # the first refusal word, by store order (never a sentence)
            if not one.get("ok"):
                # One unreadable store (the protected service dir) must not discard the
                # copies that DID succeed, nor be reported as a clean run.
                merged["ok"] = False
        merged["source"] = ", ".join(str(s) for s in sources)
        return merged

    src = Path(source)

    out: dict = {
        "source": str(src),
        "dest": str(dst),
        "copied": 0,
        "skipped": 0,
        "bytes": 0,
        "removed": 0,
        "not_verified": 0,
        "ok": False,
    }
    if str(src) == str(dst) or _same_place(src, dst):
        out["reason"] = "the source and the destination are the same folder — nothing to do"
        out["ok"] = True
        return out
    if not src.is_dir():
        out["reason"] = f"no model store at {src}"
        return out

    models = list_models(src)
    if not models:
        out["reason"] = (
            f"no readable models at {src}. A service-owned store (root/ollama-user) is "
            "readable only with its own permissions — this app never elevates."
        )
        return out
    worked_from = _listing_state(src, models)  # compared with a second listing just before the first removal

    trees = _trees_of(src)
    if any(_same_place(src / sub, dst / sub) for sub in (_BLOBS, *trees)):
        out["why"] = "same-file"  # one folder under two names: every "copy" would be its own original
        return out
    if any(_inside(dst, src / sub) or _inside(src, dst / sub) for sub in (_BLOBS, *_TREES)):
        out["why"] = "nested"  # one store inside the other's own folders: its files would be listed or walked as the other's
        return out

    from src.backup import folder_backup as fb

    #: original -> (its copy, what the copy was, what the original was, when they were read and matched): the ONLY
    #: originals that may be removed
    confirmed: dict[Path, tuple[Path, _Seen, _Seen]] = {}
    present: dict[Path, Path] = {}  # blob originals whose destination name was already taken: {original: destination}
    plan: list[tuple[Path, list[Path]]] = []  # per model copied: its manifest original, then its blob originals
    #: The blobs that are manifests, with the entries that lead to them (a ``manifests-v2`` entry's own, or one a list of
    #: manifests names): an entry cannot be read without them, so these go last of all, each once no entry leads to it.
    own_blobs: dict[Path, list[Path]] = {}
    manifest_blobs = {b for m in models for b in (m.manifest_blob, *m.children) if b}
    differs = ""  # why a model was left out (its manifest name is taken by other bytes, or by the original itself)
    #: A file some manifest lists that is not a plain file of its own at the source (a link, a missing file, another
    #: name form), or a listed entry with no blob name: that model is not whole at the destination. No removal.
    not_copied = 0
    unknown = False  # the two-places test could not be made: no removal
    #: destination blobs whose original is no longer at the source: each is read against its own name before a removal
    absent: dict[Path, None] = {}
    try:
        (dst / _BLOBS).mkdir(parents=True, exist_ok=True)
        for tree in trees:
            (dst / tree).mkdir(parents=True, exist_ok=True)
        # Before any copy, and before any file "already there" is believed: are the two stores one place under two
        # views? A file made on one side must not show on the other, both ways, in both folders.
        for sub in (_BLOBS, *trees):
            view = _second_view(fb, src / sub, dst / sub)
            if view == "same-file":
                out["why"] = view
                return out
            unknown = unknown or bool(view)
        # A folder below a manifests folder that is a link is another place, perhaps the other store: refused.
        if any(_linked_folder_under(store / tree) for store in (src, dst) for tree in _TREES):
            out["why"] = "same-file"
            return out
        # The same test in every folder that holds a manifest (a second view may cover a subfolder only), all of
        # them before the first copy.
        tested: set[Path] = {src / tree for tree in trees}
        for entry in models:
            folder = (src / entry.path_rel).parent
            if folder in tested:
                continue
            tested.add(folder)
            there = (dst / entry.path_rel).parent
            there.mkdir(parents=True, exist_ok=True)
            view = _second_view(fb, folder, there)
            if view == "same-file":
                out["why"] = view
                return out
            unknown = unknown or bool(view)
        ours, theirs = ({m.path_rel: m.digest for m in found} for found in (models, list_models(dst)))
        names = places_by_name(dst)
        for entry in models:
            mf_src = src / entry.path_rel
            mf_dst = dst / entry.path_rel
            if _another_of_that_name(entry, names, ours, theirs):
                out["not_verified"] += 1
                differs = differs or "manifest-differs"
                continue
            mf_dst.parent.mkdir(parents=True, exist_ok=True)
            # A link is expected where the listing saw it lead to the blob of its own bytes; the copy is a plain file, which
            # Ollama reads the same. Any other link may lead anywhere: no removal.
            not_copied += entry.unmapped + (1 if os.path.islink(mf_src) and not entry.manifest_blob else 0)
            how = "present"
            if not os.path.lexists(mf_dst):
                how, pair, _n = _copy_verified(fb, mf_src, mf_dst)
                if how == "copied" and pair is not None:
                    confirmed[mf_src] = (mf_dst, *pair)
                elif how != "present":
                    out["not_verified"] += 1
                    out["why"] = how
                    return out
            if how == "present":
                # A manifest is there under that name (or took it during the copy): never overwritten. The same
                # bytes: already there. Other bytes: the two stores disagree about this model, which is left out.
                pair, why = _already_there(fb, mf_src, mf_dst)
                if pair is None:
                    out["not_verified"] += 1
                    differs = differs or ("same-file" if why == "same-file" else "manifest-differs")
                    continue
                confirmed[mf_src] = (mf_dst, *pair)
            blobs: list[Path] = []
            plan.append((mf_src, blobs))
            for blob in entry.blobs:
                b_src = src / _BLOBS / blob
                b_dst = dst / _BLOBS / blob
                # Not a plain file of its own at the source: a link (its bytes are still copied, below), another kind
                # of entry, or nothing. Nothing at the name, and a plain file under that name at the destination (what
                # an earlier removal that stopped part-way leaves): that file is read against the sha256 in its own
                # name before any removal. Everything else is not copied.
                if os.path.islink(b_src) or not b_src.is_file():
                    if not os.path.lexists(b_src) and not os.path.islink(b_dst) and b_dst.is_file():
                        absent[b_dst] = None
                    else:
                        not_copied += 1
                if not b_src.is_file():
                    continue
                if blob == entry.manifest_blob or blob in entry.children:
                    own_blobs.setdefault(b_src, []).append(mf_src)
                elif blob in manifest_blobs:
                    own_blobs.setdefault(b_src, [])  # a list of manifests names it, and another entry leads to it
                else:
                    blobs.append(b_src)
                if b_src in confirmed:
                    out["skipped"] += 1  # copied a moment ago for another model
                    continue
                if b_dst.is_file():
                    # Already there: never overwritten, and not read here (several GB). Its original is
                    # removed only after both are read and match (below, when a removal was asked for).
                    out["skipped"] += 1
                    present.setdefault(b_src, b_dst)
                    continue
                how, pair, size = _copy_verified(fb, b_src, b_dst)
                if how == "present":
                    # Something took the name during the copy: left as it is, treated like any blob already there.
                    out["skipped"] += 1
                    present.setdefault(b_src, b_dst)
                    continue
                if how != "copied" or pair is None:
                    out["not_verified"] += 1  # placed, and not the bytes written: nothing is removed anywhere
                    out["why"] = how
                    return out
                out["copied"] += 1
                out["bytes"] += size
                confirmed[b_src] = (b_dst, *pair)
    except fb.TempNameTaken:
        out["why"] = "no-temp-name"
        return out  # nothing placed under that name, nothing removed
    except (OSError, PermissionError) as exc:
        out["reason"] = f"copy failed: {record_text(exc)}"
        return out

    if differs:
        out["why"] = differs
        return out  # the two stores disagree: nothing is removed, whatever was asked

    if delete_source and (_manifests_not_listed(src, models) or unknown_indexes(src)):
        out["why"] = "manifest-unread"  # what such a manifest names is not known: no removal for this store
        return out
    if delete_source and not_copied:
        out["why"] = "blob-not-copied"  # a model is not whole at the destination: no removal for this store
        return out
    if delete_source and unknown:
        out["why"] = "same-file-unknown"  # one place or two could not be tested: no removal for this store
        return out

    if delete_source and not all(_named_by_its_bytes(b_dst) for b_dst in absent):
        out["why"] = "blob-not-copied"  # its original is gone and it is not the bytes its name says
        return out

    if delete_source:
        # Before ANY removal: every blob that was already there is read in full, original and copy, and must match
        # and must not be the original itself under a second name.
        for b_src, b_dst in present.items():
            if b_src in confirmed:
                continue
            pair, why = _already_there(fb, b_src, b_dst)
            if pair is None:
                out["not_verified"] += 1
                out["why"] = why
                return out
            confirmed[b_src] = (b_dst, *pair)

    out["ok"] = True
    out["models"] = [m.ref for m in models]
    if delete_source:
        # Before the FIRST removal, every file that is to be removed is looked at, copy and original: one that is no
        # longer what was read, and nothing is removed at all (fewer half-done removals).
        for mf_src, blobs in (*plan, *((b, []) for b in own_blobs)):
            for f in (*blobs, mf_src):
                if f in confirmed and os.path.lexists(f) and not _still_the_copy(f, *confirmed[f]):
                    out["not_verified"] += 1
                    out["why"] = "changed-before-removal"
                    out["ok"] = False
                    return out

        # Immediately before the first removal the source is listed again: a manifest that appeared, went, changed
        # or lists other files since this call's own listing, or one the listing does not return, and nothing is
        # removed (the reads above can take long; another program may have finished a model meanwhile).
        try:
            again = list_models(src)
            same = not _manifests_not_listed(src, again) and _listing_state(src, again) == worked_from
        except OSError:
            same = False
        if not same:
            out["not_verified"] += 1
            out["why"] = "changed-before-removal"
            out["ok"] = False
            return out

        held = _HeldCopies()  # row 1016: copies held shut to writing and deleting, closed when the removal ends
        try:
            if _HOLD_COPIES or _content_check_needed([p for f in confirmed for p in (f, confirmed[f][0])]):
                # Row 1004 (R1009, R1011 (b)): the last step before the first removal, so that a difference keeps EVERY original. Each file the
                # removal will take is compared, by its bytes, with the copy it relies on; each is then looked at again (above, by
                # device, inode, size and times) just before its own removal. Read in the reverse of the removal order, so the
                # file removed first is the one compared last (a blob two models share is compared where the later one lists it). A confirmed original that is
                # gone at this point was moved by something else (this run has removed nothing yet): refused, not skipped.
                # Row 1016 (R1060): on Windows each copy is first held shut to writing and deleting, and stays so until the
                # removal loop ends (the ``finally`` below closes them): the bytes compared are then the bytes that stay.
                compared: set[Path] = set()
                for mf_src, blobs in (*((b, []) for b in own_blobs), *reversed(plan)):
                    for f in (mf_src, *reversed(blobs)):
                        if f in compared or f not in confirmed:
                            continue
                        compared.add(f)
                        if _HOLD_COPIES and not held.hold(confirmed[f][0], confirmed[f][1]):
                            out["not_verified"] += 1
                            out["why"] = "copy-not-held"
                            out["ok"] = False
                            return out
                        if not os.path.lexists(f) or not _contents_match(f, *confirmed[f]):
                            out["not_verified"] += 1
                            out["why"] = "content-differs-before-removal"
                            out["ok"] = False
                            return out

            refused = 0  # originals the system would not remove

            def _remove(original: Path) -> bool | None:
                """True removed, False left (not confirmed, or the system refused), None: its copy is no longer the file
                that was read, and the whole removal stops."""
                nonlocal refused
                if original not in confirmed:
                    return False
                if not _still_the_copy(original, *confirmed[original]):
                    return None  # looked at again just before its own removal
                try:
                    original.unlink()
                except OSError:  # a file we cannot remove stays, is not counted, and the run is not ok (below)
                    refused += 1
                    return False
                out["removed"] += 1
                return True

            # THE ONLY REMOVAL. A model's blobs first, its manifest last and only when none of its blobs is left: a stop
            # part-way never leaves an original blob that no manifest lists. A blob two models share goes with the first.
            for mf_src, blobs in plan:
                stopped = False
                for b in blobs:
                    if os.path.lexists(b) and _remove(b) is None:
                        stopped = True
                        break  # nothing further is removed
                if not stopped and not any(os.path.lexists(b) for b in blobs):
                    stopped = _remove(mf_src) is None
                if stopped:
                    out["not_verified"] += 1
                    out["why"] = "changed-before-removal"
                    out["ok"] = False
                    return out
            for b_src, entries in own_blobs.items():
                if os.path.lexists(b_src) and not any(os.path.lexists(e) for e in entries) and _remove(b_src) is None:
                    out["not_verified"] += 1
                    out["why"] = "changed-before-removal"
                    out["ok"] = False
                    return out
            if refused:
                out["why"] = "not-removed"  # ``removed`` counts only what was removed
                out["ok"] = False
        finally:
            held.close()
    return out
