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

WHAT IT CANNOT ESTABLISH. The table is the author's own statement. The check holds it to a shape
(the rows its class needs, each naming the current head) and makes an under-classed PR visible; it
does not prove that a read happened or that the named run exists, ran on that head, or passed.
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
import unicodedata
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
        "src/api/main.py",
        "src/llm/*",
        "tests/test_network_consent.py",
        "tests/test_airplane_*",
        "tests/test_ssrf_*",
        "tests/test_consent_*",
        "tests/test_custody_consent_*",
    ),
    "schema/migrations": (
        "migrations/*",
        "src/database/models.py",
        "alembic.ini",
    ),
    "workflows": (
        ".github/*",
        ".gitattributes",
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
            r"(?:^|[;:])[ \t]*+(?:import[ \t]++[\w., \t]*?|from[ \t]++)\b(?:requests|httpx|urllib|urllib3|http|aiohttp"
            r"|websockets|ftplib|smtplib|imaplib|poplib|telnetlib|socket|ssl|xmlrpc|opentimestamps|paramiko|pycurl)\b",
            re.M,
        ),
        re.compile(r"\b(?:guarded_session|EthicalFetcher|activate_kill_switch|clear_kill_switch"
                   r"|import_module|__import__|socketserver|open_connection|multiprocessing\.connection|webbrowser"
                   r"|fromhex|b64decode|codecs\.decode|marshal|zipimport)\b"),
        # A plain file that calls into the egress, AI or privacy code is egress code too.
        re.compile(r"(?:^|[;:])[ \t]*+(?:from|import)[ \t]++src\.(?:ingest|llm|privacy)\b", re.M),
    ),
    ".js": (re.compile(r"\bensureOnline\s*+\("), re.compile(r"\bconsent\s*+:\s*+true\b"),
            re.compile(r"\b(?:sendBeacon|WebSocket|EventSource|XMLHttpRequest)\b"),
            re.compile(r"\b(?:fetch|import)\s*+\(\s*+[\'\"`](?:https?:)?//", re.I),
            re.compile(r"\b(?:import|from)\s*+[\'\"`](?:https?:)?//", re.I)),
    ".html": (re.compile(r"\bensureOnline\s*+\("), re.compile(r"\bconsent\s*+:\s*+true\b"),
              re.compile(r"\b(?:import|from)\s*+[\'\"`](?:https?:)?//", re.I),
              re.compile(r"(?:src|href)\s*+=\s*+[\'\"]?(?:https?:)?//", re.I)),
    ".svg": (re.compile(r"(?:src|href)\s*+=\s*+[\'\"]?(?:https?:)?//", re.I),
             re.compile(r"url\(\s*+[\'\"]?(?:https?:)?//|@import", re.I)),
    ".css": (re.compile(r"url\(\s*+[\'\"]?(?:https?:)?//|@import", re.I),),
}
CONTENT_MARKERS[".sh"] = (re.compile(r"\b(?:curl|wget|nc|ncat|socat|ssh|scp|rsync)\b"),)
CONTENT_MARKERS[".bash"] = CONTENT_MARKERS[".sh"]
CONTENT_MARKERS[".pyw"] = CONTENT_MARKERS[".py"]
for _ext in (".mjs", ".cjs", ".jsx", ".ts", ".tsx"):
    CONTENT_MARKERS[_ext] = CONTENT_MARKERS[".js"]
CONTENT_MARKERS[".htm"] = CONTENT_MARKERS[".html"]
CONTENT_MARKERS[".xhtml"] = CONTENT_MARKERS[".html"]

#: A ledger fragment, one level under its folder (a path is matched with a regex, never a glob).
_LEDGER_FRAGMENT = "LEDGER-FRAGMENT"
_LEDGER_FRAGMENT_RE = re.compile(r"docs/ledger/(?:shipped|shipped_log|lessons|rulings)\.d/[^/]+\.(?:csv|md)")

