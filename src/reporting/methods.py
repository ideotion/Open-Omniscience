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


def _cell(text: str) -> str:
    """Row 1181: a value printed into one cell of the provenance table: on one line (a line break in a stored title,
    source name or URL ended the row there and the rest became stray text or a row of its own), with ``|`` escaped so it
    cannot open another column."""
    return _one_line(text).replace("|", "\\|")


def _notes_lines(notes: str) -> list[str]:
    """Row 1181: the analyst's notes as written, line breaks kept, in a fenced block under their own item. Printed raw, a
    line break let a line of the notes become a heading, a list item, a table row or a count line of the appendix; inside
    the fence every line is shown as typed and none is read as Markdown (the fence is longer than any backtick run in the
    notes, so the notes cannot close it)."""
    body = [line.rstrip() for line in str(notes).splitlines()]
    while body and not body[-1].strip():
        body.pop()
    while body and not body[0].strip():
        body.pop(0)
    if not body:
        return []
    longest = run = 0
    for ch in "\n".join(body):
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    fence = "`" * max(3, longest + 1)
    return ["- **Analyst notes (as written):**", "", f"  {fence}text", *(f"  {line}" if line else "" for line in body),
            f"  {fence}"]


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
        src = _cell(getattr(a.source, "name", "") or "")
        title = _cell(a.title or "(untitled)")
        url = _cell(a.url)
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
        lines.append(f"- **Articles selected:** {n} (exact: every article the query matched, all listed below; "
                     f"none chosen by relevance)")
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
        lines.extend(_notes_lines(notes))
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
