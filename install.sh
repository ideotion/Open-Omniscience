#!/usr/bin/env bash
#
# Open Omniscience installer  --  friendly, menu-driven, re-runnable.
# Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
#
# Goals:
#   * One command to install: clone (via scripts/bootstrap.sh) then this script
#     puts up a simple menu and does the rest.
#   * Pick what you want: the Core (scrape / store / search / export) is always
#     installed; Analysis tools, storage Compression accelerators and Local-LLM
#     tools are optional and can be added later by simply re-running this script
#     -- it is idempotent.
#   * A double-click launcher so non-technical users never need the terminal.
#
# Modes:
#   ./install.sh                 interactive menu (default)
#   ./install.sh --template      Qubes: install system packages in the TemplateVM
#   ./install.sh --appvm         Qubes: non-interactive Core+Analysis+Compression under $HOME
#   ./install.sh --unattended    scripted install driven by env vars (see below)
#   ./install.sh --help
#
# Unattended env vars (also used by CI):
#   OO_COMPONENTS="analysis"       extras to add on top of core (comma-separated)
#   OO_MAKE_LAUNCHER=1             create the desktop launcher (default yes; 0 to skip)
#   OO_AUTOSTART=1                 enable login autostart (opt-in; default off; boots offline)
#   OO_PYTHON=python3.13           interpreter to use
#   OO_SKIP_PIP=1 / OO_SKIP_DB=1   skip the pip install / db init (testing only)
#   OO_USE_LOCK=0                  skip requirements.lock, always floor-resolve live
#                                   (the lock is used automatically when present,
#                                   matches this Python, and covers the requested
#                                   components -- see docs/CONTRIBUTING.md)
#
# Safety: set -euo; never an unconfirmed 'rm -rf'; never a blind 'curl | sh' for
# third-party software without showing the command and asking first.

set -euo pipefail
unset CDPATH   # with CDPATH set, cd prints the folder it chose: SRC_DIR below, and every path read with cd -P, would carry it
# pip sends each host it contacts a login saved for it in ~/.netrc. This installer sends none: a package mirror that needs a login takes
# it from its address in your own pip settings.
export NETRC=/dev/null

APP_NAME="open-omniscience"
PY="${OO_PYTHON:-python3.13}"
# This script installs the checkout it lives in, in place.
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# --------------------------------------------------------------------------- #
# Pretty output (works with or without a TTY)
# --------------------------------------------------------------------------- #
if [ -t 1 ]; then
    BOLD=$'\033[1m'; DIM=$'\033[2m'; RED=$'\033[31m'; GRN=$'\033[32m'
    YLW=$'\033[33m'; BLU=$'\033[36m'; RST=$'\033[0m'
else
    BOLD=""; DIM=""; RED=""; GRN=""; YLW=""; BLU=""; RST=""
fi
say()   { printf '%s\n' "$*"; }
step()  { printf '%s==>%s %s\n' "$BLU$BOLD" "$RST" "$*"; }
ok()    { printf '%s  ok%s %s\n' "$GRN" "$RST" "$*"; }
warn()  { printf '%s  !!%s %s\n' "$YLW" "$RST" "$*"; }
die()   { printf '%sERROR:%s %s\n' "$RED$BOLD" "$RST" "$*" >&2; exit 1; }

# Where to read interactive answers from. Under `curl | bash`, stdin is the
# script itself (a pipe), not the keyboard -- so reading prompts from stdin would
# get EOF/garbage. Prompt from the controlling terminal (/dev/tty) when stdin is a
# pipe but a terminal is attached (stdout is a TTY). With no terminal at all (CI,
# fully non-interactive), fall back to safe defaults instead of blocking.
INTERACTIVE=0
TTY_IN="/dev/stdin"
if [ -t 0 ]; then
    INTERACTIVE=1
elif [ -t 1 ] && [ -r /dev/tty ]; then
    INTERACTIVE=1; TTY_IN="/dev/tty"
fi

# Use whiptail for a real boxed TUI when available AND we have a terminal to drive it.
HAVE_WHIPTAIL=0
if command -v whiptail >/dev/null 2>&1 && [ "$INTERACTIVE" = "1" ]; then HAVE_WHIPTAIL=1; fi
UNATTENDED="${OO_UNATTENDED:-0}"

banner() {
    if [ -f "$SRC_DIR/assets/logo.txt" ]; then
        printf '%s' "$BOLD"; cat "$SRC_DIR/assets/logo.txt"; printf '%s' "$RST"
    fi
    printf '%s        Open Omniscience%s\n' "$BOLD" "$RST"
    printf '%s  Local-first, ethical intelligence platform for investigative journalism%s\n' "$DIM" "$RST"
}

usage() {
    cat <<EOF
Open Omniscience installer

Usage:
  ./install.sh                 Interactive menu (recommended)
  ./install.sh --appvm         Qubes AppVM: Core + Analysis + Compression under \$HOME (no prompts)
  sudo ./install.sh --template Qubes TemplateVM: install system packages (run once)
  ./install.sh --unattended    Scripted install (driven by OO_* env vars)
  ./install.sh --check         Health check (Python, data, db, LLM, launcher)
  ./install.sh --uninstall     Remove the virtualenv and launcher (data kept by default)
  ./install.sh --help

After install, a "${BOLD}Open Omniscience${RST}" launcher appears in your applications
menu (and on your Desktop) -- double-click it to start the app.
EOF
}

# --------------------------------------------------------------------------- #
# Rough download-size estimates (so the user knows what they're in for)
# --------------------------------------------------------------------------- #
# Approximate DOWNLOADED-wheel sizes per component, in MB. Measured from a clean
# Linux / Python 3.13 install on 2026-06 (the real pip download log). These are
# advisory: actual bytes vary by OS / arch / Python, and pip never re-downloads a
# wheel it already has cached. The unpacked on-disk footprint is larger than the
# download. Keep this dated and refresh when the dependency set changes materially.
SIZES_AS_OF="2026-06"
_CORE_MB=55          # always installed (FastAPI, SQLCipher, lxml, crypto, Pillow…)

# component_mb COMPONENT -> echoes an integer MB estimate (0 if unknown).
component_mb() {
    case "$1" in
        core)        echo 55 ;;   # the always-installed spine
        analysis)    echo 90 ;;   # numpy/pandas/scipy/scikit-learn/statsmodels/nltk…
        compression) echo 7  ;;   # zstandard + lz4
        columnar)    echo 25 ;;   # duckdb (the in-memory rollup serve for large-corpus analytics)
        llm)         echo 1  ;;   # python extra only; Ollama + model are separate (see below)
        nlp)         echo 60 ;;   # spaCy wheels (a language model is fetched separately)
        *)           echo 0  ;;
    esac
}

# human_mb MB -> "~X MB" for <1 GB, "~X.X GB" above.
human_mb() {
    local mb="${1:-0}"
    if [ "$mb" -ge 1024 ]; then
        printf '~%d.%d GB' "$((mb / 1024))" "$(((mb % 1024) * 10 / 1024))"
    else
        printf '~%d MB' "$mb"
    fi
}

# extras_total_mb "a,b" -> echoes core + chosen extras, in MB.
extras_total_mb() {
    local total="$_CORE_MB" e
    local -a arr
    IFS=',' read -ra arr <<<"${1:-}"
    for e in ${arr[@]+"${arr[@]}"}; do
        [ -n "$e" ] && total=$((total + $(component_mb "$e")))
    done
    echo "$total"
}

# Print a friendly "here's roughly how much will download" estimate for the
# selected components. Honest about what it does and doesn't cover.
print_download_estimate() {
    local extras="$1" total e
    total="$(extras_total_mb "$extras")"
    local breakdown="core $(human_mb "$_CORE_MB")"
    local -a arr
    IFS=',' read -ra arr <<<"$extras"
    for e in ${arr[@]+"${arr[@]}"}; do
        [ -n "$e" ] && breakdown="$breakdown + $e $(human_mb "$(component_mb "$e")")"
    done
    say ""
    say "  ${BOLD}Estimated download:${RST} $(human_mb "$total") of Python packages"
    say "    ${DIM}$breakdown${RST}"
    say "    ${DIM}Rough, measured $SIZES_AS_OF; varies by OS/arch; already-cached wheels won't re-download.${RST}"
    case ",$extras," in
        *,llm,*) say "    ${DIM}Local LLM: Ollama adds ~1 GB, plus a model (~0.8–2.7 GB), downloaded separately.${RST}" ;;
    esac
}

