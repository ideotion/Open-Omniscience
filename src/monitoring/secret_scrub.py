"""
Take a KNOWN secret out of text a child process said -- one helper for the parent that records
it, for the child that writes it, and for the files the child leaves behind.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY IT EXISTS (release run, 2026-10-01). The 0.4 release run hands its backup passphrase to the
restore child, and what the child SAYS (its result file and its stderr) then enters the state
file, the report, a phase's detail and the log beside it, while what it WRITES (its run journal,
its import reports) stays on the drive in an install the run keeps. The two scrubbers the run
already had redact by KEY name -- ``_p0_scrub`` in ``src/api/diagnostics/p0.py`` on the way out of
an endpoint, ``src/safety/scrub.py`` for the run journal's own notes -- so a passphrase sitting
inside a VALUE rides straight through both; this helper is told the passphrase and takes it out
of every value. It is DEFENCE IN DEPTH, never the primary guarantee: no path on the child's side
is known to print the passphrase, and this is the net beneath that. Exact match, in the shapes the code
writes a secret in (:func:`_forms`: as typed and as an SQL literal holds it, each as ``repr`` writes it, as JSON
writes it and as the ``repr`` of its UTF-8 bytes writes it, and every one of those written again by the same writers, up to three deep); a copy made any other way (a
re-encoding, a hash, a piece of it, a text cut through it) is not recognised in free text. The JSON files :func:`scrub_file`
reads are parsed first, so the secret is found in the form their READER sees, and text it cannot parse is scrubbed in every
one of those shapes. The P0 check, which is handed the same passphrase, writes the exception texts of its report
(``p0_validation._exception_text``), where each is made, and the failure lines the engine hands back as data (``problems``),
where it copies them, through :func:`scrubbed` and :func:`scrubbed_value`, which also take out what the process holds.

WHAT IT GUARANTEES, and the three things a naive ``str.replace`` does not:

  * No VALUE of the output contains the secret, in any of its shapes (a KEY can: the second point). A
    replacement can itself recreate the secret, either from the text beside it (a passphrase ending in
    ``*`` and the marker's own asterisks) or because the secret is a piece of the marker (a passphrase
    ``red`` and ``***redacted***``), so the result is CHECKED, and a marker that would leave the secret in
    is replaced by one that does not. The ordinary case keeps the readable ``***redacted***`` word.
  * KEYS are never touched. A key is a field name the code defines and its readers look up
    (``ok``, ``restore``, ``committed``), and the child builds none from what it is handed; a
    passphrase that is a piece of one (``ok``, ``store``, ``e``) used to rename it, which turned a
    good restore into an error. A passphrase carries nothing a record needs under its keys.
    :func:`scrub_value` walks what JSON produces (dicts, lists, tuples, strings); bytes, sets
    and other objects pass through as they are, so a caller round-trips through JSON first when
    it holds anything else (the child's ``_result_text`` does).
  * EVERY shape of EVERY secret goes in ONE read of the text: each stretch that is part of an occurrence of any of
    them is replaced, so a held ``pass`` inside an environment's ``pass2`` leaves no ``2`` behind and two secrets that
    overlap in the text leave no tail; and what is put in is never searched again, so one replacement is not taken
    for another's occurrence and a secret is not taken out in pieces.

WHAT A HANDLER THAT HOLDS A PASSPHRASE CALLS (2026-10-06). The volume job's runners, the single-file restore's route
and the import queue catch ``Exception`` with the passphrase in scope and write what they caught as a status, a log
record or a journal line. They do it through :func:`scrubbed` (a text), :func:`traceback_text` (a traceback) and
:func:`log_failure` (a log record), each handed EVERY secret the function holds; ``tests/test_p0_validation.py``
reads the modules that hold one and fails on any other way a caught exception reaches a text.

EVERY ONE OF THOSE ALSO TAKES OUT WHAT THE PROCESS HOLDS (:func:`held_passphrases`: the unlocked session's passphrase,
``OO_DB_PASSPHRASE`` and the signing keys' ``OO_KEY_PASSPHRASE``), read when the text is written and never handed in. A handler cannot know which key a callee used: the
volume restore's handler holds the backup's passphrase and the corpus's, and the engine under it opened the store with the
session's. When what the process holds cannot be read the text is WITHHELD, never kept on the chance that it holds none.

THE PLACES EVERY MODULE'S EXCEPTION PASSES THROUGH (2026-10-06) are handed no secret at all: the global exception handler
(``src/api/main.py``), the error journal (``src/monitoring/errorlog.py``, every record that is logged and the browser's and the
responses' texts it keeps) and a failed background job's error line (``src/jobs/background.py``, which also takes out the
passphrase and password its own arguments carry). Each cuts AFTER the scrub, and when the scrub cannot run writes the
exception's class and none of its words where it knows one (a log record, ``traceback_text``, a background job's error line, the
global handler's log line) and the fixed words of :data:`UNREADABLE_TEXT` where it does not (the error journal's entries, a
route's ``detail``); the global handler's response says only that the error is internal and its text is withheld.

A SECRET UNDER THE FLOOR (2026-10-06, :data:`MIN_SECRET_CHARS`) is not taken out of a text, because taking one to three
characters out of every text would leave no record that says anything, and it is not passed through either: a text that holds
one of ITS shapes is WITHHELD whole (the helpers above write ``withheld`` where the text was: the exception's class where the
caller knows it), and a text that holds none is kept as it was. :func:`scrub_text` and :func:`scrub_value` take ONE
needle the caller hands in (the release run's passphrase, which the operator typed) and leave a needle under the floor in the text;
:func:`scrub_file` REFUSES a file that holds one (it raises, and the caller removes the file).

A KEY THE PROCESS DOES NOT HOLD (2026-10-06): the one typed into a request being served (the lock screen's, a backup's, a
mailbox's) is in no place the nets above can read until it is accepted. A route that takes one wraps its work in
:func:`scrub_and_reraise`: whatever comes out of the block is a ``RuntimeError`` carrying the scrubbed text, raised
``from None``, and the record of the failure is written with the key out of it.

THE OTHER WAY A SECRET REACHES A RECORD (2026-10-06): an exception that carries it as DATA. A passphrase with a lone
surrogate in it (a JSON body's ``"\\ud800"``, an environment variable of bytes that are not UTF-8) cannot be encoded, and
the ``UnicodeEncodeError`` Python raises for it names the character and its place in the passphrase and holds the whole text
as its ``object``: not a form of the secret any scrub above can recognise, because it is a PIECE of it. So the places that
turn a passphrase into bytes, or hand it to something that does, go through :func:`passphrase_bytes` (the key derivations, the
store's key, the ``ATTACH ... KEY`` of the encrypt tool and the release run's hand-over of its passphrase to a child in the
environment), which raises a fixed message from outside the handler, and the one that only compares two passphrases through
:func:`same_passphrase`, which cannot raise.

THE LAST CHECK BEFORE A HANDLER WRITES (2026-10-06). Every place above takes a passphrase out of a text where the text is made;
none of them covers a record written some other way. :class:`SecretFilter` is the net under them: a filter of every handler the app
builds (the audit files and the console of ``src/utils/logging_config.py``, the server's own handlers through its log
configuration, the migration environment's console), which takes the passphrases the process holds out of the message, the
exception and the stack of each record and writes a fixed line when it cannot check one. It knows only the passphrases the process
holds, and only the handlers it was attached to: the app's, the server's, every one that exists when the error journal is installed
and every one built after that, whoever builds it (:func:`protect_new_handlers`); ``tests/test_secret_filter.py`` pins that no
module builds a handler without it and writes an exception through the handlers boot builds in the order the app starts them.
The handlers that exist BEFORE the error journal is installed (the last-resort one, which writes to ``stderr`` while no other
exists, is the one a module logger's warning reaches then) are put behind it by :func:`guard_process`, which the entry points, the
application's lifespan and the store's own key-handing functions call first: from the moment a process holds a passphrase or hands
one to an engine, not from the moment the journal is installed.

Stdlib only, so the restore child can import it wherever it is -- after a failed boot included.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import hmac
import json
import logging
import os
import re
import shutil
import sys
import threading
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, Literal, TypeGuard

#: What stands in for the secret -- the word ``src/safety/scrub.py`` uses for a secret-named key.
REDACTED = "***redacted***"
#: Tried in turn when ``REDACTED`` would leave the secret in the output (see the module docstring).
_FALLBACK_MARKERS: tuple[str, ...] = ("###", "~~~", "???", "@@@")
#: The attribute of a record :func:`log_failure` writes that holds the traceback with the secrets out of it, for the error
#: journal of the debug bundle, which keeps the tail of a traceback and cannot read one from a record with no ``exc_info``.
TRACEBACK_ATTRIBUTE = "scrubbed_traceback"
#: What a text becomes when the passphrases the process holds could not be read (:func:`held_passphrases`), or when it holds a
#: secret that is under the floor (:data:`MIN_SECRET_CHARS`): with the secrets unknown, no part of it can be ruled out as one, and
#: one that cannot be taken out of the text takes the text with it. A caller that knows the exception's class writes it beside
#: "its text is withheld" instead (``withheld=``).
UNREADABLE_TEXT = "(text withheld: the passphrases this process holds could not be read, or one of them is too short to take out of a text)"

#: The fewest characters, not counting whitespace, a secret has to have to be taken out of free text. WHAT IT PROTECTS is the
#: readability of every record the nets write: a secret of one to three characters is a piece of nearly every text (one letter
#: is in every word) and a whitespace secret is the indentation of every traceback, so taking it out would leave no record that
#: says anything, which costs as much as the leak it prevents. A secret under it is therefore WITHHELD instead of taken out: a
#: text that holds one of its shapes (:func:`_short_shapes`) is not kept, in any of the helpers that hold the passphrase
#: (:func:`scrubbed` and what is built on it: the nets, the log filter, the journal), and a text that holds none is kept as it
#: was. WHAT IT COSTS: such a secret turns the records that hold it into the exception's class (or the fixed words of
#: :data:`UNREADABLE_TEXT`), and the shorter it is the more records that is (a one-letter passphrase leaves almost no word of
#: any error record), which is what the passphrase rule asks for over a record that says something. WHO HAS ONE: the app refuses
#: a passphrase under eight characters when it creates or encrypts a store (``src/api/unlock.py``) and COUNTS WHITESPACE, so a
#: short secret is an older store's passphrase (the unlock accepts any that opens the file, and holds it), eight spaces, a wrong
#: attempt typed at the lock screen, a backup's (which has no minimum of its own) or a variable set by hand. The per-needle
#: helpers :func:`scrub_text` and :func:`scrub_value` know one needle the caller hands in and leave a needle under the floor in
#: the text; :func:`scrub_file` raises for a file that holds one, so that a kept install does not keep it.
MIN_SECRET_CHARS = 4

#: How many times the carriers (:func:`_carried`) are applied to a secret's two bases. WHAT IT PROTECTS: the text this code
#: makes passes through at most two carriers (an engine's words held in an exception's arguments, which the exception's ``repr``,
#: a dict or a JSON body then carries again), and a third is the margin; the cost of the margin is at most 518 forms for one
#: secret, each a substring scan of a text of a few hundred characters to a few kilobytes. A fourth level is not covered.
CARRIER_DEPTH = 3

#: The environment variables that hand this process a passphrase it then holds: the store's (``src/database/connect.py`` reads it
#: at import, and a scripted or headless start sets it) and the one that wraps the signing keys (``src/custody/signing.py``).
#: ONE list for the two things that must agree on it: :func:`held_passphrases` takes what they hold out of every text, and
#: ``model_store.child_env`` leaves them out of the environment of a child that has no use for a passphrase.
HELD_ENV_VARS: tuple[str, ...] = ("OO_DB_PASSPHRASE", "OO_KEY_PASSPHRASE")


#: What :func:`take_from_environment` took out of ``os.environ``: name -> value. The process keeps the passphrases it was started
#: with in ONE place that is not its environment, because the environment is what every process it starts is given (the standard
#: library's resource tracker and its forkserver are started by ``exec`` with the parent's environment, and no code of ours runs
#: in them before they hold it).
_TAKEN: dict[str, str] = {}
#: The class of each failure of :func:`take_from_environment` (never its text, which could hold the value): a passphrase that was
#: not taken is still in the environment every child inherits, and the boot record says so (``env_take``).
_TAKE_FAILED: list[str] = []


def take_from_environment(names: tuple[str, ...] = HELD_ENV_VARS) -> None:
    """Move the passphrases the process was started with out of ``os.environ`` into this module (called by
    ``src/database/connect.py`` once it has read ``OO_DB_PASSPHRASE``, so every child started afterwards, however it is started,
    begins without one). :func:`env_secret` is how the app reads them from then on; :func:`taken_environment` is what a child
    that must have them is handed by name. Never raises."""
    for name in names:
        try:
            value = os.environ.pop(name, None)
            if value:
                _TAKEN[name] = value
        except Exception as exc:  # noqa: BLE001 - never raises; the class is recorded
            _TAKE_FAILED.append(type(exc).__name__)


def take_failed() -> list[str]:
    """The class of every failure of :func:`take_from_environment` so far (empty when none): the passphrase of a failed take stays in
    the process's environment, and a record that says nothing would read as a take that worked."""
    return list(_TAKE_FAILED)


