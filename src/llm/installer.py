"""
In-app Ollama installer (download + verify + run the OFFICIAL installer).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The app's AI features need a local Ollama server. Until now the only way to get
one was a terminal (`curl https://ollama.com/install.sh | sh`) — the in-app
"Models" subtab could pull/remove models but never install the binary itself
(maintainer field test 2026-06-20: "can't find the AI installer"). This module
is the missing half, built to the maintainer's Q7=B ruling (2026-06-16):

  the app DOWNLOADS + RUNS the official per-OS Ollama installer, VERIFYING its
  checksum BEFORE exec, with consent + a VISIBLE OS elevation step, never silent.

HONESTY — how the long-standing "we can't fabricate per-OS checksums" blocker is
resolved WITHOUT inventing anything (a §0.5 non-negotiable):

  * We fetch GitHub's OWN attested SHA-256 for the official ``install.sh`` asset
    from the ollama/ollama *latest release* (the GitHub releases API returns a
    ``digest: "sha256:…"`` per asset), then download that exact asset and verify
    its bytes against the attested digest. The checksum is GitHub's attestation,
    never a value we hardcode or guess. A mismatch — or a release that does not
    attest one — REFUSES to run (degrade LOUDLY, never run unverified code).

  * Both the API call and the asset download go through the guarded fetch factory
    (kill switch + protected-mode proxy), so they obey airplane mode and never
    silently downgrade transport, and each session is held to its own exact host
    list (``GITHUB_API_HOSTS``, ``GITHUB_ASSET_HOSTS``): a redirect, or an address
    the release response names, off the list is refused rather than followed. The official script's OWN later download of the
    binary egresses over CLEARNET via curl (the same transport caveat as a model
    pull, maintainer Q9) — the UI discloses this at consent.

  * ELEVATION IS EXPLICIT AND NEVER HIDDEN. The official Linux installer uses
    sudo to place the binary and register a systemd service. We never hold root
    and never capture a password: the app verifies + stages the script, and
    either (a) runs it only when elevation is already available non-interactively
    (running as root, or passwordless ``sudo -n``) — so it can never hang on a
    password prompt — or (b) hands the user the exact VERIFIED command to paste
    into their own terminal, where their own sudo prompt appears. Both paths run
    the SAME bytes we verified — strictly more honest than the unverified
    ``curl … | sh`` the official docs suggest.

Scope: Linux (the V0.1 Debian target). macOS/Windows ship a graphical .dmg/.exe
installer that needs its own elevation UX, so for those we honestly point at
https://ollama.com/download rather than pretend to auto-install.
"""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess  # noqa: S404 - we run only a GitHub-attested, hash-verified script
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.paths import data_dir

logger = logging.getLogger(__name__)

# The ollama/ollama latest-release API. Its assets carry GitHub-attested digests.
GITHUB_LATEST_RELEASE = "https://api.github.com/repos/ollama/ollama/releases/latest"
# The one host that lookup talks to, pinned EQUAL to GITHUB_LATEST_RELEASE's host by a test. A redirect off it is refused rather than
# followed (GitHub answers a renamed repository with a 301 to ``/repositories/<id>/...`` on the SAME host, which stays allowed).
GITHUB_API_HOSTS = ("api.github.com",)
# The hosts the asset download may reach: the host of the ``browser_download_url`` the release response names (``github.com``) and the
# release-asset storage it redirects to, which GitHub has moved once (``objects.githubusercontent.com``, then
# ``release-assets.githubusercontent.com``, as recorded in docs/SECURITY.md). They are exactly the GitHub hosts the consent popup
# already lists for this lane (``src/static/net-hosts.js``), and a test keeps the two in step, so the hosts a person is told about are
# the hosts the request may reach. The URL itself is a value the lookup's response chooses, so this list also confines WHICH host the
# response may send the download to. When GitHub moves the storage again the download is refused (never followed), the person is told
# to install from ollama.com/download, and this list is what to update. ``GITHUB_ASSET_HOSTS_AS_OF`` is the day docs/SECURITY.md recorded
# the storage host, that is, when the record was written; nobody has yet observed the redirect chain for this list (an operator step the
# queue names).
GITHUB_ASSET_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
GITHUB_ASSET_HOSTS_AS_OF = "2026-09-27"
# The official Linux installer asset name within that release.
INSTALLER_ASSET_NAME = "install.sh"


