"""Reed-Solomon erasure parity over backup volumes (slice 2 of "volumes + parity").

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Slice 1 split a backup into independently-authenticated <600 MB volumes and named the
exact corrupt/missing ones. This adds the RECOVERY the maintainer chose (2026-06-24): a
systematic MDS Reed-Solomon code over GF(2^8) produces M parity volumes such that ANY
corrupt/lost volume — INCLUDING a corpus volume — can be rebuilt, as long as no more
than M of the (N data + M parity) volumes are missing/corrupt at once. So a single SQLite
corpus, monolithic on its own, genuinely survives partial corruption once parity exists.

Layering: parity operates on the opaque CIPHERTEXT of the volumes (the .ooenc files), so
it is independent of the encryption — a rebuilt volume is then decrypted + GCM-verified by
the normal path, and its manifest SHA-256 confirms the reconstruction.

Performance: GF(2^8) arithmetic over multi-GB volumes is vectorised with numpy (a 256x256
multiply table + XOR over uint8 arrays). numpy is the ``[analysis]`` extra, so this module
imports WITHOUT it and degrades honestly: ``parity_available()`` is False on a core install
(the backup is then volumes-only; recovery of a corrupt volume is unavailable, reported
loudly — never a silent partial restore). The small matrix algebra (Cauchy build + inverse)
is exact-integer pure Python.

BOUNDED RAM (P0.1, 2026-07-09): the first implementation loaded EVERY volume into RAM at
once (N x 512 MiB = the whole archive — the 11.7 GB field corpus alone exceeds the 10 GB
field VM, so parity itself was an OOM on the very path meant to save the corpus). Encoding
and recovery now work in fixed-size BANDS across the stripe: memory is (m_parity + 1) bands
for encode and (n_erased + 1) bands for decode — a few hundred MiB regardless of corpus
size. The GF math is bytewise, so banding changes no output byte (the parity files are
bit-identical to the whole-stripe computation).
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from src.backup.regular_file import NotARegularFile, create_new, open_regular, replace_with
from src.backup.volumes import (
    MANIFEST_NAME,
    VolumeError,
    _digest_matches,
    _plain_volume_name,
    _sha256_file,
    listed_bytes,
    load_manifest,
)
from src.monitoring import sentence

PARITY_KIND = "oo-parity-1"
_GF_LIMIT = 256  # GF(2^8): at most 255 data+parity volumes (128 GiB at 512 MiB volumes)
# Stripe band processed per pass. Encode holds (m+1) bands, decode (erased+1) bands —
# the bound that keeps parity off the OOM path regardless of corpus size.
_BAND_BYTES_DEFAULT = 32 * 1024 * 1024


# --------------------------------------------------------------------------- #
#  GF(2^8) arithmetic (generator polynomial 0x11d, the standard RS/AES field)
# --------------------------------------------------------------------------- #
def _gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_EXP, _LOG = _gf_tables()


def _gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _EXP[_LOG[a] + _LOG[b]]


def _gf_inv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError("GF(2^8): 0 has no inverse")
    return _EXP[255 - _LOG[a]]


def _cauchy(m: int, n: int) -> list[list[int]]:
    """An m x n Cauchy matrix over GF(2^8): G[j][k] = 1 / ((n+j) XOR k). With the data
    using the identity rows e_0..e_{n-1}, the full (n+m) x n generator is MDS, so ANY n
    of its rows are invertible -> any M erasures (data or parity) are recoverable."""
    return [[_gf_inv((n + j) ^ k) for k in range(n)] for j in range(m)]


def _mat_inv(mat: list[list[int]]) -> list[list[int]]:
    """Gauss-Jordan inverse over GF(2^8) (subtraction is XOR). ``mat`` is n x n."""
    n = len(mat)
    a = [row[:] + [1 if i == j else 0 for j in range(n)] for i, row in enumerate(mat)]
    for col in range(n):
        piv = next((r for r in range(col, n) if a[r][col] != 0), None)
        if piv is None:
            raise ValueError("singular matrix (should not happen for a Cauchy/MDS code)")
        a[col], a[piv] = a[piv], a[col]
        inv = _gf_inv(a[col][col])
        a[col] = [_gf_mul(inv, v) for v in a[col]]
        for r in range(n):
            if r != col and a[r][col] != 0:
                f = a[r][col]
                a[r] = [a[r][j] ^ _gf_mul(f, a[col][j]) for j in range(2 * n)]
    return [row[n:] for row in a]


# --------------------------------------------------------------------------- #
#  numpy fast path
# --------------------------------------------------------------------------- #
def parity_available() -> bool:
    """True when numpy is importable (the [analysis] extra) -> parity can be computed."""
    try:
        import numpy  # noqa: F401
    except ImportError:
        return False
    return True


def _np() -> Any:
    try:
        import numpy as np
    except ImportError:  # pragma: no cover - guarded by parity_available()
        raise VolumeError(
            "parity needs numpy (the 'analysis' extra); this build is volumes-only"
        ) from None
    return np


_MUL_TABLE: Any = None


def _mul_table() -> Any:
    """A cached 256x256 GF multiply table as a numpy uint8 array: MUL[s][v] = s*v."""
    global _MUL_TABLE
    if _MUL_TABLE is None:
        np = _np()
        t = np.zeros((256, 256), dtype=np.uint8)
        for s in range(1, 256):
            ls = _LOG[s]
            for v in range(1, 256):
                t[s, v] = _EXP[ls + _LOG[v]]
        _MUL_TABLE = t
    return _MUL_TABLE


def _encode(data: list[Any], m: int) -> list[Any]:
    """Encode m parity arrays from n equal-length uint8 data arrays."""
    np = _np()
    n = len(data)
    length = int(data[0].size)
    g = _cauchy(m, n)
    mul = _mul_table()
    out = []
    for j in range(m):
        acc = np.zeros(length, dtype=np.uint8)
        for k in range(n):
            coef = g[j][k]
            if coef:
                acc ^= mul[coef][data[k]]
        out.append(acc)
    return out


def _decode(present: dict[int, Any], n: int, m: int, erased_data: list[int]) -> dict[int, Any]:
    """Reconstruct the erased DATA arrays from >= n present arrays (data rows are the
    identity 0..n-1, parity rows are n..n+m-1)."""
    np = _np()
    g = _cauchy(m, n)

    def row(i: int) -> list[int]:
        return [1 if c == i else 0 for c in range(n)] if i < n else g[i - n]

    chosen = sorted(present)[:n]
    inv = _mat_inv([row(i) for i in chosen])
    mul = _mul_table()
    length = int(next(iter(present.values())).size)
    out: dict[int, Any] = {}
    for k in erased_data:
        acc = np.zeros(length, dtype=np.uint8)
        for ri, r in enumerate(chosen):
            coef = inv[k][ri]
            if coef:
                acc ^= mul[coef][present[r]]
        out[k] = acc
    return out


# --------------------------------------------------------------------------- #
#  File-level: write parity for a volume set, and recover corrupt volumes
#  (band-wise: bounded RAM regardless of archive size — see the module docstring)
# --------------------------------------------------------------------------- #
def _read_band(path: Path, offset: int, length: int) -> Any:
    """Read ``length`` bytes of ``path`` at ``offset`` as a uint8 array, zero-padded
    past EOF (the same stripe padding the old whole-file read applied)."""
    np = _np()
    try:
        # A regular file or nothing (row 312): a pipe or a link in a backup folder reads as an absent volume, so the
        # rebuild that used it fails its manifest checksum and is discarded, never installed.
        with open_regular(path) as fh:
            fh.seek(offset)
            raw = fh.read(length)
    except (FileNotFoundError, NotARegularFile):
        raw = b""
    arr = np.frombuffer(raw, dtype=np.uint8)
    if arr.size < length:
        arr = np.concatenate([arr, np.zeros(length - arr.size, dtype=np.uint8)])
    return arr


def _parity_count(n: int, parity_fraction: float) -> int:
    return max(1, math.ceil(parity_fraction * n))


def parity_names(count: int) -> list[str]:
    """The names of a set's parity volumes, the same in every set."""
    return [f"par-{j + 1:05d}.oopar" for j in range(count)]


