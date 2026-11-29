#!/usr/bin/env python3
"""Write src/static/en-plurals.json: the en.json values that open with a plural marker (row 510).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

English runs with no locale map (the English text is its own key), so i18n.js reads English plural forms from this
small file instead of fetching the whole of en.json at boot. It is GENERATED from en.json and checked against it by
tests/test_en_plural_row510.py:

    python scripts/en_plurals.py          # rewrite the file (scripts/locales_merge.py also does this)
    python scripts/en_plurals.py --check  # exit 1 if it is out of date
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EN = ROOT / "src" / "static" / "locales" / "en.json"
OUT = ROOT / "src" / "static" / "en-plurals.json"


def render() -> str:
    en = json.loads(EN.read_text(encoding="utf-8"))
    plural = {k: v for k, v in sorted(en.items()) if k != "_meta" and isinstance(v, str) and v.startswith("[")}
    return json.dumps(plural, ensure_ascii=False, indent=2) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="only verify; exit 1 if the file is out of date")
    args = ap.parse_args()
    want = render()
    have = OUT.read_text(encoding="utf-8") if OUT.exists() else None
    if args.check:
        if have != want:
            print(f"{OUT.relative_to(ROOT)} is out of date: run python scripts/en_plurals.py", file=sys.stderr)
            return 1
        return 0
    if have != want:
        OUT.write_text(want, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
