"""
Law change-tracking — baseline snapshot → per-change diff → honest flag.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Mirrors the Wikipedia tracker (``src/wiki/track.py``) for arbitrary legal documents
fetched through the **ethical, robots-fail-closed** fetcher. The first successful fetch
is the immutable **baseline** ("the law as it stood on date X"); every later fetch whose
*normalised visible text* differs records a :class:`LawRevision` carrying the byte delta,
a capped unified **diff** against the baseline, and an honest large-change flag (reusing
the wiki flagging thresholds — mutualisation). Nothing is interpreted; a change is
*surfaced*, never judged. A fetch error degrades **loudly** (recorded status), never
fabricated.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import urlsplit

from sqlalchemy import func, or_, update
from sqlalchemy import inspect as sa_inspect

from src.database.models import LawDocument, LawRevision, LawTextReturn
from src.database.write import is_integrity_error
from src.law.model import mint_lane_key
from src.law.page_screen import lost_most_of, notice_kind
from src.monitoring.secret_scrub import log_failure, record_text
from src.services.boilerplate import BOILERPLATE_STRIP_VERSION
from src.versioned.diff_bound import bounded_opcodes, trimmed_ends
from src.wiki.flagging import FlagResult, flag_revision

_LOG = logging.getLogger(__name__)

_MIN_TEXT = 200  # below this we treat extraction as failed, not a real document
_MAX_DIFF_LINES = 4000  # cap stored diff size (bounded, like the crawler)
# ``session.info`` key: ``(document id, the attempt's own time)`` of the document whose fetch last returned a result
# (see ``_back_off_after_crash``).
_FETCHED_KEY = "oo.law.track.fetched_document_id"
_WS_RE = re.compile(r"[ \t]+")
# Row 814: page furniture that carries the day's date and so changed the hash on every poll. Each pattern names ONE
# observed shape and replaces only its date, so every other word of the line still has to match. The UK portal's
# status line ("<Act> is up to date with all changes known to be in force on or before 23 November 2026."): its date
# moved daily, and back again, on unamended acts. A line holding nothing but a byte-order mark and an ISO date: a
# federal portal's "current to" date, extracted as its own line. Without the mark a lone date line is left alone: it
# can be the law's own (a schedule, an in-force date), and a change there must stay a revision.
# The month is one of the twelve English names in full, the only form the publisher's line was seen to use.
_UK_STATUS_DATE_RE = re.compile(
    r"(is up to date with all changes known to be in force on or before )\d{1,2} "
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{4}(?=\.)"
)
_BOM_DATE_LINE_RE = re.compile(r"^\ufeff[ \t]*\d{4}-\d{2}-\d{2}[ \t]*$", re.MULTILINE)


def _lines_of(soup) -> str:
    lines = [_WS_RE.sub(" ", ln).strip() for ln in soup.get_text("\n").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def page_text(html: str, *, legacy: bool = False) -> str:
    """Normalised visible text of an HTML page — a stable basis for change detection.

    Removes chrome the markup DECLARES to be chrome (see
    :mod:`src.services.boilerplate`) and collapses whitespace, so a real amendment
    produces a diff while cosmetic re-rendering does not.

    ``legacy=True`` reproduces the reading this function gave before the strip stage
    (script/style/nav/footer/header only). That is not a fallback: it is how
    :func:`check_document` tells "our extractor improved" from "the law changed" on the
    one poll where both could look identical.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover - bs4 is a core dependency
        return re.sub(r"<[^>]+>", " ", html)
    from src.services.boilerplate import strip_boilerplate, strip_enabled, strip_legacy

    soup = BeautifulSoup(html, "html.parser")
    if legacy or not strip_enabled():
        strip_legacy(soup)
    else:
        strip_boilerplate(soup)
    return _lines_of(soup)


def _without_dated_furniture(text: str) -> str:
    """``text`` with the date of each known piece of dated page furniture replaced by one placeholder (row 814).

    Used ONLY to ask whether two readings differ in anything but that furniture; what is stored is always the text as read.
    """
    text = _UK_STATUS_DATE_RE.sub(r"\1<date>", text)
    return _BOM_DATE_LINE_RE.sub("\ufeff<date>", text)


# Row 1278: difflib's matcher can cost time far beyond linear in the lines it compares (two
# crafted 10,000-line texts took 26 s of CPU, holding the GIL). The diff is aligned within the
# measured work bound of src/versioned/diff_bound.py (shared with the version views since row 1280);
# past it, the changed lines are counted instead (linear time) under notes that say so.
_COUNTED_GROUP = 100
_PREVIEW_LINES = 400  # what the Law tab and the AI summary's prompt read of a diff
_ALIGN_MAX_PARTS = 100_000  # changed parts between anchors (or a fifth of it needing the matcher) past which a law diff is counted
_ALIGN_MAX_LINES = 700_000  # lines between the first and last change, both texts, likewise

# The notes a counted diff carries, as whole '#' lines. They are fixed sentences, so the Law
# tab shows each one translated (app-gov-law.js renderDiff) and the reader marks them English.
COUNTED_DIFF_NOTE = (
    "# Counted, not aligned (the changed part is too large to align quickly): "
    "a passage that only moved is not shown."
)
COUNTED_ORDER_NOTE = "# Removed and added lines alternate in groups of 100, each in its text's order."
COUNTED_CUT_NOTE = "# More lines changed than are shown here."
_COUNTED_REORDER_ONLY = "# No line was added or removed: the text was only reordered."
COUNTED_NOTES = (COUNTED_DIFF_NOTE, COUNTED_ORDER_NOTE, COUNTED_CUT_NOTE, _COUNTED_REORDER_ONLY)
#: The whole stored diff of a text that was only reordered: notes, and no changed line.
REORDER_ONLY_DIFF = "\n".join([COUNTED_DIFF_NOTE, _COUNTED_REORDER_ONLY])

#: R1136: a revision that only reordered the text is FLAGGED with this reason, shown as
#: "reordered; order not compared" on every surface that lists or counts law changes, and
#: never as "no change": its byte delta is 0, yet a moved clause can change what a law says.
#: A row stored before the flag existed (0.7) is recognised by its diff, so every reader
#: goes through the helpers below rather than the stored columns alone.
REORDERED_REASON = "reordered"
#: The same for a revision whose diff was ALIGNED: its moved lines show as removed and added,
#: but its byte delta is 0 too, and it would otherwise be left out of every change list.
#: Shown as "lines moved; none added or removed".
MOVED_REASON = "moved"


def is_reorder_only(diff: str | None) -> bool:
    return diff == REORDER_ONLY_DIFF


def law_flag_reasons(flag_reasons: str | None, diff: str | None) -> list[str]:
    """The revision's flag reason codes, with REORDERED_REASON for a reorder-only diff."""
    reasons = [r for r in (flag_reasons or "").split(",") if r]
    if is_reorder_only(diff) and REORDERED_REASON not in reasons:
        reasons.append(REORDERED_REASON)
    return reasons


def law_reorder_kind(flag_reasons: str | None, diff: str | None) -> str | None:
    """REORDERED_REASON, MOVED_REASON, or None: whether the revision only moved lines."""
    reasons = law_flag_reasons(flag_reasons, diff)
    if REORDERED_REASON in reasons:
        return REORDERED_REASON
    return MOVED_REASON if MOVED_REASON in reasons else None


def law_is_flagged(flagged: object, diff: str | None) -> bool:
    return bool(flagged) or is_reorder_only(diff)


def law_reorder_clause():
    """SQL: a revision that only moved or reordered lines (0.7 rows by their diff)."""
    codes = func.coalesce(LawRevision.flag_reasons, "")
    return or_(
        func.coalesce(LawRevision.diff, "") == REORDER_ONLY_DIFF,  # never NULL, so ~ is safe
        ("," + codes + ",").contains("," + REORDERED_REASON + ","),
        ("," + codes + ",").contains("," + MOVED_REASON + ","),
    )


def law_change_clause():
    """SQL: a revision that is a change, one definition for every list and count of changes.

    A first capture is not one: the tracker writes it with a size change of 0 and no difference, and an amendment always with
    its difference, a text that was only moved or reordered included (R1136). Asking only whether the size moved missed every
    amendment that keeps the length of the text, such as «three years» becoming «seven years» (row 1478). ``diff_basis`` says
    the same, but not on rows older than that column, and SQLite reads through each version's whole text to reach it."""
    return or_(LawRevision.delta_bytes != 0, LawRevision.diff.isnot(None))


def law_flagged_clause():
    """SQL: a flagged revision, counting a reorder-only one recorded before R1136."""
    return or_(LawRevision.flagged.is_(True), LawRevision.diff == REORDER_ONLY_DIFF)


def _only_moved(old: str, new: str) -> bool:
    """The same lines, each the same number of times, in another order."""
    a, b = old.splitlines(), new.splitlines()
    return len(a) == len(b) and a != b and Counter(a) == Counter(b)


