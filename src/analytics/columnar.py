"""
Derived columnar read-model engine (DuckDB) — bring-up + encryption gate.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Data-architecture build Slice 4, PR-1 (engine bring-up). This is the optional DuckDB
accelerator behind the A1 read-model seam (``src/analytics/readmodel.py``). It is a
**disposable, rebuildable cache** — the encrypted SQLCipher store is ALWAYS the source
of truth; a missing / cold / unavailable columnar store means the seam serves the live
SQLite query (slower, never wrong). PR-1 establishes the engine + the encryption gate +
the offline guarantee; the endpoint port (reading aggregations from here) is PR-2/3.

Three hard rules, all enforced in code (maintainer ruling 2026-06-19):

1. **Encrypted under the SAME passphrase, or in-memory — never plaintext on disk.**
   The persisted file at ``data_dir()/analytics.duckdb`` is opened with DuckDB's AES
   ``ENCRYPTION_KEY`` stretched from the ONE corpus passphrase and the store's own salt (no
   second secret for the user to manage — :func:`_derive_key`; the salt is the sidecar
   ``analytics.duckdb.kdf``), passed to ``ATTACH`` as a bound parameter and never written into the
   statement's text (:func:`_attach_persisted`). A persisted file is
   used ONLY after :func:`encryption_gate` empirically proves it is really encrypted. If
   a SECURE crypto backend is not available offline (see below), the engine falls back
   to **DuckDB in-memory** and writes NO file — never a plaintext derived store.

2. **Fully offline.** Opened with extension autoload/autoinstall DISABLED and external
   access OFF, so opening the engine makes zero network calls (the airplane socket guard
   is the net beneath this; here we simply never reach for the network).

3. **No fabricated security.** DuckDB's built-in mbedtls crypto is documented by DuckDB
   itself as "NOT securely encrypted"; we NEVER trust it for the derived store
   (:func:`secure_crypto_available` requires the OpenSSL/httpfs backend). Trusting the
   unsafe backend would be exactly the lock-screen-over-plaintext theatre the project
   forbids — so when only the unsafe backend exists, we go in-memory instead.

EMPIRICAL FINDING (recorded for the persistence decision): the stock ``duckdb`` PyPI
wheel does NOT bundle the OpenSSL crypto (``httpfs``) extension, and DuckDB autoloads it
from its network extension repository — which rule 2 forbids. So out of the box the
SECURE persisted store is unavailable offline and the engine runs IN-MEMORY. Enabling a
persisted encrypted store offline needs a per-OS ``httpfs`` extension bundled locally
(a packaging decision); the code is ready for it the moment ``secure_crypto_available()``
returns True. ``OO_COLUMNAR_DIR`` overrides the store directory; ``OO_COLUMNAR=0`` forces
the engine off (always live query).

VERIFY-FIRST OUTCOME — keyword-engine P2.4, tested on **DuckDB 1.5.4** (2026-06-25): the
hypothesis that DuckDB >=1.4 WRITES an authenticated-AES-256-GCM encrypted store NATIVELY
(without httpfs) is **REFUTED**. Writing an encrypted store still REQUIRES loading
``httpfs`` (OpenSSL): DuckDB 1.5.4 refuses the write with "DuckDB currently has a
read-only crypto module loaded. Please ensure httpfs is loaded using `LOAD httpfs` ... To
write an encrypted database ... that is NOT securely encrypted, one can use SET
force_mbedtls_unsafe = 'true'." The only no-httpfs write path is that explicitly-UNSAFE
mbedtls — exactly the fabricated-security the project forbids. So ``secure_crypto_available``
stays gated on httpfs; the gate is NOT relaxed; the engine stays IN-MEMORY until the per-OS
httpfs binaries are bundled (operational/packaging, networked machine). Separately, the
1.5.x ``enable_external_access=False`` in :func:`_offline_config` also blocks a FILE attach
outright — a second reason the persisted file path is unavailable under the strict offline
config; both are moot while httpfs is the gating blocker.

OFFLINE LOADER (S3.1 / D1, docs/design/PERSISTED_DUCKDB_HTTPFS.md): when a per-OS/arch
static-OpenSSL ``httpfs`` binary is bundled under ``src/analytics/duckdb_ext/`` AND matches
its SHA-256 pin in ``configs/external_artifacts.yml`` (the ``duckdb-httpfs-extension``
entry), the engine LOADs it BY ABSOLUTE PATH -- autoload/autoinstall OFF,
``allow_unsigned_extensions`` set in the CONNECT config (a startup-only setting), and the
persisted path uses :func:`_persisted_config` (external file access ON so the ATTACH works;
the network is closed by autoload-off + the airplane socket guard, NOT by
``enable_external_access``). No pin / missing file / SHA-256 mismatch / wrong version ->
stay in-memory (never load an unverified binary, never a network autoload). The pin table
ships EMPTY, so ``secure_crypto_available()`` stays False until the maintainer's networked
build lands the binaries + their real sha256 (never fabricated).

CANONICAL-BASENAME LOAD (fixes the columnar CI lane): DuckDB derives an extension's C init
symbol (``<name>_init``) from the LOADed file's BASENAME up to the FIRST dot
(``FileSystem::ExtractBaseName`` splits the filename on ``.`` and takes ``[0]``). Our bundled
binary is named ``httpfs-<plat>-v<major>.<minor>.<patch>.duckdb_extension``, so LOADing it
directly makes DuckDB derive ``httpfs-<plat>-v<major>`` and look for a nonexistent
``httpfs-<plat>-v<major>_init`` symbol -> the LOAD fails and the persisted store silently
degrades to in-memory (the real-httpfs round-trip CI lane's red). So the loader keeps the
descriptive, SHA-pinned bundled name on disk but presents the already-VERIFIED bytes to
``LOAD`` under the canonical basename ``httpfs.duckdb_extension`` (a per-process temp copy;
:func:`_canonical_httpfs_path`), so DuckDB derives ``httpfs`` and resolves the real
``httpfs_init``. The SHA-256 pin / version coupling / traversal guard are unchanged — they
run on the REAL bundled file (:func:`_verified_httpfs_path`) before the canonical copy.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure, passphrase_bytes, record_text

_LOG = logging.getLogger(__name__)

# The last exception secure_crypto_available() caught while trying to LOAD the verified
# httpfs offline — surfaced (audit BUG-1) instead of being swallowed by a bare except, so a
# red CI lane / an operator can SEE why the persisted encrypted store fell back to in-memory
# instead of a silent False. None = last check succeeded or the earlier gates returned first.
_LAST_CRYPTO_ERROR: str | None = None

# A unique token written into a probe store to PROVE the file is encrypted (the gate).
_SENTINEL = "OO_COLUMNAR_ENC_SENTINEL_b7f3"
_STORE_FILENAME = "analytics.duckdb"


def duckdb_available() -> bool:
    """True if the optional ``duckdb`` dependency is importable (else: live query)."""
    try:
        import duckdb  # noqa: F401

        return True
    except Exception:  # noqa: BLE001 - any import failure means "not available"
        return False


def budget_snapshot() -> dict:
    """What a rollup build is sized from, read ONCE when it starts (R147): DuckDB's limit and threads, the machine's
    total RAM they were derived from, and when they were read. ``budget()`` can move UP while the app runs (R731), and
    the snapshot is the build's own state: the build never asks the budget again, so a budget that moves mid-build
    cannot cut one build's shards from two different limits; the next build reads the new one."""
    from datetime import UTC, datetime

    from src.config.memory_budget import budget

    b = budget()
    return {
        "duckdb_limit_mb": float(b["duckdb_memory_limit_mb"]),
        "duckdb_threads": int(b["duckdb_threads"]),
        "total_mb": b.get("total_ram_mb"),
        "read_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
    }


def _offline_config(spill=None, snapshot: dict | None = None) -> dict:
    """DuckDB config that guarantees no network on open: extension autoload/autoinstall
    DISABLED and external access OFF. The columnar engine is local-first by construction.

    ``spill`` is where DuckDB may offload blocks once it reaches its memory limit: a path names the
    directory, and ``""`` or ``None`` turns offloading OFF, so a build that outgrows its limit fails
    with an out-of-memory error rather than writing derived data to disk. ``None`` used to leave
    DuckDB's own default, ``.tmp`` in the process's WORKING directory, where the spilled blocks are
    plaintext whatever the corpus's encryption (measured on DuckDB 1.4.0 and 2.0.0: a sort past the
    limit wrote the rows' text into ``./.tmp``). A caller that wants offload names a folder it owns
    and removes (``rollup_serve._spill_setting``, which declines one for an encrypted corpus).
    """
    # S1.1: memory_limit and threads were set NOWHERE, so DuckDB used its documented
    # default of 80% of system RAM and one thread per core — a promise a laptop cannot
    # keep while the app, the browser and the desktop are also resident, and on the
    # 2-core field machine a thread count that competes with the collector for exactly
    # the cores it needs. Bounded at EVERY size, not only on small machines.
    snap = snapshot or budget_snapshot()
    cfg = {
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "enable_external_access": False,
        "memory_limit": f"{int(snap['duckdb_limit_mb'])}MB",
        "threads": int(snap["duckdb_threads"]),
    }
    cfg["temp_directory"] = "" if spill is None else str(spill)
    return cfg


def _persisted_config(spill=None, snapshot: dict | None = None) -> dict:
    """DuckDB config for the PERSISTED encrypted store path (D1).

    Extension autoload/autoinstall stay OFF (httpfs is LOADed from the verified local binary
    by ABSOLUTE PATH -- never fetched over the network), and ``allow_unsigned_extensions`` is
    set HERE, in the connect config, because it is a startup-only setting (a post-connect
    ``SET`` raises: "Cannot change allow_unsigned_extensions setting while database is
    running"). Our bundled build is unsigned-by-us; the SHA-256 pin (not DuckDB's signature)
    is the trust anchor. ``enable_external_access`` is NOT disabled here -- a file ATTACH
    needs filesystem access (empirically, ``enable_external_access=False`` raises a Permission
    Error on ATTACH). The offline guarantee for this path is (a) autoload OFF so no extension
    is ever fetched, (b) the absolute-path LOAD, and (c) the process-wide airplane socket
    guard beneath -- not the external-access flag. The in-memory path keeps the stricter
    :func:`_offline_config` (it never touches a file).

    ``temp_file_encryption`` is ON: DuckDB encrypts what it spills for the ATTACHED encrypted store's own
    blocks, but not for anything held in the connection's in-memory or temporary catalog (a ``TEMP TABLE``
    such as the refresh's ``_new_meta``, an intermediate), which it otherwise spilled into ``./.tmp`` as
    plaintext beside a store that is encrypted (measured on DuckDB 1.4.0 and 2.0.0; off by default on
    both). With it on, every spilled block is written under an ephemeral key.

    The budget's ``memory_limit`` and ``threads`` bound it as they bound the in-memory store (S1.1): left unset,
    DuckDB took 80% of the machine's RAM and one thread per core (open-on-main row 48). ``spill`` is the offload
    folder, as for :func:`_offline_config`: a folder the caller owns and removes
    (``rollup_serve._persisted_spill_setting``), or ``None`` for no offload at all, never DuckDB's default ``.tmp``
    in the working directory."""
    snap = snapshot or budget_snapshot()
    return {
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "allow_unsigned_extensions": True,
        "temp_file_encryption": True,
        "memory_limit": f"{int(snap['duckdb_limit_mb'])}MB",
        "threads": int(snap["duckdb_threads"]),
        "temp_directory": "" if spill is None else str(spill),
    }


# The cache's key is stretched from the passphrase the way SQLCipher stretches the corpus's: PBKDF2-HMAC-SHA512 with
# 256,000 rounds, which is SQLCipher 4's OWN default count (``tests/test_columnar_key_derivation.py`` reads it back from a
# live connection). The number is the point: the same passphrase opens both files, so a cache file keyed any more cheaply
# than the corpus is the cheapest offline attack on the one passphrase that opens everything (it was one SHA-256).
_KDF_VERSION = 2
_KDF_NAME = "pbkdf2-hmac-sha512"
_KDF_ITERATIONS = 256_000
_KDF_KEY_BYTES = 32  # 256 bits: the key's size is what an exhaustive search of the cache's key has to cover
_KDF_SALT_BYTES = 16  # 128 bits: what stops one precomputed table of derived keys from opening every install's cache
_KDF_SIDECAR_SUFFIX = ".kdf"
# Serialises "read the store's sidecar, or reset the store and write a new one", so two threads opening a fresh store
# cannot each write a salt and leave a file under one key with a sidecar naming the other.
_SIDECAR_LOCK = threading.Lock()


def _derive_key(passphrase: str, salt: bytes) -> str:
    """A DuckDB ENCRYPTION_KEY stretched from the ONE corpus passphrase and this store's own salt.

    NOT a second key surface: there is no second secret for the user to manage — the
    derived store rides the same passphrase as the canonical SQLCipher store. A hex
    digest avoids any SQL-literal-escaping hazard in the ``ENCRYPTION_KEY`` clause. The
    store is a disposable cache; this protects the same at-rest threat model, at the same
    work factor as the corpus (see the constants above).
    """
    return hashlib.pbkdf2_hmac(
        "sha512", passphrase_bytes(passphrase), salt, _KDF_ITERATIONS, dklen=_KDF_KEY_BYTES
    ).hex()


def _kdf_sidecar_path(store: Path) -> Path:
    return store.with_name(store.name + _KDF_SIDECAR_SUFFIX)


def _read_kdf_salt(sidecar: Path) -> bytes | None:
    """The salt a store's sidecar records, or None when the sidecar is absent or is not a v2 record of THIS derivation
    (a different version, KDF or round count, a salt of another length, or text that does not parse)."""
    try:
        record = json.loads(sidecar.read_text(encoding="utf-8"))
        salt = bytes.fromhex(record["salt"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if (
        record.get("v") != _KDF_VERSION
        or record.get("kdf") != _KDF_NAME
        or record.get("iterations") != _KDF_ITERATIONS
        or len(salt) != _KDF_SALT_BYTES
    ):
        return None
    return salt


def _write_kdf_sidecar(sidecar: Path, salt: bytes) -> None:
    """Write the sidecar atomically (a sibling temp, fsynced, then ``os.replace``) and readable by its owner alone where
    the system has file modes. The salt is not a secret; a half-written record is the thing to avoid."""
    record = {"v": _KDF_VERSION, "kdf": _KDF_NAME, "iterations": _KDF_ITERATIONS, "salt": salt.hex()}
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    tmp.unlink(missing_ok=True)  # a leftover of a crashed write must not keep its own mode
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "w", encoding="utf-8") as fh:
            json.dump(record, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, sidecar)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _store_salt(path: Path) -> bytes:
    """The salt this store's key is derived from; a store without a valid one is reset and given a new salt.

    A persisted file whose sidecar is absent or is not a valid v2 record cannot be opened: its key is not derivable (an
    older build keyed it with one unsalted SHA-256, and a lost sidecar loses the salt). The store is a DISPOSABLE cache,
    so it is removed and rebuilt under a fresh salt, never migrated (the canonical SQLCipher store is the truth). The
    store goes before the new sidecar is written, so a crash between the two leaves no store and no sidecar, which is a
    fresh start, and never a store under a salt that is gone."""
    sidecar = _kdf_sidecar_path(path)
    with _SIDECAR_LOCK:
        salt = _read_kdf_salt(sidecar)
        if salt is not None:
            return salt
        for stale in (path, path.with_name(path.name + ".wal")):
            stale.unlink(missing_ok=True)
        salt = os.urandom(_KDF_SALT_BYTES)
        _write_kdf_sidecar(sidecar, salt)
        return salt


# --------------------------------------------------------------------------- #
# D1 -- the offline bundled-httpfs loader (verify-before-LOAD).
# docs/design/PERSISTED_DUCKDB_HTTPFS.md. The stock duckdb wheel would autoload httpfs over
# the network (forbidden). To enable a PERSISTED encrypted store OFFLINE we bundle a per-OS/
# arch static-OpenSSL httpfs binary under ``_ext_dir()`` and LOAD it BY ABSOLUTE PATH after
# verifying its SHA-256 against the registry pin. No pin / missing file / mismatch -> stay
# in-memory. Ships EMPTY + flagged: the binaries + their real sha256 are the maintainer's
# networked build step, so ``secure_crypto_available()`` stays False here until they land.


def _ext_dir() -> Path:
    """Directory holding the bundled per-OS httpfs extension binaries.
    ``OO_COLUMNAR_EXT_DIR`` overrides it (tests point it at a fixture dir)."""
    override = os.getenv("OO_COLUMNAR_EXT_DIR")
    return Path(override) if override else Path(__file__).parent / "duckdb_ext"


def _duckdb_minor() -> str | None:
    """The installed DuckDB ``major.minor`` (the extension version MUST couple to it)."""
    try:
        import duckdb

        return ".".join(str(duckdb.__version__).split(".")[:2])
    except Exception:  # noqa: BLE001 - optional extra
        return None


def _platform_arch() -> str | None:
    """The registry platform key for THIS machine, or None if unsupported. Mirrors the
    ``duckdb-httpfs-extension`` ``binaries`` keys: ``linux_amd64`` / ``linux_arm64`` /
    ``osx_amd64`` / ``osx_arm64`` / ``windows_amd64``."""
    import platform
    import sys

    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64",
            "arm64": "arm64"}.get(platform.machine().lower())
    if arch is None:
        return None
    if sys.platform.startswith("linux"):
        return f"linux_{arch}"
    if sys.platform == "darwin":
        return f"osx_{arch}"
    if sys.platform.startswith("win"):
        return "windows_amd64" if arch == "amd64" else None
    return None