def names_to_write(n: int, parity_fraction: float) -> list[str]:
    """Every name :func:`write_parity` creates for ``n`` data volumes: the parity volumes and their temporary files. None
    when there are too many volumes for it, which it refuses."""
    count = _parity_count(n, parity_fraction)
    names = parity_names(count) if n + count < _GF_LIMIT else []
    return [*names, *(name + ".oopart" for name in names)]


def write_parity(
    out_dir: str | os.PathLike[str],
    *,
    parity_count: int | None = None,
    parity_fraction: float = 0.1,
    band_bytes: int = _BAND_BYTES_DEFAULT,
    manifest: dict[str, Any] | None = None,
    write_manifest: bool = True,
) -> dict[str, Any]:
    """Compute M parity volumes for an existing volume set and record them in the manifest.

    M = ``parity_count`` or ceil(``parity_fraction`` * N) (>= 1). Each parity volume is the
    stripe length (the largest data volume), so it stays < the volume size cap. Requires
    numpy; raises VolumeError otherwise (the set is then volumes-only).

    BOUNDED RAM: the stripe is processed in ``band_bytes`` bands — (M+1) bands in memory,
    never the whole volume set (the whole-set load was itself an OOM at field scale).
    Banding is bytewise-exact: the parity files are identical to a whole-stripe encode.

    ``manifest`` / ``write_manifest``: the streaming finalize passes the IN-MEMORY
    building manifest and ``write_manifest=False`` so parity is recorded into that dict
    WITHOUT touching ``dest/volumes.json`` — the caller then signs it and swaps the
    canonical manifest exactly once, keeping the previous complete backup's signed
    manifest intact until that atomic replace. Standalone callers (default) load and
    rewrite the on-disk manifest as before, but atomically."""
    np = _np()
    if band_bytes < 1:
        raise VolumeError("band_bytes must be >= 1")
    out = Path(out_dir)
    if manifest is None:
        manifest = load_manifest(out)
    data_files = [out / v["name"] for v in manifest["volumes"]]
    n = len(data_files)
    if n == 0:
        raise VolumeError("no volumes to protect")
    m = parity_count if parity_count is not None else _parity_count(n, parity_fraction)
    if n + m >= _GF_LIMIT:
        raise VolumeError(
            sentence.said(
                "too many volumes for GF(2^8) parity (N+M={value} >= {GF_LIMIT}); use larger volumes",
                value=n + m,
                GF_LIMIT=sentence.judged(_GF_LIMIT),
            )
        )
    stripe = max(f.stat().st_size for f in data_files)
    g = _cauchy(m, n)
    mul = _mul_table()

    par_paths = [out / name for name in parity_names(m)]
    tmp_paths = [p.with_name(p.name + ".oopart") for p in par_paths]
    handles: list[Any] = []
    try:
        for p in tmp_paths:  # inside the try, so a refusal closes the ones already open (row 313)
            handles.append(create_new(p))  # a link planted at a .oopart name is removed, never written through
        for off in range(0, stripe, band_bytes):
            # one band per call: the loops of a band live in a function with no handler, so an interrupt reaches this call, which the
            # ``finally`` covers (CPython 3.13 leaves a loop's back-edge outside the exception table of the ``try`` around it; R163)
            _write_parity_band(np, handles, data_files, g, mul, m, off, min(band_bytes, stripe - off))
    finally:
        for fh in handles:
            fh.close()
    par_meta = []
    for p, tmp in zip(par_paths, tmp_paths, strict=True):
        os.replace(tmp, p)
        par_meta.append({"name": p.name, "sha256": _sha256_file(p), "bytes": p.stat().st_size})

    manifest["parity"] = {
        "kind": PARITY_KIND,
        "generator": "cauchy-gf256",
        "data_count": n,
        "count": m,
        "stripe_len": stripe,
        "volumes": par_meta,
    }
    if write_manifest:
        # Atomic (temp + os.replace on the same dir/FS), matching the engine's
        # manifest discipline — a torn write can never leave an unreadable index.
        replace_with(out / MANIFEST_NAME, json.dumps(manifest, indent=1).encode("utf-8"), tmp=out / (MANIFEST_NAME + ".tmp"))
    return manifest["parity"]


