"""In-app "check for update / update": find a newer published version and hand the swap to a helper that runs after the app has stopped.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT INSTALL TYPES EXIST. ``scripts/bootstrap.sh`` and ``install.ps1`` clone the repository and ``pip install -e`` it, so every supported install is a
GIT CHECKOUT that runs from its own tree. That is the one install type an in-place update is built for. Anything else (a copied tree with no ``.git``, a
checkout whose ``origin`` is not this repository, a dirty tree, a branch other than ``main``, a detached head) is reported as NOT updatable here, with the
manual steps spelled out, so the button never guesses.

WHAT "NEWER" MEANS. The highest ``vX.Y.Z`` tag the repository publishes, when it is above the running version; tags are the maintainer's releases
(each is a GitHub pre-release today, so the release API's "latest" would answer nothing). TAGS ONLY (Q1136, R760): a repository with no such tag has
no release to update to, and the answer says exactly that (``kind: "none"``, ``no_release: true``); it never offers ``main``'s tip or anything else in
its place. The check never moves backwards: a running version above the newest tag is "up to date".

THE SAME NUMBER IS NOT THE SAME RELEASE (row 1384). ``main`` carries the next version number before its tag exists, so an install made in between says
the release's number and lacks its last changes. With equal numbers the COMMITS decide: the install is up to date when it runs the tag's commit or one
that contains it. When git cannot show that (the installers make shallow clones, where the release could be before or after the running commit), the
release commit's date is read and compared with the running commit's. When nothing can tell, the answer says so (``same_version: "unknown"``).
STATED LIMITS. For a release tagged on another line of commits than ``main``, a shallow clone made after it reads as up to date. That release, or any for an
install whose newest commit is the reader's own and dated before it, is offered once, which the install step refuses (it only moves forward); the release
commit is then here, and the next check says "unknown". Commit dates are the committers' own word.

THE NETWORK. The CHECK is the one in-process fetch: the tags list on ``api.github.com`` and, only for an install with the release's own number that
git does not show to hold it, that release commit's date (asked by its public commit id; the commit this install runs is never sent), through :func:`src.safety.fetcher.guarded_session`, so the kill
switch (airplane mode), the protected-mode proxy and the host list all apply, and the UI asks the ONE consent popup first. The ``git fetch`` of the update
itself runs in :mod:`scripts.apply_update`, a separate process that starts only after this app has exited cleanly (the database and WAL closed through
the ordinary shutdown path). Neither the socket guard nor the proxy reaches that process, so the apply is REFUSED before anything stops while airplane
mode is on or protected mode is chosen (:func:`refuse_offline_or_protected`), the UI asks the consent popup first, and the helper is started without
the passphrase variables.

NEVER UNVERIFIED CODE, NEVER WITHOUT A CLICK. Applying needs ``confirm: true`` AND the exact ``ref``/``sha`` of a check this process made in the last hour,
so a request cannot name a ref of its own. The helper re-verifies after fetching: the fetched commit must be byte-for-byte the ``sha`` the check read, the
``origin`` URL must be this repository over https, the tree must be clean, and the swap is a fast-forward of ``main`` only (``git merge --ff-only``), which
cannot discard a local commit. Tags are not signature-verified (the project publishes no signing key): the check is "the commit GitHub named is the commit
fetched, from the pinned origin", stated as such in the SECURITY document rather than dressed up as more.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess  # noqa: S404 - fixed argv, no shell
import sys
import threading
import time
from datetime import datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Any

_LOG = logging.getLogger("maintenance.self_update")

REPO = "ideotion/Open-Omniscience"
REPO_URL_HTTPS = f"https://github.com/{REPO}"
#: The one endpoint the check reads (page after page), and the one host its session may talk to (``guarded_session(allowed_hosts=...)``): a redirect
#: anywhere else is refused, not followed. There is no ``main`` endpoint: an update is a release tag or nothing (Q1136, R760).
TAGS_URL = f"https://api.github.com/repos/{REPO}/tags?per_page=100"
GITHUB_API_HOSTS = ("api.github.com",)
#: Row 1384: the commit a release tag names, for its date. Asked with the tag's own public commit id, never with the commit this install runs.
COMMIT_URL = f"https://api.github.com/repos/{REPO}/git/commits/"
_FIRST_RELEASE = 1_767_225_600  # 2026-01-01T00:00:00Z: earlier than any release tag (v0.2.0 is from July 2026)

#: ASCII digits and an end that admits no trailing newline (``\d`` takes any Unicode digit and ``$`` matches before a final "\n"): the security read
#: of R760 found both laxer than the ref git is handed.
TAG_RE = re.compile(r"^v([0-9]+)\.([0-9]+)\.([0-9]+)\Z")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
#: How long a check stays good for an apply, seconds.
CHECK_TTL_S = 3600
_MAX_BODY = 2_000_000

RESULT_FILE = "update-result.json"
#: The refusal for any ref that is not a release tag, at the apply and at the spawn (R760).
NOT_A_RELEASE_TAG = "The version to install is not a release tag: only a published release can be installed."
PLAN_FILE = "update-plan.json"
#: Row 1554: tells ``scripts/launch.sh`` to keep the data places it was handed rather than those ``oo.env`` records.
SAME_PLACES = "OO_UPDATE_SAME_PLACES"

_LAST_CHECK: dict[str, Any] = {}


class UpdateError(Exception):
    """A refusal or failure with a fixed, address-free sentence (``str(exc)``) safe to show."""


class AirplaneRefused(UpdateError):
    """The apply was refused because airplane mode is on (the endpoint names it with ``code: "airplane"``)."""


class ProtectedRefused(UpdateError):
    """The apply was refused because protected mode is chosen (``code: "protected"``)."""


class SettingsUnreadableRefused(ProtectedRefused):
    """R766: refused because the settings could not be read (``code: "settings_unreadable"``). A ``ProtectedRefused``, so
    every caller that refuses protected mode refuses this too; only the words and the code differ."""


def current_version() -> str:
    try:
        return _pkg_version("open-omniscience")
    except PackageNotFoundError:
        return "0.0.0"


def _vtuple(text: str) -> tuple[int, ...] | None:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(int(g) for g in m.groups()) if m else None


def pick_newest_tag(tags: Any) -> tuple[str, str] | None:
    """The ``(tag, commit sha)`` of the highest ``vX.Y.Z`` in a GitHub tags answer, or None. Malformed rows are skipped, never trusted."""
    best: tuple[tuple[int, ...], str, str] | None = None
    if not isinstance(tags, list):
        return None
    for row in tags:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        commit = row.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(name, str) or not isinstance(sha, str):
            continue
        m = TAG_RE.match(name)
        if not m or not SHA_RE.match(sha):
            continue
        key = tuple(int(g) for g in m.groups())
        if best is None or key > best[0]:
            best = (key, name, sha)
    return (best[1], best[2]) if best else None


# --- the install we are running from ---------------------------------------- #


def _env_without_passphrases() -> dict[str, str]:
    from src.llm.model_store import child_env

    return child_env()


def _git(root: Path, *args: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", "-C", str(root), "-c", "fetch.bundleURI=", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        # These reads are local. In a partial clone git would fetch a missing commit by itself, from its own process, which neither airplane mode nor
        # the proxy reaches (row 1384): a git that knows how is told not to try, and an older one is allowed no protocol
        # ("none" names none; an empty value would allow an empty name) and no bundle address, which it would open before it looks at the protocol.
        env={**_env_without_passphrases(), "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "none", "GIT_NO_LAZY_FETCH": "1"},
    )


def _origin_ok(url: str) -> bool:
    return url.strip().removesuffix(".git").lower() == REPO_URL_HTTPS.lower()


def install_status(root: Path | None = None) -> dict[str, Any]:
    """What kind of install this is and whether an in-place update can run: ``{kind, can_apply, reason, manual_steps}``. Local reads only."""
    from src.paths import repo_root

    root = root or repo_root()
    manual = [
        f"git clone {REPO_URL_HTTPS}.git   (or open your install folder)",
        "git checkout main && git fetch --tags origin",
        "git merge --ff-only vX.Y.Z   (the newest release tag, shown as Latest above; never main's tip: releases only, R760)",
        "re-run ./install.sh (Windows: install.ps1) so dependencies match, then start the app again",
    ]
    out: dict[str, Any] = {"kind": "other", "can_apply": False, "reason": "", "manual_steps": manual, "root": None}
    if os.environ.get("OO_EPHEMERAL_ROOT"):  # row 1392: the session, and its folder, end with this process, so there is nothing to start again in it
        out["reason"] = "temporary_session"
        return out
    if not (root / ".git").exists():
        out["reason"] = "not_a_git_checkout"
        return out
    try:
        origin = _git(root, "config", "--get", "remote.origin.url")
        branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
        dirty = _git(root, "status", "--porcelain")
    except (OSError, subprocess.SubprocessError):
        out["reason"] = "git_unavailable"
        return out
    out["kind"] = "git"
    if origin.returncode != 0 or not _origin_ok(origin.stdout):
        out["reason"] = "origin_not_this_repository"
    elif branch.returncode != 0 or branch.stdout.strip() != "main":
        out["reason"] = "not_on_main"
    elif dirty.returncode != 0 or dirty.stdout.strip():
        out["reason"] = "local_changes"
    else:
        out["can_apply"] = True
    return out


# --- the check (the one in-process fetch) ------------------------------------ #


def _get_json(url: str) -> Any:
    from src.safety.fetcher import (
        FETCH_FAILURES,
        RedirectRefused,
        TransportStopped,
        TransportUnavailable,
        failure_words,
        guarded_session,
    )

    session = guarded_session(isolation_token=url, allowed_hosts=GITHUB_API_HOSTS)
    refused = False
    failure: str | None = None
    body: Any = None
    try:
        resp = session.get(url, timeout=20, headers={"Accept": "application/vnd.github+json"})
        resp.raise_for_status()
        if len(resp.content) > _MAX_BODY:
            raise ValueError("too large")
        try:
            body = resp.json()
        except RecursionError:
            raise ValueError("nested") from None
    except RedirectRefused:
        refused = True
    except (TransportUnavailable, TransportStopped):
        raise
    except FETCH_FAILURES as exc:
        failure = failure_words(exc)
    if refused:
        raise UpdateError("The update check was refused: GitHub answered with an address off api.github.com.")
    if failure is not None:
        _LOG.warning("update check failed (%s)", failure)
        raise UpdateError(f"The update check failed ({failure}).")
    return body


#: GitHub lists tags by NAME, not by version, 100 to a page: every page is read (up to this many), so a ``v0.10.0`` on page two is never missed.
_TAG_PAGES_MAX = 10


def _all_tags(fetch: Any) -> Any:
    """Every tag row, page after page until a short page (``TAGS_URL`` itself is page one). A page that is not a list ends the walk; when the
    FIRST one is not, that answer is returned unchanged and :func:`check` reports a read failure. A LATER page that is not a list is a read
    failure too (R760 security read): the walk would otherwise stop on what it had, and 100 rows with no release tag among them would read as
    "no release published" when the release could sit on the page that failed. A walk that reaches the page cap is the same."""
    rows: list[Any] = []
    for page in range(1, _TAG_PAGES_MAX + 1):
        body = fetch(TAGS_URL if page == 1 else f"{TAGS_URL}&page={page}")
        if not isinstance(body, list):
            if page == 1:
                return body
            raise UpdateError("The update check could not read a version from GitHub.")
        rows.extend(body)
        if len(body) < 100:
            return rows
    raise UpdateError("The update check could not read a version from GitHub.")


def check(get_json: Any = None, *, root: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Ask GitHub what is newest and compare it to the running version. Raises :class:`UpdateError` (fixed words) on a refusal or failure and
    ``NetworkBlocked`` while airplane mode is engaged (the caller names that one). Remembers the answer for :func:`validate_apply`."""
    fetch = get_json or _get_json
    cur = current_version()
    cur_t = _vtuple(cur) or (0, 0, 0)
    rows = _all_tags(fetch)
    if not isinstance(rows, list):
        # An answer that is not a tags list (an error body served with 200) says nothing about releases: a read failure, never "no release".
        raise UpdateError("The update check could not read a version from GitHub.")
    newest = pick_newest_tag(rows)
    if newest is None:
        # No release tag: there is no release to update to, and nothing else is offered in its place (Q1136, R760). This answer cannot be
        # applied: validate_apply refuses it, since it is not available and its ref is not a tag.
        ref, sha, kind, latest, available, same = "", "", "none", "", False, ""
    else:
        ref, sha = newest
        kind = "tag"
        latest_t = _vtuple(ref) or (0, 0, 0)
        # The installed metadata can lag the checkout (a tag cut before its version flip, a pull without a reinstall): the commit we run being
        # the tag's commit is "up to date" whatever the metadata says.
        same = _same_version(root, sha, fetch) if latest_t == cur_t else ""
        available = same == "older" or (latest_t > cur_t and not _checkout_contains(root, sha))
        latest = ref.lstrip("v")
    status = install_status(root)
    result = {
        "current": cur,
        "latest": latest,
        "update_available": bool(available),
        "no_release": newest is None,
        "same_version": same,
        "kind": kind,
        "ref": ref,
        "sha": sha,
        "checked_at": now if now is not None else time.time(),
        "install": {k: status[k] for k in ("kind", "can_apply", "reason", "manual_steps")},
    }
    _LAST_CHECK.clear()
    _LAST_CHECK.update(result)
    return result


