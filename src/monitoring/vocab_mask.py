"""Free text that may leave the machine, reduced to the app's own words (row 831).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY AN ALLOW-LIST. A run journal's error message, a discard's reason and a merge statement's label are the texts the maintainer
diagnoses an import from, so the Diagnostics zip keeps them; and they can carry what the user typed or owns: a backup's label, a
folder, a file name, a host, an address, a passphrase someone pasted, a quoted value from a row. A deny-list (replace the label,
replace paths) was read adversarially and lost on every count, so this keeps a token only when it is KNOWN, and everything else
becomes ``<x>``. Two adversarial reads shaped the rules below; each rule names what it answers.

THE TEXT FIRST. It is cut to four times the field's limit (a mask is never asked to read a megabyte), NUL and the other
invisible format characters are taken out (a zero-width space inside ``password`` hid it; a NUL broke the phrase markers), and it
is NFKC-normalised (fullwidth ``ｐａｓｓｗｏｒｄ`` is ``password``). Then it is read in WHITESPACE-SEPARATED CHUNKS, left to right,
by plain scans: no pattern here can backtrack across a whole field (100,000 quotes or 20,000 letters take milliseconds).

WHAT SURVIVES. A token (a run of Unicode word characters, joined by ``-`` or ``.``) survives only as:

* a NUMBER of at most six digits (``28``, ``3.5``, ``31.2``), alone or with one unit the app writes (``30.0s``, ``2048mb``); a
  longer number (a phone, a card, a PIN of seven digits) is ``<x>``, a number glued to other letters (``2048abc``) is one token
  judged whole, and a dotted run of numbers (``10.0.0.5``) is ``<x>``;
* a word of the app's VOCABULARY (:func:`build_vocabulary`): the identifiers of the packages that write these texts, split into
  their snake and camel parts, and the string literals they hand to ``raise``, to the loggers, to the run journal and to the
  database, and the words of the functions that build a refusal; plus the SQL keywords, the builtin exception names and
  :data:`FIXED_PHRASES`. Never a data table, a list of names, places or sources, or UI text. A hyphenated token must be a word
  WHOLE (``group-discarded``); a dotted one survives when every part is a word (``inc.articles``), never when a part is a number;
  a snake_case one when every part is a word (``disk_free``);
* an app THREAD NAME: a fixed ``"oo-..."`` literal of the source whole (``oo-wiki-drain``); a name built from a request
  (``oo-dump-{key}``, see ``secret_scrub.scrubbed_name``) keeps only its fixed prefix: ``oo-dump-<x>``;
* row 835: ANY name the source gives a thread it starts (:func:`build_started_names`: ``import-queue``, ``reindex-job``, a
  pool's ``oo-collect_0``, a built one as its prefix, ``bgjob-<x>``), but ONLY where the app writes a thread name: the quoted
  value right after ``holder=`` (the write gate's refusal). Anywhere else a name this rule adds is judged like any other
  token (these names are ordinary words, ``folder-backup``, and a quoted value is a user's until shown otherwise); the
  ``oo-`` names of the rule above stay kept wherever they stand, as before.

POSITIONS (row 835). Every span (a quote, a fixed phrase, the end of a secret-ish word) is computed on the text it is applied
to, never on a lowered or otherwise rewritten copy whose length may differ (:func:`_lowered`). The text is cleaned and
normalised ONCE, first, and everything after reads that one text.

WHAT IS MASKED WHOLE. Anything inside quotes (a lone thread name excepted, which is how a write gate names its holder); any chunk
that holds ``/``, ``\\``, ``@`` or ``://`` (a path, an address, a URL), unless the chunk is a vocabulary word (``I/O``) or only
digits and separators (``1,234/5,678``); and after a secret-ish word (passphrase, pass phrase, password, passwd, key, token,
secret, ``value=``, any case) EVERYTHING to the end of the field. The secret rule is off in a statement the program wrote
(``sql=True``: ``WHERE key = ?`` is a column), in a dotted name (``o.key``) and before a bound ``?``. The fixed phrases are kept
as phrases, at word boundaries (``FOREIGN KEY constraint failed`` keeps ``KEY``; ``interruptedjane`` is one unknown token).

A RUN OF NUMBERS (a phone, a card, an identity number split by spaces, ``+``, ``,``, ``-`` or ``.``) is ``<x>`` once its digits
total more than six. A combining mark is part of the word it sits on (``jan̈e`` is one unknown word), and a symbol or an emoji is
an unknown token.

A DENY-LIST ON TOP (``deny``): the words of the user's own labels, folders and file names that the journals and the import queue
hold are ``<x>`` even when they are app words ("family" in a message, when a backup is labelled "articles family"); never in SQL
or a merge step's label, which are the app's own texts. Row 835, two holes closed: a thread name is ``<x>`` when EVERY word of
it is a deny word (a backup labelled "oo-wiki-drain" passed whole inside a message; a folder named "Wiki Drain Archive" still
leaves the holder's name, "oo" is not one of its words), and a fixed phrase is kept as a phrase only when NONE of its words
is a deny word (a backup labelled "interrupted" or "Permission denied" passed as the phrase); otherwise its words are judged
one by one like any other text.

WHY THE DENY-LIST STILL MASKS THE APP'S OWN SENTENCES (row 835 b, not done). "the <x> gate busy" when a backup is labelled
"write" loses an app word, and it cannot be given back here: the mask reads the finished text, where a word the app wrote and
the same word from a label are the same characters, so any rule that keeps "the app's sentence" keeps a label that is, or
completes, that sentence (the two holes above were exactly that rule, for phrases and thread names). Telling them apart needs
the writer to hand over the sentence and its values separately, which is a change to the writers, not to this mask. Row 850
made that change for the writers of the import and export path (VALUES below) and uses it to mask MORE; the app's word is
still not given back here.

VALUES (row 850). A writer that builds its sentence with ``sentence.said`` hands over where each value stands
(``masked(values=...)``, read by the run journal's projection from ``msg_values`` beside ``msg``). What stands there is ``<x>``
without being read: the marks follow the characters through the cleaning, and every unit that holds a marked character (a
quoted span, a fixed phrase, a chunk with a path character, a token, a run of punctuation) is ``<x>`` whole; a unit that
holds none is written exactly as the rules above write it. So marking values only ever takes words away (the vocabulary
itself still grows with the source's identifiers, as it always has: a new one that starts with an underscore is a word
the mask did not show before), and a text with
no marks is read exactly as before. When the text and its values do not clean to the same characters apart and together
(a combining mark at the head of a value), the whole text is ``<x>``. The deny-list is still applied to the sentence's own
words: giving those back is a separate decision, because it shows words that are masked today.

STATED LIMIT. A private word that is also an app word, and that no label, folder or file name holds, survives as that word
in a text whose writer did not hand its values over apart (an operating system's or a library's error text, and the raise
sites ``tests/test_row850_journal_values_apart.py`` lists as left).
"""