def _write_parity_band(np, handles, data_files, g, mul, m: int, off: int, blen: int) -> None:
    """One band of :func:`write_parity`: the parity of ``blen`` bytes at ``off`` of every data volume, appended to each parity file."""
    acc = [np.zeros(blen, dtype=np.uint8) for _ in range(m)]
    for k, f in enumerate(data_files):
        band = _read_band(f, off, blen)
        for j in range(m):
            coef = g[j][k]
            if coef:
                acc[j] ^= mul[coef][band]
    for j, fh in enumerate(handles):
        fh.write(np.ascontiguousarray(acc[j]).tobytes())


def _recover_band(np, handles, chosen, inv, mul, erased_data, data_meta, off: int, blen: int) -> None:
    """One band of :func:`recover_volumes`: the erased volumes' bytes at ``off``, rebuilt from the surviving rows and written to their temp files."""
    acc = {k: np.zeros(blen, dtype=np.uint8) for k in erased_data}
    for ri, (_, path) in enumerate(chosen):
        band = _read_band(path, off, blen)
        for k in erased_data:
            coef = inv[k][ri]
            if coef:
                acc[k] ^= mul[coef][band]
    for k in erased_data:
        real_len = int(data_meta[k]["bytes"])
        # Trim the zero padding: write only the bytes inside the real volume.
        if off < real_len:
            keep = min(blen, real_len - off)
            handles[k].write(np.ascontiguousarray(acc[k][:keep]).tobytes())