def _same_version(root: Path | None, sha: str, fetch: Any) -> str:
    """Row 1384: this install carries the release's own number. ``"current"``: it runs the release commit ``sha`` or one made after it;
    ``"older"``: it was made before it, so the release can be offered; ``"unknown"``: nothing here can tell (no git, no readable date)."""
    from src.paths import repo_root

    root = root or repo_root()
    if not (root / ".git").exists() or not _local_head(root):  # git would answer for a repository the install merely lies in
        return "unknown"
    if _checkout_contains(root, sha):
        return "current"
    try:
        if _git(root, "cat-file", "-e", sha + "^{commit}").returncode == 0:
            if _git(root, "merge-base", "--is-ancestor", "HEAD", sha).returncode == 0:
                return "older"
            # The release commit is here and git links it to ours neither way. An installer run again leaves the earlier commits here, cut off from the
            # new tip, so in a cut history the dates may still say we came after it. Otherwise it is on another line, which nothing can take us to.
            here = _git(root, "show", "-s", "--no-show-signature", "--format=%ct", sha)
            released = int(here.stdout.strip()) if here.returncode == 0 else None
        else:
            released = None
        local = released is not None
        cut = _cut_dates(root)
        mine = _git(root, "show", "-s", "--no-show-signature", "--format=%ct", "HEAD")
        made = int(mine.stdout.strip()) if mine.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return "unknown"
    if made is not None and not local:
        released = _commit_time(fetch, sha)
    if made is None or released is None or released == made:  # the same second, and not the same commit: nothing says which came first
        return "unknown"
    if released > made:
        return "unknown" if local else "older"
    # Made after the release. Where the history was cut off after it too (what the installers make), the release is taken to lie beyond the cut. Where
    # the history here goes back past the release, it would show it: this is another line of commits, or the reader's own, and not ours to place.
    return "current" if cut and min(cut) >= released else "unknown"