# --------------------------------------------------------------------------- #
# Component selection
# --------------------------------------------------------------------------- #
# Echoes a comma-separated extras list (may be empty). Core is always installed.
# Sets the global CHOSEN_EXTRAS (a comma-separated extras string, possibly empty).
# IMPORTANT: this function must NOT be called via command substitution -- it prints
# UI (banners/prompts) to stdout/stderr, so capturing its stdout would fold that UI
# into the result. Returning through a global keeps the menu and the value separate.
CHOSEN_EXTRAS=""
choose_components() {
    # Seamless install (maintainer 2026-06-20): NO component menu, NO prompts. Install
    # the sensible default set -- Core (always) + Analysis + Compression + Columnar.
    # Columnar (duckdb) is included by default (field ask 2026-07-02) so the in-memory
    # rollup serve engages AUTOMATICALLY on a large corpus -- without duckdb the windowed
    # analytics can only scan the multi-GB mentions table and freeze. Power users and CI
    # can still override with OO_COMPONENTS="...". Ollama / local-LLM provisioning is
    # never offered here; it lives entirely in the app's Settings -> AI tab.
    CHOSEN_EXTRAS="${OO_COMPONENTS:-analysis,compression,columnar}"
}

# ask_yn "question" default(y/n) -> returns 0 for yes
ask_yn() {
    local q="$1" def="${2:-n}" ans
    # No terminal (unattended or piped with no tty) -> take the default, never block.
    if [ "$UNATTENDED" = "1" ] || [ "$INTERACTIVE" = "0" ]; then [ "$def" = "y" ]; return; fi
    if [ "$HAVE_WHIPTAIL" = "1" ]; then
        if [ "$def" = "y" ]; then whiptail --yesno "$q" 10 70 < "$TTY_IN"; else whiptail --defaultno --yesno "$q" 10 70 < "$TTY_IN"; fi
        return
    fi
    local hint="[y/N]"; [ "$def" = "y" ] && hint="[Y/n]"
    # Read from the controlling terminal: under `curl | bash` stdin is the script.
    read -r -p "  $q $hint " ans < "$TTY_IN" || true
    ans="${ans:-$def}"
    [ "$ans" = "y" ] || [ "$ans" = "Y" ]
}

# --------------------------------------------------------------------------- #
# Build steps
# --------------------------------------------------------------------------- #
ensure_python() {
    command -v "$PY" >/dev/null 2>&1 || die "$PY not found. Install Python 3.13 (on Qubes: 'sudo ./install.sh --template' in the TemplateVM, then reboot)."
    case "$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')" in
        3.13|3.14) ok "Using $("$PY" --version)";;
        *) die "$PY is $("$PY" --version); this project targets Python 3.13+.";;
    esac
}

# Best-effort Tails detection -- only tailors guidance, so a miss just yields the
# generic (still correct) message. Tails is amnesic Debian: sudo needs an
# administration password set at the Welcome Screen, apt runs over Tor, and any apt
# package is lost on reboot unless added to Persistent Storage -> Additional Software.
is_tails() {
    { [ -e /etc/amnesia/version ] || [ -d /etc/amnesia ]; } && return 0
    grep -qiE '^(ID|NAME|PRETTY_NAME)=.*tails|^TAILS_' /etc/os-release 2>/dev/null
}

# Install the apt package that provides the stdlib venv/ensurepip for $PY, so a
# fresh Debian/Ubuntu/Tails box installs seamlessly instead of stopping at the
# cryptic CPython "ensurepip is not available" error. Returns 0 only when ensurepip
# is importable afterwards. Seamless by default; opt out with OO_NO_APT=1. Never
# blocks on a sudo password prompt that nothing can answer (CI / --unattended / no TTY).
try_apt_install_venv() {
    local pkg="$1" sudo=""
    [ "${OO_NO_APT:-0}" = "1" ] && return 1
    command -v apt-get >/dev/null 2>&1 || return 1
    if [ "$(id -u)" -ne 0 ]; then
        command -v sudo >/dev/null 2>&1 || return 1
        # Passwordless sudo -> run apt with `sudo -n` (never prompts). Otherwise a
        # password prompt is only acceptable when a human is at the terminal (an
        # interactive, non-scripted session; sudo reads /dev/tty, fine under
        # `curl | bash`). Everywhere else (CI / --unattended / no TTY) keep `sudo -n`
        # so apt FAILS FAST instead of blocking on a prompt nothing can answer.
        if sudo -n true 2>/dev/null; then
            sudo="sudo -n"
        elif [ "$INTERACTIVE" = "1" ] && [ "$UNATTENDED" != "1" ]; then
            sudo="sudo"
        else
            return 1
        fi
    fi
    step "Installing the missing venv package: $pkg (needs administrator rights)"
    if is_tails; then
        say "  ${DIM}On Tails this needs an administration password (set at the Welcome"
        say "  Screen -- it is off by default) and a Tor connection; apt downloads over Tor.${RST}"
    fi
    # DEBIAN_FRONTEND=noninteractive (via `env`, so it survives sudo's env reset) means a
    # debconf prompt can never hang a tty-less run. A flaky `apt-get update` -- a partial
    # mirror, common on Tails over Tor -- must NOT fail an otherwise-installable package,
    # so it is best-effort; only the install gates success.
    $sudo env DEBIAN_FRONTEND=noninteractive apt-get update >/dev/null 2>&1 || true
    $sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "$pkg" || return 1
    "$PY" -c 'import ensurepip' >/dev/null 2>&1
}

# --------------------------------------------------------------------------- #
# Offline (air-gapped) install support.
# --------------------------------------------------------------------------- #
# OO_OFFLINE_BUNDLE points at a dependency bundle built by
# scripts/build_offline_bundle.sh. When it is set, every package comes from that
# folder and pip's index is disabled, so the install makes no network request at
# all. When it is UNSET -- the normal, connected install -- none of this runs and
# the behaviour below is exactly what it always was.
OFFLINE_BUNDLE="${OO_OFFLINE_BUNDLE:-}"
is_offline() { [ -n "$OFFLINE_BUNDLE" ]; }

# Install pip into a bare venv from the bundle's own wheels. This is what lets an
# air-gapped Debian box work at all: `ensurepip` lives in a separate apt package
# there, and apt would need a network. A wheel is a zip with a runnable pip
# inside, so pip can install itself from one.
_offline_bootstrap_pip() {
    local pip_whl
    pip_whl="$(find "$OFFLINE_BUNDLE/bootstrap" -maxdepth 1 -name 'pip-*.whl' 2>/dev/null | head -1)"
    [ -n "$pip_whl" ] || die "The offline bundle has no pip wheel in bootstrap/ -- rebuild it with scripts/build_offline_bundle.sh."
    "$SRC_DIR/.venv/bin/python" "$pip_whl/pip" install --no-index \
        --find-links "$OFFLINE_BUNDLE/bootstrap" pip setuptools wheel >/dev/null \
        || die "Could not install pip from the offline bundle."
}

create_venv() {
    cd "$SRC_DIR"
    if [ ! -d .venv ]; then
        # On Debian/Ubuntu/Tails the stdlib venv/ensurepip module ships in a SEPARATE
        # apt package. If it is missing, install it AUTOMATICALLY (seamless on Tails),
        # and only fall back to manual guidance when that can't be done here -- never
        # leak the cryptic CPython "ensurepip is not available" error.
        if ! "$PY" -c 'import ensurepip' >/dev/null 2>&1; then
            venv_pkg="python3-venv"
            case "$PY" in *3.13*) venv_pkg="python3.13-venv";; esac
            if is_offline; then
                # No apt, no network: build the venv without ensurepip and put pip in
                # ourselves. `venv --without-pip` never imports ensurepip, so a missing
                # python3-venv package stops mattering.
                step "Creating virtual environment (.venv) with pip from the offline bundle"
                "$PY" -m venv --without-pip .venv || die "Could not create the virtual environment."
                _offline_bootstrap_pip
                ok "Virtual environment ready (offline)"
                # shellcheck disable=SC1091
                . .venv/bin/activate
                return 0
            fi
            if try_apt_install_venv "$venv_pkg"; then
                ok "Installed $venv_pkg"
            else
                tails_note=""
                if is_tails; then
                    tails_note="
    On Tails: set an administration password at the Welcome Screen (it is off by
    default) and connect to Tor, then re-run ./install.sh. Tails is amnesic, so to
    keep $venv_pkg across reboots add it via Persistent Storage -> Additional
    Software. (Tails ships Python 3.11; a versioned package for a separately
    installed Python may not be in the default repositories.)"
                fi
                die "Python's venv module is missing (no ensurepip) and it could not be
    installed automatically. Install it, then re-run ./install.sh:
        sudo apt update && sudo apt install -y $venv_pkg
    On Qubes, install it in the TemplateVM (then reboot the AppVM) so DispVMs and
    AppVMs inherit it -- packages installed in an AppVM/DispVM do not persist.${tails_note}"
            fi
        fi
        step "Creating virtual environment (.venv)"
        "$PY" -m venv .venv
    fi
    # shellcheck disable=SC1091
    . .venv/bin/activate
    ok "Virtual environment ready"
}