#: The rulings that allow a gate row to name an earlier head, and what may differ since.
DELTA_RULES: dict[str, tuple[str, ...]] = {
    "R1059": ("docs/process/release-notes-*-lines.md",),
    "R735": ("src/static/locales/*.json", _LEDGER_FRAGMENT),
    "R814": ("src/static/locales/*.json", _LEDGER_FRAGMENT),
}
#: A Delta never covers the strings read: its job is to read the strings as they are at the head.
_NO_DELTA_ROWS = ("strings x12",)

#: A head is named by at least 9 hex characters (a 7-character prefix is cheap to collide with).
_SHA = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{9,40})(?![0-9a-fA-F])")
#: A run id is written as "run <id>" or as an /actions/runs/<id> address.
_RUN_ID = re.compile(r"(?:\brun\s*+(?:#\s*+)?|/actions/runs/)([0-9]{8,12})(?![0-9])", re.I)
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
_TRUNCATED = "\x00<truncated by pr_gates>"
#: Stands for a symlink or a submodule on one side: what it points at is not in the diff, so it is
#: never judged plain.
_LINK = "\x00<symlink or submodule>"
#: Most bytes of one file read for the content markers: a marker sits near the top of a file.
_MAX_BLOB = 2_000_000


def _git(*args: str) -> str:
    return subprocess.run([*_GIT, *args], check=True, capture_output=True, text=True).stdout


def _git_ok(*args: str) -> str | None:
    p = subprocess.run([*_GIT, *args], capture_output=True)
    if p.returncode != 0:
        return None
    # Bytes in, text out: a binary or non-UTF-8 file must never crash the check. A blob longer than
    # the cap ends in _TRUNCATED, which text_marker reads as "too large to judge: coordinator".
    if len(p.stdout) > _MAX_BLOB:
        return p.stdout[:_MAX_BLOB].decode("utf-8", errors="replace") + _TRUNCATED
    return p.stdout.decode("utf-8", errors="replace")


def _names(*diff_args: str) -> list[str]:
    """Changed paths, NUL-separated and unquoted, so an unusual file name is still its own name."""
    out = subprocess.run([*_GIT, "diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", *diff_args],
                         check=True, capture_output=True).stdout
    return [n.decode("utf-8", errors="surrogateescape") for n in out.split(b"\0") if n]


def path_category(path: str) -> str | None:
    if path.rsplit("/", 1)[-1].casefold() == ".gitattributes":
        return "workflows"   # at any depth: it can change how git merges and diffs the tree
    if path.rsplit("/", 1)[-1].casefold() == ".gitmodules":
        return "workflows"
    # Case-folded: on a case-insensitive clone "SRC/Ingest/x.py" is src/ingest/x.py.
    for cat, globs in COORDINATOR_GLOBS.items():
        if any(fnmatch.fnmatchcase(path.casefold(), g.casefold()) for g in globs):
            return cat
    return None


_CODING = re.compile(r"^[ \t\f]*+#[^\n]*?coding[:=][ \t]*+([-\w.]++)", re.M)
_PLAIN_CODINGS = {"utf-8", "utf8", "utf_8", "ascii", "us-ascii", "latin-1", "latin1", "iso-8859-1",
                  "iso8859-1", "utf-8-sig"}


def _odd_coding(text: str) -> bool:
    """PEP 263: a coding cookie that names anything but UTF-8, ASCII or Latin-1. Read in the first
    1,000 characters whatever the line breaks, AND in Python's own first two lines however long,
    so neither a separator nor a long first line can move the cookie out of view."""
    text = text.lstrip("\ufeff")
    window = re.sub(r"[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", "\n", text[:1000])
    two_lines = "\n".join(re.split(r"\r\n|\r|\n", text, maxsplit=2)[:2])
    return any(m.group(1).lower() not in _PLAIN_CODINGS
               for view in (window, two_lines) for m in _CODING.finditer(view))