from __future__ import annotations

import ast
import builtins
import re
import threading
import unicodedata
from pathlib import Path

#: The packages whose words are the vocabulary: the ones that write the run journal, the import's errors, the merge's statements
#: and the database's schema.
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

#: The SQL a merge statement is made of. Its names (tables, columns) come from the schema's identifiers and literals.
SQL_WORDS = frozenset(
    ["select", "insert", "into", "values", "update", "set", "delete", "from", "where", "and", "or", "not", "null", "is", "in", "like", "glob", "between", "exists", "case", "when", "then", "else", "end", "order", "by", "group", "having", "limit", "offset", "join", "left", "inner", "outer", "cross", "on", "using", "as", "distinct", "all", "union", "intersect", "except", "ignore", "replace", "conflict", "do", "nothing", "returning", "create", "drop", "alter", "table", "index", "view", "trigger", "temp", "temporary", "if", "primary", "key", "foreign", "references", "unique", "check", "default", "collate", "asc", "desc", "begin", "commit", "rollback", "savepoint", "release", "attach", "detach", "database", "pragma", "vacuum", "analyze", "reindex", "with", "recursive", "count", "sum", "min", "max", "avg", "total", "coalesce", "ifnull", "nullif", "cast", "integer", "text", "real", "blob", "rowid", "max_rowid"]
)

#: Units a number may carry, glued (``30.0s``, ``2048mb``).
UNITS = frozenset({"s", "ms", "us", "ns", "m", "h", "b", "kb", "mb", "gb", "tb", "kib", "mib", "gib", "tib", "x"})

MASK = "<x>"
_MAX_DIGITS = 6
_WORD_CHARS = re.compile(r"\w+(?:[-.]\w+)*")
_NUMBER = re.compile(r"\A([0-9]+(?:\.[0-9]+)?)([A-Za-z]{0,3})\Z")
_SECRET_WORDS = frozenset({
    "passphrase", "passphrases", "password", "passwords", "passwd", "key", "keys", "token", "tokens", "secret", "secrets",
})
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")
_LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})
_MESSAGE_CALLS = frozenset({
    "log_failure", "milestone", "mark_discarded", "statement", "execute", "executemany", "executescript", "exec_driver_sql",
    "text", "end", "run_refused", "run_ended", "_disable",
})
_MESSAGE_NAMES = re.compile(r"(?i)(refus|reason|message|msg|error|_why|\Awhy|sentence|_text\Z|_words\Z|note)")
_RAISED_NAMES = re.compile(r"(Error|Exception|Refused|Refusal|Busy|Declined|Warning)\Z")