# Install everything from the offline bundle. Kept separate from the online path
# below so the connected install is untouched, and because the failure modes are
# different: offline there is no network to blame and no point retrying -- a miss
# means the bundle was built without the component being asked for.
_pip_install_offline() {
    local spec="$1" extras="${2-}"
    say ""
    say "  ${BOLD}Installing from the offline bundle${RST} -- no network is used."
    say "    ${DIM}$OFFLINE_BUNDLE${RST}"
    if [ "${OO_SKIP_PIP:-0}" = "1" ]; then warn "OO_SKIP_PIP=1 -- skipping pip install ($spec)"; return 0; fi
    local pip_tmp="${XDG_CACHE_HOME:-$HOME/.cache}/oo-pip-build"
    mkdir -p "$pip_tmp"
    # Since Python 3.12, `python -m venv` installs pip and NOTHING ELSE -- no
    # setuptools. The editable install below runs with --no-build-isolation (build
    # isolation would try to FETCH a build backend, which is exactly what we cannot
    # do), so the backend has to be here already. The online path gets this from its
    # own "upgrade pip setuptools wheel" step; offline it comes from the bundle.
    step "Preparing the build tools (from the bundle)"
    TMPDIR="$pip_tmp" python -m pip install --no-index \
        --find-links "$OFFLINE_BUNDLE/bootstrap" --upgrade pip setuptools wheel >/dev/null 2>&1 \
        || die "Could not install setuptools/wheel from the bundle's bootstrap/ folder."
    step "Installing the app: $spec"
    # --no-index: never reach for PyPI, even if a network appears mid-install.
    # --no-build-isolation: pip would otherwise try to FETCH a fresh build backend
    #   to build this project; the venv already has setuptools from the bundle.
    if TMPDIR="$pip_tmp" python -m pip install \
            --no-index --no-build-isolation \
            --find-links "$OFFLINE_BUNDLE/wheels" \
            --find-links "$OFFLINE_BUNDLE/bootstrap" \
            -e "$spec"; then
        ok "Python packages installed from the bundle"
        if [ -n "$(python -I "$SRC_DIR/src/cpu_fit.py" --pins 2>/dev/null || true)" ]; then
            warn "This processor is too old for a library in the bundle. The app starts without it, and a few features are slower or missing. Running ./install.sh once with a network installs a version that fits."
        fi
        return 0
    fi
    echo ""
    warn "Could not install from the offline bundle."
    echo "     Nothing was downloaded -- this is not a network problem."
    echo "     The usual cause is a bundle that does not match this machine or this"
    echo "     component selection:"
    echo "       • built for a different CPU architecture (this machine: $(uname -m))"
    echo "       • built for a different Python (this venv: $(python -V 2>&1))"
    echo "       • built without the components being installed here: core${extras:+, $extras}"
    echo "     Rebuild it on the connected machine and copy it across again:"
    echo "         scripts/build_offline_bundle.sh --extras \"$extras\""
    die "Offline installation failed (see above)."
}

# requirements.lock is generated (docs/CONTRIBUTING.md) by `pip-compile --extra=X ...
# --output-file=requirements.lock`, so its own header is the one place that says which
# extras it actually covers -- never hand-maintained, so it can't drift silently out of
# sync with a lock regen. Echoes the covered extras, one per line.
_lock_covered_extras() {
    local lock="$1"
    grep -m1 -- '--output-file=requirements.lock' "$lock" 2>/dev/null \
        | grep -oE -- '--extra[= ][A-Za-z0-9_.-]+' | sed -E 's/--extra[= ]//'
}

# True only when every requested extra is among the ones requirements.lock was
# generated with. A lock covering fewer extras than were asked for must not be used
# for the ones it doesn't have -- that would silently install unpinned versions for
# them while claiming the audited path.
_lock_covers_extras() {
    local extras="$1" lock="$2" w c ok
    local -a covered=() want=()
    while IFS= read -r c; do [ -n "$c" ] && covered+=("$c"); done < <(_lock_covered_extras "$lock")
    IFS=',' read -ra want <<<"$extras"
    for w in ${want[@]+"${want[@]}"}; do
        [ -n "$w" ] || continue
        ok=0
        for c in ${covered[@]+"${covered[@]}"}; do [ "$w" = "$c" ] && ok=1 && break; done
        [ "$ok" = 1 ] || return 1
    done
    return 0
}

# requirements.lock pins exact wheel hashes, which are Python-ABI-specific
# (cp313 != cp314). True only when the running interpreter matches the minor
# version the lock's own "autogenerated by pip-compile with Python X.Y" header
# records -- a mismatch would just fail loudly on --require-hashes, so we skip
# straight to the safe (floor-based) path instead of trying and failing.
_lock_matches_python() {
    local lock="$1" want got
    want="$(grep -m1 -oE 'pip-compile with Python [0-9]+\.[0-9]+' "$lock" 2>/dev/null | grep -oE '[0-9]+\.[0-9]+' || true)"
    [ -n "$want" ] || return 1
    got="$(python -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
    [ "$want" = "$got" ]
}

# The reproducible/release install path docs/CONTRIBUTING.md documents:
# hash-verified, CVE-audited pins from requirements.lock, instead of a live
# floor-based resolve against whatever PyPI serves that day. Declines (returns 1,
# never dies) rather than using the lock when it can't honestly serve this
# install -- pip_install() falls back to the existing floor-based path with a
# loud explanation in every such case.
_pip_install_from_lock() {
    local extras="$1" pip_opts="$2" pip_tmp="$3" lock="$SRC_DIR/requirements.lock"
    [ -f "$lock" ] || return 1
    if ! _lock_matches_python "$lock"; then
        warn "requirements.lock was generated for a different Python minor version than $(python -V 2>&1) -- using the floor-based (pyproject.toml) install instead."
        return 1
    fi
    if ! _lock_covers_extras "$extras" "$lock"; then
        warn "requirements.lock does not cover the requested component(s) '${extras:-core}' -- using the floor-based (pyproject.toml) install instead. (Regenerate the lock with the extras you need: see docs/CONTRIBUTING.md.)"
        return 1
    fi
    step "Installing the audited, hash-verified pin set (requirements.lock)"
    local log; log="$(mktemp "${pip_tmp}/pip-lock-log-XXXXXX" 2>/dev/null || echo "${pip_tmp}/pip-lock.log")"
    if ! TMPDIR="$pip_tmp" python -m pip install $pip_opts --require-hashes -r "$lock" 2>&1 | tee "$log"; then
        rm -f "$log"
        warn "Could not install the hash-verified pin set from requirements.lock (a wheel may be unavailable for this platform, or the pins may need a refresh) -- falling back to the floor-based install."
        return 1
    fi
    # requirements.lock pins THIRD-PARTY dependencies only; it does not (cannot) also
    # install the project package itself. --require-hashes refuses a local/editable
    # requirement outright ("cannot verify hashes ... no single file to hash"), so
    # this has to be a second, unguarded call -- --no-deps keeps it from re-resolving
    # (and potentially drifting away from) the pinned set that was just verified above.
    if ! TMPDIR="$pip_tmp" python -m pip install $pip_opts -e "." --no-deps 2>&1 | tee "$log"; then
        rm -f "$log"
        warn "Installed the hash-verified pin set, but could not install the project package itself from source -- falling back to the floor-based install."
        return 1
    fi
    rm -f "$log"
    ok "Python packages installed (audited pins: requirements.lock)"
    return 0
}

# A LIBRARY BUILT FOR A NEWER PROCESSOR ENDS THE APP WITH EXIT 132 (SIGILL), with no message (2026-12-26: duckdb 2 on a 2012 laptop). pip does
# not know the processor, so src/cpu_fit.py is asked after the packages are in: it names the pin file (one release, hash-verified) of each
# library this processor cannot run, and prints nothing when it can run them all. Never fatal: when a pin cannot be installed the app starts
# without that library (src/cpu_fit.py marks it as not importable).
_fit_libraries_to_processor() {
    local pip_opts="$1" pip_tmp="$2" pin
    while IFS= read -r pin; do
        [ -n "$pin" ] || continue
        step "Installing a version of a library that runs on this older processor ($pin)"
        if TMPDIR="$pip_tmp" python -m pip install $pip_opts --no-deps --require-hashes -r "$SRC_DIR/$pin" </dev/null; then
            ok "Installed the version for this processor"
        else
            warn "Could not install it. The app will start without that library, and a few features will be slower or missing. Re-run ./install.sh to try again."
        fi
    done < <(python -I "$SRC_DIR/src/cpu_fit.py" --pins 2>/dev/null || true)
    return 0
}