def env_secret(name: str) -> str | None:
    """The value of the passphrase variable ``name``: the environment's when it holds one now (a test, or an operator's code that
    set it after start), else the one :func:`take_from_environment` took. ``None`` when neither holds one."""
    return os.environ.get(name) or _TAKEN.get(name) or None


def taken_environment() -> dict[str, str]:
    """The passphrases :func:`take_from_environment` took, as the variables to hand a process that is this program again
    (``os.execve`` of the app itself on a data-drive restart); a process that is not must not be handed them."""
    return dict(_TAKEN)


def held_passphrases() -> tuple[str, ...] | None:
    """Every passphrase this process holds right now, for a scrub made where a text is written (a log record, the error
    journal, a job's error line, a response): the one the unlocked session keeps (``src.database.connect._passphrase``), the
    one the environment handed the app (``OO_DB_PASSPHRASE``: taken out of the environment at start, :func:`take_from_environment`, and kept after a lock) and the one that wraps
    the signing keys (``OO_KEY_PASSPHRASE``, ``src/custody/signing.py``: a passphrase the process holds like the others). Read
    when asked and never kept: the shapes the scrub made of them (:func:`_held_forms`) stay in ONE cache entry, which clearing the
    session's passphrase empties (a failed unlock or create, the crypto-erase: :func:`forget_held`, called by
    ``connect.set_passphrase``), and a scrub that was in flight at that moment can put its entry back until the next scrub
    replaces it; an empty one is not one. ``None`` when what the process
    holds could not be read: a caller treats that as "withhold the text", never as "holds nothing" (every helper of this module
    does).

    The session's is read off the store module's own global WITHOUT its lock (``connect.get_passphrase`` takes it, and a log
    record written by a thread that holds it would wait on itself), and the store module is looked up among the modules already
    imported and never imported from here: a handler runs inside whatever failed (an import in progress among it), and a store
    that was never imported holds no session passphrase. So this module stays importable on its own (the restore child imports
    it after a failed boot), and a scrub cannot wait on an import lock or fail on one."""
    try:
        store = sys.modules.get("src.database.connect")
        session = None if store is None else vars(store).get("_passphrase")
        # BOTH values of a name: one set in the environment after the take (a test, an operator's code) must not hide the one taken
        values = (
            session,
            *(v for name in HELD_ENV_VARS for v in (os.environ.get(name), _TAKEN.get(name))),
            *(secret for _token, secret in _JOB_HELD),
            *_PROXY_HELD,
        )
        found = tuple(dict.fromkeys(p for p in values if p))
        return found if all(isinstance(p, str) for p in found) else None
    except Exception:  # noqa: BLE001 - what is held could not be read: the callers withhold
        return None


#: The passphrases a running job holds that are not the session's (row 111, 2026-11-17): a backup's, an export's, an import's or a
#: verification's, each as ``(token, passphrase)`` for as long as the job that took it runs (:func:`holding`). ONE tuple, replaced
#: whole under :data:`_JOB_LOCK` and read without it, so :func:`held_passphrases` (which a handler calls from inside whatever
#: failed) never waits on a lock and never sees one half-changed.
_JOB_HELD: tuple[tuple[int, str], ...] = ()
#: The passwords of the proxy addresses the safety settings hold or held since the app started (:func:`hold_proxy_secrets`), newest
#: last. Read without a lock, as :data:`_JOB_HELD` is.
_PROXY_HELD: tuple[str, ...] = ()
_PROXY_HELD_MAX = 1024
_JOB_LOCK = threading.Lock()
_JOB_TOKENS = iter(range(1, 1 << 62))


def hold_proxy_secrets(*secrets: str) -> None:
    """From now until the app ends, every net that reads what the process holds (:func:`held_passphrases`) also takes these out: the
    password of a proxy address. Called with everything in use by every read of the safety settings, so it costs nothing when nothing
    is new. Every one of a call is kept, and up to :data:`_PROXY_HELD_MAX` of the ones before it. One under :data:`MIN_SECRET_CHARS`
    is not held, for the reason :func:`holding` gives. Never raises."""
    global _PROXY_HELD
    try:
        now = tuple(s for s in dict.fromkeys(secrets) if _scrubbable(s))
        if not set(now).issubset(_PROXY_HELD):
            with _JOB_LOCK:
                before = tuple(s for s in _PROXY_HELD if s not in now)
                _PROXY_HELD = (*before[-_PROXY_HELD_MAX:], *now)
    except Exception:  # noqa: BLE001 - reading the settings must not depend on this
        return


@contextlib.contextmanager
def holding(*secrets: str | None) -> Iterator[None]:
    """For the length of the block, ``secrets`` are passphrases the process holds (:func:`held_passphrases`), so every net that reads
    what it holds takes them out: above all :class:`SecretFilter`, on every handler, whoever logs the record.

    WHY (row 111): a job that takes a passphrase the session does not hold (a backup's, an import's) scrubs what IT writes, through
    :func:`log_failure` and the record helpers it hands the passphrase to, but a THIRD-PARTY logger writes its own record: SQLAlchemy's
    pool logged "Exception during reset" with ``exc_info``, and that exception's ``__context__`` was the job's failure, whose text
    quoted the backup passphrase. No handler filter could take it out, because the process did not "hold" it. Entered by each job
    thread that takes one, around the whole run; on leaving, the passphrases go and the one cache of their shapes is emptied
    (:func:`forget_held`). A secret under :data:`MIN_SECRET_CHARS` is NOT held (the second security read on row 111): every text
    holding one of its shapes would be withheld whole, in every thread, for the hours a backup runs; the job's own records still
    withhold it, through the scrubs it is handed to. Never raises on entry or exit."""
    tokens: list[int] = []
    global _JOB_HELD
    try:
        # Taken inside the try (R161's shape): an interrupt between a take and the yield still meets the give-back below, which
        # removes only the tokens this block took and is a no-op for none.
        with _JOB_LOCK:
            for secret in secrets:
                if _scrubbable(secret):
                    token = next(_JOB_TOKENS)
                    tokens.append(token)
                    _JOB_HELD = (*_JOB_HELD, (token, secret))
        yield
    finally:
        with _JOB_LOCK:
            _JOB_HELD = tuple(entry for entry in _JOB_HELD if entry[0] not in tokens)
        forget_held()


