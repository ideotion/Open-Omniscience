"""The machine record of a Diagnostics build: what the process runs on and under, read once.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY THIS EXISTS (R119, the 2026-10-06 plan, section 6, the ``machine`` row; the release-candidate
thread's ask, ``needs/rc.md`` sections 1 and 2). Every question about a crashed machine starts with
the same few facts, and the bundles carried them in four places or not at all: the build (the
commit, which an update changes without changing ``app_version``), the versions of the libraries a
crash lives in (DuckDB, SQLite, SQLCipher, the C library), the memory tier the process was resolved
to beside the tier the machine would give NOW (a virtual machine whose memory is ballooned moves
between tiers: the 2026-09-30 machine ran the rollup off at 07:15 and on at 21:15), and the
allocator setting. They are read ONCE per build, at its start, and written into the manifest header,
so a member that is declined or fails still leaves them in the archive. Nothing here is repeated in
``debug-bundle.json``, ``session-forensics.json`` or ``soak-window.json``.

THE FEED PARSER'S XML DRIVER (R179, 2026-10-17, ``feed_xml``): feedparser asks ``xml.sax.make_parser`` for
libxml2's SAX driver (``drv_libxml2``) first, and where the libxml2 Python bindings import (a distro Python, or
a venv with system site packages) that driver parses feeds; a pip venv has no such module and feedparser falls through to Python's
expat. How many installs have the bindings is not known, so the record says what THIS process sees, read without
touching the driver (see ``_feed_xml``). Feeds are parsed in the feed reader's own process since row 1341, so ``loaded``
is no longer expected here. The reader sees only the folder feedparser is installed in, so ``found_not_loaded`` does not
say that feeds are parsed with that driver.

WHAT IT DOES NOT CARRY, and why. The Wikipedia transport (proxy, pool or direct) is a property of
each hour of the lane, so it rides ``wiki-lane-history.json`` per hour and has no second copy here.
Whether a launcher started the app is not a fact the process can read about itself; the launcher's
own line about how the previous process ended is already in ``session-forensics.json``. The hardware
(CPU, cores, RAM total, swap, drive) is ``run.hardware`` of the same manifest.

NOTHING LEAVES THE MACHINE AND NO SECRET IS READ: the environment section lists the NAMES of the
``OO_*`` variables that are set, never a value (one of them is the passphrase's own variable, and
its value is not read here), and the SQLCipher version is asked of a throwaway in-memory connection
that is never given a key. Every section is its own reading: one that cannot be taken says so with
its reason, and is never written as an empty or a zero. Never raises.

THE SQLCIPHER BUILD (R470, 2026-11-07, ``versions.sqlcipher_build``): the same 4.19.0 string was on a Linux VM that holds the
writer gate for 0.55 s a flush and on a Windows install that held it for 36 to 68 s, so the version does not say which build
runs. Three readings do: the crypto ``provider`` and its ``provider_version`` (the library the pages are encrypted by), and
``memory_security`` (``PRAGMA cipher_memory_security``: process-global, so a read tells the whole process; a build that has it ON
locks and wipes every allocation, which cost +64 % of the hold's CPU on the Linux VM and is unmeasured on Windows). The provider
answers only on a KEYED connection, so the throwaway in-memory database is given a RANDOM raw key made here from ``secrets`` and
kept nowhere (no KDF, no file, never the corpus's passphrase and never read from the environment; dropped as soon as it has been
used, and in no log, argv, exception text or record). Each of the three is a string or ``{"unavailable": reason-by-class}``, none is
left out, and a key the library refuses makes ALL THREE unavailable (it fails closed, RC2's condition). Nothing is ever SET: turning memory security off is a decision about
what a seized machine's pagefile may hold, and it is the maintainer's.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import re
import secrets
import sqlite3
import sys
from datetime import UTC, datetime
from typing import Any

#: The record's own version, so a reader of an old archive knows which fields to expect. 2: ``feed_xml``.
MACHINE_RECORD_VERSION = 2

#: Names only, and only this prefix: the app's own switches. A variable of the operator's other
#: software is none of a diagnostic's business.
_ENV_PREFIX = "OO_"
#: How many of the set switch names the record lists. WHAT IT PROTECTS: the machine block's size in the diagnostics manifest (counted at 10,000 bytes
#: in ``diagnostics_slots.OTHER_NEW_MEMBERS_BYTES``): the longest name is 46 characters and the manifest is indented, about 62 bytes a name, so 100
#: names are about 6,200 bytes. An install that sets more than 100 is not a normal install; ``count`` still says how many, and ``names_not_shown``
#: how many are not listed.
ENV_NAMES_SHOWN = 100
#: The longest a shown name may be (characters, plain ASCII), so the block is bounded by arithmetic, not by what the environment holds.
ENV_NAME_CHARS = 48
_ENV_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_]")


def _unavailable(exc: BaseException) -> dict[str, Any]:
    return {"unavailable": f"{type(exc).__name__}"}


def _build() -> dict[str, Any]:
    """The build as THIS PROCESS read it at its start (so a ``git pull`` since does not rename the
    code that is running), beside the version the package declares."""
    out: dict[str, Any] = {}
    try:
        from src.utils.export_envelope import app_version

        out["app_version"] = app_version()
    except Exception as exc:  # noqa: BLE001 - a missing reading is a reason, never a failure
        out["app_version"] = _unavailable(exc)
    try:
        from src.monitoring.build_marker import process_markers

        out["code"] = process_markers()
    except Exception as exc:  # noqa: BLE001
        out["code"] = _unavailable(exc)
    return out


def _process() -> dict[str, Any]:
    """The process: its id and when it began (the clock the OS keeps, not one the app wrote)."""
    out: dict[str, Any] = {"pid": os.getpid()}
    try:
        import psutil

        began = psutil.Process().create_time()
        out["started_at"] = datetime.fromtimestamp(began, UTC).isoformat(timespec="seconds")
        out["uptime_s"] = round(max(0.0, datetime.now(UTC).timestamp() - began), 1)
    except Exception as exc:  # noqa: BLE001
        out["started_at"] = _unavailable(exc)
    return out


def _sqlcipher_version() -> Any:
    """The SQLCipher LIBRARY's version, asked of a throwaway in-memory connection that is never
    keyed: the version of the code the encrypted store is read by, which a crash read needs."""
    try:
        from sqlcipher3 import dbapi2 as sqc
    except Exception as exc:  # noqa: BLE001
        return {"unavailable": f"the sqlcipher3 driver is not importable ({type(exc).__name__})"}
    try:
        conn = sqc.connect(":memory:")
        try:
            row = conn.execute("PRAGMA cipher_version").fetchone()
        finally:
            conn.close()
        return row[0] if row and row[0] else {"unavailable": "the library did not report a version"}
    except Exception as exc:  # noqa: BLE001
        return _unavailable(exc)


def _pragma_text(conn: Any, name: str) -> Any:
    """One ``PRAGMA <name>`` of a connection as text, or a reason by class (never the message) when it fails or answers nothing."""
    try:
        row = conn.execute(f"PRAGMA {name}").fetchone()
    except Exception as exc:  # noqa: BLE001 - a missing reading is a reason, never a failure
        return _unavailable(exc)
    if row is None or row[0] is None or str(row[0]) == "":
        return {"unavailable": "the library did not report it"}
    return str(row[0])


def _sqlcipher_build() -> dict[str, Any]:
    """Which SQLCipher build this process runs (see the module docstring, R470): ``provider``, ``provider_version``,
    ``memory_security``. Each is a string or ``{"unavailable": reason}``; none is left out. Reads only; never sets a pragma."""
    names = ("provider", "provider_version", "memory_security")
    try:
        from sqlcipher3 import dbapi2 as sqc
    except Exception as exc:  # noqa: BLE001
        gone = {"unavailable": f"the sqlcipher3 driver is not importable ({type(exc).__name__})"}
        return {n: dict(gone) for n in names}
    try:
        conn = sqc.connect(":memory:")
    except Exception as exc:  # noqa: BLE001
        return {n: _unavailable(exc) for n in names}
    try:
        security = _pragma_text(conn, "cipher_memory_security")  # global to the library: answers without a key
        key = secrets.token_hex(32)  # a random raw key made here (the provider answers only on a keyed connection)
        try:
            conn.execute(f"PRAGMA key = \"x'{key}'\"")
        except Exception as exc:  # noqa: BLE001
            return {n: _unavailable(exc) for n in names}  # fails closed: nothing is read through a connection the key was refused on
        finally:
            del key  # dropped as soon as it has been used: in no log, no argv, no exception text and no record
        return {
            "provider": _pragma_text(conn, "cipher_provider"),
            "provider_version": _pragma_text(conn, "cipher_provider_version"),
            "memory_security": security,
        }
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - a throwaway that will not close is not a reading
            pass


def _duckdb_version() -> Any:
    from src import cpu_fit

    if "duckdb" in cpu_fit.BLOCKED:  # installed, and kept from loading because it would end the process on this processor
        return {"unavailable": cpu_fit.sentence("duckdb", *cpu_fit.BLOCKED["duckdb"])}
    try:
        import duckdb

        return str(duckdb.__version__)
    except Exception as exc:  # noqa: BLE001
        return {"unavailable": f"duckdb is not importable ({type(exc).__name__})"}


def _libc() -> Any:
    """The C library, as the library itself names it (``glibc 2.39``), or the interpreter's own
    answer on a platform where it does not say."""
    try:
        from src.monitoring.session_hwm import _glibc_version

        got = _glibc_version()
        if got:
            return got
    except Exception:  # noqa: BLE001 - fall through to the platform's answer
        pass
    try:
        name, version = platform.libc_ver()
        return f"{name} {version}".strip() if name else {"unavailable": "no C library name reported"}
    except Exception as exc:  # noqa: BLE001
        return _unavailable(exc)


def _yaml_loader() -> str | None:
    """The YAML loader class this process uses (``CSafeLoader`` or ``SafeLoader``), read without parsing anything."""
    try:
        from src.utils.safe_yaml import YAML_LOADER

        return str(YAML_LOADER.__name__)
    except Exception:  # noqa: BLE001 - unknown is null, never a guess
        return None


def _versions() -> dict[str, Any]:
    from src import cpu_fit

    kept_off = {name: cpu_fit.sentence(name, *why) for name, why in cpu_fit.BLOCKED.items() if name != "duckdb"}  # duckdb says its own below
    return {
        **({"kept_off_by_processor": kept_off} if kept_off else {}),
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "sqlcipher": _sqlcipher_version(),
        "sqlcipher_build": _sqlcipher_build(),
        "duckdb": _duckdb_version(),
        "libc": _libc(),
        "yaml_loader": _yaml_loader(),
    }


#: The module feedparser's SAX parser list names first, and the only name whose presence this record reads.
_FEED_DRIVER = "drv_libxml2"
#: The three things ``_feed_xml`` says about that module, named once so the bytes pin measures these strings.
_DRIVER_LOADED, _DRIVER_ABSENT, _DRIVER_FOUND_NOT_LOADED = "loaded", "absent", "found_not_loaded"
_DRIVER_STATES = (_DRIVER_LOADED, _DRIVER_ABSENT, _DRIVER_FOUND_NOT_LOADED)


def _feed_xml() -> dict[str, Any]:
    """What this process sees of the XML driver feedparser asks for first: ``preferred`` (feedparser's own list) and
    ``drv_libxml2`` as ``loaded`` / ``absent`` / ``found_not_loaded``.

    READ WITHOUT TOUCHING THE DRIVER. ``xml.sax.make_parser`` imports ``drv_libxml2`` and feedparser's call
    runs in the feed reader's own process (row 1341), and a failed import is not kept, so the module being in
    ``sys.modules`` means something else in this process called ``make_parser`` (INFERRED from that, not a count of parses).
    ``absent`` means no module of that name is on the import path, so feedparser parses with expat
    (a ``None`` placed in ``sys.modules`` for that name also reads ``absent``, but ``make_parser`` re-raises
    for it and the parse fails: nothing in this app writes that entry, and a reader of this record should know).
    ``found_not_loaded`` means a file of that name is on the path but no parse has reached it yet,
    or its import failed: the value does not say which. NOTHING here imports the driver or calls
    ``make_parser``: on a machine with the bindings that would load libxml2 from the diagnostics thread,
    outside ``_LXML_LOCK``, which is what this record exists to observe. ``sys.modules`` is read BEFORE
    ``find_spec`` because ``find_spec`` raises ``ValueError`` for a module put there without a spec."""
    try:
        import feedparser

        out: dict[str, Any] = {"preferred": ",".join(feedparser.api.PREFERRED_XML_PARSERS)}
    except Exception as exc:  # noqa: BLE001 - a missing reading is a reason, never a failure
        return {"unavailable": f"feedparser could not be read ({type(exc).__name__})"}
    try:
        if sys.modules.get(_FEED_DRIVER) is not None:
            out[_FEED_DRIVER] = _DRIVER_LOADED
        elif importlib.util.find_spec(_FEED_DRIVER) is None:
            out[_FEED_DRIVER] = _DRIVER_ABSENT
        else:
            out[_FEED_DRIVER] = _DRIVER_FOUND_NOT_LOADED
    except Exception as exc:  # noqa: BLE001
        out[_FEED_DRIVER] = {"unavailable": type(exc).__name__}
    return out


def _memory() -> dict[str, Any]:
    """The memory tier the process was resolved to, beside the one the machine gives now, and the
    memory available now. A difference is a measured fact about the machine and no verdict on which
    reading is right (``memory_budget.reading_vs_now`` says so in its own caveat)."""
    out: dict[str, Any] = {}
    try:
        from src.config.memory_budget import reading_vs_now

        out.update(reading_vs_now())
    except Exception as exc:  # noqa: BLE001
        out["reading_vs_now"] = _unavailable(exc)
    try:
        import psutil

        out["available_now_mb"] = round(psutil.virtual_memory().available / (1024 * 1024), 1)
    except Exception as exc:  # noqa: BLE001
        out["available_now_mb"] = _unavailable(exc)
    return out


def _allocator() -> Any:
    try:
        from src.monitoring.session_hwm import allocator_setting

        return allocator_setting()
    except Exception as exc:  # noqa: BLE001
        return _unavailable(exc)


def _environment() -> dict[str, Any]:
    """The NAMES of the app's switches that are set, sorted. Never a value: a switch's value can be
    a path or a secret, and what a reader needs is which switches this process ran under."""
    try:
        names = sorted(k for k in os.environ if k.startswith(_ENV_PREFIX))
        # Each shown name is cut to ENV_NAME_CHARS characters of [A-Za-z0-9_] (anything else becomes ?, so JSON never writes an escape longer than the character), and the changed names are counted.
        shown = [_ENV_NAME_UNSAFE.sub("?", n)[:ENV_NAME_CHARS] for n in names[:ENV_NAMES_SHOWN]]
        cut = sum(1 for n, t in zip(names[:ENV_NAMES_SHOWN], shown, strict=True) if n != t)
        out: dict[str, Any] = {
            "set_names": shown,
            "count": len(names),
            "method": f"the names of the {_ENV_PREFIX} variables that are set; no value is read",
        }
        if cut:
            out["names_cut"] = cut
        if len(names) > ENV_NAMES_SHOWN:
            # The first names in sorted order are shown and the rest are COUNTED: the block's size is a bound the diagnostics arithmetic relies on.
            out["names_not_shown"] = len(names) - ENV_NAMES_SHOWN
        return out
    except Exception as exc:  # noqa: BLE001
        return _unavailable(exc)


def machine_block() -> dict[str, Any]:
    """The whole record: taken once, at the start of a build. Never raises."""
    try:
        return {
            "version": MACHINE_RECORD_VERSION,
            "taken_at": datetime.now().isoformat(timespec="seconds"),
            "build": _build(),
            "process": _process(),
            "versions": _versions(),
            "memory": _memory(),
            "allocator": _allocator(),
            "environment": _environment(),
            "feed_xml": _feed_xml(),
            "not_here": (
                "transport: wiki-lane-history.json; hardware: run.hardware; "
                "previous exit: session-forensics.json"
            ),
        }
    except Exception as exc:  # noqa: BLE001 - the one read a build cannot afford to lose its header over
        return {"version": MACHINE_RECORD_VERSION, "unavailable": type(exc).__name__}