pip_install() {
    local extras="$1" spec=".[$extras]"
    [ -n "$extras" ] || spec="."
    # Defense in depth: extras must be a simple comma-separated token list. If
    # anything else slipped in (e.g. captured UI text), fail loudly with a clear
    # message instead of handing pip a malformed '.[...]' spec.
    if [ -n "$extras" ] && ! printf '%s' "$extras" | grep -qE '^[A-Za-z0-9_.,-]+$'; then
        die "Internal error: invalid component spec '$extras'. Please report this."
    fi
    if is_offline; then _pip_install_offline "$spec" "$extras"; return; fi
    # Tell the user roughly how much will download before the long step begins.
    print_download_estimate "$extras"
    if [ "${OO_SKIP_PIP:-0}" = "1" ]; then warn "OO_SKIP_PIP=1 -- skipping pip install ($spec)"; return; fi
    # Resilience for two field-test failures (Qubes disposable VMs especially):
    #  * NETWORK: a flaky link drops DNS mid-resolution; pip's default 15s timeout
    #    then BACKTRACKS through every version and emits a MISLEADING
    #    "ResolutionImpossible / no matching distribution". -> longer timeout + retries.
    #  * DISK: pip unpacks big scientific wheels (scipy/numpy/pandas) in TMPDIR, which
    #    on Qubes is /tmp = a SMALL RAM-backed tmpfs, so it hits "No space left on
    #    device (Errno 28)" even though the private (home) volume has plenty of room.
    #    -> point TMPDIR at the install volume so unpacking has space.
    local pip_opts="--retries 5 --timeout 60"
    local pip_tmp="${XDG_CACHE_HOME:-$HOME/.cache}/oo-pip-build"
    mkdir -p "$pip_tmp"
    TMPDIR="$pip_tmp" python -m pip install $pip_opts --upgrade pip setuptools wheel >/dev/null 2>&1 || true
    # The reproducible/release install path (docs/CONTRIBUTING.md): try
    # requirements.lock first, when it's present and actually covers this install.
    # OO_USE_LOCK=0 opts back into the plain floor-based resolve unconditionally.
    if [ "${OO_USE_LOCK:-1}" != "0" ] && _pip_install_from_lock "$extras" "$pip_opts" "$pip_tmp"; then
        _fit_libraries_to_processor "$pip_opts" "$pip_tmp"
        return 0
    fi
    step "Installing the app: $spec"
    local log; log="$(mktemp "${pip_tmp}/pip-log-XXXXXX" 2>/dev/null || echo "${pip_tmp}/pip.log")"
    local attempt delay=4
    for attempt in 1 2 3; do
        if TMPDIR="$pip_tmp" python -m pip install $pip_opts -e "$spec" 2>&1 | tee "$log"; then
            rm -f "$log"; ok "Python packages installed"
            _fit_libraries_to_processor "$pip_opts" "$pip_tmp"
            return 0
        fi
        # Disk-full will NOT clear by retrying the same install -- diagnose + stop.
        if grep -qiE "No space left on device|Errno 28" "$log" 2>/dev/null; then
            echo ""
            warn "Out of disk space while installing (pip: 'No space left on device')."
            echo "     pip unpacks large packages in a temp dir. On Qubes, /tmp is a small"
            echo "     RAM-backed volume, so this can hit even when your home volume is fine."
            echo "     This installer already points pip's temp at: $pip_tmp"
            echo "     Check what is actually full (look at the 'Avail' column):"
            echo "         df -h /tmp \"$pip_tmp\" \"$SRC_DIR\""
            echo "     Fixes: free space on the FULL volume, or in Qubes increase this VM's"
            echo "       private storage (Qube Settings -> Disk storage), then re-run:"
            echo "         cd \"$SRC_DIR\" && ./install.sh --unattended"
            rm -f "$log"
            die "Python package installation failed: out of disk space (see guidance above)."
        fi
        if [ "$attempt" -lt 3 ]; then
            warn "pip install failed (attempt $attempt/3) -- likely a network hiccup; retrying in ${delay}s..."
            sleep "$delay"; delay=$((delay * 4))
        fi
    done
    rm -f "$log"
    # Persistent NON-disk failure: be HONEST about the most common cause (network)
    # instead of echoing pip's confusing resolver error.
    echo ""
    warn "Could not install the Python packages after 3 attempts."
    echo "     This is almost always a NETWORK problem, not a dependency conflict:"
    echo "       • pip messages like 'Temporary failure in name resolution',"
    echo "         'Read timed out', or 'ResolutionImpossible / no matching distribution'"
    echo "         usually mean the connection dropped mid-download."
    echo "     Try:"
    echo "       1. Check connectivity + DNS:  getent hosts files.pythonhosted.org"
    echo "       2. Re-run the installer -- downloaded wheels are cached, so it resumes:"
    echo "            cd \"$SRC_DIR\" && ./install.sh --unattended"
    die "Python package installation failed (see network guidance above)."
}

init_database() {
    if [ "${OO_SKIP_DB:-0}" = "1" ]; then warn "OO_SKIP_DB=1 -- skipping database init"; return; fi
    step "Preparing the database"
    # Encryption is ON BY DEFAULT (SQLCipher). A FRESH store needs THE user's
    # passphrase choice -- and that choice belongs to the app's first-launch
    # screen IN THE BROWSER (language -> terms & conditions -> passphrase), NOT
    # the installer. So the installer never prompts for a passphrase: it only
    # initialises when the choice is ALREADY made -- an existing store, or an
    # explicit headless env choice (OO_DB_PASSPHRASE / OO_DB_PLAINTEXT). In every
    # other case it DEFERS silently to first launch. Never a prompt here, never a
    # traceback, never a silent default. (Field-tested: a blind init on a fresh
    # encrypted-by-default store would crash; deferral seeds at first unlocked boot.)
    if _try_db_init; then
        _seed_sources
        return 0
    fi
    warn "Database setup deferred to first launch."
    echo "     When the app starts it walks you through a short setup IN YOUR"
    echo "     BROWSER -- choose your language, accept the terms, then create THE"
    echo "     passphrase (encrypted at rest by default; there is NO recovery -- the"
    echo "     app explains before you confirm). Starter sources seed themselves at"
    echo "     that first unlocked start; nothing is lost by deferring."
}

_try_db_init() {
    python -c "from src.database.session import init_db; init_db(); print('  database ready')" 2>/dev/null
}

_seed_sources() {
    step "Seeding curated starter sources (idempotent; nothing is fetched)"
    python scripts/seed_sources.py || warn "seeding skipped; you can add sources in the UI"
}

# --------------------------------------------------------------------------- #
# Local LLM (Ollama): NOT provisioned by the installer (maintainer 2026-06-20).
# Installing Ollama, pulling/removing models and choosing the active model all live
# in the app's Settings -> AI tab. The helper below only makes an ALREADY-installed
# model store readable for in-app backup; it is retained (and pinned by
# tests/test_installer.py) but NOT called by the default install -- the AI tab owns
# provisioning, so the installer never runs a third-party installer or prompts.
# --------------------------------------------------------------------------- #
# Make Ollama's model store readable so the in-app "Back up models" works without
# the user touching systemd (maintainer 2026-06-18: this app targets journalists,
# not people who hand-edit OLLAMA_MODELS). The official Linux installer runs the
# service as the 'ollama' system user, so models land under /usr/share/ollama (that
# user's home, mode 0700) — unreadable by the human user, so the backup silently
# finds nothing. We grant READ-only access to the model blobs (public data, never
# made writable) and traverse rights to the parent dirs, while deliberately LEAVING
# the service's private key (id_ed25519) untouched. Best-effort + non-fatal: on any
# failure Ollama keeps working and the app still shows in-app guidance (PR #354).
# Opt out with OO_OLLAMA_READABLE=0.
configure_ollama_store_access() {
    [ "${OO_OLLAMA_READABLE:-1}" = "0" ] && return 0
    local models="/usr/share/ollama/.ollama/models"
    [ -d "$models" ] || return 0   # only the protected systemd-service store needs this

    step "Making the Ollama model store readable for in-app backup"
    say "  ${DIM}The Ollama service keeps models under /usr/share/ollama (the 'ollama'${RST}"
    say "  ${DIM}user's home, mode 0700), so the app can't read them to back them up.${RST}"
    say "  ${DIM}Granting READ-only access to the model blobs (public data, never made${RST}"
    say "  ${DIM}writable); the service's private key is left untouched.${RST}"

    local SUDO=""
    if [ "$(id -u)" != "0" ]; then
        if command -v sudo >/dev/null 2>&1; then
            SUDO="sudo"
        else
            warn "Need root to adjust permissions; to enable model backup later, run:"
            say  "    chmod a+x /usr/share/ollama /usr/share/ollama/.ollama"
            say  "    chmod -R a+rX $models"
            return 0
        fi
    fi
    # a+x on the parent dirs = traverse only (does NOT expose the private key file,
    # which keeps its own 0600); a+rX on the models tree = read the public blobs.
    if $SUDO chmod a+x /usr/share/ollama /usr/share/ollama/.ollama 2>/dev/null \
       && $SUDO chmod -R a+rX "$models" 2>/dev/null; then
        ok "Ollama models are now readable for in-app backup."
    else
        warn "Couldn't set permissions automatically. To enable model backup, run:"
        say  "    sudo chmod a+x /usr/share/ollama /usr/share/ollama/.ollama"
        say  "    sudo chmod -R a+rX $models"
        say  "  ${DIM}Or relocate the store via OLLAMA_MODELS (Settings → Models explains).${RST}"
    fi
}