def recover_volumes(
    manifest: dict[str, Any],
    bad: list[str],
    *,
    out_dir: str | os.PathLike[str],
    band_bytes: int = _BAND_BYTES_DEFAULT,
) -> list[str]:
    """The :func:`src.backup.volumes.read_volume_set` ``recover`` hook: rebuild the corrupt
    DATA volumes named in ``bad`` from parity, in place, and return the volumes that could
    NOT be repaired (too many lost, or no parity / no numpy). Each rebuilt volume is checked
    against its manifest SHA-256 BEFORE it replaces anything, so a wrong reconstruction is
    reported and discarded, never installed or trusted.

    BOUNDED RAM: banded like :func:`write_parity` — (n_erased + 1) bands in memory,
    never the whole surviving set."""
    par = manifest.get("parity")
    if not par or not parity_available():
        return list(bad)  # cannot recover -> all still bad (loud failure upstream)

    np = _np()
    out = Path(out_dir)
    n = int(par["data_count"])
    m = int(par["count"])
    stripe = int(par["stripe_len"])
    data_meta = manifest["volumes"]
    bad_set = set(bad)
    # A corrupt parity volume must not poison recovery: re-verify parity integrity too.
    for pv in par["volumes"]:
        if not _plain_volume_name(pv.get("name")):  # never joined to the folder: a path would read outside it (row 312)
            bad_set.add(str(pv.get("name")))
            continue
        p = out / pv["name"]
        if not p.exists() or not _digest_matches(p, pv["sha256"], max_bytes=listed_bytes(pv)):
            bad_set.add(pv["name"])
    # A data volume whose name is a path is never rebuilt: the rebuild writes beside and then over that name, which
    # would be outside the folder. Nothing is recovered from such a manifest (row 312; both callers refuse it first).
    unsafe = [str(v.get("name")) for v in data_meta if not _plain_volume_name(v.get("name"))]
    if unsafe:
        return sorted(set(bad) | set(unsafe))

    present_rows: list[tuple[int, Path]] = []
    erased_data: list[int] = []
    for k, v in enumerate(data_meta):
        if v["name"] in bad_set:
            erased_data.append(k)
        else:
            present_rows.append((k, out / v["name"]))
    for j, pv in enumerate(par["volumes"]):
        if pv["name"] not in bad_set:
            present_rows.append((n + j, out / pv["name"]))

    if len(present_rows) < n:  # fewer than N survivors -> mathematically unrecoverable
        return [b for b in bad if b in bad_set]

    g = _cauchy(m, n)

    def row(i: int) -> list[int]:
        return [1 if c == i else 0 for c in range(n)] if i < n else g[i - n]

    chosen = sorted(present_rows)[:n]
    inv = _mat_inv([row(i) for i, _ in chosen])
    mul = _mul_table()

    tmp_paths = {
        k: out / (data_meta[k]["name"] + ".oopart") for k in erased_data
    }
    handles: dict[int, Any] = {}
    try:
        for k, p in tmp_paths.items():  # inside the try, so a refusal closes the ones already open (row 313)
            handles[k] = create_new(p)  # never through a link planted in the backup folder
        for off in range(0, stripe, band_bytes):
            # see write_parity: the band's loops are a function of their own (R163)
            _recover_band(np, handles, chosen, inv, mul, erased_data, data_meta, off, min(band_bytes, stripe - off))
    finally:
        for fh in handles.values():
            fh.close()

    unrepaired: list[str] = []
    for k in erased_data:
        target = out / data_meta[k]["name"]
        if not _digest_matches(tmp_paths[k], data_meta[k]["sha256"], max_bytes=listed_bytes(data_meta[k])):
            unrepaired.append(data_meta[k]["name"])  # reconstruction did not verify
            tmp_paths[k].unlink(missing_ok=True)  # never install a wrong rebuild
        else:
            os.replace(tmp_paths[k], target)
    return unrepaired