def text_marker(path: str, text: str | None) -> bool:
    if not text:
        return False
    ext = os.path.splitext(path)[1].lower()
    markers = CONTENT_MARKERS.get(ext, ())
    if not markers:
        return False
    if _TRUNCATED in text or len(text.encode("utf-8", errors="surrogateescape")) >= _MAX_BLOB:
        return True   # too large to read whole: never assume it is plain
    if "\x00" in text or text.startswith(("\ufffd\ufffd", "\ufeff\x00")):
        # UTF-16/32 (a BOM the browser honours) or binary: not text this check can read.
        return True
    if ext in (".py", ".pyw") and ("\ufffd" in text or _odd_coding(text)):
        # "# coding: utf-7" makes "+AGk-mport socket" an import, and bytes that are not UTF-8
        # (a Latin-1 "s\xbacket" is NFKC "socket") are read by Python, not by this check.
        return True
    # Python reads identifiers NFKC-normalised ("import ｓocket" imports socket): match what runs.
    text = unicodedata.normalize("NFKC", text)
    # The shapes a pattern would otherwise miss: a byte-order mark, CR-only or form-feed line
    # breaks, and backslash continuations.
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").replace("\f", " ")
    text = text.replace("\\\n", " ")
    return any(p.search(text) for p in markers)


#: Files Python loads or runs that no text marker can read.
_OPAQUE_EXT = (".pyc", ".pyo", ".pyd", ".so", ".pth", ".dll", ".dylib")


def classify(changed: dict) -> tuple[str, list[str]]:
    """``changed`` maps each path to (base side, head side): a text, None (added or removed), or a
    list of texts (every version of the file seen on that side)."""
    reasons = []
    for path in sorted(changed):
        cat = path_category(path)
        if cat:
            reasons.append(f"{path}: {cat}")
            continue
        # Each side is one text or a list of texts (every version of the file the check saw); each
        # version is judged on its own, so a large or odd one can never hide another.
        if os.path.splitext(path)[1].lower() in _OPAQUE_EXT:
            reasons.append(f"{path}: compiled code or a path file Python runs")
            continue
        texts = [t for side in changed[path] for t in (side if isinstance(side, list) else [side])]
        if _LINK in texts:
            reasons.append(f"{path}: symlink or submodule")
            continue
        if any(text_marker(path, t) for t in texts):
            reasons.append(f"{path}: egress/consent code")
    return (COORDINATOR if reasons else PLAIN), reasons


#: parse_table's answer when it will not judge: something above or in the table could change how
#: GitHub renders it (a code fence, an HTML block, an inline comment opener), so it reads nothing.
UNREADABLE = "\x00unreadable"
_RISKY = re.compile(r"`{3,}|~{3,}|<!--|-->|^[ \t]*+<|<\s*+/?\s*+(?:details|summary|pre|code|script|style"
                    r"|textarea|table|div|template|xmp|plaintext|listing|noscript)\b", re.I)
_DELIM_CELL = re.compile(r"\s*:?-+:?\s*")
_MAX_CELL = 2_000


def _cells(line: str) -> list[str]:
    """A table row's cells, split on pipes that are not escaped."""
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") and not inner.endswith("\\|") else inner
    return [c.strip() for c in re.split(r"(?<!\\)\|", inner)]


def _visible(text: str) -> str | None:
    """The text GitHub shows for a cell, or None when this check will not say what that is.
    A plain [text](url) link shows its text. Otherwise only plain ASCII (and "×") is read: tags,
    entities, escapes, images, footnotes, strikethrough or other characters could make GitHub
    show something other than what is read here, so the table is then not read at all."""
    text = re.sub(r"(?<![!\\])\[([A-Za-z0-9 .,:;()#/_+'=@%?`-]*+)\]\([^()\s]*+\)", r"\1", text)
    plain = text.replace("×", "x")
    return text if re.fullmatch(r"[A-Za-z0-9 \t.,:;()#/_+*'\"=@%?`-]*+", plain) else None