# --------------------------------------------------------------------------- #
# Double-click launcher (desktop integration)
# --------------------------------------------------------------------------- #
# A11 (DispVM durability): persist an opt-in OO_DATA_DIR into the launcher env so the corpus
# lives on a bind-mounted/external volume and SURVIVES on a disposable/ephemeral VM (the
# 2026-07-09 field event: a disposable-VM crash vaporized a ~60K-article corpus). Seamless:
# no prompt -- a user runs `OO_DATA_DIR=/mnt/persist/oo ./install.sh`. The path is validated
# (creatable + writable) and recorded 0600 in oo.env, which launch.sh sources on every start.
persist_data_dir() {
    local dd="${OO_DATA_DIR:-}"
    [ -n "$dd" ] || return 0
    case "$dd" in "~/"*) dd="$HOME/${dd#\~/}" ;; esac
    if ! mkdir -p "$dd" 2>/dev/null || [ ! -w "$dd" ]; then
        warn "OO_DATA_DIR='$dd' is not usable (not creatable/writable) — keeping the default data location."
        return 0
    fi
    local abs envf tmp
    abs="$(cd "$dd" && pwd)"
    envf="$SRC_DIR/oo.env"
    tmp="$(mktemp "${SRC_DIR}/.oo-env-XXXXXX" 2>/dev/null || echo "${envf}.tmp")"
    { [ -f "$envf" ] && grep -v '^export OO_DATA_DIR=' "$envf" 2>/dev/null; } > "$tmp" || true
    printf 'export OO_DATA_DIR=%q\n' "$abs" >> "$tmp"
    mv "$tmp" "$envf"
    chmod 600 "$envf" 2>/dev/null || true
    ok "Persistent data location recorded: $abs — the corpus will survive restarts there."
}

make_launcher() {
    # Seamless: create the launcher by default, no prompt (maintainer 2026-06-20).
    # OO_MAKE_LAUNCHER=0 still opts out (tests + power users).
    local want="${OO_MAKE_LAUNCHER:-1}"
    [ "$want" = "1" ] || return 0

    chmod +x "$SRC_DIR/scripts/launch.sh" 2>/dev/null || true

    # ONE launcher, ONE interface (maintainer verdict 2026-06-10) — the
    # experimental "Desk" UI was retired; see docs/DESIGN.md for the history.
    local os; os="$(uname -s)"
    if [ "$os" = "Darwin" ]; then
        # macOS: a double-clickable .command file on the Desktop.
        mkdir -p "$HOME/Desktop"
        local cmd_console="$HOME/Desktop/Open Omniscience.command"
        cat > "$cmd_console" <<EOF
#!/usr/bin/env bash
exec "$SRC_DIR/scripts/launch.sh" console
EOF
        # An Uninstall icon next to the launcher (runs the confirmed --uninstall flow).
        local cmd_uninstall="$HOME/Desktop/Uninstall Open Omniscience.command"
        cat > "$cmd_uninstall" <<EOF
#!/usr/bin/env bash
exec "$SRC_DIR/install.sh" --uninstall
EOF
        chmod +x "$cmd_console" "$cmd_uninstall"
        # Consolidation: remove the Desk launcher from older installs.
        rm -f "$HOME/Desktop/Open Omniscience — Desk.command" 2>/dev/null || true
        ok "Created launchers: 'Open Omniscience' and 'Uninstall Open Omniscience' on your Desktop."
        say "  ${BOLD}To start:${RST} double-click the app icon."
        return 0
    fi

    # Linux: one .desktop entry in the applications menu (+ a copy on the Desktop).
    local apps="$HOME/.local/share/applications"
    mkdir -p "$apps"
    local desk; desk="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
    # PNG renders more reliably than SVG on minimal desktops (notably some Qubes
    # AppVMs); fall back to the SVG source if no PNG is present.
    local icon_console="$SRC_DIR/assets/icon.png";   [ -f "$icon_console" ] || icon_console="$SRC_DIR/assets/icon.svg"

    # $1=basename  $2=Name  $3=Comment  $4=launch variant  $5=icon
    _mk_desktop() {
        local f="$apps/$1.desktop"
        cat > "$f" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=$2
GenericName=Intelligence Platform
Comment=$3
Exec="$SRC_DIR/scripts/launch.sh" $4
Icon=$5
Terminal=true
Categories=Utility;News;Office;
Keywords=news;intelligence;journalism;research;osint;
StartupNotify=false
EOF
        chmod +x "$f"
        if [ -d "$desk" ]; then
            cp "$f" "$desk/$1.desktop"; chmod +x "$desk/$1.desktop"
            gio set "$desk/$1.desktop" metadata::trusted true 2>/dev/null || true
        fi
    }
    _mk_desktop "$APP_NAME" "Open Omniscience" "Local-first intelligence platform for investigative journalism" "console" "$icon_console"
    # Desk was retired entirely: remove its launcher from older installs.
    rm -f "$apps/$APP_NAME-desk.desktop" "$desk/$APP_NAME-desk.desktop" 2>/dev/null || true

    # An "Uninstall" entry alongside the launchers. It runs install.sh --uninstall in a
    # terminal (Terminal=true) so the existing confirmation prompts are shown; it removes
    # the virtualenv + launchers and keeps your data unless you separately confirm.
    local uf="$apps/$APP_NAME-uninstall.desktop"
    cat > "$uf" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Uninstall Open Omniscience
GenericName=Uninstaller
Comment=Remove the Open Omniscience virtualenv and launchers (your data is kept unless you confirm)
Exec="$SRC_DIR/install.sh" --uninstall
Icon=$icon_console
Terminal=true
Categories=Utility;
Keywords=uninstall;remove;
StartupNotify=false
EOF
    chmod +x "$uf"
    if [ -d "$desk" ]; then
        cp "$uf" "$desk/$APP_NAME-uninstall.desktop"; chmod +x "$desk/$APP_NAME-uninstall.desktop"
        gio set "$desk/$APP_NAME-uninstall.desktop" metadata::trusted true 2>/dev/null || true
    fi
    command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$apps" 2>/dev/null || true

    ok "Created the 'Open Omniscience' launcher in your applications menu${desk:+ and on the Desktop}"
    say ""
    say "  ${BOLD}How to start the app:${RST} double-click ${BOLD}Open Omniscience${RST}."
    say "    A terminal window opens, the app starts, and your browser opens to"
    say "    ${BLU}http://127.0.0.1:8000${RST}. Close that window to stop the app."
}

setup_autostart() {
    # OPT-IN ONLY (maintainer 2026-06-21: never add login-autostart silently). The
    # app boots in AIRPLANE mode (zero network) so launching at login is safe; going
    # online still passes the one consent popup inside the app.
    [ "${OO_AUTOSTART:-0}" = "1" ] || return 0

    local os; os="$(uname -s)"
    if [ "$os" = "Darwin" ]; then
        local la="$HOME/Library/LaunchAgents"
        mkdir -p "$la"
        local plist="$la/com.open-omniscience.autostart.plist"
        cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.open-omniscience.autostart</string>
  <key>ProgramArguments</key><array>
    <string>$SRC_DIR/scripts/launch.sh</string><string>console</string>
  </array>
  <key>RunAtLoad</key><true/>
</dict></plist>
EOF
        ok "Enabled login autostart (launches in airplane mode). Remove: rm '$plist'"
        return 0
    fi

    # Linux: an XDG autostart entry (~/.config/autostart). Honoured by GNOME/KDE/etc.
    local ad="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
    mkdir -p "$ad"
    local af="$ad/$APP_NAME.desktop"
    local icon_console="$SRC_DIR/assets/icon.png"; [ -f "$icon_console" ] || icon_console="$SRC_DIR/assets/icon.svg"
    cat > "$af" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=Open Omniscience
Comment=Start Open Omniscience at login (boots offline / airplane mode)
Exec="$SRC_DIR/scripts/launch.sh" console
Icon=$icon_console
Terminal=true
X-GNOME-Autostart-enabled=true
EOF
    chmod +x "$af"
    ok "Enabled login autostart (launches in airplane mode). Remove: rm '$af'"
}

# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
do_install() {
    local extras="$1"
    ensure_python
    create_venv
    pip_install "$extras"
    persist_data_dir   # record an opt-in persistent OO_DATA_DIR before the DB is initialised there
    init_database
    make_launcher
    setup_autostart
    say ""
    ok "${BOLD}Install complete.${RST} App + data live under: $SRC_DIR"
    say "  Re-launch any time from your applications menu, or with:"
    say "    ${DIM}cd '$SRC_DIR' && ./scripts/launch.sh${RST}"
    say "  Add components later by re-running: ${DIM}./install.sh${RST}"
}