def _counted_changes(old: list[str], new: list[str], c_old: Counter[str], c_new: Counter[str]) -> list[str]:
    """A counted diff: its notes, then removed and added lines found by counting.

    A line present in both texts the same number of times is not reported, so a line that only
    MOVED is not shown, where an aligned diff would show it removed and added. Removed and added
    lines alternate in groups of 100, each kind in its own text's order, so a view that shows only
    the first few hundred lines (the Law tab, the AI summary's prompt) still sees both kinds. When
    both kinds exceed half the room left, each gets half; a cut says so in a note.
    """
    # Comprehensions, not Counter's own subtraction, which took 1.1 s on 350,000 distinct lines.
    extra_old = Counter({line: c - c_new.get(line, 0) for line, c in c_old.items() if c > c_new.get(line, 0)})
    extra_new = Counter({line: c - c_old.get(line, 0) for line, c in c_new.items() if c > c_old.get(line, 0)})
    n_old, n_new = sum(extra_old.values()), sum(extra_new.values())
    if not n_old and not n_new:
        return [COUNTED_DIFF_NOTE, _COUNTED_REORDER_ONLY]
    notes = [COUNTED_DIFF_NOTE]
    if n_old and n_new:
        notes.append(COUNTED_ORDER_NOTE)
    room = _MAX_DIFF_LINES - len(notes)
    if n_old + n_new > room:
        notes.append(COUNTED_CUT_NOTE)
        room -= 1
    take_old = min(n_old, max(room - n_new, room // 2))
    take_new = min(n_new, room - take_old)

    def picked(lines: list[str], extra: Counter[str], sign: str, take: int) -> list[str]:
        out: list[str] = []
        for line in lines:
            if len(out) >= take:
                break
            if extra[line] > 0:
                extra[line] -= 1
                out.append(sign + line)
        return out

    removed = picked(old, extra_old, "-", take_old)
    added = picked(new, extra_new, "+", take_new)
    body: list[str] = []
    for i in range(0, max(len(removed), len(added)), _COUNTED_GROUP):
        body += removed[i:i + _COUNTED_GROUP] + added[i:i + _COUNTED_GROUP]
    return notes + body


def _diff(baseline: str, new: str) -> str:
    """A capped diff of baseline → new: added and removed lines only, or, when it was counted
    rather than aligned, the same preceded by '#' note lines (COUNTED_NOTES). An aligned diff past
    the cap is cut evenly between the two kinds under COUNTED_CUT_NOTE, and a replaced block
    alternates its removed and added lines in groups of 100; when the first 400 lines would still
    hold one kind only, the two kinds alternate across the whole diff. Past _ALIGN_MAX_PARTS
    changed parts, or a fifth of that needing the matcher, or _ALIGN_MAX_LINES lines between the first and last change, it is counted."""
    old_lines, new_lines = baseline.splitlines(), new.splitlines()
    # Each changed part between anchors costs fixed work around the matcher (700,000 one-line
    # changes took 12 s and 1 GB): past _ALIGN_MAX_PARTS of them the diff is counted instead,
    # and so is a span between the first and last change past _ALIGN_MAX_LINES, before even
    # the anchors are found (the largest codes, about 300,000 lines a side, stay under it).
    start, end = trimmed_ends(old_lines, new_lines)
    span = len(old_lines) + len(new_lines) - 2 * (start + end)
    opcodes = (bounded_opcodes(old_lines, new_lines, autojunk=True, max_parts=_ALIGN_MAX_PARTS)
               if span <= _ALIGN_MAX_LINES else None)
    if opcodes is None:
        old_mid = old_lines[start:len(old_lines) - end]
        new_mid = new_lines[start:len(new_lines) - end]
        _LOG.info("law diff: %d x %d changed lines, counted rather than aligned", len(old_mid), len(new_mid))
        return "\n".join(_counted_changes(old_mid, new_mid, Counter(old_mid), Counter(new_mid)))
    # Taken from the opcodes, never from printed unified lines: a removed "-- note" prints as
    # "--- note" and would be mistaken for a file header.
    n_old = sum(i2 - i1 for tag, i1, i2, _, _ in opcodes if tag in {"replace", "delete"})
    n_new = sum(j2 - j1 for tag, _, _, j1, j2 in opcodes if tag in {"replace", "insert"})
    notes: list[str] = []
    take_old, take_new = n_old, n_new
    if n_old + n_new > _MAX_DIFF_LINES:
        # Cut evenly, as a counted diff is, and say so: cutting the tail would keep only the
        # removals of a large rewrite.
        notes.append(COUNTED_CUT_NOTE)
        room = _MAX_DIFF_LINES - 1
        take_old = min(n_old, max(room - n_new, room // 2))
        take_new = min(n_new, room - take_old)
    changed: list[str] = []
    all_removed: list[str] = []
    all_added: list[str] = []
    for tag, i1, i2, j1, j2 in opcodes:
        removed = ["-" + line for line in old_lines[i1:i2]] if tag in {"replace", "delete"} else []
        added = ["+" + line for line in new_lines[j1:j2]] if tag in {"replace", "insert"} else []
        removed, added = removed[:take_old], added[:take_new]
        take_old -= len(removed)
        take_new -= len(added)
        all_removed += removed
        all_added += added
        # A large replaced block alternates its removed and added lines in groups of 100, so a
        # view of the first few hundred lines (the Law tab, the AI prompt) sees both kinds.
        for k in range(0, max(len(removed), len(added)), _COUNTED_GROUP):
            changed += removed[k:k + _COUNTED_GROUP] + added[k:k + _COUNTED_GROUP]
        if not take_old and not take_new:
            break
    head = changed[:_PREVIEW_LINES - len(notes)]  # the Law tab's 400 lines include the notes
    if all_removed and all_added and not (any(x[0] == "-" for x in head) and any(x[0] == "+" for x in head)):
        # Removals and additions far apart (a block deleted here, another added there): the
        # first lines would hold one kind only, so the two kinds alternate across the whole diff.
        changed = []
        for k in range(0, max(len(all_removed), len(all_added)), _COUNTED_GROUP):
            changed += all_removed[k:k + _COUNTED_GROUP] + all_added[k:k + _COUNTED_GROUP]
    return "\n".join(notes + changed)


def _document_text(result, *, retrieved_on: str | None = None, only_format: str | None = None) -> tuple[str | None, str, object | None]:
    """The document's normalised visible text, an honest status, and the parse behind it.

    THE THIRD ELEMENT IS THE L0 DATE FIX (Q917). Until 2026-09-18 this function
    returned ``parsed.text`` and dropped the :class:`~src.law.adapters.ParsedLaw`
    it came from, so the three dates the adapter had already read -- the whole
    reason the date discipline in its package docstring exists -- reached nothing
    that could store them, and the reader's only date was the day we captured the
    document. It is ``None`` for every non-CLML body, which is the honest state:
    an HTML page states no dates this adapter can read, and inventing one from the
    fetch is exactly the collapse the discipline forbids.

    A PDF body (detected by the ``%PDF`` magic bytes or the content-type) is
    routed to the optional PDF extractor, which returns ``(None, reason)`` for a
    scanned / encrypted / mis-decoded file — degrade LOUDLY, never a fabricated
    body.

    A CLML body (legislation.gov.uk's structured XML, served at ``.../data.xml``)
    is READ rather than reconstructed. ``src/law/adapters/clml.py`` was written
    for exactly this — adapter #1 of the law brief's S6, ruled adapter-first —
    and until 2026-09-09 it had no caller at all: ``track.py`` sent every
    non-PDF body through the HTML boilerplate strip, so a document available as
    marked-up law was reduced by guessing which parts of a web page were chrome.

    THE ADAPTER IS ITS OWN GATE, which is why this branch can be attempted on
    any XML-ish body. ``parse_clml`` refuses a root element it does not know
    ("an HTML error page, a search result, a redirect notice — all parse as
    'some XML'"), refuses malformed or unsafe XML, and refuses when recovered
    text falls below ``TEXT_RECOVERY_FLOOR``. Nothing is decided
    from the URL: a host allow-list would send the site's own HTML pages into an
    XML parser and would miss the same markup served from anywhere else.

    A REFUSED LAW FILE IS REFUSED (row 1602). Where the body's first element is the one the
    reader reads, or the file is unsafe and its first element cannot be told, nothing is returned but the reader's reason: read as a
    web page it was stored as "ok", with the publisher's metadata in it and, for a file cut off
    on the way, with half of the law gone. Any other XML (an XHTML page, a format this app has
    no reader for) is read as a page, as before.

    A gesetze-im-internet act (``/<abbr>/xml.zip``, or the XML inside it) is read by
    ``src/law/adapters/gii.py`` the same way, with status ``"gii"``. Its archive is
    recognised on the RAW bytes, because the text decode has already destroyed them, and
    an archive the adapter refuses is NOT sent to the HTML path: compressed bytes decoded
    as text are not a page, and storing them as the law would fabricate a body.

    The status is ``"clml"``, deliberately NOT ``"ok"``. The caller uses
    ``reason == "ok"`` to decide whether it holds HTML worth re-checking for an
    extractor change; XML has no chrome to strip, so claiming "ok" here would
    put a structured document through a comparison written for web pages.

    ``only_format`` (a collection asks for one kind of file): anything else is refused before the slower readers are tried, so a
    long error page in place of the file costs nothing.
    """
    raw = getattr(result, "raw_content", None)
    content_type = getattr(result, "content_type", "") or ""
    from src.ingest.pdf import looks_like_pdf

    if only_format is None and looks_like_pdf(raw, content_type=content_type):
        from src.ingest.pdf import extract_pdf_text

        pdf_text, pdf_reason = extract_pdf_text(raw)
        return pdf_text, pdf_reason, None

    # A gesetze-im-internet act (Q925 = a's second adapter): its ``xml.zip`` arrives as
    # bytes the text decode has already destroyed, so it is recognised on the RAW bytes,
    # and the same act's bare XML by ``<dokumente`` as its first element. Unlike CLML's, a
    # refusal here does NOT fall through to the HTML path (see the except clause below).
    from src.law.adapters.gii import first_element, looks_like_gii

    is_zip = is_zip_body(result)
    gii_body = raw if is_zip else result.content
    if gii_body is not None and looks_like_gii(gii_body):
        from src.law.adapters import AdapterRefusal
        from src.law.adapters.gii import parse_gii

        try:
            parsed = parse_gii(gii_body, retrieved_on=retrieved_on)
        except AdapterRefusal as exc:
            # Stored as nothing, with the adapter's own reason, in both shapes. An archive
            # has no HTML reading to fall back to (its decoded "text" is compressed bytes).
            # A body whose first element IS <dokumente> (the pre-check asks exactly that) is
            # not a web page either: read as HTML it would be stored with its footnotes and
            # table of contents as "ok", and the day the adapter read it again that change
            # of reading would be recorded as an amendment.
            shape = "zip archive" if is_zip else "XML"
            return None, f"gesetze-im-internet {shape} refused: {record_text(exc, limit=150)}", None
        except Exception as exc:  # noqa: BLE001 - an adapter must never break tracking
            log_failure(_LOG, "law: gii adapter raised", exc, level=logging.WARNING)
            return None, f"{'zip archive' if is_zip else 'XML'} could not be read by the gesetze-im-internet adapter", None
        else:
            return parsed.text, "gii", parsed
    if only_format is not None:
        return None, f"no usable text extracted: the site did not answer with this law's {only_format} file", None

    body = result.content
    root = first_element(body[:_XML_HEAD].lstrip("\ufeff")) if isinstance(body, str) else None
    is_clml = root == "legislation"
    if is_clml or _looks_like_xml(body, content_type=content_type):
        from src.law.adapters import AdapterRefusal
        from src.law.adapters.clml import parse_clml

        try:
            parsed = parse_clml(body, retrieved_on=retrieved_on)
        except AdapterRefusal as exc:
            if is_clml or (root is None and exc.reason == "unsafe xml refused"):
                return None, f"no usable text: UK law XML refused: {record_text(exc, limit=150)}", None
        except Exception as exc:  # noqa: BLE001 - an adapter must never break tracking
            log_failure(_LOG, "law: CLML adapter raised", exc, level=logging.WARNING)
            if is_clml:
                return None, "no usable text: the UK law XML could not be read by its adapter", None
        else:
            return parsed.text, "clml", parsed

    return page_text(body), "ok", None


#: How much of a body is read to find its first element.
_XML_HEAD = 20_000


def is_zip_body(result) -> bool:
    raw = getattr(result, "raw_content", None)
    return isinstance(raw, bytes | bytearray) and bytes(raw[:4]) == b"PK\x03\x04"


def _looks_like_xml(body, *, content_type: str) -> bool:
    """Cheap pre-check so an ordinary HTML page is never handed to an XML parser.

    Deliberately permissive on the content type (a server may send
    ``text/plain`` for a ``.xml``) and deliberately strict on the body: it must
    actually START with a declaration or a tag. ``parse_clml`` does the real
    deciding; this only avoids paying for a parse on every web page.
    """
    if not isinstance(body, str) or not body:
        return False
    head = body.lstrip()[:200].lower()
    if not head.startswith(("<?xml", "<legislation", "<clml")):
        return False
    return "html" not in (content_type or "").lower() or "xml" in (content_type or "").lower()


def _adapter_date(parsed: object | None, field: str) -> str | None:
    """One date off a :class:`~src.law.adapters.ParsedLaw`, or ``None``.

    ``None`` here always means *the document did not state it* — there is no fallback
    chain between the three dates, which is the whole point of the adapter's date
    discipline: falling back is how a capture date becomes a publication date.
    """
    if parsed is None:
        return None
    value = getattr(parsed, field, None)
    return value if isinstance(value, str) and value.strip() else None


def _measured(base_text: str, text: str) -> tuple[int, str, FlagResult]:
    """The size change, the difference and the flag of one text read after another."""
    delta = len(text) - len(base_text)
    flag = flag_revision(delta_bytes=delta)
    diff = _diff(base_text, text)
    if is_reorder_only(diff):
        flag.flagged = True
        flag.reasons.append(REORDERED_REASON)
    elif delta == 0 and _only_moved(base_text, text):
        # Aligned, the moved lines show as removed and added; flagged so no list that skips a
        # 0 byte delta leaves it out (R1136).
        flag.flagged = True
        flag.reasons.append(MOVED_REASON)
    return delta, diff, flag


def _return_of(
    session, doc: LawDocument, seen: LawRevision, text: str, now: datetime, checked_before: datetime | None
) -> LawTextReturn | None:
    """Row 1531: the law reads again as a text already in its history. That is a change like any other, and ``law_revisions``
    cannot hold it (one row per text), so it gets a row of its own that names the two texts and copies neither.

    Called before the document is moved to ``seen``: the text it leaves is the one it still holds. The two texts are compared here
    with nothing written yet, and the caller adds the row, so the return and the document's new state are stored together or not
    at all. ``None``: there is no return to tell."""
    left, base_text, basis = _diff_anchor(session, doc)
    if base_text == text:
        return None
    # Another library, joined to this one, may have told of this very return: it saw it after this one's last check of the law.
    newest = (
        session.query(LawTextReturn.revision_id, LawTextReturn.observed_at)
        .filter(LawTextReturn.document_id == doc.id, LawTextReturn.observed_at <= now)  # a day still to come tells of nothing seen
        .order_by(LawTextReturn.observed_at.desc(), LawTextReturn.id.desc()).first()
    )
    if (
        newest is not None and newest.revision_id == seen.id
        and checked_before is not None and _naive_utc(newest.observed_at) > _naive_utc(checked_before)
        and session.query(LawRevision.id).filter(
            LawRevision.document_id == doc.id, LawRevision.observed_at > newest.observed_at).first() is None
    ):
        return None
    delta: int | None = None
    reasons = None
    if basis != "baseline":  # what the law read just before is known; the first capture is not that text
        delta, _shown_on_demand, flag = _measured(base_text, text)
        reasons = flag.reasons_csv() if flag.flagged else None
    return LawTextReturn(
        document_id=doc.id, observed_at=now, revision_id=seen.id,
        from_revision_id=left.id if (left is not None and basis == "previous" and left.id != seen.id) else None,
        delta_bytes=delta, flag_reasons=reasons,
    )


def _diff_anchor(session, doc: LawDocument) -> tuple[LawRevision | None, str, str]:
    """The revision a new change is measured against, the text to measure against, and
    the NAME of that anchor.

    Q917 anchors a change on the PREVIOUS revision. Three things stop that being a
    one-liner, and each produces a DIFFERENT recorded basis rather than a silent fallback.

    ``"previous"`` — the ordinary case: the previous revision's stored ``full_text``, and
    ``diff_base_revision_id`` names it. ``latest_text_revid`` is the document's own pointer
    at its newest revision and is the right first question; it can be NULL on a document
    baselined before that column shipped, so the newest row by ``(observed_at, id)`` is the
    fallback. Ordering on ``id`` as well as ``observed_at`` matters — two revisions can
    share an observed instant, and ``ORDER BY observed_at`` alone then returns whichever
    the planner likes, which is a resume-cursor-shaped hazard on a table that grows.

    ``"previous-text"`` — the document's materialised ``latest_text`` differs from every
    stored revision's text. This is the RE-EXTRACTION path directly above: when the
    boilerplate strip improves, the tracker deliberately records NO revision (nothing was
    amended) and re-baselines, so the text the document held before this change is real
    and correct while no revision reproduces it byte for byte. Anchoring on the stale
    revision instead would charge the next genuine amendment with the chrome the strip
    removed. ``diff_base_revision_id`` is NULL here because there is honestly no revision
    to name.

    ``"baseline"`` — neither is available: the previous revision carries no stored
    ``full_text`` (a row from before that column shipped) and the document has no
    materialised latest text either. The baseline is a different quantity and saying so is
    the whole reason the basis is stored.

    Returns ``(previous_revision_or_None, text_to_measure_against, basis)``.
    """
    prev: LawRevision | None = None
    if doc.latest_text_revid:
        prev = session.query(LawRevision).filter_by(id=doc.latest_text_revid).first()
    if prev is None or prev.document_id != doc.id:
        prev = (
            session.query(LawRevision)
            .filter_by(document_id=doc.id)
            .order_by(LawRevision.observed_at.desc(), LawRevision.id.desc())
            .first()
        )
    if prev is not None and prev.full_text is not None:
        if doc.latest_text is None or doc.latest_text == prev.full_text:
            return prev, prev.full_text, "previous"
        return prev, doc.latest_text, "previous-text"
    if doc.latest_text is not None:
        return prev, doc.latest_text, "previous-text"
    return prev, (doc.baseline_text or ""), "baseline"


def baseline_diff(doc: LawDocument, revision: LawRevision) -> dict:
    """The baseline comparison as a DERIVED view, computed on demand (Q917).

    The stored ``diff``/``delta_bytes`` measure a revision against the one before it, which
    is the question a reader of an amendment history asks. "How far has this document
    moved since we first saw it" is a different and also useful question, and it needs no
    second stored column: both texts are already on disk, so it is derived here.

    REFUSES RATHER THAN GUESSES. A revision with no stored ``full_text`` (recorded before
    that column shipped) cannot be compared to anything, and a document with no captured
    baseline has nothing to compare against — each returns ``available: False`` with the
    reason named, never a diff of one side against the empty string, which would render as
    "the entire document was added".
    """
    if revision.full_text is None:
        return {
            "available": False,
            "reason": "this revision was recorded before the full text of each version was stored",
        }
    if doc.baseline_text is None:
        return {"available": False, "reason": "no baseline text has been captured for this document"}
    return {
        "available": True,
        "delta_bytes": len(revision.full_text) - len(doc.baseline_text),
        "diff": _diff(doc.baseline_text, revision.full_text),
        "method": (
            "Derived on demand: this version's stored text compared with the document's "
            "immutable baseline. The amendment history above measures each change against "
            "the version before it, which is a different quantity."
        ),
    }


def _ingest_to_corpus(session, doc: LawDocument, extractor) -> None:
    """Ingest the document's newest text into the corpus (laws are Articles too).

    Best-effort by construction: the text + revision are ALREADY committed before
    this runs, so a corpus-sync failure must NEVER block or roll back tracking —
    it is rolled back locally and logged (the wiki-corpus pattern).
    """
    try:
        from src.law.corpus import sync_law_to_corpus

        sync_law_to_corpus(session, doc, extractor=extractor)
    except Exception as exc:  # noqa: BLE001 - corpus ingest is best-effort, never blocks tracking
        session.rollback()
        log_failure(_LOG, f"law corpus ingest failed for doc {doc.id}", exc, level=logging.WARNING)


def _repair_library_copy(session, doc: LawDocument, extractor) -> None:
    """An unchanged reading gives the law its library article back where that article is missing or holds an older text: another law took
    it over (row 1373), or the text was stored and the copy then failed, or the app was closed in between."""
    from src.law.corpus import library_copy_is_behind

    if library_copy_is_behind(session, doc):
        _ingest_to_corpus(session, doc, extractor)


def _record_lane(doc: LawDocument, revision: LawRevision | None, parsed: object | None) -> str:
    """Mirror this pass into ``law.db``'s metadata model, and never let it break tracking.

    Imported lazily: the lane opens a second encrypted database, and ``track.py`` is on
    the collect path of an install that may never have tracked a law. The bridge itself
    returns a named outcome rather than raising -- see ``src/law/lane_sync.py`` for why
    the corpus write is the primary record and this one is not.
    """
    from src.law.lane_sync import record_document

    provisions = getattr(parsed, "provisions", None)
    return record_document(doc, revision, parsed, provisions=provisions)


#: A connection that DID open, then failed: the request left, so the check happened and its back-off stands (R293).
_REQUEST_LEFT_MARKERS = ("Connection aborted", "BadStatusLine", "Read timed out", "RemoteDisconnected")


def _no_answer_text(status: str | None) -> bool:
    """Does this failure say that nothing came back from the site: no name, no connection, no robots.txt answer?"""
    from src.ingest.fetch_verdict import classify_fetch_failure
    from src.ingest.pipeline import (
        _ENTRY_NO_ANSWER_REASONS,
        _ROBOTS_UNREACHABLE,
        _TLS_REFUSAL_MARKERS,
    )

    text = status or ""
    if any(m in text for m in (*_REQUEST_LEFT_MARKERS, *_TLS_REFUSAL_MARKERS)):
        return False
    return classify_fetch_failure(text) in _ENTRY_NO_ANSWER_REASONS or _ROBOTS_UNREACHABLE in text


def _got_no_answer(detail: str) -> bool:
    """:func:`_no_answer_text`, while no feed and no law was read in the last minutes: with the network seen working, a site that does not
    answer is the site's own failure and keeps its check time (the feed back-off's rule, row 454)."""
    from src.ingest.pipeline import _network_seen_working

    return _no_answer_text(detail) and not _network_seen_working()


def track_document(
    session, fetcher, doc: LawDocument, *, extractor=None, move_to: str | None = None, only_format: str | None = None, redirect_scope=None
) -> dict:
    """Fetch one tracked legal document and record a baseline or a change. Honest status.

    On a successful baseline / change / revert (and a first-time backfill on an
    unchanged poll) the document's NEWEST text is materialised on the document
    (``latest_text`` / ``latest_text_revid``) and, for a new version, stored in
    full on the :class:`LawRevision` (``full_text``) — the versioned-sources
    model (a law = an Article + a linked revision/audit trail). The text is then
    ingested into the corpus through the one ``index_article`` hook.

    ``move_to`` is the address the catalogue now names for this document (R753, see
    :func:`_move_format`); the batch trackers read it from ``previous_urls`` once per pass.
    ``only_format`` (``"gii"``) refuses anything that format's own reader did not read: a law collected in number is never
    stored from a web page, so an error page cannot become one (:mod:`src.law.collect`).
    ``redirect_scope`` is the fetcher's: which addresses a redirect may lead to.
    """
    from src.ingest import (
        CrawlDelayDeferred,
        FetchError,
        RobotsDisallowed,
        RobotsUnavailable,
        TransportChanged,
        kill_switch_engaged_since,
        kill_switch_epoch,
    )
    from src.ingest.fetch_verdict import KILL_SWITCH_REFUSAL, KILL_SWITCH_REFUSAL_HEAD
    from src.ingest.pdf import reader_ended
    from src.ingest.pipeline import _note_feed_read

    now = datetime.now(UTC)
    # A marker belongs to ONE attempt: cleared before anything that can fail, so no earlier fetch (a real failed request
    # commits a NEW time and leaves the marker alone) may vouch for this one (R294).
    session.info.pop(_FETCHED_KEY, None)
    # ``last_checked_at`` says a check HAPPENED; ``last_status`` says how the latest ATTEMPT ended.
    # The two part company when no request was made (the kill switch refused it, or the host's
    # own Crawl-delay put the fetch off): the attempt is recorded in the status, but stamping the
    # time would read as a check on every surface that shows it, and the 24 h gate in
    # ``auto_track_due`` would then keep the document away for a day (R293).
    prior_checked_at = doc.last_checked_at
    doc_status_before = doc.last_status
    doc.last_checked_at = now
    # Before the request: a Stop pressed and cleared again inside it reads as engaged afterwards (R614), so a check the
    # operator's Stop cut short is not stamped as the document's check. The window is the whole fetch() call, waits
    # included (the host lock, a Crawl-delay, a retry back-off): a real failure that shares it with a Stop is asked again
    # next pass rather than backed off, the conservative side.
    epoch = kill_switch_epoch()
    try:
        # require_html=False so an official-gazette PDF is not rejected up front;
        # keep_bytes so the PDF extractor sees the real bytes (the text decode
        # destroys them). Both are additive — a fetcher double without keep_bytes
        # simply won't set raw_content, and the HTML path is unchanged.
        kept_to = {} if redirect_scope is None else {"redirect_scope": redirect_scope}
        result = fetcher.fetch(doc.url, require_html=False, keep_bytes=True, **kept_to)
    # BEFORE FetchError, which it inherits from: a deferral is not a failure (S04-13 S2, Q1013 = a).
    except CrawlDelayDeferred as exc:
        doc.last_checked_at = prior_checked_at
        # "deferred: ..." is its own verdict (R406, Q1013 = a): ``_verdict_of`` (src/api/law.py) reads the prefix, the Law
        # table and the coverage report badge it as a deferral, and the "Track changes now" toast counts it. A row stored
        # before R406 says "fetch error: Crawl-delay ..." and stays an error until its next check rewrites it: builds before
        # #1541 wrote the same text for a failed request whose retry met a long Crawl-delay, so the text cannot tell them apart.
        doc.last_status = f"deferred: {record_text(exc)}"
        session.commit()
        return {"document_id": doc.id, "status": "deferred", "detail": record_text(exc)}
    except FetchError as exc:
        # A real failed request keeps its stamp (a back-off); a refusal by the switch made none. The switch
        # decides (a request already in flight when Stop was pressed fails with its own wording; engaged now,
        # or engaged and cleared again since the request began, R614), and so
        # does the fetcher's own refusal sentence (the switch may have been cleared again by now). That
        # sentence is matched at the START of the text, never as a substring: a real failure's text carries
        # a URL, a redirect target or a server's status line, and a gazette whose address says "kill switch"
        # must not read as a refusal that made no request (R293 read 2). The words are the fetcher's own
        # (``KILL_SWITCH_REFUSAL``, raised by name at every site); a fetch error is "a refusal that made no
        # request" only when its text STARTS with the head of that sentence.
        mode_changed = isinstance(exc, TransportChanged)
        offline = mode_changed or record_text(exc).startswith(KILL_SWITCH_REFUSAL_HEAD)
        # Row 1375: a name that did not resolve or a connection that never opened is no check either, while nothing says this
        # machine's network was working: five such passes used up the day of all 23 laws, whose sites were never asked.
        no_answer = not offline and _got_no_answer(record_text(exc))
        if offline or no_answer or kill_switch_engaged_since(epoch):
            doc.last_checked_at = prior_checked_at
        if not mode_changed:  # row 1349: a change of the fetch mode leaves the document exactly as it was
            doc.last_status = f"fetch error: {record_text(exc)}"
        session.commit()
        out = {"document_id": doc.id, "status": "error", "detail": record_text(exc)}
        if offline:
            if mode_changed:
                out["fetch_mode_changed"] = True  # the form that added the law says why it was not read (row 1349)
            out["offline"] = True  # the kill switch refused it: not the document's failure (the tallies count it apart)
        elif isinstance(exc, RobotsDisallowed):
            # Row 283 (row 72): the site's own robots.txt forbids this address, so nothing was requested. A label over the
            # exception the fetcher already raised, never a change to what it fetches; the tallies count it apart so a
            # caller can name it "blocked by the site's robots.txt" instead of a failure.
            out["robots"] = "blocked"
        elif isinstance(exc, RobotsUnavailable):
            out["robots"] = "unread"  # robots.txt could not be read, so the fetch was refused (fail closed): not the site's rule
        if no_answer:
            out["no_answer"] = True  # still counted as the failure it is; the caller asks that host no more in this pass
        return out
    except Exception as exc:  # noqa: BLE001 - record, never crash the batch
        # the socket-level airplane guard raises an OSError, not a FetchError; engaged now or since the request began (R614)
        if kill_switch_engaged_since(epoch):
            doc.last_checked_at = prior_checked_at
        doc.last_status = f"error: {record_text(exc)}"
        session.commit()
        return {"document_id": doc.id, "status": "error", "detail": record_text(exc)}

    # a request was made and answered: a crash from here on is a failed check (R294); the time lets the back-off tell
    # a crash that left this attempt's outcome committed from one that did not
    session.info[_FETCHED_KEY] = (doc.id, now)
    _note_feed_read()  # row 1375: the network was up a moment ago, so a site that gives no answer next is that site's failure
    text, reason, parsed = _document_text(result, retrieved_on=now.date().isoformat(), only_format=only_format)
    if not text and reader_ended(reason) and kill_switch_engaged_since(epoch):
        # Row 1337: going offline ends the reader of a fetched PDF. That is not the document's failure: as above, the check is not stamped as made.
        doc.last_checked_at = prior_checked_at
        doc.last_status = f"fetch error: {KILL_SWITCH_REFUSAL}"
        session.commit()
        return {"document_id": doc.id, "status": "error", "detail": KILL_SWITCH_REFUSAL, "offline": True}
    # Kept for the extractor-change check below. Only HTML has chrome to strip, so a
    # PDF body leaves this None and the check is simply skipped -- never a re-baseline
    # decided on a comparison we could not make.
    raw_html = result.content if reason == "ok" else None
    # An act of one short paragraph is a whole law: the German reader has its own floor, against what the file holds.
    if not text or (len(text) < _MIN_TEXT and reason != "gii"):
        # Degrade loudly: a scanned/encrypted/mis-decoded PDF (or too-short HTML)
        # records WHY and stores NO body — never a fabricated one.
        doc.last_status = reason if reason != "ok" else "no usable text extracted"
        session.commit()
        return {"document_id": doc.id, "status": "empty", "detail": doc.last_status}

    # Row 1372: a page that says it is a cookie wall, a bot check or a maintenance notice is not the law, however long it is.
    notice = notice_kind(text) if raw_html is not None else None
    if notice is not None:
        doc.last_status = f"no usable text extracted: the site answered with a {notice} page, not the law"
        session.commit()
        return {"document_id": doc.id, "status": "empty", "detail": doc.last_status}

    h = hashlib.sha256(text.encode("utf-8")).hexdigest()

    # L0 defect 3 (Q917): the adapter's dates reach storage. FILL-A-NULL on the document,
    # because a later parse stating a DIFFERENT enactment date is two readings disagreeing
    # and picking the newer one silently would re-date a statute. `valid_on` is per-version
    # and is written on the revision below, where it describes the text it came from.
    valid_on = _adapter_date(parsed, "valid_on")
    enacted_on = _adapter_date(parsed, "enacted_on")
    if enacted_on and not doc.enacted_on:
        doc.enacted_on = enacted_on

    # Q905 = a's second clause: "an observed snapshot without official dating becomes a
    # version dated by observation and labelled so". The LABEL is what makes the fallback
    # honest -- without it a surface reading `valid_on or observed_at` would print a
    # capture date as a consolidation date, which is the fabrication the ruling names.
    valid_on_dating = "official" if valid_on else "observed"

    # The stable link into `law.db`. Minted ONCE per document and kept: a new key on a
    # later pass would orphan the identity group, the licence and the provenance this
    # document already has. See src/law/lane_models.py for why it is a string.
    if not doc.lane_key:
        doc.lane_key = mint_lane_key()

    # First sighting → immutable baseline + a baseline revision (delta 0, not flagged).
    if doc.baseline_text is None:
        doc.baseline_text = text
        doc.baseline_hash = h
        doc.last_hash = h
        doc.last_size = len(text)
        doc.last_status = "baseline captured"
        doc.latest_text = text  # the CURRENT text, shown without replaying diffs
        rev = LawRevision(
            document_id=doc.id,
            observed_at=now,
            content_hash=h,
            size=len(text),
            delta_bytes=0,
            full_text=text,  # the exact baseline text, locally reconstructable
            flagged=False,
            # "first", never "baseline". They are different facts and one value cannot
            # carry both: on a LATER row "baseline" means "measured against the first
            # capture" (the fallback when the previous revision has no stored text),
            # while this row IS that first capture and has nothing earlier to measure
            # against at all. Reusing the value would put two meanings under one key on
            # the exact column added to stop that happening.
            diff_basis="first",
            valid_on=valid_on,
            valid_on_dating=valid_on_dating,
            lane_key=mint_lane_key(),
        )
        session.add(rev)
        try:
            session.flush()  # materialise rev.id so latest_text_revid can anchor it
            doc.latest_text_revid = rev.id
            session.commit()
        except Exception as exc:  # noqa: BLE001 - is_integrity_error is the precise discriminator
            # Audit finding 2026-07-17: `except IntegrityError` (sqlalchemy.exc) never
            # matched on the encrypted (sqlcipher3) store, whose driver raises its OWN
            # unwrapped exception class -- the same cross-driver divergence already
            # fixed for is_locked_error/classify_restore_error/_is_integrity_error.
            # A genuinely unexpected failure must still surface, never be swallowed.
            if not is_integrity_error(exc):
                raise
            # This (document_id, content_hash) baseline revision already exists (a
            # concurrent pass or a re-process). IDEMPOTENT: roll back the poisoned
            # transaction so it can NEVER roll back the whole scrape pass, then cache
            # the baseline so the next pass takes the fast "unchanged" path.
            session.rollback()
            doc.baseline_text = text
            doc.baseline_hash = h
            doc.last_checked_at = now
            doc.last_hash = h
            doc.last_size = len(text)
            doc.last_status = "baseline already recorded"
            doc.latest_text = text
            existing = (
                session.query(LawRevision)
                .filter_by(document_id=doc.id, content_hash=h)
                .first()
            )
            if existing:  # keep any prior anchor rather than nulling it on a miss
                doc.latest_text_revid = existing.id
            session.commit()
            _ingest_to_corpus(session, doc, extractor)
            return {"document_id": doc.id, "status": "duplicate"}
        _ingest_to_corpus(session, doc, extractor)
        _record_lane(doc, rev, parsed)
        return {"document_id": doc.id, "status": "baseline", "size": len(text)}

    if h == doc.last_hash:
        doc.last_status = "unchanged"
        # Backfill the materialised text for a document baselined before this
        # feature shipped, then ingest it once (idempotent: an unchanged corpus
        # hash re-index is skipped, so a steady-state poll adds no work).
        backfilled = doc.latest_text is None
        if backfilled:
            doc.latest_text = text
            doc.latest_text_revid = doc.latest_text_revid or (
                session.query(LawRevision.id)
                .filter_by(document_id=doc.id, content_hash=h)
                .order_by(LawRevision.id.asc())
                .limit(1)
                .scalar()
            )
        session.commit()
        if backfilled:
            _ingest_to_corpus(session, doc, extractor)
        else:
            _repair_library_copy(session, doc, extractor)
        # An UNCHANGED document still gets its lane row. This is the path that carries
        # the 23 documents a fresh install already tracks into the model: they change
        # rarely, and a metadata model that only reached a law on the day it was amended
        # would leave most of the corpus without an identity, a licence or a provenance
        # for as long as the law stood.
        _record_lane(doc, None, parsed)
        # R753: a document still polled at an address its catalogue row has moved away from
        # moves on THIS poll only -- the HTML just read equals what is stored (rule b), read
        # by the extractor that produced it (condition 3: ``h == last_hash`` is that check,
        # and the extractor re-baseline below never runs on the same pass).
        if move_to and move_to != doc.url and reason == "ok":
            moved = _move_format(session, fetcher, doc, move_to=move_to, html_text=text, now=now,
                                 extractor=extractor)
            if moved is not None:
                return moved
        return {"document_id": doc.id, "status": "unchanged"}

    # THE EXTRACTOR CHANGED, NOT THE LAW. The boilerplate strip removes chrome this
    # function used to keep, so on the ONE poll after it ships every tracked document's
    # text legitimately changes -- and the code below would read that as an amendment,
    # write a LawRevision for it, and (chrome on a real portal runs past
    # LARGE_CHANGE_BYTES) very likely FLAG it as a large removal. A fabricated
    # amendment, flagged, on a legal audit trail whose whole value is being trustworthy.
    #
    # So ask the question directly instead of guessing: re-read the SAME bytes the way
    # this function used to, and see whether THAT still matches what we stored. If it
    # does, the page did not change and the delta is entirely ours -- re-baseline, and
    # record no revision, because none happened. If it does not, the page really did
    # change too, and it falls through to the normal path below: a real amendment is
    # never silently absorbed into the re-baseline.
    #
    # No schema column is needed for this: the legacy reading IS the stamp, derived
    # from the bytes in hand. It is also self-limiting -- once re-baselined, last_hash
    # holds a stripped hash, which a legacy reading can never equal again.
    if raw_html is not None and doc.baseline_text is not None:
        legacy = page_text(raw_html, legacy=True)
        if hashlib.sha256(legacy.encode("utf-8")).hexdigest() == doc.last_hash:
            removed = len(doc.baseline_text) - len(text)
            doc.baseline_text = text
            doc.baseline_hash = h
            doc.last_hash = h
            doc.last_size = len(text)
            doc.latest_text = text
            doc.last_status = (
                f"re-read with {BOILERPLATE_STRIP_VERSION} "
                f"({removed:+d} bytes of page chrome); the document itself is unchanged"
            )
            session.commit()
            _ingest_to_corpus(session, doc, extractor)
            return {
                "document_id": doc.id,
                "status": "re-extracted",
                "chrome_bytes_removed": removed,
            }

    # Row 1602: the same question for a law file. Before its reader existed, or while the reader refused it, its XML was read as a
    # web page and that text stored. Where that reading of today's file is still the text held, the law did not change: how it is
    # read did.
    if parsed is not None and doc.baseline_text is not None and not is_zip_body(result) and any(
        hashlib.sha256(page_text(result.content, legacy=old).encode("utf-8")).hexdigest() == doc.last_hash for old in (False, True)
    ):
        doc.baseline_text = doc.latest_text = text
        doc.baseline_hash = doc.last_hash = h
        doc.last_size = len(text)
        doc.last_status = "re-read from the publisher's XML, which was read as a web page before; the document itself is unchanged"
        session.commit()
        _ingest_to_corpus(session, doc, extractor)
        _record_lane(doc, None, parsed)
        return {"document_id": doc.id, "status": "re-extracted"}

    # Row 814: THE PAGE'S DATE MOVED, NOT THE LAW. A portal that prints the day's date in a status line changed the hash
    # on every poll, and each poll recorded a "revision" (field data: 85 to 113 per UK act summed over instances, many of
    # them a date going back and forth). When the only difference from the text this install holds is the date in a
    # known piece of furniture, the poll is the ordinary "unchanged" it is: no revision, and the stored text, hash and
    # corpus copy stay exactly as they were (their date is the one of the version they belong to). A real amendment
    # differs in its own words too, so it still falls through to a revision below, banner and all. Revisions stored
    # before this are not rewritten.
    if doc.latest_text is not None and text != doc.latest_text and (
        _without_dated_furniture(text) == _without_dated_furniture(doc.latest_text)
    ):
        doc.last_status = "unchanged"
        session.commit()
        _repair_library_copy(session, doc, extractor)
        _record_lane(doc, None, parsed)
        return {"document_id": doc.id, "status": "unchanged", "dated_furniture_only": True}

    # A revision with this exact text was seen before → a revert to a known version.
    seen = session.query(LawRevision).filter_by(document_id=doc.id, content_hash=h).first()
    if seen is not None:
        # Not where the text held is a consent or error page stored before the screen above existed (row 1372): the law coming
        # back over it was never away. Worked out before anything is written, so the comparison holds no other writer up.
        back = None
        if raw_html is None or notice_kind(doc.latest_text) is None:
            back = _return_of(session, doc, seen, text, now, prior_checked_at)
        # Two checks of one law can overlap, and the slower one still holds the state from before the other stored this text: the
        # law did not go back, it was just read. One statement asks and moves the state, so only one check can say it.
        moved_here = session.execute(
            update(LawDocument)
            .where(LawDocument.id == doc.id, or_(LawDocument.last_hash.is_(None), LawDocument.last_hash != h))
            .values(last_hash=h)
            .execution_options(synchronize_session=False)
        ).rowcount
        if not moved_here:
            session.commit()
            session.refresh(doc)
            return {"document_id": doc.id, "status": "unchanged"}
        if back is not None:
            session.add(back)
        doc.last_hash = h
        doc.last_size = len(text)
        doc.last_status = "reverted to a previously-seen version"
        doc.latest_text = text
        doc.latest_text_revid = seen.id
        session.commit()
        _ingest_to_corpus(session, doc, extractor)
        return {"document_id": doc.id, "status": "reverted", "went_back": back is not None,
                "flagged": back is not None and bool(back.flag_reasons)}

    # Row 1372: a page that lost more than half of the stored text is more often a site in trouble than a law cut in two, and no
    # wording list covers every language. It is recorded once a second check reads the same text; until then nothing is stored
    # and the status says so. (After the "seen before" question: a text already in the history needs no second look.)
    held_text = doc.latest_text if doc.latest_text is not None else doc.baseline_text
    if raw_html is not None and lost_most_of(text, held_text):
        mark = f"[{h[:16]}]"
        if mark not in (doc_status_before or ""):
            doc.last_status = (
                f"no usable text at this check: the page answered with {len(text)} characters where {len(held_text)} are held. "
                f"Recorded as a change if the next check reads the same text {mark}"
            )
            session.commit()
            return {"document_id": doc.id, "status": "empty", "detail": doc.last_status}

    # Row 1372: the text held is itself such a page, stored before the screen above existed. The law arriving now is its first
    # capture, not an amendment of a cookie notice: a "first" row, no difference, no flag. The old row stays in the history.
    stored_notice = notice_kind(held_text) if raw_html is not None else None
    if stored_notice is not None:
        rev = LawRevision(
            document_id=doc.id, observed_at=now, content_hash=h, size=len(text), delta_bytes=0, full_text=text, flagged=False,
            diff_basis="first", valid_on=valid_on, valid_on_dating=valid_on_dating, lane_key=mint_lane_key(),
        )
        session.add(rev)
        session.flush()
        doc.baseline_text = doc.latest_text = text
        doc.baseline_hash = doc.last_hash = h
        doc.last_size = len(text)
        doc.latest_text_revid = rev.id
        doc.last_status = f"baseline captured; the text stored before was a {stored_notice} page, not the law"
        session.commit()
        _ingest_to_corpus(session, doc, extractor)
        _record_lane(doc, rev, parsed)
        return {"document_id": doc.id, "status": "baseline", "size": len(text)}

    # A genuine new version. L0 defect 2 (Q917): the change is measured against the
    # PREVIOUS REVISION, not the immutable baseline. Anchoring on the baseline made
    # `delta_bytes` cumulative -- a document that grows 100 bytes per amendment reported
    # +100, +200, +300 on rows that each read as one amendment -- and made
    # `flag_revision` fire forever once a document had drifted far from its first capture,
    # because the quantity it judges never came back down. The baseline comparison is not
    # lost: `baseline_diff()` derives it on demand from the stored `full_text`.
    #
    # THE ANCHOR IS NAMED, NEVER GUESSED. A previous revision that carries no stored
    # `full_text` (a row recorded before that column shipped) cannot be measured against,
    # so this falls back to the baseline AND records `diff_basis="baseline"` -- a reader
    # can then see that this one row measures a different quantity from its neighbours.
    prev_rev, base_text, basis = _diff_anchor(session, doc)
    delta, diff, flag = _measured(base_text, text)
    rev = LawRevision(
        document_id=doc.id,
        observed_at=now,
        content_hash=h,
        size=len(text),
        delta_bytes=delta,
        diff=diff,
        full_text=text,  # the exact new version, locally reconstructable
        flagged=flag.flagged,
        flag_reasons=flag.reasons_csv() if flag.flagged else None,
        diff_basis=basis,
        diff_base_revision_id=prev_rev.id if (prev_rev is not None and basis == "previous") else None,
        valid_on=valid_on,
        valid_on_dating=valid_on_dating,
        lane_key=mint_lane_key(),
    )
    session.add(rev)
    doc.last_hash = h
    doc.last_size = len(text)
    # The sentence names its own anchor, because the number means a different thing under
    # each one and a status that said "vs baseline" while measuring the previous revision
    # would be the more convincing kind of wrong.
    anchor = "baseline" if basis == "baseline" else "the previous version"
    doc.last_status = (
        f"changed (reordered; order not compared, vs {anchor})" if is_reorder_only(diff)
        else f"changed (lines moved; none added or removed, vs {anchor})" if MOVED_REASON in flag.reasons
        else f"changed ({delta:+d} bytes vs {anchor})"
    )
    doc.latest_text = text
    try:
        session.flush()  # materialise rev.id so latest_text_revid can anchor it
        doc.latest_text_revid = rev.id
        session.commit()
    except Exception as exc:  # noqa: BLE001 - is_integrity_error is the precise discriminator
        # Audit finding 2026-07-17: same cross-driver fix as the baseline-capture
        # branch above -- see its comment.
        if not is_integrity_error(exc):
            raise
        # This (document_id, content_hash) revision already exists — a concurrent pass or
        # a re-process. IDEMPOTENT: roll back so a duplicate can never poison and roll back
        # the whole scrape pass, then just advance the doc's last-seen state.
        session.rollback()
        doc.last_checked_at = now
        doc.last_hash = h
        doc.last_size = len(text)
        doc.last_status = "version already recorded"
        doc.latest_text = text
        existing = (
            session.query(LawRevision)
            .filter_by(document_id=doc.id, content_hash=h)
            .first()
        )
        if existing:  # keep any prior anchor rather than nulling it on a miss
            doc.latest_text_revid = existing.id
        session.commit()
        _ingest_to_corpus(session, doc, extractor)
        return {"document_id": doc.id, "status": "duplicate"}
    _ingest_to_corpus(session, doc, extractor)
    _record_lane(doc, rev, parsed)
    return {
        "document_id": doc.id,
        "status": "changed",
        "delta_bytes": delta,
        "flagged": flag.flagged,
        "flag_reasons": flag.reasons,
    }


# R753 condition 4: an XML reading far shorter than the HTML one it replaces is not trusted.
# The HTML reading carries no chrome (the strip removed it) but does carry the footnotes and the
# table of contents the adapter sets aside, so the XML is legitimately somewhat shorter; under
# half is a different document, a fragment, or a parse gone wrong.
_MOVE_MIN_LENGTH_RATIO = 0.5
_MOVE_STAYS = "unchanged; stays on its HTML address: "
# The act's title must appear in the opening of the stored HTML text (its heading), see below.
_MOVE_TITLE_WINDOW = 2000


def _same_origin(a: str, b: str) -> bool:
    """Same scheme, host and port: R753 covers one more request to the SAME host, and an
    ``http://`` address on it would be a transport downgrade, not the same host."""
    try:
        sa, sb = urlsplit(a), urlsplit(b)
        return bool(sa.hostname) and (sa.scheme.lower(), (sa.hostname or "").lower(), sa.port) == (
            sb.scheme.lower(), (sb.hostname or "").lower(), sb.port
        )
    except ValueError:
        return False


def _normalised(text: str) -> str:
    return " ".join(text.casefold().split())


def _move_format(session, fetcher, doc: LawDocument, *, move_to: str, html_text: str, now, extractor) -> dict | None:
    """Move ``doc`` from its HTML address to ``move_to`` without recording an amendment (R753).

    Called only on a poll whose HTML reading equals the stored text (rule b). One more
    request, to the same host, through the same fetcher (robots, politeness, the kill
    switch), inside the pass the operator already consented to (rule e, condition 5).
    Every refusal leaves the document on its HTML address with the reason in its status
    and stores nothing from the XML (rule d, condition 4); ``None`` is returned then and
    the poll reads as the ordinary "unchanged" it was.

    On success the XML text becomes the document's baseline and latest text, so the next
    amendment is measured against the XML and never against the HTML (condition 6), and a
    :class:`LawFormatChange` row records the move and keeps everything it replaced
    (conditions 1 and 2). No :class:`LawRevision` is written: nothing was amended.
    """
    from src.database.models import LawFormatChange
    from src.ingest import CrawlDelayDeferred, FetchError, TransportChanged
    from src.ingest.fetch_verdict import KILL_SWITCH_REFUSAL_HEAD
    from src.law.catalog import law_jurisdiction

    def stay(why: str) -> None:
        doc.last_status = (_MOVE_STAYS + why)[:255]
        session.commit()

    old_url = doc.url
    if not _same_origin(old_url, move_to):
        stay("the catalogue's new address is on another host, which R753 does not cover")
        return None
    juris = law_jurisdiction(doc.jurisdiction)
    holders = session.query(LawDocument.jurisdiction).filter(LawDocument.url == move_to, LawDocument.id != doc.id).all()
    if any(law_jurisdiction(j) == juris for (j,) in holders):
        stay("another tracked document already holds the new address")
        return None
    if session.query(LawFormatChange.id).filter_by(document_id=doc.id, from_url=old_url, to_url=move_to).first():
        stay("this move was made once and undone; it is not made again on its own")
        return None

    try:
        result = fetcher.fetch(move_to, require_html=False, keep_bytes=True)
    except CrawlDelayDeferred as exc:
        stay(f"the XML read was deferred: {record_text(exc, limit=120)}")
        return None
    except TransportChanged:
        return None  # row 1349: the fetch mode changed: the document stays as the poll before this found it
    except FetchError as exc:
        if record_text(exc).startswith(KILL_SWITCH_REFUSAL_HEAD):
            stay("the XML read was refused by the kill switch (airplane mode); nothing was requested")
        else:
            stay(f"the XML could not be fetched: {record_text(exc, limit=120)}")
        return None
    except Exception as exc:  # noqa: BLE001 - the socket guard raises OSError; a move must never break tracking
        from src.ingest.airplane import AirplaneModeError

        if isinstance(exc, AirplaneModeError):
            # the socket-level guard refused it (invariant #14e corollary: a kill-switch refusal is named as such)
            stay("the XML read was refused by the kill switch (airplane mode); nothing was sent")
        else:
            stay(f"the XML could not be fetched: {record_text(exc, limit=120)}")
        return None

    # Condition 5: the text must come FROM the same host, not only be asked of it. The fetcher
    # follows a redirect to another host (under that host's own robots), so the answer's own
    # address is checked before a byte of it is read as the act.
    final_url = getattr(result, "final_url", None) or move_to
    if not _same_origin(old_url, final_url):
        stay("the XML address redirected to another host, which R753 does not cover")
        return None
    xml_text, xml_reason, parsed = _document_text(result, retrieved_on=now.date().isoformat())
    if parsed is None or xml_reason not in ("gii", "clml"):
        what = "it answered with a web page" if xml_reason == "ok" else (xml_reason or "no reason given")[:100]
        stay(f"the new address did not read as a structured act ({what})")
        return None
    if not xml_text or len(xml_text) < _MIN_TEXT:
        stay("the XML reading is empty")
        return None
    if len(xml_text) < _MOVE_MIN_LENGTH_RATIO * len(html_text):
        stay(f"the XML reading is far shorter than the HTML ({len(xml_text)} vs {len(html_text)} characters)")
        return None
    # The act's own title must open the stored HTML text (the page's heading), not merely occur
    # in it: German acts cite one another by full title, so a substring of the whole text
    # would accept a mis-mapped act whose name the right one happens to quote.
    title = (getattr(parsed, "title", None) or "").strip()
    if not title or _normalised(title) not in _normalised(html_text)[:_MOVE_TITLE_WINDOW]:
        stay("the XML names an act the stored HTML text does not")
        return None

    xml_hash = hashlib.sha256(xml_text.encode("utf-8")).hexdigest()
    session.add(
        LawFormatChange(
            document_id=doc.id,
            changed_at=now,
            from_url=old_url,
            to_url=move_to,
            from_format="html",
            to_format=xml_reason,
            from_hash=doc.last_hash or "",
            to_hash=xml_hash,
            from_baseline_hash=doc.baseline_hash,
            from_baseline_text=doc.baseline_text,
            from_latest_text=doc.latest_text,
            from_latest_text_revid=doc.latest_text_revid,
            reason="R753: the HTML read in the same pass matched the stored text",
        )
    )
    doc.url = move_to
    doc.baseline_text = xml_text
    doc.baseline_hash = xml_hash
    doc.last_hash = xml_hash
    doc.last_size = len(xml_text)
    doc.latest_text = xml_text
    doc.last_status = (
        "re-read from the portal's XML (format change); "
        "the HTML read in the same pass matched the stored text"
    )
    try:
        session.commit()
    except Exception as exc:  # noqa: BLE001 - is_integrity_error is the precise discriminator
        if not is_integrity_error(exc):
            raise
        # Another session took the address (or made this same move) between the check and
        # the commit: nothing moved HERE.
        session.rollback()
        if doc.url == move_to:
            return {"document_id": doc.id, "status": "unchanged"}  # the other pass moved it; its status stands
        doc.last_checked_at = now
        stay("another tracked document already holds the new address")
        return None
    _ingest_to_corpus(session, doc, extractor)
    _record_lane(doc, None, parsed)
    return {"document_id": doc.id, "status": "moved", "from_url": old_url, "to_url": move_to}


def _move_targets(session) -> dict[tuple[str, str], str]:
    """The catalogue's moves, read once per pass. Empty (no move) when the catalogue cannot be read."""
    try:
        from src.law.catalog import format_move_targets, load_legal_catalog

        return format_move_targets(load_legal_catalog())
    except Exception as exc:  # noqa: BLE001 - a catalogue problem must never stop tracking
        log_failure(_LOG, "law tracking: catalogue moves unreadable; no document moves this pass", exc,
                    level=logging.WARNING)
        return {}


def _move_to_for(targets: dict[tuple[str, str], str], doc: LawDocument) -> str | None:
    from src.law.catalog import law_jurisdiction

    return targets.get((law_jurisdiction(doc.jurisdiction), doc.url)) if targets else None


def _batch_extractor(extractor):
    """Build the keyword extractor ONCE per batch (laws index like any article)."""
    if extractor is not None:
        return extractor
    from src.analytics.extract import BaselineExtractor

    return BaselineExtractor()


def _naive_utc(moment: datetime) -> datetime:
    """The stored form of a time: the column is a plain ``DateTime``, so a read-back value has no zone."""
    return moment.astimezone(UTC).replace(tzinfo=None) if moment.tzinfo else moment


def _back_off_after_crash(session, doc_id, exc) -> None:
    """A document whose processing RAISED (R294) was fetched, so it is a real check that failed.

    ``track_document`` stamps ``last_checked_at`` before it fetches and commits only on its own return paths;
    the batch trackers' ``session.rollback()`` after an exception discarded that stamp, so the document stayed
    at the head of ``auto_track_due``'s least-recently-checked order, was fetched again on every pass with no
    24 h back-off, and (measured) two such documents at the head of a batch of two kept a healthy one from
    ever being reached. Stamp it the way a failed request is stamped. Only when ``track_document`` got a result
    from the fetch: an exception from anywhere else (the document's own read, the commit of a deferral or of a
    kill-switch refusal) made no request, and stamping it would be the lie R293 removed. And only when no check
    at or after this attempt's start is committed: a crash AFTER the attempt's own commit (the corpus indexing, the
    lane row) leaves its outcome, "baseline captured" or "changed", standing, and so does a newer check another
    session committed meanwhile.
    Never raises: a database that is itself failing leaves the document where it was, and the pass goes on."""
    marker = session.info.pop(_FETCHED_KEY, None)
    if not marker or marker[0] != doc_id:
        return
    try:
        doc = session.get(LawDocument, doc_id)
        if doc is None:
            return
        if doc.last_checked_at is not None and _naive_utc(doc.last_checked_at) >= _naive_utc(marker[1]):
            return  # a check at or after this attempt's start is committed (its own, or a newer one): its outcome stands
        doc.last_checked_at = datetime.now(UTC)
        doc.last_status = f"error: {record_text(exc)}"
        session.commit()
    except Exception as exc2:  # noqa: BLE001 - the back-off is best effort, the batch goes on
        log_failure(_LOG, f"law tracking: document {doc_id} could not be backed off", exc2, level=logging.WARNING)
        session.rollback()


#: Row 283: a robots refusal's tally key. Like ``skipped_offline``, present ONLY when non-zero and still counted in
#: ``errors`` (the old fields are unchanged), so a caller can take it out and name it: "blocked by the site's robots.txt"
#: is the publisher's rule, and "robots.txt not readable" is our fail-closed refusal; neither is the document failing.
_ROBOTS_TALLY_KEY = {"blocked": "robots_blocked", "unread": "robots_unread"}


def track_watched(session, fetcher, *, limit_documents: int = 50, extractor=None) -> dict:
    """Track all watched legal documents, returning an aggregate tally.

    ``skipped_offline`` is present ONLY when the kill switch (airplane mode) refused at least one document. Those documents
    still count in ``documents`` and ``errors`` exactly as before (the old fields are unchanged); the extra key is what lets
    a caller say "nothing was fetched" instead of "23 errors" (invariant #14e's corollary). It counts the refusals whose text
    is the fetcher's own sentence for it; a request already in flight when Stop was pressed fails with its own wording and is
    counted under ``errors`` (its time is still given back, because the switch is active, or was engaged while the request
    was in flight even if it has been cleared again since: R614).

    ``deferred`` follows the same convention (R293): present ONLY when the host's own Crawl-delay put at least one document
    off. A deferral is neither an error nor a document attempted, so it is in neither ``errors`` nor ``documents``.

    ``robots_blocked`` / ``robots_unread`` follow ``skipped_offline``'s convention (row 283): present ONLY when non-zero,
    still inside ``errors``, so the "Track changes now" message can say the site's robots.txt blocked a document instead
    of counting it as a failure.
    """
    from src.database.query import capped

    extractor = _batch_extractor(extractor)
    targets = _move_targets(session)
    docs = capped(
        session.query(LawDocument).filter_by(watched=True).order_by(LawDocument.id.asc()),
        limit_documents,  # 0 = every watched document (no cap)
    ).all()
    tally = {
        "documents": 0,
        "baselines": 0,
        "changed": 0,
        "flagged": 0,
        "errors": 0,
        "unchanged": 0,
    }
    for doc in docs:
        # The identity, not ``doc.id``: after any commit the documents are expired and an attribute read goes to the
        # database, where a one-off failure would escape the loop here instead of being one counted error below.
        doc_id = sa_inspect(doc).identity[0]
        try:
            res = track_document(session, fetcher, doc, extractor=extractor, move_to=_move_to_for(targets, doc))
        except Exception as exc:  # noqa: BLE001 - one bad document must not abort the batch
            log_failure(_LOG, f"law tracking: document {doc_id} failed", exc, level=logging.WARNING)
            session.rollback()  # clear a poisoned transaction so it can't roll back the batch
            _back_off_after_crash(session, doc_id, exc)
            tally["errors"] += 1
            continue
        status = res.get("status")
        if status != "deferred":  # "documents" = documents attempted; a deferral made no attempt and has its own key
            tally["documents"] += 1
        if status == "baseline":
            tally["baselines"] += 1
        elif status == "changed" or res.get("went_back"):  # row 1531: back to an earlier text is a change too
            tally["changed"] += 1
            if res.get("flagged"):
                tally["flagged"] += 1
        elif status == "error":
            tally["errors"] += 1
            if res.get("offline"):
                tally["skipped_offline"] = tally.get("skipped_offline", 0) + 1
            elif res.get("robots") in _ROBOTS_TALLY_KEY:
                key = _ROBOTS_TALLY_KEY[res["robots"]]
                tally[key] = tally.get(key, 0) + 1
        elif status == "unchanged":
            tally["unchanged"] += 1
        elif status == "deferred":
            tally["deferred"] = tally.get("deferred", 0) + 1
        elif status == "moved":
            tally["moved"] = tally.get("moved", 0) + 1  # R753: present only when a document moved format
    return tally


def adaptive_track_budget(
    watched_count: int, *, min_batch: int = 5, max_batch: int = 25, divisor: int = 20
) -> int:
    """The per-pass tracking budget, SCALED to the size of the watched-document set
    (2026-07-24 field-feedback Session A, item 3: "auto_track_due's batch=5/24h
    cannot baseline hundreds of docs -- make the per-pass budget adaptive").

    Bounded both ways: today's small watched set (~23 documents) still resolves to
    ``min_batch`` — the ORIGINAL hardcoded default, so nothing changes on a typical
    install — while a large one (once enumeration adapters register hundreds of
    documents per jurisdiction) climbs toward ``max_batch`` instead of crawling at
    5/pass forever, but a single pass never floods legal sites beyond that cap."""
    if watched_count <= 0:
        return min_batch
    return max(min_batch, min(max_batch, watched_count // max(1, divisor)))


def auto_track_due(
    session, fetcher, *, batch: int | None = None, min_interval_hours: float = 24.0, extractor=None
) -> dict:
    """Track a BOUNDED, freshness-gated batch of watched legal documents per collect pass
    (field test 2026-06-22, #18: the World-law tab was empty because law is only tracked
    in mode=="law", never in the default rss pass).

    Mirrors the calendar/markets auto-load: at most ``batch`` documents ASKED per call (a host that
    defers is asked once and its documents are passed over without spending the batch, R293), chosen
    ROUND-ROBIN by least-recently-checked (never-checked first), and a document checked
    within ``min_interval_hours`` is skipped — so legal sites are polled politely over
    successive passes (per-host politeness + robots fail-closed + the kill switch all ride
    the shared fetcher; this only schedules the existing tracker). Best-effort + idempotent
    (track_document dedups by content hash); never raises for one bad document. Returns the
    same tally shape as track_watched plus ``due`` (how many were eligible).

    ``batch=None`` (the default) computes an ADAPTIVE budget from the total watched
    count via :func:`adaptive_track_budget` — pass an explicit int to keep the old
    fixed-batch behaviour (tests do, deliberately, for determinism)."""
    from datetime import timedelta

    extractor = _batch_extractor(extractor)
    targets = _move_targets(session)
    if batch is None:
        watched_count = session.query(LawDocument).filter_by(watched=True).count()
        batch = adaptive_track_budget(watched_count)
    cutoff = datetime.now(UTC) - timedelta(hours=min_interval_hours)
    q = session.query(LawDocument).filter_by(watched=True).filter(
        # never-checked (NULL) OR stale beyond the interval
        (LawDocument.last_checked_at.is_(None)) | (LawDocument.last_checked_at < cutoff)
    )
    due_total = q.count()
    # least-recently-checked first; NULLs (never checked) sort first so a fresh corpus
    # builds its baselines before re-checking anything. Ids and URLs only: the budget below is
    # spent on documents that were ASKED, so the walk may pass over more than ``batch`` of them.
    candidates = (
        q.order_by(LawDocument.last_checked_at.is_(None).desc(), LawDocument.last_checked_at.asc())
        .with_entities(LawDocument.id, LawDocument.url, LawDocument.last_status)
        .all()
    )
    # Row 1375: a document whose site gave no answer keeps its old check time, so it would stay at the head of this order and,
    # where the site is gone for good, spend every pass's batch. Those are asked after the others (a stable sort).
    candidates.sort(key=lambda c: _no_answer_text(c[2]))
    tally = {"documents": 0, "baselines": 0, "changed": 0, "flagged": 0,
             "errors": 0, "unchanged": 0, "due": due_total}
    asked = 0
    deferred_hosts: set[str] = set()
    for doc_id, url, _status in candidates:
        if asked >= max(0, batch):
            break
        # A deferral keeps the document's check time (R293), so it stays at the head of this order. If
        # it also spent the batch, a host with a long Crawl-delay would fill every pass and the hosts
        # behind it would never be reached. The host is asked once per pass; its other documents wait.
        try:
            host = urlsplit(url or "").netloc.lower()
        except ValueError:  # a malformed URL (an unbalanced bracket): track_document records it as one error
            host = ""
        if host and host in deferred_hosts:
            continue
        try:
            doc = session.get(LawDocument, doc_id)  # inside the guard: a locked database is one error, not a dead pass
            res = track_document(session, fetcher, doc, extractor=extractor, move_to=_move_to_for(targets, doc))
        except Exception as exc:  # noqa: BLE001 - one bad document must not abort the batch
            log_failure(_LOG, f"law auto-track: document {doc_id} failed", exc, level=logging.WARNING)
            session.rollback()  # clear a poisoned txn so one dup can't roll back the WHOLE pass
            _back_off_after_crash(session, doc_id, exc)
            tally["errors"] += 1
            asked += 1
            continue
        status = res.get("status")
        if status == "deferred" or res.get("no_answer") or (status == "error" and not res.get("offline") and _no_answer_text(res.get("detail"))):
            deferred_hosts.add(host)  # a site that gave no answer is asked once in a pass, whatever the rest of the network does
        if status != "deferred":
            tally["documents"] += 1  # "documents" = documents attempted (<= batch); a deferral has its own key
            asked += 1
        if status == "baseline":
            tally["baselines"] += 1
        elif status == "changed" or res.get("went_back"):  # row 1531: back to an earlier text is a change too
            tally["changed"] += 1
            if res.get("flagged"):
                tally["flagged"] += 1
        elif status == "error":
            tally["errors"] += 1
            if res.get("offline"):
                tally["skipped_offline"] = tally.get("skipped_offline", 0) + 1
            elif res.get("robots") in _ROBOTS_TALLY_KEY:
                key = _ROBOTS_TALLY_KEY[res["robots"]]
                tally[key] = tally.get(key, 0) + 1
        elif status == "unchanged":
            tally["unchanged"] += 1
        elif status == "deferred":
            tally["deferred"] = tally.get("deferred", 0) + 1
        elif status == "moved":
            tally["moved"] = tally.get("moved", 0) + 1  # R753: present only when a document moved format
    return tally
