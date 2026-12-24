"""The import's own record, as three small files the Field data button saves (row 414, 2026-11-24).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. Row 412 accounted for a week-long import of 2M articles from one measured run and found most of the week unaccounted for:
the measured run went into a nearly empty store, so every stage that grows with the live corpus was measured at zero. The numbers
that settle it are already on the machine that ran the import -- the run journal, each item's import report, the re-index drain's
metrics -- and none of them was in what the Field data button saves. ``FIELD_DATA_EXPORTS`` in ``src/static/app-diagnostics.js``
GETs these three routes; delete one only together with its entry there.

WHAT THEY READ, AND WHAT THEY NEVER READ. Files the import wrote (``data/run_logs/``, ``data/import_reports/``) and the drain
job's in-memory state. NEVER the corpus: no database is opened, so these three take nothing from a running import but a few file
reads. (The button's other entries do read the corpus; the button is meant to be pressed once the import queue has ended.) The drain status is the job's own state WITHOUT the backlog count its API route adds, because that
count is a read of the corpus.

WHAT LEAVES THE MACHINE: NUMBERS AND THE APP'S OWN TOKENS, NOTHING ELSE (R734, R736, R114). Every value goes through
:func:`projected`, an allowlist rather than a mask:

* numbers, booleans and ``None`` are kept (a float that is not finite is withheld: a JSON response cannot carry it);
* a string is kept ONLY under one of the keys in :data:`_FI_STRING_KEYS`, and only in the one shape that key allows: a
  lower-case word for an outcome or a state, a lower-case stage name, one of the app's lower-case reasons, an engine stamp, an
  import run's id, an ISO time. Every other string is withheld, however harmless it looks: a backup's folder name, a
  correspondent's public key and a label copied under a new key are all well-formed tokens, so shape alone is never the test;
* every kept string and every kept key passes the shared scrubber (``scrubbed_value``) for the passphrases the process holds;
* a dict key is kept only when it is a lower-case word as the app writes its fields (or a stage name under a stage prefix); any
  other key (a domain, a name, a file, a CamelCase field) is withheld with its whole value;
* a list longer than :data:`FIELD_IMPORT_MAX_LIST` is replaced by its length.

What was withheld is COUNTED in each file (``withheld``), never silently dropped. The rule fails closed: a string that matches
nothing is withheld, whatever it was.

THE SIZE RULE. Each file is at most :data:`FIELD_IMPORT_MAX_BYTES` (200 KB, the maintainer's 2026-11-15 limit), enforced here on
the serialised bytes: entries are newest first and the OLDEST are dropped until it fits, and the file says how many
(``dropped_oldest``). An entry that alone exceeds the limit is replaced by its size. Read-only, loopback, no network.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from src.api.country_wire import CountryWireResponse as JSONResponse

from ._base import router

FIELD_IMPORT_SCHEMA = "oo-field-import-1"
#: The largest file the button may save (maintainer 2026-11-15: «the loop has to limit itself to 200kb files»).
FIELD_IMPORT_MAX_BYTES = 200_000
#: Runs and reports read, newest first: the run journal keeps 40 runs (``src/backup/runlog.py`` ``_KEEP_RUNS``).
FIELD_IMPORT_MAX_ENTRIES = 40
#: A list longer than this is written as its length (a list of article ids is a count here, not evidence).
FIELD_IMPORT_MAX_LIST = 64
#: A report larger than this is listed with its size and not parsed (the listing's own bound in ``import_reports``).
FIELD_IMPORT_REPORT_PARSE_MAX = 4 * 1024 * 1024

_FI_ISO_TIME = re.compile(
    r"\A\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})?\Z"
)
#: A word the app writes: lower case, digits, ``_``, ``:`` and ``-``. An outcome, a state, a stage.
_FI_WORD = re.compile(r"\A[a-z][a-z0-9_:\-]{0,63}\Z")
#: A stage as the app names it, which may hold a space ("merge_step:country codes"); lower case only.
_FI_STAGE = re.compile(r"\A[a-z][a-z0-9_:\- ]{0,79}\Z")
#: One of the app's own fixed reasons: a lower-case sentence with no punctuation that a path, an address or a quote needs.
_FI_REASON = re.compile(r"\A[a-z][a-z0-9 ,()\-]{0,159}\Z")
#: An extraction engine's stamp (``e1-<hex>``, ``w1-<hex>``) and an import run's id (``imp-20261115T112935Z-476095``).
_FI_ENGINE = re.compile(r"\A[a-z]\d-[0-9a-f]{8,64}\Z")
_FI_RUN_ID = re.compile(r"\A[a-z]{2,12}-\d{8}T\d{6}Z-[0-9a-f]{4,12}(-\d{1,4})?\Z")

#: THE ONLY KEYS A STRING IS KEPT UNDER, each with the one shape it may have. A string under any other key is withheld,
#: whatever it looks like: a backup's folder name, a correspondent's public key or a label copied under a new key is a
#: perfectly well-formed token, so the shape alone can never be the test (security read of row 414, 2026-11-24).
_FI_STRING_KEYS: dict[str, re.Pattern[str]] = {
    **dict.fromkeys(
        (
            "outcome",
            # Row 824: a run journal's own ending beside a later discard, the discard's one-word cause, the skip's word
            # ("already-merged").
            "outcome_at_end",
            "discarded_cause",
            "cause",
            "skipped",
            "kind",
            "state",
            "status",
            "mode",
            "ev",
            "phase_kind",
            "basis",
            "articles_basis",
        ),
        _FI_WORD,
    ),
    **dict.fromkeys(
        ("phase", "stage", "last_phase", "died_in_stage", "died_after_stage", "in_stage", "after_stage"), _FI_STAGE
    ),
    **dict.fromkeys(("reason", "www_reason"), _FI_REASON),
    **dict.fromkeys(("engine", "www_engine", "baseline_engine"), _FI_ENGINE),
    **dict.fromkeys(("run_id", "id"), _FI_RUN_ID),
    **dict.fromkeys(
        (
            "t",
            "at",
            "written",
            "started_at",
            "ended_at",
            "finished_at",
            "created_at",
            "last_seen_at",
            "generated_at",
            "state_at",
            "since",
        ),
        _FI_ISO_TIME,
    ),
}
#: A dict key is kept when it is a word as the app writes them, or a stage with a space under a stage prefix; any other key
#: (a domain, a name, a file, a CamelCase field) is withheld with its whole value.
_FI_KEY = re.compile(r"\A[a-z0-9][a-z0-9_:\-]{0,79}\Z")
_FI_STAGE_KEY = re.compile(
    r"\A(merge_step|stage_a|prepare_staged|verify|snapshot_working_copy):[a-z0-9_\- ]{1,64}\Z"
)


def projected(
    value: Any,
    *,
    key: str = "",
    counts: dict[str, int] | None = None,
    keys: Mapping[str, re.Pattern[str] | None] | None = None,
) -> Any:
    """``value`` reduced to what may leave the machine (the module docstring's rules). ``counts`` gathers what was withheld.

    ``keys`` changes the string allowlist for one caller: a key mapped to a shape keeps a string of that shape, a key mapped to
    ``None`` keeps no string at all (row 831: the Diagnostics zip's run-journal member, :func:`run_journal_lines_projected`)."""
    from src.monitoring.secret_scrub import scrubbed_value

    c = counts if counts is not None else {}
    allowed: Mapping[str, re.Pattern[str] | None] = {**_FI_STRING_KEYS, **keys} if keys else _FI_STRING_KEYS

    def withhold(kind: str) -> None:
        c[kind] = c.get(kind, 0) + 1

    def walk(v: Any, k: str, depth: int) -> Any:
        if depth > 24:
            withhold("too_deep")
            return None
        if v is None or isinstance(v, bool | int):
            return v
        if isinstance(v, float):
            if math.isfinite(v):
                return v
            withhold("not_finite")
            return None
        if isinstance(v, str):
            shape = allowed.get(k)
            if shape is _FI_REASON and ":" in v:
                # A reason may carry an exception's own text after a colon ("verify failed: no such table x"); only the
                # app's part before it leaves (security re-read of row 414, residual 1).
                v = v.split(":", 1)[0].rstrip()
                withhold("reason_tails")
            if shape is None or not shape.match(v) or scrubbed_value(v) != v:
                withhold("strings")
                return None
            return v
        if isinstance(v, dict):
            out: dict[str, Any] = {}
            for kk, vv in v.items():
                if (
                    not isinstance(kk, str)
                    or not (_FI_KEY.match(kk) or _FI_STAGE_KEY.match(kk))
                    or scrubbed_value(kk) != kk
                ):
                    withhold("keys")
                    continue
                out[kk] = walk(vv, kk, depth + 1)
            return out
        if isinstance(v, list | tuple):
            if len(v) > FIELD_IMPORT_MAX_LIST:
                withhold("long_lists")
                return {"len": len(v)}
            return [walk(x, k, depth + 1) for x in v]
        withhold("other")
        return None

    return walk(value, key, 0)


def _fi_envelope(
    kind: str, entries: list[Any], counts: dict[str, int], **extra: Any
) -> dict[str, Any]:
    from src import __version__

    return {
        "schema": FIELD_IMPORT_SCHEMA,
        "kind": kind,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "app_version": __version__,
        **extra,
        "count": len(entries),
        "dropped_oldest": 0,
        "withheld": dict(counts),
        "rule": (
            "numbers, booleans and the app's own one-word tokens only; titles, addresses, paths, file names, labels and "
            "messages are withheld and counted; newest first, the oldest dropped to stay under the size limit"
        ),
        "entries": entries,
    }


def bounded(payload: dict[str, Any], *, limit: int = FIELD_IMPORT_MAX_BYTES) -> bytes:
    """``payload`` serialised, its ``entries`` (newest first) cut from the OLDEST end until it fits ``limit`` bytes."""

    def size_of(x: Any) -> int:
        return len(json.dumps(x, separators=(",", ":"), default=str).encode("utf-8"))

    entries = list(payload["entries"])
    sizes = [size_of(e) for e in entries]
    for i, n in enumerate(sizes):
        if n > limit // 2:
            entries[i] = {"too_large": True, "bytes": n}
            sizes[i] = size_of(entries[i])
    # A first cut from the sizes (an entry costs its bytes and a comma), then the exact check on the real bytes.
    overhead = size_of({**payload, "entries": [], "count": 0, "dropped_oldest": 0}) + 64
    total = overhead + sum(n + 1 for n in sizes)
    keep = len(entries)
    while keep and total > limit:
        keep -= 1
        total -= sizes[keep] + 1
    while True:
        body = {
            **payload,
            "entries": entries[:keep],
            "count": keep,
            "dropped_oldest": len(entries) - keep,
        }
        data = json.dumps(body, separators=(",", ":"), default=str).encode("utf-8")
        if len(data) <= limit or not keep:
            return data
        keep -= 1


def _fi_response(payload: dict[str, Any], name: str) -> JSONResponse:
    return JSONResponse(
        json.loads(bounded(payload)),
        headers={
            "Content-Disposition": f'attachment; filename="oo-{name}-{datetime.now().strftime("%Y%m%d")}.json"'
        },
    )


#: Run-journal milestones kept beside each run's summary: the settings the run ran under and the size it worked at.
_FI_RUN_MILESTONES = ("knobs", "import_scale")


def build_run_journal() -> dict[str, Any]:
    from src.backup.runlog import _iter_jsonl, list_runs, run_logs_dir, summarise

    counts: dict[str, int] = {}
    entries: list[Any] = []
    for r in list_runs()[:FIELD_IMPORT_MAX_ENTRIES]:
        rid = r.get("run_id")
        if not isinstance(rid, str) or not rid:
            entries.append({"unreadable": "no run id"})
            continue
        try:
            # Row 850: where a message's values are (``msg_values``) is for the mask of the Diagnostics zip; this file keeps no
            # message, so it keeps no position of one either.
            entry: dict[str, Any] = {"summary": rj_values_dropped(summarise(rid))}
            kept: dict[str, list] = {}
            for rec in _iter_jsonl(run_logs_dir() / f"{rid}.jsonl", raw=True):
                ev = rec.get("ev")
                if ev in _FI_RUN_MILESTONES and len(kept.setdefault(ev, [])) < 4:
                    kept[ev].append(rec)
            entry["milestones"] = kept
        except Exception as exc:  # noqa: BLE001 - one unreadable journal never hides the rest
            entry = {"run_id": rid, "unreadable": type(exc).__name__}
        entries.append(projected(entry, counts=counts))
    return _fi_envelope("run-journal", entries, counts)


def build_import_reports() -> dict[str, Any]:
    from src.backup.import_reports import _reports_dir, list_import_reports

    counts: dict[str, int] = {}
    entries: list[Any] = []
    base = _reports_dir()
    for meta in list_import_reports()[:FIELD_IMPORT_MAX_ENTRIES]:
        fname = meta.get("filename")
        head = {
            "kind": meta.get("kind"),
            "outcome": meta.get("outcome"),
            "written": meta.get("created_at"),
        }
        if (
            not isinstance(fname, str)
            or int(meta.get("size_bytes") or 0) > FIELD_IMPORT_REPORT_PARSE_MAX
        ):
            entries.append(
                projected(
                    {**head, "unread": "too_large", "bytes": meta.get("size_bytes")}, counts=counts
                )
            )
            continue
        try:
            # The listing named it inside the reports folder; read it there, as the listing did, never through a caller's path.
            data = json.loads((base / fname).read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - an unreadable report is listed as unread, never as empty
            entries.append(projected({**head, "unread": type(exc).__name__}, counts=counts))
            continue
        if isinstance(data, dict):
            data.pop("written_at_ns", None)
        entries.append(projected({**head, "report": data}, counts=counts))
    return _fi_envelope("import-reports", entries, counts, planted_check=_planted_counts())


#: Row 824: the most raw JSON the import section of the Diagnostics zip's debug-bundle.json keeps for the import reports
#: (newest first, the oldest dropped and counted, as the Field data file is) and for the queue's state.
BUNDLE_IMPORT_REPORTS_MAX_BYTES = 100_000
BUNDLE_IMPORT_QUEUE_MAX_BYTES = 60_000


def import_queue_and_reports_for_bundle() -> dict[str, Any]:
    """Row 824: the import queue's state and the import reports, for the Diagnostics zip. A field analysis found neither
    in the zip (the queue file and the reports folder were listed by size only), so a held import that was discarded could
    not be told from one that landed. Both go through :func:`projected` (numbers and the app's one-word tokens; labels,
    paths and messages withheld and counted) and are bounded (:data:`BUNDLE_IMPORT_REPORTS_MAX_BYTES`,
    :data:`BUNDLE_IMPORT_QUEUE_MAX_BYTES`). Reads files and in-memory state only, never the corpus."""
    from src.backup.import_queue import queue_state_for_diagnostics

    counts: dict[str, int] = {}
    state = queue_state_for_diagnostics()
    # Each item is projected ON ITS OWN: projected() writes any list longer than FIELD_IMPORT_MAX_LIST as its length, so
    # the list projected whole would carry no row at all past 64 items. Then bounded like the reports: the newest items
    # kept, the oldest dropped and counted.
    rows = state.pop("items", None) if isinstance(state, dict) else None
    queue = projected(state, counts=counts)
    if isinstance(queue, dict) and isinstance(rows, list):
        env = {"entries": [projected(r, counts=counts) for r in reversed(rows)]}
        cut = json.loads(bounded(env, limit=BUNDLE_IMPORT_QUEUE_MAX_BYTES))
        queue["items"] = list(reversed(cut["entries"]))
        queue["items_dropped_to_fit"] = cut["dropped_oldest"]
    reports = json.loads(bounded(_stages_named_not_copied(build_import_reports()), limit=BUNDLE_IMPORT_REPORTS_MAX_BYTES))
    return {"import_queue": queue, "import_queue_withheld": counts, "import_reports": reports}


#: Row 831: the member that owns a run's stage seconds in the Diagnostics zip (its ``detail[].stages``).
_STAGES_MEMBER = "run-journal.json"
#: The runs whose ``detail`` that member carries (``bundle._run_journal_member``: ``run_journal(limit=20)``, newest first); a
#: report is pointed only at a run that is there.
_STAGES_OWNER_RUNS = 20


def _stages_named_not_copied(payload: dict[str, Any]) -> dict[str, Any]:
    """Row 831: in the Diagnostics zip, an import report's ``timings.stages`` that is the same record as a run's stages in
    ``run-journal.json`` is named there, not repeated (the archive's rule: no two members carry the same record;
    ``tests/test_diagnostic_slots.py``). The run journal owns them: it is the record the run timeline and the stall reading are
    made from, and it carries them for a run that wrote no report. The Field data button's own file keeps the report whole.
    Compared as projected, the way both members write them; a report whose stages match no run stays as it is."""
    from src.backup.runlog import list_runs, summarise

    owners: dict[str, str] = {}
    try:
        for r in list_runs()[:_STAGES_OWNER_RUNS]:
            rid = r.get("run_id")
            # Only an id of the app's own shape is ever named: ``list_runs`` takes it from the file's name, so a journal
            # somebody copied or renamed in that folder must not put its name in the archive (run-journal.json's rule too).
            if not isinstance(rid, str) or not _FI_RUN_ID.match(rid):
                continue
            try:
                stages = run_journal_record_projected({"stages": summarise(rid).get("stages")}, {}).get("stages")
            except Exception:  # noqa: BLE001, S112 - an unreadable run owns nothing; the report keeps its copy
                continue
            if isinstance(stages, dict) and stages:
                owners.setdefault(json.dumps(stages, sort_keys=True), rid)
    except Exception:  # noqa: BLE001 - no run journal read: every report keeps its stages
        return payload
    for entry in payload.get("entries") or ():
        timings = entry.get("report", {}).get("timings") if isinstance(entry, dict) and isinstance(entry.get("report"), dict) else None
        if not isinstance(timings, dict) or not isinstance(timings.get("stages"), dict):
            continue
        rid = owners.get(json.dumps(timings["stages"], sort_keys=True))
        if rid is not None:
            timings["stages"] = {"see": _STAGES_MEMBER, "run_id": rid, "at": "detail[].stages"}
    return payload


#: Row 831: an exception's class as a run journal's error line writes it (``failure.cls``, ``type(exc).__name__``).
_FI_CLASS = re.compile(r"\A[A-Za-z_][A-Za-z0-9_.]{0,79}\Z")
#: Row 831: a free-text value AFTER :func:`run_journal_text_scrubbed` (the vocabulary mask) has run over it. The shape admits any text, so a key mapped
#: to it is kept only because :func:`_rj_prepared` scrubbed every value under that key first (never a key it did not visit).
_RJ_FREE = re.compile(r"\A[\s\S]{0,8000}\Z")
#: Row 831: the string values a ``knobs`` or ``import_scale`` line keeps: enum-like words the app resolves, never a name.
_RJ_KNOB_ENUM = re.compile(r"\A(on|off|auto|memory|scratch|disk|none|default|true|false|yes|no|low|high|exclusive|shared)\Z")
_RJ_KNOB_EVENTS = frozenset({"knobs", "import_scale"})
#: Row 831: the operating system's family read from ``hardware.os`` (``platform.platform()``); the rest of that string (kernel,
#: distribution, build) is withheld with the model and host strings.
_RJ_OS_FAMILIES = ("linux", "windows", "macos", "darwin", "freebsd", "openbsd", "netbsd")
#: Row 831: the keys whose text the Diagnostics zip keeps SCRUBBED rather than withheld: an error's message and traceback, a
#: beat's SQL statement label (program text, as in ``merge-diag.json``) and a reason (a discard's, the cap's, the promotion's).
#: The maintainer's diagnosis of a mass import leaned on the first three.
_RJ_FREE_KEYS = frozenset({"msg", "traceback", "sql", "reason", "unmeasured"})
#: Row 831: how the run-journal member differs from the Field data allowlist (see above).
_RJ_KEYS: dict[str, re.Pattern[str] | None] = {
    "cls": _FI_CLASS,
    "unreadable": _FI_CLASS,
    "counter": _FI_WORD,
    "child_walk": _FI_WORD,
    "os_family": _FI_WORD,
    **dict.fromkeys(_RJ_FREE_KEYS, _RJ_FREE),
}
#: A stage line's ``name`` is the stage the app named (``merge_step:articles``); kept on those two events only.
_RJ_STAGE_KEYS: dict[str, re.Pattern[str] | None] = {**_RJ_KEYS, "name": _FI_STAGE}
_RJ_STAGE_EVENTS = frozenset({"stage_begin", "stage_end"})
#: A merge step's lines carry the step's name as ``label`` ("articles", "keyword mentions"): the app's step, never a backup's
#: label (that one is on ``run_begin`` only), kept in the stage shape.
_RJ_STEP_KEYS: dict[str, re.Pattern[str] | None] = {**_RJ_KEYS, "label": _FI_STAGE}
_RJ_STEP_EVENTS = frozenset({"merge_step", "merge_step_tick", "merge_statement", "merge_statement_begin"})
#: Notes ``runlog.raw_runs`` writes beside a run's lines: the app's own words with counts in them, never a journal value.
_RJ_RAW_NOTES = ("milestones_not_read_note", "beats_note")

_RJ_FRAME = re.compile(r'^\s*File "(?P<file>[^"]*)", line (?P<line>\d+), in (?P<fn>\S+)')


def run_journal_text_scrubbed(
    text: str, *, sql: bool = False, limit: int = 2000, deny: frozenset[str] = frozenset(), values: Any = ()
) -> str:
    """Row 831: a journal's free text reduced to the app's own words (``src.monitoring.vocab_mask.masked``, an ALLOW-list):
    a token survives only as a number or a word of the app's vocabulary, anything quoted, any path, address or host and the
    rest of a clause after a secret-ish word become ``<x>``, the fixed OS, SQLite and Python error phrases keep their words.
    Row 850: ``values`` are the positions the journal wrote beside the text (where its writer put a value); what stands
    there is ``<x>`` without being read. A list that is not one is not used, and the text is then read as before."""
    from src.monitoring.vocab_mask import masked

    return masked(str(text), sql=sql, limit=limit, deny=deny, values=values)


#: Row 850: ``runlog.VALUES_SUFFIX``, read here from a journal line (``msg_values`` beside ``msg``).
RJ_VALUES_SUFFIX = "_values"


def rj_values_keys(v: dict) -> frozenset[str]:
    """Row 850: the keys of ``v`` named for the positions of a free-text key's values (``msg_values``), whether or not that
    text is there beside them. They are used for the mask and never leave, whatever they hold."""
    return frozenset(k + RJ_VALUES_SUFFIX for k in _RJ_FREE_KEYS if k + RJ_VALUES_SUFFIX in v)


def rj_values_dropped(v: Any, depth: int = 0) -> Any:
    """Row 850: ``v`` without the positions of its messages' values (:func:`rj_values_keys`), for a file that keeps no
    message."""
    if depth > 24:
        return v
    if isinstance(v, dict):
        gone = rj_values_keys(v)
        return {k: rj_values_dropped(x, depth + 1) for k, x in v.items() if k not in gone}
    if isinstance(v, list | tuple):
        return [rj_values_dropped(x, depth + 1) for x in v]
    return v


def rj_last_line_values(msg: Any, values: Any, last: str) -> list[list[int]]:
    """Row 850: where the values of an error line's message are in its traceback's last line (``Class: the message``), when
    that line holds the message whole, once; otherwise none (the line is then read as before)."""
    from src.monitoring.sentence import checked_spans

    if not isinstance(msg, str) or not msg:
        return []
    try:
        # The positions are read from a journal line: checked like the mask checks them (whole numbers in pairs, inside the
        # message), so no value JSON can hold (Infinity, NaN, a number of any size, a nested list, a dict) gets further.
        spans = checked_spans(values, len(msg))
        at = last.find(msg)
        if not spans or at < 0 or last.find(msg, at + 1) >= 0:
            return []
        return [[at + a, at + b] for a, b in spans]
    except Exception:  # noqa: BLE001 - positions that cannot be read are not used; the line is then read as before
        return []


def _rj_module_of(path: str) -> str:
    """A traceback frame's file as a module name: dotted from ``src/`` or from the installed packages' folder; any other file is
    ``<file>`` (its name could be the user's)."""
    parts = [x for x in re.split(r"[\\/]+", path) if x]
    if not parts or not parts[-1].endswith(".py"):
        return "<file>"
    parts[-1] = parts[-1][:-3]
    for anchor in ("site-packages", "dist-packages"):
        if anchor in parts:
            return ".".join(parts[len(parts) - parts[::-1].index(anchor):]) or "<file>"
    if "src" in parts:
        return ".".join(parts[len(parts) - 1 - parts[::-1].index("src"):])
    for i in range(len(parts) - 1, -1, -1):
        if re.fullmatch(r"python3(\.\d+)?", parts[i]):
            return ".".join(parts[i + 1:]) or "<file>"
    return "<file>"


def run_journal_traceback_reduced(text: str, deny: frozenset[str] = frozenset(), *, msg: Any = None, values: Any = ()) -> str:
    """Row 831: a traceback as the Diagnostics zip carries it: one ``module:function:lineno`` line a frame, in order, then its
    last line (the exception's class and words) through :func:`run_journal_text_scrubbed`. The source lines and the files'
    paths do not leave; a frame of a file outside the app and the installed packages is ``<file>:<function>``."""
    lines = [ln for ln in str(text).splitlines() if ln.strip()]
    frames = []
    for ln in lines:
        m = _RJ_FRAME.match(ln)
        if m:
            module = _rj_module_of(m.group("file"))
            # A function in a file that is not the app's or a package's is named by whoever wrote that file.
            ok = module != "<file>" and re.fullmatch(r"[<>\w.]{1,80}", m.group("fn"))
            frames.append(f"{module}:{m.group('fn') if ok else '<function>'}:{m.group('line')}")
    # Row 850: the last line repeats the error's message; the values the journal marked in the message are values there too.
    last_values = rj_last_line_values(msg, values, lines[-1]) if lines and values else []
    last = run_journal_text_scrubbed(lines[-1], limit=1000, deny=deny, values=last_values) if lines else ""
    return "\n".join([*frames[-60:], last])[:8000]


def _rj_os_family(os_name: Any) -> str | None:
    if not isinstance(os_name, str):
        return None
    low = os_name.lower()
    return next((f for f in _RJ_OS_FAMILIES if low.startswith(f)), None)


def _rj_prepared(v: Any, depth: int = 0, deny: frozenset[str] = frozenset()) -> Any:
    """Row 831: mask the free-text keys (:data:`_RJ_FREE_KEYS`) wherever they are, and add ``os_family`` beside a ``hardware``
    block's ``os``, BEFORE :func:`projected` runs; projected keeps a free-text key only because this has visited it."""
    if depth > 24:
        return None
    if isinstance(v, dict):
        out: dict[Any, Any] = {}
        # Row 850: the positions of a text's values (``msg_values`` beside ``msg``) go to the mask and are not written.
        positions = rj_values_keys(v)
        for k, x in v.items():
            if k in positions:
                continue
            if k in _RJ_FREE_KEYS and isinstance(x, str):
                out[k] = (
                    run_journal_traceback_reduced(x, deny=deny, msg=v.get("msg"), values=v.get("msg" + RJ_VALUES_SUFFIX))
                    if k == "traceback"
                    else run_journal_text_scrubbed(x, sql=k == "sql", deny=deny, values=v.get(k + RJ_VALUES_SUFFIX))
                )
            elif k == "unmeasured" and isinstance(x, list):
                # "kids: backoff", "psutil: ImportError": what the beat could not measure, in the app's words.
                out[k] = [run_journal_text_scrubbed(y, limit=200, deny=deny) if isinstance(y, str) else None for y in x[:64]]
            elif k in _RJ_FREE_KEYS and x is not None:
                out[k] = None  # a free-text key that holds a structure is not walked as text: withheld whole
            elif k == "hardware" and isinstance(x, dict):
                hw = _rj_prepared(x, depth + 1, deny)
                fam = _rj_os_family(x.get("os"))
                if fam:
                    hw["os_family"] = fam
                out[k] = hw
            else:
                out[k] = _rj_prepared(x, depth + 1, deny)
        return out
    if isinstance(v, list | tuple):
        return [_rj_prepared(x, depth + 1, deny) for x in v]
    return v


def run_journal_record_projected(rec: Any, counts: dict[str, int], deny: frozenset[str] = frozenset()) -> Any:
    """Row 831: ONE run-journal record (a summary, a listing row, a milestone or a beat) as the Diagnostics zip carries it:
    free text masked (:func:`_rj_prepared`), then :func:`projected` with :data:`_RJ_KEYS`; a stage line's name and a knobs
    line's enum-like words kept."""
    keys: dict[str, re.Pattern[str] | None] = _RJ_KEYS
    if isinstance(rec, dict):
        ev = rec.get("ev")
        if ev in _RJ_STAGE_EVENTS:
            keys = _RJ_STAGE_KEYS
        elif ev in _RJ_STEP_EVENTS:
            keys = _RJ_STEP_KEYS
        elif ev in _RJ_KNOB_EVENTS:
            enum_keys = {
                k: _RJ_KNOB_ENUM
                for k, x in rec.items()
                if isinstance(k, str) and isinstance(x, str) and k not in ("ev", "t")
            }
            keys = {**_RJ_KEYS, **enum_keys}
    return projected(_rj_prepared(rec, deny=deny), counts=counts, keys=keys)


#: Row 831: the run_begin fields that are the app's own (everything else on that line, a label, a destination, a source's name,
#: is the user's and feeds the deny-list).
_RJ_BEGIN_APP_KEYS = frozenset({"ev", "t", "el_s", "run_id", "kind", "pid", "hardware", "owner"})


def run_journal_private_words(summary: Any, raw: Any) -> frozenset[str]:
    """Row 831: the deny-list for the run-journal member (``vocab_mask.private_words``): the labels of ``runs[]`` and
    ``detail[]``, every string a ``run_begin`` line holds beyond the app's own fields (its label, its destination folder, a
    source's name), and each import-queue item's label and path. Read from what is in hand and the queue's memory; never
    raises (an unreadable queue adds nothing)."""
    from src.monitoring.vocab_mask import private_words

    texts: list[Any] = []
    if isinstance(summary, dict):
        for k in ("runs", "detail"):
            for r in summary.get(k) or ():
                if isinstance(r, dict):
                    texts.append(r.get("label"))
    if isinstance(raw, dict):
        for entry in raw.values():
            for rec in (entry.get("milestones") or ()) if isinstance(entry, dict) else ():
                if isinstance(rec, dict) and rec.get("ev") == "run_begin":
                    texts.append({k: v for k, v in rec.items() if k not in _RJ_BEGIN_APP_KEYS})
    try:
        from src.backup.import_queue import get_import_queue

        mgr = get_import_queue()
        with mgr._lock:
            texts += [{"label": it.get("label"), "path": it.get("path")} for it in mgr._items if isinstance(it, dict)]
    except Exception:  # noqa: BLE001, S110 - an unreadable queue adds no words; the allow-list still holds
        pass
    return private_words(*texts)


def run_journal_lines_projected(raw: Any, counts: dict[str, int], deny: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Row 831: ``runlog.raw_runs()`` as the Diagnostics zip carries it. Each line is projected ON ITS OWN (projected() writes a
    list longer than :data:`FIELD_IMPORT_MAX_LIST` as its length, and a run has thousands of beats), so the shape of a stall
    across the beats stays: the times, the counters, CPU, memory, swap, disk, WAL, the gate and the statement in flight. A run
    is keyed by its id only when the id has the run journal's own shape; a run under any other key is withheld and counted."""
    from src.monitoring.secret_scrub import scrubbed_value

    out: dict[str, Any] = {}
    if not isinstance(raw, dict):
        counts["other"] = counts.get("other", 0) + 1
        return out
    for rid, entry in raw.items():
        if not isinstance(rid, str) or not _FI_RUN_ID.match(rid) or scrubbed_value(rid) != rid:
            counts["keys"] = counts.get("keys", 0) + 1
            continue
        if not isinstance(entry, dict):
            out[rid] = run_journal_record_projected(entry, counts, deny)
            continue
        kept: dict[str, Any] = {}
        for k, v in entry.items():
            if k in ("milestones", "beats") and isinstance(v, list):
                kept[k] = [run_journal_record_projected(rec, counts, deny) for rec in v]
            elif k in _RJ_RAW_NOTES and isinstance(v, str):
                kept[k] = v
            else:
                kept[k] = run_journal_record_projected({k: v}, counts, deny).get(k)
        out[rid] = kept
    return out


def _planted_counts() -> dict[str, Any]:
    """Row 604 (R897): the counts of files a restore before 0.6 wrote that the app does not write. Counts only, never a name;
    a check that could not run says so by its class, never as zeros."""
    from src.backup.planted_check import counts_only, scan

    try:
        return counts_only(scan())
    except Exception as exc:  # noqa: BLE001 - the field file is still written; the check's failure is a fact in it
        return {"unread": type(exc).__name__}


def build_drain_status() -> dict[str, Any]:
    from src.api.backup_v2 import _REINDEX_RESUME_JOB

    counts: dict[str, int] = {}
    # The job's own state only. The route /api/backup/reindex-backlog/resume/status adds the backlog, a read of the corpus;
    # this file does not, so it is safe to save beside a running import.
    st = _REINDEX_RESUME_JOB.status()
    st.pop("backlog", None)
    entries = [projected(st, counts=counts)]
    return _fi_envelope(
        "drain-status",
        entries,
        counts,
        backlog="not read here: counting it reads the corpus",
        keyword_index_window=projected(keyword_index_window_status(), counts=counts),
    )


def keyword_index_window_status() -> dict[str, Any]:
    """Row 567 (R886): the keyword-index retry loop's own state, counts and one-word tokens only. No database is opened
    (the module docstring's rule), so whether a window is open is the loop's last pass, never a fresh read: ``running``
    is true while the process still asks, ``outcome`` is that pass's answer and ``reason`` why nothing rebuilds now."""
    from src.analytics import bulk_build

    st = bulk_build.retry_state()
    rebuilder = bulk_build._running_rebuilder()
    return {
        "running": st["running"],
        "passes": st["passes"],
        "interval_s": st["interval_s"],
        "at": st["last_pass_at"],
        "outcome": st["last_outcome"],
        "state": rebuilder or ("waiting" if st["running"] else "idle"),
        # A reason's shape has no underscore (``_FI_REASON``): "memory_and_disk" leaves as "memory and disk".
        "reason": None if (rebuilder or not st["running"]) else bulk_build.waiting_reason().replace("_", " "),
    }


@router.get("/field-run-journal")
def field_run_journal() -> JSONResponse:
    """The newest import and export runs' journals (summary, settings and size), projected and at most 200 KB."""
    return _fi_response(build_run_journal(), "field-run-journal")


@router.get("/field-import-reports")
def field_import_reports() -> JSONResponse:
    """The newest import reports (stage times, counts, engine stamps), projected and at most 200 KB."""
    return _fi_response(build_import_reports(), "field-import-reports")


@router.get("/field-drain-status")
def field_drain_status() -> JSONResponse:
    """The re-index drain's own metrics, including its rate against the store's size, projected and at most 200 KB."""
    return _fi_response(build_drain_status(), "field-drain-status")