# End the install "inside the running app": start the local server and open the
# browser, so the first thing the user sees is the app's own first-launch setup
# (language -> terms -> passphrase). Interactive installs only -- never CI /
# --unattended / --appvm, and never when there is nothing installed to run.
# Opt out with OO_AUTOLAUNCH=0.
maybe_launch() {
    [ "${OO_AUTOLAUNCH:-1}" = "1" ]   || return 0
    [ "$UNATTENDED" = "1" ]           && return 0
    [ "$INTERACTIVE" = "1" ]          || return 0
    [ "${OO_SKIP_PIP:-0}" = "1" ]     && return 0   # nothing was installed (tests)
    [ -x "$SRC_DIR/scripts/launch.sh" ] || return 0
    say ""
    step "Starting Open Omniscience…"
    say "  Your browser opens at ${BLU}http://127.0.0.1:8000${RST} (offline by default)."
    say "  ${DIM}To stop: close that window (or press Ctrl-C).${RST}"
    # Hand off to the launcher (it starts the server, waits for health, opens the
    # browser, and holds the server until the window closes). exec so closing the
    # window cleanly stops the app.
    exec "$SRC_DIR/scripts/launch.sh" console
}

run_interactive() {
    banner
    choose_components            # sets CHOSEN_EXTRAS (does not pollute stdout)
    local extras="$CHOSEN_EXTRAS"
    step "Selected components: core${extras:+, $extras}"
    do_install "$extras"
    maybe_launch
}

# --------------------------------------------------------------------------- #
# Qubes TemplateVM (system packages persist only when installed in the template)
# --------------------------------------------------------------------------- #
install_template() {
    [ "$(id -u)" -eq 0 ] || die "--template must be run as root (sudo) in the TemplateVM."
    command -v apt-get >/dev/null 2>&1 || die "apt-get not found; this targets a Debian TemplateVM."
    step "Installing system packages in the TemplateVM"
    apt-get update
    apt-get install -y \
        python3.13 python3.13-venv python3.13-dev \
        build-essential git sqlite3 ca-certificates curl whiptail
    cat <<EOF

$(ok "TemplateVM step complete.")
Next:
  1. Shut down this TemplateVM.
  2. Reboot the AppVM so the new system packages are visible.
  3. In the AppVM, run:  ./install.sh
EOF
}

# --------------------------------------------------------------------------- #
# Health check -- delegates to `open-omniscience doctor` inside the venv.
# --------------------------------------------------------------------------- #
do_check() {
    cd "$SRC_DIR"
    [ -d .venv ] || die "Not installed yet (no .venv). Run ./install.sh first."
    # shellcheck disable=SC1091
    . .venv/bin/activate
    exec open-omniscience doctor
}

