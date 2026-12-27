"""
Methods-appendix generator (0.0.9 WP1 / RM-07).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Emits the *how* behind an analysis as a Markdown document a fact-checker can
attach to a verdict and a researcher can hand to reviewers: the verbatim query,
the app version, generated-at, result counts, per-article provenance rows, and
a verification footer. It is a pure rendering over stored data — it computes
nothing new and concludes nothing; every number it prints is already in the
corpus or in the request.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import urllib.parse
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version

from src.reporting.signed_read import as_of_words
from src.verification.fixity import HASH_KINDS

METHODS_SCHEMA = "oo-methods-1"


def _app_version() -> str:
    try:
        return version("open-omniscience")
    except PackageNotFoundError:  # pragma: no cover - source-tree edge
        return "unknown"


#: Row 1261: the zero-width non-joiner and joiner shape letters in Persian, Indic scripts and emoji, so they are kept there;
#: straight after an ASCII character (or first) they shape nothing and could split a word unseen, so they are shown, and so
#: is each further one of a run. One exception: a non-joiner between an ASCII character and an Arabic-script letter, as
#: Persian writes a suffix on a Latin acronym or a number.
_JOINERS = frozenset("\u200c\u200d")
_ARABIC_LETTER = re.compile("[\u0620-\u064a\u066e-\u06d3]")

#: Row 1261: format characters (category Cf) that are nevertheless drawn: the Arabic, Syriac and Kaithi number and verse signs.
_DRAWN_SIGNS = frozenset("\u0600\u0601\u0602\u0603\u0604\u0605\u06dd\u070f\u0890\u0891\u08e2\U000110bd\U000110cd")

#: Row 1261: the three flags written with tag characters (England, Scotland, Wales): the only tag runs kept.
_TAG_FLAGS = tuple("\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in code) + "\U000e007f"
                   for code in ("gbeng", "gbsct", "gbwls"))

#: Row 1261: text that itself reads as one of the escapes: its ``<`` is escaped, so every ``<U+code>`` printed is an escape.
_LOOKS_ESCAPED = re.compile(r"<(?=U\+[0-9A-F]{4,6}>)")

#: Row 1261: invisible although not a control: the combining grapheme joiner, the Hangul fillers, the Khmer inherent
#: vowels, the Mongolian free variation selectors, the blank braille cell, two blank fillers, and code points Unicode
#: reserves as ignorable. The review's ``evVisible`` lists the same characters.
_INVISIBLE_LETTERS = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2065\u2800\u3164\uffa0"
                               "\ufff0\ufff1\ufff2\ufff3\ufff4\ufff5\ufff6\ufff7\ufff8\U00016fe4\U0001d159")

#: Row 1261: the characters a variation selector really changes the look of besides symbols: CJK ideographs.
_IDEOGRAPH = re.compile("[\u3005-\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")


def _shown(ch: str, before: str, after: str) -> bool:
    """Whether ``ch`` is printed as it is, given the characters before and after it (``""`` at either end)."""
    code = ord(ch)
    if ch in _JOINERS:
        if before in _JOINERS:
            return False
        return before > "\x7f" or (ch == "\u200c" and bool(before) and _ARABIC_LETTER.match(after) is not None)
    if ch in _DRAWN_SIGNS:
        return True
    if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
        # a variation selector: kept once, after a symbol, a digit or an ideograph (an emoji, a name's exact glyph); of the
        # ASCII characters only those a keycap is made of, and U+2139 (the information sign) although it counts as a letter
        if before <= "\x7f":
            return bool(before) and before in "0123456789#*"
        return before == "\u2139" or unicodedata.category(before)[0] in "SP" or _IDEOGRAPH.match(before) is not None
    if ch in _INVISIBLE_LETTERS or 0xE0000 <= code <= 0xE0FFF:
        return False
    return unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp")


def _visible(text: str) -> str:
    """Row 1261: ``text`` with each invisible character (a bidi override or isolate, a zero-width or format character, a
    control character, a lone surrogate, a filler) as a visible escape such as ``<U+202E>``, so text a reader typed or a
    ring holds can never reorder or hide what the published appendix shows; a tab reads as the space FTS reads it as."""
    text = _LOOKS_ESCAPED.sub("<U+003C>", text)
    out, before, i = [], "", 0
    while i < len(text):
        ch = text[i]
        flag = next((f for f in _TAG_FLAGS if text.startswith(f, i)), None) if ch == "\U0001f3f4" else None
        if flag:
            out.append(flag)
            before, i = flag[-1], i + len(flag)
            continue
        out.append(" " if ch == "\t" else ch if _shown(ch, before, text[i + 1:i + 2]) else f"<U+{ord(ch):04X}>")
        before, i = ch, i + 1
    return "".join(out)


def _one_line(text: str) -> str:
    """A value printed into one Markdown line: every line break becomes a space, so a query or case name cannot add
    lines of its own (a fake count line, a heading) to the appendix; FTS reads any whitespace the same way. Row 1261:
    every other invisible character is shown as a visible escape (:func:`_visible`)."""
    return _visible(" ".join(str(text).splitlines()))


def _code_span(text: str) -> str:
    """``text`` as one Markdown code span that shows it as written: the fence is one backtick longer than the longest
    run inside it, and padded when the text starts or ends with a backtick or a space, since CommonMark would otherwise
    read the backtick as part of the fence or strip a space from each end."""
    return _fence(_one_line(text) or "(empty)")


def _fence(text: str) -> str:
    """:func:`_code_span` for a text already on one line with its invisible characters shown."""
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    fence = "`" * (longest + 1)
    pad = " " if text[:1] in ("`", " ") or text[-1:] in ("`", " ") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _lang_code(lang: str) -> str:
    """A language code as printed: letters, digits and hyphens only (the rings' own codes are such)."""
    return re.sub(r"[^A-Za-z0-9-]", "", str(lang))[:16] or "?"


def _near_text(reading: dict) -> str:
    """Row 1257: the default NEAR distance, and each distance a ``NEAR(..., n)`` in the query names (which wins for
    that group). A reading made before row 1257 has no ``near_in_query`` and prints the default as before."""
    text = f"NEAR distance {int(reading.get('near', 0))}"
    given = reading.get("near_in_query")
    named = [int(n) for n in (given if isinstance(given, list) else []) if isinstance(n, int) and not isinstance(n, bool)]
    if "near_in_query" in reading:
        text = f"NEAR distance {int(reading.get('near', 0))} by default"
        if named:
            text += " (each NEAR group that names its own distance used it: " + ", ".join(str(n) for n in named) + ")"
    return text


def _unwidened(reading: dict) -> list[str]:
    """Row 1256: the phrases, prefixes, NEAR groups and field filters the reading records as never widened, as typed."""
    nw = reading.get("not_widened")
    if not isinstance(nw, dict):
        return []
    out: list[str] = []
    for key in ("phrases", "prefixes", "near_groups", "field_filters"):
        items = nw.get(key)
        for x in (items if isinstance(items, list) else []):
            text = f'"{x}"' if key == "phrases" else f"NEAR({x})" if key == "near_groups" else str(x)
            if text not in out:
                out.append(text)
    return out


#: Row 1223 (R1091): how each recorded filter is named in the appendix, in the order it is printed. The record is the
#: normalised form ``src.api.reporting._scope_filters`` builds (``/api/articles``' parameters and the advanced set's own
#: field names); a key not named here is printed under its own name rather than dropped.
_FILTER_NAMES = (
    ("source", "source (by name)"),
    ("language", "language"),
    ("start_date", "published on or after"),
    ("end_date", "published on or before"),
    ("langs", "languages"),
    ("lang_basis", "which language fact"),
    ("source_ids", "sources (by id)"),
    ("countries", "source countries"),
    ("regions", "source regions"),
    ("published_from", "published on or after"),
    ("published_to", "published on or before"),
    ("collected_from", "collected on or after"),
    ("collected_to", "collected on or before"),
    ("words_min", "at least this many words"),
    ("words_max", "at most this many words"),
    ("sentiments", "stored sentiment"),
    ("mentions_from", "mentions a date on or after"),
    ("mentions_to", "mentions a date on or before"),
    ("provenance", "kind of source shown"),
)


def _filter_lines(filters: dict | None) -> list[str]:
    """Row 1223 (R1091): the filters applied beside the query, one line each, each value as a code span (it is the
    reader's own text, never Markdown). None or empty prints the statement that no filter narrowed the search."""
    if not filters:
        return ["- **Filters:** none; the selection follows the query alone."]
    named = dict(_FILTER_NAMES)
    keys = [k for k, _ in _FILTER_NAMES if k in filters] + sorted(k for k in filters if k not in named)
    out = ["- **Filters applied beside the query** (an article is selected only if it passes every one):"]
    for k in keys:
        v = filters[k]
        text_v = ", ".join(str(x) for x in v) if isinstance(v, list | tuple) else str(v)
        out.append(f"  - {named.get(k, k)}: {_code_span(text_v)}")
    return out


def _reading_lines(reading: dict | None) -> list[str]:
    """Row 1214 (R1101): how the query was read, as Search read it: cross-language expansion on or off, the forms each
    expanded term added and their languages, the NEAR distance and the case/accent mode. ``None`` (an appendix made
    before row 1214 had a reading to state) prints nothing."""
    if not reading:
        return []
    out: list[str] = []
    mode = "case and accents matched exactly" if reading.get("exact") else "case and accents folded"
    if reading.get("expand"):
        per = reading.get("forms_per_term")
        cap = (f"at most {int(per)} forms per term" if isinstance(per, int) and not isinstance(per, bool)
               else "at most 40 forms per term" if reading.get("literal_cap", True) else "every form of the concept")
        out.append(f"- **Read as Search reads it:** cross-language expansion on ({cap}); {_near_text(reading)}; {mode}.")
        for t in reading.get("expanded_terms") or []:
            langs = t.get("languages") or {}
            forms = "; ".join(f"{_lang_code(lang)}: " + ", ".join(_code_span(f) for f in fs)
                              for lang, fs in sorted(langs.items()))
            out.append(f"  - {_code_span(t.get('term', ''))} also searched as {forms or 'no other form'}.")
        for term in reading.get("not_expanded_several_senses") or []:
            out.append(f"  - {_code_span(term)} not expanded: it names several concepts (as Search says).")
        for pin in reading.get("senses_not_applied") or []:
            out.append(f"  - The meaning chosen for {_code_span(str(pin).rsplit(':', 1)[0])} is not one of its "
                       "meanings, so it was ignored (as Search says).")
        for term in reading.get("not_expanded_single_letter") or []:
            out.append(f"  - {_code_span(term)} not expanded: a single letter of an alphabet is never widened (as in Search).")
        unwidened = _unwidened(reading)
        if unwidened:
            # row 1256: Search widens a word or a quoted phrase as one unit, never the words inside a phrase, a prefix,
            # a NEAR group or a field filter, so these were searched as typed whatever forms their words have
            out.append("  - Searched as typed: " + ", ".join(_code_span(x) for x in unwidened) + ". Search widens a whole "
                       "word or a whole quoted phrase, never the words inside a phrase, a prefix, a NEAR group or a filter "
                       "such as `author:name`.")
        # row 1256: what the list did, never that a word has no forms or is not in the list: "climate," is not found though
        # its word has forms, and "genome" is found but spelled alike in every language
        if not unwidened and not any(reading.get(k) for k in ("expanded_terms", "not_expanded_several_senses",
                                                              "not_expanded_single_letter")):
            out.append("  - The app's list of forms in other languages added nothing to the query.")
    else:
        why = ("exact mode" if reading.get("exact")
               else "field filters only: Search widens no word of such a query, not even an excluded one"
               if reading.get("field_only") else "turned off")
        out.append(f"- **Read as Search reads it:** cross-language expansion off ({why}): only the words as typed; "
                   f"{_near_text(reading)}; {mode}.")
    return out


#: Row 1181: the characters a table cell escapes (CommonMark lets a backslash escape any ASCII punctuation): ``|`` would
#: split the cell; the rest would make scraped text a link, an image, raw HTML, an entity or emphasis instead of the text. ``$``,
#: ``^``, ``@`` and ``:`` are active in some renderers (``:100:`` becomes a picture; a ``$`` in two cells reads as one formula across them and shifts the row).
_CELL_ESCAPED = frozenset("\\`*_[]()!<>#|~&$^@:")


def _cell(text: str) -> str:
    """Row 1181: a value printed into one table cell, shown as written: on one line (a line break would end the row and
    start a broken one), its invisible characters shown as escapes (row 1261), and with Markdown's active characters escaped, so a title or
    source name from a scraped page is never rendered as a link, an image, raw HTML or a second column. (A GFM viewer may
    still link a bare web address in the text; the link shows its own address.)"""
    return "".join("\\" + ch if ch in _CELL_ESCAPED else ch for ch in _one_line(text))


#: The address a cell may link: a plain host name (no sign-in part, no other script; each label 63 and the whole ``_MAX_HOST`` characters at most), then
#: a path without a character or a lone ``%`` that a renderer would rewrite. One Markdown reader drops a host it finds too
#: long or empty and links ``https:///evil.example`` instead, which a browser opens as another site.
_WEB_ADDRESS = re.compile(r"https?://([A-Za-z0-9][A-Za-z0-9-]{0,62}(?:\.[A-Za-z0-9-]{1,63})*\.?)(?::[0-9]{1,5})?"
                          r"(?:[/?#](?:[^\s<>|`^$%\\\x00-\x1f\x7f]|%[0-9A-Fa-f]{2})*)?", re.IGNORECASE)
_MAX_HOST = 253
_ENTITY = re.compile(r"&[#A-Za-z0-9]+;")


def _no_hidden(text: str) -> bool:
    """No character shown as an escape (row 1261), no control or invisible format (Cf, e.g. a bidirectional override or a zero-width) character, no line or paragraph
    separator and no space other than the plain one (a no-break space or a separator would show as nothing or a break)."""
    return _visible(text) == text and not any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") or (unicodedata.category(ch) == "Zs" and ch != " ")
                                              for ch in text)