class InstallerError(Exception):
    """Base class for installer failures."""


class InstallerUnavailable(InstallerError):
    """Network is off (airplane mode) or the platform has no scripted install."""


class InstallerStoppedLater(InstallerUnavailable):
    """This run was stopped after it had unpacked Ollama: Ollama is installed, and only a later, optional step is missing."""


class InstallerVerificationError(InstallerError):
    """The downloaded installer did not match GitHub's attested checksum (or none
    was attested). We never run an unverified script."""


class InstallerRedirectRefused(InstallerVerificationError):
    """A request of the install was refused by its host list rather than followed: GitHub's release lookup answered with a redirect off
    ``api.github.com``, or the installer's download was aimed (by the address the release names, or by a redirect on the way) at a host
    that is not one of ``GITHUB_ASSET_HOSTS``.

    A subclass, so the route that maps a verification failure to 502 maps this one too and a test can pin the reason apart from a
    checksum mismatch. Its text is one of two fixed sentences: it names neither the host the request was aimed at nor the URL (a
    traceback chain is a sink), so a person is told what did not happen and where to install Ollama by hand.
    """

    MESSAGE = (
        "GitHub's release lookup was redirected somewhere this app does not follow. Nothing was "
        "downloaded and nothing was run. Install Ollama from https://ollama.com/download."
    )
    DOWNLOAD_MESSAGE = (
        "GitHub's Ollama installer was to be downloaded from somewhere this app does not follow (the address the release names, or "
        "a redirect on the way to it). Nothing was run and nothing was installed. Install Ollama from https://ollama.com/download."
    )

    def __init__(self, *, download: bool = False) -> None:
        super().__init__(self.DOWNLOAD_MESSAGE if download else self.MESSAGE)


class InstallerFetchFailed(InstallerVerificationError):
    """One of the install's two fetches failed for a reason of its own after the host list let it through: an HTTP error answer, a dropped
    connection, a timeout, a redirect loop, a ``Location`` on a followed hop that ``requests`` could not read, or an answer that was not a
    JSON object (R142). The address the release names is not among them: it is checked first and an unreadable one is a refusal.

    A subclass, so the route that maps a verification failure to 502 maps this one too and a person is told that nothing was run. Its text
    is a fixed sentence plus ``why``, which is only ``HTTP <status>`` or an exception CLASS NAME (``src.safety.fetcher.failure_words``):
    the text of the failure itself quotes the address being fetched, and the download's address is a signed storage URL whose signature
    is in the query. Raised outside the ``except`` block that saw the failure, so it has neither a cause nor a context.
    """

    LOOKUP = (
        "GitHub's Ollama release lookup failed ({why}). Nothing was run and nothing was installed. "
        "Install Ollama from https://ollama.com/download."
    )
    DOWNLOAD = (
        "GitHub's Ollama installer download failed ({why}). Nothing was run and nothing was installed. "
        "Install Ollama from https://ollama.com/download."
    )

    def __init__(self, *, download: bool, why: str) -> None:
        self.why = why
        super().__init__((self.DOWNLOAD if download else self.LOOKUP).format(why=why))


# --------------------------------------------------------------------------- #
#  Environment probes
# --------------------------------------------------------------------------- #


def ollama_present() -> bool:
    """True if an ``ollama`` binary is already on PATH (nothing to install), and no install of it was cut short (R765)."""
    from src.llm.install_transport import ollama_install_interrupted

    path = shutil.which("ollama")
    return path is not None and not ollama_install_interrupted(path)


def _is_root() -> bool:
    """True when the process can already write system paths without sudo."""
    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)