def parse_table(body: str) -> dict[str, str]:
    """Rows of the first markdown table under a '## Gates' heading: {label: rest of the row}.

    Fails closed rather than imitating a markdown renderer: whole-line HTML comments (opening at
    column 0, closing at a line end) are dropped, and if any code fence, HTML block, <details> or
    other comment marker appears above the end of the table, nothing is read ({UNREADABLE: ...}).
    The table starts at column 0 after a blank line or the heading, has a delimiter row with the
    header's column count, and each row keeps only the header's cells, with link targets and HTML
    tags removed. A cell with an escaped backslash before a pipe, or over 2,000 characters, makes
    the table unreadable too."""
    unreadable = {UNREADABLE: "1"}
    lines: list[str] = []
    risky: list[bool] = []
    in_comment = False
    for ln in re.split(r"\r\n|\r|\n", body):
        if in_comment:
            in_comment = not ln.rstrip().endswith("-->")
            lines.append("")
            risky.append("-->" in ln and not ln.rstrip().endswith("-->"))
            continue
        if ln.startswith("<!--"):
            rest = ln[4:]
            in_comment = not rest.rstrip().endswith("-->")
            lines.append("")
            # Another comment marker on the same line is more than this check will reason about.
            # Another comment marker on the same line ("<!-->", "<!--->", "a --> b") is more than
            # this check will reason about.
            risky.append(bool(_RISKY.search(rest.rstrip()[:-3] if not in_comment else rest))
                         or rest.startswith((">", "->")))
            continue
        lines.append(ln)
        risky.append(bool(_RISKY.search(ln)))
    start = next((i for i, ln in enumerate(lines) if re.fullmatch(r" {0,3}#{2,4}[ \t]++Gates\b.*", ln, re.I)), None)
    if start is None:
        return {}
    i = start + 1
    while i < len(lines) and not lines[i].startswith("|"):
        if re.match(r" {0,3}#", lines[i]):
            return {}
        i += 1
    if i + 1 >= len(lines) or (i > start + 1 and lines[i - 1].strip()):
        return {}   # no table, or a "table" that would render as part of a paragraph
    header, delim = _cells(lines[i]), _cells(lines[i + 1])
    if len(delim) != len(header) or not all(_DELIM_CELL.fullmatch(c) for c in delim):
        return {}   # no delimiter row: GitHub shows the lines as text, not a table
    end = i + 2
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    if in_comment and end >= len(lines) or any(risky[:end]):
        return unreadable
    rows: dict[str, str] = {}
    for ln in lines[i + 2:end]:
        if "\\\\|" in ln or len(ln) > _MAX_CELL * len(header):
            return unreadable
        cells = (_cells(ln) + [""] * len(header))[:len(header)]
        if any(len(c) > _MAX_CELL for c in cells):
            return unreadable
        shown = [_visible(c) for c in cells]
        if None in shown:
            return unreadable
        label = re.sub(r"\s+", " ", shown[0].replace("×", "x").strip("*_ ")).lower()
        if label in ("gate", "row"):
            continue
        rows.setdefault(label, " | ".join(shown[1:]))
    return rows


def _shas(text: str) -> list[str]:
    # A token of digits only is a run id or a number, not a SHA (a short SHA with no letter is
    # rare; writing it longer gives it one). Upper-case hex is kept, and never equals the head.
    return [t for t in _SHA.findall(text) if re.search(r"[a-fA-F]", t)]


def _delta_allows(path: str, allowed: tuple[str, ...]) -> bool:
    for g in allowed:
        if g == _LEDGER_FRAGMENT:
            if _LEDGER_FRAGMENT_RE.fullmatch(path):
                return True
        elif fnmatch.fnmatchcase(path, g) and "/" not in path[len(g.rsplit("/", 1)[0]) + 1:]:
            return True
    return False


