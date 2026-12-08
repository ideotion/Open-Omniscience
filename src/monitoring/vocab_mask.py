"""Free text that may leave the machine, reduced to the app's own words (row 831).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY AN ALLOW-LIST. A run journal's error message, a discard's reason and a merge statement's label are the texts the maintainer
diagnoses an import from, so the Diagnostics zip keeps them; and they can carry what the user typed or owns: a backup's label, a
folder, a file name, a host, an address, a passphrase someone pasted, a quoted value from a row. A deny-list (replace the label,
replace paths) was read adversarially and lost on every count: a label as a substring of a word, a path with a space in it, a
relative path, a bare file name, an e-mail, a host and port, a passphrase not written as ``name=value``, a quoted SQL value. So
this keeps a token only when it is KNOWN, and everything else becomes ``<x>``:

* a token survives when it is a number (``28``, ``3.5``), or a word of the app's own VOCABULARY: the identifiers and the
  non-docstring string literals of the packages that write these texts (:data:`VOCAB_PACKAGES`, read once per process, see
  :func:`vocabulary`), plus the fixed error words of the OS, SQLite and Python (:data:`FIXED_PHRASES`, the builtin exception
  names). A hyphenated token must be in the vocabulary WHOLE (``group-discarded``; never ``smith-family`` because both halves
  are words); a dotted token survives when every part is a word (``inc.articles``, ``sqlite3.OperationalError``), never when a
  part is a number (``10.0.0.5``);
* anything inside quotes (``'...'``, ``"..."``, a backtick pair) is ``<x>`` whole; the one exception is an app THREAD NAME
  alone in its quotes (a write gate's holder, ``holder='oo-wiki-drain'``): a ``"oo-..."`` literal of the source tree, or an
  f-string prefix of one (``oo-dump-{key}``) followed by lower-case letters, digits and ``_`` (:func:`build_thread_names`);
* a run of non-space characters that holds ``/``, ``\\``, ``@`` or ``://`` (a path, an address, a URL) is ``<x>`` whole, unless
  it is a vocabulary word itself (``I/O``) or only digits and separators (``1,234/5,678``);
* after a secret-ish word (passphrase, password, passwd, key, keys, token, secret, any case) the rest of that clause, up to
  ``;``, ``,``, a newline or the end, is ``<x>``; not in a statement the program wrote (``sql=True``), not in a dotted
  identifier (``o.key``) and not before a bound parameter (``key = ?``);
* the fixed phrases are kept as phrases wherever they appear (``FOREIGN KEY constraint failed`` keeps its words though it
  holds ``KEY``).

What it cannot do, stated: a private word that is ALSO an app word (a label made of ordinary words, "photos", "set") survives
as that word, because nothing in a token says whose it is. Each survivor is a word this program itself contains.
"""

from __future__ import annotations

import ast
import builtins
import re
import threading
from pathlib import Path

#: The packages whose words are the vocabulary: the ones that write the run journal, the import's errors, the merge's statements
#: and the database's schema. Not the ingest, analytics or NLP code, whose literals include word lists of the world (names,
#: places) that must not become "the app's own words".
VOCAB_PACKAGES = ("backup", "database", "monitoring", "safety", "scheduler", "paths.py", "api/diagnostics")

#: The error words of the OS, SQLite and Python that reach these texts, kept as whole phrases.
FIXED_PHRASES = (
    "database is locked",
    "database table is locked",
    "database disk image is malformed",
    "file is not a database",
    "attempt to write a readonly database",
    "unable to open database file",
    "disk I/O error",
    "UNIQUE constraint failed",
    "FOREIGN KEY constraint failed",
    "NOT NULL constraint failed",
    "CHECK constraint failed",
    "no such table",
    "no such column",
    "no such savepoint",
    "cannot start a transaction within a transaction",
    "cannot commit - no transaction is active",
    "interrupted",
    "out of memory",
    "No such file or directory",
    "No space left on device",
    "Permission denied",
    "Operation not permitted",
    "Read-only file system",
    "Too many open files",
    "Is a directory",
    "Not a directory",
    "Directory not empty",
    "File exists",
    "Device or resource busy",
    "Input/output error",
    "Invalid argument",
    "Broken pipe",
    "Cannot allocate memory",
    "Resource temporarily unavailable",
    "Errno",
    "WinError",
    "Traceback (most recent call last)",
    "timed out",
)