def held_during(*names: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """A decorator for a job's run function: the arguments named ``names`` (passphrases the function is handed) are held
    (:func:`holding`) for as long as the call runs. Read from the call's own arguments, by name or by place, so a caller cannot
    hand one past it. For the thread targets that take a backup's, an export's, an import's or a verification's passphrase."""

    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        import inspect

        signature = inspect.signature(fn)
        missing = [n for n in names if n not in signature.parameters]
        if missing:
            raise TypeError(f"{fn.__qualname__} takes no argument named {', '.join(missing)}")

        @functools.wraps(fn)
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                bound = signature.bind_partial(*args, **kwargs).arguments
            except TypeError:  # the call itself is wrong: it raises as it would have
                return fn(*args, **kwargs)
            with holding(*(bound.get(n) for n in names)):
                return fn(*args, **kwargs)

        return run

    return wrap


def _scrubbable(secret: object) -> TypeGuard[str]:
    """Whether ``secret`` is long enough to take out of free text (:data:`MIN_SECRET_CHARS`)."""
    return isinstance(secret, str) and sum(1 for ch in secret if not ch.isspace()) >= MIN_SECRET_CHARS


def _python_inner(text: str) -> str:
    """``text`` as ``repr`` writes it between single quotes: the backslash doubled, the controls escaped and each apostrophe as
    a backslash and an apostrophe. ``repr`` picks its quote by what the text holds (double quotes when there is an apostrophe and
    no double quote, and then the apostrophes are plain), so the same key reads two ways depending on the text around it: a
    carrier that is itself repr'd (an exception's ``repr``, the ``str`` of a multi-argument exception, a dict or a list holding
    the message) writes a text that holds BOTH kinds of quote single-quoted, with every apostrophe escaped. ``repr`` of the key
    alone shows the plain form; this is the other."""
    return repr(text + "'\"")[1:-4]  # both kinds present: single-quoted, the apostrophes escaped


def _bytes_inner(text: str) -> tuple[str, str]:
    """``text`` as the ``repr`` of its UTF-8 bytes writes it between single quotes (a letter outside ASCII is its ``\\xNN`` bytes), in
    the two readings :func:`_python_inner` explains. A library hands a message over as ``bytes`` (``imaplib`` and ``poplib`` keep
    the server's words and the command's as bytes), and an exception that holds one prints its ``repr``. A lone surrogate is
    written as the escape ``backslashreplace`` makes of it, never an error."""
    raw = text.encode("utf-8", "backslashreplace")
    return repr(raw)[2:-1], repr(raw + b"'\"")[2:-4]


def _carried(text: str) -> tuple[str, ...]:
    """The six ways a writer puts ``text`` inside another text: ``repr`` as it writes it alone, ``repr`` with the apostrophes
    escaped (:func:`_python_inner`), the two inner forms JSON writes it in (escaped ASCII or not) and the two the ``repr`` of its
    UTF-8 bytes writes (:func:`_bytes_inner`)."""
    return (
        repr(text)[1:-1],
        _python_inner(text),
        json.dumps(text)[1:-1],
        json.dumps(text, ensure_ascii=False)[1:-1],
        *_bytes_inner(text),
    )


_LOWER_HEX = frozenset("0123456789abcdef")


#: What a passphrase that cannot be written as UTF-8 is refused with: fixed words that name neither the passphrase nor the
#: character at fault.
UNENCODABLE_PASSPHRASE = "the passphrase holds a character that cannot be saved as text (an unpaired surrogate)"


def passphrase_bytes(passphrase: str, *, error: type[Exception] = ValueError) -> bytes:
    """``passphrase`` as UTF-8 bytes: the one way the app turns one into the bytes a key is derived from. A text that cannot
    be encoded (a lone surrogate) is refused with ``error(UNENCODABLE_PASSPHRASE)``, raised HERE and not from inside the
    ``except``: an exception raised in a handler keeps the one being handled as its ``__context__``, and that one carries
    the whole passphrase as its ``object`` and names the character at fault and its place in the text. ``from None`` would
    only hide the chain from a traceback that honours it; a raise after the handler has no chain at all."""
    try:
        return passphrase.encode("utf-8")
    except UnicodeEncodeError:
        pass
    raise error(UNENCODABLE_PASSPHRASE)


def same_passphrase(a: str, b: str) -> bool:
    """Whether two passphrases are the same text, compared in constant time, with an answer for every text there is: a lone
    surrogate is encoded as itself (``surrogatepass``) and not refused, so the comparison cannot raise, and two different
    texts are never one. For comparing only: nothing is derived from these bytes (:func:`passphrase_bytes` is the one
    that encodes a key)."""
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


def _shapes(secret: object) -> tuple[str, ...]:
    """The shapes ``secret`` takes in text the code writes, each once and none empty, WHATEVER ITS LENGTH. TWO BASES: as typed, and as an SQL string
    literal holds it (every ``'`` doubled, which is how ``PRAGMA key = '...'`` and ``ATTACH '...'`` carry it, and an engine's
    error can quote the statement). SIX CARRIERS of a base (:func:`_carried`), applied up to :data:`CARRIER_DEPTH` times: a
    statement an engine quotes into an error is written again by ``str()`` of an exception that holds it, by the ``repr`` of that
    exception, by a dict or a list that holds the message, by the JSON body that carries the dict and by the ``repr`` of the bytes
    a library keeps the message as. A secret with no quote, no backslash, no control and no letter outside ASCII has one shape;
    the most one has is 518 (2 + 12 + 72 + 432). A secret that is all lowercase hex (a key derived from the passphrase, as
    ``columnar._derive_key`` writes it) has its capitals as a third base, because an engine may quote hex in either case.
    A missing or empty one has none."""
    if not isinstance(secret, str) or not secret:
        return ()
    bases = [secret, secret.replace("'", "''")]
    if set(secret) <= _LOWER_HEX:
        bases.append(secret.upper())
    layer = list(dict.fromkeys(bases))
    forms = list(layer)
    for _ in range(CARRIER_DEPTH):
        layer = list(dict.fromkeys(form for text in layer for form in _carried(text)))
        forms += layer
    return tuple(dict.fromkeys(form for form in forms if form))


def _forms(secret: str | None) -> tuple[str, ...]:
    """The shapes of ``secret`` (:func:`_shapes`) when it is long enough to be taken out of free text, else none: a secret under
    :data:`MIN_SECRET_CHARS` matches nothing here (replacing it would put the marker between every character), and
    :func:`_short_shapes` names what holds it instead."""
    return _shapes(secret) if _scrubbable(secret) else ()


def _short_shapes(secret: str | None) -> tuple[str, ...]:
    """The shapes of ``secret`` when it is UNDER the floor (:data:`MIN_SECRET_CHARS`), else none: a text that holds one of them
    cannot have the secret taken out and is withheld whole (:func:`_clean`)."""
    return () if _scrubbable(secret) else _shapes(secret)


#: The shapes of the passphrases the process held at the last read, as ``(the passphrases, the shapes of those long enough to
#: take out, the shapes of those under the floor)``: ONE entry that the next read replaces when what is held has changed and that
#: :func:`forget_held` empties on EVERY ``connect.set_passphrase`` (a new passphrase, a failed unlock or create, the
#: crypto-erase) and the next read rebuilds, because the entry holds the passphrases themselves and a core dump is in the rule.
#: WHAT IT PROTECTS is the cost of the nets: they run on every record of every logger, and building the shapes of a passphrase
#: with quotes in it is up to 518 strings. A secret a caller hands in (a typed key, a backup's) is never kept.
_HELD_FORMS: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]] = ((), (), ())


def forget_held() -> None:
    """Empty the one cache entry (:data:`_HELD_FORMS`): no passphrase and no shape of one stays in this module past a change of
    the session's passphrase (``connect.set_passphrase`` calls this for every set, a clear included). Cheap, lock-free (one
    assignment) and never raises; the next scrub rebuilds what is still held."""
    global _HELD_FORMS
    _HELD_FORMS = ((), (), ())


