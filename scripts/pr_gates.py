#!/usr/bin/env python3
"""The PR gates table check (row 1182, R1095).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT IT CHECKS. Every pull request body carries a gates table: the PR's class, the dispatched CI
run, and each read the class needs, each row naming the head SHA it covered (R1065, R1095). This
check fails a ready PR whose table is missing, incomplete for its class, or names a SHA other than
the PR head. A draft PR gets the same report without failing: its reads are not due yet.

THE CLASS COMES FROM THE TOUCHED PATHS, NEVER FROM THE TABLE. A path is coordinator-class when it
matches :data:`COORDINATOR_GLOBS` (restore, erase/wipe, keys/encryption, consent, egress/network,
schema/migrations, the CI workflows), or when its text, on the base side OR the head side, carries
one of the egress or consent markers in :data:`CONTENT_MARKERS`. Reading both sides means a PR that
REMOVES a consent call or a network import is still coordinator-class: removal is the riskiest edit.
The markers are a heuristic (code can reach the network in ways no pattern sees); the path globs are
the floor, and the reads are the check.
The table may say "coordinator" for a plain PR (more reads never hurt); it may never say "plain"
for a coordinator-class one.

THE DELTA EXCEPTION (R735, R814, R1059). A row whose SHA is an earlier head still passes when the
table has a ``Delta`` row naming one of those rulings and every file that differs between that SHA
and the head, apart from what came from main unchanged, is one the ruling allows: the release-notes
lines files for R1059; locale files and NEW ledger fragments for R735/R814.

THE PR BODY IS UNTRUSTED INPUT. It is read from a file or from an environment variable, never from
a command line built by interpolation, and parsed with plain string operations: nothing in it is
evaluated, executed or used as a path or a git argument. SHAs from the body reach git only after
matching ``^[0-9a-f]{7,40}$``.
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

PLAIN = "plain"
COORDINATOR = "coordinator"

#: Paths whose change makes a PR coordinator-class, by the ruling's categories. Each glob matches at
#: least one tracked file and their number is pinned (tests/test_pr_gates.py), so the list cannot
#: shrink unnoticed.
COORDINATOR_GLOBS: dict[str, tuple[str, ...]] = {
    "restore": (
        "src/backup/*",
        "src/api/backup_v2.py",
    ),
    "erase/wipe": (
        "src/safety/panic.py",
        "src/safety/crypto_erase.py",
        "src/safety/uninstall.py",
        "src/api/_panic_precheck.py",
        "src/llm/uninstall.py",
    ),
    "keys/encryption": (
        "src/database/encrypt_tool.py",
        "src/database/encrypt_segments.py",
        "src/database/at_rest_state.py",
        "src/database/connect.py",
        "src/database/enc_leftover.py",
        "src/api/unlock.py",
        "src/static/unlock.html",
        "src/static/unlock.js",
        "src/crypto/*",
        "src/custody/*",
        "scripts/encrypt_db.py",
    ),
    "consent/egress": (
        "src/ingest/*",
        "src/safety/*",
        "src/privacy/*",
        "src/api/system.py",
        "src/llm/*",
        "tests/test_network_consent.py",
    ),
    "schema/migrations": (
        "migrations/*",
        "src/database/models.py",
        "alembic.ini",
    ),
    "workflows": (
        ".github/*",
        "scripts/pr_gates.py",
        "tests/test_pr_gates.py",
    ),
}

#: Text that marks a file as egress or consent code wherever it lives. Matched on the base side and
#: the head side of every changed file. Python: an import of a socket-capable library (the list in
#: tests/test_network_consent.py) or of the guarded fetch path. Static UI: the one consent popup.
CONTENT_MARKERS: dict[str, tuple[re.Pattern[str], ...]] = {
    ".py": (
        # "import a, socket", "x = 1; import socket", "from urllib import request", "from http import client".
        re.compile(
            r"(?:^|;)[ \t]*(?:import[ \t]+[\w., \t]*?|from[ \t]+)\b(?:requests|httpx|urllib|urllib3|http|aiohttp"
            r"|websockets|ftplib|smtplib|imaplib|poplib|telnetlib|socket|opentimestamps|paramiko|pycurl)\b",
            re.M,
        ),
        re.compile(r"\b(?:guarded_session|EthicalFetcher|activate_kill_switch|clear_kill_switch"
                   r"|import_module|__import__)\b"),
    ),
    ".js": (re.compile(r"\bensureOnline\s*\("), re.compile(r"\bconsent\s*:\s*true\b")),
    ".html": (re.compile(r"\bensureOnline\s*\("), re.compile(r"\bconsent\s*:\s*true\b")),
}
CONTENT_MARKERS[".pyw"] = CONTENT_MARKERS[".py"]
CONTENT_MARKERS[".mjs"] = CONTENT_MARKERS[".js"]

#: The rulings that allow a gate row to name an earlier head, and what may differ since.
DELTA_RULES: dict[str, tuple[str, ...]] = {
    "R1059": ("docs/process/release-notes-*-lines.md",),
    "R735": ("src/static/locales/*.json", "docs/ledger/*.d/*"),
    "R814": ("src/static/locales/*.json", "docs/ledger/*.d/*"),
}

#: A head is named by at least 9 hex characters (a 7-character prefix is cheap to collide with).
_SHA = re.compile(r"(?<![0-9a-fA-F])([0-9a-f]{9,40})(?![0-9a-fA-F])")
_RUN_ID = re.compile(r"(?<![0-9])([0-9]{8,12})(?![0-9])")
_MAX_BODY = 200_000

#: Row labels, matched case-insensitively on the first cell after collapsing spaces.
ROW_CLASS = "class"
ROW_CI = "dispatched ci"
ROW_OPUS = ("opus 1", "opus 2")
ROW_SECURITY = ("security 1", "security 2")
ROW_STRINGS = "strings x12"
ROW_DELTA = "delta"


@dataclass
class Result:
    derived_class: str
    class_reasons: list[str]
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


_GIT = ("git", "-c", "core.quotePath=false")
#: Most bytes of one file read for the content markers: a marker sits near the top of a file.
_MAX_BLOB = 2_000_000


def _git(*args: str) -> str:
    return subprocess.run([*_GIT, *args], check=True, capture_output=True, text=True).stdout


def _git_ok(*args: str) -> str | None:
    p = subprocess.run([*_GIT, *args], capture_output=True)
    if p.returncode != 0:
        return None
    # Bytes in, text out: a binary or non-UTF-8 file must never crash the check.
    return p.stdout[:_MAX_BLOB].decode("utf-8", errors="replace")


def _names(*diff_args: str) -> list[str]:
    """Changed paths, NUL-separated and unquoted, so an unusual file name is still its own name."""
    out = subprocess.run([*_GIT, "diff", "--name-only", "-z", "--no-renames", *diff_args],
                         check=True, capture_output=True).stdout
    return [n.decode("utf-8", errors="surrogateescape") for n in out.split(b"\0") if n]


def path_category(path: str) -> str | None:
    for cat, globs in COORDINATOR_GLOBS.items():
        if any(fnmatch.fnmatchcase(path, g) for g in globs):
            return cat
    return None


def text_marker(path: str, text: str | None) -> bool:
    if not text:
        return False
    ext = os.path.splitext(path)[1].lower()
    return any(p.search(text) for p in CONTENT_MARKERS.get(ext, ()))


def classify(changed: dict[str, tuple[str | None, str | None]]) -> tuple[str, list[str]]:
    """``changed`` maps each path to (base text, head text); either may be None (added/removed)."""
    reasons = []
    for path in sorted(changed):
        cat = path_category(path)
        if cat:
            reasons.append(f"{path}: {cat}")
            continue
        base, head = changed[path]
        if text_marker(path, base) or text_marker(path, head):
            reasons.append(f"{path}: egress/consent code")
    return (COORDINATOR if reasons else PLAIN), reasons


def parse_table(body: str) -> dict[str, str]:
    """Rows of the first markdown table under a '## Gates' heading: {label: rest of the row}."""
    rows: dict[str, str] = {}
    # Only what the rendered PR shows counts: a table inside an HTML comment or a code fence does not.
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.S)
    body = re.sub(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)", "", body, flags=re.S | re.M)
    lines = body.splitlines()
    start = next((i for i, ln in enumerate(lines) if re.fullmatch(r"\s*#{2,4}\s*Gates\b.*", ln, re.I)), None)
    if start is None:
        return rows
    seen_table = False
    for ln in lines[start + 1:]:
        s = ln.strip()
        if not s.startswith("|"):
            if seen_table or s.startswith("#"):
                break
            continue
        seen_table = True
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not cells or set(cells[0]) <= set("-: "):
            continue
        label = re.sub(r"\s+", " ", cells[0].replace("×", "x").strip("*_ ")).lower()
        if label in ("gate", "row"):
            continue
        rows.setdefault(label, " | ".join(cells[1:]))
    return rows


def _shas(text: str) -> list[str]:
    # A token of digits only is a run id or a number, not a SHA (a short SHA with no letter is
    # rare; writing it longer gives it one).
    return [t for t in _SHA.findall(text) if re.search(r"[a-f]", t)]


def check(body: str, head: str, changed: dict[str, tuple[str | None, str | None]],
          delta_files_since=None) -> Result:
    """``delta_files_since(sha)`` returns the files the PR itself changed between ``sha`` and the head
    (main's own changes left out), or None when ``sha`` is unknown."""
    cls, reasons = classify(changed)
    res = Result(cls, reasons)
    rows = parse_table(body)
    if not rows:
        res.problems.append("no gates table: add a '## Gates' heading with a table (R1095)")
        return res

    declared = rows.get(ROW_CLASS, "").lower()
    if COORDINATOR in declared:
        declared_cls = COORDINATOR
    elif PLAIN in declared:
        declared_cls = PLAIN
    else:
        declared_cls = None
        res.problems.append("the Class row must say 'plain' or 'coordinator'")
    if declared_cls == PLAIN and cls == COORDINATOR:
        res.problems.append("the table says plain, but the touched paths make this PR coordinator-class: "
                            + "; ".join(reasons[:8]))
    need_cls = COORDINATOR if COORDINATOR in (cls, declared_cls) else PLAIN

    needed = [ROW_CI, *ROW_OPUS]
    if need_cls == COORDINATOR:
        needed += list(ROW_SECURITY)
    if any(fnmatch.fnmatchcase(p, "src/static/locales/*.json") for p in changed):
        needed.append(ROW_STRINGS)

    delta = rows.get(ROW_DELTA, "")
    delta_rule = next((r for r in DELTA_RULES if re.search(rf"\b{r}\b", delta)), None)

    for label in needed:
        text = rows.get(label)
        if text is None:
            res.problems.append(f"missing row: {label}")
            continue
        if label == ROW_CI and not _RUN_ID.search(text):
            res.problems.append("the Dispatched CI row names no run id")
        shas = _shas(text)
        if not shas:
            res.problems.append(f"row '{label}' names no head SHA")
            continue
        for sha in shas:
            if head.startswith(sha):
                continue
            if delta_rule and delta_files_since is not None:
                files = delta_files_since(sha)
                allowed = DELTA_RULES[delta_rule]
                if files is not None and all(any(fnmatch.fnmatchcase(f, g) for g in allowed) for f in files):
                    res.notes.append(f"row '{label}' covers {sha}; the delta to the head is {delta_rule}-only")
                    continue
            res.problems.append(f"row '{label}' names {sha}, not the PR head {head[:12]}")
    return res


# --------------------------------------------------------------------------- git side

def _changed_files(base: str, head: str) -> dict[str, tuple[str | None, str | None]]:
    mb = _git("merge-base", base, head).strip()
    out: dict[str, tuple[str | None, str | None]] = {}
    for path in _names(mb, head):
        if path:
            out[path] = (_git_ok("show", f"{mb}:{path}"), _git_ok("show", f"{head}:{path}"))
    return out


def _delta_files(base: str, head: str):
    def since(sha: str) -> list[str] | None:
        if not re.fullmatch(r"[0-9a-f]{9,40}", sha) or _git_ok("cat-file", "-e", f"{sha}^{{commit}}") is None:
            return None
        if _git_ok("merge-base", "--is-ancestor", sha, head) is None:
            return None
        mb = _git("merge-base", base, head).strip()
        # The reviewed SHA must be one of the PR's own commits, never a commit already on main.
        if _git_ok("merge-base", "--is-ancestor", sha, mb) is not None:
            return None
        mb_sha = _git("merge-base", base, sha).strip()
        files = []
        for path in _names(sha, head):
            if not path:
                continue
            # A file came from merging main, and is not the PR's delta, only when the PR had not
            # touched it at the reviewed SHA and the head holds it exactly as main had it.
            untouched_at_sha = _git_ok("rev-parse", f"{sha}:{path}") == _git_ok("rev-parse", f"{mb_sha}:{path}")
            as_main_at_head = _git_ok("rev-parse", f"{head}:{path}") == _git_ok("rev-parse", f"{mb}:{path}")
            if untouched_at_sha and as_main_at_head:
                continue
            # A ledger fragment counts as allowed only when it is NEW in the delta.
            if path.startswith("docs/ledger/") and _git_ok("cat-file", "-e", f"{sha}:{path}") is not None:
                files.append("EDITED-LEDGER-FRAGMENT:" + path)
                continue
            files.append(path)
        return files
    return since


def _safe(text: str) -> str:
    """Untrusted text (a path from the PR) printed so it can never start a workflow command."""
    return text.replace("::", ": :").replace("\r", " ").replace("\n", " ")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--head", required=True, help="the PR head SHA")
    ap.add_argument("--base", required=True, help="the base ref or SHA the PR merges into")
    ap.add_argument("--body-env", default="PR_BODY", help="environment variable holding the PR body")
    ap.add_argument("--body-file", help="read the PR body from this file instead")
    ap.add_argument("--draft", action="store_true", help="report without failing")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[0-9a-f]{40}", a.head):
        print("--head must be a full 40-character SHA", file=sys.stderr)
        return 2
    if a.body_file:
        with open(a.body_file, encoding="utf-8", errors="replace") as fh:
            body = fh.read(_MAX_BODY)
    else:
        body = os.environ.get(a.body_env, "")[:_MAX_BODY]

    res = check(body, a.head, _changed_files(a.base, a.head), _delta_files(a.base, a.head))
    print(f"class from the touched paths: {res.derived_class}")
    for r in res.class_reasons[:40]:
        print(f"  {_safe(r)}")
    for n in res.notes:
        print(f"note: {_safe(n)}")
    for p in res.problems:
        print(f"::{'warning' if a.draft else 'error'}::{_safe(p)}")
    if not res.problems:
        print("gates table: complete for this class, every row on the head")
        return 0
    if a.draft:
        print("draft PR: reported, not failed")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
