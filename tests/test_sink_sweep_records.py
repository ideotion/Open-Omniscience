"""A record the scheduler or the wiki lane keeps, serves or hands to the diagnostics bundle names the failure's CLASS and nothing
else; the words go to the ``log_failure`` line every handler already has.

The log guard (``test_no_raw_exc_info``) reads log calls. This is the stored half: it reuses the strict AST reading of
``tests/test_runs_log_sinks.py::_leaks`` (a handler's bound exception may only reach ``type()``, ``isinstance()`` or ``log_failure``
as its third argument) over the whole of ``src/scheduler``, ``src/wiki`` and the unlock module, so ``f"{exc}"``, ``repr``,
``.format``, a dict value, ``.append`` and ``exception_text`` in a record all fail. The few lines that tell the person who just
asked the failure's words (a response that is not stored) are the table below, counted like ``_BUNDLE_ALLOWED``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests.test_runs_log_sinks import _enclosing_function, _leaks

ROOT = Path(__file__).resolve().parents[1]
#: The calls that may be handed a caught exception: the class, and the scrubbing line. ``note_error``/``log_failure_once`` are the
#: storage guard's own entry points (they log through ``log_failure`` and keep a per-path dedupe key in memory only);
#: ``refusal_text``/``is_damaged`` are the settings store's class-only refusal and its damaged-value test; ``refusal_token``/
#: ``refusal_detail``/``retry_after_of`` are the wiki walk's class (and HTTP status) classifiers, which never read the message;
#: ``is_corruption`` answers a bool from the driver's ``sqlite_errorcode`` (``damage.corruption_of`` keeps a fixed label, never the text).
#: ``stop_reason_of``/``stop_text_of`` (R768) return one of the transport watch's four fixed reason tokens and the fixed note rebuilt from
#: it, never the exception's own words. ``_seal_refusal`` (R829 A) returns one of ``staged_key``'s fixed sentences.
CALLS = {"type", "isinstance", "log_failure", "note_error", "log_failure_once", "refusal_text", "is_damaged", "refusal_token", "refusal_detail", "retry_after_of",
         "record_text", "record_traceback", "unicode_note", "is_driver_error","quotes_a_driver","is_locked_error","_is_integrity_error", "restore_failure_text", "http_detail", "is_driver_text", "_all_diag_err_str", "_err_str", "_record_text", "_restore_error", "bounded_error", "engine_text", "is_pool_timeout", "is_corruption", "_seal_refusal",
         "stop_reason_of", "stop_text_of",
         # row 821: the download retry's classifiers (src/ingest/download_retry.py) read the class names, the HTTP status and the
         # Retry-After header only; ``download_failure_label`` keeps the class name and the status code, never the words
         "is_transient", "retry_after_s", "download_failure_label", "http_status_of", "_plan_retry",
         # row 236: the local-AI clients' error text -- record_text with every address in it masked (its other call sites are classified)
         "error_text",
         # row 1198: the search routes' one refusal mapping (src/api/search_refusal.py); it hands the exception to http_detail only
         "search_query_http_error",
         # row 1179: the evidence scope's deadline refusal (src/reporting/evidence_scope.py): a fixed sentence, or a
         # MemoryShort's own words copied unchained and handed to http_detail (that one line is classified below)
         "_scope_deadline_refusal"}
#: Packages the earlier slices named one by one; every OTHER package of ``src/`` and the top-level modules are read by slice 5's glob (the
#: sweep reads the whole program). ``static`` holds no Python; a module added to any package is read from its first commit.
_SWEEP_DONE = {"scheduler", "wiki", "backup", "ingest", "database", "monitoring", "api", "static", "__pycache__"}


def _collect_modules(root: Path) -> list[str]:
    """Every module of ``src/`` under ``root`` the records guard reads: the packages the first slices named, then every other one by glob.
    ``secret_scrub.py`` is the one file left out (it IS the scrub, and its own words are pinned by the helper-body tests)."""
    named: list[str] = []
    for entries in (("src/scheduler", "src/wiki"), ("src/backup", "src/ingest", "src/database")):
        named += sorted(p.relative_to(root).as_posix() for entry in entries for p in (root / entry).rglob("*.py"))
    named += sorted(p.relative_to(root).as_posix() for p in (root / "src/monitoring").rglob("*.py") if p.name != "secret_scrub.py")
    named += sorted(p.relative_to(root).as_posix() for p in (root / "src/api").rglob("*.py"))
    rest = sorted(
        p.relative_to(root).as_posix()
        for p in (root / "src").rglob("*.py")
        if p.relative_to(root / "src").parts[0] not in _SWEEP_DONE
    )
    return named + rest


MODULES = _collect_modules(ROOT)
_S5_MODULES: set[str] = {m for m in MODULES if m.split("/")[1] not in _SWEEP_DONE}

#: Pre-existing constructs the reading reports that are not records: a non-constant ``getattr`` name on a settings object, and the
#: storage guard's choice of ``_LOG.warning`` or ``_LOG.info`` for one summary line. Matched by exact message and COUNTED, so a
#: second one in the same file is reported.
NOT_RECORDS: dict[str, dict[str, int]] = {
    # Row 821: the retry classifiers read an exception's class names, ``response.status_code`` and its ``Retry-After`` header to
    # tell a transient failure from a permanent one; ``download_failure_label`` returns the class name and the status code; no words are kept
    "src/ingest/download_retry.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},
    # R769: the pull worker compares the exception's text with the two fixed install notes and keeps it only when it IS one of them,
    # so what is stored is always one of those fixed sentences
    "src/llm/pull_queue.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},
    # Row 239 (R696): ``_is_libyaml_nesting_limit(exc)`` compares libyaml's ``problem`` with one fixed string to tell its own nesting
    # limit (PyYAML 6.0.4, libyaml 0.2.6) from a malformed document, at the helper and its two call sites; the refusal raised is a fixed
    # sentence, nothing of the exception or the document is stored, served or logged
    "src/utils/safe_yaml.py": {"the caught exception 'exc' is used outside a scrubbing call": 3},
    # Row 1574: ``_shortened`` cuts the text of the parser's own refusal to 300 characters and hands the exception back to be raised, still
    # typed; it stores, serves and logs nothing, and each caller's record goes through ``record_text`` as before
    "src/xml_read.py": {"the caught exception 'exc' is used outside a scrubbing call": 7},
    # Row 265 (R696): ``failure_reason`` reads a failed climate fetch's exception CLASS chain, its status code, and its text only to
    # recognise our own fixed sentences (the kill-switch refusal, the GISTEMP/USGS size bounds); what it returns, and all that is
    # stored or served, is one token of ``FAILURE_REASONS``. The API hands the exception to it and re-raises it unchanged.
    "src/stats/climate.py": {"the caught exception 'exc' is used outside a scrubbing call": 5},
    "src/api/climate.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},
    # row 1149 (R1087): the UCDP load hands its exception to ``failure_reason``, which reads the class (and, like climate's, our own
    # kill-switch sentence at the START of the text, R298) and returns one token of ``FAILURE_REASONS``; that token is all the
    # last-outcome record (``_note``, served as ``last``) keeps. The re-raised exception reaches the job's error and log only through
    # BackgroundJob's scrubbed ``record_text`` (the error) and ``log_failure`` (the log), and ``FetchRefused``/``ReleaseRefused``/``UcdpFormatError`` carry only the modules'
    # own fixed sentences (integers, limits, the required column names, the regex-checked release name; never a byte of the file or
    # of the server's answer); the upload endpoint serves that sentence, its ``reason`` choosing the status (413 for too_large, else 422).
    "src/conflict/fetch.py": {"the caught exception 'exc' is used outside a scrubbing call": 4},
    "src/api/conflict.py": {"the caught exception 'exc' is used outside a scrubbing call": 4},
    # row 1149: ``zlib.error`` is the exception CLASS in the tuple of what reading a ZIP member can raise, never a log call
    "src/conflict/files.py": {"zlib.error is kept as a name, a log call the scan cannot read": 1},
    # R689 (1): ``_await_unless_stopped`` hands a queued generation's exception from its thread to the waiting caller, which
    # raises it unchanged, exactly as a direct call would; it reads no text, stores nothing and logs nothing
    "src/api/llm.py": {"the caught exception 'exc' is used outside a scrubbing call": 1},
    # R739: the maps merge reads ``_OsmRefused.reason``, one of the module's own fixed counter names (``refused_unreadable`` ...),
    # to count a refused country; the exception carries no text from the backup, and nothing is logged or stored but that name
    "src/backup/lane_merge.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},
    # R826 stage 2: the segment opener reads ``SegmentUnavailable.reason``, one of the module's own fixed reason codes
    # (``REASONS``), to say why a segment is unavailable; the exception carries no driver text, path or key, and nothing is logged.
    # Stage 3 (L3): a failed open or check hands its exception to ``_held_or_unreadable``, which reads only the SQLite result code
    # (``held_by_another``) to choose between the two fixed codes "in_use" and "unreadable"; nothing of the error is kept
    # Stage 3a: the same split for a hot journal's rollback, and for the writer's open in segment_write.py.
    # Stage 4a: the same split for the read-only confirmation of a segment beside a hot journal (``_confirm_beside_journal``),
    # and ``_is_hot_journal_refusal``, which reads only the SQLite result name and the driver's fixed "readonly database"
    # phrase (and, after a wrong-passphrase error, its chained cause) to tell a crash's hot journal from a live writer's.
    # Stage 4d's final read: the remembered failure keeps its detail as well as its reason, and a copy that could not be
    # MADE (``_CopyNotMade``) is re-raised with those two fixed fields only, never remembered. R871: ``open_staged_segment``
    # hands its exception to ``_held_or_unreadable`` (the SQLite result code only), as the opener does. Row 1019: a hosted
    # open's refusal is read for its ``cannot_tell`` flag only (a bool) to choose between "unreadable" and "in_use".
    "src/database/segment_open.py": {"the caught exception 'exc' is used outside a scrubbing call": 21},
    # R871: the settle reads a refusal's fixed reason code (``SegmentUnavailable.reason``) to tell a passing one from a real one.
    "src/database/segment_write.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},
    # Row 535 (R873/R887): the restore's fold of a backup's segments reads only fixed fields of its refusals: a failed open's
    # ``SegmentUnavailable.reason`` (one of ``segment_open.REASONS``) to decide whether another passphrase is worth a try and
    # to say why a segment was not restored (shape-checked again by ``_reason``), the module's own ``_Refused.reason`` code, and
    # the exception CLASS NAME (``IntegrityError``) to choose between the fixed codes "conflict" and "unreadable". The driver's
    # words go only to ``log_failure`` (scrubbed, debug level); no path, key or message is kept in the report.
    "src/backup/segment_restore.py": {"the caught exception 'exc' is used outside a scrubbing call": 5},
    # Stage 4b: a segment refusal (``SegmentUnavailable``, ``SourceDeleteRefused``, ``SourceDeletePending``) carries only a
    # segment number and one of ``segment_open.REASONS``; the delete path re-raises those two fields, the sources route puts
    # them in its 409 (the words are the UI's, x12), and the keyword prune keeps the number. No driver text, path or key.
    # ``_start`` hands its exception to ``segment_open._held_or_unreadable`` (the SQLite result code only) for the reason.
    "src/database/segment_delete.py": {"the caught exception 'e' is used outside a scrubbing call": 6,
                                       "the caught exception 'exc' is used outside a scrubbing call": 1},
    "src/api/source_management.py": {"the caught exception 'e' is used outside a scrubbing call": 3},
    # Row 256 (R702 part 2): SQLAlchemy's pool record's own ``info`` dict, holding the lane's generation number for the open (stamped
    # at connect, compared at checkin); it carries an int, never words, and nothing is logged. Row 271: the same dict holds the
    # (device, inode) of the file the open reached (stamped at connect, read at checkout and detach): two ints, never words
    "src/versioned/store.py": {
        "pool_entry.info is kept as a name, a log call the scan cannot read": 4,
        "record.info is kept as a name, a log call the scan cannot read": 1,
    },
    # Row 543: the pooled connection's own ``info`` dict (and its pool record's), holding two booleans: this connection ran a
    # write statement, and it committed one. They move the PMI-total write counter; never words, and nothing is logged
    "src/analytics/pmi_total.py": {
        "conn.info is kept as a name, a log call the scan cannot read": 3,
        "connection_record.info is kept as a name, a log call the scan cannot read": 1,
    },
    # R1256: the session's own info dict, holding this module's own counter names and integers until the commit; never words, and nothing is logged
    "src/monitoring/live_stats.py": {"session.info is kept as a name, a log call the scan cannot read": 6},
    "src/analytics/day_counts.py": {"session.info is kept as a name, a log call the scan cannot read": 1},  # the session's own info dict: one request's memo of the live per-day sums (R625)
    # Row 544: the DBAPI connection's own ``info`` dict, holding (schema version, bool) for the mention pair-uniqueness
    # probe of ``_corpus_keyword_rows``; an int and a bool, never words, and nothing is logged
    "src/analytics/queries.py": {"conn.info is kept as a name, a log call the scan cannot read": 2},
    # R695: ``_deadline_stopped(exc)`` answers whether a caught error is a statement deadline's stop: an isinstance test, then the
    # driver text compared to the one fixed word ``interrupted``; it stores nothing and logs nothing, and the two callers only re-raise
    # Row 1138: ``_PassWindows.window`` asks the same of a failed window read (an isinstance test, then ``_deadline_stopped``)
    # before it logs the failure through ``log_failure``
    "src/analytics/watches.py": {"the caught exception 'exc' is used outside a scrubbing call": 5},
    # R826 condition (1), PR #2554: ``segment_search._stopped_by(watch, exc)`` answers whether a segment read's error is the
    # interrupt a stopped watch caused: the class NAME ``OperationalError`` (stdlib or SQLCipher's own), then the driver text
    # compared to the one fixed word ``interrupt``; it stores nothing and logs nothing, and the caller only decides whether to
    # move the segment view
    "src/database/segment_search.py": {"the caught exception 'exc' is used outside a scrubbing call": 3},
    # Row 1105 A: ``parts_page`` counts a refusal by ``exc.reason``, one of fts_top_parts' own fixed words that ``_No`` is
    # raised with (never a query word or driver text), and ``top_page_over_parts`` reads a driver error's
    # ``connection_invalidated`` flag to decide whether the session must be rolled back; nothing else of the exception is
    # stored, served or said (its log line goes through ``engine_text``)
    "src/database/fts_top_parts.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},
    # row 1023: ``_held_by_another(exc)`` reads SQLite's own error name (else its fixed message) to choose between two of the tool's
    # fixed sentences; nothing of the exception is stored, served or said (the log line goes through ``log_failure``). Row 1021
    # (R1104): _settle_library_at_start reads the same, and SQLite's error name and result code, to choose among the fixed
    # at-start refusals; it keeps nothing of the exception
    "src/database/encrypt_tool.py": {"the caught exception 'exc' is used outside a scrubbing call": 9, "the caught exception 'failed' is used outside a scrubbing call": 1},  # row 1505 adds three: a later store's refusal is said to the person only when it is one of three fixed sentences (_SAID_TO_THE_PERSON)
    # row 1678: ``failed.oo_snapshot_unsaid``, a flag of this class; ``_file_is_locked(held)`` and ``exc.errno`` read the system's code only
    "src/database/rebuild.py": {"the caught exception 'held' is used outside a scrubbing call": 2},
    # row 1678 too: ``getattr(refused, "winerror", None)`` reads the system's code, and ``refused.winerror = _HELD`` sets it
    "src/database/shut_out.py": {
        "the caught exception 'exc' is used outside a scrubbing call": 2,
        "the caught exception 'refused' is used outside a scrubbing call": 2,
    },
    "src/analytics/rollup_serve.py": {"the caught exception 'exc' is used outside a scrubbing call": 1},  # ``_library_replaced(exc)`` walks the exception's ``__cause__``/``__context__`` chain for the generation guard's class; it reads no text, stores nothing and logs nothing
    # RobotsUnavailable's own ``cause`` word, not an exception; and ``_carries_airplane_refusal(exc)`` (R620), which walks the exception's
    # ``__cause__``/``__context__``/``args``/``MaxRetryError.reason`` links for the guard's class: it reads no text, stores nothing and logs
    # nothing (the call at the handler, and the walk's start inside the helper, whose parameter is read as bound)
    "src/ingest/__init__.py": {
        "the caught exception 'cause' is used outside a scrubbing call": 2,
        "the caught exception 'exc' is used outside a scrubbing call": 2,
    },
    "src/ingest/airplane.py": {
        "a ** mapping handed to a log call can carry exc_info": 1,  # the socks connect's own kwargs
        # Row 72: ``exc.errno == socket.EAI_AGAIN`` reads a resolver failure's errno to tell a temporary failure from any other; the
        # boolean goes to dns_stale.recall, and the exception itself is re-raised unchanged. Its words are never read or stored.
        "the caught exception 'exc' is used outside a scrubbing call": 1,
    },
    "src/ingest/batch.py": {"deriv.error is kept as a name, a log call the scan cannot read": 1},  # a precompute's error flag
    "src/ingest/email.py": {"imaplib.IMAP4.error is kept as a name, a log call the scan cannot read": 1},  # imaplib's exception class (R653)
    # the extraction lock: ``_release_frames`` clears the FRAMES of a raising extraction (the exception is handed to it and to the
    # traceback walk, its ``__cause__``/``__context__`` are followed) so the parsed trees die while the lock is held; it reads no text,
    # stores nothing and logs nothing, and the exception is re-raised unchanged
    "src/ingest/extract.py": {
        "the traceback module is imported": 1,
        "the caught exception 'exc' is used outside a scrubbing call": 2,
    },
    "src/ingest/pdf_child.py": {"getattr reaches name, a way round the scan of the log calls": 1},  # a resource limit's name (RLIMIT_AS, RLIMIT_DATA)
    "src/ingest/fetch_release.py": {
        "getattr reaches name, a way round the scan of the log calls": 2,
        "a ** mapping handed to a log call can carry exc_info": 1,
    },  # the session-releasing proxy forwards attributes of the fetcher
    "src/ingest/seed_sources.py": {"getattr reaches field, a way round the scan of the log calls": 2},  # a model field name
    # the urllib3 log scrub: it assigns None to a library record's exc_info (three places: the trace drop, the fallback) and reads the class name
    # of the exception the record carried; it stores the exception nowhere and writes the class name only
    "src/ingest/urllib3_log.py": {"sys.exc_info() reads the exception being handled": 3},
    "src/database/corpus_lease.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},  # the lease-file warning names the exception CLASS only (type(exc).__name__), never its words
    "src/safety/file_lock.py": {"the caught exception 'fault' is used outside a scrubbing call": 5},  # reads the errno of an OSError to tell a busy lock from a filesystem that cannot lock, a filesystem with no fsync from a failed one, and a folder that cannot be flushed from a failed flush (twice: the test and the errno name in the skip reason); row 1063 reads a failed replace's Windows code to tell a held target (tried again) from any other failure (raised); its words are not used
    "src/utils/drive_flush.py": {"the caught exception 'fault' is used outside a scrubbing call": 2},  # row 1074: reads the errno of a refused F_FULLFSYNC to tell a filesystem that cannot from a failed flush (raised), and names the errno in the skip reason; its words are not used
    "src/safety/state_file.py": {"the caught exception 'fault' is used outside a scrubbing call": 1},  # rows 1028/1052/1053: reads the errno of a failed state-file read to tell unreadable bytes (EIO, moved aside) from a busy or refused file (left alone); its words are not used
    "src/backup/restore_claim.py": {"the caught exception 'fault' is used outside a scrubbing call": 1},  # row 619: hands the OSError to file_lock._contended, which reads its errno to tell another holder (busy) from a filesystem that cannot lock; its words are not used
    "src/scheduler/settings.py": {"getattr reaches key, a way round the scan of the log calls": 1},
    "src/scheduler/storage_guard.py": {"_LOG.warning is kept as a name, a log call the scan cannot read": 1,
                                       "_LOG.info is kept as a name, a log call the scan cannot read": 1},
    "src/wiki/lane_search.py": {"getattr reaches how, a way round the scan of the log calls": 1},
    "src/backup/runlog.py": {"getattr reaches attr, a way round the scan of the log calls": 1},
    # Row 1668: both ways of restoring hand the OSError of a model that could not be written to ``_ModelsRestore.stops_all`` and
    # ``.failed`` (four calls), and these read its errno only (three uses): to tell "no file handle left" from the rest, and to
    # pick one of the module's fixed codes; the system's words are not used
    "src/backup/folder_backup.py": {"the caught exception 'exc' is used outside a scrubbing call": 12},  # row 776: the temp file's create reads its errno and Windows code once (Windows C runtime errno, raised as _TempCreateRefused with the errno and a fixed sentence, never the words); R787: reads the errno of the OSError from placing one restored member to tell a name this system cannot hold (refused, that member only) from any other failure (raised); row 591 adds its Windows code (``getattr(exc, "winerror", None)``); row 629 reads both once, in ``_restore_copy``, and hands ``_is_name_error`` the two numbers, never the exception; and ``_place_new`` reads the errno of a failed hard link to tell a drive without hard links from any other failure (raised); its words are not used
    "src/backup/staged_key.py": {"the caught exception 'exc' is used outside a scrubbing call": 4},  # R829 A, row 432: ``_seal_refusal``, the lock probe of a failed seal (``_held_now``) and the first read of ``disarm_staged`` (a lock is IN_USE, not "no database") read only the SQLite result code, to pick one of the module's fixed sentences; row 1190: ``seal_plaintext`` reads only ``SharedOpenRefused.cannot_tell`` (a bool) to pick IN_USE_HERE or NOT_PREPARED; the words are read, stored and logged nowhere
    "src/database/encrypt_segments.py": {"the caught exception 'why' is used outside a scrubbing call": 1,  # row 1081: a part the encrypt skips reads ``_Skip.reason``, one of the module's own fixed reason codes (raised from SegmentUnavailable.reason, itself a fixed code); never words
                                         "the caught exception 'exc' is used outside a scrubbing call": 1,  # re-raised as _Skip(exc.reason): SegmentUnavailable's fixed reason code only
                                         "the caught exception 'nr' is used outside a scrubbing call": 1},  # ReplacedNotRecorded carries the retired copy's name (``nr.retired``), which the encrypt then erases; its words are not used
    "src/backup/own_net.py": {"the caught exception 'exc' is used outside a scrubbing call": 3},  # row 428 (R835 (b)): a failed delete of one safety copy (opening the data folder, the last look at the name after a rewrite (row 1046), the unlink) says why with the OSError's ``strerror`` only -- the C library's fixed text for its errno, which never holds the path (that is ``filename``, read nowhere) -- or its class name when there is none; Plan-approved string 17
    "src/database/enc_leftover.py": {"the caught exception 'exc' is used outside a scrubbing call": 3,
                                     # row 1107: ``_contended(fault)`` reads only the errno, to tell a held lock from a
                                     # filesystem that cannot lock (the run's own retry and the Delete's look); nothing of it is
                                     # kept, served or logged
                                     "the caught exception 'fault' is used outside a scrubbing call": 2},  # row 1048 (R1039): the same failure points as own_net's delete (opening the folder, the last look at the name, the unlink), said with ``strerror`` only, never the path
    "src/api/control_lane.py": {"the caught exception 'exc' is used outside a scrubbing call": 1},  # row 1337: a control's own thread hands what the control raised to the request that waits for it (``Future.set_exception``), as anyio's shared threads do; read, stored and logged nowhere here
    "src/database/drive_pin.py": {"the caught exception 'exc' is used outside a scrubbing call": 2},  # row 390: reads whether a SQLite or DuckDB error says the connection is ALREADY closed (nothing left to close or delete) rather than not knowing (pinned); its words are stored and logged nowhere
    "src/safety/crypto_erase.py": {"the caught exception 'exc' is used outside a scrubbing call": 12},  # R798 (row 333): ``_absent`` reads the class and errno of a failed lstat or stat to tell "not there" from "could not be looked at", and ``_listing`` hands a failed listing to the R798 callback, which takes only its ``filename`` (the folder, for the report and a masked log line); its words are not used. Row 402: ``_copy_folder`` and ``_db_copies`` hand a copy folder that cannot be opened or listed through its handle to the same callback. Row 387: ``_listing`` (through the data folder's handle), ``_open_below`` and ``_fd_files`` hand a folder the walk cannot open or list to the same callback, rebuilt from its errno and path only. Row 378: ``_shaped_folder`` hands a shaped folder it cannot open or list to the same callback, rebuilt from its errno and path only. Row 380: ``_keys_walk_fd`` hands a keys folder it cannot list through its handle to the same callback, rebuilt from its errno and path only. Row 1238: ``_erase_audit_logs`` hands a log folder it cannot list through its handle to the same callback, rebuilt from its errno and path only
}

#: Functions that take a caught exception to CLASSIFY it (a bool, an enum, an int, a class name) or to build an in-memory dedupe
#: key, and return no record text. Allowed LINE BY LINE (function plus exact line text, counted), never by function name, so a new
#: line in one of them, or a same-named method elsewhere, is read like any other code. Each line was read in the code.
CLASSIFIED: dict[str, dict[tuple[str, str], int]] = {
    # R768: the reason token a TransportStopped carries is compared with the four fixed tokens; nothing else of the exception is read.
    "src/safety/transport_watch.py": {
        ("stop_reason_of", 'reason = getattr(exc, "reason", None)'): 1,
    },
    # Row 392 (R815/R817): only the errno is read: ENXIO from SEEK_DATA is "no data past here", ELOOP from an O_NOFOLLOW open is "a
    # link at the name" (never followed); nothing else of the exception is read, stored or logged.
    "src/safety/crypto_erase.py": {
        ("_data_regions", "if exc.errno == errno.ENXIO:"): 1,
        ("_open_and_unlink_plain_at", "if exc.errno == errno.ELOOP:  # a link at the name: never followed"): 1,
    },
    # R397 (b): only the errno is read, to tell damage in the file (EIO) from a passing error that must not mark a healthy store
    "src/events/feeds.py": {("_load_json", "damaged = not isinstance(exc, OSError) or exc.errno == errno.EIO"): 1},
    "src/ingest/email.py": {("_is_integrity_error", "for e in (exc, exc.__cause__, exc.__context__):"): 3},
    "src/scheduler/plan_cache.py": {
        ('PlanPreviewCache._label', 'if err is not None:'): 1,
        ('PlanPreviewCache._label', 'out["refresh_error"] = err'): 1,
    },
    "src/scheduler/storage_guard.py": {
        ('_text_head', 'return str(exc).split("\\n[SQL:", 1)[0]'): 1,
        ('is_disk_full', 'cur = exc'): 1,
        ('_dbapi_cause', 'cur = exc'): 1,
        ('is_io_error', 'cur = exc'): 1,
        ('_os_error_behind', 'cur = exc'): 1,
        ('_first_line_detail', 'if exc is None:'): 1,
        ('_first_line_detail', 'orig = _dbapi_cause(exc)'): 1,
        ('_first_line_detail', 'os_error = _os_error_behind(exc)'): 1,
        ('_first_line_detail', 'shown, text = exc, quoted'): 1,
        ('_first_line_detail', 'quoted = _text_head(exc).rpartition("Original exception was: ")[2]'): 1,
        ('_io_error_detail', 'return _first_line_detail(exc)'): 1,
        ('_disk_full_detail', 'return _first_line_detail(exc, quote_head=True)'): 1,
        ('StorageGuard.note_error', 'if is_disk_full(exc):'): 1,
        ('StorageGuard.note_error', 'return self.note_io_error(exc, where)'): 1,
        ('StorageGuard.note_error', 'self.note_disk_full(f"{where + \': \' if where else \'\'}{_disk_full_detail(exc)}")'): 1,
        ('StorageGuard.note_io_error', 'if not is_io_error(exc):'): 1,
        ('StorageGuard.note_io_error', '"detail": _io_error_detail(exc),'): 1,
        ('StorageGuard.log_failure_once', 'first = (str(exc).splitlines() or [""])[0][:80]'): 1,
    },
    # constraint_of reads an IntegrityError's driver line ONLY when it matches SQLite's fixed shape whole (kind plus table.column names),
    # else returns a fixed sentence: no part of the exception's own words reaches the record (tests/test_wiki_drain_bound.py pins it).
    "src/versioned/pipeline.py": {
        ('constraint_of', 'cur: BaseException | None = exc'): 1,
        ('run_feed_once', 'broke = constraint_of(exc)'): 1,
    },
    "src/wiki/history.py": {
        ('retry_after_of', 'response = getattr(exc, "response", None)'): 1,
    },
    # ``RedirectRefused.reason`` is one of the fixed sentences ``refuse_unlisted_host`` writes (never the URL or the host), so ORES's detail
    # for a refused redirect is that sentence and no part of the exception's own text (tests/test_session_host_list.py pins the sentence).
    "src/wiki/ores.py": {
        ('OresClient.score', 'self._note("refused_redirect", exc.reason)'): 1,
    },
    "src/wiki/walk.py": {
        ('_http_status', 'status = getattr(getattr(exc, "response", None), "status_code", None)'): 1,
        ('_is_json_error', 'return isinstance(exc, json.JSONDecodeError) or (hasattr(exc, "doc") and hasattr(exc, "pos"))'): 2,
        ('refusal_token', 'status = _http_status(exc)'): 1,
        ('refusal_token', 'if isinstance(exc, ValueError) and (not isinstance(exc, OSError) or _is_json_error(exc)):'): 1,
        ('refusal_token', 'raise exc'): 1,
        ('refusal_detail', 'status = _http_status(exc)'): 1,
    },
    # Backup: the restore classifier reads the real text to CLASSIFY (a missing table, a locked file) and WRITES ``shown``, which is the
    # class only for a database driver's exception (``record_text``); the lock probes read an attribute and no text.
    "src/backup/merge.py": {
        ("_file_is_locked", 'return getattr(exc, "winerror", None) in (32, 33)'): 1,
        # R830/R7a: a corrupt answer from the live check after a scoped activation goes to the damage registry, which records
        # only corruption and only its code and name (the same call as ``country_form._note_damage``); nothing else is kept
        ("check_live_after_scoped_activation", 'damage.registry.note(damage.FILE_CORPUS, exc, statement="PRAGMA quick_check", path=live_db_path())'): 1,
        ("_lock_holder_note", 'name = getattr(exc, "filename2", None) or getattr(exc, "filename", None)  # a replace is refused for its destination'): 2,
        ("classify_restore_error", "msg = str(exc)"): 1,
        ("classify_restore_error", "if _file_is_locked(exc):"): 1,
        ("_carry_and_swap", "if not comes_back or not _file_is_locked(exc):"): 1,  # row 1678: a code is read, nothing is written
        # Row 1047: the full-drive probe reads codes (errno, winerror, sqlite_errorcode) and SQLite's fixed words; it writes nothing
        ("classify_restore_error", "space = _space_cause(exc)"): 1,
        ("_space_cause", "todo: list[BaseException | None] = [exc]"): 1,
        # R788 (row 309): the restore's journal check reads the KvReadError's ``held`` flag (a bool); its words are fixed
        ("refuse_half_migrated_store", "if exc.held:"): 1,
        ("classify_restore_error", 'f"{_lock_holder_note(exc)} Waited {_SWAP_HANDLE_WAIT_S:.0f}s for it to be "'): 1,
        ("_retry_while_locked", "if not _file_is_locked(exc) or time.monotonic() >= deadline:"): 1,
        # R741 (row 145): the grace hook only reads ``filename2``/``filename`` to ask whether THIS process holds that file; no text is read or kept.
        ("_retry_while_locked", "after_grace(exc)"): 1,
        ("_refuse_if_this_process_holds", 'name = getattr(exc, "filename2", None) or getattr(exc, "filename", None)'): 2,
        # BackupError is ``validate_sqlite_file``'s own error; its text is fixed words plus ``record_text`` (class only for a driver).
        ("prepare_staged_corpus", "raise MergeError(str(exc)) from None  # BackupError: validate_sqlite_file's own fixed words, no driver text"): 1,
        # A comparison with the one known engine message that means "no rows yet"; nothing is written.
        ("_incoming_group_rows", 'if str(exc).lower() != f"no such table: cnt.{table}":'): 1,
    },
    # Row 328: the queue's start carries ``refuse_half_migrated_store``'s refusal on as its own ValueError; that text is one of the
    # fixed sentences it writes (never an error's words: R788).
    "src/backup/import_queue.py": {
        ("ImportQueueManager._refuse_a_store_no_restore_may_enter", "raise ValueError(str(refused)) from None"): 1,
    },
    # ``PendingRulingError`` is the attribution module's own error: fixed words naming the missing ruling.
    "src/backup/export_summary.py": {("export_facts", "attribution, attribution_error = [], str(exc)"): 1},
    # ``_ExportRefused`` is this module's own refusal with fixed words (_NO_SPACE and the like); any other failure is its class.
    "src/backup/newsletter_export.py": {("drop_newsletters_encrypted", "reason = str(exc) if refused else type(exc).__name__"): 1},
    # ``refused`` is a NewsletterFilterRefused: its ``served_text`` is one of two fixed sentences the code wrote. Carried out of the
    # handler as text, served once the handler has ended (row 111).
    "src/backup/volume_job.py": {("VolumeBackupManager._run_backup", "refused.served_text,"): 1},
}

#: Operator-facing text that nothing stores: a dump lookup's HTTP
#: answer, a tracker error that only reaches ``log_failure``, a malformed-query refusal. The words are scrubbed (``exception_text``);
#: a record written from the same function is not in this table.
KEPT: dict[str, dict[tuple[str, str], int]] = {
    "src/wiki/dumpread.py": {
        ("find_page", 'return {"found": False, "reason": "block-unreadable", "error": exception_text(exc, typed=False),'): 1,
    },
    "src/wiki/lane_search.py": {
        ("_TrackerReader._run", "raise _TrackerUnavailable(exception_text(exc)) from None"): 1,
        ("search", 'return {**base, "total": None, "items": [], "error": "query_invalid", "detail": exception_text(exc, typed=False)}'): 1,
    },
    # Backup: an exception that is NOT a database driver's (a file system refusal, a journal that cannot be opened, a member that
    # fails to decrypt) keeps its scrubbed words, with every held secret passed (ruling 2026-10-13: other links keep their words).
    # The migration command's console: ``MigrationRefused`` is this module's own refusal (fixed sentences naming a path or a class),
    # printed to the terminal of the person who ran it and stored nowhere; scrubbed with what the process holds all the same.
    "src/backup/country_migration.py": {
        ("main", 'print(f"Stopped: {exception_text(exc, typed=False)}", file=sys.stderr)'): 1,
    },
    "src/backup/export_folder.py": {
        ("allocate_export_folder", 'failure=sentence.judged(exception_text(exc, typed=False)),'): 1,  # row 850: the same words, said with sentence.said
        ("allocate_export_folder", "first = exception_text(exc, typed=False)"): 1,
    },
    "src/backup/merge.py": {
        ("_restore_ring_members", 'out["refused"].append({"name": name, "reason": f"write failed: {exception_text(exc, typed=False)}"})'): 1,
        ("merge_side_files", 'refused.append(f"{name}: {exception_text(exc, typed=False)}")'): 1,
        # the logs loop of the same function: a log the stage could not read or write (a file system refusal, never a driver's), its words scrubbed
        ("merge_side_files", 'logs[fname] = {"appended": 0, "duplicate": None, "read_failed": exception_text(exc, typed=False) or type(exc).__name__}'): 1,
        ("merge_side_files", "write_failed = exception_text(exc, typed=False) or type(exc).__name__"): 1,
    },
    "src/backup/runlog.py": {
        ("RunLog._open", 'self._disable("milestones", exception_text(exc))'): 1,
        ("RunLog._open", 'self._disable("beats", exception_text(exc))'): 1,
        ("RunLog._write", 'self._disable("beats" if beat else "milestones", exception_text(exc))'): 1,
    },
    # The repair's own refusals (``Declined``, ``salvage.SalvageRefused``) are sentences the code wrote, never a driver's words; they keep
    # them in ``reason_text`` and the log line, scrubbed (``_words_of``: ``exception_text``, then put back into the refusal itself), and
    # tests/test_refusal_detail_source.py reads what each is made of.
    "src/database/repair.py": {("run", "text = _words_of(refusal)"): 2},
    "src/backup/stream_backup.py": {("verify_stream_backup", "reason = exception_text(exc, passphrase, typed=False)"): 1},
    "src/backup/volume_job.py": {
        ("VolumeBackupManager._verify_after_write", '"reason": f"the volume set could not be re-read: {exception_text(exc, typed=False)}",'): 1,
        ("VolumeBackupManager.start_backup", "reason = exception_text(exc, passphrase, typed=False)"): 1,
    },
}


#: ``src/database``: the damage lane's classifiers and walks (``damage.py``, ``verify.py``, ``salvage.py``: each reads a
#: caught exception to CLASSIFY it, and what it records is ``failure_label``/``failure_text``/``corruption_of``, a class and a fixed label,
#: never the engine's words), the retry/lock walks in ``write.py``, the connect helper that hands the driver's exception back to its
#: caller to chain as the cause of WrongPassphraseError, the statement-deadline translation in ``maintenance.py`` (its ``from exc`` keeps the driver error as the cause
#: because the damage and storage classifiers read it; every sink of a chain goes through ``log_failure``/``record_text``/
#: ``record_traceback``, which apply the per-link driver rule), and ``session.info`` dictionaries (not logs). Read line by line; counted.
_DATABASE_CLASSIFIED: dict[str, dict[tuple[str, str], int]] = {
    # R788 (row 309): a failed read of the form or the journal reads only the KvReadError's ``held`` flag (a bool), to name a
    # held store instead of a damaged one; the words come from ``held_message`` and the class name, never from the error
    'src/database/country_form.py': {
        ('refuse_if_unfinished', 'if getattr(exc, "held", False):'): 1,
        ('store_form', 'if getattr(exc, "held", False):'): 1,
        # the connect-time recheck tells a store with no app_state yet (SQLite's fixed words) and a held file (locked/busy)
        # from any other failure; each is a bool, and the refusal names the class only
        ('recheck_on_new_connection', 'if _no_app_state_yet(exc):'): 1,
        ('recheck_on_new_connection', 'held = _held(exc)'): 1,
        ('_no_app_state_yet', 'return "no such table" in str(exc).lower()'): 1,
        # the recheck hands a failed read to the damage registry, which records only corruption and only its code and name
        # (the same call as ``damage.note_raw_driver_error``), and answers whether it was corruption (a bool)
        ('recheck_on_new_connection', 'damaged = _note_damage(exc)'): 1,
        ('_note_damage', 'return damage.registry.note(damage.FILE_CORPUS, exc, statement=_RECHECK_SQL)'): 1,
    },
    # R788 (row 309): the read-only key check passes on a failure of read-only opening alone (kv_store's bool, read on the
    # error and on the driver error an encrypted open chains it from) and re-raises the rest unchanged; nothing is kept here
    'src/backup/country_migration.py': {
        ('_check_key_read_only', 'if _ro_only_failure(exc) or _ro_only_failure(exc.__cause__):'): 2,
    },
    'src/database/connect.py': {
        ('_try_open_encrypted', 'last_error[:] = [exc]'): 1,
        # Row 154: only the SQLite result code is read, to stop the page-size walk on a lock; nothing of the error is kept
        ('held_by_another', 'code = getattr(exc, "sqlite_errorcode", None)'): 1,
        # R789 (row 310): only the errno is read, to tell a descriptor closed since the listing (EBADF, skipped) from one that cannot
        # be read (any other, which keeps every parked descriptor); nothing of the error is kept, served or logged
        ('_foreign_fd_keys', 'if exc.errno == errno.EBADF:'): 1,
        # R794: an interrupt whose unfinished copy could not be removed carries that PATH on itself (a Path, never words), so no
        # caller removes the name again
        ('snapshot_to_plaintext', 'failed.oo_snapshot_left = left  # type: ignore[attr-defined]'): 1,
        # Row 1020: the private copy's exit keeps the pending error only to tell an interrupt (which carries the copy's PATH on itself,
        # as above) from an error (replaced by the fixed SnapshotLeftOnDisk words); nothing of it is kept, served or logged
        ('private_plain_copy', 'pending = failed'): 1,
        # Security read B of #2706: a stop inside the private copy's overwrite is held (the same object, never its words) until the
        # removal and its not-removed report have run, then re-raised as it is; the same for a stop inside the removal itself
        ('private_plain_copy', 'stopped_overwrite = stop'): 2,
        ('private_plain_copy', 'pending = stop'): 2,
        # Row 335: a recorded number no longer ours is placed by its errno alone (EBADF: nothing there now); no text is read.
        ('_validate_ours_locked', 'if exc.errno != errno.EBADF:'): 1,
        # R799: only the errno is read, to tell a file system without hard links (the copy is then renamed) from any other refusal
        ('_place', 'if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):'): 1,
    },
    # Row 156: a staged backup member's open or ATTACH reads only whether the SQLite code was busy or locked, to refuse it as in use
    # with fixed words instead of "no key opens it"; nothing of the error is kept, served or logged
    'src/backup/stream_backup.py': {
        ('_scrub_log', 'scrub_before_emptying(conn.connection.driver_connection, conn.connection.info.get(STORE_FILE))'): 1,  # row 1579: two integers
    },
    'src/scheduler/hygiene.py': {
        ('checkpoint_wal', 'scrub_before_emptying(cur, raw.info.get(STORE_FILE))'): 1,  # row 1579: two integers
    },
    'src/backup/staged_key.py': {
        ('_open_with', 'if held_by_another(exc):'): 1,
    },
    'src/backup/lane_merge.py': {
        ('_attach', 'if held_by_another(exc):'): 1,
    },
    'src/database/damage.py': {
        ('driver_error', 'cur = exc'): 1,
        ('failure_label', 'code = exc.errno if isinstance(exc, OSError) else None'): 1,
        ('corruption_of', 'driver = driver_error(exc)'): 1,
        ('failure_text', 'driver = driver_error(exc) or exc'): 2,
        ('failure_text', 'found = corruption_of(exc)'): 1,
        ('is_corruption', 'return corruption_of(exc) is not None'): 1,
        ('poisons_connection', 'driver = driver_error(exc)'): 1,
        ('poisons_connection', 'and not str(exc)'): 1,
        ('note_raw_driver_error', 'registry.note(key, exc, statement=statement, path=path)'): 1,
        ('note_raw_driver_error', 'if poisons_connection(exc, _dbapi_of(handle)) is not None:'): 1,
        ('DamageRegistry.note', 'found = corruption_of(exc)'): 1,
        ('diagnostics_member', 'return {"error": failure_label(exc)}  # the class only: the member rides the bundle, and what an exception says can be an engine\'s words'): 1,
        ('guard_raw_driver', 'note_raw_driver_error(handle, exc, engine=engine, file_key=file_key, statement=statement)'): 1,
        ('DamageRegistry._flush', "error = failure_label(exc)  # the class and the errno name: a drive's message names the path, and the record rides the bundle"): 1,
        ('DamageRegistry._job_main', '_LOG.warning("database damage: the record could not be written (%s)", failure_label(exc))'): 1,
        ('DamageRegistry._job_main', 'self._write_error = failure_label(exc)'): 1,
    },
    'src/database/fts.py': {
        ('fts_status', 'out["error"] = failure_text(exc)'): 4,
        # row 1198: the MATCH probe reads SQLite's own "parser stack overflow" to choose a fixed refusal; the words go nowhere
        ('_refuse_unreadable_match', 'overflow = "parser stack overflow" in str(exc)'): 1,
    },
    'src/database/fts_norm.py': {
        ('_normalize_sql', 'named = exc.args[0] if exc.args and exc.args[0] in ("jieba", "sudachipy") else "word-segmentation"'): 3,
    },
    # Rows 148/149/153: the at-rest status reads only an OSError's class and Windows ``winerror`` code, and a SQLite error code (its own
    # or a WrongPassphraseError's chained one), to pick busy, one of three fixed reason words or "not this passphrase"; no exception
    # text is stored, served or logged
    'src/database/at_rest_state.py': {
        ('_is_busy', 'code = getattr(exc, "sqlite_errorcode", None)'): 1,
        ('_is_busy', 'return getattr(exc, "winerror", None) in _BUSY_WINERROR or (isinstance(code, int) and code & 0xFF in _BUSY_SQLITE)'): 1,
        ('_read_header', 'return ("busy", None) if _is_busy(exc) else ("unreadable", _reason(exc))'): 2,
        ('_refused_the_key', 'return getattr(exc.__cause__, "sqlite_errorcode", None) in (None, 26)'): 1,
        ('_refusal_of', 'if _is_busy(exc.__cause__):'): 1,
        ('_refusal_of', 'return {"state": "not_this_key"} if _refused_the_key(exc) else {"state": "unreadable", "reason": "io"}'): 1,
        ('_probe', 'out = _refusal_of(exc)'): 1,
        ('_probe', 'out = {"state": "busy"} if _is_busy(exc) else {"state": "unreadable", "reason": _reason(exc)}'): 2,
        (
            '_probe',
            'out = {"state": "busy"} if _is_busy(exc) else {"state": "unreadable", "reason": _reason(exc) if isinstance(exc, OSError) else "io"}',
        ): 2,
    },
    # Row 148: a pooled connection's ``info`` holds the identity (device, inode) of the file it opened, as library_generation's stamp
    'src/database/file_identity.py': {
        ('attach._stamp', 'connection_record.info[_KEY] = [taken if taken is not None else identity(path), swaps()]'): 1,
        ('attach._drop_replaced', 'stamp = connection_record.info.get(_KEY)'): 1,
        ('attach._refuse_replaced_statement', 'stamp = conn.connection.info.get(_KEY)'): 1,
        ('attach._refuse_replaced_commit', 'stamp = conn.connection.info.get(_KEY)'): 1,
    },
    'src/database/library_generation.py': {
        ('attach._stamp', 'connection_record.info[_KEY] = _GENERATION if taken is None else taken'): 1,
        ('_refuse', 'if valid(conn.connection.info.get(_KEY)):'): 1,
        ('attach._refuse_stale_checkout', 'if not valid(connection_record.info.get(_KEY)):'): 1,
    },
    'src/database/maintenance.py': {
        ('statement_deadline', 'interrupted = "interrupt" in str(exc).lower()'): 1,
        ('statement_deadline', ') from exc'): 2,
        ('statement_deadline', 'session.info[_DEADLINE_KEY] = deadline_at'): 1,
        ('statement_deadline', 'prev_deadline = session.info.get(_DEADLINE_KEY)'): 1,
        ('deadline_left_s', 'at = session.info.get(_DEADLINE_KEY)'): 1,
        ('statement_deadline', 'session.info[_DEADLINE_KEY] = prev_deadline'): 1,
        ('statement_deadline', 'session.info.pop(_DEADLINE_KEY, None)'): 1,
    },
    'src/database/page_auth.py': {
        ('_Tally.not_read', 'if exc is not None and self.failure is None:'): 1,
        ('_Tally.not_read', 'self.failure = failure_label(exc)'): 1,
        ('_scan', 'tally.not_read(exc)'): 2,
        ('check_path', 'return _result(STATE_UNREADABLE, empty, failure=failure_label(exc))'): 1,
    },
    'src/database/pool_watch.py': {
        ('_on_invalidate', 'orig = getattr(exception, "orig", exception)'): 2,
    },
    # The repair reads its OWN refusals (``Declined``, ``salvage.SalvageRefused``: fixed sentences the code wrote, a code key and numbers) and
    # one salvage failure (``SalvageFailed``: a table or index name and the class and fixed label of the driver's error); ``refusal.detail``
    # reaches a record and a log only through ``exception_text``, and tests/test_refusal_detail_source.py reads what each refusal may be made of.
    # The rebuild (R702) reads its OWN refusals the same way: the code key, and the words through ``_words_of`` (``record_text``). And
    # the code of the repair's refusal from the log fold it borrows, said again in its own words (never the repair's text).
    'src/database/rebuild.py': {
        ('_run', 'code = refusal.code'): 1,
        ('_run', 'report.update(outcome="declined", reason=code, reason_text=_words_of(refusal))'): 1,
        ('_switch', "refused = theirs.code  # the repair's own refusal (a reader held the log): its code, said in this module's words"): 1,
        # row 256: the lane's switch reads the same two things: the repair's refusal code from the log fold, and the COUNT a refused hold
        # carries (an int, never words).
        ('_switch_lane_held', "refused = theirs.code  # the repair's own refusal (a reader held the log): its code, said in this module's words"): 1,
        ('_switch_lane', 'f"{held.count} connection(s) to this store were still open when the switch was to begin, so nothing was switched; "'): 1,
    },
    # R741 (row 145): a held library file is recognised by its winerror only; the refusal is fixed words with the chain cut.
    'src/database/encrypt_tool.py': {
        ('_export_and_swap', 'if not library or not _file_is_locked(refused):'): 1,
        # Row 1005 (R1010): a held side file of a store other than the library is recognised by its winerror only, to try it again;
        # the refusal is raised as it came, nothing of it is kept, said or logged here.
        ('_unlink_side_file', 'if not retry or not _file_is_locked(refused) or attempt == SIDE_FILE_TRIES - 1:'): 1,
        # Row 323 / R793: a store refused for room is said after the partial words; ``EncryptNoRoom`` holds only room_refusal's fixed
        # sentence (a store label, two human_bytes sizes or a fixed reason; never a path, a key or the OS's text).
        ('_encrypt_the_rest', 'reasons.append(str(refused))'): 1,
        ('_encrypt_the_rest', 'reasons.append(str(left))'): 1,  # R794: the fixed sentence and the path, raised with no chain
        # R794: only whether the interrupt carries a leftover's path is read, to leave that name alone; nothing is kept or said
        ('encrypt_database', 'and getattr(failed, "oo_snapshot_left", None) is None  # an interrupt that left one: never removed by name here'): 1,
    },
    'src/database/repair.py': {
        ('_swap', 'if not _file_is_locked(refused):'): 1,
        ('run', 'code = refusal.code'): 2,
        ('run', 'report.update(outcome="declined", reason=code, reason_text=text, **refusal.facts)'): 1,
        ('run', 'failure = f"{exc.where}: {exc.reason}" if isinstance(exc, salvage.SalvageFailed) else damage.failure_text(exc)'): 3,
        ('_copy_and_swap', 'report["failure"] = f"{exc.where}: {exc.reason}"'): 2,
        ('_swap', 'raise Declined("writer-busy", str(busy)) from busy'): 2,
        ('_swap', 'if refusal.code == "saved-during-the-copy":'): 1,
        # R781 (row 299): a failed hard link is told apart by its errno only (a drive that cannot hard-link, or anything else, which keeps
        # the finished copy); the refusal is fixed words with the chain cut, and a refusal's code is read to know whether the copy goes.
        ('_claim_free_name', 'raise _link_refused(exc.errno) from None'): 1,
        ('_swap', 'refusal = _link_refused(exc.errno)'): 1,
        ('_swap', 'if refusal.code == "no-hard-links":'): 1,
        # ``_fixed_failure`` rebuilds the error a failed repair raises from words of ours: it reads the class, ``SalvageFailed``'s own
        # fixed fields and an int errno (its words come from ``os.strerror``), never the driver's text.
        ('_fixed_failure', 'return salvage.SalvageFailed(exc.where, exc.reason)'): 2,
        ('_fixed_failure', 'if isinstance(exc, OSError) and isinstance(exc.errno, int):'): 1,
        ('_fixed_failure', 'return type(exc)(exc.errno, os.strerror(exc.errno))  # the system\'s own words for the number, never the text it came with'): 2,
        ('run', 'replacement = _fixed_failure(exc, failure)'): 1,
    },
    'src/database/salvage.py': {
        ('Salvage._is_corrupt', 'return damage.corruption_of(exc) is not None'): 1,
        ('Salvage._classify', 'return SalvageFailed(where, damage.failure_text(exc))'): 1,
        ('Salvage._raise_for_target', 'if str(exc).lower().startswith("interrupted"):'): 1,
        ('Salvage._raise_for_target', 'raise self._classify(where, exc) from None'): 1,
        ('Salvage.run', 'raise self._classify("the copy", exc) from None'): 1,
        ('Salvage._open_source', 'if self._is_corrupt(exc):'): 1,
        ('Salvage._open_source', 'raise SalvageRefused("cannot-open", f"the damaged file could not be opened for reading ({damage.failure_text(exc)})") from None'): 1,
        ('Salvage._read_schema', 'if self._is_corrupt(exc):'): 2,
        ('Salvage._read_schema', 'raise self._classify("the schema", exc) from None'): 2,
        ('Salvage._read_table_kinds', 'if self._is_corrupt(exc):'): 1,
        ('Salvage._create_plain_header', 'raise self._classify("the new file", exc) from None'): 1,
        ('Salvage._exec', 'self._raise_for_target(where, exc)'): 1,
        ('Salvage._bounds', 'if not self._is_corrupt(exc):'): 2,
        ('Salvage._bounds', 'raise self._classify(f"table {t.name}", exc) from None'): 2,
        ('Salvage._stream', 'if not self._is_corrupt(exc):'): 1,
        ('Salvage._stream', 'raise self._classify(f"table {t.name}", exc) from None'): 1,
        ('Salvage._flush', 'self._raise_for_target(f"table {t.name}", exc)'): 1,
        ('Salvage._probe', 'if not self._is_corrupt(exc):'): 1,
        ('Salvage._probe', 'raise self._classify(f"table {t.name}", exc) from None'): 1,
        ('Salvage._copy_one', 'if not self._is_corrupt(exc):'): 1,
        ('Salvage._copy_one', 'raise self._classify(f"table {t.name}", exc) from None'): 1,
        ('Salvage._copy_scan', 'if not self._is_corrupt(exc):'): 1,
        ('Salvage._copy_scan', 'raise self._classify(f"table {t.name}", exc) from None'): 1,
        ('Salvage._rebuild_search_index', 'self._raise_for_target("the search index", exc)'): 1,
        ('Salvage._finish', 'self._raise_for_target("the finished copy", exc)'): 1,
        ('Salvage._restore_counters', 'if self._is_corrupt(exc):'): 1,
        ('Salvage._orphan_groups', 'self._raise_for_target("the foreign key check", exc)'): 1,
        ('Salvage._single_key', 'self._raise_for_target("the foreign keys of a table", exc)'): 1,
        ('Salvage._raise_sequence', 'self._raise_for_target("the counter of a table", exc)'): 1,
        ('Salvage._id_above', 'self._raise_for_target("the highest id of a table that needs a stand-in row", exc)'): 1,
        ('Salvage._stand_in', 'self._raise_for_target("the columns of a table that needs a stand-in row", exc)'): 1,
        ('Salvage._stand_in', 'if "constraint" in str(exc).lower() or type(exc).__name__ == "IntegrityError":'): 1,
        ('Salvage._stand_in', 'self._raise_for_target("a stand-in row", exc)'): 1,
        ('Salvage._orphans', 'self._raise_for_target("the orphans", exc)'): 1,
        ('Salvage._create_indexes', 'raise SalvageFailed(f"index {name}", damage.failure_text(exc)) from None'): 1,
        ('Salvage._null_the_set_null_keys', 'if "constraint" in str(exc).lower() or type(exc).__name__ == "IntegrityError":'): 1,
        ('Salvage._null_the_set_null_keys', 'self._raise_for_target("the keys that set NULL", exc)'): 1,
        ('Salvage._highest_referenced', 'self._raise_for_target("the highest id the orphans refer to", exc)'): 1,
        ('Salvage._undo_stand_ins', 'self._raise_for_target("a stand-in row that was not needed", exc)'): 1,
        ('Salvage._create_rest', 'raise SalvageFailed(f"index {name}", damage.failure_text(exc)) from None'): 1,
        ('Salvage._orphans', 'self._raise_for_target("the list of columns of a table with orphans", exc)'): 1,
    },
    'src/database/session.py': {
        ('_mark_wrote', 'session.info[_WROTE_FLAG] = True'): 1,
        ('_clear_wrote', 'session.info.pop(_WROTE_FLAG, None)'): 1,
        ('release_idle_connection', 'if session.info.get(_WROTE_FLAG) or session.info.get(_WRITE_GATE_SESSION_FLAG):'): 2,
        # The release's rows-changed baseline and statement flag (2026-10-16): dictionaries on the session and on the DBAPI connection's
        # ``info``, holding an integer and a boolean. None is a log call and none carries text.
        ('_note_rows_changed_at_begin', 'baseline = session.info.setdefault(_CHANGES_BASELINE, {})'): 1,
        ('_note_connection_transaction_start', 'info = conn.info'): 1,
        ('_note_rows_changed_at_begin', 'earlier = connection.info.get(_CONNECTION_BEGAN_AT)'): 1,
        ('_note_statement_that_is_not_a_read', 'conn.info[_NON_READ_STATEMENT] = True'): 1,
        ('_clear_wrote', 'session.info.pop(_CHANGES_BASELINE, None)'): 1,
        ('release_idle_connection', 'if connection.info.get(_NON_READ_STATEMENT):'): 1,
        ('release_idle_connection', 'began_at = session.info.get(_CHANGES_BASELINE) or {}'): 1,
        # Row 1579: the pool's record of a connection holds which file it was opened on (two integers) and that it was used once.
        ('_note_store_file', 'connection_record.info[STORE_FILE] = getattr(_OPENED, "file", None)'): 1,
        ('_replace_the_connection_that_made_the_file', 'info = connection_record.info'): 1,
    },
    'src/database/verify.py': {
        ('classify_error', 'found = damage.corruption_of(exc)'): 1,
        ('classify_error', 'driver = damage.driver_error(exc) or exc'): 2,
        ('is_generic_error', 'if damage.corruption_of(exc) is not None:'): 1,
        ('is_generic_error', 'driver = damage.driver_error(exc)'): 1,
        ('_error_of', 'out: dict[str, Any] = {"error": classify_error(exc)}'): 1,
        ('_error_of', 'if out["error"][0] == VERDICT_UNCHECKED and is_generic_error(exc):'): 1,
        ('inspect_file', 'return _error_of(exc)'): 2,
        ('_read_table', 'verdict, reason = classify_error(exc)'): 1,
        ('_read_table', 'elif verdict == VERDICT_UNCHECKED and is_generic_error(exc):'): 1,
        ('_page_pass', 'verdict, reason = classify_error(exc)'): 1,
        ('_tag_pass', 'verdict, reason = classify_error(exc)'): 1,
    },
    'src/database/write.py': {
        ('_exc_chain', 'stack: list[BaseException | None] = [exc]'): 1,
        ('is_locked_error', 'for e in _exc_chain(exc):'): 1,
        ('is_integrity_error', 'return any(isinstance(e, types) for e in _exc_chain(exc))'): 1,
        ('run_write_with_retry', 'last_exc = exc'): 1,
    },
    'src/database/writer.py': {
        ('release_if_held', 'if session.info.pop(_SESSION_FLAG, False):'): 1,
        ('_take_for_session', 'if session.info.get(_SESSION_FLAG):'): 1,
        ('_take_for_session', 'session.info[_SESSION_FLAG] = True'): 1,
        ('_take_for_session', 'session.info.pop(_SESSION_FLAG, None)'): 1,
        ('hold_write_window', 'if not session.info.get(_SESSION_FLAG):'): 1,
        ('_on_before_flush', 'if not session.info.get(_SESSION_FLAG):'): 1,
        ('_on_orm_execute', 'if not session.info.get(_SESSION_FLAG):'): 1,
        ('_on_after_transaction_end', 'if transaction.parent is None and session.info.pop(_SESSION_FLAG, False):'): 1,
    },
}
CLASSIFIED.update(_DATABASE_CLASSIFIED)
#: ``pool_watch``/``writer`` import ``traceback`` to print a stack of frames (the current thread's own), not an exception.
_DATABASE_NOT_RECORDS: dict[str, dict[str, int]] = {
    'src/database/pool_watch.py': {'the traceback module is imported': 2},
    'src/database/writer.py': {'the traceback module is imported': 1},
}
NOT_RECORDS.update(_DATABASE_NOT_RECORDS)
_MONITORING_CLASSIFIED: dict[str, dict[tuple[str, str], int]] = {
    'src/monitoring/live_ai.py': {  # _failed keeps one of the module's fixed sentences, chosen from the exception's class and its own marker words
        ('measured.around.timed', '_failed(failure)'): 1,
    },
    'src/monitoring/preflight.py': {  # RobotsUnavailable.cause is one of three fixed tokens the fetcher sets (OPEN_QUEUE C1); no words read
        ('_check_one', 'refused = isinstance(exc, RobotsUnavailable) and exc.cause == "refused"'): 1,
    },
    'src/monitoring/boots.py': {  # _error_text is record_text (a driver by class, the paths tokenised, then cut)
        ('diagnostics_member', 'return {"error": _error_text(exc)}'): 1,
    },
    'src/monitoring/diagnostics_runs.py': {  # exc_line is record_text; tidy_error scrubs the whole text and cuts last (a driver by class only); a non-exception error is a string already written
        ('tidy_error', 'text = exc_line(error) if isinstance(error, BaseException) else str(error)'): 2,
        ('end_run', 'if error:'): 1,
        ('end_run', 'rec["error"] = tidy_error(error)'): 1,
        ('_append', '_LOG.debug("diagnostics runs: could not write the record: %s", tidy_error(err))'): 1,
        ('diagnostics_member', '"reason": tidy_error(exc_line(exc), MEMBER_REASON_CHARS),'): 1,
    },
    'src/monitoring/engine_text.py': {  # is_pool_timeout walks the chain by CLASS and returns a bool: no text of any link is read
        ('is_pool_timeout', 'link: BaseException | None = exc'): 1,
    },
    'src/monitoring/exit_evidence.py': {  # tidy_error (record_text underneath); the fatal trace is record_traceback
        ('arm_crash_trace', 'reason = tidy_error(exc, _ARM_REASON_CHARS)'): 1,
        ('note_fatal_exception', '_LOG.debug("could not record the fatal exception: %s", tidy_error(err))'): 1,
    },
    'src/monitoring/forensics.py': {  # _why/_why-like helpers go through tidy_error (record_text underneath)
        ('_why', 'return tidy_error(exc, _REASON_CHARS)  # an exception is written by ``exc_line``, which never raises'): 1,
        ('previous_session_report', 'out["earlier_unclean_ends"] = {"available": False, "reason": _why(exc)}'): 1,
        ('_exit_evidence_report', 'out["unavailable"] = _why(exc)'): 1,
    },
    'src/monitoring/integrity.py': {  # _budget_spent is a bool classifier (statement deadline expired and "interrupt" in the text); the text goes nowhere
        ('_budget_spent', 'return deadline_expired(session) and "interrupt" in str(exc).lower()'): 1,
        ('_scalar', 'if _budget_spent(session, exc):'): 1,
        ('corpus_integrity', 'if _budget_spent(session, exc):'): 1,
        # the range and table scans keep the exception OBJECT only to re-raise it after saving their place (the enclosing deadline types it);
        # no text of it is read, and _budget_spent is the same bool classifier
        ('_range_scan', 'interrupted = exc'): 1,
        ('_fk_scan', 'if _budget_spent(session, exc):'): 2,
        ('_fk_scan', 'interrupted = exc'): 1,
    },
    'src/monitoring/keyword_write_cost.py': {  # engine_text is record_text (a driver by class only): _cut_reason's text is composed by it
        ('keyword_write_cost', 'cut = _cut_reason(exc)'): 1,
    },
    'src/monitoring/machine_record.py': {  # _unavailable writes the class name and nothing else
        ('_build', 'out["app_version"] = _unavailable(exc)'): 1,
        ('_build', 'out["code"] = _unavailable(exc)'): 1,
        ('_process', 'out["started_at"] = _unavailable(exc)'): 1,
        ('_sqlcipher_version', 'return _unavailable(exc)'): 1,
        ('_libc', 'return _unavailable(exc)'): 1,
        ('_memory', 'out["reading_vs_now"] = _unavailable(exc)'): 1,
        ('_memory', 'out["available_now_mb"] = _unavailable(exc)'): 1,
        ('_allocator', 'return _unavailable(exc)'): 1,
        ('_environment', 'return _unavailable(exc)'): 1,
        ('_pragma_text', 'return _unavailable(exc)'): 1,  # R470 D4: one SQLCipher build pragma, its failure by class
        ('_sqlcipher_build', 'return {n: _unavailable(exc) for n in names}'): 1,  # the throwaway connection would not open
        ('_sqlcipher_build', 'return {n: _unavailable(exc) for n in names}  # fails closed: nothing is read through a connection the key was refused on'): 1,
    },
    'src/monitoring/page_reading.py': {  # failure_label: the class and the errno name, never the message or the path (src/database/damage.py)
        ('_error', 'return failure_label(exc)'): 1,
        ('_wal_state', 'return None, _error(exc)'): 1,
        ('read_header', 'out["error"] = _error(exc)'): 1,
        ('from_connection', 'out["error"] = _error(exc)'): 1,
    },
    'src/monitoring/p0_validation.py': {  # _exception_text is record_text with the passphrase handed in
        ('_check_backup', 'verr = _exception_text(exc, passphrase)'): 1,
        ('_check_backup', 'err = _exception_text(exc, passphrase)'): 1,
        ('_check_backup', '"error": _exception_text(exc, passphrase),'): 1,
        ('_check_restore', 'f"the staged restore probe did not complete: {_exception_text(exc, passphrase)}",'): 1,
    },
    'src/monitoring/recursive_loop.py': {  # _failure_text is record_text, paths tokenised before the cut
        ('recursive_loop_report', 'row["error"] = _failure_text(exc)'): 2,
    },
    'src/monitoring/release_run.py': {  # _PhaseError.status/.partial are the phase's own fields (the text is record_text above); _is_pool_timeout is a classifier
        ('_run_phase', 'ph = run.end(exc.status if exc.status in PHASE_STATUSES else "error", why[:400], result=exc.partial)'): 3,
        ('_retrying', 'if delay is None or not _is_pool_timeout(exc) or ctx.stopping:'): 1,
    },
    'src/monitoring/release_run_fresh_restore.py': {  # _error_text is record_text with the passphrase handed in
        ('main', 'result["error"] = _error_text(exc, passphrase)'): 1,
    },
    'src/monitoring/storage.py': {  # failure_text is the damage lane's class-only label (never a part of the driver's message)
        ('storage_composition', 'out["reason"] = f"sqlite_master unreadable: {failure_text(exc)}"'): 1,
        ('storage_composition', 'f"page walk failed, a damaged page being one possible cause): {failure_text(exc)}"'): 1,
    },
    'src/monitoring/storage_events.py': {  # _label is the class and the errno NAME only; the "error" field is a label made by the caller (type(exc).__name__)
        ('_label', 'code = exc.errno if isinstance(exc, OSError) else None'): 1,
        ('_internal_failure', '_LAST_INTERNAL_FAILURE = f"{what}: {_label(exc)}"'): 1,
        ('note_checkpoint', '"error": error,'): 1,
        ('_flusher', '_internal_failure("the writer thread ended", exc)'): 1,
        ('flush', '_internal_failure("flush", exc)'): 1,
        ('record', '_internal_failure("record", exc)'): 1,
        ('update', '_internal_failure("update", exc)'): 1,
        ('end', '_internal_failure("end", exc)'): 1,
        ('run_started', '_internal_failure("run_started", exc)'): 1,
        ('run_facts', '_internal_failure("run_facts", exc)'): 1,
        ('run_settleable', '_internal_failure("run_settleable", exc)'): 1,  # row 824: the class label only, as the rows above
        ('run_settled', '_internal_failure("run_settled", exc)'): 1,
        ('free_bytes_of', '_internal_failure("free_bytes_of", exc)'): 1,
        ('run_ended', '_internal_failure("run_ended", exc)'): 1,
        ('run_refused', '_internal_failure("run_refused", exc)'): 1,
        ('note_checkpoint', '_internal_failure("note_checkpoint", exc)'): 1,
        ('note_open', '_internal_failure("note_open", exc)'): 1,
        ('note_pool_timeout', '_internal_failure("note_pool_timeout", exc)'): 1,
        ('diagnostics_member', 'return {"error": _label(exc)}'): 1,
        ('_read_file', 'return {}, None, f"unreadable ({_label(exc)})", True'): 1,
        ('_read_file', 'last = f"unreadable ({_label(exc)})"'): 1,
        ('_read_file', 'return {}, None, f"unreadable ({_label(exc)})", False'): 1,
        ('_read_file', 'how = "unreadable (not this journal)" if isinstance(exc, ValueError) else f"unreadable ({_label(exc)})"'): 1,
        ('_write', '_LAST_WRITE_FAILURE = _label(exc)'): 1,
        ('_flusher_loop', '_internal_failure("flusher", exc)'): 1,
    },
    'src/monitoring/ui_walk_playwright.py': {  # the import error is raised again as the cause of a refusal and never written to a record
        ('<module>', '_IMPORT_ERROR: Exception | None = _exc'): 1,
    },
    'src/monitoring/vitals_history.py': {  # _reason is the class plus an OSError's strerror (an OS word, never a driver's); _debug_failure goes through log_failure; _note_error stores only _reason
        ('_reason', 'if isinstance(exc, OSError) and exc.strerror:'): 1,
        ('_reason', 'reason += f": {exc.strerror}"'): 1,
        ('_note_error', '_ERRORS[f"last_{what}_error"] = {"at": _iso(time.time()), "error": _reason(exc)}'): 1,
        ('_slow_readings', '_debug_failure("vitals history: the data folder could not be read", err)'): 1,
        ('tick', '_note_error("tick", exc)'): 1,
        ('tick', '_debug_failure("vitals history tick failed", exc)'): 1,
        ('flush', '_debug_failure("vitals history flush failed", err)'): 1,
        ('diagnostics_member', 'return {"available": False, "error": _reason(exc)}'): 1,
        ('start', '_debug_failure("vitals history: could not read the previous file", err)'): 1,
        ('flush', '_note_error("flush", exc)'): 1,
    },
}
_MONITORING_NOT_RECORDS: dict[str, dict[str, int]] = {
    'src/monitoring/activity_ledger.py': {
        'getattr reaches name, a way round the scan of the log calls': 2,
    },
    # the traceback as raised is read at one line for two booleans (locked, interrupted) and never stored; the stored tail is record_traceback's
    'src/monitoring/errorlog.py': {
        'the traceback module is imported': 1,
        'format_exception() writes the traceback': 1,
        'sys.exc_info() reads the exception being handled': 5,
        'getattr reaches TRACEBACK_ATTRIBUTE, a way round the scan of the log calls': 1,
    },
    'src/monitoring/llm_bench.py': {
        'getattr reaches field, a way round the scan of the log calls': 1,
    },
    'src/monitoring/recursive_loop.py': {
        'getattr reaches fn_name, a way round the scan of the log calls': 1,
    },
    'src/monitoring/session_hwm.py': {
        'getattr reaches name, a way round the scan of the log calls': 1,
    },
    'src/monitoring/slowquery.py': {
        'conn.info is kept as a name, a log call the scan cannot read': 2,
    },
    'src/monitoring/ui_walk.py': {
        'r.error is kept as a name, a log call the scan cannot read': 1,
    },
    'src/monitoring/windows_locks.py': {
        'proc.info is kept as a name, a log call the scan cannot read': 2,
    },
}

#: ``src/api`` (R140). Every ``detail`` and every response or record field that carries a caught exception's text goes through
#: ``http_detail`` / ``record_text`` (the per-link rule: a database driver's error, or a wrapper that quotes one, is its class only; every
#: other exception keeps its words with the held passphrases taken out). What is left, line by line and counted: attributes of OUR OWN
#: typed refusals (``exc.status``, ``exc.state``, ``exc.report``, ``exc.i18n``/``vars``: fixed words the code wrote), callbacks that hand the
#: exception to the route's own response builder (read in that route's module), an exception stored to be re-raised on another thread, the
#: errno-only classifiers (``no_room_refusal``, ``strerror``), ``isinstance`` and ``__cause__`` type reads, the frontend-error REPORT body
#: (``err`` is a request model, not an exception; ``note_frontend_error`` scrubs it), ``_unreadable`` (logs through ``log_failure`` and
#: answers a fixed dict) and the unhandled-exception handler's non-driver branch (its own withheld sentence, pinned by
#: ``test_global_exception_handler_scrub``).
_API_CLASSIFIED: dict[str, dict[tuple[str, str], int]] = {
    'src/api/backup_v2.py': {
        ('_alt_call', 'raise HTTPException(status_code=exc.status, detail=http_detail(exc))'): 1,
    },
    'src/api/boot_sequence.py': {
        ('_timed', 'state = skipped.state'): 1,
    },
    'src/api/bulletin.py': {
        ('_scope_mismatch_detail', 'return {"reason": http_detail(exc), **exc.state}'): 1,
        ('narrate_edition', 'raise HTTPException(status_code=409, detail=_scope_mismatch_detail(exc))'): 1,
    },
    'src/api/database.py': {
        ('vacuum', 'raise HTTPException(status_code=507, detail=exc.report["detail"])'): 1,
    },
    'src/api/diagnostics/bundle.py': {
        ('_all_diagnostics_worker', 'error=_diag_runs.exc_line(exc),'): 1,
        ('all_diagnostics_volumes', 'if no_room_refusal(exc, "splitting the archive") is None:'): 1,
        ('all_diagnostics_volumes', 'f"written ({exc.strerror or type(exc).__name__}). The earlier set of files, if there "'): 1,
        ('_run_nondb_member_bounded._run', 'box["error"] = exc'): 1,
        ('_merged_member', 'cause = exc.__cause__ if isinstance(exc, HTTPException) else None'): 1,
        ('_write_all_diagnostics_zip', 'cause = exc.__cause__ if isinstance(exc, HTTPException) else None'): 1,
    },
    'src/api/diagnostics/keywords.py': {
        ('_keyword_parts', 'refusal = no_room_refusal(exc, "listing the parts")'): 1,
        ('keyword_log', 'raise HTTPException(status_code=exc.status, detail=http_detail(exc))'): 1,
    },
    'src/api/diagnostics/qualification_merge.py': {
        ('source_qualification_merge', 'return refuse(exc.i18n, **exc.vars)'): 2,
    },
    'src/api/diagnostics/system.py': {
        ('report_frontend_error', 'err.kind,'): 1,
        ('report_frontend_error', 'err.message,'): 1,
        ('report_frontend_error', 'source=err.source,'): 1,
        ('report_frontend_error', 'endpoint=err.endpoint,'): 1,
        ('report_frontend_error', 'lineno=err.lineno,'): 1,
        ('report_frontend_error', 'ui_lang=err.ui_lang,'): 1,
    },
    'src/api/heavy.py': {
        ('run_heavy', 'fl.error = exc'): 1,
        ('guarded_read', 'return on_timeout(exc)'): 1,
        ('guarded_read', 'return on_busy(exc)'): 1,
        ('run_heavy', 'if fl.error is not None:'): 1,
        ('run_heavy', 'raise fl.error'): 1,
    },
    'src/api/insights.py': {
        ('_deadlined', 'return on_timeout(exc)'): 1,
        ('_deadlined', 'return on_busy(exc)'): 1,
    },
    'src/api/llm.py': {
        ('prepare_bulk_run._stream', 'if isinstance(res.error, LLMUnavailable):'): 1,
        ('prepare_bulk_run._stream', 'assert res.error is not None  # a not-ok result always carries its error'): 1,
        ('prepare_bulk_run._stream', '"error": http_detail(res.error, limit=200)})'): 1,
        ('prepare_bulk_run._stream', '"aborted": True, "reason": http_detail(res.error, limit=200)})'): 1,
    },
    'src/api/main.py': {
        # the 422 handler reads a validation error's type, loc and msg (the msg through ``scrubbed``) and drops ``input``/``ctx``, the
        # two keys that carried the request body; the exception itself is stored and logged nowhere
        ('request_validation_error_handler', 'for item in exc.errors()'): 1,
        ('rate_limit_exceeded_handler', 'retry_after = getattr(exc, "retry_after", None)'): 1,
        ('rate_limit_exceeded_handler', 'limit = getattr(exc, "limit", None)'): 1,
        ('unhandled_exception_handler', 'f"internal error: {exc}",'): 1,
        ('monitor_requests', 'raise e'): 1,
        ('_serve', 'note_fatal_exception(exc)'): 1,
    },
    'src/api/osm_lane.py': {
        ('osm_view', 'return view(w, s, e, n)'): 1,
        # the same east bound, handed to the street layer (row 175)
        ('osm_view', 'return streets(w, s, e, n)'): 1,
    },
    'src/api/startup_status.py': {
        ('set_startup', '_state["error"] = error'): 1,
    },
    'src/api/wiki_lane.py': {
        ('_read_status', 'return _unreadable("status", exc)'): 1,
        ('lane_analytics', 'return _unreadable("analytics", exc)'): 1,
        ('lane_divergence', 'return _unreadable("divergence", exc)'): 1,
        ('lane_attention', 'return _unreadable("attention", exc)'): 1,
        ('lane_counters_route', 'return _unreadable("counters", exc)'): 1,
        ('lane_places', 'return _unreadable("places", exc)'): 1,
        ('lane_located_addresses', 'return _unreadable("located-addresses", exc)'): 1,
        ('lane_sections', 'return _unreadable("sections", exc)'): 1,
        ('lane_changes', 'return _unreadable("changes", exc)'): 1,
        ('lane_revision_diff', 'return _unreadable("revision", exc)'): 1,
    },
}
_API_NOT_RECORDS: dict[str, dict[str, int]] = {
    'src/api/diagnostics_slots.py': {'getattr reaches function, a way round the scan of the log calls': 1},  # a module's function name
    'src/api/main.py': {
        'getattr reaches name, a way round the scan of the log calls': 1,  # a signal's name
        # row 509: ``_is_interrupt(exc)`` walks the exception's ``orig``/``__cause__``/``__context__`` chain for SQLite's interrupt
        # CODE (9) to tell a superseded count from a real failure, which is raised again; it reads no text, stores and logs nothing.
        # Row 1025 (R1020): ``_unhandled_exception_no_store`` hands the exception unchanged to ``unhandled_exception_handler``
        # (which scrubs it) and only adds the no-store header to the answer that handler made
        "the caught exception 'exc' is used outside a scrubbing call": 3,
    },
    'src/api/search_filters.py': {'getattr reaches name, a way round the scan of the log calls': 1},  # a model field name
    'src/api/source_io.py': {'getattr reaches sort_key, a way round the scan of the log calls': 1},  # a model column name
}
CLASSIFIED.update(_API_CLASSIFIED)
NOT_RECORDS.update(_API_NOT_RECORDS)
CLASSIFIED.update(_MONITORING_CLASSIFIED)
NOT_RECORDS.update(_MONITORING_NOT_RECORDS)



#: ``raise HTTPException(...) from exc`` in ``src/api`` (R140): the chain rides the HTTPException the route answers with, and nothing logs
#: an HTTPException's chain (Starlette answers it; ``unhandled_exception_handler`` is for the exceptions that are NOT HTTPExceptions);
#: the exc_info sinks are read by ``test_exception_sinks_scrub``. The ``from`` is taken off the scanned source, line for line, so every
#: OTHER use of the exception on the raise (its detail) is still read.
_RAISE_FROM = re.compile(r"(?<=[)\w\]\"]) from (?:exc|e|err|ex|None)[ \t]*$", re.M)


def _api_chain_taken_off(rel: str, source: str) -> str:
    return _RAISE_FROM.sub("", source) if (rel.startswith("src/api/") or rel in _S5_MODULES) else source


#: Outside ``src/api`` a ``raise`` inside an ``except`` that chains the caught exception (``from exc``, or implicitly with no ``from``) hands
#: an ORDINARY exception's chain to whoever logs the new one (through ``record_traceback``, which reads every link), so the reading above
#: does not follow it. Instead the sites are COUNTED per module, an HTTPException raise among them: a new one fails here until its cause
#: has been read and the count raised, so a wrapper raised from a driver's error cannot arrive unseen. ``from None`` chains nothing.
_S5_CHAINED_RAISES: dict[str, int] = {
    "src/ai_layer/bench_batch.py": 2,
    "src/ai_layer/source_tags_job.py": 1,
    "src/ai_layer/triage_job.py": 1,
    "src/analytics/ir_eval.py": 3,
    "src/analytics/keyword_log_export.py": 3,
    "src/analytics/keyword_log_scan.py": 2,
    "src/analytics/watches.py": 1,
    "src/catalog/discover.py": 1,
    "src/catalog/qualification_integrity.py": 1,
    "src/catalog/qualification_merge.py": 13,
    "src/config/app_settings.py": 3,
    "src/custody/anchor.py": 2,
    "src/law/adapters/clml.py": 3,
    "src/law/adapters/gii.py": 4,  # row 186: unreadable zip, unreadable member, unsafe xml, malformed xml -> AdapterRefusal (detail via record_text or the class name)
    "src/llm/ollama.py": 11,  # +1 R671: _require_local_model wraps an unreadable /api/tags exactly as list_installed does (record_text)
    "src/llm/vllm_client.py": 7,  # +2 R688: server_kind chains the connection error when the server does not answer its /api/tags or /v1/models read
    # src/llm/vllm_lifecycle.py: 0 -- its one site (pip's unpack directory) now raises a fixed phrase "from None" and logs the detail
    "src/reporting/evidence_scope.py": 6,  # row 1135: the query refusal moved from src/api/reporting.py; row 1214: the field-only parse refusal; row 1223: the filtered read's query refusal (all through search_query_http_error, row 1198; detail via http_detail); row 1179: three deadline refusals (_scope_deadline_refusal: a fixed sentence, or an unchained MemoryShort copy through http_detail)
    "src/reporting/signed_read.py": 1,  # row 1525: the read limit's refusal (_scope_deadline_refusal, as above)
    "src/safety/crypto.py": 4,
    "src/safety/settings.py": 1,
    "src/services/duckduckgo.py": 1,
    "src/stats/fdr.py": 1,
    "src/stats/fetch.py": 1,
    "src/utils/compression.py": 2,
    "src/verification/metadata.py": 2,  # + DecompressionBombError: Pillow names pixel counts only
    "src/versioned/budget.py": 2,
}


def _chained_raises(source: str) -> int:
    seen = set()
    for handler in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ExceptHandler)):
        for r in ast.walk(handler):
            if isinstance(r, ast.Raise) and r.exc is not None and not (isinstance(r.cause, ast.Constant) and r.cause.value is None):
                seen.add(id(r))
    return len(seen)


def test_a_raise_that_chains_an_ordinary_exception_is_counted_not_skipped():
    found = {rel: n for rel in sorted(_S5_MODULES) if (n := _chained_raises((ROOT / rel).read_text(encoding="utf-8")))}
    assert found == _S5_CHAINED_RAISES
    assert _chained_raises("try:\n    pass\nexcept A as e:\n    raise B('x')\n") == 1, "an implicit chain is counted"
    assert _chained_raises("try:\n    pass\nexcept A as e:\n    raise HTTPException(400) from e\n") == 1, "an HTTPException is counted"
    assert _chained_raises("try:\n    pass\nexcept A as e:\n    raise B('x') from None\n") == 0


def _found(rel: str, source: str) -> list[str]:
    source = _api_chain_taken_off(rel, source)
    table = {k: v for k, v in KEPT.get(rel, {}).items() if v}
    lines = source.splitlines()
    tree = ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    nodes_by_line = {}
    for n in ast.walk(tree):
        if hasattr(n, 'lineno'):
            nodes_by_line.setdefault(n.lineno, n)
    allowed = dict(CLASSIFIED.get(rel, {}))
    out = []
    seen: dict[str, int] = {}
    for finding in _leaks(source, only_scrubbing=CALLS, words_kept=table or None, params=True):
        line, _, message = finding.partition(": ")
        if line.isdigit():
            key = (_enclosing_function(nodes_by_line[int(line)], parent) if int(line) in nodes_by_line else "", lines[int(line) - 1].strip())
            if allowed.get(key, 0) > 0:
                allowed[key] -= 1
                continue
        if message in NOT_RECORDS.get(rel, {}):
            seen[message] = seen.get(message, 0) + 1
            if seen[message] <= NOT_RECORDS[rel][message]:
                continue
        out.append(finding)
    out += [f"0: {m!r} expected {n} time(s), found {seen.get(m, 0)}" for m, n in NOT_RECORDS.get(rel, {}).items() if seen.get(m, 0) < n]
    out += [f"0: classifier line {k!r} expected but not found ({n} left)" for k, n in allowed.items() if n > 0]
    return out


@pytest.mark.parametrize("rel", MODULES)
def test_a_stored_or_served_record_names_the_class_and_not_the_words(rel):
    found = _found(rel, (ROOT / rel).read_text(encoding="utf-8"))
    assert found == [], f"{rel}: {found}"


def test_the_sweep_reads_the_whole_scheduler_and_wiki_trees():
    on_disk = {p.relative_to(ROOT).as_posix() for entry in ("src/scheduler", "src/wiki") for p in (ROOT / entry).rglob("*.py")}
    assert on_disk <= set(MODULES)
    assert len(on_disk) >= 20, "the directory glob found no module: the test would pass over nothing"


def test_every_module_under_src_is_read_by_the_records_guard():
    """No file of ``src/`` sits outside the guard's tables: a new module in ANY package, or a whole new package, is read from its first
    commit. ``secret_scrub.py`` is the only file left out, by name."""
    on_disk = {p.relative_to(ROOT).as_posix() for p in (ROOT / "src").rglob("*.py")}
    assert on_disk - set(MODULES) == {"src/monitoring/secret_scrub.py"}, sorted(on_disk - set(MODULES))
    assert len(on_disk) >= 300, "the glob found almost nothing: the test would pass over nothing"


def test_a_planted_package_and_a_planted_module_are_read(tmp_path):
    """The proof the guard above can fail: a package that exists nowhere in the tables, and a module added to a package the first slices
    named, both come out of the collector; a file the collector must leave out does not."""
    for rel in ("src/zzplanted/__init__.py", "src/zzplanted/deep/inner.py", "src/api/zz_new_route.py", "src/scheduler/zz_new.py",
                "src/monitoring/zz_new.py", "src/topmodule.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("", encoding="utf-8")
    (tmp_path / "src/monitoring/secret_scrub.py").write_text("", encoding="utf-8")
    (tmp_path / "src/static").mkdir()
    (tmp_path / "src/static/readme.txt").write_text("", encoding="utf-8")
    found = set(_collect_modules(tmp_path))
    assert {"src/zzplanted/__init__.py", "src/zzplanted/deep/inner.py", "src/api/zz_new_route.py", "src/scheduler/zz_new.py",
            "src/monitoring/zz_new.py", "src/topmodule.py"} <= found
    assert "src/monitoring/secret_scrub.py" not in found


_HANDLER = "def f():\n    try:\n        pass\n    except Exception as exc:\n        {body}\n"


@pytest.mark.parametrize(
    "body",
    [
        "return {'reason': str(exc)}",
        "report.errors.append(str(exc))",
        "self._note('x', str(exc))",
        "msg = f'failed: {exc}'",
        "msg = f'{exc!s}'",
        "return repr(exc)",
        "return f'{type(exc).__name__}: {exc}'",
        "return '{}'.format(exc)",
        "return exception_text(exc)",
        "return {'e': exc}",
        "return str(getattr(exc, 'orig', exc))",
        "return exc.args[0]",
    ],
)
def test_the_strict_reading_flags_each_spelling_a_record_must_not_carry(body):
    assert _leaks(_HANDLER.format(body=body), only_scrubbing=CALLS), body


@pytest.mark.parametrize(
    "body",
    ["log_failure(_LOG, 'x', exc)", "return {'error': type(exc).__name__}", "return isinstance(exc, OSError)"],
)
def test_the_strict_reading_passes_the_class_and_the_log_failure_line(body):
    assert _leaks(_HANDLER.format(body=body), only_scrubbing=CALLS) == [], body


def test_a_chain_on_an_api_raise_is_not_a_use_but_its_detail_still_is():
    chained = "def f():\n    try:\n        g()\n    except Exception as exc:\n        raise HTTPException(status_code=400, detail=http_detail(exc)) from exc\n"
    assert _found("src/api/x.py", chained) == []
    leaking = chained.replace("http_detail(exc)", "str(exc)")
    assert _found("src/api/x.py", leaking), "the detail built from the exception is still reported"
    assert _found("src/backup/x.py", chained), "outside src/api the chain is still read as a use"


_API_RAISE = "def f():\n    try:\n        g()\n    except Exception as exc:\n        raise HTTPException(status_code=400, detail={detail}) from exc\n"


@pytest.mark.parametrize(
    "detail",
    [
        "str(exc)",
        'f"could not: {exc}"',
        'f"could not: {exc!r}"',
        '"could not: " + str(exc)',
        '"could not: %s" % exc',
        '"could not: {}".format(exc)',
        "repr(exc)",
        "str(exc)[:300]",
        "exc.args[0]",
        'f"{type(exc).__name__}: {exc}"',
        '{"reason": str(exc)}',
        "exception_text(exc, typed=False)",
    ],
)
def test_an_api_detail_built_from_an_exception_outside_the_helper_is_reported(detail):
    """R140's guard, with its negative controls: every spelling of an exception's text in a ``detail`` is a finding in ``src/api``."""
    assert _found("src/api/x.py", _API_RAISE.format(detail=detail)), detail


@pytest.mark.parametrize("detail", ["http_detail(exc)", 'http_detail(exc, "could not: ")', "http_detail(exc, limit=300)", '"a fixed sentence"'])
def test_an_api_detail_through_the_helper_or_fixed_is_not_a_finding(detail):
    assert _found("src/api/x.py", _API_RAISE.format(detail=detail)) == [], detail


def test_the_sweep_reads_every_module_of_src_api():
    read = {m for m in MODULES if m.startswith("src/api/")}
    on_disk = {p.relative_to(ROOT).as_posix() for p in (ROOT / "src/api").rglob("*.py")}
    assert on_disk <= read, sorted(on_disk - read)


# --- slice 5: the rest of src/ ----------------------------------------------------------------------------------------------------
# Every OTHER package is read like the ones above (a stored or served text from a caught exception is record_text's, or a line below with its reason).
_S5_CLASSIFIED: dict[str, dict[tuple[str, str], int]] = {
    'src/reporting/evidence_scope.py': {
        # row 1179: a MemoryShort's message is the app's own text (the reason and the memory figures, no query, no SQL);
        # it is copied into a new, unchained MemoryShort so the driver's interrupt chained under the original is dropped,
        # and the copy still goes through http_detail (tests/test_evidence_scope_deadline_row1179.py pins the words)
        ('_scope_deadline_refusal', 'return HTTPException(status_code=503, detail=http_detail(MemoryShort(f"{exc}. Nothing was written.")))'): 1,
    },
    'src/ai_layer/source_tags_job.py': {
        # outage_detail reads an exception through record_text (llm/backend.py); pinned by tests/test_outage_detail_scrub.py
        ('run_progressive_source_tags_job', 'f"{outage_detail(_why, exc, recovery=_fix)} — retrying in "'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('run_progressive_source_tags_job', 'if is_context_overflow(exc) and working_batch > 1:'): 1,
    },
    'src/ai_layer/triage_job.py': {
        # outage_detail reads an exception through record_text (llm/backend.py); pinned by tests/test_outage_detail_scrub.py
        ('run_progressive_triage_job', 'f"{outage_detail(_why, exc, recovery=_fix)} — retrying in "'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('run_progressive_triage_job', 'if is_context_overflow(exc) and working_batch > 1:'): 1,
    },
    'src/analytics/columnar.py': {
        # R160: read for ONE fixed phrase to CLASSIFY DuckDB's FATAL allocation error as the memory wall; the text goes nowhere
        # (the class is raised as an empty _EngineWall / BuildDeclined `from None`, and the stop names the class only)
        ('_bulk_insert', 'if type(exc).__name__ == _ALLOCATION_FATAL_CLASS and _ALLOCATION_FATAL_PHRASE in str(exc):'): 1,
        ('build_keyword_daily', 'if type(exc).__name__ == _ALLOCATION_FATAL_CLASS and _ALLOCATION_FATAL_PHRASE in str(exc):'): 1,
        # R160 follow-on: the same ONE phrase, read once in each serve handler to tell the memory wall from any other fatal; only a
        # word ("allocation" / "other") leaves the handler, and the canary keeps only an outcome word and the class name
        ('windowed_term_counts', '_ALLOCATION_FATAL_PHRASE in str(exc))), con)'): 1,
        ('windowed_top_terms_raw', '_ALLOCATION_FATAL_PHRASE in str(exc))), con)'): 1,
        ('serve_canary', 'out["outcome"] = "out-of-memory" if _ALLOCATION_FATAL_PHRASE in str(exc) else "fatal"'): 1,
        ('_checkpoint', 'out["outcome"] = "out-of-memory" if _ALLOCATION_FATAL_PHRASE in str(exc) else "fatal"'): 1,
    },
    'src/analytics/equivalence.py': {
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('QueryExpander.cap_facts', 'rec = self._capped.get(e.normalized)'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('QueryExpander.searched_siblings', 'rec = self._capped.get(e.normalized)'): 1,
    },
    'src/analytics/keyword_log_export.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('ZipJob.write', 'refusal = no_room_refusal(exc, "writing the archive")'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('ZipJob.write_parts', 'refusal = no_room_refusal(exc, "writing the parts")'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('finish_parts', 'refusal = no_room_refusal(exc, "writing the parts") if isinstance(exc, OSError) else None'): 1,
    },
    'src/analytics/keyword_log_scan.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('_refuse_when_the_disk_is_full', 'getattr(exc, "sqlite_errorcode", None) == _SQLITE_IOERR_WRITE'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('_refuse_when_the_disk_is_full', 'refusal = no_room_refusal(OSError(code, str(exc)), "ranking keywords")'): 1,
        # read for a keyword to CLASSIFY the failure; the text goes nowhere
        ('_refuse_when_the_disk_is_full', 'said = str(exc).lower()'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('no_room_refusal', 'code = getattr(exc, "errno", None)'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('scratch_file', 'refusal = no_room_refusal(exc, "creating its scratch file")'): 1,
    },
    'src/analytics/rollup_serve.py': {
        # the module's own stop signal: a reason word and a detail dict it wrote itself, no engine text
        ('_build_inmemory_and_swap', 'skip = {"reason": stop.reason, "at": time.time(), **stop.detail}'): 2,
    },
    'src/analytics/store.py': {
        # _skip_error writes engine_text (record_text); its body is pinned by tests/test_engine_text.py (the helper check)
        ('maybe_cleanup_keywords', 'tally["entity_status"] = _skip_error(exc)'): 1,
        # _skip_error writes engine_text (record_text); its body is pinned by tests/test_engine_text.py (the helper check)
        ('maybe_cleanup_keywords', 'tally["language"] = _skip_error(exc)'): 1,
        # _skip_error writes engine_text (record_text); its body is pinned by tests/test_engine_text.py (the helper check)
        ('maybe_cleanup_keywords', 'tally["prune"] = _skip_error(exc)'): 2,
    },
    'src/analytics/watches.py': {
        # the ValueError's detail is the HTTPException detail of the filter parser, or record_text's own output (search_filters does not use http_detail)
        ('_filters_blob', 'raise ValueError(getattr(exc, "detail", None) or record_text(exc))'): 1,
    },
    'src/catalog/qualification_merge.py': {
        # hands the JSON error to the YAML reader, which records it through record_text(json_exc) and chains only the YAML error
        ('rows_from_export_bytes', 'return _rows_from_export_yaml(text, origin, json_exc)'): 1,
    },
    'src/config/kv_store.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('_ro_only_failure', 'return type(exc).__name__ == "OperationalError" and any(w in str(exc).lower() for w in _RO_ONLY_FAILURES)'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('is_damaged', 'return isinstance(exc, ValueError) or bool(getattr(exc, "damaged", False))'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('kv_get_json_checked', 'if isinstance(exc, FileNotFoundError) or "no such table" in str(exc).lower():'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('kv_get_json_checked', 'if not _ro_only_failure(ro_exc):'): 1,
        # R788 (row 309): whether another connection holds the file, by class name and SQLite's fixed locked/busy words (a bool)
        ('kv_get_json_checked', 'held_by_other = _held_failure(exc)'): 1,
        # read for a keyword to CLASSIFY the failure; the text goes nowhere
        ('kv_get_json_strict', 'if "no such table" in str(exc).lower():'): 1,
    },
    'src/custody/pending.py': {
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('_record', '"failed_at": _now_iso(), "error": str(error or "")[:300], "found_by": found_by,'): 1,
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('note_failed', 'source_id=source_id, error=error, found_by=found_by)])'): 1,
    },
    'src/diagnostics.py': {
        # _brief is record_text's first line (src/diagnostics.py)
        ('_check_database', 'r.line(FAIL, "Database", f"reachable but query failed: {_brief(exc)}")'): 1,
    },
    'src/entities/gazetteer_build.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('fetch_wikidata', '_reraise_refusal(exc)  # ... except a refusal by the transport or the kill switch'): 1,
    },
    'src/events/catalog.py': {
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_span_for', 'end = _span_end_date(start, e["end_month"], e["end_day"])'): 2,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_span_for', 'if not (e.get("end_month") and e.get("end_day") and e.get("month") and e.get("day")):'): 4,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_span_for', 'origin, until = e.get("origin_year"), e.get("until_year")'): 2,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_span_for', 'start = date(year, int(e["month"]), int(e["day"]))'): 2,
    },
    'src/events/dedup.py': {
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_when_display', 'return e.get("next_occurrence") or _when_key(e) or "—"'): 2,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_when_key', 'if e.get("month"):'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_when_key', 'if e.get("next_occurrence"):'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_when_key', 'return e.get("cadence") or ""'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_when_key', 'return e["next_occurrence"][5:7]  # MM'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_when_key', 'return f"{int(e[\'month\']):02d}"'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('fingerprint', 'return (_norm_title(e.get("title", "")), _when_key(e), (e.get("country") or "").upper())'): 3,
    },
    'src/geo/osm_downloads.py': {
        # kept to be re-raised on the caller's side: not written
        ('OsmDownloadManager._download', 'failure = exc'): 1,
    },
    'src/hazards/ingest.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('ingest_hazard_record', 'if not is_integrity_error(exc):'): 2,
    },
    'src/jobs/background.py': {
        # kept to be re-raised on the caller's side: not written
        ('BackgroundJob._run', 'failure = exc'): 1,
        # row 264: the chain is walked for the store switch's class (isinstance only); what is kept is the fixed SWAPPING_WORDS
        ('BackgroundJob._run', 'swapping = _swapping_words(exc)'): 1,
        ('_swapping_words', 'cur: BaseException | None = exc'): 1,
    },
    'src/jobs/llm_bulk_queue.py': {
        # the status code chooses between a fixed phrase and the scrubbed detail (http_detail): the selection's words are never kept
        ('LlmBulkQueue._run', 'refusal = _start_refusal(exc.status_code, http_detail(exc, limit=200))'): 1,
    },
    'src/law/corpus.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('upsert_law_corpus_article', 'if not is_integrity_error(exc):'): 1,
    },
    'src/law/track.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('track_document', 'if not is_integrity_error(exc):'): 2,
        # R753: the move's commit race reads the same bool, nothing of its text
        ('_move_format', 'if not is_integrity_error(exc):'): 1,
        # the two batch trackers hand the caught exception to the R294 back-off, whose body is read by this same scan and uses it only
        # through record_text (the stored status) and log_failure; no text of it is made here
        ('track_watched', '_back_off_after_crash(session, doc_id, exc)'): 1,
        ('auto_track_due', '_back_off_after_crash(session, doc_id, exc)'): 1,
    },
    'src/llm/backend.py': {
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('outage_detail', 'text = str(error or "").strip()'): 1,
    },
    'src/llm/concurrency.py': {
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('run_concurrent', 'out.append(ConcurrentResult(ok=False, error=exc))'): 1,
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('run_concurrent._worker', 'out[i] = ConcurrentResult(ok=False, error=exc)'): 1,
        # a BaseException kept as the object and raised again on the caller's thread, never made into a text
        ('run_concurrent._worker', 'raised.append(exc)'): 1,
    },
    'src/llm/installer.py': {
        # failure_words returns "HTTP <status>" or the exception's class name and nothing of its text (tests/test_session_host_list.py pins it)
        ('_get_within', 'failure = failure_words(exc)'): 1,
        ('_default_get_json', 'failure = failure_words(exc)'): 1,
    },
    'src/maintenance/self_update.py': {
        # the update check: failure_words returns "HTTP <status>" or the exception's class name and nothing of its text, as the installer's does
        ('_get_json', 'failure = failure_words(exc)'): 1,
    },
    'src/llm/ollama.py': {
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('OllamaClient.generate', 'f"Ollama error for model {model!r}: {_http_error_text(exc)}"'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('OllamaClient.generate', 'if exc.response.status_code == 404:'): 1,
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('OllamaClient._pull_stream', 'raise LLMError(f"Ollama error pulling {model!r}: {_http_error_text(exc)}")'): 1,
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('OllamaClient.remove', 'if exc.response.status_code == 404:'): 1,
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('OllamaClient.remove', 'raise LLMError(f"Ollama error removing {model!r}: {_http_error_text(exc)}")'): 1,
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('_http_error_text', 'line = _status_line(exc)'): 1,
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('_http_error_text', 'reason = _http_reason(exc)'): 1,
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('_http_reason', 'raw = exc.response.text or ""'): 1,
        # _status_line: httpx's HTTPStatusError status line and URL with the explainer line cut off; no driver and no key
        ('_status_line', 'text = _raw_url_masked(str(exc), exc)'): 2,  # the text, and the exception handed over for its request's address
        # row 236: record_text's words (the scrub) with every address in them masked; the exception goes in for its request's address
        ('error_text', 'return _raw_url_masked(record_text(exc), exc)'): 1,
        ('bounded_error', 'return head + reason_first(_raw_url_masked(record_text(exc, typed=False), exc), max(1, limit - len(head)))'): 1,
        # row 236: reads the REQUEST's address (the one httpx quotes in its own text) to mask it there; no text of the exception is written
        # row 236: reads the REQUEST's address (the one httpx quotes in its own text) to mask it there; no text of the exception is written
        ('_raw_url_masked', 'url = str(exc.request.url) if exc is not None else ""  # type: ignore[attr-defined]  # httpx.HTTPError'): 2,
        # row 236 (security read): httpx's own status text with every address masked, written back INTO the exception so a chained
        # traceback cannot quote the raw address; the type, request and response stay httpx's
        ('raise_for_status', 'exc.args = (_raw_url_masked(str(exc), exc), *exc.args[1:])'): 4,
        # a parameter named error holding a text its caller made through record_text; not an exception here
        ('is_context_overflow', 'if error is None:'): 1,
        # read for a keyword to CLASSIFY the failure (callers pass the caught exception, triage_job and source_tags_job among them); the variable is followed by test_a_classification_read_of_the_exceptions_text_only_searches_it
        ('is_context_overflow', 'text = str(error).lower()'): 1,
    },
    'src/llm/vllm_client.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('VllmClient.generate', 'if exc.response.status_code == 404:'): 1,
        # the SERVER'S OWN words of an HTTP status error (a response body or reason phrase, never a driver's or a held key); the exception is httpx's
        ('VllmClient.generate', 'raise LLMError(f"vLLM error for model {model!r}: {_http_error_text(exc)}")'): 1,
    },
    'src/llm/vllm_lifecycle.py': {
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('record_install_attempt', '"error": (scrubbed(str(error))[:500] if error else None),'): 2,
        # an exception handed on in an object / a text already made by the caller from record_text; not made here
        ('run_install_job._journal', 'error=error,'): 1,
    },
    'src/markets/csv_feeds.py': {
        # read for a keyword to CLASSIFY the failure; the text goes nowhere
        ('classify_fetch_failure', 'low = str(exc).lower()'): 1,
        # classify_fetch_failure returns a verdict and a note whose exception text is record_text (markets/csv_feeds.py)
        ('import_feed', 'verdict, note, retryable = classify_failed_check(exc, since=epoch)'): 1,
        # the same call plus the kill-switch read; the note's exception text is still record_text (R320)
        ('classify_failed_check', 'verdict, note, retryable = classify_fetch_failure(exc)'): 1,
    },
    'src/osm/view.py': {
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('parse_bbox', 'for v in (w, s, e, n):'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('parse_bbox', 'if not (w < e and s < n):'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('parse_bbox', 'return w, s, e, n'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('parse_bbox', 'w, e = max(-180.0, w), min(180.0, e)'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', 'cw, ch = (e - w) / CLUSTER_GRID, (n - s) / CLUSTER_GRID'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', 'out: dict[str, Any] = {"bbox": [w, s, e, n], "caps": caps()}'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', 'p = {"w": w, "s": s, "e": e, "n": n}'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', 'tol = (e - w) / SIMPLIFY_PX'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', 'w, s, e, n = parse_bbox(w, s, e, n)'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', 'want = (e - w) / CLUSTER_GRID'): 1,
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('view', '{"lv": lv, "x0": int((w + 180) // sz), "x1": int((e + 180) // sz),'): 1,
    },
    'src/safety/fetcher.py': {
        # a fixed sentence of that function, never the URL
        ('refuse_unlisted_host', 'raise RedirectRefused(str(exc)) from None  # a fixed sentence of that function, never the URL'): 1,
        # reads an HTTP error answer's status code to word the failure as "HTTP <status>"; the exception's text is never read
        ('failure_words', 'response = getattr(exc, "response", None) if isinstance(exc, requests.exceptions.HTTPError) else None'): 1,
    },
    'src/safety/settings.py': {
        # classifies the exception (a bool, an errno, a status code, an enum): no text of it is written
        ('_read_raw_strict', 'raise refused(exc)'): 2,
    },
    'src/timemap/datediag.py': {
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('recall_probe._adjacent_to_a_date', 'or (e <= ks and _APPOS_BRIDGE.fullmatch(text, e, ks)))'): 2,
    },
    'src/timemap/dateextract.py': {
        # a variable named e that is not an exception (a dict / an east bound) in a file that also catches one elsewhere
        ('_extract._appositive_of_claimed', 'right_start = e + (len(text[e:]) - len(text[e:].lstrip(seps)))'): 3,
    },
    'src/weather/openmeteo.py': {
        # classify_fetch_failure returns a verdict and a note whose exception text is record_text (markets/csv_feeds.py)
        ('fetch_daily_slice', 'verdict, note, retryable = classify_failed_check(exc)'): 1,
    },
    'src/wiki/dumps.py': {
        # kept to be logged after the handler through log_failure, which scrubs it (R617, as osm_downloads): not written
        ('DumpDownloadManager._download', 'failure = exc'): 1,
    },
}
_S5_NOT_RECORDS: dict[str, dict[str, int]] = {
    'src/ai_layer/coordinator.py': {
        'getattr reaches m.enabled_key, a way round the scan of the log calls': 1,
    },
    'src/ai_layer/langdetect_llm.py': {
        'res.error is kept as a name, a log call the scan cannot read': 4,
    },
    'src/ai_layer/perception_extract.py': {
        'res.error is kept as a name, a log call the scan cannot read': 2,
    },
    'src/ai_layer/triage.py': {
        'getattr reaches f, a way round the scan of the log calls': 1,
    },
    'src/analytics/perception_eval.py': {
        'getattr reaches fld, a way round the scan of the log calls': 1,
    },
    'src/analytics/reindex_parallel.py': {
        'd.error is kept as a name, a log call the scan cannot read': 1,
    },
    'src/analytics/store.py': {
        'deriv.error is kept as a name, a log call the scan cannot read': 1,
        # R826 stage 4b: the keyword prune keeps the number of the segment it could not read (SourceDeleteRefused.seg_no)
        "the caught exception 'e' is used outside a scrubbing call": 1,
    },
    'src/briefing/card.py': {
        'getattr reaches name, a way round the scan of the log calls': 2,
    },
    'src/briefing/registry.py': {
        'getattr reaches name, a way round the scan of the log calls': 1,
    },
    'src/catalog/qualification_merge.py': {
        'zlib.error is kept as a name, a log call the scan cannot read': 2,
    },
    'src/config/app_settings.py': {
        'getattr reaches _name, a way round the scan of the log calls': 2,
    },
    'src/geo/osm_downloads.py': {
        'e.error is kept as a name, a log call the scan cannot read': 5,
        'self.error is kept as a name, a log call the scan cannot read': 1,
    },
    'src/law/track.py': {
        'getattr reaches field, a way round the scan of the log calls': 1,
        # the R294 fetched marker lives on the session's own ``info`` dict (a pop and a set in track_document, a pop in
        # _back_off_after_crash): three, none a log call
        'session.info is kept as a name, a log call the scan cannot read': 3,
    },
    'src/markets/extract.py': {
        're.error is kept as a name, a log call the scan cannot read': 1,
    },
    'src/osm/completeness.py': {
        'row.error is kept as a name, a log call the scan cannot read': 1,
        'r.error is kept as a name, a log call the scan cannot read': 1,
    },
    'src/osm/history.py': {
        'self.error is kept as a name, a log call the scan cannot read': 1,
        'report.error is kept as a name, a log call the scan cannot read': 2,
        'r.error is kept as a name, a log call the scan cannot read': 1,
    },
    'src/osm/ingest.py': {
        'self.error is kept as a name, a log call the scan cannot read': 1,
        'report.error is kept as a name, a log call the scan cannot read': 2,
        "getattr reaches T.column_name('name'), a way round the scan of the log calls": 1,
    },
    'src/osm/reference_run.py': {
        'getattr reaches name, a way round the scan of the log calls': 2,
        'p.info is kept as a name, a log call the scan cannot read': 2,
    },
    'src/safety/crypto.py': {
        'struct.error is kept as a name, a log call the scan cannot read': 2,
    },
    'src/utils/access_log.py': {
        'sys.exc_info() reads the exception being handled': 1,
    },
    'src/versioned/budget.py': {
        'getattr reaches row.setting, a way round the scan of the log calls': 1,
    },
}
CLASSIFIED.update(_S5_CLASSIFIED)
NOT_RECORDS.update(_S5_NOT_RECORDS)


# --- ``withheld=`` is a FIXED sentence ----------------------------------------------------------------------------------------------
# ``exception_text``/``record_text``/``http_detail`` return ``withheld`` UNSCRUBBED exactly when the scrub fails, so a ``withheld`` made
# from the exception would write the words of the failure at the one moment nothing can check them.


def _withheld_values(source: str) -> list[ast.expr]:
    return [
        kw.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "withheld"
    ]


def _module_strings(source: str) -> dict[str, bool]:
    """Module-level names bound once to a PLAIN string literal (no f-string, no call, no concatenation): name -> True."""
    out: dict[str, bool] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            out[node.targets[0].id] = isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            out[node.target.id] = isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    return out


def _imported_strings(source: str, name: str) -> bool:
    """``name`` imported ``from src.x import name``: it must be a plain string literal there, at module level."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src") and any((a.asname or a.name) == name for a in node.names):
            target = ROOT / (node.module.replace(".", "/") + ".py")
            if not target.exists():
                target = ROOT / node.module.replace(".", "/") / "__init__.py"
            real = next(a.name for a in node.names if (a.asname or a.name) == name)
            return target.exists() and _module_strings(target.read_text(encoding="utf-8")).get(real, False)
    return False