MASK = "<x>"
_TOKEN = re.compile(r"[A-Za-z0-9_]+(?:[-.][A-Za-z0-9_]+)*")
_NUMBER = re.compile(r"\A\d+(?:\.\d+)?[A-Za-z]{0,3}\Z")  # 28, 3.5, 30.0s, 2048mb
_SEP_RUN = re.compile(r"[^\s]*(?:[/\\@]|://)[^\s]*")
_DIGIT_SEPS = re.compile(r"\A[\d,./:]+\Z")
_QUOTED = re.compile(r"(?<!\w)'[^'\n]*'(?!\w)|\"[^\"\n]*\"|`[^`\n]*`")
_SECRET_WORD = re.compile(r"(?i)\b(?:passphrases?|passwords?|passwd|keys?|tokens?|secrets?)\b")
_CLAUSE_END = re.compile(r"[;,\n]")
_PHRASE_MARK = "\x00{}\x00"
_PHRASE_BACK = re.compile(r"\x00(\d+)\x00")

_LOCK = threading.Lock()
_VOCAB: frozenset[str] | None = None
_THREADS: tuple[frozenset[str], tuple[str, ...]] | None = None
_THREAD_WHOLE = re.compile(r"[\"'](oo-[a-z0-9][a-z0-9-]*[a-z0-9])[\"']")
_THREAD_PREFIX = re.compile(r"f[\"'](oo-[a-z0-9-]*-)\{")
_THREAD_SUFFIX = re.compile(r"\A[a-z0-9_]{1,32}\Z")