def _code_cell(text: str) -> str:
    """Row 1181: a value printed into one table cell as a code span: shown as stored, on one line and with
    its invisible characters shown as escapes (row 1261), never read as Markdown and never turned into a link, even by a viewer that links
    bare web addresses. A ``|``, a backtick or a ``$`` stands escaped BETWEEN spans, never inside one: inside, a backslash
    stored just before a ``|`` would pair with the escaping backslash, and the bare ``|`` would end the cell and push the
    rest of the value into the next column (the hash's); and some renderers pair a ``$`` or a backtick with one in a later
    cell. An empty or all-space value is an empty cell (an empty span would show its two backticks)."""
    body = _one_line(text)
    if not body.strip():
        return ""
    return "".join("\\" + part if part in ("|", "`", "$") else _fence(part) if part else ""
                   for part in re.split(r"([|`$])", body))


def _url_cell(url: str) -> str:
    """Row 1181: the article's address as one link whose target and text are exactly the stored address
    (``<…>``). An address a renderer could read differently (a line break, a ``|``, a backtick, a ``^``, a ``$``, a backslash, an entity, an
    unusual or overlong host, a sign-in part, a lone ``%``, an invisible format character such as a bidirectional control or an invisible space, raw or percent-encoded) is shown as
    code instead (``_code_cell``), so no viewer can link it to another address. Some renderers show the link text
    percent-decoded or an internationalised host in Unicode; the target is the stored address either way."""
    one = str(url)
    m = _WEB_ADDRESS.fullmatch(one)
    if (m and len(m.group(1)) <= _MAX_HOST and not _ENTITY.search(one) and _no_hidden(one)
            and _no_hidden(urllib.parse.unquote(one))):  # a renderer may show the link text percent-decoded
        return "<" + one + ">"
    return _code_cell(url)


