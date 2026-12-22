"""Print the --ignore-vuln flags for pip-audit from configs/pip_audit_ignores.tsv (row 1242, R1113).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. pip-audit fails every pull request for an advisory the project can do nothing about: no fixed version exists and the
vulnerable function is unreachable from the app. R1113 allows an ignore in exactly that case, written beside its reason,
the advisory id, a review date at most 30 days out and the docket row that removes it. This prints one flag pair per row
whose review date has not passed. A row past its date is left out on purpose, and named on standard error, so pip-audit
goes red again and someone looks at the advisory afresh (Plan, 12-22: "that is the intended forcing review").

Usage: ``pip-audit --skip-editable $(python scripts/pip_audit_ignores.py)``. Pure apart from reading the file and the clock.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "configs" / "pip_audit_ignores.tsv"
COLUMNS = ("id", "package", "added", "review_by", "remove_row", "reason")
MAX_DAYS = 30
_ID = re.compile(r"^(GHSA(-[23456789cfghjmpqrvwx]{4}){3}|PYSEC-\d{4}-\d+|CVE-\d{4}-\d{4,})$")


def read(text: str) -> list[dict[str, str]]:
    """The rows of the table, each checked; raises ValueError naming the line on any fault."""
    rows: list[dict[str, str]] = []
    header_seen = False
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        cells = line.split("\t")
        if not header_seen:
            if tuple(cells) != COLUMNS:
                raise ValueError(f"line {n}: the header must be {'<TAB>'.join(COLUMNS)}")
            header_seen = True
            continue
        if len(cells) != len(COLUMNS) or any(not c.strip() for c in cells):
            raise ValueError(f"line {n}: every one of the {len(COLUMNS)} fields is required")
        row = dict(zip(COLUMNS, (c.strip() for c in cells), strict=True))
        if not _ID.match(row["id"]):
            raise ValueError(f"line {n}: {row['id']!r} is not a GHSA, PYSEC or CVE id")
        try:
            added = dt.date.fromisoformat(row["added"])
            review = dt.date.fromisoformat(row["review_by"])
        except ValueError:
            raise ValueError(f"line {n}: added and review_by must be YYYY-MM-DD dates") from None
        if not added < review <= added + dt.timedelta(days=MAX_DAYS):
            raise ValueError(f"line {n}: review_by must fall within {MAX_DAYS} days after added")
        if not re.fullmatch(r"[0-9]+", row["remove_row"]):
            raise ValueError(f"line {n}: remove_row must be a docket row number")
        rows.append(row)
    if not header_seen:
        raise ValueError("the header line is missing")
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("an advisory id is listed twice")
    return rows


def flags(rows: list[dict[str, str]], today: dt.date) -> tuple[list[str], list[str]]:
    """(the pip-audit arguments for rows still in date, the ids whose review date has passed).

    Raises ValueError for a row dated after ``today``: a future ``added`` would otherwise stretch the 30 days to any length."""
    out: list[str] = []
    expired: list[str] = []
    for row in rows:
        if dt.date.fromisoformat(row["added"]) > today:
            raise ValueError(f"{row['id']}: added {row['added']} is after today ({today}); an ignore cannot be dated ahead")
        if today > dt.date.fromisoformat(row["review_by"]):
            expired.append(row["id"])
        else:
            out += ["--ignore-vuln", row["id"]]
    return out, expired


def main() -> int:
    try:
        rows = read(TABLE.read_text(encoding="utf-8"))
        out, expired = flags(rows, dt.datetime.now(dt.UTC).date())
    except (OSError, ValueError) as exc:
        print(f"::error::configs/pip_audit_ignores.tsv: {exc}", file=sys.stderr)
        return 1
    for vid in expired:
        print(f"::warning::pip-audit ignore for {vid} has passed its review date: it is no longer applied: review the advisory and configs/pip_audit_ignores.tsv (remove_row names the docket row)", file=sys.stderr)
    print(" ".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
