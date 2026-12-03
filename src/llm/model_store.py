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

MIGRATION IS A COPY, NOT A MOVE, UNTIL IT IS VERIFIED. Ollama's store is
content-addressed (``blobs/sha256-<hex>``), so "never overwrite a differing file" is
automatic -- same name means identical content -- and a copy that is interrupted
leaves the source intact. Deleting the source is a separate, explicit step, and it
only runs over blobs that were confirmed present at the destination.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
from pathlib import Path
from typing import Any, cast

from src.monitoring.secret_scrub import HELD_ENV_VARS, log_failure, record_text
from src.paths import data_dir

_LOG = logging.getLogger("llm.model_store")

_MANIFESTS = "manifests"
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
    the OSM reference run) are given it by name, and not by inheritance."""
    env = dict(base if base is not None else os.environ)
    for name in HELD_ENV_VARS:
        env.pop(name, None)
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
        from src.backup.ollama_models import candidate_stores, list_models

        for p in candidate_stores():
            models = list_models(p)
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

    Content-addressed: a blob's filename is its sha256, so a blob already at the
    destination is skipped and never overwritten. Manifests are small JSON and are
    overwritten, which is also safe -- a manifest names the same blobs either way.

    A BLOB IS COPIED THE WAY A RESTORE COPIES (rows 735, 740a): through its own
    temporary file ``<name>.<8 hex>.oopart`` (``folder_backup._atomic_copy``), placed
    only where nothing is at the live name, and counted as copied only after it is
    read again from that name and matches the bytes written (``_read_back``). The
    original's times and permission bits are put on the final file after that, never
    on the temporary file. A blob that does not read back the same stops the run
    (``not_verified``, ``ok`` false); the placed file is left where it is.

    ``delete_source`` removes ONLY originals whose copy this call read again and found
    identical -- a blob copied now, or one already there, which is then read in full on
    both sides before anything is removed -- and only after the whole copy succeeded.
    One blob that does not match, and nothing is removed. A partial copy therefore
    leaves the source completely intact; that is deliberate, because "move" on a
    multi-GB store interrupted halfway is how an operator loses both copies.

    Never raises for an ordinary problem: an unreadable source (the protected
    systemd store) comes back as a refusal with a reason.
    """
    from src.backup.ollama_models import list_models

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
    if str(src) == str(dst):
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

    from src.backup import folder_backup as fb

    copied_files: list[Path] = []  # originals that may be removed once the whole copy has succeeded
    verified: set[Path] = set()  # blob originals whose copy THIS call read again and found identical
    present: dict[Path, Path] = {}  # blob originals whose destination name was already taken: {original: destination}
    try:
        (dst / _BLOBS).mkdir(parents=True, exist_ok=True)
        (dst / _MANIFESTS).mkdir(parents=True, exist_ok=True)
        for entry in models:
            mf_src = src / _MANIFESTS / entry.manifest_rel
            mf_dst = dst / _MANIFESTS / entry.manifest_rel
            mf_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(mf_src, mf_dst)
            copied_files.append(mf_src)
            for blob in entry.blobs:
                b_src = src / _BLOBS / blob
                b_dst = dst / _BLOBS / blob
                if not b_src.is_file():
                    continue
                if b_dst.is_file():
                    # Already there: never overwritten, and not read here (several GB). Its original is
                    # removed only after both are read and match (below, when a removal was asked for).
                    out["skipped"] += 1
                    present.setdefault(b_src, b_dst)
                    copied_files.append(b_src)
                    continue
                original = os.stat(b_src)
                tally = _Tally()
                try:
                    # Its own ``<name>.<8 hex>.oopart``, written with the time of the copy, then placed only
                    # where nothing is at the live name: a killed copy never leaves a short blob.
                    fb._atomic_copy(b_src, b_dst, digest=cast(Any, tally), no_replace=True)
                except fb.AlreadyPresent:
                    # Something took the name during the copy: left as it is, treated like any blob already there.
                    out["skipped"] += 1
                    present.setdefault(b_src, b_dst)
                    copied_files.append(b_src)
                    continue
                status, _why = fb._read_back(b_dst, tally.hexdigest(), tally.size)
                if status != "verified":
                    out["not_verified"] += 1  # placed, and not the bytes written: nothing is removed, here or at the source
                    return out
                _stamp_like_original(b_dst, original)
                out["copied"] += 1
                out["bytes"] += tally.size
                verified.add(b_src)
                copied_files.append(b_src)
    except fb.TempNameTaken:
        return out  # no free temporary name beside the blob: nothing placed, nothing removed
    except (OSError, PermissionError) as exc:
        out["reason"] = f"copy failed: {record_text(exc)}"
        return out

    if delete_source:
        # Before ANY removal: every blob that was already there is read in full, original and copy, and must match.
        for b_src, b_dst in present.items():
            if b_src in verified:
                continue
            try:
                want = _original_digest(b_src)
                status, _why = fb._read_back(b_dst, want.hexdigest(), want.size)
            except OSError:
                status = "not-read"
            if status != "verified":
                out["not_verified"] += 1
                return out
            verified.add(b_src)

    out["ok"] = True
    out["models"] = [m.ref for m in models]
    if delete_source:
        blob_dir = src / _BLOBS
        for f in copied_files:
            if f.parent == blob_dir and f not in verified:
                continue  # a blob original is removed only when its copy was read again and matches
            try:
                f.unlink()
                out["removed"] += 1
            except OSError:  # noqa: PERF203 - a file we cannot remove is reported, not fatal
                continue
    return out