#: Row 1313 (R1149): what a stored hash that is not the body's own SHA-256 is, by the writer's formula it matches.
_STORED_HASH_IS = (("normalised", "the body with its spacing collapsed"), ("url+content", "the address and the body"))


def _hash_cells(article) -> tuple[str, str]:
    """Row 1313 (R1149): the last two cells of a row. The first is the SHA-256 computed now from the stored body, as an
    evidence bundle's ``content_sha256``; the second says what the hash KEPT with the article is. The app keeps that one
    to find duplicates: some writers hash the body with its spacing collapsed or the address with it, and a backup brings
    whatever it holds, so it is never printed as the body's hash."""
    body, kept = article.content, article.hash
    if not body:
        return "no stored body", (_code_cell(kept) + " (no body to compare it with)") if kept else "none"
    raw = body if isinstance(body, bytes) else body.encode("utf-8")
    own = hashlib.sha256(raw).hexdigest()
    if not kept:
        return f"`{own}`", "none"
    if kept == own:
        return f"`{own}`", "the same"
    if not isinstance(body, bytes):
        for kind, meaning in _STORED_HASH_IS:
            if HASH_KINDS[kind](article.url, body) == kept:
                return f"`{own}`", f"`{kept}` (of {meaning})"
    return f"`{own}`", _code_cell(kept) + " (**does not match** the stored body)"