def _is_fixed(value: ast.expr, source: str = "") -> bool:
    """Default-deny: a string literal, or a NAME that resolves (in this module or the ``src`` module it is imported from) to a module-level
    PLAIN string literal. An UPPER_CASE spelling proves nothing: ``NOTE = f"{exc}"`` is a name too."""
    if isinstance(value, ast.Constant):
        return isinstance(value.value, str) or value.value is None
    if isinstance(value, ast.Name) and source:
        here = _module_strings(source)
        return here[value.id] if value.id in here else _imported_strings(source, value.id)
    return False


#: Where the value is only PASSED THROUGH the helpers' own signatures (the caller's fixed sentence, or the class name the scrub
#: itself derives): ``secret_scrub.py`` and nowhere else.
_WITHHELD_PASS_THROUGH = "src/monitoring/secret_scrub.py"


def test_every_withheld_argument_in_src_is_a_literal_or_a_module_constant():
    bad: list[str] = []
    seen = 0
    for path in sorted((ROOT / "src").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel == _WITHHELD_PASS_THROUGH:
            continue
        text = path.read_text(encoding="utf-8")
        for value in _withheld_values(text):
            seen += 1
            if not _is_fixed(value, text):
                bad.append(f"{rel}:{value.lineno}: {ast.unparse(value)}")
    assert seen >= 8, f"the walk found {seen} withheld= sites, and 8 are known: a walk over nothing proves nothing"
    assert bad == [], "withheld= must be a fixed sentence (a literal or an UPPER_CASE constant), never made from the exception"


_CONTROL_SOURCE = (
    "from src.monitoring.secret_scrub import UNREADABLE_TEXT\n"
    "SENTENCE = 'its text is withheld'\n"
    "NOTE = f'{exc}'\n"
    "BUILT = 'a ' + str(exc)\n"
    "def f(sentence):\n    pass\n"
)


@pytest.mark.parametrize(
    "value, fixed",
    [
        ('"its text is withheld"', True),
        ("UNREADABLE_TEXT", True),
        ("SENTENCE", True),
        ("NOTE", False),  # an UPPER_CASE name bound to an f-string
        ("BUILT", False),  # ... to a concatenation
        ("UNKNOWN_CONSTANT", False),  # a name that resolves to nothing
        ('f"{type(exc).__name__}"', False),
        ("str(exc)", False),
        ("sentence", False),
        ('"a " + str(exc)', False),
        ('"{}".format(exc)', False),
    ],
)
def test_the_withheld_guard_tells_a_fixed_sentence_from_one_made_of_the_exception(value, fixed):
    (node,) = _withheld_values(f"http_detail(exc, withheld={value})")
    assert _is_fixed(node, _CONTROL_SOURCE) is fixed


# --- withheld=UNREADABLE_TEXT is kept where a route had it: pinned as exact sets -------------------------------------------------------


def _secret_carrying_http_detail_calls() -> dict[tuple[str, str], bool]:
    """(file, enclosing function, line text) -> whether the call names ``withheld=``, for every ``http_detail`` in src/api that is handed a
    secret (a third positional argument)."""
    found: dict[tuple[str, str], bool] = {}
    for path in sorted((ROOT / "src/api").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "http_detail" and len(node.args) >= 3:
                fn = node
                while fn in parent and not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                    fn = parent[fn]
                name = fn.name if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) else ""
                key = (path.relative_to(ROOT).as_posix(), f"{name}:{node.lineno}")
                found[key] = any(k.arg == "withheld" for k in node.keywords)
    return found


def test_the_fixed_unreadable_text_sentence_is_kept_at_exactly_the_sites_that_had_it():
    """Both ways, by (file, function) with a count: a site that loses ``withheld=`` fails, and so does one that gains it unrecorded."""
    from collections import Counter

    calls = _secret_carrying_http_detail_calls()
    kept = Counter((rel, fn.split(":")[0]) for (rel, fn), has in calls.items() if has)
    assert kept == Counter(
        {
            ("src/api/backup_v2.py", "export_job_resume"): 2,  # R701: the export's 400 and 409, as safety.encrypted_backup does
            ("src/api/backup_v2.py", "export_job_start"): 2,
            ("src/api/diagnostics/p0.py", "p0_validation_start"): 1,
            ("src/api/diagnostics/release_run.py", "release_run_resume"): 1,
            ("src/api/diagnostics/release_run.py", "release_run_start"): 1,
            ("src/api/ingestion.py", "ingest_email_endpoint"): 2,  # the kill-switch refusal and the R650 certificate refusal
            ("src/api/safety.py", "encrypted_backup"): 1,
            ("src/api/unlock.py", "_close_after_checkpoint"): 1,
            ("src/api/unlock.py", "_file_opens_with"): 1,
            ("src/api/unlock.py", "_unlock_locked"): 1,
            ("src/api/unlock.py", "encrypt_db"): 4,  # the 400, row 323 (R793): the 409 with a room refusal and the 507, row 324 (R794): the 500
            ("src/api/unlock.py", "encrypt_at_start_now"): 5,  # row 1021: the partial run's words, the 507, an unclassed refusal, the 500, the 400
        }
    )
    lacking = Counter((rel, fn.split(":")[0]) for (rel, fn), has in calls.items() if not has)
    assert set(lacking) == {
        ("src/api/backup_v2.py", name)
        for name in ("_stage_upload", "import_queue_start", "restore_legacy_path", "volume_backup_restore", "volume_backup_start", "volume_backup_verify")
    } | {("src/api/diagnostics/release_run.py", "release_run_start"), ("src/api/ingestion.py", "_mailbox_pull_worker")}


# --- the helpers the api guard trusts BY NAME are pinned default-deny ------------------------------------------------------------------
# ``_err_str``, ``_all_diag_err_str``, ``_record_text`` and ``_restore_error`` are credited as scrubbing calls in every module. A rename or
# a body edit that stops them routing through the scrub would open every site that calls them, so each is held to two things: its body
# is ONE return of a call into the scrub (or into another pinned helper) and uses the exception nowhere else, and behaviourally a driver's
# words and a held passphrase planted in an exception never come out.

_PINNED = {
    # (file, qualified name) -> the callees its single return may be
    ("src/api/diagnostics/bundle.py", "_all_diag_err_str"): {"_record_text"},
    ("src/api/diagnostics/bundle.py", "_err_str"): {"_all_diag_err_str"},
    ("src/api/backup_v2.py", "_restore_error"): {"restore_failure_text"},
}


def _function(source: str, name: str) -> ast.FunctionDef:
    return next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == name)