def _held_forms(held: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    global _HELD_FORMS
    seen, forms, short = _HELD_FORMS
    if seen != held:
        forms = tuple(dict.fromkeys(form for secret in held for form in _forms(secret)))
        short = tuple(dict.fromkeys(form for secret in held for form in _short_shapes(secret)))
        # Kept only while it is still what the process holds: a hold that ended (or a passphrase cleared) while the shapes were
        # being made must not be written back after its forget_held() (the first security read on row 111).
        if held_passphrases() == held:
            _HELD_FORMS = (held, forms, short)
    return forms, short


def _forms_now(secrets: tuple[str | None, ...]) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """``(the shapes to take out, the shapes that withhold a text)`` of every secret handed in AND of every passphrase the process
    holds: a secret long enough to be taken out of free text has the first, one under the floor (:data:`MIN_SECRET_CHARS`) the
    second. ``None`` when what the process holds could not be read."""
    held = held_passphrases()
    if held is None:
        return None
    forms, short = _held_forms(held)
    extra = [s for s in dict.fromkeys(secrets) if s and s not in held]
    if not extra:
        return forms, short
    return (
        tuple(dict.fromkeys((*forms, *(form for secret in extra for form in _forms(secret))))),
        tuple(dict.fromkeys((*short, *(form for secret in extra for form in _short_shapes(secret))))),
    )


def held_shapes() -> tuple[str, ...] | None:
    """Every shape (:func:`_shapes`) of every passphrase the process holds (:func:`held_passphrases`), WHATEVER THE SECRET'S LENGTH,
    longest first; ``None`` when what the process holds could not be read (a caller that needs the shapes then fails closed).

    WHO NEEDS IT: a reader of a log an OLDER writer made, which cut an exception's text from the FRONT before it took the secret
    out, so a block can begin with the tail of a shape that no scrub of the whole shape sees (``diagnostics_runs.without_a_torn_start``).
    It needs the shapes themselves, which :func:`scrubbed` never hands out. Built when asked and kept nowhere (the one cache entry,
    :data:`_HELD_FORMS`, is the nets'), so :func:`forget_held` has nothing more to empty; the cost is the one the nets pay on a
    cache miss, at most 518 strings per secret."""
    held = held_passphrases()
    if held is None:
        return None
    return tuple(sorted({form for secret in held for form in _shapes(secret)}, key=lambda f: (-len(f), f)))


def _redact(text: str, forms: tuple[str, ...], marker: str) -> str:
    """``text`` with every stretch that is part of an occurrence of any of ``forms`` replaced by ``marker``: one marker for a
    run of occurrences that overlap or hold one another (``pass`` inside ``pass2``, two shapes of one secret). The text is
    read once, left to right, so what is put in is never searched again. The result is NOT checked (:func:`_redacted`)."""
    out: list[str] = []
    done = 0
    nxt = [text.find(form) for form in forms]  # where each form next occurs, at or after ``done``; -1 when it does not
    while True:
        start = min((at for at in nxt if at != -1), default=-1)
        if start == -1:
            break
        end = start
        growing = True
        while growing:  # take in every occurrence that starts inside the stretch, and the stretch each one reaches
            growing = False
            for i, form in enumerate(forms):
                while nxt[i] != -1 and (nxt[i] < end or nxt[i] == start):
                    if nxt[i] + len(form) > end:
                        end = nxt[i] + len(form)
                        growing = True
                    nxt[i] = text.find(form, nxt[i] + 1)
        out.append(text[done:start])
        out.append(marker)
        done = end
    out.append(text[done:])
    return "".join(out)


def _redacted(text: str, forms: tuple[str, ...]) -> str | None:
    """``text`` with every form replaced by the first marker that leaves none of them in the result (the readable one, or
    a fallback when it would give one back with the text beside it), or ``None`` when no marker does. A replacement
    can recreate a form: a secret ending in ``*`` and the marker's own asterisks, a secret that is a piece of the marker."""
    for marker in (REDACTED, *_FALLBACK_MARKERS):
        out = _redact(text, forms, marker)
        if not any(form in out for form in forms):
            return out
    return None


def _stripped(text: str, forms: tuple[str, ...]) -> str:
    """The last resort: the forms taken out whole, until none is left (taking one out can join what was on either side of it
    into another). Not reachable for a passphrase a person types; here so the guarantee holds for any input. Each pass
    shortens the text, so the loop ends."""
    while any(form in text for form in forms):
        for form in forms:
            text = "".join(text.split(form))
    return text


def _scrub(text: str, forms: tuple[str, ...]) -> str:
    """``text`` as it was when it holds no form, else with them replaced (:func:`_redacted`), else with them taken out."""
    if not any(form in text for form in forms):
        return text
    out = _redacted(text, forms)
    return _stripped(text, forms) if out is None else out


def scrub_text(text: str, needle: str) -> str:
    """``text`` with the secret ``needle`` taken out in every shape :func:`_forms` lists, and none of them in what is
    returned. An empty ``needle`` matches nothing, so the text comes back as it was, and so does a needle under the floor
    (:data:`MIN_SECRET_CHARS`). THE PER-NEEDLE HELPERS (this, :func:`scrub_value`, :func:`scrub_file`) know ONE needle the caller
    hands in and nothing the process holds: a handler that writes a caught exception uses :func:`scrubbed`, which does."""
    return _scrub(text, _forms(needle))


def scrub_value(value: Any, needle: str) -> Any:
    """``value`` with ``needle`` taken out of every string in it, through lists, tuples and dicts. Keys
    are kept as they are (see the module docstring); numbers, booleans and None pass through."""
    forms = _forms(needle)
    return _walk(value, forms) if forms else value


def _walk(value: Any, forms: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _scrub(value, forms)
    if isinstance(value, dict):
        return {k: _walk(v, forms) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(v, forms) for v in value]
    if isinstance(value, tuple):
        return tuple(_walk(v, forms) for v in value)
    return value


#: The name and password part of an address in a text. Every repeat is bounded, so a long text costs a time that grows with its length.
_ADDRESS_USERINFO = re.compile(r"(://)[^\s/?#:@\"'\\]{0,256}:[^\s/?#@\"'\\]{0,2048}@")
#: The sentences that name an address and nothing else, so what follows one is read as an address whatever shape it has.
_ADDRESS_SENTENCES = ("Unable to determine SOCKS version from", "Failed to parse:", "not a SOCKS proxy (refused, no downgrade):", "netloc '")
_ADDRESS_AFTER = re.compile(r"( ?'?(?:[A-Za-z][A-Za-z0-9+.-]{0,31}://)?)((?:[^\n\"\\]|\\(?![n\"])){0,2048})")
_PORT_ONLY = re.compile(r"[0-9]{0,8}")


def _without_userinfo(address: str) -> str:
    """``address`` (no scheme, and maybe more text after it) with its name and password taken out."""
    head, at, tail = address.rpartition("@")
    if at and (":" in head or not re.search(r"[\s/?#]", head)):
        return f"{REDACTED}@{_without_userinfo(tail)}"
    authority = re.split(r"[\s'/?#]", address, maxsplit=1)[0]
    host, colon, after = (authority[authority.rfind("]") + 1 :] if authority.startswith("[") else authority).partition(":")
    if not colon or _PORT_ONLY.fullmatch(after):
        return address
    end = len(authority)
    return address[: end - len(after)] + REDACTED + address[end:]


def _mask_addresses(text: str) -> str:
    """``text`` with the name and password of every address in it taken out, held or not."""
    for sentence in _ADDRESS_SENTENCES:
        at = text.find(sentence)
        if at < 0:
            continue
        out, done = [], 0
        while at >= 0:
            m = _ADDRESS_AFTER.match(text, at + len(sentence))
            assert m is not None  # noqa: S101 - every part of the pattern may be empty
            out += [text[done : m.end(1)], _without_userinfo(m[2])]
            done = m.end()
            at = text.find(sentence, done)
        text = "".join([*out, text[done:]])
    if "://" in text and "@" in text:
        text = _ADDRESS_USERINFO.sub(rf"\1{REDACTED}@", text)
    return text


def without_proxy_secrets() -> Callable[[str], str]:
    """A function that takes only what a proxy address carries out of a text: what :func:`hold_proxy_secrets` holds now, and what
    :func:`_mask_addresses` finds. Used where the text must be kept even when the passphrases cannot be read. It may raise."""
    forms = tuple(dict.fromkeys(form for secret in _PROXY_HELD for form in _forms(secret)))
    return lambda text: _clean(text, forms, ()) or ""


def _clean(text: str, forms: tuple[str, ...], short: tuple[str, ...]) -> str | None:
    """:func:`_clean_held`, then the name and password of every address left in the text (:func:`_mask_addresses`)."""
    out = _clean_held(text, forms, short)
    if out is None:
        return None
    masked = _mask_addresses(out)
    # The mask itself must not give a secret back (:func:`scrubbed`).
    return "" if masked != out and any(form in masked for form in forms) else masked


def _clean_held(text: str, forms: tuple[str, ...], short: tuple[str, ...]) -> str | None:
    """``text`` with the shapes in ``forms`` taken out, as it was when it holds none, or ``None`` when it holds a shape of a
    secret that is under the floor (``short``): that secret cannot be taken out, so the text is not kept."""
    if any(form in text for form in short):
        return None
    if not any(form in text for form in forms):
        return text
    out = _redacted(text, forms)
    if out is not None:
        return out
    for marker in (REDACTED, *_FALLBACK_MARKERS):  # no marker can stand in without giving a secret back
        if not any(form in marker for form in forms):
            return marker
    return ""


def _checked(text: str, secrets: tuple[str | None, ...]) -> str | None:
    """``text`` with EVERY secret taken out, in every shape (:func:`_forms`): the ones handed in and the passphrases the
    process holds. ``None`` when that could not be done (what the process holds could not be read, the text holds a secret that
    is under the floor (:data:`MIN_SECRET_CHARS`) and so cannot have it taken out, or anything failed on the way): a caller
    never keeps a text it could not check, and what is not a text (``None``, bytes) is not one."""
    try:
        if not isinstance(text, str):
            return None
        shapes = _forms_now(secrets)
        return None if shapes is None else _clean(text, *shapes)
    except Exception:  # noqa: BLE001 - the scrub could not run: the text is not kept
        return None


def scrubbed(text: str, *secrets: str | None, withheld: str = UNREADABLE_TEXT) -> str:
    """``text`` with EVERY secret taken out, in every shape (:func:`_forms`), for a function that holds more than one (a
    restore holds the backup's passphrase and the corpus's) or may hold none (a missing or empty secret matches nothing). The
    passphrases the process holds (:func:`held_passphrases`) are taken out too, whether or not they are handed in: a handler
    cannot know which key a callee used.

    This is the call a handler writes a caught exception's text through where the text is made: the status an
    endpoint serves, a log line, a journal record. Every cut (``[:2000]``) comes AFTER it, never before: a cut text
    can split a secret and leave half of it behind. All the shapes of all the secrets are taken out in ONE read of the
    text, so a secret that holds another (a held ``pass`` and an environment's ``pass2``) leaves nothing of the longer
    one behind. A marker can in principle rebuild a secret out of its own characters and the text beside it (no typed
    passphrase does), so the result is checked, another marker is tried, and if none can be put in without giving a
    secret back the text is WITHHELD: replaced by a marker that holds none of them. A caller that hands over only some
    of the secrets it holds gets only those (and the process's) taken out, which is why ``tests/test_p0_validation.py``
    reads the call and requires every one.

    It NEVER RAISES, and it never returns a text it could not check: when the passphrases the process holds cannot be read, when
    the text holds a secret that is under the floor (:data:`MIN_SECRET_CHARS`: one to three characters cannot be taken out of a
    text without taking the text out, so it is withheld whole) or anything fails, it returns ``withheld`` (a caller that knows the
    exception's class passes ``"Name: its text is withheld"``)."""
    out = _checked(text, secrets)
    return withheld if out is None else out


def scrubbed_name(name: str | None) -> str | None:
    """A thread's name as a record or a log line may carry it: ``None`` stays ``None``, a name is :func:`scrubbed`.

    A thread is named from a request (``oo-osm-{code}``, ``served-cache-{key}``, ``oo-dump-{key}``), so the name is user-chosen text
    and can hold a held passphrase. Never raises."""
    return None if name is None else scrubbed(str(name))


def scrubbed_value(value: Any, *secrets: str | None, withheld: str = UNREADABLE_TEXT) -> Any:
    """``value`` with EVERY string in it passed through :func:`scrubbed` (the secrets handed in, the passphrases the process
    holds, a secret under the floor withholding the string that holds it), through dicts, lists and tuples. KEYS are kept as they
    are (a field name the code defines; a passphrase that is a piece of one must not rename it), numbers, booleans and ``None``
    pass through, and any other leaf (bytes, a set, a path, an exception, any object) is written as ``str()`` writes it and that
    text is checked like a string, which is what ``json.dumps(default=str)`` would have made of it: a text the leaf carried does
    not pass because it was not a ``str``. The shapes are worked out ONCE for the whole walk. A string that cannot be
    checked is replaced by ``withheld``, and a value that cannot be walked (nested past what the interpreter can read) is
    replaced by ``withheld`` itself: it never raises and never returns a text it did not check. This is the call for the
    structured results a report carries (a child's result, the engine's failure lines); :func:`scrub_value` is the per-needle
    helper for a needle the caller made itself."""
    try:
        shapes = _forms_now(secrets)
        return _walk_checked(value, shapes, withheld)
    except Exception:  # noqa: BLE001 - a value too deep to walk, or any other failure: nothing of it is kept
        return withheld


def _walk_checked(value: Any, shapes: tuple[tuple[str, ...], tuple[str, ...]] | None, withheld: str) -> Any:
    if isinstance(value, str):
        out = None if shapes is None else _clean(value, *shapes)
        return withheld if out is None else out
    if isinstance(value, dict):
        return {k: _walk_checked(v, shapes, withheld) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk_checked(v, shapes, withheld) for v in value]
    if isinstance(value, tuple):
        return tuple(_walk_checked(v, shapes, withheld) for v in value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 - a ``str()`` that raises: nothing of the object is kept
        return withheld
    out = None if shapes is None else _clean(text, *shapes)
    return withheld if out is None else out


def _class_only(exc: BaseException) -> str:
    return f"{type(exc).__name__}: its text is withheld"


UNICODE_WITHHELD = "a character the text codec cannot handle (its text is withheld: it names the character and its offset)"


def _reachable(exc: BaseException | None) -> Iterator[BaseException]:
    """``exc`` and every exception a traceback print can reach from it: its cause, its context (the walk ignores
    ``__suppress_context__``, which only stops the print and not a reader of the attribute: fail closed) and the members of an
    exception group (``traceback.format_exception`` prints each of them)."""
    work: list[BaseException] = [] if exc is None else [exc]
    seen: set[int] = set()
    while work:
        cur = work.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        for nxt in (cur.__cause__, cur.__context__):
            if nxt is not None:
                work.append(nxt)
        if isinstance(cur, BaseExceptionGroup):
            work.extend(cur.exceptions)


def unicode_error_in(exc: BaseException | None) -> UnicodeError | None:
    """The first ``UnicodeError`` among ``exc``, its causes, its contexts and the members of an exception group, or ``None``. Its
    text names a character and its offset, which is a piece of a key that no scrub knows (one character matches no held
    shape), so a record of any exception that has one in its chain or group carries the class and a fixed note, never the text."""
    for cur in _reachable(exc):
        if isinstance(cur, UnicodeError):
            return cur
    return None


def _unicode_withheld(exc: BaseException) -> str | None:
    """The fixed record of an exception whose chain or group holds a ``UnicodeError`` (``None`` when it holds none)."""
    bad = unicode_error_in(exc)
    return None if bad is None else f"{type(bad).__name__}: {UNICODE_WITHHELD}"


def unicode_note(exc: BaseException) -> str | None:
    """The fixed words a handler that builds its own text writes for ``exc`` when a ``UnicodeError`` is reachable from it
    (``Name: the note``), else ``None``; an exception that cannot be read is its class and none of its words. Never raises."""
    try:
        return _unicode_withheld(exc)
    except Exception:  # noqa: BLE001 - an exception that cannot be read is withheld whole
        return _class_only(exc)


def _withheld_traceback(exc: BaseException, note: str) -> str:
    """The fixed ``note`` and the frames of ``exc``'s traceback (the file, the line and the code of each: no message), so that a
    record that withholds the text still says where the error happened."""
    try:
        frames = "".join(traceback.format_tb(exc.__traceback__))
    except Exception:  # noqa: BLE001 - frames that cannot be made are not kept
        frames = ""
    return f"{note}\n{frames}" if frames else note


def unicode_withheld_traceback(exc: BaseException | None) -> str | None:
    """What a record keeps instead of the traceback of ``exc`` when a ``UnicodeError`` is reachable from it (the class, the fixed
    note and the frames), else ``None``. Never raises."""
    try:
        if exc is None:
            return None
        fixed = _unicode_withheld(exc)
        return None if fixed is None else _withheld_traceback(exc, fixed)
    except Exception:  # noqa: BLE001 - an exception that cannot be read is withheld whole
        return None if exc is None else _class_only(exc)


def _defang(exc: BaseException | None) -> None:
    """Take the character and the offset out of every ``UnicodeError`` reachable from ``exc``, in place, so that a consumer that
    reads ``__context__`` (the interpreter sets it when a handler raises another error) finds the fixed words and no piece
    of a key. Best effort, one field at a time: an error whose fields cannot be set keeps them, and the records never read them."""
    for cur in _reachable(exc):
        if not isinstance(cur, UnicodeError):
            continue
        with contextlib.suppress(Exception):
            cur.args = (UNICODE_WITHHELD,)
        with contextlib.suppress(Exception):
            cur.object = b"" if isinstance(getattr(cur, "object", None), bytes) else ""  # type: ignore[attr-defined]
        with contextlib.suppress(Exception):
            cur.start = cur.end = 0  # type: ignore[attr-defined]
        with contextlib.suppress(Exception):
            cur.reason = "withheld"  # type: ignore[attr-defined]


def exception_text(
    exc: BaseException,
    *secrets: str | None,
    limit: int | None = None,
    typed: bool = True,
    withheld: str | None = None,
) -> str:
    """What a handler writes for a caught exception: ``Name: its words`` (``typed=False``: the words alone, where the class is
    named elsewhere in the record) with every secret handed in AND every passphrase the process holds taken out of it
    (:func:`scrubbed`), and THEN cut to ``limit`` characters when one is given (a cut text can split a secret; the cut comes
    after). A text that cannot be checked, or whose ``str()`` raises, is the class and none of its words (``Name: its text is
    withheld``, or ``withheld`` when the caller gives its own words for it: the words of a text the scrub cannot make clean, never of
    a ``UnicodeError``, whose note is fixed). It never raises. THE ONE CALL every handler of the release run, the P0 check and the restore child writes a
    caught exception through, so that no handler is a place that makes the text by hand; ``tests/test_p0_validation.py`` reads
    those modules for any handler that does."""
    if withheld is None:
        withheld = _class_only(exc)
    try:
        fixed = _unicode_withheld(exc)
        if fixed is not None:
            return fixed if limit is None else fixed[:limit]
        text = f"{type(exc).__name__}: {exc}" if typed else f"{exc}"
    except Exception:  # noqa: BLE001 - a ``str()`` that raises: the class is all there is to write
        return withheld if limit is None else withheld[:limit]
    out = scrubbed(text, *secrets, withheld=withheld)
    return out if limit is None else out[:limit]


def traceback_text(exc: BaseException, *secrets: str | None) -> str:
    """The traceback of ``exc``, its causes and contexts included, as text with every secret taken out (:func:`scrubbed`: the
    ones handed in and the ones the process holds): what ``logging``'s ``exc_info`` and ``Logger.exception`` write, without the
    message that names the secret. Scrubbed as ONE text, so a secret that an exception's message and its cause's message split
    between them is still found (it is in the text as written), and any cut the caller makes (``[-8000:]``) comes after. When
    the scrub cannot run it is the exception's class and none of its words."""
    try:
        fixed = _unicode_withheld(exc)
        if fixed is not None:
            return _withheld_traceback(exc, fixed)
        text = "".join(traceback.format_exception(exc))
    except Exception:  # noqa: BLE001 - a traceback that cannot be made is not kept
        return _class_only(exc)
    return scrubbed(text, *secrets, withheld=_class_only(exc))


#: The modules whose exceptions are a database engine's: their text can quote a statement, a parameter or a key fragment ("near
#: ..."), which no scrub of the whole string finds. A class from any of them is recorded by NAME only.
_DRIVER_MODULES = frozenset({"sqlite3", "sqlcipher3", "pysqlcipher3", "apsw", "duckdb"})


def is_driver_error(exc: BaseException) -> bool:
    """``True`` when ``exc`` is a database driver's exception (the ``sqlite3``/``sqlcipher3`` ``Error`` hierarchies, DuckDB's, and
    SQLAlchemy's ``sqlalchemy.exc`` classes, whose text carries the statement and its parameters), judged by the module of any
    class in its MRO so a subclass raised from our own code is still one."""
    try:
        words = type(exc).__dict__.get("_oo_fixed_words")
        if (type(exc).__module__ == "src.database.connect" and isinstance(words, tuple) and len(exc.args) == 1
                and type(exc.args[0]) is str and exc.args[0] in words and not getattr(exc, "__notes__", None)):
            return False  # row 1019's SharedOpenRefused, its words still exactly one of its own fixed sentences
        for cls in type(exc).__mro__:
            top = (cls.__module__ or "").split(".")[0]
            if top in _DRIVER_MODULES or (cls.__module__ or "").startswith("sqlalchemy.exc"):
                return True
    except Exception:  # noqa: BLE001 - a class that cannot be read is treated as the worst case
        return True
    return False


def _driver_line(exc: BaseException) -> str:
    return f"{type(exc).__qualname__}: its text is withheld (a database driver's words)"


def record_text(
    exc: BaseException, *secrets: str | None, limit: int | None = None, typed: bool = False, withheld: str | None = None
) -> str:
    """What a RECORD (a run journal, a queue's state, a report the Diagnostics zip carries) keeps for a caught exception.

    A database driver's exception is its class name only (:func:`is_driver_error`: scrubbing with the held passphrase removes only
    the whole string, and engine text can quote fragments of a statement); any other exception keeps its words, scrubbed with
    every secret handed in and every passphrase the process holds (:func:`exception_text`), then cut. Never raises.

    Row 850: the result is a ``str`` as before; for an exception raised with ``sentence.said(...)`` it also carries where the
    sentence's values are (``sentence.Sentence``), which the run journal writes beside the text."""
    try:
        if not is_driver_error(exc):
            try:
                _text_and_notes(exc)
            except Exception:  # noqa: BLE001 - a text that cannot be read cannot be checked for a quoted driver: the class only
                return _class_only(exc)
        if is_driver_error(exc) or quotes_a_driver(exc):
            out = _driver_line(exc) if typed else f"{type(exc).__qualname__} (a database driver's text is withheld)"
            return out if limit is None else out[:limit]
    except Exception:  # noqa: BLE001
        return _class_only(exc)
    out = exception_text(exc, *secrets, limit=limit, typed=typed, withheld=withheld)
    try:
        # Row 850: an exception raised with a sentence that knows its values (``raise MergeError(said(...))``) hands them
        # on, when the scrubbed and cut text still holds that sentence unchanged; otherwise the text is a plain one.
        from src.monitoring.sentence import within

        return within(out, exc.args[0]) if exc.args else out
    except Exception:  # noqa: BLE001
        return out


def is_driver_text(exc: BaseException) -> bool:
    """Is ``exc``'s text a database driver's words (the exception is a driver's, or a wrapper whose readable text quotes one)? The
    test :func:`record_text` applies, for a caller that keeps its own words and fixed sentences for every other exception. A text that
    cannot be read is NOT a driver's here (it quotes nothing; :func:`exception_text` withholds it by class). Never raises."""
    try:
        if is_driver_error(exc):
            return True
        _text_and_notes(exc)
        return quotes_a_driver(exc)
    except Exception:  # noqa: BLE001
        return False


def http_detail(
    exc: BaseException, prefix: str = "", *secrets: str | None, limit: int | None = None, withheld: str | None = None
) -> str:
    """The ``detail`` of an HTTP error that carries a caught exception's text (R140): ``prefix`` (a literal the caller wrote) and then
    what :func:`record_text` keeps of ``exc`` (``withheld``: the caller's own words for a text the scrub cannot make clean). A database driver's error, a wrapper that quotes one, anywhere in the chain, or a
    ``UnicodeError`` is its CLASS only; any other exception keeps its words (the prose a refusal means the user to read), with every
    secret handed in and every passphrase the process holds taken out BEFORE any cut. When the scrub cannot run, the class is all
    that is written. EVERY ``detail`` in ``src/api`` that carries an exception goes through this one call: the screen it is shown on
    is photographed and shared, so a text that is not stored is still a place a passphrase must not be. Never raises."""
    try:
        if any(is_driver_error(link) for link in _reachable(exc)):
            # R140: a driver's error ANYWHERE in the chain makes this the class only, whatever the wrapper's own words say
            said = f"{type(exc).__qualname__} (a database driver's text is withheld)"
            said = said if limit is None else said[:limit]
        else:
            said = record_text(exc, *secrets, limit=limit, typed=False, withheld=withheld)
    except Exception:  # noqa: BLE001 - nothing of the exception's words survives a failure here
        said = _class_only(exc)
    return f"{prefix}{said}"


#: A text longer than this is not read for a quoted run: it is taken to quote the driver (fail closed), so no cut can hide a piece.
_QUOTE_READ_LIMIT = 200_000
#: What a quoted run must be to count: long enough that two unrelated messages do not share one by chance (an ordinary word or a
#: short phrase is shorter: "database is locked" is 18 characters, so a run of 12 is already most of a driver's one-line message), short enough that a cut or re-quoted piece of a driver's text still holds
#: one. A shorter run catches more transformed quotes at the cost of withholding more honest messages; this one protects the first.
_QUOTE_RUN = 12


def _text_and_notes(exc: BaseException) -> str:
    notes = getattr(exc, "__notes__", None)
    extra = "\n".join(n for n in notes if isinstance(n, str)) if isinstance(notes, list) else ""
    return str(exc) + ("\n" + extra if extra else "")


def quotes_a_driver(exc: BaseException, chain: Iterable[BaseException] | None = None) -> bool:
    """``True`` when a database driver's exception sits in ``exc``'s chain and ``exc``'s own text (or its notes) repeats a run of
    that driver's text (``raise BackupError(f"...: {driver_error}") from driver_error``, or a cut or re-quoted copy of it, a run of
    :data:`_QUOTE_RUN` characters): the words of the driver are then in the message, whatever the class of the exception that
    carries them. ``chain`` is the exceptions to look for drivers among (default: what ``exc`` reaches); a caller printing a whole chain
    hands in everything the ROOT reaches, because a wrapper built in a handler and chained under the root does not reach the driver
    itself. Fails closed: anything that cannot be read, or is too long to read, answers ``True``. Never raises."""
    try:
        own = _text_and_notes(exc)
        grams: set[str] | None = None
        for link in _reachable(exc) if chain is None else chain:
            if link is exc or not is_driver_error(link):
                continue
            said = _text_and_notes(link)
            if len(said) < 4:
                continue
            if said in own or said.split("\n[SQL:", 1)[0] in own:
                return True
            if len(said) > _QUOTE_READ_LIMIT or len(own) > _QUOTE_READ_LIMIT:
                return True
            if grams is None:
                grams = {own[i : i + _QUOTE_RUN] for i in range(max(len(own) - _QUOTE_RUN + 1, 0))}
            if any(said[i : i + _QUOTE_RUN] in grams for i in range(max(len(said) - _QUOTE_RUN + 1, 0))):
                return True
        return False
    except Exception:  # noqa: BLE001 - a text that cannot be read is treated as quoting
        return True


def _printed_links(exc: BaseException) -> list[BaseException]:
    """The exceptions a traceback print shows for ``exc``, oldest first (the cause, or the context unless suppressed, then ``exc``),
    each once; the members of an exception group follow their group."""
    order: list[BaseException] = []
    seen: set[int] = set()

    def visit(cur: BaseException | None) -> None:
        if cur is None or id(cur) in seen:
            return
        seen.add(id(cur))
        if cur.__cause__ is not None:
            visit(cur.__cause__)
        elif cur.__context__ is not None and not cur.__suppress_context__:
            visit(cur.__context__)
        order.append(cur)
        if isinstance(cur, BaseExceptionGroup):
            for member in cur.exceptions:
                visit(member)

    visit(exc)
    return order


def _last_line(link: BaseException, chain: Iterable[BaseException] | None = None) -> str:
    """The line a link's print ends with, as a RECORD keeps it: a driver's (or one that quotes a driver's) as its class only."""
    if is_driver_error(link):
        return _driver_line(link)
    try:
        _text_and_notes(link)
    except Exception:  # noqa: BLE001 - a text that cannot be read: the class says what failed, and does not claim a driver said it
        return _class_only(link)
    if quotes_a_driver(link, chain):
        return _driver_line(link)
    return "".join(traceback.format_exception_only(link)).rstrip("\n")


def _links_text(exc: BaseException) -> str:
    """The traceback of every link of the chain as its frames, each link's last line per :func:`_last_line`. Not scrubbed."""
    parts: list[str] = []
    links = _printed_links(exc)
    chain = list({id(c): c for link in [exc, *links] for c in _reachable(link)}.values())
    for link in links:
        frames = "".join(traceback.format_tb(link.__traceback__))
        parts.append("Traceback (most recent call last):\n" + frames + _last_line(link, chain) + "\n")
    return "\n".join(parts)


def record_traceback(exc: BaseException, *secrets: str | None) -> str:
    """The traceback a RECORD keeps: every link of the chain as its FRAMES (file, line, function and the source line: our code, not
    engine text), each link's last line written per :func:`record_text` (a database driver's exception is its class only; any
    other keeps its words), and the assembled text then scrubbed as ONE text (:func:`scrubbed`) for a secret that two links split
    between them. The fixed note for a ``UnicodeError`` and the class-only fallback are the same as :func:`traceback_text`'s.
    Never raises."""
    try:
        fixed = _unicode_withheld(exc)
        if fixed is not None:
            return _withheld_traceback(exc, fixed)
        text = _links_text(exc)
    except Exception:  # noqa: BLE001 - a traceback that cannot be made is not kept
        return _class_only(exc)
    return scrubbed(text, *secrets, withheld=_class_only(exc))


def log_failure(
    log: logging.Logger, what: str, exc: BaseException, *secrets: str | None, level: int = logging.ERROR,
    quotes_input: bool = False,
) -> None:
    """Log ``what`` and the failure ``exc`` with every secret taken out (the ones handed in and the ones the process holds): the
    exception's own line first, then the traceback.

    ``Logger.exception`` and ``exc_info=`` write the exception as it made its message, which is the one thing a
    handler that holds a passphrase may not do, and the record then carries no ``exc_info``: the error log the
    debug bundle keeps (``src/monitoring/errorlog.py``) cuts a message at 500 characters, so the line that names the
    failure (``ValueError: ...``) leads the message and is what survives the cut. That log also keeps the tail of a
    traceback, which it can read only from ``exc_info``; the scrubbed traceback therefore rides on the record as
    :data:`TRACEBACK_ATTRIBUTE`, and the log takes its tail from there (the frames that say WHERE the failure
    happened are the part a developer reads the bundle for). ``what`` is the code's own words, never built from
    the exception. When the scrub cannot run the record carries the exception's class and none of its words. ``quotes_input``
    (row 1241): the failure was raised over text the person typed, so its words may quote it, whatever its class: the record
    is then its class only, as for an error marked ``QUOTES_USER_INPUT``."""
    if _is_shutdown_refusal(exc):
        # Row 1285: the database closed to a background job (the lifespan's shutdown, a panic wipe, the data-drive restart) is that
        # stop working, already said once by kind at WARNING (``src/database/after_shutdown.py``): here one INFO line whatever level
        # the caller asked for, no traceback, and nothing once the interpreter finalises, so a refused thread is not still writing a
        # traceback to stderr then. The words are fixed; the refusal's own message is not read. A refusal wrapped in another
        # exception is not matched and keeps the ordinary path.
        level = min(level, logging.INFO)
        if log.isEnabledFor(level) and not sys.is_finalizing():
            log.log(level, "%s: stopped, the database is closed to this job", what)
        return
    if not log.isEnabledFor(level):
        return
    head: str | None
    tb: str | None
    try:
        fixed = _unicode_withheld(exc)
        if quotes_input or any(getattr(e, "QUOTES_USER_INPUT", False) is True for e in _reachable(exc)):
            # Row 1233: an error whose words quote what the person typed (a search query's parse error names its token) is
            # its class only, with the frames of its traceback (file, line, code: no message): the error log rides the debug
            # bundle the person shares.
            head = _class_only(exc)
            tb = _withheld_traceback(exc, head)
        elif fixed is not None:
            head, tb = fixed, _withheld_traceback(exc, fixed)
        else:
            # a log is a record too (the error log rides the bundle): a database driver's link is its class only, as in a record
            head = _checked(_last_line(exc, list(_reachable(exc))).strip(), secrets)
            tb = _checked(_links_text(exc), secrets)
    except Exception:  # noqa: BLE001 - the text could not be made: the class says what failed
        head = tb = None
    if head is None or tb is None:
        head = tb = _class_only(exc)
    log.log(level, "%s: %s\n%s", what, head[:300], tb, extra={TRACEBACK_ATTRIBUTE: tb})


def _is_shutdown_refusal(exc: BaseException) -> bool:
    """Row 1285: ``src.database.after_shutdown.WriteAfterShutdownRefused`` (or a subclass), found by name so this module stays
    stdlib-only."""
    return any(
        c.__name__ == "WriteAfterShutdownRefused" and c.__module__ == "src.database.after_shutdown" for c in type(exc).__mro__
    )


def _framework_responses() -> tuple[type[BaseException], ...]:
    """The framework's own answers (``HTTPException``: a 4xx or 5xx a route raises on purpose), found among the modules already
    imported so that this module stays stdlib-only."""
    cls = getattr(sys.modules.get("starlette.exceptions"), "HTTPException", None)
    return (cls,) if isinstance(cls, type) else ()


class scrub_and_reraise:  # noqa: N801 - read as a statement: ``with scrub_and_reraise(...)``
    """A ``with`` block that lets nothing out of it but the framework's own answers and a text with the secrets taken out.

    FOR A ROUTE THAT TAKES A KEY the process does not hold yet: the lock screen's passphrase, a backup's, a mailbox's. Every net
    that reads what the process holds (:func:`held_passphrases`) is blind to it, and the exception an engine raises under the
    route can quote the statement that carried it ("near PRAGMA key = '...'"). What escapes unconverted goes to the global
    handler, to the server's own log of the exception and to the error journal, each of which knows only what is held. So
    whatever the block raises that is an ``Exception`` and is not one of ``passthrough`` (default: the framework's
    ``HTTPException``, an answer the code wrote, whose text its writer scrubs) is written to ``log`` with the secrets out
    (:func:`log_failure`) and raised again as a ``RuntimeError`` whose text is the class and message scrubbed (:func:`scrubbed`:
    ``secrets`` and what the process holds), ``from None``, so that the exception as it made its message is in no traceback a
    consumer prints. A ``BaseException`` that is not an ``Exception`` (an interrupt, an exit, a cancellation) passes as it is.

    WHAT IT DOES NOT DO: it does not hide the original from a consumer that reads ``__context__`` itself (the interpreter sets
    it when this raises; ``from None`` only stops the traceback module printing it), and it does not scrub an answer the
    block's own code builds (``HTTPException(detail=...)``): that is the writer's, which ``tests/test_p0_validation.py`` reads."""

    def __init__(
        self,
        log: logging.Logger,
        what: str,
        *secrets: str | None,
        passthrough: tuple[type[BaseException], ...] | None = None,
    ) -> None:
        self._log = log
        self._what = what
        self._secrets = secrets
        self._passthrough = _framework_responses() if passthrough is None else tuple(passthrough)
        self._hold: contextlib.AbstractContextManager[None] | None = None

    def __enter__(self) -> None:
        # Row 111: the keys the block takes are held while it runs, so a library's record written inside it (a pool's reset logged
        # with the block's failure as its context) is scrubbed of them by the filter every handler holds.
        self._hold = holding(*self._secrets)
        self._hold.__enter__()
        return None

    def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> Literal[False]:
        hold, self._hold = self._hold, None
        try:
            return self._converted(exc)
        finally:
            if hold is not None:
                hold.__exit__(None, None, None)

    def _converted(self, exc: BaseException | None) -> Literal[False]:
        if exc is None or not isinstance(exc, Exception) or isinstance(exc, self._passthrough):
            return False
        with contextlib.suppress(Exception):  # a log that cannot be written must not replace the conversion
            log_failure(self._log, self._what, exc, *self._secrets)
        try:
            fixed = _unicode_withheld(exc)
        except Exception:  # noqa: BLE001 - an exception that cannot be read is withheld whole
            fixed = _class_only(exc)
        if fixed is not None:
            # A UnicodeError's text names a character and its offset, a piece of a key that no held shape matches: the
            # class and a fixed note are all that is kept, and the error itself (which the interpreter sets as the new
            # error's ``__context__``) is emptied of them.
            with contextlib.suppress(Exception):  # a walk that fails must not let the original out as the context
                _defang(exc)
            raise RuntimeError(fixed) from None
        try:
            text = f"{type(exc).__name__}: {exc}"
        except Exception:  # noqa: BLE001 - an exception whose text cannot be made: its class says what failed
            text = _class_only(exc)
        raise RuntimeError(scrubbed(text, *self._secrets, withheld=_class_only(exc))) from None


#: What stands in for a log record whose text could not be checked for a passphrase.
WITHHELD_RECORD = "(a log record was withheld: its text could not be checked for a passphrase)"

#: The attribute of a handler CLASS that says it takes the passphrases out of what it writes itself, from the text as logged
#: (the error journal counts ``database is locked`` off the words before it scrubs them, and a passphrase that is a piece of
#: that phrase would take it out first), so :func:`protect_handler` leaves it without a :class:`SecretFilter`.
SCRUBS_ITS_OWN_RECORDS = "scrubs_its_own_records"

#: Whether a filter may hand a handler a DIFFERENT record from the one it was given. Python 3.12 allows it; before that, any
#: truthy answer only said "write this one", so a filter that answered with a scrubbed copy let the original go on to the
#: handler, passphrase and all. The project's floor is 3.13 (``requires-python``, every CI, packaging and release interpreter;
#: ``tests/test_secret_filter.py`` pins that), so this is a seam and not a branch the app takes: on an interpreter below 3.12 the
#: filter writes the scrubbed words into the record it was given instead of letting it through, which costs the error journal's
#: counts for the one passphrase that is a piece of a counted phrase and nothing else.
_FILTER_MAY_REPLACE = sys.version_info >= (3, 12)


def _withheld(record: logging.LogRecord) -> logging.LogRecord:
    """A copy of ``record`` that says it was withheld: its own text, arguments, exception and stack are not in it."""
    out = copy.copy(record)
    out.msg, out.args = WITHHELD_RECORD, ()
    out.exc_info = out.exc_text = out.stack_info = None
    return out


def _kept_arguments(record: logging.LogRecord, clean: str) -> tuple[str, Any] | None:
    """The template and the arguments of ``record`` with the passphrases taken out of each text among them, when formatting
    those gives exactly ``clean`` (the message with them taken out): a formatter that reads the arguments (uvicorn's access line
    unpacks five of them) then finds them where it expects. ``None`` when it does not: a passphrase that a template and an
    argument write between them, an argument that is no text and writes one."""
    args = record.args
    if not args or not isinstance(record.msg, str):
        return None
    try:
        if isinstance(args, tuple):
            kept: Any = tuple(scrubbed(a) if isinstance(a, str) else a for a in args)
        elif isinstance(args, Mapping):
            kept = {k: scrubbed(v) if isinstance(v, str) else v for k, v in args.items()}
        else:
            return None
        msg = scrubbed(record.msg)
        return (msg, kept) if msg % kept == clean else None
    except Exception:  # noqa: BLE001 - not formattable that way: the caller writes the one text
        return None


def _scrubbed_copy(record: logging.LogRecord) -> logging.LogRecord | None:
    """A copy of ``record`` with the passphrases the process holds taken out of its message, its exception and its stack, or
    ``None`` when the record holds none and may be written as it is.

    The message is formatted first (an argument that is an exception writes its words here). When it holds a passphrase the copy
    keeps the record's own template and arguments with the passphrase taken out of each text, as long as formatting those gives
    the same words (:func:`_kept_arguments`), and otherwise is ONE text with the arguments cleared, so that no later format reads
    them again. A record the passphrase is not in keeps its arguments untouched. The exception is written as the text a
    formatter would cache (``exc_text``) and ``exc_info`` is dropped from the copy, so that no handler formats the exception
    again as it made its message. The record itself is not touched: it is shared by every handler it reaches."""
    text = record.getMessage()
    clean = _checked(text, ())
    if clean is None:
        return _withheld(record)
    exc_text, stack = record.exc_text, record.stack_info
    if record.exc_info and record.exc_info[1] is not None:
        # FIRST, even when an earlier formatter cached ``exc_text``: that text has the words of a UnicodeError in it, and only
        # ``traceback_text`` records such an error by its class (the cached text would be taken through ``scrubbed`` alone).
        exc_text = traceback_text(record.exc_info[1]).rstrip("\n")
    elif exc_text:
        exc_text = scrubbed(exc_text)
    if stack:
        stack = scrubbed(stack)
    if clean == text and exc_text == record.exc_text and stack == record.stack_info and not record.exc_info:
        return None
    out = copy.copy(record)
    if clean != text:
        out.msg, out.args = _kept_arguments(record, clean) or (clean, ())
    out.exc_text, out.stack_info, out.exc_info = exc_text, stack, None
    return out


class SecretFilter(logging.Filter):
    """The last check a handler makes on a record before it writes it: the passphrases the process holds
    (:func:`held_passphrases`, read when the record arrives and never kept) taken out of its message, its exception and its
    stack. The net under :func:`log_failure` and the handlers the static guard reads: a record written any other way (a
    ``logger.exception`` in a module nobody read, a library's, the server's own ``Exception in ASGI application``) carries the
    exception as it made its message, and a handler that holds no filter writes it as it is.

    It hands the handler a scrubbed COPY of the record and leaves the record itself as it was (a filter may return a record in
    place of the one it was given), because a record is shared by every handler it reaches: scrubbing it in place would make the
    first filtered handler's answer the text of every later one, the error journal's included, whose counts are read off the
    words as logged.

    A FILTER OF A HANDLER, because a record that propagates up the logger tree meets the handlers of every logger on the way
    and the filters of none of them (a logger's filter runs only for the records that logger makes): so it is attached to each
    handler the app builds (:func:`protect_handler`), to the server's own, through its log configuration, to every handler that
    exists when the error journal is installed (:func:`protect_handlers`) and to every handler built after that, by anyone
    (:func:`protect_new_handlers`). Not covered: a passphrase the process does not hold (one typed into a request being served is
    the site's to take out), one that came apart before it was written (a message cut or a secret split across two records), and
    a handler built before the journal was installed that no logger holds (a queue listener's target). It FAILS CLOSED: a record
    it cannot check, because what the process holds cannot be read or the text cannot be made, is written as
    :data:`WITHHELD_RECORD`, with its exception and stack dropped, and one that cannot even be copied is not written. Free while no
    passphrase is held (it reads two variables and touches nothing)."""

    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:  # noqa: D102
        answer = self._answer(record)
        if answer is True or answer is False or _FILTER_MAY_REPLACE:
            return answer
        # Below 3.12 a record handed back is only a truthy answer: the handler would write the one it was given. So the words go
        # into that one (for this handler and every later one), and the answer is "write it".
        try:
            record.__dict__.update(answer.__dict__)
        except Exception:  # noqa: BLE001 - the record cannot take them: it is not written
            return False
        return True

    @staticmethod
    def _answer(record: logging.LogRecord) -> bool | logging.LogRecord:
        try:
            held = held_passphrases()
            if held is None:
                return _withheld(record)
            if not held:
                return True
            return _scrubbed_copy(record) or True
        except Exception:  # noqa: BLE001 - a record that cannot be checked is written without its words
            try:
                return _withheld(record)
            except Exception:  # noqa: BLE001 - not even a copy could be made: nothing is written
                return False


def protect_handler(handler: logging.Handler) -> logging.Handler:
    """``handler`` behind a :class:`SecretFilter`, once: a second call adds none, and a handler whose class says it scrubs its own
    records (:data:`SCRUBS_ITS_OWN_RECORDS`) gets none. Returns the handler, for a builder to chain."""
    if getattr(handler, SCRUBS_ITS_OWN_RECORDS, False):
        return handler
    if not any(isinstance(f, SecretFilter) for f in handler.filters):
        handler.addFilter(SecretFilter())
    return handler


#: ``logging.Handler.__init__`` as it was before :func:`protect_new_handlers` replaced it; ``None`` while it is not replaced.
_HANDLER_INIT: Callable[..., None] | None = None


def _hook_handler_construction() -> bool:
    """Replace ``logging.Handler.__init__`` with one that puts a :class:`SecretFilter` on the handler it has just built (through
    :func:`protect_handler`, so a class that scrubs its own records gets none). Every handler is built through it, whoever builds
    it and whenever: ``dictConfig``, ``fileConfig``, ``basicConfig``, a library's ``addHandler`` of one it made after this process
    began to hold a passphrase. Returns whether it replaced it (``False``: it already had)."""
    global _HANDLER_INIT
    if _HANDLER_INIT is not None:
        return False
    original = logging.Handler.__init__

    @functools.wraps(original)
    def init(self: logging.Handler, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        with contextlib.suppress(Exception):  # a handler that cannot take a filter is left to the next protect_handlers()
            protect_handler(self)

    logging.Handler.__init__ = init  # type: ignore[method-assign]
    _HANDLER_INIT = original
    return True


def _unhook_handler_construction() -> bool:
    """Put ``logging.Handler.__init__`` back as it was. For a test that installed the hook and has to leave the process as it
    found it; the app never takes the filter off a handler. Returns whether it was replaced."""
    global _HANDLER_INIT
    if _HANDLER_INIT is None:
        return False
    logging.Handler.__init__ = _HANDLER_INIT  # type: ignore[method-assign]
    _HANDLER_INIT = None
    return True


#: ``logging.Handler.handleError`` as it was before :func:`_hook_handle_error` replaced it; ``None`` while it is not replaced.
_HANDLE_ERROR: Callable[..., None] | None = None


def _scrubbed_handle_error(self: logging.Handler, record: logging.LogRecord) -> None:
    """What a handler does when it cannot write a record (a full disk, a closed stream): one line on ``stderr`` naming the failure's
    class, the handler's class and the logger, and nothing of the record or the failure's words. The stock method prints the
    handler's traceback, whose ``__context__`` chain carries the exception that was being logged when the handler failed (the
    original, unscrubbed: the driver's own error quoting the passphrase). It honours ``logging.raiseExceptions`` (``False``: silent)
    and never raises, never logs (a log from here would meet the same broken handler) and never recurses."""
    try:
        if not logging.raiseExceptions or sys.stderr is None:
            return
        failure = sys.exception()
        sys.stderr.write(
            f"--- Logging error: {type(failure).__name__ if failure is not None else 'unknown'} in {type(self).__name__} "
            f"(logger {str(getattr(record, 'name', ''))[:80]!r}); the record was not written ---\n"
        )
    except Exception:  # noqa: BLE001, S110 - stderr itself failing leaves nothing to write to
        pass


def _hook_handle_error() -> bool:
    """Put :func:`_scrubbed_handle_error` on ``logging.Handler`` for the life of the process (every handler class that does not
    override it inherits it; ``tests/test_handler_error_scrub.py`` fails on one in ``src`` that does). Returns whether it replaced the
    method (``False``: it already had)."""
    global _HANDLE_ERROR
    if _HANDLE_ERROR is not None:
        return False
    _HANDLE_ERROR = logging.Handler.handleError
    logging.Handler.handleError = _scrubbed_handle_error  # type: ignore[method-assign]
    return True


def _unhook_handle_error() -> bool:
    """Put ``logging.Handler.handleError`` back as it was, for a test that has to leave the process as it found it."""
    global _HANDLE_ERROR
    if _HANDLE_ERROR is None:
        return False
    logging.Handler.handleError = _HANDLE_ERROR  # type: ignore[method-assign]
    _HANDLE_ERROR = None
    return True


def protect_new_handlers() -> None:
    """From now on every handler built in this process is built behind a :class:`SecretFilter`, wherever it is built. The net
    for what :func:`protect_handlers` cannot see because it did not exist yet: a library that adds a handler to the root logger
    after startup, a ``dictConfig`` that runs again. (``tests/conftest.py`` stubs it: a suite that held a filter in front of
    pytest's capture handlers would pass the tests that look for a passphrase in what they capture for the wrong reason.)"""
    _hook_handler_construction()


def protect_handlers() -> int:
    """Every handler that exists now, on the root logger and on every named one, and the last-resort handler that writes to
    ``stderr`` when no other does, behind a :class:`SecretFilter`, and every handler built from now on
    (:func:`protect_new_handlers`). Returns how many it protected that were not.

    For the handlers the app does not build itself: the migration environment's ``fileConfig`` builds a console handler on the
    root logger and, each time it runs, replaces the ones that were there (so a filter attached before it is gone after it), and a
    library that calls ``basicConfig`` adds one. The caller runs it where such a handler has just been made."""
    protect_new_handlers()
    loggers = [logging.getLogger(), *(lg for lg in list(logging.Logger.manager.loggerDict.values()) if isinstance(lg, logging.Logger))]
    handlers = [h for lg in loggers for h in lg.handlers]
    if logging.lastResort is not None:
        handlers.append(logging.lastResort)
    fresh = [
        h
        for h in dict.fromkeys(handlers)
        if not getattr(h, SCRUBS_ITS_OWN_RECORDS, False) and not any(isinstance(f, SecretFilter) for f in h.filters)
    ]
    for handler in fresh:
        protect_handler(handler)
    return len(fresh)


def guard_process() -> None:
    """What a process does before it holds a passphrase or hands one to an engine, in this order: hold its core dumps to nothing
    (``core_guard.engage``: a native crash must not write out the memory the key is in) and put every log handler that exists,
    the last-resort one that writes to ``stderr`` while no other does included, behind the passphrase filter
    (:func:`protect_handlers`, which also makes every handler built from then on be). The net under an entry point that forgot to
    say so first: the store's own key-handing functions call it (``src/database/connect.py``), so does the application's lifespan,
    so do the entry points. Both halves are idempotent and cheap beside a key derivation. It never raises and never blocks: where
    either cannot be done the boot record (``core_guard``) says so, and a store that will not open helps no one."""
    with contextlib.suppress(Exception):
        from src.monitoring.core_guard import engage

        engage()
    with contextlib.suppress(Exception):
        protect_handlers()


def _scrub_cut_text(text: str, needle: str) -> str:
    """Text that does not parse as JSON (a line a killed process left unfinished, a document too deep to read) with the
    secret taken out in every shape :func:`scrub_text` knows, among them the two a journal writes it in: as JSON escapes it
    (a quote, a backslash or a letter outside ASCII becomes an escape sequence), with the non-ASCII letters escaped or not.
    A secret that needs no escaping has one shape. An empty ``needle`` matches nothing, so the text comes back as it was.

    No shape is in what is returned, whichever of them a marker rebuilt: a secret of a star and a quote, in its escaped
    shape followed by the closing quote of its string, is ``*\\"`` + ``"``, which a marker ending in a star turns into the
    secret as typed again (:func:`_redacted` checks the result and uses the next marker; the first one that gives nothing
    back, and the shapes taken out whole when none does)."""
    return scrub_text(text, needle)


def _scrub_record(line: str, needle: str) -> str:
    """One line of a JSON-lines file: the line as it was when its values hold no secret, else the
    record with the secret taken out of them, written in the compact form the journals use (and with the
    carriage return a Windows writer ended it with, if it had one). A line that does not parse (the last
    one of a process that was killed mid-write) or is nested past what the interpreter can walk is
    scrubbed as text."""
    if not line.strip():
        return line
    try:
        record = json.loads(line)
        clean = scrub_value(record, needle)
        if clean == record:
            return line
        return json.dumps(clean, separators=(",", ":"), default=str) + ("\r" if line.endswith("\r") else "")
    except (ValueError, RecursionError):  # every step of a walk can run out of depth
        return _scrub_cut_text(line, needle)


def _scrub_document(text: str, needle: str) -> str:
    """A whole JSON document: as it was when its values hold no secret, else rewritten indented. A document
    that does not parse, or is nested past what the interpreter can walk, is scrubbed as text."""
    try:
        doc = json.loads(text)
        clean = scrub_value(doc, needle)
        return text if clean == doc else json.dumps(clean, indent=2, default=str)
    except (ValueError, RecursionError):  # every step of a walk can run out of depth
        return _scrub_cut_text(text, needle)


#: The most of ONE line :func:`scrubbed_copy` holds in memory at once. It protects MEMORY, not the passphrase: a line over it is not copied, in
#: whole or in part; a marker that counts its bytes takes its place.
_COPY_LINE_BYTES = 1_000_000


def scrubbed_copy(src: Path, dst: Path) -> int:
    """Copy the text file ``src`` to ``dst`` with every passphrase the process holds taken out, and return how many lines changed.

    For a record file that LEAVES the install (a backup's logs, a bundle's member): each line is scrubbed WHOLE before anything is
    written, so a key can never be cut by this function, and the line ending is kept as it was. A line too long to hold
    (:data:`_COPY_LINE_BYTES` bytes before its line ending; a line of exactly that many bytes with its ending after them is already too long) is replaced by a marker that counts its bytes, never copied in part; a line that is not valid UTF-8 is replaced the same way, so every other byte and every line count stays as it was.
    When what the process holds cannot be read, :func:`scrubbed` withholds the line (the fixed words of :data:`UNREADABLE_TEXT`), so
    nothing unchecked is copied. The destination is written in place: the caller hands it a staging path of its own. A passphrase that
    itself holds a line break cannot match across two lines (a stated limit). Raises ``OSError``."""
    changed = 0
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fh, dst.open("wb") as out:
        while True:
            piece = fh.readline(_COPY_LINE_BYTES)
            if not piece:
                break
            if len(piece) == _COPY_LINE_BYTES and not piece.endswith(b"\n"):
                nxt = fh.readline(_COPY_LINE_BYTES)
                if nxt:  # longer than the bound: count the rest in pieces and drop it
                    n = len(piece) + len(nxt)
                    while len(nxt) == _COPY_LINE_BYTES and not nxt.endswith(b"\n"):
                        nxt = fh.readline(_COPY_LINE_BYTES)
                        n += len(nxt)
                    out.write(f"[a line of {n:,} bytes is not copied: it is too long to check for the passphrase in one piece]\n".encode())
                    changed += 1
                    continue
            try:
                line = piece.decode("utf-8")
            except UnicodeDecodeError:
                # a line that is not text cannot be checked for the passphrase: it is withheld whole, with its size, never dropped or repaired
                out.write(f"[a line of {len(piece):,} bytes is not copied: it is not valid UTF-8, so it cannot be checked for the passphrase]\n".encode())
                changed += 1
                continue
            body = line.rstrip("\r\n")
            clean = scrubbed(body)
            if clean != body:
                changed += 1
            out.write((clean + line[len(body):]).encode("utf-8"))
    return changed


def scrub_file(path: Path, needle: str) -> bool:
    """Take ``needle`` out of the file at ``path``, in place, and say whether the file was rewritten.

    By what the file IS, never by a blind text replace -- which renames a key the secret is a piece of
    and cannot see the secret in the form JSON escapes it to (a quote, a backslash, a letter outside
    ASCII):

      * ``.jsonl``: one record per line. A line that parses has the secret taken out of its VALUES;
        a line without it is not touched.
      * ``.json``: one document, scrubbed the same way.
      * anything else: as text.

    The bytes of every line that is not rewritten are kept as they were (line endings included).

    THE LIMITS, stated. Text that was cut BEFORE this saw it -- a line a killed process left
    unfinished, a field its writer shortened (the run journal keeps the first 2,000 characters of an
    exception's message and the last 8,000 of its traceback) -- is matched whole or not at all, so a cut
    that falls INSIDE the secret leaves the part of it the cut kept: the start of it at the end of a
    field, the end of it at the start of a traceback. A key repeated inside one JSON object is read as
    its last value, so the secret in an earlier copy is not seen; no writer here produces one. Nothing
    known puts the passphrase in such a field; this says what the net does not catch.

    A NEEDLE UNDER THE FLOOR (:data:`MIN_SECRET_CHARS`) cannot be taken out of a file (one to three characters are a piece of
    nearly every line), and a file that holds one of its shapes is not left as it is: this RAISES ``ValueError`` before the file
    is touched, which a caller that keeps a file the secret may not be in (the release run's kept install) answers by removing
    it. A file that holds none is left as it was.

    The rewrite goes to ``<name>.part`` and is moved over the original, so a failure part of the way
    leaves the old file whole -- and still holding the secret, which is the CALLER's to decide about.
    Raises ``OSError`` (the file is missing, unreadable, or cannot be replaced) or ``ValueError`` (it is
    not UTF-8 text, or it holds a needle too short to take out of it); an empty ``needle`` rewrites nothing."""
    if not needle:
        return False
    text = path.read_bytes().decode("utf-8")
    if any(form in text for form in _short_shapes(needle)):
        raise ValueError("the file holds a passphrase too short to take out of a text")
    if path.suffix == ".jsonl":
        new = "\n".join(_scrub_record(line, needle) for line in text.split("\n"))
    elif path.suffix == ".json":
        new = _scrub_document(text, needle)
    else:
        new = _scrub_cut_text(text, needle)
    if new == text:
        return False
    part = path.with_name(path.name + ".part")
    try:
        part.write_bytes(new.encode("utf-8"))
        with contextlib.suppress(OSError):
            shutil.copymode(path, part)
        os.replace(part, path)
    finally:
        with contextlib.suppress(OSError):
            part.unlink()  # the copy of a failed replace; after a good one there is nothing to remove
    return True


# Installed at import, not at the first handler: a handler can fail at the very first record of a boot, and the stock method
# would print the traceback of that failure with the original exception in its context.
_hook_handle_error()