def _src_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _docstring_ids(tree: ast.AST) -> set[int]:
    """The ids of every expression-statement string (docstrings and bare strings): prose, not the app's words."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            out.add(id(node.value))
    return out


def _words_of(text: str, into: set[str]) -> None:
    for tok in _TOKEN.findall(text):
        low = tok.lower()
        into.add(low)
        for part in re.split(r"[-.]", low):
            if part:
                into.add(part)


def build_vocabulary(root: Path | None = None) -> frozenset[str]:
    """The identifiers and non-docstring string literals of :data:`VOCAB_PACKAGES` under ``root`` (``src/``), lower case,
    plus the builtin exception names and the words of :data:`FIXED_PHRASES`. Deterministic for a given tree. A file that does not
    parse adds nothing (it is not counted as words)."""
    base = root or _src_root()
    words: set[str] = set()
    files: list[Path] = []
    for pkg in VOCAB_PACKAGES:
        p = base / pkg
        if p.is_file():
            files.append(p)
        elif p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
    for f in files:
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001, S112 - an unparsable file contributes no words
            continue
        docs = _docstring_ids(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                _words_of(node.id, words)
            elif isinstance(node, ast.Attribute):
                _words_of(node.attr, words)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                _words_of(node.name, words)
            elif isinstance(node, ast.arg | ast.keyword):
                if node.arg:
                    _words_of(node.arg, words)
            elif isinstance(node, ast.alias):
                _words_of(node.name, words)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                _words_of(node.value, words)
    for name in dir(builtins):
        if name.endswith(("Error", "Exception", "Warning", "Exit", "Interrupt")):
            words.add(name.lower())
    for phrase in FIXED_PHRASES:
        _words_of(phrase, words)
    words.add("i/o")
    return frozenset(w for w in words if not w.isdigit())


def vocabulary() -> frozenset[str]:
    """:func:`build_vocabulary` once per process (a few seconds over the source tree; a Diagnostics build is minutes)."""
    global _VOCAB
    with _LOCK:
        if _VOCAB is None:
            _VOCAB = build_vocabulary()
        return _VOCAB


def build_thread_names(root: Path | None = None) -> tuple[frozenset[str], tuple[str, ...]]:
    """The app's thread names, from the WHOLE source tree: every ``"oo-..."`` literal, and every f-string prefix ``f"oo-...-{"``
    (``oo-dump-{entry.key}``). A gate holder or a thread in a message is one of these, and it is the fact a stall is read from."""
    base = root or _src_root()
    whole: set[str] = set()
    prefixes: set[str] = set()
    for f in sorted(base.rglob("*.py")):
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001, S112 - an unreadable file names no thread
            continue
        if "oo-" not in text:
            continue
        whole.update(_THREAD_WHOLE.findall(text))
        prefixes.update(_THREAD_PREFIX.findall(text))
    return frozenset(whole), tuple(sorted(p for p in prefixes if len(p) > 3))


def thread_names() -> tuple[frozenset[str], tuple[str, ...]]:
    global _THREADS
    with _LOCK:
        if _THREADS is None:
            _THREADS = build_thread_names()
        return _THREADS


def _is_thread_name(tok: str, threads: tuple[frozenset[str], tuple[str, ...]]) -> bool:
    whole, prefixes = threads
    if tok in whole:
        return True
    return any(tok.startswith(p) and _THREAD_SUFFIX.match(tok[len(p):]) for p in prefixes)


def _token_kept(tok: str, vocab: frozenset[str], threads: tuple[frozenset[str], tuple[str, ...]] = (frozenset(), ())) -> bool:
    if _NUMBER.match(tok):
        return True
    if tok.startswith("oo-") and _is_thread_name(tok, threads):
        return True
    low = tok.lower()
    if low in vocab:
        return True
    if "." in tok and "-" not in tok:
        parts = low.split(".")
        return all(p and not p.isdigit() and p in vocab for p in parts)
    return False


def masked(
    text: str,
    *,
    sql: bool = False,
    vocab: frozenset[str] | None = None,
    threads: tuple[frozenset[str], tuple[str, ...]] | None = None,
    limit: int = 2000,
) -> str:
    """``text`` with every token that is not a number, an app word or an app thread name replaced by ``<x>`` (the module
    docstring's rules), the secret check of the shared scrubber applied on top, then cut to ``limit``. ``sql``: the text is a
    statement the program wrote (a beat's or a merge step's SQL label), so the secret-clause rule is off (``WHERE key = ?`` is a
    column, not a secret); quotes, paths and unknown tokens are masked as anywhere else."""
    from src.monitoring.secret_scrub import scrubbed_value

    v = vocab if vocab is not None else vocabulary()
    th = threads if threads is not None else thread_names()
    s = str(text)
    phrases: list[str] = []

    def keep_phrase(m: re.Match[str]) -> str:
        phrases.append(m.group(0))
        return _PHRASE_MARK.format(len(phrases) - 1)

    for phrase in sorted(FIXED_PHRASES, key=len, reverse=True):
        s = re.sub(re.escape(phrase), keep_phrase, s, flags=re.IGNORECASE)
    # Quoted text is <x> whole; the one exception is an app thread name alone in its quotes (a gate holder: holder='oo-wiki-drain').
    s = _QUOTED.sub(lambda m: m.group(0) if _is_thread_name(m.group(0)[1:-1], th) else MASK, s)

    def sep_run(m: re.Match[str]) -> str:
        run = m.group(0)
        if "\x00" in run or MASK in run:
            return run
        bare = run.strip(".,;:()[]{}")
        if bare.lower() in v or _DIGIT_SEPS.match(bare):
            return run
        return MASK

    s = _SEP_RUN.sub(sep_run, s)
    # A secret-ish word masks the rest of its clause: the value may be any shape, quoted or not, with or without "=".
    out: list[str] = []
    pos = 0
    for m in [] if sql else _SECRET_WORD.finditer(s):
        if m.start() < pos:
            continue
        if s[m.start() - 1:m.start()] == "." or s[m.end():m.end() + 1] == ".":
            continue  # a dotted identifier (o.key, inc.key.value), not a secret
        if re.match(r"\s*[=:]?\s*\?", s[m.end():]):
            continue  # a bound parameter (key = ?): there is no value in the text
        out.append(s[pos:m.end()])
        end = _CLAUSE_END.search(s, m.end())
        stop = end.start() if end else len(s)
        rest = s[m.end():stop]
        # Keep the fixed phrases inside the clause ("FOREIGN KEY constraint failed" was protected above as a whole).
        kept = "".join(f" {x.group(0)}" for x in _PHRASE_BACK.finditer(rest))
        out.append((f" {MASK}" if rest.strip() and not kept else kept) if rest.strip() else rest)
        pos = stop
    out.append(s[pos:])
    s = "".join(out)

    def token(m: re.Match[str]) -> str:
        return m.group(0) if _token_kept(m.group(0), v, th) else MASK

    pieces = re.split(r"(\x00\d+\x00|<x>)", s)
    s = "".join(p if (p == MASK or _PHRASE_BACK.fullmatch(p)) else _TOKEN.sub(token, p) for p in pieces)
    s = _PHRASE_BACK.sub(lambda m: phrases[int(m.group(1))], s)
    s = re.sub(r"(?:<x>[\s]*){2,}", lambda m: MASK + (" " if m.group(0).endswith(" ") else ""), s)
    checked = scrubbed_value(s)
    return (checked if isinstance(checked, str) else MASK)[:limit]