# --------------------------------------------------------------------------- #
# Uninstall -- remove only what we created. Never deletes data without an
# explicit, separate confirmation; never touches the cloned repo itself.
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Bounded removal (row 1305, the row 1289 one-disk rule)
# --------------------------------------------------------------------------- #
# The uninstall removes a folder only on the disk it sits on: an entry on another
# device, a mount point (Linux: /proc/self/mountinfo; elsewhere the device check
# alone), or one whose identity cannot be read is KEPT, and so are the folders
# holding it. A link is removed as a link, never followed. The walk holds each
# folder as its working directory (by inode, in a subshell) and removes names
# relative to it, so a folder swapped for a link after it was checked is never
# entered: the device and inode of "." are compared with the ones read before.
# Everything kept is named, with the reason, at the end.
OO_KEPT_FILE=""
unset CDPATH   # with CDPATH set, cd prints the folder it chose, which would land in every path read with cd -P && pwd -P
if stat -c %d / >/dev/null 2>&1; then OO_STAT_FLAVOUR=gnu; else OO_STAT_FLAVOUR=bsd; fi
_oo_devino() {   # "device:inode" of $1 itself (a link is never followed); fails when unreadable
    local out
    if [ "$OO_STAT_FLAVOUR" = gnu ]; then out="$(stat -c '%d:%i' -- "$1" 2>/dev/null)" || return 1
    else out="$(stat -f '%d:%i' -- "$1" 2>/dev/null)" || return 1; fi
    case "$out" in *[!0-9:]*|"") return 1 ;; *:*) printf '%s' "$out" ;; *) return 1 ;; esac
}
_oo_mounts() {   # the mount points a mountinfo file ($1) lists, one per line, as the kernel escapes them ("/" left out)
    local mi="$1" _a _b _c _d f _rest
    [ -r "$mi" ] || return 0
    while read -r _a _b _c _d f _rest; do   # field 5: space, tab, newline and backslash written as \040 \011 \012 \134
        if [ -n "$f" ] && [ "$f" != "/" ]; then printf '%s\n' "$f"; fi
    done < "$mi"
}
OO_MOUNTS=""
OO_MOUNTINFO=/proc/self/mountinfo   # set here, never taken from the environment (the tests point it at a file after sourcing)
_oo_read_mounts() { OO_MOUNTS="$(_oo_mounts "$OO_MOUNTINFO" 2>/dev/null || true)"; }
_oo_read_mounts
_oo_esc() {   # $2 with a space, tab, newline and backslash escaped: k as the kernel writes mountinfo (\040 \011 \012 \134),
    # d for display (tab \t, newline \n, backslash \\, a space kept). A loop, not ${x//\\/...}: bash 3.2 (macOS) treats
    # backslashes in a pattern replacement differently from bash 5
    local s="$2" out="" c i bs='\' tab=$'\t' nl=$'\n'
    case "$s" in *"$bs"*|*" "*|*"$tab"*|*"$nl"*|*[[:cntrl:]]*) ;; *) printf '%s' "$s"; return 0 ;; esac
    for (( i = 0; i < ${#s}; i++ )); do
        c="${s:i:1}"
        if [ "$c" = "$bs" ]; then
            if [ "$1" = k ]; then out="$out${bs}134"; else out="$out$bs$bs"; fi
        elif [ "$c" = "$tab" ]; then
            if [ "$1" = k ]; then out="$out${bs}011"; else out="$out${bs}t"; fi
        elif [ "$c" = "$nl" ]; then
            if [ "$1" = k ]; then out="$out${bs}012"; else out="$out${bs}n"; fi
        elif [ "$c" = " " ] && [ "$1" = k ]; then
            out="$out${bs}040"
        elif [ "$1" = d ]; then   # for display: a character a terminal could act on is a "?"
            case "$c" in [[:cntrl:]]) out="$out?" ;; *) out="$out$c" ;; esac
        else
            out="$out$c"
        fi
    done
    printf '%s' "$out"
}
_oo_is_mount() {   # $1 (an absolute, resolved path) is a mount point: compared in the kernel's escaped form, never decoded
    local m e
    [ -n "$OO_MOUNTS" ] || return 1
    e="$(_oo_esc k "$1")"
    while IFS= read -r m; do [ "$m" = "$e" ] && return 0; done <<<"$OO_MOUNTS"
    return 1
}
_oo_keep() {   # names $1 as kept, with the reason $2 (a backslash, tab or newline in the name is written as \\, \t or \n)
    local n
    n="$(_oo_esc d "$1")"
    [ -n "$OO_KEPT_FILE" ] && printf '%s\t%s\n' "$2" "$n" >> "$OO_KEPT_FILE"
    return 0
}
_oo_rm_walk() {   # empties the working directory ($1 is its resolved path, $2 the device of the folder removed); 1 if something stayed
    local here="$1" dev="$2" nm q id rc clean=0
    local -a files=()
    if [ ! -r . ] || [ ! -x . ]; then _oo_keep "$here" unenterable; return 1; fi
    for nm in ./* ./.[!.]* ./..?*; do
        [ -e "$nm" ] || [ -L "$nm" ] || continue
        if [ -L "$nm" ] || [ ! -d "$nm" ]; then files+=("$nm"); continue; fi   # a file, or a link (removed as a link)
        q="$here/${nm#./}"
        if ! id="$(_oo_devino "$nm")"; then _oo_keep "$q" unreadable; clean=1; continue; fi
        if [ "${id%%:*}" != "$dev" ]; then _oo_keep "$q" other_device; clean=1; continue; fi
        if _oo_is_mount "$q"; then _oo_keep "$q" mount_point; clean=1; continue; fi
        rc=0
        ( cd -P -- "$nm" 2>/dev/null || exit 3
          [ "$(_oo_devino .)" = "$id" ] || exit 4   # another folder there now than the one checked: never entered
          _oo_rm_walk "$q" "$dev" ) || rc=$?
        case "$rc" in
            0) rmdir -- "$nm" 2>/dev/null || { _oo_keep "$q" could_not_remove; clean=1; } ;;
            3) _oo_keep "$q" unenterable; clean=1 ;;
            4) _oo_keep "$q" changed_since_asked; clean=1 ;;
            *) clean=1 ;;   # what stayed inside is named there
        esac
    done
    if [ "${#files[@]}" -gt 0 ] && ! rm -f -- "${files[@]}" 2>/dev/null; then
        for nm in "${files[@]}"; do
            if [ -e "$nm" ] || [ -L "$nm" ]; then _oo_keep "$here/${nm#./}" could_not_remove; clean=1; fi
        done
    fi
    return $clean
}
# oo_rm_bounded PATH OWN_TOP WANT_ID: removes PATH under the rule above; 0 when it went.
# OWN_TOP=1: PATH is the folder the operator chose to delete (the data folder), whatever disk it is on;
# OWN_TOP=0: PATH itself is kept when it crosses from the folder holding it (a .venv mounted in the app folder).
# WANT_ID: the device:inode read when the removal was offered ("absent": nothing was there; "unreadable": it could not
# be read); another folder under the name now is kept, and so is one whose identity could not be read when asked.
oo_rm_bounded() {
    local p="$1" own_top="${2:-0}" want="${3:-}" id abs parent pid
    _oo_read_mounts   # the mount table as it is now, not as it was before the asks
    if [ -L "$p" ]; then rm -f -- "$p" 2>/dev/null && return 0; _oo_keep "$p" could_not_remove; return 1; fi
    [ -e "$p" ] || return 0
    if [ "$want" = unreadable ]; then _oo_keep "$p" unreadable; return 1; fi
    if [ "$want" = absent ]; then _oo_keep "$p" changed_since_asked; return 1; fi   # not there when asked: put there since
    if ! id="$(_oo_devino "$p")"; then _oo_keep "$p" unreadable; return 1; fi
    if [ -n "$want" ] && [ "$id" != "$want" ]; then _oo_keep "$p" changed_since_asked; return 1; fi
    if [ ! -d "$p" ]; then rm -f -- "$p" 2>/dev/null && return 0; _oo_keep "$p" could_not_remove; return 1; fi
    # a "." after the path, removed again, keeps a name ending in a newline (a command substitution strips trailing newlines)
    if ! abs="$(cd -P -- "$p" 2>/dev/null && pwd -P && printf .)"; then _oo_keep "$p" unenterable; return 1; fi
    abs="${abs%$'\n.'}"
    if [ "$own_top" != 1 ]; then
        parent="${abs%/*}"; [ -n "$parent" ] || parent=/
        if ! pid="$(_oo_devino "$parent")"; then _oo_keep "$p" unreadable; return 1; fi
        if [ "${pid%%:*}" != "${id%%:*}" ]; then _oo_keep "$p" other_device; return 1; fi
        if _oo_is_mount "$abs"; then _oo_keep "$p" mount_point; return 1; fi
    fi
    local rc=0
    ( cd -P -- "$p" 2>/dev/null || exit 3
      [ "$(_oo_devino .)" = "$id" ] || exit 4
      _oo_rm_walk "$abs" "${id%%:*}" ) || rc=$?
    case "$rc" in
        0) if ! rmdir -- "$p" 2>/dev/null; then
               if _oo_is_mount "$abs"; then _oo_keep "$p" mount_point_emptied; else _oo_keep "$p" could_not_remove; fi
           fi ;;
        3) _oo_keep "$p" unenterable ;;
        4) _oo_keep "$p" changed_since_asked ;;
    esac
    [ ! -e "$p" ] && [ ! -L "$p" ]
}
_oo_say_kept() {   # names what the removals kept, and why
    local why path
    [ -n "$OO_KEPT_FILE" ] && [ -s "$OO_KEPT_FILE" ] || return 0
    say ""
    say "  Kept, so that nothing outside this disk or behind a link is touched:"
    while IFS="$(printf '\t')" read -r why path; do
        case "$why" in
            other_device)        say "    • $path  (on another disk)" ;;
            mount_point)         say "    • $path  (a mount point)" ;;
            unreadable)          say "    • $path  (its identity could not be read)" ;;
            unenterable)         say "    • $path  (it could not be opened)" ;;
            changed_since_asked) say "    • $path  (another folder is there now than when you were asked)" ;;
            mount_point_emptied) say "    • $path  (a mount point: what it held on its own disk went, the folder stays)" ;;
            *)                   say "    • $path  (could not be removed)" ;;
        esac
    done < "$OO_KEPT_FILE"
    say "  The folders holding them were kept too. Delete them yourself if they are yours to delete."
}

# Which folder holds the data (rows 1324, 1333), answered by the app's own Python before anything is removed
# (src/safety/script_uninstall_data.py): OO_DATA_STATE own | shared | link | missing | unresolved, OO_DATA_PATH, OO_DATA_WHY, and
# OO_DATA_ALSO, the other places that may hold the app's data. No answer, or half of one, is "unresolved": nothing is deleted.
OO_DATA_STATE=unresolved; OO_DATA_PATH=""; OO_DATA_WHY=""; OO_DATA_ALSO=()
_oo_find_data() {
    local field n=0 ended=0 state="" path="" why=""
    OO_DATA_STATE=unresolved; OO_DATA_PATH=""; OO_DATA_WHY="the app's own Python could not say"; OO_DATA_ALSO=()
    [ -x "$SRC_DIR/.venv/bin/python" ] || return 0
    while IFS= read -r -d '' field; do
        n=$((n + 1))
        case "$n" in
            1) state="$field" ;;
            2) path="$field" ;;
            3) why="$field" ;;
            *) if [ "$field" = end ]; then ended=1; break; fi
               OO_DATA_ALSO[${#OO_DATA_ALSO[@]}]="$field" ;;
        esac
    done < <(cd "$SRC_DIR" && ./.venv/bin/python -m src.safety.script_uninstall_data 2>/dev/null)
    if [ "$ended" != 1 ]; then OO_DATA_ALSO=(); return 0; fi
    case "$state" in own|shared|link|missing|unresolved) ;; *) OO_DATA_ALSO=(); return 0 ;; esac
    if [ "$state" = own ]; then case "$path" in /*) ;; *) state=unresolved ;; esac; fi   # only a full path is ever deleted
    OO_DATA_STATE="$state"; OO_DATA_PATH="$path"; OO_DATA_WHY="$why"
}

_oo_say_data() {   # where the data is and what this script will do about it, in words that claim no deletion
    local p shown
    shown="$(_oo_esc d "$OO_DATA_PATH")"
    case "$OO_DATA_STATE" in
        own)     say "  Your data (database, signing keys, exports) is in: ${BOLD}$shown${RST}"
                 say "  It is ${BOLD}kept${RST} unless you say yes twice when asked at the end." ;;
        shared)  say "  Your data is in ${BOLD}$shown${RST}, which this script never deletes:"
                 say "  $(_oo_esc d "$OO_DATA_WHY")."
                 say "  To remove only the app's files from it, stop here and use the uninstall inside the app, in Secure mode." ;;
        link)    say "  Your data folder ${BOLD}$shown${RST} is a link. The uninstall never follows it:"
                 say "  the folder it points to is kept; delete it yourself if you mean to." ;;
        missing) say "  The data folder ${BOLD}$shown${RST} was not found${OO_DATA_WHY:+ ($(_oo_esc d "$OO_DATA_WHY"))}."
                 say "  Nothing there will be deleted. If it is on a drive that is not connected, your data is still on that drive." ;;
        *)       say "  ${BOLD}Where your data is could not be worked out${RST} ($(_oo_esc d "$OO_DATA_WHY")), so no data will be deleted."
                 if [ "${#OO_DATA_ALSO[@]}" = 0 ]; then
                     if [ -f "$SRC_DIR/oo.env" ]; then
                         say "  A folder chosen for it is named in $SRC_DIR/oo.env (OO_DATA_DIR), if one was chosen:"
                         LC_ALL=C grep 'OO_DATA_DIR' "$SRC_DIR/oo.env" 2>/dev/null | LC_ALL=C tr -d '\000-\010\013-\037\177' | sed 's/^/    /' || true
                     fi
                     if [ -e "$SRC_DIR/data" ]; then OO_DATA_ALSO[0]="$SRC_DIR/data"; fi
                 fi ;;
    esac
    if [ "${#OO_DATA_ALSO[@]}" -gt 0 ]; then
        say "  These places may also hold data of the app. They are not deleted:"
        for p in "${OO_DATA_ALSO[@]}"; do say "    • $(_oo_esc d "$p")"; done
    fi
}

# Row 1506: a library or data folder placed by hand inside the .venv would go with it. OO_VENV_DATA names the first one found: a place
# _oo_find_data named, or a library file by its name, so that it is found also when the app's Python could not answer.
OO_VENV_DATA=""
_oo_data_in_venv() {
    local v p d
    OO_VENV_DATA=""
    [ -d "$SRC_DIR/.venv" ] && [ ! -L "$SRC_DIR/.venv" ] || return 1
    v="$(cd -P -- "$SRC_DIR/.venv" 2>/dev/null && pwd -P)" || return 1
    for p in "$OO_DATA_PATH" ${OO_DATA_ALSO[@]+"${OO_DATA_ALSO[@]}"}; do
        [ -n "$p" ] && [ -e "$p" ] || continue
        d="$p"; [ -d "$d" ] || d="$(dirname -- "$d")"
        d="$(cd -P -- "$d" 2>/dev/null && pwd -P)" || continue
        case "$d/" in "$v"/*) OO_VENV_DATA="$p"; return 0 ;; esac
    done
    p="$(find "$v" \( -name open_omniscience.db -o -name custody_ed25519.pem -o -name analytics.duckdb \) 2>/dev/null | head -n 1 || true)"
    if [ -n "$p" ]; then OO_VENV_DATA="$p"; return 0; fi
    # A setting that names a place in a .venv is enough to keep it, whatever the library is called and whatever was answered above.
    case "${OO_DATA_DIR:-}${DATABASE_URL:-}${OO_COLUMNAR_DIR:-}" in
        *.venv*) OO_VENV_DATA="the place named in this terminal's own settings (OO_DATA_DIR, DATABASE_URL or OO_COLUMNAR_DIR)"; return 0 ;;
    esac
    LC_ALL=C grep '^[^#]*\.venv' "$SRC_DIR/oo.env" >/dev/null 2>&1 || return 1
    OO_VENV_DATA="the place named in $SRC_DIR/oo.env"
}

do_uninstall() {
    banner
    step "Uninstalling Open Omniscience"

    OO_KEPT_FILE="$(mktemp "${TMPDIR:-/tmp}/oo-uninstall-kept.XXXXXX" 2>/dev/null)" || OO_KEPT_FILE=""

    # Which folder holds the data, and which folder that is now (its identity), before the venv goes and before the first question.
    local data_dir="" data_id=""
    _oo_find_data
    if [ "$OO_DATA_STATE" = own ]; then data_dir="$OO_DATA_PATH"; data_id="$(_oo_devino "$data_dir" || true)"; fi

    # Collect launcher files that exist (Console + Desk, apps menu + Desktop + macOS).
    local desk; desk="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
    local apps="$HOME/.local/share/applications/$APP_NAME.desktop"
    local apps_desk="$HOME/.local/share/applications/$APP_NAME-desk.desktop"
    local desk_file="$desk/$APP_NAME.desktop"
    local desk_file_desk="$desk/$APP_NAME-desk.desktop"
    local mac_file="$HOME/Desktop/Open Omniscience.command"
    local mac_file_desk="$HOME/Desktop/Open Omniscience — Desk.command"
    local apps_uninstall="$HOME/.local/share/applications/$APP_NAME-uninstall.desktop"
    local desk_file_uninstall="$desk/$APP_NAME-uninstall.desktop"
    local mac_file_uninstall="$HOME/Desktop/Uninstall Open Omniscience.command"
    local autostart_file="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/$APP_NAME.desktop"
    local mac_autostart="$HOME/Library/LaunchAgents/com.open-omniscience.autostart.plist"

    say ""
    say "  The following will be ${BOLD}removed${RST}:"
    local venv_id="absent"
    if [ -L "$SRC_DIR/.venv" ]; then say "    • virtualenv link (the link only, never what it points to):  $SRC_DIR/.venv"; venv_id="link"
    elif _oo_data_in_venv; then venv_id="data"
    elif [ -d "$SRC_DIR/.venv" ]; then say "    • virtualenv:  $SRC_DIR/.venv"; venv_id="$(_oo_devino "$SRC_DIR/.venv" || echo unreadable)"; fi
    [ -f "$apps" ]               && say "    • launcher:    $apps"
    [ -f "$apps_desk" ]          && say "    • launcher:    $apps_desk"
    [ -f "$apps_uninstall" ]     && say "    • launcher:    $apps_uninstall"
    [ -f "$desk_file" ]          && say "    • launcher:    $desk_file"
    [ -f "$desk_file_desk" ]     && say "    • launcher:    $desk_file_desk"
    [ -f "$desk_file_uninstall" ] && say "    • launcher:    $desk_file_uninstall"
    [ -f "$mac_file" ]           && say "    • launcher:    $mac_file"
    [ -f "$mac_file_desk" ]      && say "    • launcher:    $mac_file_desk"
    [ -f "$mac_file_uninstall" ] && say "    • launcher:    $mac_file_uninstall"
    [ -f "$autostart_file" ]     && say "    • autostart:   $autostart_file"
    [ -f "$mac_autostart" ]      && say "    • autostart:   $mac_autostart"
    say "  The app folder ($SRC_DIR) is ${BOLD}kept${RST}."
    if [ "$venv_id" = data ]; then
        say "  The virtualenv ($SRC_DIR/.venv) is ${BOLD}kept${RST}: data of the app is inside it:"
        say "    • $(_oo_esc d "$OO_VENV_DATA")"
    fi
    say "  Nothing on another disk, no mount point and nothing a link points to is removed: those are kept and named."
    say ""
    _oo_say_data
    say ""

    # OO_ASSUME_YES=1 confirms the venv/launcher removal non-interactively (for
    # scripted uninstalls). It deliberately does NOT auto-confirm data deletion
    # below -- destroying data always requires a real, interactive yes.
    local what="the virtualenv and launcher"
    if [ "$venv_id" = data ]; then what="the launcher"; fi
    if [ "${OO_ASSUME_YES:-0}" != "1" ] && ! ask_yn "Proceed with removing $what?" n; then
        warn "Aborted; nothing was removed."
        return 0
    fi

    rm -f "$apps" "$apps_desk" "$apps_uninstall" \
          "$desk_file" "$desk_file_desk" "$desk_file_uninstall" \
          "$mac_file" "$mac_file_desk" "$mac_file_uninstall" \
          "$autostart_file" "$mac_autostart"
    command -v update-desktop-database >/dev/null 2>&1 && \
        update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
    if [ "$venv_id" != absent ] && [ "$venv_id" != data ]; then say "  Removing the virtualenv (this can take a minute)..."; fi
    if [ "$venv_id" = data ]; then
        ok "Removed the launcher."
        warn "The virtualenv was kept, because data of the app was inside it. When that data is moved or deleted, and no line of oo.env names a place in it any more, run this again to remove it."
    elif oo_rm_bounded "$SRC_DIR/.venv" 0 "$venv_id"; then
        ok "Removed virtualenv and launcher."
    else
        ok "Removed the launcher."
        warn "The virtualenv was not removed whole: what was kept is listed below."
    fi

    # Data is precious -- ask separately, defaulting to keep. Asked only for a folder that is the app's own (rows 1324, 1333).
    if [ "$OO_DATA_STATE" = own ] && [ -d "$data_dir" ] && [ ! -L "$data_dir" ]; then
        local shown; shown="$(_oo_esc d "$data_dir")"
        say ""
        say "  Your data (database, signing keys, exports) lives at:"
        say "    ${BOLD}$shown${RST}"
        if ask_yn "Also DELETE this data directory? This cannot be undone." n; then
            if ask_yn "Are you sure? Permanently delete $shown ?" n; then
                if [ -z "$data_id" ]; then
                    _oo_keep "$data_dir" unreadable
                    warn "Kept data directory: its identity could not be read."
                elif oo_rm_bounded "$data_dir" 1 "$data_id"; then
                    ok "Deleted data directory: $shown"
                else
                    warn "The data directory was not deleted whole: what was kept is listed below."
                fi
            else
                warn "Kept data directory."
            fi
        else
            warn "Kept data directory ($shown)."
        fi
    else
        warn "No data was deleted. See above for where it is."
    fi

    _oo_say_kept
    [ -n "$OO_KEPT_FILE" ] && rm -f -- "$OO_KEPT_FILE"
    say ""
    ok "${BOLD}Uninstall complete.${RST}"
    say "  The app folder itself was not looked into or removed: $SRC_DIR"
    say "  To remove it, check first that nothing in it is yours or is a disk mounted there"
    say "  (a plain ${DIM}rm -rf${RST} goes into those; on Linux ${DIM}rm -rf --one-file-system${RST} stops at them)."
}

main() {
    case "${1:-}" in
        ""|--menu|--interactive) run_interactive ;;
        --template)              install_template ;;
        --appvm)                 OO_UNATTENDED=1 OO_COMPONENTS="analysis,compression,columnar" OO_MAKE_LAUNCHER="${OO_MAKE_LAUNCHER:-1}" \
                                 UNATTENDED=1 do_install "analysis,compression,columnar" ;;
        --unattended)            UNATTENDED=1; do_install "${OO_COMPONENTS-analysis,compression,columnar}" ;;
        --check|--doctor)        do_check ;;
        --uninstall)             do_uninstall ;;
        -h|--help)               usage ;;
        *)                       usage; die "unknown option: $1" ;;
    esac
}

main "$@"
