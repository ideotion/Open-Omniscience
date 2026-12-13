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


def machine_kind() -> dict[str, Any]:
    """This machine's kind, as recorded beside a measurement."""
    return {"os": platform.system() or None, "arch": platform.machine() or None, "cpus": os.cpu_count()}


def read_machine(raw: Any) -> dict[str, Any] | None:
    """A stored machine record, keeping only the known keys with values of the expected type; None when there is no usable record."""
    import json

    if not isinstance(raw, str) or not raw:
        return None
    try:
        got = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(got, dict):
        return None
    out: dict[str, Any] = {}
    for k in ("os", "arch"):
        v = got.get(k)
        out[k] = v if isinstance(v, str) and 0 < len(v) <= 32 and v.isprintable() else None
    cpus = got.get("cpus")
    out["cpus"] = cpus if isinstance(cpus, int) and not isinstance(cpus, bool) and 0 < cpus < 100_000 else None
    return out if any(v is not None for v in out.values()) else None