def _httpfs_pins() -> dict:
    """Per-platform bundled-httpfs pins from the registry (network-free):
    ``{platform: {"version", "sha256", "file"}}``. EMPTY when unbundled (the loader then
    stays in-memory). Any read failure -> ``{}`` (safe: no unverified load)."""
    try:
        from src.maintenance.registry import load_registry

        for a in load_registry():
            if a.get("id") == "duckdb-httpfs-extension":
                return {k: v for k, v in (a.get("binaries") or {}).items()
                        if isinstance(v, dict)}
    except Exception:  # noqa: BLE001 - registry unreadable -> treat as unbundled
        pass
    return {}


def _verified_httpfs() -> tuple[str, str] | None:
    """``(absolute_path, sha256_hexdigest)`` of the bundled httpfs extension for THIS platform,
    ONLY if it exists, its SHA-256 matches the registry pin, and the pinned version couples to
    the installed DuckDB minor. None otherwise (missing / blank pin / mismatch / wrong version)
    -> the caller stays in-memory. NEVER returns an unverified binary; NEVER a network autoload.
    The verified digest is returned so the canonical-copy loader can key + re-verify on it."""
    plat = _platform_arch()
    minor = _duckdb_minor()
    if not plat or not minor:
        return None
    pin = _httpfs_pins().get(plat) or {}
    want_sha = str(pin.get("sha256") or "").strip().lower()
    want_ver = str(pin.get("version") or "").strip()
    if not want_sha or not want_ver:
        return None  # unbundled / blank pin -> stay in-memory (safe to ship pre-binaries)
    # Version coupling: the bundled httpfs minor MUST equal the installed DuckDB minor
    # (an httpfs built for 1.4.x must never load into 1.5.x).
    if ".".join(want_ver.lstrip("v").split(".")[:2]) != minor:
        _LOG.warning("bundled httpfs version %s != duckdb %s; refusing (in-memory)",
                     want_ver, minor)
        return None
    fname = (str(pin.get("file") or "").strip()
             or f"httpfs-{plat}-v{want_ver.lstrip('v')}.duckdb_extension")
    # Defense-in-depth (the ZETA traversal discipline): the extension file must be a plain
    # basename inside _ext_dir() -- never an absolute path or a '..' escape, even from the
    # (trusted) registry (pathlib silently discards the left side when joined with an
    # absolute path).
    if fname in ("", ".", "..") or fname != Path(fname).name:
        _LOG.warning("bundled httpfs 'file' is not a plain basename (%r) -- refusing", fname)
        return None
    path = _ext_dir() / fname
    if not path.exists() or not path.is_file():
        return None  # pin present but the binary is not bundled -> in-memory
    got = hashlib.sha256(path.read_bytes()).hexdigest()
    if got != want_sha:
        _LOG.warning("bundled httpfs sha256 mismatch for %s -- refusing to load (in-memory)",
                     path.name)
        return None
    return str(path.resolve()), got


def _verified_httpfs_path() -> str | None:
    """Absolute path to the verified bundled httpfs for THIS platform, or None (see
    :func:`_verified_httpfs`). The gate used by ``secure_crypto_available``/``secure_crypto_reason``."""
    v = _verified_httpfs()
    return v[0] if v is not None else None


# DuckDB derives an extension's C init symbol (``<name>_init``) from the LOADed file's
# BASENAME up to the FIRST dot (``FileSystem::ExtractBaseName`` splits on ``.``, takes [0]).
# The bundled binary carries a descriptive, version-dotted name, so LOADing it directly would
# make DuckDB look for a bogus ``httpfs-<plat>-v<major>_init`` symbol. We therefore present the
# already-verified bytes to LOAD under this canonical basename so DuckDB derives ``httpfs`` and
# resolves the real ``httpfs_init``.
_CANONICAL_HTTPFS_BASENAME = "httpfs.duckdb_extension"
# (verified_sha256, canonical_temp_path, temp_dir): keyed on the VERIFIED digest (NOT the source
# path) so a re-pin to different bytes at the same path invalidates the cache; the copy is
# re-hashed against this digest on every hand-out so the actually-LOADed artifact -- not just the
# source proxy -- is verified before every LOAD.
_canonical_httpfs_cache: tuple[str, str, str] | None = None
_canonical_httpfs_lock = threading.Lock()


def _discard_canonical_copy_locked() -> None:
    """Drop the cached canonical copy and best-effort remove its temp dir (caller holds the lock;
    ``ignore_errors`` so a copy still mmap'd by a live connection on Windows is simply left)."""
    global _canonical_httpfs_cache
    old = _canonical_httpfs_cache
    _canonical_httpfs_cache = None
    if old is not None:
        shutil.rmtree(old[2], ignore_errors=True)


@atexit.register
def _cleanup_canonical_copy() -> None:
    """Remove the single live canonical-copy temp dir at interpreter exit (registered once)."""
    with _canonical_httpfs_lock:
        _discard_canonical_copy_locked()


def _canonical_httpfs_path() -> str | None:
    """Present the VERIFIED bundled httpfs binary to ``LOAD`` under the canonical basename
    ``httpfs.duckdb_extension`` so DuckDB derives the correct ``httpfs`` extension name (and
    its real ``httpfs_init`` symbol) from the filename.

    All the trust work — the SHA-256 registry pin, the DuckDB version coupling, and the
    traversal guard — is done on the REAL bundled file by :func:`_verified_httpfs`. This function
    copies those already-verified bytes into a private per-process temp dir under the canonical
    name (the descriptive ``httpfs-<plat>-v<ver>.duckdb_extension`` name, which DuckDB would
    truncate at the first version dot into a bogus init symbol, stays on disk). VERIFY-BEFORE-LOAD
    holds for the ACTUALLY-LOADED artifact on EVERY call, not just the source proxy: the cache is
    keyed on the verified digest (so a re-pin to different bytes at the same path re-copies) AND
    the cached copy is re-hashed against that digest before reuse (so an in-place tamper /
    corruption of the temp copy is caught and the stale copy is never served). One copy per
    verified binary; the temp dir is removed on invalidation and at interpreter exit. Returns None
    when no verified binary is bundled -- the caller stays in-memory; never a plaintext store,
    never a network autoload."""
    global _canonical_httpfs_cache
    verified = _verified_httpfs()  # (path, sha256): SHA pin + version couple + traversal guard
    if verified is None:
        return None
    src, sha = verified
    with _canonical_httpfs_lock:
        cache = _canonical_httpfs_cache
        if (cache is not None and cache[0] == sha and Path(cache[1]).exists()
                and hashlib.sha256(Path(cache[1]).read_bytes()).hexdigest() == sha):
            return cache[1]  # the LOADed artifact still matches the pin -> reuse the copy
        _discard_canonical_copy_locked()  # miss / re-pin / corrupt copy -> re-make from source
        tmp_dir = tempfile.mkdtemp(prefix="oo-duckdb-httpfs-")
        canon_path = str(Path(tmp_dir) / _CANONICAL_HTTPFS_BASENAME)
        shutil.copyfile(src, canon_path)  # a faithful byte copy of the just-verified binary
        _canonical_httpfs_cache = (sha, canon_path, tmp_dir)
        return canon_path


def _persisted_connection(spill=None, snapshot: dict | None = None):
    """A DuckDB connection with the VERIFIED bundled httpfs LOADed by absolute path (the
    secure OpenSSL crypto backend), using :func:`_persisted_config`. Raises if no verified
    binary is bundled -- the caller falls back to the in-memory store. Network-free by
    construction (autoload OFF + absolute-path LOAD).

    The LOAD path is the canonical-basename copy (:func:`_canonical_httpfs_path`), NOT the
    descriptive bundled filename, so DuckDB derives the ``httpfs`` extension name (and its real
    ``httpfs_init`` symbol) instead of mangling the version-dotted name."""
    import duckdb

    ext = _canonical_httpfs_path()  # verified bytes presented under 'httpfs.duckdb_extension'
    if ext is None:
        raise RuntimeError("no verified bundled httpfs extension (persisted store unavailable)")
    con = duckdb.connect(config=_persisted_config(spill, snapshot))
    con.execute("LOAD '" + ext.replace("'", "''") + "'")
    return con


def secure_crypto_available() -> bool:
    """True ONLY if a SECURE crypto backend (OpenSSL via ``httpfs``) can be loaded OFFLINE
    from a VERIFIED bundled binary. DuckDB's built-in mbedtls is "NOT securely encrypted"
    and is never trusted for the derived store; DuckDB's own network autoload is forbidden.
    So this is True only when a per-OS ``httpfs`` binary is bundled under ``_ext_dir()`` AND
    matches its registry SHA-256 pin AND actually LOADs by absolute path. When False the
    engine runs in-memory (no plaintext file is ever written). The pin table ships EMPTY, so
    this stays False until the maintainer's networked build lands the binaries (never a
    fabricated checksum). Pure check; opens and closes a throwaway connection.
    """
    if not duckdb_available() or os.getenv("OO_COLUMNAR") == "0":
        return False
    if _verified_httpfs_path() is None:
        return False  # no verified bundled binary -> never a network autoload -> in-memory
    global _LAST_CRYPTO_ERROR
    try:
        con = _persisted_connection()  # LOADs the verified httpfs by absolute path
        con.close()
        _LAST_CRYPTO_ERROR = None
        return True
    except Exception as exc:  # noqa: BLE001 - not loadable offline -> not available
        # SURFACE the cause (audit BUG-1) — never swallow it silently. The persisted store
        # still degrades to in-memory (behaviour unchanged); but now a red CI lane / an
        # operator can see WHY via the WARNING log; secure_crypto_reason() holds the same cause but no surface calls it yet.
        _LAST_CRYPTO_ERROR = record_text(exc, typed=True)
        log_failure(_LOG, "secure_crypto_available: the verified httpfs did not LOAD offline (persisted store -> in-memory)", exc, level=logging.WARNING)
        return False


def secure_crypto_reason() -> str | None:
    """Why :func:`secure_crypto_available` is False — or ``None`` when it is True.

    A read-only diagnostic that reports the FIRST failing gate (no duckdb / ``OO_COLUMNAR=0`` /
    no verified bundled binary) or, if all gates passed but the LOAD raised, the captured
    exception (``_LAST_CRYPTO_ERROR``). This is the audit BUG-1 fix: the cause the bare
    ``except`` used to hide is now inspectable — the columnar CI lane's failure shows WHY
    instead of a silent False, and the operator can diagnose a bundled-binary problem without
    reading logs. Never fabricates; ``None`` means "secure crypto is available (or not yet
    checked, in which case call secure_crypto_available() first)"."""
    if not duckdb_available():
        from src import cpu_fit

        if "duckdb" in cpu_fit.BLOCKED:
            return cpu_fit.sentence("duckdb", *cpu_fit.BLOCKED["duckdb"])
        return "duckdb is not installed (the [columnar] extra)"
    if os.getenv("OO_COLUMNAR") == "0":
        return "OO_COLUMNAR=0 (columnar disabled by environment)"
    if _verified_httpfs_path() is None:
        return (
            "no verified bundled httpfs binary under the extension dir "
            "(the registry pin ships blank, or the on-disk binary's sha256 does not match "
            "the pin) -> stays in-memory, never a network autoload"
        )
    # all gates pass: the outcome depends on whether the LOAD raised the last time it ran.
    return _LAST_CRYPTO_ERROR


def _sql_text(value: str) -> str:
    """``value`` as a SQL string literal: in single quotes, each quote inside it doubled. A data directory can hold an
    apostrophe (``/home/o'brien``), and an unescaped one ends the literal early, so the statement does not parse."""
    return "'" + value.replace("'", "''") + "'"


def encryption_gate(path: str | Path) -> bool:
    """Empirically PROVE a persisted DuckDB store is really encrypted (Slice 4 gate).

    The three checks the acceptance criteria require, run on a throwaway file at
    ``path``: (a) the sentinel is ABSENT from the raw file bytes, (b) opening WITHOUT the
    key FAILS, (c) opening WITH the key returns the sentinel. Returns True only if all
    three hold; cleans up the probe file. Any DuckDB error -> False (degrade loudly to
    in-memory, never assume encryption).

    The probe's key is a RANDOM one made for the call: what the gate proves is that the ENGINE encrypts, which holds
    whatever key it is given, and a probe keyed from the passphrase would put a derivation (and a text that could carry
    its result) into a check that has no use for either. It attaches the way the real store does (the key bound as a
    parameter, the path escaped by :func:`_sql_text`), so that what the gate proves is the statement the store uses.
    """
    if not duckdb_available():
        return False

    p = Path(path)
    encryption_key = secrets.token_hex(_KDF_KEY_BYTES)
    try:
        if p.exists():
            p.unlink()
        con = _persisted_connection()  # verified httpfs LOADed (encrypted ATTACH needs it)
        try:
            con.execute(f"ATTACH {_sql_text(p.as_posix())} AS g (ENCRYPTION_KEY ?)", [encryption_key])
            con.execute("CREATE TABLE g.probe (s VARCHAR)")
            con.execute("INSERT INTO g.probe VALUES (?)", [_SENTINEL])
            con.execute("CHECKPOINT g")
        finally:
            con.close()
        # (a) sentinel must NOT appear in the raw bytes
        if _SENTINEL.encode("utf-8") in p.read_bytes():
            return False
        # (b) opening without the key must FAIL (httpfs loaded, so the failure is no-KEY,
        #     not no-crypto -- a meaningful encryption proof)
        try:
            c2 = _persisted_connection()
            c2.execute(f"ATTACH {_sql_text(p.as_posix())} AS x")
            c2.execute("SELECT * FROM x.probe").fetchall()
            c2.close()
            return False  # opened without a key -> NOT encrypted
        except Exception:  # noqa: BLE001 - expected: encrypted store rejects no-key open
            pass
        # (c) opening with the key must return the sentinel
        c3 = _persisted_connection()
        try:
            c3.execute(f"ATTACH {_sql_text(p.as_posix())} AS y (ENCRYPTION_KEY ?)", [encryption_key])
            got = c3.execute("SELECT s FROM y.probe").fetchone()
        finally:
            c3.close()
        return bool(got and got[0] == _SENTINEL)
    except Exception as exc:  # noqa: BLE001
        # The record is written with the probe's key and the passphrases the process holds taken out of it: an engine's error
        # can quote the statement it was given, and the log is carried by the debug bundle (``exc_info=`` writes it as it was).
        log_failure(
            _LOG, "columnar encryption gate raised; treating as unavailable", exc, encryption_key, level=logging.WARNING
        )
        return False
    finally:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _store_dir() -> Path:
    from src.paths import data_dir, from_start

    override = os.getenv("OO_COLUMNAR_DIR")
    if override:
        return from_start(Path(override))

    return Path(data_dir())


def status(passphrase: str | None = None) -> dict:
    """Honest disclosure of the engine's mode WITHOUT opening a real store.

    ``mode`` is one of: ``unavailable`` (duckdb absent / disabled), ``persisted``
    (a secure encrypted file is usable), or ``memory`` (in-memory fallback — secure
    persisted encryption is not available offline). Never claims encryption it cannot
    prove. ``as_of`` is set by the caller when it (re)builds the store, not here.
    """
    if not duckdb_available() or os.getenv("OO_COLUMNAR") == "0":
        return {"available": False, "mode": "unavailable", "encrypted": False,
                "secure_crypto": False}
    secure = bool(passphrase) and secure_crypto_available()
    return {
        "available": True,
        "mode": "persisted" if secure else "memory",
        "encrypted": secure,
        "secure_crypto": secure_crypto_available(),
    }


@dataclass(frozen=True)
class OpenedStore:
    """What :func:`open_store` opened, REPORTED BY THE OPENER and never inferred from the connection (a persisted DuckDB connection and an
    in-memory one look the same to a caller).

    ``kind`` is ``"persisted"`` (the encrypted file), ``"memory"`` (an in-memory store) or ``"off"`` (the engine is unavailable: ``con`` is None).
    ``fallback_reason`` is set only when a persisted store WAS asked for (a passphrase was given) and a memory store was handed back instead: a
    CODE, never an exception's text (``"no-secure-backend"``, ``"encryption-gate-failed"``, ``"persisted-open-failed"``). A deliberate in-memory
    request (no passphrase) has no fallback reason."""

    con: Any
    kind: str
    fallback_reason: str | None = None


def connect(passphrase: str | None = None, *, spill=None, snapshot: dict | None = None):
    """The connection :func:`open_store` opened, or ``None`` when the engine is unavailable. Callers that must know WHICH store they got (a
    persisted open can fall back to memory) call :func:`open_store`."""
    return open_store(passphrase, spill=spill, snapshot=snapshot).con