def _pinned_body_ok(source: str, name: str, allowed: set[str]) -> bool:
    """The function is its docstring, imports, and ONE ``return`` in which the exception is an argument of a call to an ``allowed`` scrub
    and is used nowhere else in the function (no ``str()``, f-string, attribute read, second return or copy)."""
    fn = _function(source, name)
    exc_param = fn.args.args[-1 if name == "_err_str" else (1 if name == "_restore_error" else 0)].arg
    body = [n for n in fn.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)) and not isinstance(n, ast.ImportFrom | ast.Import)]
    if len(body) != 1 or not isinstance(body[0], ast.Return) or body[0].value is None:
        return False
    uses = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == exc_param]
    fed = [
        c
        for c in ast.walk(body[0])
        if isinstance(c, ast.Call)
        and getattr(c.func, "id", None) in allowed
        and any(isinstance(a, ast.Name) and a.id == exc_param for a in c.args)
    ]
    return len(uses) == 1 and len(fed) == 1


@pytest.mark.parametrize(("rel", "name"), sorted(_PINNED))
def test_a_helper_the_api_guard_trusts_by_name_is_still_one_call_into_the_scrub(rel, name):
    source = (ROOT / rel).read_text(encoding="utf-8")
    assert _pinned_body_ok(source, name, _PINNED[(rel, name)]), f"{rel}:{name} no longer routes its exception straight into the scrub"


