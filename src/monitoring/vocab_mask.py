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
  (``oo-dump-{key}``, see ``secret_scrub.scrubbed_name``) keeps only its fixed prefix: ``oo-dump-<x>``.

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
hold are ``<x>`` even when they are app words ("family" in a message, when a backup is labelled "articles family"); never in SQL,
a merge step's label or a thread name, which are the app's own texts.

STATED LIMIT. A private word that is also an app word, and that no label, folder or file name holds, survives as that word.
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


def build_thread_names(root: Path | None = None) -> tuple[frozenset[str], tuple[str, ...]]:
    """The app's thread names, from the WHOLE source tree: every fixed ``"oo-..."`` literal, and the fixed prefix of every
    f-string ``f"oo-...-{"`` (``oo-dump-{entry.key}``: its suffix comes from a request, so only ``oo-dump-`` is the app's)."""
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


def _thread_name(tok: str, threads: tuple[frozenset[str], tuple[str, ...]]) -> str | None:
    """``tok`` as it may leave when it is an app thread name: whole when it is a fixed name, its fixed prefix and ``<x>`` when
    it was built from one; ``None`` when it is not a thread name."""
    whole, prefixes = threads
    if tok in whole:
        return tok
    for p in prefixes:
        if tok.startswith(p) and len(tok) > len(p):
            return p + MASK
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
    (an app thread name excepted: its fixed part is the app's, and a suffix built from a request is masked anyway)."""
    if _number_kept(tok):
        return tok
    low = tok.lower()
    if deny and not low.startswith("oo-") and (
        low.casefold() in deny or any(p in deny for p in re.split(r"[-._]", low.casefold()) if p)
    ):
        return MASK
    if low in vocab:
        return tok
    if low.startswith("oo-"):
        named = _thread_name(low, threads)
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


def _phrase_spans(s: str) -> list[tuple[int, int]]:
    """Where the fixed phrases are, at word boundaries, case-insensitive; the longest first wins an overlap."""
    low = s.lower()
    taken: list[tuple[int, int]] = []
    for phrase in sorted(FIXED_PHRASES, key=len, reverse=True):
        p = phrase.lower()
        start = low.find(p)
        while start != -1:
            end = start + len(p)
            before_ok = start == 0 or not low[start - 1].isalnum()
            after_ok = end == len(low) or not low[end].isalnum()
            if before_ok and after_ok and all(end <= a or start >= b for a, b in taken):
                taken.append((start, end))
            start = low.find(p, start + 1)
    return sorted(taken)


def _secret_start(s: str, sql: bool) -> int | None:
    """Where a secret-ish word ENDS (everything after it is masked), or None. Off in SQL, in a dotted name, before ``?`` and
    inside a fixed phrase (``FOREIGN KEY constraint failed``)."""
    if sql:
        return None
    phrases = _phrase_spans(s)
    for m in _WORD_CHARS.finditer(s):
        if any(a <= m.start() < b for a, b in phrases):
            continue
        tok = m.group(0)
        low = tok.lower()
        word_end = m.end()
        hit = False
        if low in _SECRET_WORDS:
            hit = True
        elif low == "pass" and s[word_end:word_end + 8].lower().lstrip().startswith("phrase"):
            hit = True
            word_end = s.lower().find("phrase", word_end) + len("phrase")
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
) -> str:
    """``text`` reduced to the app's own words (the module docstring's rules), the passphrases the process holds checked by the
    shared scrubber on top, cut to ``limit``. ``sql``: a statement the program wrote, where the secret rule is off and ``deny``
    is not applied. ``deny``: case-folded words of the user's own labels, folders and file names (:func:`private_words`),
    masked even when they are app words; never applied to SQL (a backup labelled "articles" must not mask the table)."""
    if sql:
        deny = frozenset()
    from src.monitoring.secret_scrub import scrubbed_value

    v = vocab if vocab is not None else vocabulary()
    th = threads if threads is not None else thread_names()
    s = _clean(text, limit)

    cut = _secret_start(s, sql)
    tail = ""
    if cut is not None:
        s, tail = s[:cut], (f" {MASK}" if s[cut:].strip() else "")

    # Mark each character: kept phrase, quoted span, or ordinary text. Spans are disjoint by construction (quotes first).
    pieces: list[tuple[str, str]] = []  # (kind, text): "q" quoted, "p" phrase, "t" text
    pos = 0
    for a, b in _quote_spans(s):
        if a > pos:
            pieces.append(("t", s[pos:a]))
        pieces.append(("q", s[a:b]))
        pos = b
    if pos < len(s):
        pieces.append(("t", s[pos:]))

    out: list[str] = []
    for kind, piece in pieces:
        if kind == "q":
            inner = piece[1:-1] if len(piece) >= 2 and piece[-1] == piece[0] else piece[1:]
            named = _thread_name(inner, th) if inner.startswith("oo-") and _WORD_CHARS.fullmatch(inner) else None
            out.append(f"{piece[0]}{named}{piece[0]}" if named is not None else MASK)
            continue
        at = 0
        for a, b in _phrase_spans(piece):
            out.append(_masked_text(piece[at:a], v, th, deny))
            out.append(piece[a:b])
            at = b
        out.append(_masked_text(piece[at:], v, th, deny))
    result = "".join(out) + tail
    result = re.sub(r"<x>(?:\s*<x>)+", MASK, result)
    checked = scrubbed_value(result)
    return (checked if isinstance(checked, str) else MASK)[:limit]


def _masked_text(
    text: str,
    vocab: frozenset[str],
    threads: tuple[frozenset[str], tuple[str, ...]],
    deny: frozenset[str] = frozenset(),
) -> str:
    """Unquoted text with no fixed phrase in it, chunk by chunk (whitespace kept as it was)."""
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