def open_store(
    passphrase: str | None = None, *, spill=None, persisted_spill=None, snapshot: dict | None = None
) -> OpenedStore:
    """Open the derived columnar engine — a persisted ENCRYPTED store when that is
    securely possible offline, else an in-memory store. NEVER a plaintext file on disk.

    Returns an :class:`OpenedStore`: ``kind`` says which store ``con`` is (``persisted``,
    ``memory`` or ``off``, the last with ``con`` None when duckdb is absent / ``OO_COLUMNAR=0``
    so the caller falls back to the live query), and ``fallback_reason`` is a code when a
    persisted store was asked for and an in-memory one was opened instead. The returned
    connection's working schema lives in the attached encrypted database ``oo`` when
    persisted, or the default in-memory catalog when not.

    COMPATIBILITY: the store is DISPOSABLE. A persisted file written by an incompatible
    DuckDB (the on-disk format is version-bound) or an older read-model schema is detected
    via its format marker and REBUILT, and ANY open failure (corrupt / unreadable file)
    deletes the file and falls back to in-memory — never a crash, because the canonical
    SQLCipher store is always the source of truth.

    ``spill`` applies to the in-memory store only; see :func:`_offline_config`. ``persisted_spill`` applies to the
    persisted store only (see :func:`_persisted_config`), and an in-memory store handed back in its place never
    inherits it: that folder is chosen for a store whose offload is encrypted. ``snapshot`` (see
    :func:`budget_snapshot`) is the build's own reading of the budget, for either store; none reads it afresh.
    """
    if not duckdb_available() or os.getenv("OO_COLUMNAR") == "0":
        return OpenedStore(None, "off")
    import duckdb

    fallback: str | None = None

    # Persisted-encrypted ONLY when a SECURE backend is available AND the gate proves it.
    secure = bool(passphrase) and secure_crypto_available()
    if passphrase and not secure:
        fallback = "no-secure-backend"
    if passphrase and secure:
        store_dir = _store_dir()
        path = store_dir / _STORE_FILENAME
        encryption_key = ""  # derived below; named so that a failure's text is scrubbed of it as well as of the passphrase
        attached = None  # the persisted connection once attached: a failure after that point must close it, not leave it holding the file
        try:
            store_dir.mkdir(parents=True, exist_ok=True)
            # Prove encryption on a throwaway probe before trusting the real file.
            if encryption_gate(store_dir / ".oo_columnar_probe.duckdb"):
                encryption_key = _derive_key(passphrase, _store_salt(path))
                con = attached = _attach_persisted(path, encryption_key, persisted_spill, snapshot)
                marker = read_store_meta(con)
                if marker is None:
                    ensure_store_meta(con)  # a fresh store: adopt the current marker
                elif not marker_compatible(marker):
                    # Incompatible DuckDB format / read-model schema -> drop + rebuild
                    # (the store is a disposable cache; the canonical store is the truth).
                    con.close()
                    attached = None
                    path.unlink(missing_ok=True)
                    con = attached = _attach_persisted(path, encryption_key, persisted_spill, snapshot)
                    ensure_store_meta(con)
                    _LOG.info("columnar engine: rebuilt persisted store (was %s)", marker)
                _LOG.info("columnar engine: persisted encrypted store at %s", path)
                return OpenedStore(con, "persisted")
            fallback = "encryption-gate-failed"
            _LOG.warning("columnar engine: encryption gate failed; using in-memory store")
        except Exception as exc:  # noqa: BLE001 - any failure -> drop the disposable file, in-memory
            fallback = "persisted-open-failed"
            if attached is not None:
                with contextlib.suppress(Exception):  # closing what failed to open must not hide why it failed, and the unlink below needs the handle gone
                    attached.close()
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            # The engine quotes a window of a statement it cannot parse, and the key is not in the statement (it is bound,
            # see _attach_persisted); this is the net beneath that, for any other text the engine makes: the record is
            # written with the passphrase and the key taken out of the failure's line and of its traceback.
            log_failure(
                _LOG, "columnar engine: persisted open failed; in-memory", exc, passphrase, encryption_key,
                level=logging.WARNING,
            )

    # In-memory fallback — rebuilt lazily on use; writes NO file (never plaintext).
    con = duckdb.connect(database=":memory:", config=_offline_config(spill, snapshot))
    ensure_store_meta(con)
    _LOG.info("columnar engine: in-memory store (no secure persisted encryption offline)")
    return OpenedStore(con, "memory", fallback)


def _attach_persisted(path, encryption_key, spill=None, snapshot: dict | None = None):
    """Open a persisted encrypted DuckDB store with the VERIFIED secure backend loaded (the
    absolute-path httpfs LOAD via :func:`_persisted_connection`), then ATTACH the encrypted
    file under the passphrase-derived key (:func:`_derive_key`, given as ``encryption_key``) with the default
    authenticated GCM cipher (NEVER a CTR downgrade).

    The key is a BOUND PARAMETER, never part of the statement's text. When the engine cannot parse a statement it
    quotes a window of it in the error (measured, DuckDB 1.4.4 and 1.5.5: a path holding an apostrophe ended the
    literal early, and for a short path the error quoted the first 16 to 24 characters of the key written after it),
    and a key that is not in the text cannot be quoted: the logs scrub exact matches, which a half-quoted key is not.
    The path is escaped by :func:`_sql_text`, since the path is the one part of the statement that is not ours.

    WHAT A BOUND KEY DOES AND DOES NOT ESCAPE (measured on DuckDB 1.5.5 with its software backend, and measured again
    on the version the ``columnar`` CI lane installs by ``tests/test_columnar_key_derivation.py``): a lowercase-hex
    ``str``, which is all :func:`_derive_key` returns, is not quoted by the errors of an ATTACH that fails (a directory,
    a file that is not a database, a store under another key). A ``str`` with a character outside ASCII or a backslash
    fails the engine's STRING-to-BLOB cast, and that error quotes the WHOLE key as it is; a ``bytes`` key is quoted by
    the Binder error in hexadecimal escapes and an ``int`` in digits, which no scrub of a ``str`` would find. So the key
    stays a lowercase-hex ``str``, the failure's record takes it out by name beside the passphrase, and nothing holds it
    for the nets that read what the process holds."""
    con = _persisted_connection(spill, snapshot)  # verified httpfs LOADed; _persisted_config (file access on)
    attached = False
    try:
        con.execute(f"ATTACH {_sql_text(path.as_posix())} AS oo (ENCRYPTION_KEY ?)", [encryption_key])
        con.execute("USE oo")
        attached = True
    finally:  # no handler, so nothing caught is re-raised: the failure leaves exactly as the engine raised it
        if not attached:
            with contextlib.suppress(Exception):  # a connection that failed to attach must not be left holding the file (or the memory) it opened
                con.close()
    return con


# Bump when the columnar read-model TABLE SHAPES change (forces a disposable rebuild).
STORE_SCHEMA_VERSION = 1


def store_format_marker() -> str:
    """A self-describing marker of what can READ this store: the DuckDB major.minor (the
    on-disk format is bound to it) + our read-model schema rev. A persisted store whose
    marker differs is treated as INCOMPATIBLE and rebuilt — never migrated, never crashed
    on (it is a disposable projection of the canonical store)."""
    v = "?"
    try:
        import duckdb

        v = ".".join(str(duckdb.__version__).split(".")[:2])  # major.minor
    except Exception:  # noqa: BLE001
        pass
    return f"duckdb-{v}/schema-{STORE_SCHEMA_VERSION}"


def ensure_store_meta(con) -> None:
    """Stamp the format marker into the store (idempotent)."""
    con.execute("CREATE TABLE IF NOT EXISTS oo_meta (k VARCHAR PRIMARY KEY, v VARCHAR)")
    con.execute("DELETE FROM oo_meta WHERE k = 'format'")
    con.execute("INSERT INTO oo_meta VALUES ('format', ?)", [store_format_marker()])


def read_store_meta(con) -> str | None:
    """The store's recorded format marker, or None if unmarked (a fresh store)."""
    try:
        row = con.execute("SELECT v FROM oo_meta WHERE k = 'format'").fetchone()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - no oo_meta table yet (fresh/legacy store)
        return None


def marker_compatible(marker: str | None) -> bool:
    """True iff a stored marker matches the current reader (same DuckDB major.minor +
    schema rev). ``None`` (unmarked/fresh) is NOT 'incompatible' — the caller adopts it."""
    return marker == store_format_marker()


# --------------------------------------------------------------------------- #
# Read-model maintenance (Slice 4 PR-2 foundation).
#
# The derived read-model the heavy whole-corpus aggregations will read from. PR-2
# builds the maintenance + a first BYTE-IDENTICAL projection (the keyword counters); the
# perf win lands when the store is PERSISTED (a maintained store survives restarts), so
# the hot endpoints are NOT wired to it yet (offline it is in-memory = a per-process
# rebuild = no gain over the Slice-2 counters). The canonical SQLCipher store stays the
# source of truth; a reader returning nothing means the seam falls back to the live query.

_KEYWORD_AGG_DDL = (
    "CREATE OR REPLACE TABLE keyword_agg ("
    "normalized_term VARCHAR, term VARCHAR, kind VARCHAR, "
    "mention_count BIGINT, article_count BIGINT, language VARCHAR)"
)


_AGG_TYPES = ("VARCHAR", "VARCHAR", "VARCHAR", "BIGINT", "BIGINT", "VARCHAR")


def build_keyword_read_model(con, session, *, batch_size: int | None = None) -> int:
    """(Re)build the columnar ``keyword_agg`` table from the canonical keyword counters.

    A byte-identical projection of ``Keyword.mention_count`` / ``article_count`` (the
    Slice-2 counters) — NOT a recompute, so it inherits their honesty envelope. Off the
    request path (a background/maintenance step). Returns the row count written. The
    canonical store is unchanged; this is a disposable derived table. Each batch is its own
    read, so a counter bumped while the build runs can land in one batch and not in another
    (the table is rebuilt wholesale and only the tests read it today).

    STREAMED, never one list of ORM entities: the same shape that held 7.5 to 8.8 GB for the
    in-memory rollup build (October 2026 diagnostics). Keywords come out by keyset over
    ``keywords.id`` in ``batch_size`` chunks, column-projected, each chunk closed and committed
    before the next (so no read is held open), and go into DuckDB in bulk (``_bulk_insert``).
    """
    from sqlalchemy import text as _sql

    from src.analytics.quarantine_scope import pending_keyword_contributions
    from src.analytics.queries import kind_from

    batch_size = batch_size or BUILD_BATCH_ROWS
    con.execute(_KEYWORD_AGG_DDL)
    # R830: the counters include an article still queued for screening until it is judged; the projection takes it out, as every
    # aggregate does. Read once (only the queued articles' mention rows); the worker that screens them bumps the epoch, so this rebuilds.
    pend = pending_keyword_contributions(session)
    total = 0
    cursor_id = 0
    while True:
        result = session.execute(
            _sql(
                "SELECT id, normalized_term, term, is_entity, entity_type, mention_count, "
                "article_count, language FROM keywords "
                "WHERE mention_count > 0 AND id > :cursor_id ORDER BY id LIMIT :batch_size"
            ),
            {"cursor_id": cursor_id, "batch_size": batch_size},
        )
        chunk = result.fetchall()
        result.close()
        if not chunk:
            break
        total += _bulk_insert(
            con, "keyword_agg", _AGG_TYPES,
            [
                (r[1], r[2], kind_from(r[3], r[4]), max(0, m), max(0, int(r[6] or 0) - pend.get(int(r[0]), (0, 0))[1]), r[7])
                for r in chunk
                # a keyword whose every counted mention is in a queued article leaves the projection, as it leaves the
                # live counter path; any other row is kept exactly as before
                if (m := int(r[5] or 0) - pend.get(int(r[0]), (0, 0))[0]) > 0 or int(r[0]) not in pend
            ],
        )
        cursor_id = int(chunk[-1][0])
        session.commit()
    return total


def top_terms_raw(con, *, kind: str | None = None, limit: int = 20) -> list[dict]:
    """Read the corpus-wide most-mentioned keywords from the columnar read-model.

    Returns the SAME raw row shape the live counter query produces
    (``{term, normalized, kind, mentions, articles}``) BEFORE the Python family/ring
    grouping — so the seam can apply the existing honesty layers unchanged and the
    result stays byte-identical. Returns ``[]`` if the table is absent (caller falls back
    to the live query). Counts only, no score.
    """
    try:
        sql = "SELECT term, normalized_term, kind, mention_count, article_count FROM keyword_agg"
        params: list = []
        if kind:
            sql += " WHERE kind = ?"
            params.append(kind)
        sql += " ORDER BY mention_count DESC LIMIT ?"
        params.append(int(limit))
        out = con.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001 - missing table / cold store -> fall back to live
        return []
    return [
        {"term": r[0], "normalized": r[1], "kind": r[2], "mentions": int(r[3]),
         "articles": int(r[4])}
        for r in out
    ]


# --------------------------------------------------------------------------- #
# D2 — the ``keyword_daily`` windowed-aggregation rollup (scaling workstream 5A-bis;
# docs/design/SCALING_DERIVED_LAYER_1000X.md).
#
# The measured freeze (field remark 8): windowed most-mentioned / trending sums
# ``keyword_mentions.count`` over an ``observed_on`` day range — ~2.4M rows on the live
# 61K-article corpus, each in-range row paying a SQLCipher page decrypt. The structural
# fix is to NOT scan the mention table on the read path: read a maintained per-day rollup
# and sum the tiny rollup instead.
#
# HONESTY (the load-bearing part, docstring'd on every function):
#   * ``mentions`` (= SUM(count)) summed over a window is EXACT — it equals the live
#     SUM(count) by construction.
#   * ``articles_on_day`` summed over a window is an UPPER BOUND on the window's distinct
#     article count: a (keyword, article) pair observed on more than one day is counted
#     once PER DAY here, whereas the live COUNT(DISTINCT article_id) dedups it across the
#     window. In the common single-day-per-article case the two are EQUAL; the rollup can
#     only ever OVER-count, never under-count. Callers disclose this as the ``columnar
#     (upper bound)`` basis, with a cheap per-keyword live-exact escape.
#     NOTE (measured): TODAY the unique ``(keyword_id, article_id)`` index means each pair
#     has exactly one mention row on exactly one day, so the bound is in fact EXACT (gap 0,
#     proven by the parity tests). We still DISCLOSE it as an upper bound because the rollup
#     STRUCTURE (pre-aggregate per day) cannot guarantee exactness on its own — it relies on
#     that external invariant; a future per-occurrence-with-date mention schema would make
#     the gap real. Honesty by construction: disclose what the structure can prove, not the
#     value it happens to yield under today's constraints.
#
# This module builds the rollup + the serve primitives + a parity probe, and PROVES parity
# in-memory (tests). The hot read path is NOT wired to it here: serving safely needs the
# corpus-epoch guard + the epoch-bump-on-mutate discipline (D3) so a re-index can never make
# an incremental rollup double-count. Until then this is a correctness scaffold — built and
# proven, dormant at runtime. The canonical SQLCipher store stays the source of truth; a cold
# / missing rollup means the seam falls back to the live query (identical results).

_KEYWORD_DAILY_DDL = (
    "CREATE OR REPLACE TABLE keyword_daily ("
    "keyword_id BIGINT, day DATE, mentions BIGINT, articles_on_day BIGINT)"
)
# The same table under the name the full build fills before it swaps it in (see ``build_keyword_daily``).
_KEYWORD_DAILY_BUILDING_DDL = _KEYWORD_DAILY_DDL.replace("TABLE keyword_daily (", "TABLE keyword_daily_building (")
# Metadata projection so the windowed serve resolves term/kind/language in DuckDB (a JOIN
# on the rollup) instead of a second round-trip to the canonical store. ``is_entity`` +
# ``entity_type`` are carried verbatim so the ``kind`` filter reproduces ``_apply_kind``.
_KEYWORD_META_DDL = (
    "CREATE OR REPLACE TABLE keyword_meta ("
    "keyword_id BIGINT, normalized_term VARCHAR, term VARCHAR, kind VARCHAR, "
    "is_entity BOOLEAN, entity_type VARCHAR, language VARCHAR)"
)


def _set_meta(con, key: str, value) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS oo_meta (k VARCHAR PRIMARY KEY, v VARCHAR)")
    con.execute("DELETE FROM oo_meta WHERE k = ?", [key])
    con.execute("INSERT INTO oo_meta VALUES (?, ?)", [key, str(value)])


#: The ``built_epoch`` of a store that is NOT vouched for: written before an incremental merge's first write (and by the serving layer
#: when its final comparison fails), put back after the watermark moves. It is no corpus epoch (those start at 0 and only grow), so
#: ``refresh_keyword_daily`` finds it unequal to the corpus epoch and rebuilds in full.
VOIDED_BUILT_EPOCH = -1


def _get_meta(con, key: str) -> str | None:
    try:
        row = con.execute("SELECT v FROM oo_meta WHERE k = ?", [key]).fetchone()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - no oo_meta yet
        return None


#: Rows per batch of the full build's two streams (mentions, keywords).
BUILD_BATCH_ROWS = 50_000