_LOCK = threading.Lock()
_VOCAB: frozenset[str] | None = None
_THREADS: tuple[frozenset[str], tuple[str, ...]] | None = None
_THREAD_WHOLE = re.compile(r"[\"'](oo-[a-z0-9][a-z0-9-]{0,60}[a-z0-9])[\"']")
_THREAD_PREFIX = re.compile(r"f[\"'](oo-[a-z0-9-]{0,40}-)\{")
#: Row 835: the calls that start a thread under the ``name=`` they are given (``detached`` is ``api.detached_stream``'s), and
#: the shape a harvested name must have to be one.
_THREAD_STARTERS = frozenset({"Thread", "Timer", "detached"})
_STARTED_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,62}")
_STARTED_HINTS = ("Thread(", "Timer(", "thread_name_prefix", "detached(", ".name =")
_NAMED_AFTER = re.compile(r"(?i)thread|timer|worker")
_POOL_MEMBER = re.compile(r"(.+)_[0-9]{1,4}")
_HOLDER_SLOT = "holder="
StartedNames = tuple[frozenset[str], tuple[str, ...], frozenset[str]]
_STARTED: StartedNames | None = None


def _src_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _identifier_words(name: str, into: set[str]) -> None:
    """An identifier, whole and in its snake and camel parts, lower case (``WriteGateBusy`` gives ``writegatebusy``, ``write``,
    ``gate``, ``busy``)."""
    if not name:
        return
    into.add(name.lower())
    for piece in name.split("_"):
        if piece:
            into.add(piece.lower())
            for part in _CAMEL.findall(piece):
                into.add(part.lower())


def _literal_words(text: str, into: set[str]) -> None:
    for tok in _WORD_CHARS.findall(text):
        low = tok.lower()
        into.add(low)
        for part in re.split(r"[-.]", low):
            if part:
                into.add(part)


def _strings_in(node: ast.AST) -> list[str]:
    """Every string literal inside ``node`` (f-string parts included), never a docstring (an expression statement is not walked
    here: callers hand in arguments and return values only)."""
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _callee(node: ast.Call) -> tuple[str, str]:
    """``(name, owner)`` of a call: ``_LOG.warning`` is ``("warning", "_LOG")``, ``raise MergeError(...)`` ``("MergeError", "")``."""
    f = node.func
    if isinstance(f, ast.Name):
        return f.id, ""
    if isinstance(f, ast.Attribute):
        owner = f.value.id if isinstance(f.value, ast.Name) else (f.value.attr if isinstance(f.value, ast.Attribute) else "")
        return f.attr, owner
    return "", ""


def _message_literals(tree: ast.AST) -> list[str]:
    """The string literals that can become a journal's text: what is raised, logged, written to the run journal or handed to the
    database, the values of fields and keywords named like a message (``reason=``, ``item["discarded_reason"] = ...``), and
    what a function that builds a refusal or a message returns."""
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and node.exc is not None:
            out += _strings_in(node.exc)
        elif isinstance(node, ast.Call):
            name, owner = _callee(node)
            if (
                (name in _LOG_METHODS and "log" in owner.lower())
                or name in _MESSAGE_CALLS
                or _RAISED_NAMES.search(name)
            ):
                for a in node.args:
                    out += _strings_in(a)
                for kw in node.keywords:
                    out += _strings_in(kw.value)
            else:
                for kw in node.keywords:
                    if kw.arg and _MESSAGE_NAMES.search(kw.arg):
                        out += _strings_in(kw.value)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = node.value
            if value is None:
                continue
            for t in targets:
                tname = ""
                if isinstance(t, ast.Name):
                    tname = t.id
                elif isinstance(t, ast.Attribute):
                    tname = t.attr
                elif isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str):
                    tname = t.slice.value
                if tname == "__tablename__" or (tname and _MESSAGE_NAMES.search(tname)):
                    out += _strings_in(value)
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and _MESSAGE_NAMES.search(k.value):
                    out += _strings_in(v)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _MESSAGE_NAMES.search(node.name):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    out += _strings_in(sub.value)
    return out


def build_vocabulary(root: Path | None = None) -> frozenset[str]:
    """The identifiers (whole and split) and the message literals (:func:`_message_literals`) of :data:`VOCAB_PACKAGES` under
    ``root`` (``src/``), lower case, plus :data:`SQL_WORDS`, the builtin exception names and the words of :data:`FIXED_PHRASES`.
    Deterministic for a given tree; a file that does not parse adds nothing."""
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
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                _identifier_words(node.id, words)
            elif isinstance(node, ast.Attribute):
                _identifier_words(node.attr, words)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                _identifier_words(node.name, words)
            elif isinstance(node, ast.arg | ast.keyword):
                if node.arg:
                    _identifier_words(node.arg, words)
            elif isinstance(node, ast.alias):
                for part in node.name.split("."):
                    _identifier_words(part, words)
        for lit in _message_literals(tree):
            _literal_words(lit, words)
    for name in dir(builtins):
        if name.endswith(("Error", "Exception", "Warning", "Exit", "Interrupt")):
            _identifier_words(name, words)
    for phrase in FIXED_PHRASES:
        _literal_words(phrase, words)
    words |= SQL_WORDS
    words.add("i/o")
    return frozenset(w for w in words if w and not w.isdigit())


def vocabulary() -> frozenset[str]:
    """:func:`build_vocabulary` once per process (a few seconds over the source tree; a Diagnostics build is minutes)."""
    global _VOCAB
    with _LOCK:
        if _VOCAB is None:
            _VOCAB = build_vocabulary()
        return _VOCAB