def can_run_unattended() -> bool:
    """True when the app can run the installer WITHOUT prompting for a password —
    i.e. it is root, or passwordless ``sudo -n`` works. We only ever auto-run in
    that case, so the (web, TTY-less) backend can never hang on a sudo prompt.
    When this is False the UI offers the verified command for the user's terminal."""
    if _is_root():
        return True
    if shutil.which("sudo") is None:
        return False
    try:
        r = subprocess.run(  # noqa: S603,S607 - fixed argv, no shell, 5s cap
            ["sudo", "-n", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def platform_support() -> dict:
    """Describe the host OS and whether a scripted in-app install is supported.

    ``scripted`` True  -> Linux: the verified ``install.sh`` path below applies.
    ``scripted`` False -> macOS/Windows: an honest pointer to the graphical
    installer at ollama.com/download (its elevation UX is out of scope here).
    """
    system = platform.system().lower()
    arch = platform.machine().lower()
    if system == "linux":
        return {
            "os": "linux",
            "arch": arch,
            "scripted": True,
            "download_url": "https://ollama.com/download/linux",
        }
    if system == "darwin":
        return {
            "os": "macos",
            "arch": arch,
            "scripted": False,
            "download_url": "https://ollama.com/download/mac",
            "reason": "macOS ships a graphical installer (.dmg); download and run it, then return here.",
        }
    if system == "windows":
        return {
            "os": "windows",
            "arch": arch,
            "scripted": False,
            "download_url": "https://ollama.com/download/windows",
            "reason": "Windows ships a graphical installer (.exe); download and run it, then return here.",
        }
    return {
        "os": system or "unknown",
        "arch": arch,
        "scripted": False,
        "download_url": "https://ollama.com/download",
        "reason": f"No scripted installer for this platform ({system or 'unknown'}).",
    }


# --------------------------------------------------------------------------- #
#  Resolve + verify the official installer (the honest core)
# --------------------------------------------------------------------------- #

JsonGetter = Callable[[str], dict]
BytesGetter = Callable[[str], bytes]


@dataclass
class PreparedInstaller:
    """A downloaded, hash-verified, staged copy of the official installer."""

    version: str  # the release tag, e.g. "v0.30.11"
    sha256: str  # the verified SHA-256 (== GitHub's attestation)
    path: str  # where the verified script is staged on disk
    source_url: str  # the GitHub asset URL it came from

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "sha256": self.sha256,
            "path": self.path,
            "source_url": self.source_url,
            "manual_command": manual_command(self.path),
            **missing_tools_fields(self.path),
        }


def _attested_installer(release: dict) -> tuple[str, str, str]:
    """From a GitHub release JSON, find the official ``install.sh`` asset and its
    ATTESTED sha256. Returns ``(download_url, sha256_hex, version)``.

    Raises ``InstallerVerificationError`` if the asset is missing or GitHub does
    not attest a SHA-256 for it — we never run a script we cannot verify. An
    answer whose members are not the types the lookup reads (``assets`` that is
    not a list, an asset that is not an object, a ``tag_name`` or ``digest``
    that is not text) is :class:`InstallerFetchFailed` with the class ``TypeError``,
    like any other answer that is JSON but not what was asked for.
    """
    tag = release.get("tag_name") or ""
    assets = release.get("assets") or []
    if not isinstance(tag, str) or not isinstance(assets, list):
        raise _fetch_failed(False, TypeError.__name__)  # JSON, an object, but not the shape the lookup reads: named like any other such answer
    version = tag.strip()
    for asset in assets:
        if not isinstance(asset, dict):
            raise _fetch_failed(False, TypeError.__name__)
        if asset.get("name") != INSTALLER_ASSET_NAME:
            continue
        url = asset.get("browser_download_url")
        raw_digest = asset.get("digest") or ""
        if not isinstance(raw_digest, str):
            raise _fetch_failed(False, TypeError.__name__)
        digest = raw_digest.strip().lower()
        if not url or not isinstance(url, str):
            raise InstallerVerificationError("The release lists no download URL for install.sh.")
        if not digest.startswith("sha256:") or len(digest) != len("sha256:") + 64:
            raise InstallerVerificationError(
                "GitHub did not attest a SHA-256 for the official installer in this release; "
                "refusing to run an unverified script. Install Ollama from https://ollama.com/download."
            )
        return url, digest.split(":", 1)[1], version
    raise InstallerVerificationError(
        f"The official {INSTALLER_ASSET_NAME!r} asset was not found in the latest Ollama release."
    )


def resolve_and_verify(get_json: JsonGetter, get_bytes: BytesGetter) -> tuple[bytes, str, str, str]:
    """Fetch the latest release, download the official installer, and verify its
    bytes against GitHub's attested SHA-256.

    Returns ``(script_bytes, version, sha256_hex, source_url)``. Raises
    ``InstallerVerificationError`` on any mismatch. Fetchers are injected so the
    verification logic is unit-testable with no real network.
    """
    release = get_json(GITHUB_LATEST_RELEASE)
    url, attested, version = _attested_installer(release)
    data = get_bytes(url)
    actual = hashlib.sha256(data).hexdigest()
    if actual != attested:
        raise InstallerVerificationError(
            f"Installer checksum mismatch — GitHub attested sha256:{attested}, "
            f"downloaded sha256:{actual}. Refusing to run a tampered or corrupt script."
        )
    return data, version, actual, url


# --------------------------------------------------------------------------- #
#  Staging + running (elevation explicit, never silent)
# --------------------------------------------------------------------------- #

_STAGE_PREFIX = "ollama-install-"


def runtime_dir() -> Path:
    """Where verified installer scripts are staged (under the data dir)."""
    return data_dir() / "runtime"


def stage_installer(data: bytes, sha256_hex: str) -> Path:
    """Write the verified script to a sha-named file under the runtime dir.

    The filename embeds the verified digest so a later run can confirm it is the
    file we verified (and the run guard refuses anything outside this dir)."""
    d = runtime_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{_STAGE_PREFIX}{sha256_hex[:16]}.sh"
    path.write_bytes(data)
    path.chmod(0o700)  # owner-only; the user runs it explicitly
    return path


def manual_command(path: str) -> str:
    """The exact command to run the staged, verified script in a terminal.

    Uses interactive sudo on Linux (the user types their own password in their
    terminal) — the verified-file equivalent of the official `curl … | sh`."""
    quoted = shlex.quote(path)  # a data folder with a space in its name
    if _is_root():
        return f"sh {quoted}"
    return f"sudo sh {quoted}"


#: The programs the official script asks for that a fresh system can lack. Since Ollama ships its Linux build as ``.tar.zst`` the script
#: refuses without ``zstd`` ("This version requires zstd for extraction"), and Debian and its derivatives do not install that by default
#: (field case 2026-12-27, a fresh Parrot OS). Each has one name as a program and as a Debian, Fedora and Arch package.
_SCRIPT_TOOLS = ("curl", "tar", "zstd")

#: The system's own package manager, first found first.
_PACKAGE_MANAGERS = (
    ("apt-get", "{sudo}apt-get update; {sudo}apt-get install {tools}"),
    ("dnf", "{sudo}dnf install {tools}"),
    ("pacman", "{sudo}pacman -S {tools}"),
)


def missing_tools(path: str) -> list[str]:
    """The programs the staged script names and this computer does not have. Read from the script itself, so a release that stops needing
    one stops asking for it; a script that cannot be read reports none (the script then says it itself). Looked for on the app's own PATH: a
    program only sudo's PATH lacks (one from a conda environment) is not named here, and the script then says it itself."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [t for t in _SCRIPT_TOOLS if re.search(rf"\b{t}\b", text) and shutil.which(t) is None]


def missing_tools_fields(path: str) -> dict:
    """``missing_tools`` and the command that installs them (None when the package manager is not one we know). Only shown, never run:
    it changes the system and contacts the distribution's own servers, which is the person's step to take."""
    missing = missing_tools(path)
    command = None
    if missing:
        sudo = "" if _is_root() else "sudo "
        command = next(
            (cmd.format(sudo=sudo, tools=" ".join(missing)) for name, cmd in _PACKAGE_MANAGERS if shutil.which(name)), None
        )
    return {"missing_tools": missing, "missing_tools_command": command}


def _check_online() -> None:
    """Refuse network steps while the kill switch (airplane mode) is engaged.

    An operator-consented EGRESS WINDOW is the one exemption: it lets the local AI
    be installed without starting the collector, which is a materially narrower
    exposure (a few infrastructure hosts, not every source in the catalogue). The
    kill switch itself stays ENGAGED throughout, so every other fetch path in the
    app keeps refusing itself -- see ``src.ingest.egress_window``.
    """
    from src.ingest.egress_window import PURPOSE_AI_INSTALL, egress_permitted

    if not egress_permitted(PURPOSE_AI_INSTALL):
        from src.llm.install_transport import past_deadline_or

        raise InstallerUnavailable(past_deadline_or(
            "Network is OFF (airplane mode): refusing to download the Ollama installer. "
            "Turn airplane mode off, or allow the AI install to go online on its own."
        ))


def prepare_installer(
    get_json: JsonGetter | None = None, get_bytes: BytesGetter | None = None
) -> PreparedInstaller:
    """Download + verify + stage the official installer. Kill-switch gated.

    Raises ``InstallerUnavailable`` under airplane mode or on an unsupported OS,
    and ``InstallerVerificationError`` if the bytes don't match the attestation.
    """
    support = platform_support()
    if not support["scripted"]:
        raise InstallerUnavailable(
            support.get("reason", "No scripted installer for this platform.")
            + f" Download Ollama from {support['download_url']}."
        )
    _check_online()
    # Same reason as run_installer below: this is a synchronous endpoint, not a
    # registered job, so hold the window open across the fetch (slow over Tor).
    from src.ingest.egress_window import hold

    with hold():
        data, version, sha, url = resolve_and_verify(
            get_json or _default_get_json, get_bytes or _default_get_bytes
        )
    path = stage_installer(data, sha)
    return PreparedInstaller(version=version, sha256=sha, path=str(path), source_url=url)


def _validate_staged(path: str) -> Path:
    """Refuse to run anything that isn't a script we staged in the runtime dir."""
    p = Path(path).resolve()
    if (
        p.parent != runtime_dir().resolve()
        or not p.name.startswith(_STAGE_PREFIX)
        or not p.is_file()
    ):
        raise InstallerError(
            "Refusing to run a script outside the verified staging area. Re-run Prepare first."
        )
    return p


def run_installer(path: str) -> Iterator[str]:
    """:func:`_run_installer`, one at a time: a page closed during the download leaves its script running to its end, and a second one
    started beside it would remove the files the first is unpacking."""
    if not _RUNNING.acquire(blocking=False):
        raise InstallerUnavailable(ALREADY_RUNNING_REFUSAL)
    try:
        yield from _run_installer(path)
    finally:
        _RUNNING.release()


def _run_installer(path: str) -> Iterator[str]:
    """Run the staged, verified installer, yielding its output lines.

    Only runs when elevation is available non-interactively (root or
    passwordless ``sudo -n``) so the TTY-less backend can never hang on a
    password prompt; otherwise it raises and the UI shows the manual command.
    The script's own download of the binary egresses over CLEARNET (Q9).
    """
    p = _validate_staged(path)
    if missing_tools(str(p)):
        raise InstallerUnavailable(MISSING_TOOLS_REFUSAL)  # before it starts: the script removes an older Ollama's files, then refuses
    _check_online()
    # R763: the script downloads the binary itself, outside the proxy protected mode routes this app through
    from src.llm.install_transport import (
        install_watch,
        note_for,
        refuse_if_protected,
        register_child,
        unregister_child,
    )

    # R765/R769: taken before the check, so a switch between the two still stops the script; row 1026: going offline stops it too
    watch = install_watch()
    refuse_if_protected(InstallerUnavailable)
    if _is_root():
        cmd = ["sh", str(p)]
    elif can_run_unattended():
        # -n: never prompt. We only reach here when sudo is already authorized.
        cmd = ["sudo", "-n", "sh", str(p)]
    else:
        raise InstallerError(
            "Elevated privileges are required to install Ollama and this app cannot prompt for "
            "a password. Run this in a terminal instead:\n  " + manual_command(path)
        )
    # Hold the egress window open for the whole run. This step is a streaming
    # endpoint, not a registered BackgroundJob, so without an explicit hold the
    # window's idle reap would see "no install job running" and close the window
    # out from under the very install it was opened for. Released by the `with`
    # on exhaustion, on an exception, and on GeneratorExit if the client
    # disconnects -- so it cannot leak the window open either.
    from src.ingest.egress_window import hold

    with hold():
        # The server's environment as it is, less the passphrase (``model_store.child_env``): this child is the install
        # SCRIPT (a short shell that downloads and unpacks the binary and asks the service manager to start the
        # daemon), not an engine, so it keeps the launcher's default malloc-arena cap (R114), which is harmless to a
        # download, but it is a program fetched from the network and has no use for the passphrase. The daemon it
        # installs is started by the service manager with its own environment, and the one this app starts itself
        # takes ``model_store.launch_env``.
        from src.llm.model_store import child_env

        root = cmd[0] == "sh"
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell, verified script
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            env=child_env(),
            # R765: as root the script gets its own process group, so the stop can end the whole tree (the curl and tar it
            # waits on as well as its shell). Not under sudo: a new session drops the terminal a cached sudo ticket is tied to.
            start_new_session=root,
        )
        assert proc.stdout is not None
        # R765: the switch to protected mode terminates this child from its own thread (SIGTERM to the group as root, a bounded
        # wait, SIGKILL). Under sudo the signal may not reach the root-owned curl at all, so this loop also watches for the stop
        # between reads (at most _READ_POLL_S apart, whatever the script prints) and then closes the pipe: curl writes its
        # progress meter into that pipe, and its next write fails and ends it.
        register_child(proc, group=root, kind="ollama-installer")
        stopped = False
        if watch.stop_reason() is not None:
            # Row 1026: the switch landed between the check above and the spawn, before this child was registered for the
            # stop to find; it is ended now rather than at the first read.
            from src.llm.install_transport import _terminate

            _terminate(proc, group=root)
        unpacked = _Unpacked()
        read_out = False  # the loop below ended by itself, not by a page that was closed
        ended_first: int | None = None  # the script's exit code when it had already exited as the stop was seen
        try:
            for line in _lines(proc.stdout.fileno(), lambda: watch.stop_reason() is not None):
                if line is None:
                    stopped = True
                    from src.llm.install_transport import peek_exit

                    ended_first = peek_exit(proc)  # never reaps: a stop signalling the group keeps its group id
                    break
                line = _ANSI.sub("", line)  # the script colours its errors with terminal codes, which a page would show as "[1m[31m"
                unpacked.see(line)
                yield line
            read_out = True
        finally:
            proc.stdout.close()
            # The page was closed in the middle of the download or the unpacking. Said before the wait below too, which can last as long as
            # the rest of the download: until the script ends, what is on the disk may be part of a program.
            cut = not read_out and unpacked.started and not unpacked.done
            from src.llm.install_transport import (
                clear_ollama_install_interrupted,
                mark_ollama_install_interrupted,
            )

            if cut:
                mark_ollama_install_interrupted("failed")
            if stopped and (ended_first is None or (root and ended_first < 0)):
                # Row 1026 (Opus read): a script killed by a signal may leave its group running (curl under it): the group
                # is ended too. One that exited on its own keeps what it started (the Ollama server it may have launched).
                from src.llm.install_transport import _terminate

                _terminate(proc, group=root)
            from src.llm.install_transport import wait_child

            code = wait_child(proc)
            # Row 1026: unregistered only once it has ended, so the offline answer that waits for it cannot come first.
            unregister_child(proc)
            if cut and code == 0:
                clear_ollama_install_interrupted()  # it finished without its reader
            elif cut:
                mark_ollama_install_interrupted("failed")  # again: what it unpacked after the first mark is newer than it
        # A script that exited 0 finished before the switch reached it, and is reported as the finished install it is; one that
        # had already failed on its own (an exit code, not a signal) reports its own failure.
        own_end = ended_first is not None and ended_first >= 0
        reason = watch.stop_reason()
        if code != 0 and not own_end and (stopped or reason is not None):
            # What it unpacked may be cut short, so the binary is not reported as installed until a run finishes (R765).
            # Stopped in a later step, Ollama itself is whole.
            if unpacked.done:
                clear_ollama_install_interrupted()
                raise InstallerStoppedLater(STOPPED_LATER)
            mark_ollama_install_interrupted(reason)
            raise InstallerUnavailable(note_for(reason, installer=True))
        if code == 0 or unpacked.done:
            # Past the unpacking the script calls every step optional, and one of them can still end it with an error (an NVIDIA card on
            # a system NVIDIA does not list), with Ollama installed and running.
            clear_ollama_install_interrupted()
        elif unpacked.started:
            # The download or the unpacking failed on its own: what is on the disk may be part of a program.
            mark_ollama_install_interrupted("failed")
        yield f"__exit__ {code}"