class BuildDeclined(Exception):
    """A whole-corpus build stopped on purpose, part-way, because the machine ran short of memory.

    Raised by the ``on_batch`` hook a caller hands to :func:`build_keyword_daily`; nothing is
    swapped in, so the serve keeps answering from what it had (or from live queries). ``reason`` is
    a short machine word, ``detail`` the readings that decided it."""

    def __init__(self, reason: str, detail: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


def _read_mib(con) -> float | None:
    """DuckDB's own total of what it holds, MiB; ``None`` when it cannot be read (a diagnostics reading, never a reason to fail)."""
    try:
        return float(con.execute("SELECT sum(memory_usage_bytes) / 1048576.0 FROM duckdb_memory()").fetchone()[0])
    except Exception:  # noqa: BLE001
        return None


class _EngineWall(Exception):
    """DuckDB reached its memory limit as a FATAL error. Carries nothing: the engine's own words are matched once, where
    it was raised, and never kept, logged or chained (``raise ... from None``)."""


class _PlainEngineWall(_EngineWall):
    """The same wall in its plain form (``OutOfMemoryException``). A subclass, so the class is told by the type caught and
    nothing the engine said is ever read back off the exception."""


#: At the very edge of its limit DuckDB can fail a checkpoint with ``FatalException`` ("could not allocate block ...")
#: instead of ``OutOfMemoryException`` (2026-10-17: two of three 20 M builds at 1,004 MB). It is the same wall, and a fatal
#: invalidates the instance, so nothing can be retried or halved: the build is declined as the limit. Matched on the class
#: name plus this ONE fixed phrase; any other ``FatalException`` stays a plain failure.
_ALLOCATION_FATAL_CLASS = "FatalException"
_PLAIN_OOM_CLASS = "OutOfMemoryException"
_ALLOCATION_FATAL_PHRASE = "could not allocate"


def _bulk_insert(con, table: str, types: tuple[str, ...], rows: list[tuple]) -> int:
    """Insert ``rows`` into ``table`` in ONE statement, columns passed as JSON arrays.

    ``executemany`` runs one prepared-statement round trip per row: 1.1 thousand rows/s measured
    on the 50,000-row batches this build uses, against about 560 thousand rows/s for one
    ``INSERT ... SELECT unnest(from_json(...))`` over the same batch (DuckDB 1.5.6, same machine).
    The data goes in as parameters, so nothing is written to disk and no dependency is added
    (Arrow measured 830 thousand rows/s but is not an app dependency). A batch the JSON path
    refuses falls back to ``executemany`` for that batch alone, so no row is ever dropped.
    ``types`` are DuckDB type names, one per column, in column order."""
    if not rows:
        return 0
    import json

    columns = list(zip(*rows, strict=True))
    try:
        selects = ", ".join(
            f"unnest(from_json(?::JSON, '[\"{t}\"]'))" for t in types
        )
        con.execute(
            f"INSERT INTO {table} SELECT {selects}",  # table and types are constants chosen by the callers in this module; every value is a bound parameter
            [json.dumps(c) for c in columns],
        )
    except Exception as exc:  # noqa: BLE001 - a JSON-path refusal -> the slow path for this batch only
        if type(exc).__name__ == _ALLOCATION_FATAL_CLASS and _ALLOCATION_FATAL_PHRASE in str(exc):
            raise _EngineWall from None  # the instance is invalid: no slow path, and the engine's text goes no further
        if type(exc).__name__ == _PLAIN_OOM_CLASS:
            raise _PlainEngineWall from None  # the plain limit, at the stage it was in; no slow path, no engine text
        if type(exc).__name__ in _NEVER_RETRIED:
            raise  # an interrupt: the slow path would only reach it hours later
        marks = ", ".join("?" for _ in types)
        con.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)  # nosec B608 # constants, as above
    return len(rows)


#: DuckDB errors that are about the ENGINE, not the batch: its memory limit (offload not allowed) and an
#: interrupt. Retrying such a batch row by row repeats the failure at 1.1 thousand rows/s with the build
#: lock held, so they propagate (the caller turns the first into a decline).
_NEVER_RETRIED = frozenset({"OutOfMemoryException", "InterruptException"})
_INTERRUPTED = frozenset({"InterruptException"})

# Column types of the two tables the build fills in bulk.
_STAGE_TYPES = ("BIGINT", "VARCHAR", "BIGINT", "BIGINT")
_META_TYPES = ("BIGINT", "VARCHAR", "VARCHAR", "VARCHAR", "BOOLEAN", "VARCHAR", "VARCHAR")


# -- how the full build fits a memory limit (2026-10-16) ------------------------------------------------------ #
#
# An in-memory DuckDB table is NOT compressed (the same 12 M staged rows were 76 MB in a file and 659 MB resident),
# and the old build held ALL of them in one stage table while one GROUP BY with COUNT(DISTINCT) ran over it: on a
# 12 M-mention corpus that was about 581 MB of stage plus a hash table the size of the stage again, against a limit
# of 957 MiB (1,004 MB) that an encrypted corpus cannot spill past. It stopped there every boot.
#
# The build now stages each mention into one of ``shards`` small tables by ``keyword_id % shards`` (a rollup row is
# one keyword on one day, so a shard holds whole groups and the shards are independent), aggregates them one at a
# time into the rollup and DROPS each stage as soon as it is aggregated. What is resident at once is then the
# stages not yet aggregated plus the rollup rows made so far (their sum stays about constant), plus ONE shard's hash
# table instead of the whole corpus'. ``plan_build_shards`` derives the shard count from the limit; nothing is a
# fixed size.
#
# THE MEASUREMENTS (DuckDB 1.5.6, offload off, a seeded corpus of 12,000,000 mentions / 1,500,000 keywords /
# 10,386,404 rollup rows, stage columns INTEGER/DATE/BIGINT/INTEGER; the peak of ``duckdb_memory()`` sampled every
# 20 ms, 2 threads): the peak was 957 MiB (the limit, out of memory) at 1 shard, 957 at 2, 754 at 4, 615 at 8, 546
# at 16 and 578 at 32. That fits ``peak = base + aggregate / shards + overhead * shards`` with base 477 MiB
# (40 bytes a mention: the stage and the rollup rows resident together), aggregate 1,108 MiB (92 bytes a mention:
# the hash table of the whole corpus at once, which a shard holds 1/shards of) and about 2 MiB of overhead a table.
# One thread and four threads gave 539 and 604 MiB at 16 shards, so the model is not made for one thread count.
# NOT covered: a stage with BIGINT ids (a corpus with an id past 2**31) holds 8 more bytes a staged row than the INTEGER
# one measured here, which the model does not add; such a corpus is far past the ids any install has, and the
# engine's own limit (the halving, then the decline) is the verdict there.
_MIB = 1024 * 1024
_BUILD_RESIDENT_BYTES_PER_ROW = 40
_BUILD_AGGREGATE_BYTES_PER_ROW = 92
_BUILD_TABLE_OVERHEAD_MIB = 2.0
#: The share of the limit the plan aims to stay under. WHAT IT PROTECTS: a corpus whose shape differs from the one
#: the constants were measured on (more rollup rows per mention, longer distinct sets) and the memory DuckDB
#: holds that the table sizes do not show, which a plan aimed AT the limit would turn into a stop at the wall.
_BUILD_FIT_FRACTION = 0.70
#: How many times one shard that still runs out of memory is halved before the build gives up (2 ** 4 = 16 parts).
_BUILD_MAX_SPLIT = 16


def predicted_build_peak_mib(rows: int, shards: int) -> float:
    """What the model above predicts the build's DuckDB peak to be for ``rows`` mentions cut into ``shards``."""
    rows = max(0, int(rows))
    return (rows * _BUILD_RESIDENT_BYTES_PER_ROW / _MIB + rows * _BUILD_AGGREGATE_BYTES_PER_ROW / _MIB / max(1, shards)
            + _BUILD_TABLE_OVERHEAD_MIB * max(1, shards))


def plan_build_shards(rows: int, limit_mb: float) -> dict:
    """The number of stage shards for a build of about ``rows`` mentions under a DuckDB limit of ``limit_mb`` (MB, as
    the budget states it), and what the model predicts for it.

    The smallest count whose predicted peak is under ``_BUILD_FIT_FRACTION`` of the limit, never more than the
    count past which another table costs more than it saves (``sqrt(aggregate / overhead)``). ``fits`` is False
    when even that count is predicted over the line: the build is still run (the model is a plan, the engine's
    own limit is the verdict) and a stop is recorded with the count it used."""
    import math

    limit_mib = float(limit_mb) * 1_000_000 / _MIB
    rows = max(0, int(rows))
    agg = rows * _BUILD_AGGREGATE_BYTES_PER_ROW / _MIB
    k_best = max(1, math.isqrt(int(agg / _BUILD_TABLE_OVERHEAD_MIB)))
    target = limit_mib * _BUILD_FIT_FRACTION
    k = 1
    while k < k_best and predicted_build_peak_mib(rows, k) > target:
        k += 1
    peak = predicted_build_peak_mib(rows, k)
    return {"shards": k, "predicted_peak_mib": round(peak, 1), "limit_mib": round(limit_mib, 1),
            "fits": peak <= target, "rows_hint": rows}


_INT32_MAX = 2**31 - 1