def check(body: str, head: str, changed: dict[str, tuple[str | None, str | None]],
          delta_files_since=None) -> Result:
    """``delta_files_since(sha)`` returns the files the PR itself changed between ``sha`` and the head
    (main's own changes left out), or None when ``sha`` is unknown."""
    cls, reasons = classify(changed)
    res = Result(cls, reasons)
    rows = parse_table(body)
    if UNREADABLE in rows:
        res.problems.append("the gates table cannot be read safely: a code fence, an HTML block or "
                            "an inline comment marker comes above or inside it; move the '## Gates' "
                            "section above it, keep comments on lines of their own")
        return res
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
            if delta_rule and delta_files_since is not None and label not in _NO_DELTA_ROWS \
                    and re.fullmatch(r"[0-9a-f]{9,40}", sha):
                files = delta_files_since(sha)
                allowed = DELTA_RULES[delta_rule]
                if files is not None and all(_delta_allows(f, allowed) for f in files):
                    res.notes.append(f"row '{label}' covers {sha}; the delta to the head is {delta_rule}-only")
                    continue
            res.problems.append(f"row '{label}' names {sha}, not the PR head {head[:12]}")
    return res


# --------------------------------------------------------------------------- git side

class MultipleMergeBases(Exception):
    """The PR's history has more than one best common ancestor with the base (a criss-cross merge).
    git would pick one of them, and a file resolved to the side it did not pick would be hidden from
    both the class and the delta, so the check refuses to judge until main's tip is merged in."""


class NotMergeable(Exception):
    """The head does not merge cleanly into the base: there is no landed version to judge yet."""


def _merge_base(a: str, b: str) -> str:
    bases = _git("merge-base", "--all", a, b).split()
    if not bases:
        raise subprocess.CalledProcessError(1, "merge-base")   # unrelated histories
    if len(bases) != 1:
        raise MultipleMergeBases(f"{len(bases)} merge bases")
    return bases[0]


_ZERO = "0" * 40
_LINK_MODES = ("120000", "160000")


def _raw(*diff_args: str) -> list[tuple[str, str, str, str, str]]:
    """(old mode, new mode, old blob, new blob, path) for each changed path, NUL-separated."""
    out = subprocess.run([*_GIT, *diff_args, "--raw", "-z", "--no-renames", "--no-abbrev",
                          "--ignore-submodules=none"], check=True, capture_output=True).stdout
    parts = out.split(b"\0")
    rows = []
    for i in range(0, len(parts) - 1, 2):
        meta = parts[i].decode("ascii", errors="replace").lstrip(":").split()
        if len(meta) >= 4:
            rows.append((meta[0], meta[1], meta[2], meta[3],
                         parts[i + 1].decode("utf-8", errors="surrogateescape")))
    return rows


def _pr_commits(head: str, *exclude: str) -> list[str]:
    """The PR's own non-merge commits. GitHub's rebase-merge lands each of them and drops the
    merges, so a change a later merge resolved away still reaches main that way."""
    args = ["log", "--no-merges", "--format=%H", head, *(f"^{x}" for x in exclude)]
    return [c for c in _git(*args).split() if c]


def _blob(sha: str, cache: dict[str, str | None]) -> str | None:
    if sha == _ZERO:
        return None
    if sha not in cache:
        cache[sha] = _git_ok("cat-file", "blob", sha)
    return cache[sha]


