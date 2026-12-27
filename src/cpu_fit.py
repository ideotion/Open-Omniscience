"""Which installed libraries this processor cannot run, so that none of them ends the app.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A compiled library built for a newer processor stops the whole process with SIGILL (exit 132) at its first instruction the processor does
not have. Python cannot catch that: no except clause, no traceback, no log line. The field case (2026-12-26): a fresh 0.7.1 install on a
2012 laptop (Ivy Bridge: AVX, no AVX2) took duckdb 2.0.1 and died 35 to 133 seconds after each start.

``LIMITS`` names the libraries the app installs whose Linux x86-64 wheels need more than the oldest x86-64 processor, measured on the
published wheels under emulated processors (qemu-user, 2026-12-26): duckdb 2.0.0 and 2.0.1 run on Haswell and die on Ivy Bridge, 1.5.6 runs
on both and on the oldest model; numpy 2.4.0 and later declare ``X86_V2`` as their baseline, 2.3.5 runs on the oldest model. Every other
compiled library of the default install was imported on the oldest model without a fault.

TWO USES. (1) :func:`install` runs at the first import of ``src``: a library this processor cannot run is marked as not importable, so each
``import`` of it raises ImportError and the app takes the path it already has for an install without that library. (2) ``install.sh`` runs
this file as a script and installs the pinned older release it names, so that nothing is missing in the first place.

WHAT IT DOES NOT COVER, AND SAYS NOTHING ABOUT. Linux on x86-64 only: a scan of the macOS and Windows duckdb 2.0.1 wheels found no
more newer-processor code than 1.5.6 has, and nothing was run there. A processor whose flags cannot be read is left alone (nothing is blocked on a guess). A library that is not in ``LIMITS`` and
needs a newer processor still ends the app; ``--probe`` then names it, by importing each library in a process of its own (the launcher runs
it after an exit 132). Standard library only: this file must run where nothing else does.
"""

from __future__ import annotations

import contextlib
import os
import platform
import re
import runpy
import subprocess
import sys
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

CPUINFO = "/proc/cpuinfo"
#: The first processor's block is about 1,500 characters today and the file repeats it once per core: this holds a much longer one and spares
#: a machine with many cores the rest.
_CPUINFO_CHARS = 32768

#: What each library needs, by the names /proc/cpuinfo gives (``pni`` is SSE3, ``cx16`` is CMPXCHG16B). duckdb: each of the three ends it
#: when an emulated Haswell lacks it. It uses FMA and MOVBE too, left out on purpose: the Intel and AMD processors with these three have
#: both, and a virtual machine can hide one from the list while the instruction still runs, so asking for them would take a working
#: duckdb away. numpy: all of them, because numpy itself refuses to load (RuntimeError) when the processor does not list one.
_DUCKDB_NEEDS = frozenset({"avx2", "bmi1", "bmi2"})
_NUMPY_NEEDS = frozenset({"cx16", "lahf_lm", "pni", "popcnt", "sse4_1", "sse4_2", "ssse3"})


@dataclass(frozen=True)
class Limit:
    """From release ``since`` on, ``name`` needs every flag in ``needs``; ``pin`` is the file with the release that does not."""

    name: str
    since: tuple[int, int]
    needs: frozenset[str]
    pin: str


LIMITS = (
    Limit("duckdb", (2, 0), _DUCKDB_NEEDS, "configs/older_cpu_duckdb.txt"),
    Limit("numpy", (2, 4), _NUMPY_NEEDS, "configs/older_cpu_numpy.txt"),
)

#: What :func:`install` marked, by library: (installed version, the missing flags). Read by the doctor and the machine record.
BLOCKED: dict[str, tuple[str, tuple[str, ...]]] = {}