def _aggregate_stage(con, stage: str, shards: int, parts: int, residue: int) -> int:
    """Aggregate ``stage`` (or the part of it where ``(keyword_id // shards) % parts == residue``) into
    ``keyword_daily_building``. A part that runs out of memory is halved and each half tried again, up to
    ``_BUILD_MAX_SPLIT`` parts; past that the engine's error is raised. Returns how many times it split."""
    # DuckDB's // truncates toward zero and its % keeps the sign, so a negative id would match no residue: fold it up
    where = "" if parts == 1 else f" WHERE (((keyword_id // {shards}) % {parts}) + {parts}) % {parts} = {residue}"
    try:
        con.execute(
            "INSERT INTO keyword_daily_building "
            "SELECT keyword_id, day, SUM(cnt) AS mentions, COUNT(DISTINCT article_id) AS articles_on_day "
            f"FROM {stage}{where} GROUP BY keyword_id, day"  # nosec B608 # the stage name is built from an int in this module
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - only the engine's own limit is retried
        if type(exc).__name__ != "OutOfMemoryException" or parts >= _BUILD_MAX_SPLIT:
            raise
    return (1 + _aggregate_stage(con, stage, shards, parts * 2, residue)
            + _aggregate_stage(con, stage, shards, parts * 2, residue + parts))


def build_keyword_daily(con, session, *, batch_size: int = BUILD_BATCH_ROWS, on_batch=None,
                        snapshot: dict | None = None) -> dict:
    """(Re)build ``keyword_daily`` + ``keyword_meta`` — the FULL streamed build (D2).

    Streams canonical mention rows out of the app's SQLite/SQLCipher connection in
    ``batch_size`` chunks (column-projected — never ``SELECT *``, never the decrypt-heavy
    article join), inserts each batch into a DuckDB staging table, then GROUPs THERE
    (columnar, fast) into the per-day rollup. This is a resumable-shaped BATCH job scheduled
    WITH the re-index — NEVER on the query path.

    Rows with a NULL ``observed_on`` are excluded from the per-day rollup itself (the
    windowed query filters by an ``observed_on`` range, so an undated mention can never
    fall inside a window) -- but they are STILL scanned and STILL advance the id
    watermark (see the PR-D / W2 correction below), so ``last_mention_id`` never
    under-reports the table's true max id. Returns a small tally. The canonical store is
    unchanged; this is a disposable table.

    MEMORY (2026-10-16): the aggregate is SHARDED by ``keyword_id % shards`` and each stage is dropped as it is
    aggregated, with the shard count derived from the memory limit (``plan_build_shards``, measured in the note
    above it): the single GROUP BY over one stage table was what stopped the build at DuckDB's limit.

    MEMORY (2026-10-06, the VMs' crash loop): nothing here may grow with the corpus. Mentions
    stage ``batch_size`` rows at a time, and the keyword projection is read the same way (a
    keyset over ``keywords.id``, column-projected, no ORM entity), where it used to build one
    list of every keyword with its ORM entity first (about 2,000 bytes a keyword, 7.5 to 8.8 GB
    for 3.8 to 4.4 million keywords). Both go into DuckDB through :func:`_bulk_insert`.
    ``on_batch(stage, rows_done)``, when given, is called after every batch and may raise
    :class:`BuildDeclined` to stop the build part-way (the caller's memory check).

    PR-D / W1 (docs/design/AUTONOMOUS_SESSION_BRIEF_2026-07-26_HARDWARE_DIAGNOSTICS_
    COMPARISON.md §1; the single highest-value fix in that brief): this streamed scan
    used to hold ONE open read transaction on ``session`` for its entire duration (a
    ``session.execute(SELECT ...)`` cursor iterated via ``fetchmany`` with no commit in
    between) -- on a live corpus this can run for minutes while concurrent article
    ingest keeps growing the WAL, and the pinned read snapshot means every checkpoint
    attempted meanwhile reports busy and can never reclaim space.

    **CORRECTED EMPIRICAL FINDING (supersedes the original "periodic commit" design
    premise this fix first shipped with):** a bare ``session.commit()`` issued while a
    ``Result``/DBAPI cursor from the SELECT is still open (not fully drained, not
    ``.close()``d) does **NOT** release SQLite's WAL read-mark, even though the commit
    itself succeeds with no error and no row is ever skipped or duplicated (that part
    of the original probe -- "a Result safely continues yielding the rest of its own
    snapshot after an intervening commit" -- IS true and remains true here; it just
    never attempted a checkpoint, so it never established that the pattern releases
    the WAL pin -- it doesn't). See ``src.briefing.registry._WalGuardResult``'s
    docstring for the full deterministic reproduction of this finding.

    THE STREAMING KEYSET: each batch is its OWN bounded query, fully drained via
    ``fetchall()`` (LIMIT guarantees the statement reaches natural completion) and then
    EXPLICITLY ``.close()``d -- the same close-never-just-commit discipline
    ``_WalGuardResult`` uses -- before the next batch's query is issued and the
    accumulated staging insert is committed.

    **PR-D / W2 CORRECTION (found by a mandatory 4-lens adversarial skeptic matrix
    against the W1 fix; two HIGH parity findings, each LIVE-REPRODUCED against this
    real function -- not merely reasoned about -- before being trusted):** the
    ORIGINAL pure ``id > :cursor`` keyset was NOT the reuse-immune boundary its own
    docstring claimed. ``KeywordMention.id`` carries no ``AUTOINCREMENT`` protection,
    so SQLite's default rowid-reuse behaviour means a DELETEd row's freed rowid CAN be
    reused by a later INSERT that supplies no explicit id (empirically confirmed via a
    raw sqlite3 script). Combined with ``index_article``'s real re-index idiom --
    ``session.query(KeywordMention).filter_by(article_id=X).delete()`` followed by a
    single bulk ``session.execute(insert(KeywordMention), rows)`` of X's fresh mentions
    with NO explicit ``id`` field in any row -- this broke the "a concurrently INSERTed
    row always gets an id greater than any already-assigned id" premise in TWO concrete,
    live-reproduced directions: (a) DOUBLE-COUNT -- a mention re-indexed to a HIGHER
    (never-yet-seen) id is counted once at its OLD id (already streamed in an earlier
    batch) and AGAIN at its NEW id (streamed later in the SAME build); (b) silent DROP --
    a mention re-indexed to a LOWER id that happens to land AT OR BEHIND the scan's
    already-advanced cursor is never seen at all, even though the corpus genuinely still
    holds it.

    THE FIX: a composite ``(created_at, id)`` keyset bounded ABOVE by a ``scan_bound``
    snapshot -- ``MAX(created_at)`` read ONCE, before the loop starts. The project's
    single-writer gate (``src/database/writer.py``) serialises every commit in real
    wall-clock order, so ``created_at`` is a genuinely monotonic, reuse-immune ordering
    key (unlike ``id``). Any row committed AT OR BEFORE ``scan_bound`` is eligible; a
    concurrent rewrite ALWAYS produces a row whose ``created_at`` is STRICTLY AFTER
    ``scan_bound`` (a re-inserted row, and since 2026-10-06 a row CHANGED IN PLACE, which
    is stamped now; an UNCHANGED row is not touched at all) -- so it is excluded from THIS
    build regardless of which id it lands on,
    closing both the double-count and the id-reuse-drop directions BY CONSTRUCTION, not
    by luck. A NULL ``created_at`` (a pre-migration or otherwise unset row) is included,
    never silently excluded on a data gap -- originally by treating it as maximally old
    via ``COALESCE(created_at, '1970-01-01 00:00:00')``, and since S3.5 by streaming
    those rows as their own phase, for the reason the PHASE SPLIT note below gives.
    The property is unchanged; only what serves it is.

    KNOWN, ACCEPTED RESIDUAL (recorded so it is never mistaken for an oversight): a row
    that existed at ``scan_bound`` but is physically DELETED before the scan's cursor
    reaches it is excluded from THIS one build -- the same transient staleness ANY
    snapshot-isolated read shows when it races a genuinely concurrent writer. It is
    never a PERMANENT loss: the corpus-epoch guard (D3, ``refresh_keyword_daily``)
    forces a FULL rebuild -- with a FRESH ``scan_bound`` -- after any re-index/prune/
    restore, and that rebuild's own snapshot captures whatever the corpus holds at that
    later moment. ``last_mention_id`` is computed from the actual MAX id seen across
    EVERY fetched row (dated or not, never a separate post-loop ``SELECT MAX(id)``,
    which would run in a fresh, possibly-newer snapshot once the loop has been
    committing mid-scan) -- it must never overshoot what this build actually
    incorporated, or D3's incremental refresh would silently skip mentions forever.

    **PHASE SPLIT (S3.5, 2026-09-02 crash analysis):** the keyset above was correct
    and unservable. ``COALESCE(created_at, :epoch)`` is an EXPRESSION, so no index on
    ``created_at`` can satisfy either the range or the ORDER BY -- EXPLAIN-measured,
    adding the index changed the plan not at all, and each 50k batch stayed a bare
    ``SCAN keyword_mentions`` **plus** a ``USE TEMP B-TREE FOR ORDER BY``. That is the
    109-194 s per batch over 187 batches the field reported. An expression index would
    serve it and is refused for a separate reason: alembic's autogenerate cannot
    compare expression indexes, so one would leave a permanent spurious drift and an
    ``alembic_stamp_align`` schema-behind verdict.

    So the COALESCE is gone and the scan is two phases over disjoint sets, each a plain
    range that ``ix_mention_created_id`` serves as a SEARCH with no sort:

    * **A** -- ``created_at IS NULL``, ordered by ``id``. A rowid keyset is safe here
      and ONLY here, because nothing can ADD a row to this phase while the scan runs:
      every insert path sets ``created_at`` from the column default (verified against
      both real idioms -- a plain ORM ``add`` and the bulk ``insert(KeywordMention),
      [rows]`` that ``index_article`` uses -- and there is no raw
      ``INSERT INTO keyword_mentions`` anywhere in ``src/``). The set can therefore
      only SHRINK, and a shrinking set has neither failure direction: a deleted row is
      simply not seen, and a reused rowid arrives carrying a real ``created_at``, which
      puts it in phase B rather than behind this cursor. NULL rows reach a live corpus
      through a restore of a pre-migration one, and a restore bumps the corpus epoch,
      which forces a fresh build rather than racing this one.
    * **B** -- ``created_at IS NOT NULL AND created_at <= scan_bound``, ordered by
      ``(created_at, id)`` with a row-value keyset (SQLite >= 3.15). Identical
      semantics to the old OR-expansion; the row value is what the index can serve.

    ONE BEHAVIOUR CHANGE, in the honest direction: on a corpus where EVERY mention has
    a NULL ``created_at``, ``MAX(created_at)`` is NULL, the old code skipped its whole
    loop and the rollup came out EMPTY. Phase A does not depend on that boundary, so
    those rows are now streamed. They are real mentions with real ``observed_on``
    dates, and ``observed_on`` -- never ``created_at`` -- is what the rollup groups by.
    """
    from sqlalchemy import text as _sql

    from src.analytics.quarantine_scope import not_counted_article_ids
    from src.analytics.queries import kind_from

    ensure_store_meta(con)  # idempotent: guarantees oo_meta exists

    # -- capture the scan boundary ONCE, before the loop begins (see the docstring's
    # PR-D / W2 correction) -- a concurrent re-index's rewrite can never land inside it.
    # One MAX per column on purpose: SQLite answers a lone MAX from an index, three in one SELECT scan the table.
    # ``created_at`` is read FIRST: it is the boundary, and the sizing reads that follow are of rows that exist at it.
    maxima = {
        (fn, col): session.execute(_sql(f"SELECT {fn}({col}) FROM keyword_mentions")).scalar()  # nosec B608 # fn and col are constants
        for fn, col in (("MAX", "created_at"), ("MAX", "id"), ("MAX", "keyword_id"), ("MAX", "article_id"),
                        ("MIN", "keyword_id"), ("MIN", "article_id"))
    }
    scan_bound = maxima[("MAX", "created_at")]

    # -- size the stage (see "how the full build fits a memory limit" above). Read AFTER the boundary: a row that
    # exists at the boundary is counted by every one of these, one that arrives later is not streamed at all. ----- #
    rows_hint = int(maxima[("MAX", "id")] or 0)
    max_ref = max(int(maxima[("MAX", "keyword_id")] or 0), int(maxima[("MAX", "article_id")] or 0))
    min_ref = min(int(maxima[("MIN", "keyword_id")] or 0), int(maxima[("MIN", "article_id")] or 0))
    # half the bytes a row while the ids allow it, at BOTH ends: a negative id below -2**31 needs BIGINT too
    id_type = "INTEGER" if max_ref <= _INT32_MAX and min_ref >= -_INT32_MAX else "BIGINT"
    stage_types = (id_type, "DATE", "BIGINT", id_type)
    snapshot = snapshot or budget_snapshot()  # R147: read once; the shard size and every stop below come from THIS
    limit_mb = float(snapshot["duckdb_limit_mb"])
    plan = plan_build_shards(rows_hint, limit_mb)
    shards = plan["shards"]
    stage_names = [f"keyword_daily_stage_{j}" for j in range(shards)]

    def _drop_build_tables() -> None:
        # Every stage table by pattern, not only this build's: a build killed in a persisted store leaves its
        # stages behind, and the next one may plan fewer shards and never name them.
        try:
            leftover = [r[0] for r in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'keyword_daily_stage\\_%' ESCAPE '\\'"
            ).fetchall()]
        except Exception:  # noqa: BLE001 - cleanup must not hide the error that got us here
            leftover = []
        for name in (*dict.fromkeys([*stage_names, *leftover]), "keyword_daily_building"):
            try:
                con.execute(f"DROP TABLE IF EXISTS {name}")  # nosec B608 # names are built in this function
            except Exception:  # noqa: BLE001 - cleanup must not hide the error that got us here
                pass

    try:
        _drop_build_tables()  # orphans of a build that was killed mid-way (nothing else owns these names)
        # -- stream mentions -> DuckDB staging (dates parsed to DATE on the way in) ---- #
        for name in stage_names:
            con.execute(f"CREATE OR REPLACE TABLE {name} "  # nosec B608 # constants and ints from this function
                        f"(keyword_id {id_type} NOT NULL, day DATE NOT NULL, cnt BIGINT NOT NULL, "
                        f"article_id {id_type} NOT NULL)")
        streamed = 0
        max_streamed_id = 0
        # R101: a quarantined article's mentions are left out of the rollup, as they are out of the counters and the
        # live windowed queries, so one call answers the same whichever of them serves it. Read once, here, after the
        # scan boundary: a stamp that lands later bumps the corpus epoch, and that forces the next full rebuild.
        quarantined = not_counted_article_ids(session)
        # DuckDB's total at the batches' boundaries: the last reading and the largest. A FATAL error invalidates the
        # instance, so what a stop can say about memory is what was read BEFORE it (a lower bound on the peak).
        seen_mib: dict = {"last": None, "peak": None}

        def _note_mib() -> float | None:
            now_mib = _read_mib(con)
            if now_mib is not None:
                seen_mib["last"] = now_mib
                seen_mib["peak"] = now_mib if seen_mib["peak"] is None else max(seen_mib["peak"], now_mib)
            return now_mib

        def _wall_stop(stage: str, error_class: str = _ALLOCATION_FATAL_CLASS, **extra) -> BuildDeclined:
            """The limit stop for the engine's memory wall: the stage it was in and the sizes read before it. Class name only."""
            return BuildDeclined("duckdb-limit", {
                "stage": stage, "rows_done": streamed, "duckdb_limit_mb": limit_mb, "shards": shards,
                "engine_error_class": error_class,
                "peak_mib": None if seen_mib["peak"] is None else round(seen_mib["peak"], 1),
                "resident_mib": None if seen_mib["last"] is None else round(seen_mib["last"], 1), **extra})

        def _absorb(chunk: list) -> None:
            """Stage one batch and advance the watermark. Shared by both phases."""
            nonlocal streamed, max_streamed_id
            dated_rows = [
                (int(r[1]), str(r[2])[:10], int(r[3]), int(r[4]))
                for r in chunk if r[2] is not None and int(r[4]) not in quarantined
            ]
            try:
                if shards == 1:
                    _bulk_insert(con, stage_names[0], stage_types, dated_rows)
                else:
                    parts: list[list] = [[] for _ in range(shards)]
                    for row in dated_rows:
                        parts[row[0] % shards].append(row)
                    for name, part in zip(stage_names, parts, strict=True):
                        _bulk_insert(con, name, stage_types, part)
            except _PlainEngineWall:
                raise _wall_stop("stage-insert", _PLAIN_OOM_CLASS) from None
            except _EngineWall:
                raise _wall_stop("stage-insert") from None
            _note_mib()
            streamed += len(dated_rows)
            # The watermark tracks the MAX id seen across the WHOLE batch (dated or
            # not) -- ordering is by (created_at, id), so the LAST row in a batch is
            # not necessarily the one with the largest raw id (see the docstring).
            max_streamed_id = max(max_streamed_id, max(int(r[0]) for r in chunk))

        def _drain(sql: str, params: dict, advance) -> None:
            """Run one keyset loop to exhaustion. ``advance`` reads the last row and
            returns the next batch's cursor params."""
            while True:
                result = session.execute(_sql(sql), params)
                chunk = result.fetchall()
                # Close -- never just commit -- to actually release: see the docstring's
                # empirical finding. Closing resets the DBAPI cursor, which is what
                # actually frees the WAL read-mark; a bare commit with the cursor still
                # open does not.
                result.close()
                if not chunk:
                    break
                _absorb(chunk)
                if on_batch is not None:
                    on_batch("mentions", streamed)
                params = {**params, **advance(chunk[-1])}
                # Release the transaction this batch's read+insert opened before the next
                # (already-closed) batch query -- the keyset-pagination fix (see docstring).
                session.commit()

        # -- PHASE A: the NULL-created_at rows (see the docstring's PHASE SPLIT note).
        # Ordered by id alone, which is safe HERE and only here: no insert path can add a
        # row to this phase mid-scan, so the set can only shrink, and a shrinking set has
        # neither the double-count nor the reuse-drop direction. A re-indexed row that changed
        # leaves the phase (it is stamped now); one that did not keeps its NULL and stays in it. No upper bound is
        # needed for the same reason -- and none is available, since MAX(created_at) says
        # nothing about rows that have none.
        _drain(
            "SELECT id, keyword_id, observed_on, count, article_id "
            "FROM keyword_mentions WHERE created_at IS NULL AND id > :cursor_id "
            "ORDER BY id LIMIT :batch_size",
            {"cursor_id": 0, "batch_size": batch_size},
            lambda last: {"cursor_id": int(last[0])},
        )

        # -- PHASE B: every dated row at or before the boundary, in (created_at, id)
        # order. A row-value keyset rather than the OR-expansion, because that is what
        # ix_mention_created_id can serve as a SEARCH; the empty-string sentinel sorts
        # below every real timestamp, so it is the "before the first row" lower bound.
        if scan_bound is not None:
            _drain(
                "SELECT id, keyword_id, observed_on, count, article_id, created_at "
                "FROM keyword_mentions "
                "WHERE created_at IS NOT NULL AND created_at <= :bound "
                "AND (created_at, id) > (:cursor_ts, :cursor_id) "
                "ORDER BY created_at, id LIMIT :batch_size",
                {"bound": scan_bound, "cursor_ts": "", "cursor_id": 0,
                 "batch_size": batch_size},
                lambda last: {"cursor_ts": last[5], "cursor_id": int(last[0])},
            )

        if on_batch is not None:
            on_batch("aggregate", 0)  # the shard aggregation is the build's peak: record it before it runs
        # Into a table of its own, swapped in at the end: a shard that fails leaves the rollup that was there untouched
        # and a half-filled one never exists under the served name. Each stage is dropped as soon as it is aggregated.
        splits = 0
        aggregated = 0
        observed_mib = 0.0

        def _observe_mib() -> float:
            read = _note_mib()  # also the reading a later stop names (the aggregate is the build's peak)
            return 0.0 if read is None else read

        observed_mib = _observe_mib()  # all stages resident: the first of the two peaks
        con.execute(_KEYWORD_DAILY_BUILDING_DDL)
        ck_done = 0
        ck_secs = 0.0
        ck_failed: list[tuple[int, str]] = []
        for j, name in enumerate(stage_names):
            in_stage = int(con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])  # nosec B608
            # R169: store what is built so far compressed BEFORE this shard adds to it. Every shard lands uncompressed in the
            # rollup being built, so without this the rollup alone is hundreds of MiB by the last shards (16 M mentions at
            # 1,004 MB: the build's own reads 576 -> 199 MiB, the process high-water mark 1,121 -> 508 MiB; the 20 M corpus
            # that was a kept stop builds). One checkpoint before the FIRST shard changes nothing (measured): the weight is
            # the rollup, not the stage.
            ck = _checkpoint(con)
            ck_done += 1 if ck["compacted"] else 0
            ck_secs += float(ck["secs"] or 0.0)
            if ck["outcome"] == "out-of-memory":
                raise _wall_stop("checkpoint", shard=j) from None
            if ck["outcome"] == "fatal":
                raise RuntimeError("the checkpoint before a shard left the DuckDB instance unusable") from None
            if ck["outcome"] == "failed":
                ck_failed.append((j, str(ck["reason"])))  # carried on: the rollup is intact, only less compact
            try:
                splits += _aggregate_stage(con, name, shards, 1, 0)
            except Exception as exc:  # noqa: BLE001 - only the engine's limit becomes a decline
                if type(exc).__name__ == _ALLOCATION_FATAL_CLASS and _ALLOCATION_FATAL_PHRASE in str(exc):
                    raise _wall_stop("aggregate", shard=j) from None
                if type(exc).__name__ != _PLAIN_OOM_CLASS:
                    raise
                raise _wall_stop("aggregate", _PLAIN_OOM_CLASS, shard=j, split=_BUILD_MAX_SPLIT) from None
            con.execute(f"DROP TABLE {name}")
            aggregated += in_stage
            observed_mib = max(observed_mib, _observe_mib())
            if on_batch is not None:
                on_batch("aggregate", aggregated)
        con.execute("BEGIN TRANSACTION")
        try:
            con.execute("DROP TABLE IF EXISTS keyword_daily")
            con.execute("ALTER TABLE keyword_daily_building RENAME TO keyword_daily")
            con.execute("COMMIT")
        except BaseException:
            # a COMMIT that failed has already been rolled back by the engine: a second ROLLBACK would raise
            # "no transaction is active" and replace the error the caller classifies
            with contextlib.suppress(Exception):
                con.execute("ROLLBACK")
            raise
    except BaseException:
        _drop_build_tables()
        raise
    daily_rows = con.execute("SELECT COUNT(*) FROM keyword_daily").fetchone()[0]
    if on_batch is not None:
        on_batch("keywords", 0)  # the GROUP BY is over: the keywords stage (and its rate) starts here

    # -- keyword metadata projection (for the windowed serve's JOIN) --------------------- #
    # Same keyset shape and the same close-then-commit as the mention loops above, for the same
    # reason: one cursor open over millions of keywords would pin the WAL read mark for the whole scan.
    con.execute(_KEYWORD_META_DDL)
    meta_rows = 0
    cursor_id = 0
    while True:
        result = session.execute(
            _sql(
                "SELECT id, normalized_term, term, is_entity, entity_type, language "
                "FROM keywords WHERE mention_count > 0 AND id > :cursor_id "
                "ORDER BY id LIMIT :batch_size"
            ),
            {"cursor_id": cursor_id, "batch_size": batch_size},
        )
        chunk = result.fetchall()
        result.close()
        if not chunk:
            break
        try:
            meta_rows += _bulk_insert(
                con, "keyword_meta", _META_TYPES,
                [
                    (int(r[0]), r[1], r[2], kind_from(r[3], r[4]), bool(r[3]), r[4], r[5])
                    for r in chunk
                ],
            )
        except _PlainEngineWall:
            raise _wall_stop("keywords", _PLAIN_OOM_CLASS) from None
        except _EngineWall:
            raise _wall_stop("keywords") from None
        cursor_id = int(chunk[-1][0])
        session.commit()
        _note_mib()
        if on_batch is not None:
            on_batch("keywords", meta_rows)

    _set_meta(con, "keyword_daily.last_mention_id", max_streamed_id)
    return {
        "streamed_mentions": streamed,
        "keyword_daily_rows": int(daily_rows),
        "keyword_meta_rows": meta_rows,
        "last_mention_id": max_streamed_id,
        # How the aggregate was sized and what it did (counts and MiB; ``observed_mib`` is DuckDB's own total read at
        # the boundaries between shards, so a peak INSIDE a shard is not in it).
        "shards": shards,
        "shard_splits": splits,
        "predicted_peak_mib": plan["predicted_peak_mib"],
        "budget_snapshot": snapshot,
        "observed_mib": round(observed_mib, 1),
        # The checkpoint before each shard's aggregate (R169): how many ran, their total seconds, how many failed and the first
        # failure (shard and error CLASS, never the engine's text). A failure carries on; it is named here, not hidden.
        "shard_checkpoints": ck_done,
        "shard_checkpoint_secs": round(ck_secs, 2),
        "shard_checkpoint_failures": len(ck_failed),
        "shard_checkpoint_first_failure": (
            None if not ck_failed else {"shard": ck_failed[0][0], "error_class": ck_failed[0][1]}),
        # The boundary phase B stopped at (``MAX(created_at)`` read once, before the scan; None when no
        # mention had a ``created_at``). A comparison against the live table must stop at the same one:
        # a row committed after it is left out of this build on purpose, so counting it on the live side
        # is a guaranteed "mismatch" that says nothing about the rollup (``keyword_daily_parity``).
        "scan_bound": scan_bound,
    }


def _kind_where(kind: str | None, params: list) -> str:
    """Reproduce ``queries._apply_kind`` against the projected ``keyword_meta``."""
    if not kind:
        return ""
    if kind == "term":
        return " AND m.is_entity = FALSE"
    if kind == "entity":
        return " AND m.is_entity = TRUE"
    params.append(kind)
    return " AND m.entity_type = ?"


