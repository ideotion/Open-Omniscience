"""The kind of machine an OSM measurement ran on (S07-02 S1/S3).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Kinds only: the operating system, the processor architecture and the number of logical processors. Never a host name, a user name or
a path: a diagnostics member that carries this is sent by the person who presses the button, and the full hardware record is the
bundle manifest's own (``run.hardware``). A value the platform does not report is ``None``, never a guess.
"""

from __future__ import annotations

import os
import platform
from typing import Any

#: The keys a machine record may carry, and nothing else is read back from a stored one.
MACHINE_KEYS = ("os", "arch", "cpus")
#: The longest stored record that is read back (the module's own are under 80 characters).
MAX_RECORD_CHARS = 256
#: What ``platform.system()`` and ``platform.machine()`` answer on the platforms Python supports. A stored value outside these (a hand
#: edit, a foreign backup) is read back as ``"other"``: the kind is still said to have been recorded, and no free text travels.
KNOWN_OS = ("Windows", "Darwin", "Linux", "FreeBSD", "OpenBSD", "NetBSD", "SunOS", "AIX", "Emscripten", "WASI")
KNOWN_ARCH = (
    "AMD64", "ARM64", "x86", "x86_64", "arm64", "aarch64", "armv6l", "armv7l", "i386", "i686", "ppc64", "ppc64le", "riscv64", "s390x",
    "loongarch64", "mips64",
)


def machine_kind() -> dict[str, Any]:
    """This machine's kind, as recorded beside a measurement."""
    return {"os": platform.system() or None, "arch": platform.machine() or None, "cpus": os.cpu_count()}


def read_machine(raw: Any) -> dict[str, Any] | None:
    """A stored machine record, keeping only the known keys with values of the expected type; None when there is no usable record."""
    import json

    # A record this module writes is under 80 bytes; anything longer came from elsewhere (a hand edit, a foreign backup, which the lane
    # merge copies unchecked) and is not parsed at all, so its size and nesting can cost nothing when the member is built.
    if not isinstance(raw, str) or not raw or len(raw) > MAX_RECORD_CHARS:
        return None
    try:
        got = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(got, dict):
        return None
    out: dict[str, Any] = {}
    for k, known in (("os", KNOWN_OS), ("arch", KNOWN_ARCH)):
        v = got.get(k)
        out[k] = None if not isinstance(v, str) or not v else (v if v in known else "other")
    cpus = got.get("cpus")
    out["cpus"] = cpus if isinstance(cpus, int) and not isinstance(cpus, bool) and 0 < cpus < 100_000 else None
    return out if any(v is not None for v in out.values()) else None