def _changed_files(base: str, head: str) -> dict[str, tuple[list[str], list[str]]]:
    """The net change from the merge base to the head, PLUS every path any of the PR's own commits
    touched, with every version of each file the check saw: a change undone by a later merge still
    counts, and so does main's current copy (a merge or squash joins the PR's edit to it)."""
    mb = _merge_base(base, head)
    cache: dict[str, str | None] = {}
    sides: dict[str, tuple[list[str], list[str]]] = {}

    def add(rows):
        for om, nm, ob, nb, path in rows:
            if not path:
                continue
            old, new = sides.setdefault(path, ([], []))
            for mode, blob, side in ((om, ob, old), (nm, nb, new)):
                if mode in _LINK_MODES:
                    side.append(_LINK)
                elif (t := _blob(blob, cache)) is not None:
                    side.append(t)

    add(_raw("diff", mb, head))
    for c in _pr_commits(head, base):
        add(_raw("diff-tree", "-r", "--root", "--no-commit-id", c))
    # What GitHub lands with a merge commit or a squash is the three-way merge of the base tip and
    # the head, a version none of the above may be: two harmless edits can merge into egress code.
    # Merge attributes come from the base, never from the PR's own .gitattributes files.
    p = subprocess.run([*_GIT, "-c", f"attr.tree={base}", "merge-tree", "--write-tree",
                        "--no-messages", base, head], capture_output=True,
                       env={**os.environ, "GIT_ATTR_SOURCE": base})
    if p.returncode == 1:
        raise NotMergeable("conflict")
    if p.returncode != 0 or not p.stdout.split():
        raise subprocess.CalledProcessError(p.returncode, "merge-tree")
    result = p.stdout.split()[0]
    add([(om, nm, _ZERO, nb, path) for om, nm, _ob, nb, path in _raw("diff-tree", "-r", base, result)])
    for path, (_old, new) in sides.items():
        entry = _entry(result, path)
        if entry is not None:
            if _mode(entry) in _LINK_MODES:
                new.append(_LINK)
            elif (t := _blob(entry.split(b"\t", 1)[0].split()[-1].decode("ascii", "replace"), cache)) is not None:
                new.append(t)
    for path, (old, _new) in sides.items():
        entry = _entry(base, path)
        if entry is not None:
            if entry.split(b" ", 1)[0].decode("ascii", "replace") in _LINK_MODES:
                old.append(_LINK)
            elif (t := _blob(entry.split(b"\t", 1)[0].split()[-1].decode("ascii", "replace"), cache)) is not None:
                old.append(t)
    return sides


def _keys_only_added(before: str | None, after: str | None) -> bool:
    import json
    try:
        def strict(c: str):
            raise ValueError(c)   # NaN/Infinity: the browser's JSON.parse refuses the whole file
        old = json.loads(before, parse_constant=strict) if before else {}
        new = json.loads(after, parse_constant=strict) if after else None
    except (ValueError, RecursionError):
        return False
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    # Compared as JSON text, so 1 and true (equal in Python, not in the browser) differ.
    same = lambda a, b: json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)  # noqa: E731
    # An added value is shown by the UI, some of it as HTML: markup or an address needs a read.
    if any(k not in old and ("<" in json.dumps(v) or "//" in json.dumps(v)) for k, v in new.items()):
        return False
    return all(k in new and same(new[k], v) for k, v in old.items())


def _entry(rev: str, path: str) -> bytes | None:
    """Mode, type and blob of one path at one commit (a chmod or a file-to-symlink swap counts)."""
    p = subprocess.run(["git", "--literal-pathspecs", "-c", "core.quotePath=false", "ls-tree", "-z",
                        "--full-tree", rev, "--", path], capture_output=True)
    return p.stdout if p.returncode == 0 and p.stdout else None


def _mode(entry: bytes | None) -> str:
    return entry.split(b" ", 1)[0].decode("ascii", "replace") if entry else "000000"


def _delta_kind(path: str, old_mode: str, new_mode: str, existed: bool, before, after) -> str:
    """How one changed path reads for a Delta row: the path itself when its change is of the kind a
    delta may cover by its place, otherwise a prefixed name no allowed pattern matches."""
    if old_mode in _LINK_MODES or new_mode in _LINK_MODES:
        return "LINK:" + path
    # A locale file passes only when keys were ADDED (R735): no key removed, none changed.
    if path.startswith("src/static/locales/") and not _keys_only_added(before(), after()):
        return "LOCALE-VALUES-CHANGED:" + path
    # A ledger fragment counts as allowed only when it is NEW in the delta.
    if path.startswith("docs/ledger/") and existed:
        return "EDITED-LEDGER-FRAGMENT:" + path
    return path


