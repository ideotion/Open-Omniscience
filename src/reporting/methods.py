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

import re
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version

METHODS_SCHEMA = "oo-methods-1"


def _app_version() -> str:
    try:
        return version("open-omniscience")
    except PackageNotFoundError:  # pragma: no cover - source-tree edge
        return "unknown"


def _one_line(text: str) -> str:
    """A value printed into one Markdown line: every line break becomes a space, so a query or case name cannot add
    lines of its own (a fake count line, a heading) to the appendix; FTS reads any whitespace the same way."""
    return " ".join(str(text).splitlines())


def _code_span(text: str) -> str:
    """``text`` as one Markdown code span that shows it as written: the fence is one backtick longer than the longest
    run inside it, and padded when the text starts or ends with a backtick or a space, since CommonMark would otherwise
    read the backtick as part of the fence or strip a space from each end."""
    text = _one_line(text)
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
        out.append(f"- **Read as Search reads it:** cross-language expansion on ({cap}); NEAR distance "
                   f"{int(reading.get('near', 0))}; {mode}.")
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
        if not any(reading.get(k) for k in ("expanded_terms", "not_expanded_several_senses",
                                            "not_expanded_single_letter")):
            out.append("  - No term of the query has forms in other languages, so only the words as typed were searched.")
    else:
        why = ("exact mode" if reading.get("exact")
               else "field filters only: Search widens no word of such a query, not even an excluded one"
               if reading.get("field_only") else "turned off")
        out.append(f"- **Read as Search reads it:** cross-language expansion off ({why}): only the words as typed; "
                   f"NEAR distance {int(reading.get('near', 0))}; {mode}.")
    return out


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
) -> str:
    """Render the appendix. ``articles`` are ORM Article rows (already selected), in id order, any iterable.

    Row 1136 (R1079): the count printed is always the exact number of articles in the table, and the appendix says
    which set that is. A query's selection is every article it matched (row 1135: the selection refuses a scope it
    cannot hold, naming the count, rather than cutting it), so no "at least" figure is needed and none is printed.
    ``ids_given``: for an explicit id list, how many ids the request named, so ids that are not stored articles are
    accounted for rather than silently dropped. ``left_out`` (row 1178, R1097): listed articles left out because they are
    quarantined or from a source being deleted, counted by reason; they are in neither the table nor the count."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if isinstance(articles, list | tuple):
        articles = sorted(articles, key=lambda x: x.id)
    rows: list[str] = []
    for i, a in enumerate(articles, 1):
        pub = a.published_at.date().isoformat() if a.published_at else ""
        src = (getattr(a.source, "name", "") or "").replace("|", "\\|")
        title = (a.title or "(untitled)").replace("|", "\\|")
        url = a.url.replace("|", "\\|")
        rows.append(f"| {i} | {title} | {src} | {pub} | {url} | `{a.hash}` |")
    n = len(rows)
    lines: list[str] = []
    lines.append(f"# Methods appendix — {_one_line(case_name) if case_name else 'untitled analysis'}")
    lines.append("")
    lines.append(f"*Generated by Open Omniscience v{_app_version()} on {now} "
                 f"(schema `{METHODS_SCHEMA}`).*")
    lines.append("")
    lines.append("## Selection")
    if query:
        lines.append(f"- **Query (as entered, line breaks shown as spaces; Boolean FTS):** {_code_span(query)}")
        lines.extend(_reading_lines(reading))
        lines.extend(_filter_lines(filters))
        which = ("every article the search matched that passes every filter above" if filters
                 else "every article the search matched")
        lines.append(f"- **Articles selected:** {n} (exact: {which}, read as stated here, "
                     f"all listed below; none chosen by relevance)")
    else:
        given = ids_given if ids_given is not None else n
        lines.append(f"- **Selection:** {given} explicitly listed article id(s) (no query).")
        lo = {k: int(v) for k, v in (left_out or {}).items()}
        n_out = sum(lo.values())
        lines.append(f"- **Articles selected:** {n} (exact: the listed ids that are stored articles"
                     + (" and not left out" if n_out else "") + ", all listed below"
                     + (f"; {given - n - n_out} of the ids named no stored article" if given > n + n_out else "") + ")")
        if n_out:
            lines.append(f"- **Left out:** {n_out} listed article(s), in neither the table nor the count: "
                         f"{lo.get('quarantined', 0)} set aside (quarantined), "
                         f"{lo.get('source_being_deleted', 0)} from a source being deleted.")
    lines.append(f"- **Corpus at generation time:** {corpus_total} stored articles"
                 + (f", published {corpus_range[0]} → {corpus_range[1]}"
                    if corpus_range[0] else ""))
    if notes:
        lines.append(f"- **Analyst notes:** {notes}")
    lines.append("")
    lines.append("## Articles (provenance)")
    lines.append("")
    lines.append("| # | Title | Source | Published | URL | Content SHA-256 |")
    lines.append("|---|-------|--------|-----------|-----|-----------------|")
    lines.extend(rows)
    lines.append("")
    lines.append("## Verification")
    lines.append("")
    lines.append(
        "Each row's hash is the SHA-256 of the stored article body (whitespace-"
        "normalised). To verify integrity and provenance independently of this tool, "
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