def windowed_term_counts(
    con, *, start_day=None, end_day=None, kind: str | None = None, only: Collection[int] | None = None
) -> dict[int, tuple[int, int]] | None:
    """Per-keyword windowed ``(mentions, articles_upper_bound)`` from the rollup.

    ``mentions`` is EXACT (== live SUM(count) over the window). ``articles_upper_bound`` is
    ``SUM(articles_on_day)`` — an UPPER BOUND on the window's distinct-article count (see the
    module honesty note). ``start_day`` inclusive / ``end_day`` inclusive; either may be None
    for an open bound (None/None = all history). Counts only, no score. ``only``: these keywords alone (row 1484); without it the answer
    holds every keyword of the window, about 300 bytes each.

    ON AN ENGINE ERROR (R194): ``{}`` for an ordinary error (the serve answers empty, and the fallback is counted), ``None``
    for the engine's out-of-memory error (``OutOfMemoryException``), which the serve reads as "answer from the live scan". A
    FATAL engine error also returns ``{}`` here; the serve then drops the instance (``take_serve_fatal``) and goes live.
    """
    where = []
    params: list = []
    if start_day is not None:
        where.append("d.day >= ?")
        params.append(start_day)
    if end_day is not None:
        where.append("d.day <= ?")
        params.append(end_day)
    if only is not None:
        where.append("d.keyword_id IN (SELECT UNNEST(CAST(? AS BIGINT[])))")
        params.append([int(k) for k in only])
    kw = " WHERE " + " AND ".join(where) if where else ""
    try:
        rows = con.execute(
            "SELECT keyword_id, SUM(mentions), SUM(articles_on_day) "  # nosec B608 # only the constant WHERE fragments (d.day >= ?/<= ?, the id list) are concatenated; every value is a bound ? param
            "FROM keyword_daily d" + kw + " GROUP BY keyword_id", params
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 - missing/cold rollup -> empty; the engine's memory wall -> live (R194)
        _note_serve_fallback("term-counts", type(exc).__name__, _serve_fatal_kind(type(exc).__name__, (
            _ALLOCATION_FATAL_PHRASE in str(exc))), con)
        return None if type(exc).__name__ == _PLAIN_OOM_CLASS else {}
    return {int(r[0]): (int(r[1]), int(r[2])) for r in rows}


def windowed_total(con, *, start_day, end_day) -> int | None:
    """Every keyword's mentions in ``[start_day, end_day]``, summed by the engine. An error answers as :func:`windowed_term_counts` does: 0, or ``None``."""
    try:
        return int(con.execute("SELECT COALESCE(SUM(mentions), 0) FROM keyword_daily WHERE day >= ? AND day <= ?", [start_day, end_day]).fetchone()[0])
    except Exception as exc:  # noqa: BLE001 - as windowed_term_counts
        _note_serve_fallback("window-total", type(exc).__name__, _serve_fatal_kind(type(exc).__name__, (
            _ALLOCATION_FATAL_PHRASE in str(exc))), con)
        return None if type(exc).__name__ == _PLAIN_OOM_CLASS else 0


#: The two windows of trending in ONE statement: ``r`` the recent sums, ``k`` those over the floor, then the baseline of those alone. The first row
#: (no keyword) carries how many keywords had any mention in the recent window. By keyword, as the day counts answer, so equal scores rank alike.
_GROWTH_SQL = (
    "WITH r AS MATERIALIZED (SELECT keyword_id, SUM(mentions) AS n FROM keyword_daily WHERE day >= ? AND day <= ? GROUP BY keyword_id), "
    "k AS MATERIALIZED (SELECT keyword_id, n FROM r WHERE n >= ?), "
    "b AS (SELECT keyword_id, SUM(mentions) AS n FROM keyword_daily WHERE day >= ? AND day <= ? AND keyword_id IN (SELECT keyword_id FROM k) GROUP BY keyword_id) "
    "SELECT NULL AS keyword_id, COUNT(*) AS recent, NULL AS prior FROM r "
    "UNION ALL SELECT k.keyword_id, k.n, b.n FROM k LEFT JOIN b USING (keyword_id) "
    "ORDER BY keyword_id NULLS FIRST"
)
_GROWTH_FETCH = 20_000


def windowed_growth_counts(con, *, lo, hi, base_lo, base_hi, min_recent: int) -> tuple[dict[int, int], dict[int, int], int] | None:
    """``(recent, prior, keywords)`` for trending: the exact mention sums of ``[lo, hi]`` for the keywords with at least ``min_recent`` there, the sums of
    ``[base_lo, base_hi]`` for those same keywords (absent where there were none), and how many keywords had any mention in ``[lo, hi]``.

    Row 1484: two :func:`windowed_term_counts` held every keyword of both windows, about 300 bytes each (measured: 1.05 GiB at 700k articles), to read only
    these. Rows are taken a batch at a time. An engine error answers as :func:`windowed_term_counts` does: empty, or ``None`` for the engine's own memory wall."""
    recent: dict[int, int] = {}
    prior: dict[int, int] = {}
    try:
        got = con.execute(_GROWTH_SQL, [lo, hi, int(min_recent), base_lo, base_hi])
        keywords = int(got.fetchone()[1])
        while rows := got.fetchmany(_GROWTH_FETCH):
            for kid, n, before in rows:
                recent[int(kid)] = int(n)
                if before is not None:
                    prior[int(kid)] = int(before)
    except Exception as exc:  # noqa: BLE001 - as windowed_term_counts
        _note_serve_fallback("growth-counts", type(exc).__name__, _serve_fatal_kind(type(exc).__name__, (
            _ALLOCATION_FATAL_PHRASE in str(exc))), con)
        return None if type(exc).__name__ == _PLAIN_OOM_CLASS else ({}, {}, 0)
    return recent, prior, keywords


def _top_terms_query(start_day, end_day, kind, limit: int) -> tuple[str, list]:
    """The windowed most-mentioned query and its bound parameters: the ONE text the serve and the canary run."""
    params: list = []
    where = ["d.day >= ?"] if start_day is not None else []
    if start_day is not None:
        params.append(start_day)
    if end_day is not None:
        where.append("d.day <= ?")
        params.append(end_day)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    kind_sql = _kind_where(kind, params)
    params.append(int(limit))
    # The day filter sits in the inner query and the kind filter in the join: the parameters keep their order (days, kind, limit).
    # The inner query sums per keyword_id (an integer key, two sums), so the join and the text grouping above it see one row per keyword and
    # not one per keyword and day: measured at 1,004 MB (one run per size, generated corpora), the one-step form failed with the engine's memory error at 20, 24 and 28 M mentions and this form answered at all three in a standalone bench (the built serve path was re-run at 20 and 24 M; its 28 M cell was not obtained).
    # Keywords that share their four text columns still add, as they did when they were grouped by those columns alone.
    sql = (
        "SELECT m.term, m.normalized_term, m.kind, m.language, "  # nosec B608 # only constant clause fragments (where_sql/kind_sql) are concatenated; every value is a bound ? param
        "SUM(s.mentions) AS mentions, SUM(s.articles) AS articles "
        "FROM (SELECT d.keyword_id, SUM(d.mentions) AS mentions, SUM(d.articles_on_day) AS articles "
        "FROM keyword_daily d" + where_sql + " GROUP BY d.keyword_id) s "
        "JOIN keyword_meta m ON m.keyword_id = s.keyword_id" + kind_sql
        + " GROUP BY m.term, m.normalized_term, m.kind, m.language "
        "ORDER BY mentions DESC LIMIT ?"
    )
    return sql, params


#: Serve queries that failed and were answered by the live scan instead, by query and by the engine's error CLASS, since
#: this process started. A serve that swallows an error and falls back is correct, and invisible without this.
_SERVE_FALLBACKS: dict[tuple[str, str], int] = {}
_SERVE_FALLBACKS_LOCK = threading.Lock()
_SERVE_FALLBACKS_SINCE = time.time()


#: A served query that failed with DuckDB's ``FatalException`` leaves the instance unusable (the engine says so for every
#: later statement). The serve cannot see the exception (this module swallows it and answers live), so the kind is left
#: here for ``rollup_serve`` to take: ``"allocation"`` (the memory wall, by class name plus the one fixed phrase) or
#: ``"other"``. Only the kind is kept, never the engine's text.
_SERVE_FATAL: dict = {"kind": None, "con": None}


def _note_serve_fallback(query: str, error_class: str, fatal: str | None = None, con=None) -> None:
    key = (query, error_class)
    with _SERVE_FALLBACKS_LOCK:
        _SERVE_FALLBACKS[key] = _SERVE_FALLBACKS.get(key, 0) + 1
        if fatal is not None and (_SERVE_FATAL["kind"] != "allocation" or _SERVE_FATAL["con"] != id(con)):
            _SERVE_FATAL.update(kind=fatal, con=id(con))


def take_serve_fatal(con) -> str | None:
    """The kind of FATAL engine error a served query on ``con`` hit since the last call (``"allocation"`` or ``"other"``),
    and forget it. A fatal left by another connection (the benchmark's) is forgotten, not attributed to ``con``."""
    with _SERVE_FALLBACKS_LOCK:
        kind, owner = _SERVE_FATAL["kind"], _SERVE_FATAL["con"]
        _SERVE_FATAL.update(kind=None, con=None)
    return kind if owner == id(con) else None


def _serve_fatal_kind(error_class: str, said_allocation: bool) -> str | None:
    """``"allocation"``/``"other"`` for DuckDB's FatalException, ``None`` for any other error class."""
    if error_class != _ALLOCATION_FATAL_CLASS:
        return None
    return "allocation" if said_allocation else "other"


def serve_fallback_counts() -> dict:
    """How many served queries fell back to the live scan because the engine raised, by query and error class, and since when."""
    with _SERVE_FALLBACKS_LOCK:
        rows = [{"query": q, "error": e, "count": n} for (q, e), n in sorted(_SERVE_FALLBACKS.items())]
    return {"since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_SERVE_FALLBACKS_SINCE)), "fallbacks": rows,
            "total": sum(r["count"] for r in rows)}


def windowed_top_terms_raw(
    con, *, start_day=None, end_day=None, kind: str | None = None, limit: int = 20
) -> list[dict] | None:
    """The ranked windowed most-mentioned rows from the rollup — the shape the live
    ``top_terms`` produces BEFORE the Python hidden-word / family / ring layers, so the seam
    (D3) can apply those unchanged and stay byte-identical.

    Ordered by ``mentions`` DESC (the live order). ``mentions`` EXACT; ``articles`` the
    upper bound. Counts only, no score.

    ON AN ENGINE ERROR (R194): ``[]`` for an ordinary error (empty on error; the fallback is counted), ``None`` for the
    engine's out-of-memory error (``OutOfMemoryException``), which the serve reads as "answer from the live scan". A FATAL
    engine error also returns ``[]`` here; the serve then drops the instance (``take_serve_fatal``) and goes live.
    """
    sql, params = _top_terms_query(start_day, end_day, kind, limit)
    try:
        rows = con.execute(sql, params).fetchall()
    except Exception as exc:  # noqa: BLE001 - missing/cold rollup -> empty; the engine's memory wall -> live (R194)
        _note_serve_fallback("top-terms", type(exc).__name__, _serve_fatal_kind(type(exc).__name__, (
            _ALLOCATION_FATAL_PHRASE in str(exc))), con)
        return None if type(exc).__name__ == _PLAIN_OOM_CLASS else []
    return [
        {"term": r[0], "normalized": r[1], "kind": r[2], "language": r[3],
         "mentions": int(r[4]), "articles": int(r[5])}
        for r in rows
    ]


#: The one query a finished build is asked before it is served: the 30-day most-mentioned terms, the widest window the
#: Home and Insights polls ask for first. Measured at the 1,004 MB tier (with the one-step grouping the query had then; it now sums per keyword id first, the same text for
#: serve and canary): it needs about 190 MiB over the resident rollup at 12 M mentions, and it is the first query to fail as the corpus grows (16 M), before the cheaper 7-day one.
CANARY_QUERY = "top-terms-30d"
CANARY_DAYS = 30
CANARY_LIMIT = 80
#: The longest the canary may run before it is interrupted and reported inconclusive (it takes under a second when it fits).
CANARY_MAX_S = 60.0


def serve_canary(con, *, today=None, max_s: float = CANARY_MAX_S) -> dict:
    """Ask the finished rollup the question the serve will ask it, once, and say what it cost.

    Returns ``{"query", "outcome", "rows", "resident_mib", "peak_mib", "secs"}``. ``outcome`` is ``"ok"``,
    ``"out-of-memory"`` (the engine's own limit: the rollup cannot answer at this size; a FATAL allocation error
    counts, with ``error_class`` ``"FatalException"``), ``"fatal"`` (any other FATAL engine error: the instance is
    unusable and must not be served) or ``"inconclusive"`` (any other error, or the time cap: nothing is concluded
    from it). Measured, not modelled: a build that fits its limit
    can leave too little room for the query that uses it (2026-10-17: 922 MiB resident of 957.5 at 20 M mentions
    answered nothing). Counts and sizes only."""
    import datetime

    today = today or datetime.date.today()
    sql, params = _top_terms_query(today - datetime.timedelta(days=CANARY_DAYS), None, None, CANARY_LIMIT)
    mem_sql = "SELECT COALESCE(sum(memory_usage_bytes), 0) / 1048576.0 FROM duckdb_memory()"
    out: dict = {"query": CANARY_QUERY, "outcome": "inconclusive", "rows": None, "resident_mib": None,
                 "peak_mib": None, "secs": None}
    peak = [0.0]
    stop = threading.Event()
    try:
        out["resident_mib"] = round(float(con.execute(mem_sql).fetchone()[0]), 1)
        peak[0] = out["resident_mib"]
        watcher = con.cursor()
    except Exception as exc:  # noqa: BLE001 - a diagnostics reading, never a reason to fail the build
        log_failure(_LOG, "rollup serve canary: could not read the resident size", exc, level=logging.DEBUG)
        return out

    def _poll() -> None:
        while not stop.is_set():
            try:
                peak[0] = max(peak[0], float(watcher.execute(mem_sql).fetchone()[0]))
            except Exception:  # noqa: BLE001 - a missed sample is a lower peak, said as such
                pass
            stop.wait(0.02)

    poller = threading.Thread(target=_poll, name="rollup-canary-peak", daemon=True)
    timer = threading.Timer(max_s, lambda: con.interrupt())
    timer.name = "rollup-canary-timer"  # every thread this module starts carries a name: an unnamed one is a Thread-N nobody can attribute
    timer.daemon = True
    started = time.monotonic()
    poller.start()
    timer.start()
    try:
        out["rows"] = len(con.execute(sql, params).fetchall())
        out["outcome"] = "ok"
    except Exception as exc:  # noqa: BLE001 - classified by name, as the build's own limit is
        if type(exc).__name__ == _ALLOCATION_FATAL_CLASS:
            # the instance is invalid afterwards: the memory wall when it said so (a stop), else a failure the caller must not serve
            out["outcome"] = "out-of-memory" if _ALLOCATION_FATAL_PHRASE in str(exc) else "fatal"
            out["error_class"] = _ALLOCATION_FATAL_CLASS
        else:
            out["outcome"] = "out-of-memory" if type(exc).__name__ == "OutOfMemoryException" else "inconclusive"
        if out["outcome"] == "inconclusive":
            log_failure(_LOG, "rollup serve canary: the query failed for another reason", exc, level=logging.WARNING)
    finally:
        timer.cancel()
        stop.set()
        poller.join(timeout=2.0)
        with contextlib.suppress(Exception):
            watcher.close()
        out["secs"] = round(time.monotonic() - started, 2)
        out["peak_mib"] = round(peak[0], 1)
    return out


def compact(con) -> dict:
    """Checkpoint the finished in-memory rollup once, so what it holds is stored compressed (R164).

    A rollup built in memory stays in the engine's uncompressed write buffers until something checkpoints it, and
    nothing does: measured 2026-10-17 at 1,004 MB with no other cursor reading, ``CHECKPOINT`` took under a second and
    brought the resident rollup from 530 to 55 MiB (12 M mentions) and 456 to 73 MiB (16 M), the 30-day top-terms
    query's peak from 701 to 309 MiB at 16 M, and let the all-history top terms answer at 12 M, with identical counts.
    It costs no process memory (the process high-water mark did not move). It needs a little room of its own, so it is
    asked right after the build and before any query.

    Returns ``{"outcome", "compacted", "reason", "resident_before_mib", "resident_after_mib", "secs"}``. ``outcome`` is
    ``"ok"``; ``"out-of-memory"`` (a FATAL allocation error: the memory wall, the instance is invalid); ``"fatal"``
    (any other FATAL error: the instance is unusable and must not be served); or ``"failed"`` (any other error: the
    rollup is intact and serves as it would uncompacted, ``compacted`` false). ``reason`` is the error CLASS name, never
    the engine's text. An ``InterruptException`` is not an outcome: it propagates (see ``_checkpoint``). Counts and sizes only."""
    return _checkpoint(con)


def _checkpoint(con) -> dict:
    """``CHECKPOINT`` once and say how it went, in the shape ``compact`` documents. The one place the statement is run: the build's
    checkpoint before each shard (R169) and the final one (``compact``, R164) both use it, so they classify the engine's answer alike."""
    out: dict = {"outcome": "failed", "compacted": False, "reason": None, "resident_before_mib": None,
                 "resident_after_mib": None, "secs": None}
    before = _read_mib(con)
    out["resident_before_mib"] = None if before is None else round(before, 1)
    started = time.monotonic()
    try:
        con.execute("CHECKPOINT")
    except Exception as exc:  # noqa: BLE001 - classified by name, as the build's own limit is
        out["reason"] = type(exc).__name__
        if out["reason"] in _INTERRUPTED:
            # An interrupt is someone asking the statement to stop, not a checkpoint that failed: carrying on would aggregate every
            # remaining shard (or serve the rollup) after the stop was asked for. It propagates exactly as it does out of the
            # aggregate and the bulk insert (``_NEVER_RETRIED``), for the caller's generic path to end the build.
            raise
        if out["reason"] == _ALLOCATION_FATAL_CLASS:
            out["outcome"] = "out-of-memory" if _ALLOCATION_FATAL_PHRASE in str(exc) else "fatal"
        else:
            log_failure(_LOG, "rollup compact: the checkpoint failed; the rollup serves uncompacted", exc, level=logging.WARNING)
    else:
        out["outcome"] = "ok"
        out["compacted"] = True
        after = _read_mib(con)
        out["resident_after_mib"] = None if after is None else round(after, 1)
    out["secs"] = round(time.monotonic() - started, 2)
    return out


#: ``keyword_daily_parity(scan_bound=...)`` default: the live side is NOT bounded (the old behaviour, right
#: for a rollup compared with a corpus nothing is writing to). ``None`` is a real value there (see below), so
#: "not given" needs its own marker.
_UNBOUNDED = object()


def live_bound_clause(scan_bound) -> tuple[str, dict]:
    """The SQL fragment (and its parameters) that limits the LIVE mentions table to what the build
    that returned ``scan_bound`` could have streamed: the undated rows (phase A) and those dated at or
    before the bound (phase B). ``scan_bound is None`` means no mention was dated when the build began, so
    only the undated rows were in reach. Constant fragment, the value is a bound parameter."""
    if scan_bound is None:
        return "created_at IS NULL", {}
    return "(created_at IS NULL OR created_at <= :scan_bound)", {"scan_bound": scan_bound}


def keyword_daily_parity(
    con, session, *, start_day=None, end_day=None, scan_bound=_UNBOUNDED
) -> dict:
    """Honest parity probe: compare the rollup's windowed counts to the LIVE query, so we
    can PROVE (on a real corpus) that ``mentions`` is exact and the distinct-article count is
    an upper bound whose gap is reported — never hidden. Used by tests + a future diagnostics
    surface. Read-only; counts only.

    ``scan_bound`` (the value ``build_keyword_daily`` returns): compare against the live rows the build could
    have seen, not the rows a concurrent writer committed after it started. Without it a corpus that grows
    during the build shows mismatches that belong to the writer (the 2026-10-16 benchmark: 8,814 of them,
    every one of them rows newer than the build). With it a remaining mismatch is a real defect.

    The direction of every difference is recorded, because the two directions mean different things: a rollup
    BELOW live is a row the build missed, a rollup ABOVE live is a double count, a row deleted after it was
    streamed, or a row changed in place after it was streamed (its ``created_at`` is then past the bound, so the
    bounded live side leaves it out while the rollup still holds the streamed copy): the failure the ``articles``
    upper bound and the epoch guard exist for.
    """
    from sqlalchemy import text as _sql

    from src.analytics.quarantine_scope import NOT_COUNTED_SQL

    roll = windowed_term_counts(con, start_day=start_day, end_day=end_day) or {}  # None (out of memory) reads as before: no rows
    # R101 and R830: the live side leaves quarantined and still-unscreened articles out exactly as the build does.
    clauses = ["observed_on IS NOT NULL", NOT_COUNTED_SQL.removeprefix(" AND ")]
    p: dict = {}
    bounded = scan_bound is not _UNBOUNDED
    if bounded:
        bound_sql, bound_params = live_bound_clause(scan_bound)
        clauses.append(bound_sql)
        p.update(bound_params)
    if start_day is not None:
        clauses.append("observed_on >= :s")
        p["s"] = start_day
    if end_day is not None:
        clauses.append("observed_on <= :e")
        p["e"] = end_day
    live_rows = session.execute(_sql(
        "SELECT keyword_id, SUM(count), COUNT(DISTINCT article_id) FROM keyword_mentions "  # nosec B608 # clauses are constant SQL fragments; every value is a bound :param
        "WHERE " + " AND ".join(clauses) + " GROUP BY keyword_id"
    ), p).fetchall()
    live = {int(r[0]): (int(r[1]), int(r[2])) for r in live_rows}

    mention_mismatches = 0
    rollup_below = 0
    rollup_above = 0
    distinct_over_count_keywords = 0
    distinct_over_count_total = 0
    distinct_below_keywords = 0
    for kid, (lm, la) in live.items():
        rm, ra = roll.get(kid, (0, 0))
        if rm != lm:
            mention_mismatches += 1
            if rm < lm:
                rollup_below += 1
            else:
                rollup_above += 1
        if ra < la:
            distinct_below_keywords += 1  # a rollup distinct count must NEVER be below live
        if ra > la:  # over-count only: the rollup ABOVE live; the rollup below live is distinct_below_keywords
            distinct_over_count_keywords += 1
            distinct_over_count_total += ra - la
    # Keywords the rollup holds and the live window no longer does (deleted after they were streamed): the
    # live loop above cannot see them, and they are exactly the "rollup above live" direction.
    rollup_only = sum(1 for kid in roll if kid not in live)
    mention_mismatches += rollup_only
    rollup_above += rollup_only
    return {
        "keywords_compared": len(live),
        "mentions_exact": mention_mismatches == 0,
        "mention_mismatches": mention_mismatches,
        # which way the mentions differ: rollup < live (a row the build did not see) or rollup > live (a double
        # count, or a row deleted after it was streamed, including keywords only the rollup still holds)
        "mention_mismatch_rollup_below": rollup_below,
        "mention_mismatch_rollup_above": rollup_above,
        "rollup_only_keywords": rollup_only,
        "distinct_upper_bound_holds": distinct_below_keywords == 0,
        "distinct_below_keywords": distinct_below_keywords,
        "distinct_over_count_keywords": distinct_over_count_keywords,
        "distinct_over_count_total": distinct_over_count_total,
        "bounded_by_scan_bound": bounded,
        "scan_bound": (None if not bounded or scan_bound is None else str(scan_bound)),
        "method": (
            "keyword_daily windowed counts vs the live keyword_mentions aggregation. "
            "mentions (SUM(count)) is exact; articles (SUM(articles_on_day)) is an upper "
            "bound on COUNT(DISTINCT article_id) — the gap is the count of (keyword,article) "
            "pairs observed on more than one day, reported here, never hidden."
        ),
    }


# --------------------------------------------------------------------------- #
# D3 — incremental refresh + the corpus-epoch guard (the correctness-critical part;
# docs/design/SCALING_DERIVED_LAYER_1000X.md). Keeps the rollup fresh WITHOUT a full
# rebuild every pass, while a re-index can never make it double-count.
#
# THE TRAP (grounded in this repo): ``index_article`` REWRITES an article's mentions (store.py;
# since 2026-10-06 only the difference -- a changed row is updated in place under its OLD id, a
# gone one deleted, a new one inserted -- where it used to delete and re-insert
# every row). So an id-watermark MERGE-ADD (tail = ``id > last_mention_id``)
# is correct ONLY for APPEND — a brand-new article's mentions carry strictly higher ids the
# tail captures once. EVERY path that re-runs ``index_article`` over an EXISTING article
# (reindex_all_batch / reindex_articles / reindex_imported_articles [restore] / clean-up-
# keywords) AND ``prune_orphan_keywords`` (deletes rows) leaves the OLD contribution in the
# rollup: a row changed in place keeps its id, below the tail, and is never seen (a stale
# number), and a row deleted and inserted again would be counted twice (a doubled one). So those
# mutators bump a CORPUS EPOCH; a changed epoch forces a FULL rebuild, never an incremental
# merge. Normal new-article ingest does NOT bump the epoch (else we full-rebuild every pass).
#
# The epoch itself lives on the CANONICAL side and is passed in here — this module owns only
# the refresh DECISION + the merge. Wiring the canonical epoch counter into the mutators, and
# wiring the serve into the hot read path behind the ``built_epoch == corpus_epoch`` guard,
# are the next slice; this one builds + proves the incremental algorithm in-memory (the design
# mandate), dormant at runtime.


def _table_present(con, name: str) -> bool:
    try:
        row = con.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = ?", [name]
        ).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001 - catalog unavailable -> treat as absent
        return False