#: The refusal of a run the script would itself refuse. Fixed, so the page shows it in its own language; the panel names the programs.
MISSING_TOOLS_REFUSAL = (
    "The official Ollama installer needs a program this computer does not have, so it was not started. "
    "Prepare the installer again to see which one."
)

#: The refusal of a second run beside one that has not ended. Fixed, for the same reason.
ALREADY_RUNNING_REFUSAL = "The Ollama installer is already running. Wait until it ends, then click Recheck."

#: What a stop says once Ollama was unpacked: the stop's own note says the install may be incomplete, and it is not.
STOPPED_LATER = (
    "Ollama itself is installed. A later, optional step, such as a graphics driver, was stopped because the app went offline, or its "
    "connection settings changed or could not be read."
)

_RUNNING = threading.Lock()  # held for the whole of a run, on whichever thread ends it

#: Terminal colour and style codes, as ``tput`` writes them.
_ANSI = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\([0-9A-Za-z])")


class _Unpacked:
    """Whether the script got as far as unpacking Ollama, read from its own status lines.

    It runs under ``set -e``: after ``>>> Downloading ollama-linux-...`` the next ``>>>`` line is only ever printed once that download was
    unpacked without an error."""

    def __init__(self) -> None:
        self.started = False
        self.done = False

    def see(self, line: str) -> None:
        if not line.startswith(">>> "):
            return
        if self.started:
            self.done = True
        elif line.startswith(">>> Downloading ollama-linux-"):
            self.started = True