def _started_literals(tree: ast.AST) -> list[tuple[str, str]]:
    """Row 835: ``(kind, text)`` for every name the module gives a thread it starts. ``whole``: a string literal handed as
    ``name=`` to :data:`_THREAD_STARTERS`, directly or through a module-level constant, or assigned to the ``.name`` of a
    variable called like a thread or a timer; ``prefix``: the fixed head of an f-string in that place (its tail comes from a
    request); ``pool``: a literal ``thread_name_prefix=`` (the executor appends ``_N``)."""
    consts: dict[str, str] = {}
    for node in getattr(tree, "body", ()):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    consts[t.id] = node.value.value
    out: list[tuple[str, str]] = []

    def take(kind: str, v: ast.AST) -> None:
        if isinstance(v, ast.Name) and v.id in consts:
            out.append((kind, consts[v.id]))
        elif isinstance(v, ast.Constant) and isinstance(v.value, str):
            out.append((kind, v.value))
        elif isinstance(v, ast.JoinedStr) and kind == "whole" and v.values:
            head = v.values[0]
            if isinstance(head, ast.Constant) and isinstance(head.value, str):
                out.append(("prefix", head.value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name, _owner = _callee(node)
            for kw in node.keywords:
                if kw.arg == "thread_name_prefix":
                    take("pool", kw.value)
                elif kw.arg == "name" and name in _THREAD_STARTERS:
                    take("whole", kw.value)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            t = node.targets[0]
            if (
                isinstance(t, ast.Attribute)
                and t.attr == "name"
                and isinstance(t.value, ast.Name)
                and _NAMED_AFTER.search(t.value.id)
            ):
                take("whole", node.value)
    return out


def build_started_names(root: Path | None = None) -> StartedNames:
    """Row 835: ``(whole, prefixes, pools)``, the names the WHOLE source tree gives the threads it starts
    (:func:`_started_literals`), whatever they begin with. ``prefixes`` longest first. A file that does not parse names none."""
    base = root or _src_root()
    found: dict[str, set[str]] = {"whole": set(), "prefix": set(), "pool": set()}
    for f in sorted(base.rglob("*.py")):
        try:
            text = f.read_text(encoding="utf-8")
            if not any(h in text for h in _STARTED_HINTS):
                continue
            tree = ast.parse(text)
        except Exception:  # noqa: BLE001, S112 - an unreadable or unparsable file names no thread
            continue
        for kind, name in _started_literals(tree):
            if _STARTED_SHAPE.fullmatch(name):
                found[kind].add(name)
    return (
        frozenset(found["whole"]),
        tuple(sorted((p for p in found["prefix"] if len(p) > 3), key=len, reverse=True)),
        frozenset(found["pool"]),
    )


def started_names() -> StartedNames:
    global _STARTED
    with _LOCK:
        if _STARTED is None:
            _STARTED = build_started_names()
        return _STARTED


def _all_words_denied(name: str, deny: frozenset[str]) -> bool:
    """Row 835: whether every word of a thread name (its fixed part) is a word of the user's own texts: the name, or its
    words in that order or another, is in a label, a folder or a file name, so it is not kept as the app's."""
    if not deny:
        return False
    parts = [p for p in re.split(r"[-._:]", name.casefold()) if p and not p.isdigit()]
    return all(p in deny for p in parts)


def _holder_name(inner: str, started: StartedNames, deny: frozenset[str] = frozenset()) -> str | None:
    """Row 835: ``inner`` (what the quotes after ``holder=`` hold) as it may leave: a fixed name of a started thread whole,
    a pool's member whole (``oo-collect_0``), a built one as its fixed prefix and ``<x>``; ``None`` when it is none of them, or
    when every word of the fixed part is a deny word."""
    whole, prefixes, pools = started
    kept = fixed = None
    pool = _POOL_MEMBER.fullmatch(inner)
    if inner in whole:
        kept = fixed = inner
    elif pool and pool.group(1) in pools:
        kept, fixed = inner, pool.group(1)
    else:
        for p in prefixes:
            if inner.startswith(p) and len(inner) > len(p):
                kept, fixed = p + MASK, p
                break
    if kept is None or fixed is None or _all_words_denied(fixed, deny):
        return None
    return kept


def build_thread_names(root: Path | None = None) -> tuple[frozenset[str], tuple[str, ...]]:
    """The app's thread names, from the WHOLE source tree: every fixed ``"oo-..."`` literal, and the fixed prefix of every
    f-string ``f"oo-...-{"`` (``oo-dump-{entry.key}``: its suffix comes from a request, so only ``oo-dump-`` is the app's).
    These are kept wherever they stand; what :func:`build_started_names` adds (row 835) is kept in the holder slot only."""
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
    return frozenset(whole), tuple(sorted((p for p in prefixes if len(p) > 3), key=len, reverse=True))


def thread_names() -> tuple[frozenset[str], tuple[str, ...]]:
    global _THREADS
    with _LOCK:
        if _THREADS is None:
            _THREADS = build_thread_names()
        return _THREADS


def _thread_name(
    tok: str, threads: tuple[frozenset[str], tuple[str, ...]], deny: frozenset[str] = frozenset()
) -> str | None:
    """``tok`` as it may leave when it is an app thread name: whole when it is a fixed name, its fixed prefix and ``<x>`` when
    it was built from one; ``None`` when it is not a thread name, or (row 835) when every word of its fixed part is a deny
    word."""
    whole, prefixes = threads
    if tok in whole:
        return None if _all_words_denied(tok, deny) else tok
    for p in prefixes:
        if tok.startswith(p) and len(tok) > len(p):
            return None if _all_words_denied(p, deny) else p + MASK
    return None


def _number_kept(tok: str) -> bool:
    m = _NUMBER.match(tok)
    if not m:
        return False
    digits = sum(c.isdigit() for c in m.group(1))
    return digits <= _MAX_DIGITS and (not m.group(2) or m.group(2).lower() in UNITS)


def _token(
    tok: str,
    vocab: frozenset[str],
    threads: tuple[frozenset[str], tuple[str, ...]],
    deny: frozenset[str] = frozenset(),
) -> str:
    """One token as it may leave (the module docstring's WHAT SURVIVES), and never when it is, or holds, a word of ``deny``
    (an app thread name excepted: its fixed part is the app's, and a suffix built from a request is masked anyway; row 835:
    unless EVERY word of the ``oo-`` token is a deny word, which is a label that is the name)."""
    if _number_kept(tok):
        return tok
    low = tok.lower()
    if deny and low.startswith("oo-") and _all_words_denied(low, deny):
        return MASK
    if deny and not low.startswith("oo-") and (
        low.casefold() in deny or any(p in deny for p in re.split(r"[-._]", low.casefold()) if p)
    ):
        return MASK
    if low in vocab:
        return tok
    if low.startswith("oo-"):
        named = _thread_name(low, threads, deny)
        if named is not None:
            return named
    if "." in tok and "-" not in tok:
        parts = low.split(".")
        if all(p and not any(c.isdigit() for c in p) and _snake_kept(p, vocab) for p in parts):
            return tok
    elif "_" in tok and "-" not in tok and _snake_kept(low, vocab):
        return tok
    return MASK


def _snake_kept(word: str, vocab: frozenset[str]) -> bool:
    """A word of the vocabulary, or a snake_case name every part of which is one (``disk_free``: a field the app writes, built
    from its words)."""
    if word in vocab:
        return True
    parts = word.split("_")
    return len(parts) > 1 and all(p and not p.isdigit() and p in vocab for p in parts)


#: What a combining mark (Mn, Mc, Me) or a symbol (So, Sk: an emoji, a pictograph) becomes before the text is read: a word
#: character no vocabulary word holds, so the mark joins the word it sits on and the word is judged (and masked) with it, and a
#: run of symbols is one unknown token. It never leaves: a token that holds it is never kept.
_OPAQUE = "\ua7ff"
_OPAQUE_CATEGORIES = frozenset({"Mn", "Mc", "Me", "So", "Sk"})


def _clean(text: str, limit: int) -> str:
    """Cut to four times ``limit``, NUL and the invisible format characters out, NFKC-normalised, format characters out again
    (normalising can make one), and every combining mark and symbol made :data:`_OPAQUE`."""
    s = str(text)[: max(1, limit) * 4]
    s = "".join(c for c in s if c != "\x00" and unicodedata.category(c) != "Cf")
    s = unicodedata.normalize("NFKC", s)
    out = []
    for c in s:
        if c == "\x00" or c == _OPAQUE:
            continue
        cat = unicodedata.category(c)
        if cat == "Cf":
            continue
        out.append(_OPAQUE if cat in _OPAQUE_CATEGORIES else c)
    return "".join(out)


def _quote_spans(s: str) -> list[tuple[int, int]]:
    """The quoted spans of ``s``, by one left-to-right scan: ``"..."`` and backticks pair with the next same mark; ``'`` opens
    only where it does not follow a word character (``can't`` is not a quote) and closes at the next ``'`` that is not followed
    by one. An unclosed quote runs to the end of the text (what it opened is masked, never read as words)."""
    spans: list[tuple[int, int]] = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c in "\"`" or (c == "'" and (i == 0 or not s[i - 1].isalnum())):
            j = i + 1
            while j < n:
                if s[j] == c and (c != "'" or j + 1 == n or not s[j + 1].isalnum()):
                    break
                j += 1
            spans.append((i, min(j + 1, n)))
            i = j + 1
        else:
            i += 1
    return spans


def _lowered(s: str) -> str:
    """``s`` lower-cased with its LENGTH KEPT, so a position found in the result is the same position in ``s``. THE RULE (row
    835): a span is computed on the text it is applied to. ``str.lower()`` can lengthen a text (one capital of some scripts
    lowers to two characters), and a span found in the longer copy then sits further right in the original than the words it
    was meant for. A character whose lower case is not one character is left as it is: it then matches no phrase and no
    marker, and is judged (and masked) as part of its own token."""
    low = s.lower()
    if len(low) == len(s):  # no character lowers to fewer than one, so equal lengths mean one for one
        return low
    return "".join(c if len(c.lower()) != 1 else c.lower() for c in s)


def _phrase_spans(s: str, deny: frozenset[str] = frozenset()) -> list[tuple[int, int]]:
    """Where the fixed phrases are, at word boundaries, case-insensitive; the longest first wins an overlap. Row 835: a phrase
    one of whose words is a deny word is not looked for (its words are then judged one by one, the deny-list included).
    The positions are positions in ``s`` (:func:`_lowered`)."""
    low = _lowered(s)
    taken: list[tuple[int, int]] = []
    # Row 853: which positions a taken phrase covers. A phrase is never empty and the taken ones never overlap, so "overlaps a
    # taken one" is "one of its positions is covered": one look at its own length, where the scan of every taken span made a
    # field of one repeated phrase ("Errno " 1,300 times) cost the square of their number.
    covered = bytearray(len(low))
    for phrase in sorted(FIXED_PHRASES, key=len, reverse=True):
        p = phrase.lower()
        if deny and any(w in deny for w in re.findall(r"\w+", p.casefold())):
            continue
        start = low.find(p)
        while start != -1:
            end = start + len(p)
            before_ok = start == 0 or not low[start - 1].isalnum()
            after_ok = end == len(low) or not low[end].isalnum()
            if before_ok and after_ok and covered.find(1, start, end) == -1:
                taken.append((start, end))
                covered[start:end] = b"\x01" * (end - start)
            start = low.find(p, start + 1)
    return sorted(taken)


def _secret_start(s: str, sql: bool, deny: frozenset[str] = frozenset()) -> int | None:
    """Where a secret-ish word ENDS (everything after it is masked), or None. Off in SQL, in a dotted name, before ``?`` and
    inside a fixed phrase (``FOREIGN KEY constraint failed``)."""
    if sql:
        return None
    in_phrase = bytearray(len(s))  # row 853: one look per word, not a scan of every phrase span for every word
    for a, b in _phrase_spans(s, deny):
        in_phrase[a:b] = b"\x01" * (b - a)
    low_s = _lowered(s)  # the same length as ``s``: a position found in it is a position in ``s``
    for m in _WORD_CHARS.finditer(s):
        if in_phrase[m.start()]:
            continue
        tok = m.group(0)
        low = tok.lower()
        word_end = m.end()
        hit = False
        if low in _SECRET_WORDS:
            hit = True
        elif low == "pass" and low_s[word_end:word_end + 8].lstrip().startswith("phrase"):
            hit = True
            word_end = low_s.find("phrase", word_end) + len("phrase")
        elif low == "value" and s[word_end:].lstrip()[:1] in ("=", ":"):
            hit = True
        if not hit:
            continue
        if s[m.start() - 1:m.start()] == "." or s[word_end:word_end + 1] == ".":
            continue  # a dotted name (o.key), not a secret
        if s[word_end:].lstrip(" \t=:")[:1] == "?":
            continue  # a bound parameter (key = ?): no value is in the text
        return word_end
    return None


def masked(
    text: str,
    *,
    sql: bool = False,
    vocab: frozenset[str] | None = None,
    threads: tuple[frozenset[str], tuple[str, ...]] | None = None,
    deny: frozenset[str] = frozenset(),
    limit: int = 2000,
    started: StartedNames | None = None,
    values: object = (),
) -> str:
    """``text`` reduced to the app's own words (the module docstring's rules), the passphrases the process holds checked by the
    shared scrubber on top, cut to ``limit``. ``sql``: a statement the program wrote, where the secret rule is off and ``deny``
    is not applied. ``deny``: case-folded words of the user's own labels, folders and file names (:func:`private_words`),
    masked even when they are app words; never applied to SQL (a backup labelled "articles" must not mask the table).
    ``values`` (row 850): the ``(start, end)`` positions in ``text`` of the values its writer put there
    (``sentence.Sentence.values``); what stands there is ``<x>`` whatever it is. With none, the text is read as before."""
    if sql:
        deny = frozenset()
    from src.monitoring.secret_scrub import scrubbed_value
    from src.monitoring.sentence import checked_spans

    v = vocab if vocab is not None else vocabulary()
    th = threads if threads is not None else thread_names()
    st = started if started is not None else started_names()
    marks: bytearray | None = None
    spans = checked_spans(values, min(len(str(text)), max(1, limit) * 4)) if values else ()
    if spans:
        cleaned = clean_marked(str(text), limit, spans)
        if cleaned is None:  # the text and its values do not clean to the same characters apart and together: none is kept
            return MASK[:limit]
        s, marks = cleaned
    else:
        s = _clean(text, limit)

    cut = _secret_start(s, sql, deny)
    tail = ""
    if cut is not None:
        s, tail = s[:cut], (f" {MASK}" if s[cut:].strip() else "")

    # Mark each character: kept phrase, quoted span, or ordinary text. Spans are disjoint by construction (quotes first).
    # "h" (row 835): a quoted span right after ``holder=``, the one place the app writes a thread name in quotes.
    pieces: list[tuple[str, str, int]] = []  # (kind, text, where it starts): "q" quoted, "h" quoted in the holder slot, "t" text
    pos = 0
    n_slot = len(_HOLDER_SLOT)
    for a, b in _quote_spans(s):
        if a > pos:
            pieces.append(("t", s[pos:a], pos))
        before = s[max(0, a - n_slot - 1):a]
        in_slot = before.endswith(_HOLDER_SLOT) and not (len(before) > n_slot and (before[0].isalnum() or before[0] == "_"))
        pieces.append(("h" if in_slot else "q", s[a:b], a))
        pos = b
    if pos < len(s):
        pieces.append(("t", s[pos:], pos))

    # Row 850. ``marks`` says which characters of ``s`` are a value. Every unit below (a quoted span, a fixed phrase, a
    # chunk, a token) that holds one is ``<x>``; a unit that holds none is written exactly as it was before the row, so a
    # text with values never shows more than the same text without them.
    out: list[str] = []
    for kind, piece, start in pieces:
        mine = marks[start:start + len(piece)] if marks is not None else None
        if mine is not None and 1 not in mine:
            mine = None
        if kind in ("q", "h"):
            if mine is not None:
                out.append(MASK)
                continue
            closed = len(piece) >= 2 and piece[-1] == piece[0]
            inner = piece[1:-1] if closed else piece[1:]
            named = _thread_name(inner, th, deny) if inner.startswith("oo-") and _WORD_CHARS.fullmatch(inner) else None
            if named is None and kind == "h" and closed and not sql:
                named = _holder_name(inner, st, deny)
            out.append(f"{piece[0]}{named}{piece[0]}" if named is not None else MASK)
            continue
        at = 0
        for a, b in _phrase_spans(piece, deny):
            out.append(_masked_text(piece[at:a], v, th, deny, mine[at:a] if mine is not None else None))
            out.append(MASK if mine is not None and mine.find(1, a, b) != -1 else piece[a:b])
            at = b
        out.append(_masked_text(piece[at:], v, th, deny, mine[at:] if mine is not None else None))
    result = "".join(out) + tail
    result = re.sub(r"<x>(?:\s*<x>)+", MASK, result)
    checked = scrubbed_value(result)
    return (checked if isinstance(checked, str) else MASK)[:limit]


def _masked_text(
    text: str,
    vocab: frozenset[str],
    threads: tuple[frozenset[str], tuple[str, ...]],
    deny: frozenset[str] = frozenset(),
    marks: bytearray | None = None,
) -> str:
    """Unquoted text with no fixed phrase in it, chunk by chunk (whitespace kept as it was). ``marks`` (row 850): which of
    its characters are a value; with one marked, :func:`masked_text_marked` writes it."""
    if marks is not None and 1 in marks:
        return masked_text_marked(text, marks, vocab, threads, deny)
    out: list[str] = []
    text = _split_numbers_masked(text)
    for chunk in re.split(r"(\s+)", text):
        if not chunk or chunk.isspace():
            out.append(chunk)
            continue
        if "/" in chunk or "\\" in chunk or "@" in chunk:
            bare = chunk.strip(".,;:()[]{}")
            if bare.lower() in vocab or (bare and all(c.isdigit() or c in ",./:" for c in bare) and not _long_digits(bare)):
                out.append(chunk)
            else:
                out.append(MASK)
            continue
        # A "<x>" already in the chunk (a number run masked above, or the text's own) is kept as it is, never read as "x".
        out.append(MASK.join(
            _WORD_CHARS.sub(lambda m: _token(m.group(0), vocab, threads, deny), seg) for seg in chunk.split(MASK)
        ))
    return "".join(out)


def masked_text_marked(
    text: str,
    marks: bytearray,
    vocab: frozenset[str],
    threads: tuple[frozenset[str], tuple[str, ...]],
    deny: frozenset[str],
) -> str:
    """Row 850: :func:`_masked_text` for a text some of whose characters are a value (``marks``, one byte a character). The
    same steps in the same order, each on the same characters: the number runs, the chunks, a chunk with a path character,
    the tokens. A unit that holds a marked character is ``<x>``, a marked character outside every token too; a unit that
    holds none is what :func:`_masked_text` writes for it."""
    # The number runs first, as _split_numbers_masked does, with the marks moved along (a run masked for its digits is no
    # longer a value to mask: it is already "<x>").
    parts: list[str] = []
    moved = bytearray()
    pos = 0
    for m in _NUMBER_RUN.finditer(text):
        run = m.group(0)
        if sum(c.isdigit() for c in run) <= _MAX_DIGITS:
            continue
        trail = run[len(run.rstrip()):]
        parts += [text[pos:m.start()], MASK + trail]
        moved += marks[pos:m.start()] + bytes(len(MASK) + len(trail))
        pos = m.end()
    parts.append(text[pos:])
    moved += marks[pos:]
    text, marks = "".join(parts), moved

    out: list[str] = []
    pos = 0
    for found in _CHUNK.finditer(text):
        a, b = found.span()
        out.append(text[pos:a])  # the whitespace between two chunks, as it was
        pos = b
        chunk = found.group(0)
        if marks.find(1, a, b) == -1:
            out.append(_masked_text(chunk, vocab, threads, deny))
            continue
        if "/" in chunk or "\\" in chunk or "@" in chunk:
            out.append(MASK)
            continue
        at = a
        for n, seg in enumerate(chunk.split(MASK)):
            if n:
                out.append(MASK)
                at += len(MASK)
            inside = 0
            for tok in _WORD_CHARS.finditer(seg):
                out.append(marked_gap(seg[inside:tok.start()], marks, at + inside))
                marked = marks.find(1, at + tok.start(), at + tok.end()) != -1
                out.append(MASK if marked else _token(tok.group(0), vocab, threads, deny))
                inside = tok.end()
            out.append(marked_gap(seg[inside:], marks, at + inside))
            at += len(seg)
    out.append(text[pos:])
    return "".join(out)


_CHUNK = re.compile(r"\S+")


def marked_gap(gap: str, marks: bytearray, at: int) -> str:
    """Row 850: the characters between two tokens (punctuation): each run of marked ones is ``<x>``, the others stay."""
    if marks.find(1, at, at + len(gap)) == -1:
        return gap
    out: list[str] = []
    for i, c in enumerate(gap):
        if not marks[at + i]:
            out.append(c)
        elif not out or out[-1] != MASK:
            out.append(MASK)
    return "".join(out)


def clean_marked(text: str, limit: int, spans: tuple[tuple[int, int], ...]) -> tuple[str, bytearray] | None:
    """Row 850: :func:`_clean` of ``text`` and, beside it, which of the cleaned characters come from a value (``spans``:
    positions in ``text``). Each stretch (a value, the words between two values) is cleaned on its own, so the marks follow
    the characters through the cut, the dropped characters and the normalisation; ``None`` when the stretches cleaned apart
    are not the text cleaned whole (a combining mark at the head of a value joins the letter before it), because the marks
    would then sit on other characters than the ones they were given for."""
    raw = text[: max(1, limit) * 4]
    whole = _clean(raw, limit)
    parts: list[str] = []
    marks = bytearray()
    pos = 0
    for a, b in (*spans, (len(raw), len(raw))):
        for stretch, mark in ((raw[pos:a], 0), (raw[a:b], 1)):
            if stretch:
                cleaned = _clean(stretch, len(stretch))
                parts.append(cleaned)
                marks += bytes([mark]) * len(cleaned)
        pos = b
    return (whole, marks) if "".join(parts) == whole else None


#: A run of numbers joined by spaces, ``+``, ``,``, ``-`` or ``.``: a phone (``+33 6 12 34 56 78``), a card (``4111 1111 1111
#: 1111``), an identity number (``123 45 6789``), a long figure (``1,234,567,890``). The separators and the digits are disjoint
#: classes, so the match is linear.
_NUMBER_RUN = re.compile(r"\+?[0-9]+(?:[ \t+,.\-]+[0-9]+)*")


def _split_numbers_masked(text: str) -> str:
    """Every number run (:data:`_NUMBER_RUN`) whose digits total more than :data:`_MAX_DIGITS` is ``<x>``, before the tokens are
    judged one by one (each part alone would pass)."""

    def run(m: re.Match[str]) -> str:
        digits = sum(c.isdigit() for c in m.group(0))
        if digits <= _MAX_DIGITS:
            return m.group(0)
        trail = m.group(0)[len(m.group(0).rstrip()):]
        return MASK + trail

    return _NUMBER_RUN.sub(run, text)


def _long_digits(text: str) -> bool:
    """Whether a run of digits in ``text`` is longer than :data:`_MAX_DIGITS` (a phone or a card number between slashes)."""
    return any(len(run) > _MAX_DIGITS for run in re.findall(r"[0-9]+", text))


def private_words(*texts: object) -> frozenset[str]:
    """Row 831: the case-folded words of the user's own texts (a backup's label, its folder, a file's name), for ``deny``. Every
    string inside ``texts`` (dicts and lists walked) is split into its word runs, NFKC-normalised like the text it is checked
    against; a number is not a word here (numbers have their own rule)."""
    found: set[str] = set()

    def walk(v: object, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(v, str):
            for w in re.findall(r"\w+", unicodedata.normalize("NFKC", v[:4000])):
                w = w.casefold()
                if not w.isdigit():
                    found.add(w)
                    found.update(p for p in w.split("_") if p and not p.isdigit())
        elif isinstance(v, dict):
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, list | tuple | set | frozenset):
            for x in v:
                walk(x, depth + 1)

    for t in texts:
        walk(t, 0)
    return frozenset(found)