@pytest.mark.parametrize(
    "mutant",
    [
        "def _err_str(exc) -> str:\n    return str(exc)",
        "def _err_str(exc) -> str:\n    return f'{exc}'",
        "def _err_str(exc) -> str:\n    return _all_diag_err_str(exc) + str(exc)",
        "def _err_str(exc) -> str:\n    text = _all_diag_err_str(exc)\n    return text",
        "def _err_str(exc) -> str:\n    return repr(exc)",
        "_err_str = str",
    ],
)
def test_the_pin_fails_for_each_way_a_trusted_helper_can_start_returning_the_exception(mutant):
    try:
        ok = _pinned_body_ok(mutant, "_err_str", {"_all_diag_err_str"})
    except StopIteration:  # the name is gone: a rename the pin cannot miss, because the real read raises the same way
        ok = False
    assert ok is False


def test_the_trusted_helpers_never_return_a_drivers_words_or_a_held_passphrase(monkeypatch):
    import sqlite3

    from sqlalchemy.exc import OperationalError

    from src.api.backup_v2 import _restore_error
    from src.api.diagnostics.bundle import _all_diag_err_str
    from src.database import connect

    secret = "hunter2" + "Zq8Lm_tbl"
    monkeypatch.setattr(connect, "_passphrase", "kQ7!vLm-held-key")
    driver = OperationalError("SELECT 1 WHERE k = ?", (secret,), sqlite3.OperationalError(f"no such table: {secret}"))
    plain = ValueError("failed with kQ7!vLm-held-key inside")
    for exc in (driver, plain):
        outs = [_all_diag_err_str(exc), _all_diag_err_str(exc, typed=True), str(_restore_error("restore", exc).detail)]
        for out in outs:
            assert secret not in out and "kQ7!vLm-held-key" not in out, out


