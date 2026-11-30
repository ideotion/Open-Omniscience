"""Write requirements.lock as a pip constraints file, so CI installs what a release installs (row 550).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. CI installed from ``pyproject.toml``'s open ranges (``lxml>=5.2``) while a release installs the hash-checked
``requirements.lock`` (``lxml==6.1.1``). So CI tested whatever PyPI held that minute, and on 2026-11-29 a job that
ran between lxml 6.2.1's source upload and its wheels tried to build it from source and failed before a test ran.
Constraining every CI install to the lock makes CI test what users get, and a fresh upstream release cannot redden
a PR with no code change.

WHY A DERIVED FILE. pip refuses the lock itself as a constraints file ("Constraints cannot have extras": the lock
pins ``lxml[html-clean]``), and a constraint only needs the version. This prints ``name==version`` per pinned line,
extras and hashes dropped, in the lock's order. Packages the lock does not cover (the extras it was not compiled
with, and platform-only packages) stay as pyproject resolves them; the constraint only binds what it names.

Usage: ``python scripts/lock_constraints.py OUT`` (or ``-`` for standard output).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "requirements.lock"

#: ``name[extras]==version`` at the start of a lock line, with an optional environment marker after ``;``.
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s\\;]+)(\s*;\s*[^\\#]+?)?\s*(?:\\|$)")


def constraints(lock_text: str) -> list[str]:
    """One ``name==version`` line (marker kept) per pinned package in ``lock_text``, in order. Pure."""
    out: list[str] = []
    for line in lock_text.splitlines():
        m = _PIN.match(line)
        if m:
            marker = (m.group(3) or "").strip()
            out.append(f"{m.group(1)}=={m.group(2)}" + (f" {marker}" if marker else ""))
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: lock_constraints.py OUT|-", file=sys.stderr)
        return 2
    lines = constraints(LOCK.read_text(encoding="utf-8"))
    if not lines:
        print(f"no pinned package found in {LOCK.name}: refusing to write an empty constraints file", file=sys.stderr)
        return 1
    text = "\n".join(lines) + "\n"
    if argv[1] == "-":
        sys.stdout.write(text)
    else:
        Path(argv[1]).write_text(text, encoding="utf-8")
        print(f"{len(lines)} constraints from {LOCK.name} -> {argv[1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