def _upsert_keyword_meta(con, session, keyword_ids: list[int]) -> int:
    """Add ``keyword_meta`` rows for keyword ids not already projected (new keywords that
    first appear in an incremental tail). Existing rows are LEFT unchanged — an incremental
    merge is APPEND-only (the epoch guard forces a full rebuild when a keyword's metadata
    could have changed via re-index), so a present row is already current."""
    from src.analytics.queries import kind_of
    from src.database.models import Keyword

    added = 0
    for i in range(0, len(keyword_ids), 900):  # bounded IN() (SQLite variable limit)
        chunk = keyword_ids[i : i + 900]
        kws = session.query(Keyword).filter(Keyword.id.in_(chunk)).all()
        rows = [
            (int(kw.id), kw.normalized_term, kw.term, kind_of(kw),
             bool(kw.is_entity), kw.entity_type, kw.language)
            for kw in kws
        ]
        if not rows:
            continue
        con.execute("CREATE OR REPLACE TEMP TABLE _new_meta ("
                    "keyword_id BIGINT, normalized_term VARCHAR, term VARCHAR, kind VARCHAR, "
                    "is_entity BOOLEAN, entity_type VARCHAR, language VARCHAR)")
        _bulk_insert(con, "_new_meta", _META_TYPES, rows)
        con.execute(
            "INSERT INTO keyword_meta SELECT n.* FROM _new_meta n "
            "WHERE NOT EXISTS (SELECT 1 FROM keyword_meta m WHERE m.keyword_id = n.keyword_id)"
        )
        con.execute("DROP TABLE _new_meta")
        added += len(rows)
    return added


def refresh_keyword_daily(con, session, *, corpus_epoch: int, batch_size: int = 50_000, on_batch=None) -> dict:
    """Bring ``keyword_daily`` up to date. FULL rebuild when the corpus epoch changed since
    the last build (a re-index / prune / restore happened) or there is no usable prior build;
    otherwise an INCREMENTAL merge of the new mention tail.

    ``corpus_epoch`` is supplied by the caller from the canonical side (the value bumped by
    the re-index/prune/restore mutators). Returns ``{mode: 'full'|'incremental', ...}``.

    Incremental correctness: the tail (``id > last_mention_id``) contains only APPENDED
    mentions (the epoch guard rules out a re-index), so each carries a NEW ``(keyword,
    article)`` pair and a fresh higher id — merge-ADD into the per-day rollup is exact
    (mentions summed; per-day distinct articles summed, disjoint from existing days by the
    unique-pair invariant). Undated tail rows are skipped but the watermark still advances
    past them (never re-scanned).

    ``on_batch(stage, rows_done)`` is the caller's hook, the one :func:`build_keyword_daily` takes: after every batch of the tail
    (``"mentions"``) and once before the merge begins (``"aggregate"``), so a caller that compares the library's generation there stops
    the refresh BEFORE anything is merged (the merge is not transactional: a stop after its first statement and before the watermark moves
    would be added twice by the next refresh). A raise there drops the stage table and propagates. The full path passes it on for the stages
    BEFORE its swap-in only (``"mentions"``, ``"aggregate"``): its ``"keywords"`` stage runs after the new ``keyword_daily`` replaced the old one
    and while ``keyword_meta`` is being rebuilt, so a stop there would leave a store that is served with most terms missing; that stage is not
    hooked here (a stated limit: the caller's final comparison stops the store being RECORDED as serving and voids ``built_epoch``, so the next
    refresh is a full rebuild even at an equal corpus epoch; the ``keyword_meta`` rows read after the swap stay written until then).

    The full rebuild voids a standing ``built_epoch`` before it starts, for the same reason (its swap-in, ``keyword_meta`` fill and watermark are
    separate commits). The incremental merge voids ``built_epoch`` before its first write and restores it after the watermark moves, so a merge that stops
    half-way (an error, MemoryError, a kill) is followed by a full rebuild, never by a second addition of the same tail.
    """
    ensure_store_meta(con)
    built_epoch = _get_meta(con, "keyword_daily.built_epoch")
    needs_full = (
        built_epoch is None
        or not _table_present(con, "keyword_daily")
        or not _table_present(con, "keyword_meta")
        or int(built_epoch) == VOIDED_BUILT_EPOCH
        or int(built_epoch) != int(corpus_epoch)
    )
    if needs_full:
        def _before_swap_in(stage: str, rows_done: int) -> None:
            if on_batch is not None and stage != "keywords":
                on_batch(stage, rows_done)

        # A stamp that vouches (here: equal to the corpus epoch, with a table missing, e.g. a store from before ``keyword_meta`` existed) must
        # not outlive the first write. The build swaps the new ``keyword_daily`` in, then fills ``keyword_meta`` and only then moves the
        # watermark: a stop in between would leave the stamp valid over the OLD watermark and tables that are both present, and the next
        # refresh would merge the tail the new table already holds. The stamp is put back below, after the build.
        if built_epoch is not None and int(built_epoch) != VOIDED_BUILT_EPOCH:
            _set_meta(con, "keyword_daily.built_epoch", VOIDED_BUILT_EPOCH)
        tally = build_keyword_daily(con, session, batch_size=batch_size, on_batch=_before_swap_in)
        _set_meta(con, "keyword_daily.built_epoch", int(corpus_epoch))
        return {"mode": "full", "corpus_epoch": int(corpus_epoch), **tally}

    # -- INCREMENTAL: merge only the tail (id > watermark) ------------------------------- #
    from sqlalchemy import text as _sql

    from src.analytics.quarantine_scope import not_counted_article_ids

    last_id = int(_get_meta(con, "keyword_daily.last_mention_id") or 0)

    # PR-D / W1 fix-forward (mandatory 4-lens adversarial skeptic matrix,
    # transactional-semantics finding #3, MEDIUM): this incremental scan used to hold
    # ONE open cursor across the WHOLE tail (`result = session.execute(...)` then a
    # raw `while True: chunk = result.fetchmany(batch_size)` loop -- no `.close()`, no
    # intervening `session.commit()`) -- the exact WAL-pinning shape
    # `build_keyword_daily` (D2) was fixed for above; on a live corpus a large tail can
    # hold this open for long enough to pin the WAL read-mark for the whole scan.
    # Fixed by adopting the SAME proven streaming-keyset shape: each batch is its own
    # bounded query, drained via `.fetchall()` and explicitly `.close()`d before the
    # next batch's query is issued, with a `session.commit()` between batches to
    # actually release the read-mark (a bare commit while the Result stays open does
    # NOT release it -- see `build_keyword_daily`'s docstring for the deterministic
    # proof).
    #
    # A `scan_bound = MAX(created_at)` captured ONCE, before the loop, is layered on
    # top of the `id > :lo` tail filter as defense-in-depth (the same D2/W2
    # composite-key protection, applied here for the sub-case it closes): a mention
    # re-indexed to a FRESH id above `last_id` DURING this multi-batch scan gets a
    # `created_at` strictly AFTER `scan_bound` (the reinsert happens during, never
    # before, the scan started) and is therefore excluded from THIS refresh -- picked
    # up cleanly on the NEXT incremental call once its own `scan_bound` moves past it
    # -- rather than risking inclusion (or a moving-cursor drop) at an unstable moment
    # mid-scan.
    #
    # KNOWN, ACCEPTED RESIDUAL (stated so it is never mistaken for full coverage): a
    # re-index that reuses a rowid AT OR BELOW `last_id` is invisible to the
    # `id > :lo` tail filter regardless of the `scan_bound` bound -- the incremental
    # path's whole invariant ("the tail contains only APPENDED mentions") rests on the
    # CALLER's corpus-epoch guard (a re-index/prune/restore bumps the epoch, forcing a
    # FULL rebuild with a fresh scan instead of an incremental merge, per this
    # function's own docstring); this refresh does not itself re-derive that
    # guarantee -- it only hardens the transactional shape and the one sub-case a
    # `scan_bound` upper bound can close on its own.
    scan_bound = session.execute(_sql("SELECT MAX(created_at) FROM keyword_mentions")).scalar()
    if scan_bound is None:
        # No mentions at all (e.g. a corpus that was just pruned to empty) -- nothing
        # to stream; the watermark stays put.
        return {"mode": "incremental", "merged_days": 0, "new_keywords": 0,
                "last_mention_id": last_id, "corpus_epoch": int(corpus_epoch)}
    _EPOCH = "1970-01-01 00:00:00"  # the COALESCE sentinel for a NULL created_at

    con.execute("CREATE OR REPLACE TABLE keyword_daily_stage "
                "(keyword_id BIGINT, day VARCHAR, cnt BIGINT, article_id BIGINT)")
    quarantined = not_counted_article_ids(session)  # R101, as in the full build: a tail row of a quarantined article is left out
    streamed_any = False
    streamed_rows = 0
    max_streamed_id = last_id
    cursor_ts: str | None = None  # None == "before the first row" (no lower bound yet)
    cursor_id = last_id

    def _hook(stage: str) -> None:
        if on_batch is None:
            return
        try:
            on_batch(stage, streamed_rows)
        except BaseException:
            with contextlib.suppress(Exception):
                con.execute("DROP TABLE IF EXISTS keyword_daily_stage")
            raise

    while True:
        base = (
            "SELECT id, keyword_id, observed_on, count, article_id, created_at "
            "FROM keyword_mentions "
            "WHERE id > :lo AND COALESCE(created_at, :epoch) <= :bound "
        )
        params: dict = {
            "lo": last_id, "epoch": _EPOCH, "bound": scan_bound, "batch_size": batch_size,
        }
        if cursor_ts is None:
            sql = base + "ORDER BY COALESCE(created_at, :epoch), id LIMIT :batch_size"
        else:
            sql = base + (
                "AND (COALESCE(created_at, :epoch) > :cursor_ts "
                "OR (COALESCE(created_at, :epoch) = :cursor_ts AND id > :cursor_id)) "
                "ORDER BY COALESCE(created_at, :epoch), id LIMIT :batch_size"
            )
            params["cursor_ts"] = cursor_ts
            params["cursor_id"] = cursor_id
        result = session.execute(_sql(sql), params)
        chunk = result.fetchall()
        # Close -- never just commit -- to actually release the WAL read-mark (see
        # the note above + build_keyword_daily's docstring for the empirical proof).
        result.close()
        if not chunk:
            break
        streamed_any = True
        streamed_rows += len(chunk)
        dated_rows = [
            (int(r[1]), str(r[2])[:10], int(r[3]), int(r[4]))
            for r in chunk if r[2] is not None and int(r[4]) not in quarantined
        ]
        if dated_rows:
            _bulk_insert(con, "keyword_daily_stage", _STAGE_TYPES, dated_rows)
        # The watermark tracks the MAX id seen across the WHOLE batch (dated or not)
        # -- ordering is by (created_at, id), so the LAST row in a batch is not
        # necessarily the one with the largest raw id.
        max_streamed_id = max(max_streamed_id, max(int(r[0]) for r in chunk))
        last = chunk[-1]
        cursor_ts = last[5] if last[5] is not None else _EPOCH
        cursor_id = int(last[0])
        # Release the transaction this batch's read opened before the next
        # (already-closed) batch query -- the keyset-pagination fix.
        session.commit()
        _hook("mentions")

    if not streamed_any:
        con.execute("DROP TABLE keyword_daily_stage")
        return {"mode": "incremental", "merged_days": 0, "new_keywords": 0,
                "last_mention_id": last_id, "corpus_epoch": int(corpus_epoch)}
    _hook("aggregate")  # the last point before the merge writes: nothing is merged yet

    con.execute(
        "CREATE OR REPLACE TABLE keyword_daily_tail AS "
        "SELECT keyword_id, CAST(day AS DATE) AS day, SUM(cnt) AS mentions, "
        "COUNT(DISTINCT article_id) AS articles_on_day "
        "FROM keyword_daily_stage GROUP BY keyword_id, CAST(day AS DATE)"
    )
    # The merge below is not transactional (each statement autocommits) and the watermark moves last, so a failure -- or a kill -- after
    # the UPDATE and before the watermark leaves rows added that the next refresh would add AGAIN. ``built_epoch`` is voided before the
    # first write and put back after the watermark: whatever stops the merge in between (a DuckDB error, MemoryError, a SQLAlchemy error
    # in the keyword_meta upsert, a process kill) leaves it voided, so the next refresh is a full rebuild. If the voiding write itself fails, the merge never starts.
    _set_meta(con, "keyword_daily.built_epoch", VOIDED_BUILT_EPOCH)
    # Portable MERGE: add to matched (keyword, day) rows, insert the rest.
    con.execute(
        "UPDATE keyword_daily d SET mentions = d.mentions + t.mentions, "
        "articles_on_day = d.articles_on_day + t.articles_on_day "
        "FROM keyword_daily_tail t WHERE d.keyword_id = t.keyword_id AND d.day = t.day"
    )
    con.execute(
        "INSERT INTO keyword_daily "
        "SELECT keyword_id, day, mentions, articles_on_day FROM keyword_daily_tail t "
        "WHERE NOT EXISTS (SELECT 1 FROM keyword_daily d "
        "WHERE d.keyword_id = t.keyword_id AND d.day = t.day)"
    )
    merged_days = con.execute("SELECT COUNT(*) FROM keyword_daily_tail").fetchone()[0]
    tail_kids = [int(r[0]) for r in
                 con.execute("SELECT DISTINCT keyword_id FROM keyword_daily_stage").fetchall()]
    new_keywords = _upsert_keyword_meta(con, session, tail_kids)
    con.execute("DROP TABLE keyword_daily_stage")
    con.execute("DROP TABLE keyword_daily_tail")
    _set_meta(con, "keyword_daily.last_mention_id", max_streamed_id)
    _set_meta(con, "keyword_daily.built_epoch", int(corpus_epoch))  # equal to the stored one: this branch runs only when it matched
    return {"mode": "incremental", "merged_days": int(merged_days),
            "new_keywords": int(new_keywords), "last_mention_id": max_streamed_id,
            "corpus_epoch": int(corpus_epoch)}