def _fenced(text: str) -> list[str]:
    """Row 1181: free text (the analyst's notes) as a fenced code block that shows it exactly as written, line breaks kept:
    inside the fence no line can become a heading, a list item or a count line of the appendix. The fence is one backtick
    longer than the longest run of backticks in the text, and at least three."""
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    fence = "`" * max(3, longest + 1)
    return [fence, *str(text).splitlines(), fence]


def build_methods_markdown(
    articles,
    *,
    query: str | None,
    case_name: str | None,
    notes: str | None,
    corpus_total: int,
    corpus_range: tuple[str | None, str | None],
    ids_given: int | None = None,
    left_out: dict | None = None,
    reading: dict | None = None,
    filters: dict | None = None,
    shown: int | None = None,
    library_read: dict | None = None,
) -> str:
    """Render the appendix. ``articles`` are ORM Article rows (already selected), in id order, any iterable.

    Row 1136 (R1079): the count printed is always the exact number of articles in the table, and the appendix says
    which set that is. A query's selection is every article it matched (row 1135: the selection refuses a scope it
    cannot hold, naming the count, rather than cutting it), so no "at least" figure is needed and none is printed.
    ``ids_given``: for an explicit id list, how many ids the request named, so ids that are not stored articles are
    accounted for rather than silently dropped. ``left_out`` (row 1178, R1097): listed articles left out because they are
    quarantined or from a source being deleted, counted by reason; they are in neither the table nor the count.
    ``shown`` (row 1335): for an id list narrowed by ``filters`` (the "Show" choice), how many of its ids passed them.
    ``library_read`` (row 1525): the moment every figure and article here was read at."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if isinstance(articles, list | tuple):
        articles = sorted(articles, key=lambda x: x.id)
    rows: list[str] = []
    for i, a in enumerate(articles, 1):
        pub = a.published_at.date().isoformat() if a.published_at else ""
        src = _cell(getattr(a.source, "name", "") or "")
        title = _cell(a.title or "").strip() or "(untitled)"
        url = _url_cell(a.url)
        rows.append(f"| {i} | {title} | {src} | {pub} | {url} | {' | '.join(_hash_cells(a))} |")
    n = len(rows)
    lines: list[str] = []
    lines.append(f"# Methods appendix — {_cell(case_name) if case_name else 'untitled analysis'}")
    lines.append("")
    lines.append(f"*Generated by Open Omniscience v{_app_version()} on {now} "
                 f"(schema `{METHODS_SCHEMA}`).*")
    lines.append("")
    lines.append("## Selection")
    if query:
        lines.append(f"- **Query (as entered, line breaks and tabs shown as spaces, invisible characters shown as <U+code> except those that shape letters and emoji; "
                     f"the evidence bundle holds the exact text; Boolean FTS):** {_code_span(query)}")
        lines.extend(_reading_lines(reading))
        lines.extend(_filter_lines(filters))
        which = ("every article the search matched that passes every filter above" if filters
                 else "every article the search matched")
        lines.append(f"- **Articles selected:** {n} (exact: {which}, read as stated here, "
                     f"all listed below; none chosen by relevance)")
    else:
        given = ids_given if ids_given is not None else n
        lines.append(f"- **Selection:** {given} explicitly listed article id(s) (no query).")
        if filters:
            lines.append("- **Shown:** the list was narrowed to one kind of source before this was made:")
            lines.extend(_filter_lines(filters)[1:])
            passed = shown if shown is not None else n
            lines.append(f"- **Not shown:** {given - passed} of the listed ids are of another kind, or name no stored article.")
            given = passed
        lo = {k: int(v) for k, v in (left_out or {}).items()}
        n_out = sum(lo.values())
        lines.append(f"- **Articles selected:** {n} (exact: the listed ids that are stored articles"
                     + (" and not left out" if n_out else "") + ", all listed below"
                     + (f"; {given - n - n_out} of the ids named no stored article" if given > n + n_out else "") + ")")
        if n_out:
            lines.append(f"- **Left out:** {n_out} listed article(s), in neither the table nor the count: "
                         f"{lo.get('quarantined', 0)} set aside (quarantined), "
                         f"{lo.get('source_being_deleted', 0)} from a source being deleted.")
    if (as_of := as_of_words(library_read)) is not None:
        lines.append(f"- **Library read at:** {as_of}; every article and count here is from that one state of it")
    lines.append(f"- **Corpus at generation time:** {corpus_total} stored articles"
                 + (f", published {corpus_range[0]} → {corpus_range[1]}"
                    if corpus_range[0] else ""))
    if notes:
        lines.append("- **Analyst notes** (as written):")
        lines.append("")
        lines.extend(_fenced(notes))
    lines.append("")
    lines.append("## Articles (provenance)")
    lines.append("")
    lines.append("| # | Title | Source | Published | URL | Content SHA-256 | Hash kept with the article |")
    lines.append("|---|-------|--------|-----------|-----|-----------------|---------------------------|")
    lines.extend(rows)
    lines.append("")
    lines.append(
        "In this table, line breaks and tabs are shown as spaces, and any other invisible character is shown as `<U+code>`, "
        "except the joiners and selectors that shape letters and emoji. "
        "A signed evidence bundle of the same selection "
        "holds the title, the address and the kept hash as stored, and each source by its id."
    )
    lines.append("")
    lines.append("## Verification")
    lines.append("")
    lines.append(
        "Content SHA-256 was computed from the stored article body, exactly as stored, when this appendix was made; it "
        "is the `content_sha256` of the article in a signed evidence bundle. The hash kept with the article is the one "
        "the app uses to find duplicates: for some kinds of article it covers the body with its spacing collapsed, or "
        "the address and the body, and an article from a backup keeps the hash the backup gave it. To verify integrity and provenance independently of this tool, "
        "request a signed evidence bundle for the same selection "
        "(`POST /api/reports/evidence`) and check it with "
        "`scripts/verify_evidence.py <bundle.json> [signer_public_key]` — verification "
        "needs only the bundle and the key, not this database."
    )
    lines.append("")
    lines.append(
        "*This appendix records selection and provenance only. It asserts no conclusion; "
        "analytical claims belong to the analyst, who can be checked against the rows "
        "above.*"
    )
    return "\n".join(lines)