def _delta_files(base: str, head: str):
    def since(sha: str) -> list[str] | None:
        if not re.fullmatch(r"[0-9a-f]{9,40}", sha) or _git_ok("cat-file", "-e", f"{sha}^{{commit}}") is None:
            return None
        if _git_ok("merge-base", "--is-ancestor", sha, head) is None:
            return None
        mb = _merge_base(base, head)
        # The reviewed SHA must be one of the PR's own commits, never a commit already on main.
        if _git_ok("merge-base", "--is-ancestor", sha, mb) is not None:
            return None
        try:
            mb_sha = _merge_base(base, sha)
        except (MultipleMergeBases, subprocess.CalledProcessError):
            return None
        files = []
        net = _names(sha, head)
        cache: dict[str, str | None] = {}
        touched: set[str] = set()
        # Every PR commit after the reviewed SHA is judged on its own change: GitHub's rebase-merge
        # lands each of them, even one a later merge resolved away.
        for c in _pr_commits(head, sha, base):
            for om, nm, ob, nb, path in _raw("diff-tree", "-r", "--root", "--no-commit-id", c):
                if not path:
                    continue
                touched.add(path)
                files.append(_delta_kind(path, om, nm, ob != _ZERO,
                                         lambda ob=ob: _blob(ob, cache), lambda nb=nb: _blob(nb, cache)))
        # Main's own change since the reviewed SHA's merge base too: a merge that keeps the reviewed
        # copy of a file main changed leaves sha..head empty for it, yet reverts main's change.
        for path in dict.fromkeys([*net, *_names(mb_sha, mb)]):
            if not path:
                continue
            # A file came from merging main, and is not the PR's delta, only when no PR commit after
            # the reviewed SHA touched it, the PR had not touched it at that SHA, and the head
            # holds it exactly as main had it.
            if path not in touched and _entry(sha, path) == _entry(mb_sha, path) \
                    and _entry(head, path) == _entry(mb, path):
                continue
            e_sha, e_head = _entry(sha, path), _entry(head, path)
            files.append(_delta_kind(path, _mode(e_sha), _mode(e_head), e_sha is not None,
                                     lambda p=path: _git_ok("show", f"{sha}:{p}"),
                                     lambda p=path: _git_ok("show", f"{head}:{p}")))
        return files
    return since


def _safe(text: str) -> str:
    """Untrusted text (a path from the PR) printed so it can never start a workflow command, in
    either the "::cmd::" or the older "##[cmd]" form: anything outside a plain set is escaped.
    A colon stays readable once a visible character precedes it: the runner reads a command only
    at the start of a line (after leading spaces), every newline is escaped, and "#" and "[" always
    are, so nothing printed can begin with a command."""
    out, seen = [], False
    for c in text:
        if (c.isalnum() and c.isascii()) or c in "._/ -,'()" or (c == ":" and seen):
            out.append(c)
            seen = seen or c != " "
        else:
            out.append(f"\\x{ord(c):02x}")
            seen = True
    return "".join(out)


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

    try:
        res = check(body, a.head, _changed_files(a.base, a.head), _delta_files(a.base, a.head))
    except MultipleMergeBases:
        # Fails even on a draft: the class itself cannot be known, so there is nothing to report.
        print("::error::the PR has more than one merge base with the base branch (a criss-cross "
              "merge): merge the current main tip into the PR, then push")
        return 1
    except NotMergeable:
        print("::error::the PR does not merge cleanly into the base branch: merge the current main tip "
              "into the PR, resolve, then push")
        return 1
    except subprocess.CalledProcessError:
        print("::error::a git command failed while reading the PR history (base or head commit not "
              "fetched, or unrelated histories): the check cannot judge this PR")
        return 1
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