def refresh_persisted_read_model(session, passphrase: str | None = None) -> dict:
    """Maintain the read-model in the background — ONLY when the store is PERSISTED.

    Called where ``warm_cache`` runs (off the request path). Persisting the read-model is
    worthwhile only when it SURVIVES the process (the encrypted persisted store); an
    in-memory store is rebuilt per process, so building it in the background would be
    wasted work — hence the in-memory case is a deliberate no-op. Best-effort: a failure
    never breaks the pass; the canonical store remains the source of truth. Returns a
    small status dict.
    """
    if not duckdb_available() or os.getenv("OO_COLUMNAR") == "0":
        return {"skipped": "unavailable"}
    if not (passphrase and secure_crypto_available()):
        return {"skipped": "in-memory"}  # nothing to persist across restarts
    con = None
    try:
        con = connect(passphrase=passphrase)
        if con is None:
            return {"skipped": "unavailable"}
        rows = build_keyword_read_model(con, session)
        return {"persisted": True, "keyword_agg_rows": rows}
    except Exception as exc:  # noqa: BLE001 - a background accelerator must never break a pass
        log_failure(_LOG, "columnar read-model refresh failed", exc, passphrase, level=logging.WARNING)
        return {"skipped": "error"}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- #
# D4 — the ``source_coverage`` per-country rollup (scaling 5A-bis;
# docs/design/SCALING_DERIVED_LAYER_1000X.md).
#
# The choropleth map endpoint (``queries.source_country_counts``) re-scans the ARTICLES
# table (per-country article count + mean tone via a source-country join) plus the sources
# and mention tables on EVERY read. Unlike ``keyword_daily`` (millions of per-day rows),
# the source-coverage RESULT is tiny (one row per country), so the honest win here is
# RESULT-CACHING, not a columnar scan: build the small per-country aggregate ONCE (with
# SQLite's native GROUP BY — faster than marshalling every row to Python) and cache it in
# the derived store, so repeated map reads hit the cached rows instead of re-scanning.
#
# This is the D4 analog of D2/D3: keyed by the corpus epoch (so a re-index/prune/restore
# forces a rebuild) AND by the article/mention id watermarks (so ordinary new-ingest is
# picked up). FULL rebuild only — the result set is small, so there is no incremental
# merge to get wrong. Parity is by construction (same GROUP BY as the live query) and
# proven by :func:`source_coverage_parity`. HONESTY: counts only, no score; mean tone is
# stored as (sum, n) so a country with no scored (English) article reports None honestly;
# a country-less source/article goes to the '' unlocated bucket, never guessed onto a map.
#
# Like D2/D3 it is built + proven, dormant at runtime: the live map endpoint is NOT wired
# to it yet (offline the store is in-memory = a per-process rebuild = no runtime gain; the
# durability win lands with the persisted store, D1). The canonical store stays the source
# of truth; a cold/missing rollup means the seam falls back to the live query.

_SOURCE_COVERAGE_DDL = (
    "CREATE OR REPLACE TABLE source_coverage ("
    "country VARCHAR, sources BIGINT, articles BIGINT, keyword_mentions BIGINT, "
    "sentiment_sum DOUBLE, sentiment_n BIGINT)"
)


def _norm_cc(cc) -> str:
    """Normalise a country code the same way the live query does (trim + lowercase; a
    country-less source/article -> the '' unlocated bucket, never guessed onto a map)."""
    return (cc or "").strip().lower()


def _coverage_slice_signature(session) -> str:
    """R831: what the aggregate slice leaves out, as two index-only counts (quarantined articles; articles queued for
    screening). A build records it and a refresh rebuilds when it moved, so a screening that judges an import's articles
    brings them into the map without waiting for new ingest."""
    from sqlalchemy import func, select

    from src.analytics.quarantine_scope import pending_ids_select
    from src.database.models import Article

    q = session.execute(select(func.count(Article.id)).where(Article.quarantined.is_(True))).scalar() or 0
    try:
        p = session.execute(select(func.count()).select_from(pending_ids_select().subquery())).scalar() or 0
    except Exception:  # noqa: BLE001 - a store without the queue has nothing queued
        p = 0
    # R856 (4): the articles of a source whose delete is open leave the slice too. Appended only when there are any, so a
    # corpus with no delete open keeps the signature it had and no map is rebuilt for this change.
    try:
        from src.analytics.quarantine_scope import deleting_ids_select

        d = session.execute(select(func.count()).select_from(deleting_ids_select().subquery())).scalar() or 0
    except Exception:  # noqa: BLE001 - a store without the table has no delete open
        d = 0
    return f"{int(q)}:{int(p)}" + (f":{int(d)}" if d else "")


def build_source_coverage(con, session) -> dict:
    """(Re)build the per-country ``source_coverage`` rollup — the FULL build (D4).

    Aggregates the choropleth measures with SQLite's native GROUP BY (one pass each, kept
    in C — faster than streaming every article row to Python) and CACHES the small
    per-country result in the derived store: sources per catalogued country, articles +
    mean-tone (as sum+n) via the source-country join, and keyword mentions per denormalised
    mention country. Records the article + mention id watermarks + as_of so
    :func:`refresh_source_coverage` can decide full-vs-skip. Counts only, no score.
    """
    from datetime import UTC, datetime

    from sqlalchemy import func
    from sqlalchemy import text as _sql

    from src.analytics.quarantine_scope import not_counted
    from src.database.derived_views import KeywordMentionRead
    from src.database.models import Article, Source

    ensure_store_meta(con)
    slice_sig = _coverage_slice_signature(session)

    # Sources per catalogued country (tiny table).
    src_by_cc: dict[str, int] = {}
    for cc, n in session.query(Source.country, func.count(Source.id)).group_by(Source.country):
        src_by_cc[_norm_cc(cc)] = src_by_cc.get(_norm_cc(cc), 0) + int(n or 0)

    # Articles + mean tone per source-country, in ONE scan (avg ignores NULL scores;
    # count(sentiment_score) is the scored/English subset size). Same shape the live
    # ``source_country_counts`` uses, so the rollup is byte-identical by construction.
    art_by_cc: dict[str, tuple[int, float, int]] = {}
    for cc, n, tone_sum, tone_n in session.query(
        Source.country,
        func.count(Article.id),
        func.sum(Article.sentiment_score),
        func.count(Article.sentiment_score),
    ).join(Article, Article.source_id == Source.id).filter(not_counted(Article.id)).group_by(Source.country):  # R831
        key = _norm_cc(cc)
        cur = art_by_cc.get(key, (0, 0.0, 0))
        art_by_cc[key] = (
            cur[0] + int(n or 0),
            cur[1] + float(tone_sum or 0.0),
            cur[2] + int(tone_n or 0),
        )

    # Keyword mentions per denormalised source-country (index scan; no article decrypt).
    kw_by_cc: dict[str, int] = {}
    # The read seam (R96): a reader reads the mentions through KeywordMentionRead, never the write model.
    for cc, n in session.query(KeywordMentionRead.country, func.count()).filter(
        not_counted(KeywordMentionRead.article_id)  # R831
    ).group_by(
        KeywordMentionRead.country
    ):
        kw_by_cc[_norm_cc(cc)] = kw_by_cc.get(_norm_cc(cc), 0) + int(n or 0)

    countries = set(src_by_cc) | set(art_by_cc) | set(kw_by_cc)
    rows = []
    for cc in countries:
        arts = art_by_cc.get(cc, (0, 0.0, 0))
        rows.append((cc, int(src_by_cc.get(cc, 0)), int(arts[0]), int(kw_by_cc.get(cc, 0)),
                     float(arts[1]), int(arts[2])))

    con.execute(_SOURCE_COVERAGE_DDL)
    if rows:
        con.executemany("INSERT INTO source_coverage VALUES (?, ?, ?, ?, ?, ?)", rows)

    max_art = session.execute(_sql("SELECT MAX(id) FROM articles")).scalar()
    max_men = session.execute(_sql("SELECT MAX(id) FROM keyword_mentions")).scalar()
    as_of = datetime.now(UTC).isoformat(timespec="seconds")
    _set_meta(con, "source_coverage.last_article_id", int(max_art or 0))
    _set_meta(con, "source_coverage.last_mention_id", int(max_men or 0))
    _set_meta(con, "source_coverage.as_of", as_of)
    _set_meta(con, "source_coverage.slice", slice_sig)
    return {
        "rows": len(rows),
        "countries": len([r for r in rows if r[0]]),  # excludes the '' unlocated bucket
        "last_article_id": int(max_art or 0),
        "last_mention_id": int(max_men or 0),
        "as_of": as_of,
    }


def refresh_source_coverage(con, session, *, corpus_epoch: int) -> dict:
    """Bring ``source_coverage`` up to date. FULL rebuild when the corpus epoch changed
    (a re-index / prune / restore), when ordinary ingest advanced the article/mention id
    watermark, or when there is no usable prior build. Otherwise a no-op (fresh).

    The result set is tiny, so a rebuild is cheap and there is no incremental merge to get
    wrong — the epoch/watermark decision keeps it fresh without re-scanning on every serve.
    Returns ``{mode: 'full'|'fresh', ...}``.
    """
    from sqlalchemy import text as _sql

    ensure_store_meta(con)
    built_epoch = _get_meta(con, "source_coverage.built_epoch")
    last_art = int(_get_meta(con, "source_coverage.last_article_id") or -1)
    last_men = int(_get_meta(con, "source_coverage.last_mention_id") or -1)
    cur_art = int(session.execute(_sql("SELECT MAX(id) FROM articles")).scalar() or 0)
    cur_men = int(session.execute(_sql("SELECT MAX(id) FROM keyword_mentions")).scalar() or 0)
    needs_full = (
        built_epoch is None
        or not _table_present(con, "source_coverage")
        or int(built_epoch) != int(corpus_epoch)
        or cur_art != last_art
        or cur_men != last_men
        or _get_meta(con, "source_coverage.slice") != _coverage_slice_signature(session)  # R831
    )
    if not needs_full:
        return {"mode": "fresh", "corpus_epoch": int(corpus_epoch)}
    tally = build_source_coverage(con, session)
    _set_meta(con, "source_coverage.built_epoch", int(corpus_epoch))
    return {"mode": "full", "corpus_epoch": int(corpus_epoch), **tally}


def source_coverage_rows(con) -> list[dict]:
    """The cached per-country coverage rows from the rollup — the serve primitive.

    Shape mirrors ``queries.source_country_counts`` per-country rows: ``{country, sources,
    articles, keywords, sentiment, sentiment_n}`` where ``sentiment`` is the mean over the
    scored subset (None when no scored/English article — never a fabricated zero) and the
    '' country is the unlocated bucket. Returns ``[]`` if the rollup is absent (caller
    falls back to the live query). Counts only, no score.
    """
    try:
        out = con.execute(
            "SELECT country, sources, articles, keyword_mentions, sentiment_sum, "
            "sentiment_n FROM source_coverage"
        ).fetchall()
    except Exception:  # noqa: BLE001 - missing/cold rollup -> fall back to live
        return []
    rows = []
    for cc, sources, articles, kw, tone_sum, tone_n in out:
        n = int(tone_n or 0)
        rows.append({
            "country": cc,
            "sources": int(sources or 0),
            "articles": int(articles or 0),
            "keywords": int(kw or 0),
            "sentiment": round(float(tone_sum) / n, 3) if n else None,
            "sentiment_n": n,
        })
    return rows


def source_coverage_parity(con, session) -> dict:
    """Honest parity probe: compare the rollup's per-country coverage to the LIVE
    ``queries.source_country_counts`` query, so a test can PROVE (on a real corpus) that
    the cache is byte-faithful — the counts must match exactly (both derive from the same
    GROUP BY). Read-only; counts only, no score.
    """
    from src.analytics.queries import source_country_counts

    live = source_country_counts(session)
    live_by_cc: dict[str, dict] = {r["country"]: r for r in live["by_country"]}
    # Fold the live 'unlocated' bucket into the '' key for a like-for-like comparison.
    unloc = live["unlocated"]
    live_by_cc[""] = {"country": "", "sources": unloc["sources"], "articles": unloc["articles"],
                      "keywords": unloc["keywords"], "sentiment": None, "sentiment_n": 0}

    roll_by_cc = {r["country"]: r for r in source_coverage_rows(con)}
    mismatches = 0
    checked = 0
    for cc, lr in live_by_cc.items():
        rr = roll_by_cc.get(cc)
        if cc == "" and lr["sources"] == 0 and lr["articles"] == 0 and lr["keywords"] == 0:
            continue  # no unlocated data on either side -> nothing to compare
        checked += 1
        if rr is None or (rr["sources"], rr["articles"], rr["keywords"]) != (
            lr["sources"], lr["articles"], lr["keywords"]
        ):
            mismatches += 1
    return {
        "countries_compared": checked,
        "counts_match": mismatches == 0,
        "mismatches": mismatches,
        "method": (
            "source_coverage rollup per-country {sources, articles, keyword mentions} vs "
            "the live source_country_counts aggregation. Both derive from the same GROUP BY, "
            "so the counts must match exactly. Counts only, no score."
        ),
    }