#: How often the installer's reader looks for a stop while the script prints nothing (R765).
_READ_POLL_S = 0.5


def _lines(fd: int, stop: Callable[[], bool]) -> Iterator[str | None]:
    """The script's output as text lines (``\\n``, ``\\r\\n`` and a progress meter's bare ``\\r`` all end a line), read with a
    timeout so a silent script still sees the stop. Yields None once ``stop()`` is true, then ends."""
    import selectors

    buf = b""
    with selectors.DefaultSelector() as sel:  # not select.select, which refuses a descriptor past 1023
        sel.register(fd, selectors.EVENT_READ)
        while True:
            if stop():
                yield None
                return
            if not sel.select(_READ_POLL_S):
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk
            # a "\r" that ends the read may be the first half of a "\r\n": it waits for the next read
            held = buf.endswith(b"\r")
            parts = re.split(rb"\r\n|\r|\n", buf[:-1] if held else buf)
            buf = parts.pop() + (b"\r" if held else b"")
            for part in parts:
                if stop():
                    yield None
                    return
                yield part.decode("utf-8", "replace")
    if buf:
        yield buf.removesuffix(b"\r").decode("utf-8", "replace")


# -- real fetchers (through the guarded factory) ----------------------------- #


# These two are the ONLY in-process network calls in the whole Ollama install
# (everything after them happens in the installer's own child process), so they
# are the only sessions that opt into the egress window. Every other
# guarded_session in the app keeps refusing under the kill switch.
def _get_within(url: str, hosts: tuple[str, ...], *, timeout: int, download: bool) -> Any:
    """GET ``url`` on a session held to ``hosts`` (checked on the first request and on every redirect hop), and return the response.

    The one place the two fetchers refuse or fail, and each says so in its own words: a refusal by the host list is
    :class:`InstallerRedirectRefused`, any other failure of the fetch (an HTTP error answer, a dropped connection, a timeout, a redirect
    loop, a ``Location`` on a followed hop that ``requests`` cannot read) is :class:`InstallerFetchFailed` with ``HTTP <status>`` or the exception's class name and
    nothing else. Only those words are logged, and both exceptions are raised OUTSIDE the ``except`` block, so they have neither a cause
    nor a context: the address a failure quotes (the download's is a signed storage URL, signature in the query) cannot ride a traceback
    into a log or a response. A missing transport (``TransportUnavailable``) and the kill switch (``NetworkBlocked``) are neither: each
    is named by its own fixed text and carries no address, so they pass through.
    """
    from src.ingest.egress_window import PURPOSE_AI_INSTALL
    from src.safety.fetcher import (
        FETCH_FAILURES,
        RedirectRefused,
        TransportUnavailable,
        failure_words,
        guarded_session,
        refuse_unlisted_host,
    )

    session = guarded_session(isolation_token=url, egress_purpose=PURPOSE_AI_INSTALL, allowed_hosts=hosts)
    refused = False
    failure: str | None = None
    try:
        # The address is held to the list HERE as well as in the session: ``requests`` rejects one it cannot read (no scheme, ``https:///x``,
        # a port over 65535) before the session's own check runs, with an error whose text quotes the address, and the address is a value the
        # release response chose. Read here, such an address is a refusal like any other.
        refuse_unlisted_host(url, hosts)
        resp = session.get(url, timeout=timeout)
        resp.raise_for_status()
    except RedirectRefused:
        logger.warning(
            "Ollama installer: the %s was refused (%s)",
            "download's address or redirect" if download else "release lookup's redirect",
            RedirectRefused.__name__,
        )
        refused = True
    except TransportUnavailable:
        raise
    except FETCH_FAILURES as exc:
        failure = failure_words(exc)
    if refused:
        raise InstallerRedirectRefused(download=download)
    if failure is not None:
        raise _fetch_failed(download, failure)
    return resp