def _cut_dates(root: Path) -> list[int]:
    """The dates of the commits this install's own history was cut off at; empty when it was not cut. Raises ``ValueError`` when git does not say.

    Only cuts HEAD reaches: an installer run again fetches the new tip and resets to it, which leaves the first clone's cut in git's list."""
    where = _git(root, "rev-parse", "--git-path", "shallow")
    path = root / where.stdout.strip()
    if where.returncode != 0 or not path.is_file():
        return []
    if path.stat().st_size > 1_000_000:
        raise ValueError("shallow")
    ends = _git(root, "rev-list", "--max-parents=0", "HEAD")
    if ends.returncode != 0:
        raise ValueError("rev-list")
    ids = sorted(set(path.read_text(encoding="ascii").split()) & set(ends.stdout.split()))
    if len(ids) > 1000:
        raise ValueError("shallow")
    if not ids:
        return []
    dates = _git(root, "show", "-s", "--no-show-signature", "--format=%ct", *ids)
    if dates.returncode != 0:
        raise ValueError("show")
    return [int(x) for x in dates.stdout.split()]


def _commit_time(fetch: Any, sha: str) -> int | None:
    """When the release commit was made (its committer date, epoch seconds), or None when GitHub's answer does not say. Airplane mode is raised as
    everywhere; any other failure only means the date is not known."""
    try:
        body = fetch(COMMIT_URL + sha)
    except UpdateError:
        return None
    who = body.get("committer") if isinstance(body, dict) and body.get("sha") == sha else None
    date = who.get("date") if isinstance(who, dict) else None
    if not isinstance(date, str):
        return None
    try:
        at = datetime.fromisoformat(date)
        # a date still to come, or from before this project had a release, is no release's
        if at.tzinfo is None or not _FIRST_RELEASE <= at.timestamp() <= time.time() + 86400:
            return None
        return int(at.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _checkout_contains(root: Path | None, sha: str) -> bool:
    """True when the commit we run IS ``sha`` or descends from it (a checkout ahead of the tag). A commit not present locally is not contained."""
    from src.paths import repo_root

    if _local_head(root) == sha:
        return True
    try:
        return _git(root or repo_root(), "merge-base", "--is-ancestor", sha, "HEAD").returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _local_head(root: Path | None) -> str:
    from src.paths import repo_root

    try:
        p = _git(root or repo_root(), "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


# --- the apply ---------------------------------------------------------------- #


_APPLY_LOCK = threading.Lock()
#: When this process last started a helper (monotonic seconds), or None. A second apply is refused until the helper's own wait for this
#: process could have run out, so a shutdown that hung does not refuse updates for the rest of the process's life.
_APPLYING: float | None = None
_APPLY_HOLD_S = 1900


def begin_apply(ref: str, sha: str, *, now: float | None = None, root: Path | None = None, popen: Any = None) -> dict[str, Any]:
    """Validate, then start the helper, ONCE: a second click or a second tab while one apply is under way is refused, and the check it used is
    spent, so the same answer cannot start a second helper either."""
    global _APPLYING
    with _APPLY_LOCK:
        if _APPLYING is not None and time.monotonic() - _APPLYING < _APPLY_HOLD_S:
            raise UpdateError("An update is already starting.")
        refuse_offline_or_protected()
        checked = validate_apply(ref, sha, now=now, root=root)
        if _helper_running(root):
            raise UpdateError("An earlier update is still being applied; try again later.")
        # Again, right before the spawn and under the same lock: airplane or protected mode switched on during the git reads above must
        # still stop it.
        refuse_offline_or_protected()
        launch_helper(checked["ref"], checked["sha"], checked["kind"], root=root, popen=popen)
        _APPLYING = time.monotonic()
        _LAST_CHECK.clear()
        return checked


#: The two refusals ``refuse_offline_or_protected`` raises, kept as constants so the endpoint test and the UI read the same words.
AIRPLANE_REFUSAL = "Airplane mode is on: the update did not start. Go online first (the update downloads from GitHub)."
PROTECTED_REFUSAL = (
    "Protected mode is on: the update did not start. It would download from GitHub over a direct connection, not through your "
    "proxy, which would reveal this machine's address. Switch to standard mode to update, or update by hand through your proxy."
)


#: R766: the refusal when the settings could not be read. What is refused does not change (R117: unreadable counts as
#: protected); what it SAYS does, because "Protected mode is on" would be a claim about a choice nobody can read.
SETTINGS_UNREADABLE_REFUSAL = (
    "The settings could not be read, so the update did not start: network actions are refused as if protected mode were on. "
    "Unlock the app if it is locked. If the saved choice is damaged, choose the network fetch mode and proxy again in Settings "
    "and save. Then try again."
)
#: Row 250: the update CHECK refused for the same reason (R766's wording; it used to say "Protected mode has no usable proxy").
SETTINGS_UNREADABLE_CHECK_REFUSAL = (
    "The settings could not be read, so the update check did not run: network actions are refused as if protected mode were on. "
    "Unlock the app if it is locked. If the saved choice is damaged, choose the network fetch mode and proxy again in Settings "
    "and save. Then try again."
)

#: The two reason codes :func:`protected_reason` answers, shared with the endpoints and the UI.
BLOCKED_PROTECTED = "protected"
BLOCKED_SETTINGS_UNREADABLE = "settings_unreadable"


def protected_reason() -> str | None:
    """Why a direct-connection step is refused (R766): ``"protected"`` when protected mode is chosen,
    ``"settings_unreadable"`` when the settings cannot be read (refused as protected, R117, but never SAID to be protected),
    or ``None`` when nothing refuses it."""
    try:
        from src.safety.settings import load_settings

        st = load_settings()
        if getattr(st, "mode_unknown", False) or getattr(st, "read_failed", False):
            return BLOCKED_SETTINGS_UNREADABLE
        return BLOCKED_PROTECTED if st.is_protected else None
    except Exception:  # noqa: BLE001 - unreadable settings: refused, never assume a direct connection is allowed
        return BLOCKED_SETTINGS_UNREADABLE


def protected_mode_chosen() -> bool:
    """True when protected mode is chosen, or the settings cannot be read (the app's own rule, R117: then it is protected).
    :func:`protected_reason` says which of the two it is."""
    return protected_reason() is not None


def refuse_offline_or_protected() -> None:
    """Refuse an apply while airplane mode is on or protected mode is chosen. The helper's ``git fetch`` runs in a separate
    process after this app has exited, where neither the socket guard nor the proxy settings reach, so the gate has to be HERE, before anything
    stops: an apply in airplane mode would egress while the app shows offline, and one in protected mode would silently drop the proxy (a
    deanonymisation, never a retry). Settings that cannot be read count as protected (the app's own rule, R117)."""
    from src.ingest import kill_switch_active

    if kill_switch_active():
        raise AirplaneRefused(AIRPLANE_REFUSAL)
    reason = protected_reason()
    if reason == BLOCKED_SETTINGS_UNREADABLE:
        raise SettingsUnreadableRefused(SETTINGS_UNREADABLE_REFUSAL)
    if reason is not None:
        raise ProtectedRefused(PROTECTED_REFUSAL)


def _lock_reading(lock: Path) -> tuple[int, int, float] | None:
    """``(app pid, helper pid, mtime)`` of the helper's lock file, or None when it cannot be read (same format as ``scripts/apply_update.py``)."""
    try:
        app, helper = (int(x) for x in lock.read_text(encoding="utf-8").split())
        return (app, helper, lock.stat().st_mtime)
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    try:
        import psutil

        return bool(psutil.pid_exists(pid))
    except ImportError:
        pass
    # Never os.kill on Windows: there it is TerminateProcess (row 98).
    from src.pid_probe import pid_alive

    return bool(pid_alive(pid))


#: Same as ``scripts/apply_update.py:LOCK_STALE_S`` (a test pins the two equal).
LOCK_STALE_S = 8 * 3600


def _helper_running(root: Path | None = None, *, alive: Any = None, now: Any = None) -> bool:
    """True while an update helper holds a fresh lock and is still running (checked BEFORE this app stops, so it is never stopped for an
    update that would then wait behind another). Read here, in-process, with the helper's own rule (fresh and its helper alive); the script is
    never imported into the server. A lock that cannot be read is no holder: the helper's own exclusive lock still refuses a duplicate."""
    from src.paths import data_dir

    del root  # the lock lives in the data directory whatever the checkout
    reading = _lock_reading(data_dir() / "update.lock")
    if reading is None:
        return False
    _app, helper, mtime = reading
    t = (now or time.time)()
    return bool(helper) and helper != os.getpid() and t - mtime < LOCK_STALE_S and (alive or _pid_alive)(helper)


def validate_apply(ref: str, sha: str, *, now: float | None = None, root: Path | None = None) -> dict[str, Any]:
    """Refuse unless ``ref``/``sha`` are exactly what this process's last check read, recently, and this install can be updated in place."""
    last = dict(_LAST_CHECK)
    t = now if now is not None else time.time()
    if not last or not last.get("update_available"):
        raise UpdateError("Check for an update first.")
    if t - float(last.get("checked_at", 0)) > CHECK_TTL_S:
        raise UpdateError("That check is more than an hour old: check again.")
    if ref != last["ref"] or sha != last["sha"] or not SHA_RE.match(sha):
        raise UpdateError("The version to install is not the one that was checked: check again.")
    # Tags only (Q1136, R760), whatever the remembered check says: a ref that is not a vX.Y.Z tag, or a check that was not a tag answer, is refused.
    if last.get("kind") != "tag" or not TAG_RE.match(ref):
        raise UpdateError(NOT_A_RELEASE_TAG)
    st = install_status(root)
    if not st["can_apply"]:
        raise UpdateError(f"This install cannot be updated in place ({st['reason']}); the steps are shown instead.")
    return last


def _same_places(env: dict[str, str]) -> None:
    """Row 1554: the start after the update opens the library this process has open. ``scripts/launch.sh`` runs ``oo.env``, whose folder
    then replaces the one this process uses when it did not follow the file (``src/launch_env.py``: another folder named to it, or a
    library already in the default one). :data:`SAME_PLACES` tells it to keep this process's own places. Not when the file names another
    folder than it did at this start: that is a folder chosen since, meant for the next start. What is relative is made full, because
    the launcher starts from the app folder."""
    from src import launch_env, paths

    env.pop(SAME_PLACES, None)
    for name in launch_env.NAMES:
        if env.get(name) and name != "OO_DATA_VOLUME_ID" and not env[name].startswith("~"):
            with contextlib.suppress(ValueError):   # one that is not a plain place: as it is
                env[name] = launch_env._place(name, env[name], paths.from_start(Path()))
    settled = paths.LAUNCH
    if os.name == "nt":   # its launcher never runs the file: the app reads it, by the same rules as at this start
        return
    if settled.state not in ("two-libraries", "explicit") and not settled.left_aside:
        return
    if settled.file is not None:
        with contextlib.suppress(OSError, ValueError):   # not readable: it named nothing this process could follow
            named = launch_env.read(settled.file).get(launch_env.DATA_DIR)
            if (named is None) != (settled.recorded is None) or named and not launch_env.same_folder(named, str(settled.recorded)):
                return
    env[SAME_PLACES] = "1"


def launch_helper(ref: str, sha: str, kind: str, *, root: Path | None = None, popen: Any = None) -> None:
    """Start :mod:`scripts.apply_update` detached, naming this process so it waits for it to exit. It does nothing until then."""
    from src.paths import data_dir, repo_root

    if kind != "tag" or not TAG_RE.match(ref) or not SHA_RE.match(sha):
        raise UpdateError(NOT_A_RELEASE_TAG)  # the same rule again at the spawn, so no caller can hand the helper anything but a release tag
    root = root or repo_root()
    script = root / "scripts" / "apply_update.py"
    if not script.is_file():
        raise UpdateError("The updater script is missing from this install.")
    plan = {"ref": ref, "sha": sha, "kind": kind, "pid": os.getpid(), "root": str(root), "python": sys.executable, "port": os.environ.get("OO_PORT", "8000")}
    plan_path = data_dir() / PLAN_FILE
    from src.safety.file_lock import atomic_replace

    atomic_replace(plan_path, json.dumps(plan))
    argv = [sys.executable, "-I", str(script), str(plan_path)]
    spawn = popen or subprocess.Popen
    quiet = subprocess.DEVNULL
    # WITHOUT the passphrases: the helper runs git and pip (an offline metadata refresh), neither of which may hold the key that opens the
    # corpus (the passphrase rule). The app it starts again opens locked, as any start without OO_DB_PASSPHRASE does.
    from src.llm.model_store import child_env

    env = child_env()
    env.pop("OO_LAUNCH_ENV_READ", None)  # the app it starts reads the recorded data folder for itself (src/launch_env.py)
    _same_places(env)
    env.pop("OO_UPDATE_WATCH", None)  # for the one launcher a watched relaunch starts, never inherited by a later helper
    if env.get("OO_ARENA_MAX_DEFAULTED") == "1":  # launch.sh's malloc default (R114), never handed on as if the operator had chosen it
        env.pop("OO_ARENA_MAX_DEFAULTED", None)
        env.pop("MALLOC_ARENA_MAX", None)
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:  # break away from a job object that would kill the helper together with this process; not every job allows it
            spawn(argv, stdin=quiet, stdout=quiet, stderr=quiet, cwd=str(root), env=env, creationflags=flags | 0x01000000)  # noqa: S603 - fixed argv
        except OSError:
            spawn(argv, stdin=quiet, stdout=quiet, stderr=quiet, cwd=str(root), env=env, creationflags=flags)  # noqa: S603 - fixed argv, no shell
    else:
        spawn(argv, stdin=quiet, stdout=quiet, stderr=quiet, cwd=str(root), env=env, start_new_session=True)  # noqa: S603 - fixed argv, no shell


def last_result() -> dict[str, Any] | None:
    """What the helper recorded about the last attempt (read once after a restart), or None."""
    from src.paths import data_dir

    p = data_dir() / RESULT_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
