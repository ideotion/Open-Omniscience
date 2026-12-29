#!/usr/bin/env python3
"""Print the release lines of one version: the shared file's, then each pull request's own file (R1258, row 1664).

    python scripts/release_lines.py 0.7.2

Exits 1 when a file in ``docs/process/lines.d/`` does not have the shape its README gives, or when the version has no line.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PROCESS = Path(__file__).resolve().parent.parent / "docs" / "process"
_NAME = re.compile(r"(\d+\.\d+\.\d+)-[a-z0-9][a-z0-9.-]*\.md")


def problems(process: Path = PROCESS) -> list[str]:
    """What is wrong with the files in ``lines.d``: a name without its version, or a line that is not a bullet."""
    out = []
    for path in sorted((process / "lines.d").iterdir()):
        if path.name == "README.md":
            continue
        if not _NAME.fullmatch(path.name):
            out.append(f"{path.name}: name it VERSION-SLUG.md in small letters, for example 0.7.2-row-1651.md")
            continue
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            out.append(f"{path.name}: holds no line")
        out += [f"{path.name}: every line starts with '- ': {ln[:60]}" for ln in lines if not ln.startswith("- ")]
    return out


def release_lines(version: str, process: Path = PROCESS) -> list[str]:
    """Every line of ``version``, the shared file's first, then each own file's in the order of their names."""
    shared = process / f"release-notes-{version}-lines.md"
    own = [p for p in sorted((process / "lines.d").iterdir()) if (m := _NAME.fullmatch(p.name)) and m.group(1) == version]
    return [ln for p in [*([shared] if shared.is_file() else []), *own]
            for ln in p.read_text(encoding="utf-8").splitlines() if ln.startswith("- ")]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: release_lines.py VERSION", file=sys.stderr)
        return 2
    bad = problems()
    lines = release_lines(argv[0])
    print("\n".join(lines))
    for b in bad:
        print(b, file=sys.stderr)
    if not lines:
        print(f"no release line for {argv[0]}", file=sys.stderr)
    return 1 if bad or not lines else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