def _fetch_failed(download: bool, why: str) -> InstallerFetchFailed:
    """Log that one of the two fetches failed, in the words :func:`~src.safety.fetcher.failure_words` allows, and return the exception to
    raise. Built by the caller OUTSIDE its ``except`` block."""
    logger.warning("Ollama installer: the %s failed (%s)", "download" if download else "release lookup", why)
    return InstallerFetchFailed(download=download, why=why)


def _default_get_json(url: str) -> dict:
    from src.safety.fetcher import failure_words

    resp = _get_within(url, GITHUB_API_HOSTS, timeout=30, download=False)
    failure: str | None = None
    body: dict = {}
    try:
        parsed = resp.json()
    except (ValueError, RecursionError) as exc:  # not JSON, or nested past the parser's limit; the class name is all that is kept
        failure = failure_words(exc)
    else:
        if isinstance(parsed, dict):
            body = parsed
        else:  # JSON, but not the object the lookup reads (a list, a string, a number): its type is the class named, as for any failure
            failure = TypeError.__name__
    if failure is not None:
        raise _fetch_failed(False, failure)
    return body


def _default_get_bytes(url: str) -> bytes:
    return _get_within(url, GITHUB_ASSET_HOSTS, timeout=120, download=True).content


def install_status() -> dict:
    """A snapshot for the AI tab: is Ollama present, is a scripted install
    possible, can we run it unattended, and any already-staged installer."""
    support = platform_support()
    staged = None
    try:
        d = runtime_dir()
        if d.is_dir():
            files = list(d.glob(f"{_STAGE_PREFIX}*.sh"))
            if files:
                latest = max(files, key=lambda f: f.stat().st_mtime)  # the names are hashes, so their order says nothing
                staged = {"path": str(latest), "manual_command": manual_command(str(latest)), **missing_tools_fields(str(latest))}
    except OSError:
        staged = None
    return {
        "ollama_present": ollama_present(),
        "platform": support,
        "can_run_unattended": can_run_unattended() if support["scripted"] else False,
        "staged": staged,
    }