def test_the_record_text_alias_the_bundle_trusts_is_the_real_record_text():
    from src.api.diagnostics import bundle
    from src.monitoring import secret_scrub

    assert bundle._record_text is secret_scrub.record_text


def test_engine_text_and_bounded_error_never_return_a_drivers_words_or_a_held_passphrase(monkeypatch):
    """Both are credited as scrubbing calls by name (CALLS): each is held to the same two things as the api helpers."""
    import sqlite3

    from src.database import connect
    from src.llm.ollama import bounded_error
    from src.monitoring.engine_text import engine_text

    secret = "hunter2" + "Zq8Lm_tbl"
    monkeypatch.setattr(connect, "_passphrase", "kQ7!vLm-held-key")
    for exc in (sqlite3.OperationalError(f"no such table: {secret}"), ValueError("with kQ7!vLm-held-key inside")):
        for out in (engine_text(exc), engine_text(exc, 200, typed=True), bounded_error(exc, 200)):
            assert secret not in out and "kQ7!vLm-held-key" not in out, out


# --- an excused classification read is followed to where its text goes ---------------------------------------------------------------
# ``said = str(exc).lower()`` is excused by its exact line because the text is only searched for keywords; the scan does not follow the
# variable, so THIS test does: every load of it must be an operand of ``in``/``not in`` or the receiver of a search method.
_TEXT_READS = (
    ("src/analytics/keyword_log_scan.py", "_refuse_when_the_disk_is_full", "said"),
    ("src/markets/csv_feeds.py", "classify_fetch_failure", "low"),
    ("src/llm/ollama.py", "is_context_overflow", "text"),
)
_SEARCH_METHODS = {"startswith", "endswith", "find", "count", "index"}


@pytest.mark.parametrize(("rel", "func", "var"), _TEXT_READS, ids=[f"{r}:{v}" for r, _f, v in _TEXT_READS])
def test_a_classification_read_of_the_exceptions_text_only_searches_it(rel, func, var):
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func)
    parent = {c: n for n in ast.walk(fn) for c in ast.iter_child_nodes(n)}
    loads = [n for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id == var and isinstance(n.ctx, ast.Load)]
    assert loads, f"{rel}:{func} no longer reads {var!r}: drop the entry"
    for use in loads:
        up = parent.get(use)
        in_test = isinstance(up, ast.Compare) and all(isinstance(op, (ast.In, ast.NotIn)) for op in up.ops) and use in up.comparators
        call = parent.get(up)
        search = isinstance(up, ast.Attribute) and up.attr in _SEARCH_METHODS and isinstance(call, ast.Call) and call.func is up
        assert in_test or search, f"{rel}:{use.lineno} {var!r} (a caught exception's text) is used other than to search it"