#: The compiled libraries ``--probe`` tries, each with a small piece of real work where importing alone runs little of it.
_PROBES = {
    "numpy": "import numpy as n; a = n.arange(90000.0).reshape(300, 300); a @ a",
    "duckdb": "import duckdb; duckdb.connect().execute('select sum(i), count(distinct i % 7) from range(200000) t(i)').fetchall()",
    "pandas": "import pandas",
    "scipy": "import scipy.stats",
    "sklearn": "import sklearn.feature_extraction.text",
    "statsmodels": "import statsmodels.api",
    "sqlcipher3": "import sqlcipher3.dbapi2",
    "lxml": "import lxml.etree",
    "cryptography": "from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as K; K.generate().sign(b'x')",
    "bcrypt": "import bcrypt; bcrypt.hashpw(b'x', bcrypt.gensalt(4))",
    "pydantic_core": "import pydantic_core",
    "PIL": "import PIL.Image",
    "regex": "import regex",
    "zstandard": "import zstandard; zstandard.compress(b'x' * 100000)",
    "lz4": "import lz4.frame; lz4.frame.compress(b'x' * 100000)",
    "uvloop": "import uvloop",
    "httptools": "import httptools",
    "watchfiles": "import watchfiles",
    "greenlet": "import greenlet",
    "psutil": "import psutil",
    "yaml": "import yaml._yaml",
    "charset_normalizer": "import charset_normalizer",
    "markupsafe": "import markupsafe._speedups",
    "sqlalchemy": "import sqlalchemy.engine.default",
    "websockets": "import websockets.speedups",
    "wrapt": "import wrapt",
    "cffi": "import _cffi_backend",
}
#: Libraries that load numpy: when numpy is the one that fails, they fail with it and naming them says nothing.
_NEED_NUMPY = ("pandas", "scipy", "sklearn", "statsmodels")
#: The distribution a module comes from, where the two names differ.
_DISTRIBUTION = {"PIL": "pillow", "sklearn": "scikit-learn", "yaml": "PyYAML"}
#: The passphrase variables (``src/monitoring/secret_scrub.py:HELD_ENV_VARS``; a test pins the two equal). No child of the probe gets them:
#: one of the children is expected to crash, and a core dump holds the environment.
HELD_ENV_VARS = ("OO_DB_PASSPHRASE", "OO_KEY_PASSPHRASE")
#: One library's time in ``--probe``: a cold import from a slow disk takes several seconds, and a hang must not hold the launcher's window.
_PROBE_TIMEOUT_S = 60


def cpu_flags(path: str | None = None) -> frozenset[str] | None:
    """The first processor's flags, or None when this is not Linux on x86-64 or they cannot be read."""
    if path is None:
        if not sys.platform.startswith("linux") or platform.machine() not in ("x86_64", "AMD64"):
            return None
        path = CPUINFO
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            head = fh.read(_CPUINFO_CHARS)
    except OSError:
        return None
    line = re.search(r"^flags[ \t]*:(.*)\n", head, re.MULTILINE)  # with its line end, so a line cut by the bound is never read as a whole one
    return frozenset(line[1].split()) or None if line else None


def _version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except Exception:  # noqa: BLE001 - not installed, or metadata that cannot be read: nothing to say about it
        return None


def unfit(flags: frozenset[str] | None = None) -> list[tuple[Limit, str, tuple[str, ...]]]:
    """Each installed library this processor cannot run: (limit, installed version, the missing flags)."""
    flags = cpu_flags() if flags is None else flags
    if flags is None:
        return []
    found = []
    for limit in LIMITS:
        missing = tuple(sorted(limit.needs - flags))
        if not missing:
            continue  # before the version is read: a recent processor pays for one line of /proc/cpuinfo and nothing else
        version = _version(limit.name)
        numbers = re.match(r"(\d+)\.(\d+)", version or "")
        if version and numbers and (int(numbers[1]), int(numbers[2])) >= limit.since:
            found.append((limit, version, missing))
    return found


def install() -> None:
    """Mark what this processor cannot run as not importable. Never raises; does nothing to a library already loaded."""
    try:
        for limit, version, missing in unfit():
            if sys.modules.get(limit.name) is None:
                sys.modules[limit.name] = None  # type: ignore[assignment]  # the import system's own way to say "not importable"
                BLOCKED[limit.name] = (version, missing)
    except Exception:  # noqa: BLE001 - a reading that fails must not stop the app
        return


def sentence(name: str, version: str, missing: tuple[str, ...]) -> str:
    return f"{name} {version} is installed but not used: it needs processor features this computer does not list (missing: {', '.join(missing)})"


def _no_core_dumps() -> None:
    """The app's own guard (``src/monitoring/core_guard.py``, stdlib only), loaded by its path: this file runs as a script, without ``src``."""
    with contextlib.suppress(Exception):
        runpy.run_path(str(Path(__file__).with_name("monitoring") / "core_guard.py"))["engage"]()


def probe() -> list[str]:
    """The compiled libraries that end a process of their own with SIGILL on this machine, without those the app already keeps off."""
    _no_core_dumps()  # one of the children is expected to crash
    env = {k: v for k, v in os.environ.items() if k not in HELD_ENV_VARS}
    kept_off = {limit.name for limit, _, _ in unfit()}
    died: list[str] = []
    for name, code in _PROBES.items():
        if name in kept_off or (name in _NEED_NUMPY and ("numpy" in died or "numpy" in kept_off)):
            continue
        try:
            done = subprocess.run([sys.executable, "-I", "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=_PROBE_TIMEOUT_S, check=False, env=env)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode in (-4, 132):
            died.append(name)
    return died


def main(argv: list[str]) -> int:
    if argv == ["--pins"]:  # install.sh: the requirement files to install, one per line
        for limit, _, _ in unfit():
            print(limit.pin)
        return 0
    if argv == ["--probe"]:  # launch.sh, after an exit 132
        for name in probe():
            print(f"{name} {_version(_DISTRIBUTION.get(name, name)) or ''}".strip())
        return 0
    print("usage: cpu_fit.py --pins | --probe", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
