"""
Persisted, downloadable import reports (S3.5, 2026-07-23 field-feedback workflow).

The 2026-07-20 maintainer ruling (field-feedback A1) asked for import-run reports
"downloadable ... JSON + Markdown, PERSISTED on disk, and the persisted reports RIDE
the backup export/import". The restore-merge path already computes a rich report
(src/backup/merge.py's ``run_restore``: corpus-delta before/after, per-table plan
tally, quarantine summary) but only persists it INSIDE the corpus DB itself
(``merge_batches.report_json``), which is not directly downloadable and does not
survive being a separate file a user can keep. This module is the missing piece: a
standalone JSON + Markdown FILE per import run, written under
``data_dir()/import_reports/``, so it (a) can be listed/downloaded via a small API
surface and (b) rides the encrypted oo-backup-2 export (wired into
``src.backup.artifact._collect_members`` alongside this module).

No fabricated numbers: every field in a persisted report is copied verbatim from a
real report dict already built by the restore-merge or newsletter-import path.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.monitoring import sentence
from src.monitoring.secret_scrub import scrubbed_value

_DIR_NAME = "import_reports"


def _reports_dir() -> Path:
    from src.paths import data_dir

    return data_dir() / _DIR_NAME


def _short_id() -> str:
    import secrets

    return secrets.token_hex(4)


def _scrubbed(report: dict[str, Any], secrets: tuple[str | None, ...]) -> dict[str, Any]:
    """``report`` with the passphrases taken out of every string in it, in every form the code writes
    them (``secret_scrub.scrubbed_value``: the process's own passphrase always, ``secrets`` besides, checked
    again after the scrub, a string withheld on any error). A report carries the engine's own
    check text (``verification``, ``problems``, a ``refused`` reason), which can quote what the engine
    was handed, and the file rides the debug bundle and the backup export. Applied here, where every
    report is written, so no caller has to remember it."""
    from src.monitoring.secret_scrub import UNREADABLE_TEXT, scrubbed_value

    out = scrubbed_value(report, *secrets)
    return out if isinstance(out, dict) else {"withheld": UNREADABLE_TEXT}


#: When the report file was last written, in nanoseconds since the epoch (row 137). The history lists reports by it rather than
#: by the file's mtime alone: NTFS stamps mtime from the coarse system clock (about 15.6 ms), so the reports of one checkpoint
#: tied there and listed in filename order instead of the order they were written.
_WRITTEN_AT_NS = "written_at_ns"


def persist_import_report(
    kind: str, report: dict[str, Any], *, run_id: str | None = None, secrets: tuple[str | None, ...] = ()
) -> Path:
    """Write ``report`` as a standalone JSON file under
    ``data_dir()/import_reports/<kind>-<UTC timestamp>-<run_id or a random short id>.json``.
    ``secrets`` are passphrases to take out of the report's text besides the process's own.

    Atomic (temp file + ``os.replace``, mirroring ``src/backup/folder_backup.py``'s
    ``_atomic_copy`` / ``src/backup/volumes.py``'s reassembly pattern) so a crash mid-write
    never leaves a half-written report file. UTF-8 explicit. Returns the final path.
    """
    d = _reports_dir()
    d.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    suffix = run_id if run_id else _short_id()
    name = f"{kind}-{ts}-{suffix}.json"
    dest = d / name
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        body = {**_scrubbed(report, secrets), _WRITTEN_AT_NS: time.time_ns()}
        tmp.write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def annotate_import_report(
    path: Path, fields: dict[str, Any], *, secrets: tuple[str | None, ...] = ()
) -> None:
    """Add ``fields`` to a report already on disk, atomically (the same temp file +
    ``os.replace`` as :func:`persist_import_report`), so a crash mid-write leaves the
    original report rather than half of one.

    ADDITIVE ONLY: an existing key is never overwritten. The import queue uses it to
    name the backup and the run a restore's own report came from (2026-09-26, I7) --
    facts the restore does not know -- and nothing it adds may change a number the
    restore measured."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return
    added = {k: v for k, v in fields.items() if k not in data}
    if not added:
        return
    data.update(_scrubbed(added, secrets))
    # Written again, so it is listed as written now, as its mtime says on a system that stamps files in nanoseconds; a
    # bookkeeping stamp, never a figure the restore measured, so the additive-only rule above does not cover it.
    data[_WRITTEN_AT_NS] = time.time_ns()
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


_LEFT_OUT_WHY = {
    "wrong": "the passphrase given does not open it",
    "unchecked": "its first volume does not open with the passphrase given, and its list of volumes could not be authenticated",
}
_LEFT_OUT_WITH_MD = {
    "large_data": "the large data in its folder",
    "hf_models": "the Hugging Face models it carries",
}


def _left_out_markdown(report: dict[str, Any]) -> str:
    """Row 1246: the report of the backups an import left out (row 1231, R1114), in words. Only what the file holds, read
    through the same sanitiser as the history listing."""
    from src.backup.import_queue import _left_out_for_status

    named = _left_out_for_status(report.get("left_out"), capped=False)
    lines = ["# Import report (backups left out)", ""]
    lines.append(
        "These backups were left out of the import because the passphrase given does not open them or could not be checked. "
        "Nothing from them was imported, and the other backups did not wait for them. Import them again with the right passphrase."
    )
    lines.append("")
    if not named:
        lines.append("This report names no backup it can read.")
    for lo in named:
        why = _LEFT_OUT_WHY.get(str(lo.get("why")), "")
        if lo.get("reason"):
            why += f" ({lo['reason']})"
        lines.append(f"- {_md_code(scrubbed_value(lo.get('label') or ''))}: {why}.")
        for w in lo.get("with") or ():
            if w in _LEFT_OUT_WITH_MD:
                lines.append(f"  - Left out with it: {_LEFT_OUT_WITH_MD[w]}.")
    return "\n".join(lines) + "\n"


def _fmt_gb(n: Any) -> str:
    """Bytes in the budget's own unit (``src.versioned.budget.BYTES_PER_GB``), one decimal."""
    from src.versioned.budget import BYTES_PER_GB

    try:
        return f"{int(n) / BYTES_PER_GB:,.1f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_count(n: Any) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "—"


def render_import_report_markdown(report: dict[str, Any]) -> str:
    """A short, honest, human-readable Markdown rendering of an import/restore report.

    Pure function -- takes exactly the numbers already present in ``report`` (never
    invents one). The headline is stated in the ARTICLES unit specifically (never a
    cross-table row-sum across every merged table -- the maintainer's own 2026-07-20
    complaint: "4,855,433 imported ... I'm sure it doesn't contain 5 million articles").
    """
    if report.get("kind") == _LEFT_OUT_KIND:
        return _left_out_markdown(report)
    lines: list[str] = []
    kind = report.get("kind") or report.get("artifact_kind") or "import"
    lines.append(f"# Import report ({kind})")
    lines.append("")
    # WHICH BACKUP this is (2026-09-26, I7). Every report of a multi-backup run was
    # headed by the format alone, so two reports of one import read identically and
    # neither named the folder it came from.
    run = report.get("import_run")
    if isinstance(run, dict) and (run.get("label") or run.get("path")):
        src_line = f"Source: `{run.get('label') or run.get('path')}`"
        if run.get("path") and run.get("path") != run.get("label"):
            src_line += f" (`{run['path']}`)"
        lines.append(src_line)
        if run.get("position") and (run.get("items_total") or 0) > 1:
            lines.append(
                f"Item {run['position']} of the {run['items_total']} in one import; "
                "each backup's own report is listed in the import history."
            )
        lines.append("")
    cp = report.get("committed_at_checkpoint")
    if isinstance(cp, dict):
        lines.append(
            "Merged into the import's working copy and written to your corpus at the "
            f"checkpoint that saved `{cp.get('by_item') or 'the next backup'}`."
        )
        lines.append("")

    # OUTCOME FIRST. A run that aborted or was killed still carries a `plan`
    # (it is computed before the commit point), so headlining the plan's article
    # count unconditionally printed "**686,896 new articles**" at the top of a
    # run that committed nothing -- a fabricated success on the one artefact a
    # human actually opens. The plan is still shown below, under a heading that
    # says what it is: intended, not applied.
    outcome = str(report.get("outcome") or "").lower()
    committed = outcome in ("", "ok", "done", "success", "committed")
    if not committed:
        lines.append(f"> **This run did not complete — outcome: `{outcome}`.**")
        reason = report.get("note") or report.get("reason") or report.get("error")
        if reason:
            lines.append(f"> {reason}")
        if report.get("died_in_stage"):
            lines.append(f"> Last stage entered: `{report['died_in_stage']}`.")
        if report.get("last_seen_at"):
            lines.append(f"> Last observed alive: {report['last_seen_at']}.")
        lines.append(
            "> The numbers below describe what this import WOULD have merged; "
            "they are not a record of what the corpus now contains."
        )
        lines.append("")
        stages = report.get("stages")
        if stages:
            lines.append("## Stage timings up to the interruption")
            lines.append("")
            lines.append("| stage | seconds |")
            lines.append("| --- | ---: |")
            for nm, secs in stages.items():
                lines.append(f"| {nm} | {secs} |")
            lines.append("")

    plan = report.get("plan") or {}
    articles_plan = plan.get("articles") or {}
    new_articles = articles_plan.get("new")
    dup_articles = articles_plan.get("duplicate")
    if new_articles is not None and not committed:
        lines.append(
            f"**{_fmt_count(new_articles)} articles were planned** "
            "(NOT merged — see the outcome above)."
        )
    elif new_articles is not None:
        headline = f"**{_fmt_count(new_articles)} new articles**"
        if dup_articles:
            headline += f" ({_fmt_count(dup_articles)} duplicates skipped)"
        lines.append(headline)
    elif "tally" in report:
        tally = report["tally"] or {}
        headline_n = tally.get("new") or tally.get("imported")
        if headline_n is not None:
            lines.append(f"**{_fmt_count(headline_n)} new articles imported**")
    lines.append("")

    if plan:
        lines.append("## Per-table breakdown")
        lines.append("")
        lines.append("| table | new | duplicate | conflict |")
        lines.append("| --- | ---: | ---: | ---: |")
        for table_name, counts in sorted(plan.items()):
            # Underscore keys are non-table diagnostic blocks (_unmerged_tables,
            # _source_qualification); they have no new/duplicate/conflict and would
            # render as a row of em-dashes.
            if not isinstance(counts, dict) or table_name.startswith("_"):
                continue
            lines.append(
                f"| {table_name} | {_fmt_count(counts.get('new'))} "
                f"| {_fmt_count(counts.get('duplicate'))} | {_fmt_count(counts.get('conflict'))} |"
            )
        lines.append("")

        # A few of the rows this run actually added, by name. The counts above say how
        # much arrived; a reader checking whether the right corpus was imported needs to
        # see WHAT. The merge has always computed these (`DomainResult.samples`) and
        # until 2026-09-07 always computed them empty, so nothing rendered them -- the
        # field being populated is worth nothing if it stops at the JSON.
        examples = [
            (t, c["samples"])
            for t, c in sorted(plan.items())
            if isinstance(c, dict) and not t.startswith("_") and c.get("samples")
        ]
        if examples:
            lines.append("### Examples of what was added")
            lines.append("")
            lines.append(
                "A few per table, not a full list — the count above is the exact figure."
            )
            lines.append("")
            for table_name, samples in examples:
                # Code-spanned, because these are arbitrary strings off the web: an
                # article title carrying `*` or `_` would otherwise render as emphasis
                # and the name SHOWN would not be the name stored.
                shown = ", ".join(f"`{str(x)}`" for x in samples)
                lines.append(f"- **{table_name}**: {shown}")
            lines.append("")

    delta = report.get("corpus_delta")
    if delta and "before" in delta and "after" in delta:
        lines.append("## Corpus growth (before → after)")
        lines.append("")
        lines.append("| dimension | before | after |")
        lines.append("| --- | ---: | ---: |")
        before, after = delta["before"], delta["after"]
        for dim in ("articles", "sources", "languages", "countries", "keywords"):
            if dim in before or dim in after:
                lines.append(f"| {dim} | {_fmt_count(before.get(dim))} | {_fmt_count(after.get(dim))} |")
        if before.get("date_min") or after.get("date_max"):
            lines.append(
                f"| date span | {before.get('date_min') or '—'} .. {before.get('date_max') or '—'} "
                f"| {after.get('date_min') or '—'} .. {after.get('date_max') or '—'} |"
            )
        lines.append("")

    held = plan.get("_article_hashes") if isinstance(plan, dict) else None
    if isinstance(held, dict) and any(held.get(k) for k in ("unmatched_added", "unmatched_already_held", "local_rekeyed", "left_out")):
        lines.append("## Articles whose recorded hash is not a hash of their text")
        lines.append("")
        if held.get("unmatched_added") or held.get("unmatched_already_held"):
            lines.append(
                f"- {_fmt_count(held.get('unmatched_added'))} articles of the backup were added under a neutral key, and "
                f"{_fmt_count(held.get('unmatched_already_held'))} were already here with the same text. Their recorded hash matched "
                "their own text under no formula this app has used, or could not be checked against it, so it is kept beside them as unchecked and is not used to "
                "decide that another text is already stored."
            )
        if held.get("local_rekeyed"):
            lines.append(
                f"- {_fmt_count(held.get('local_rekeyed'))} articles already in this corpus had such a hash, and it belonged to "
                "an article of this backup. They were given a neutral key too. Their text was not changed."
            )
            for r in held.get("rekeyed") or []:
                lines.append(f"  - article {_fmt_count(r.get('article_id'))}: now `{r.get('key')}`")
        if held.get("left_out"):
            lines.append(f"- {_fmt_count(held.get('left_out'))} articles of the backup were left out: they hold no text, or repeat "
                         "another article of the backup. What was attached to them (links, analyses, notes) was not kept.")
        lines.append("")

    meta = plan.get("_article_metadata") if isinstance(plan, dict) else None
    if isinstance(meta, dict) and meta.get("articles_enriched"):
        lines.append("## Metadata gained from duplicate articles")
        lines.append("")
        lines.append(
            f"- {_fmt_count(meta.get('articles_enriched'))} articles you already had "
            "gained metadata this corpus had never recorded. The article itself was a "
            "duplicate and was not stored again; only the missing fields were filled, "
            "and nothing measured here was overwritten."
        )
        for col, n in sorted((meta.get("by_column") or {}).items()):
            lines.append(f"  - {col}: {_fmt_count(n)}")
        lines.append("")

    carry = plan.get("_derived_carry") if isinstance(plan, dict) else None
    if isinstance(carry, dict):
        _carry_markdown(lines, carry)

    qual = plan.get("_source_qualification") if isinstance(plan, dict) else None
    if isinstance(qual, dict):
        gained_q = (qual.get("introduced_qualified") or 0) + (qual.get("adopted_qualified") or 0)
        gained_d = (
            qual.get("introduced_disqualified") or 0
        ) + (qual.get("adopted_disqualified") or 0)
        if (
            gained_q
            or gained_d
            or qual.get("local_verdict_kept")
            or qual.get("catalogue_stamp_kept")
            or qual.get("confirmed_qualified")
        ):
            lines.append("## Source qualification")
            lines.append("")
            if gained_q:
                lines.append(
                    f"- **{_fmt_count(gained_q)} qualified sources** arrived with this import "
                    f"({_fmt_count(qual.get('introduced_qualified'))} on sources it added, "
                    f"{_fmt_count(qual.get('adopted_qualified'))} on sources already here that "
                    "had never been judged)."
                )
            if gained_d:
                lines.append(
                    f"- {_fmt_count(gained_d)} sources arrived DISQUALIFIED and are kept out "
                    "of collection (a verdict another instance already reached — carried so a "
                    "known-bad source is not re-trialled here from scratch)."
                )
            if qual.get("local_verdict_kept"):
                kept_line = (
                    f"- {_fmt_count(qual.get('local_verdict_kept'))} sources already carried a "
                    "verdict of their own (reached on this machine, or taken from an earlier "
                    "import); those were left exactly as they were"
                )
                if qual.get("local_verdict_disagreed"):
                    kept_line += (
                        f", including {_fmt_count(qual.get('local_verdict_disagreed'))} where the "
                        "incoming corpus disagreed — the verdict already here was kept"
                    )
                lines.append(kept_line + ".")
            if qual.get("catalogue_stamp_kept"):
                lines.append(
                    f"- {_fmt_count(qual.get('catalogue_stamp_kept'))} sources carry only the "
                    "shipped catalogue's own stamp (nothing was measured here) and the incoming "
                    "corpus had nothing measured for them; they were left as they were."
                )
            if qual.get("confirmed_qualified"):
                lines.append(
                    f"- {_fmt_count(qual.get('confirmed_qualified'))} catalogue-stamped sources "
                    "were already collectable and now also carry the same verdict measured on "
                    "another instance; they are not counted as newly qualified."
                )
            engines = qual.get("engines") or {}
            if engines:
                shown = ", ".join(
                    f"{name} ({_fmt_count(n)})" for name, n in sorted(engines.items())
                )
                lines.append(f"- Judged by: {shown}.")
            span_lo, span_hi = qual.get("qualified_at_min"), qual.get("qualified_at_max")
            if span_lo or span_hi:
                lines.append(f"- Qualification dates: {span_lo or '—'} .. {span_hi or '—'}.")
            lines.append("")

    living = report.get("living_sources")
    if isinstance(living, dict) and living.get("lanes"):
        _living_sources_markdown(lines, living)

    ann = report.get("annotations")
    if isinstance(ann, dict) and isinstance(ann.get("mine"), dict):
        _annotations_markdown(lines, ann["mine"])

    work = report.get("work_induced")
    if work:
        lines.append("## Work induced")
        lines.append("")
        if "sources_pending" in work:
            lines.append(
                f"- {_fmt_count(work['sources_pending'])} sources in the corpus are enabled "
                "but not yet qualified (total across the whole corpus, not just this import)."
            )
        if "sources_candidates" in work:
            lines.append(
                f"- {_fmt_count(work['sources_candidates'])} discovered source candidates "
                "await qualification review (corpus-wide total)."
            )
        lines.append("")

    scr = report.get("screening")
    if isinstance(scr, dict):
        lines.append("## Junk screening")
        lines.append("")
        # Each figure names its scope: this import's queue, then the corpus-wide count (older reports carry the bare keys).
        from_run = scr.get("queued_from_this_import", scr.get("queued"))
        in_corpus = scr.get("not_screened_in_your_corpus", scr.get("not_screened"))
        lines.append(
            f"- {_fmt_count(from_run)} articles from this import were queued for the junk screening, which runs "
            "in the background once the import has finished. Until an article is screened it stays readable and searchable, "
            "and the keyword figures, trends and other aggregates leave it out."
        )
        if isinstance(in_corpus, int) and in_corpus > 0:
            lines.append(
                f"- {_fmt_count(in_corpus)} articles in your corpus were not screened yet when this report was written "
                "(across the whole corpus, not just this import)."
            )
        elif in_corpus is None:  # an unread count is said, never left out or printed as 0 (R775)
            lines.append("- The number of articles in your corpus not screened yet could not be read.")
        lines.append("")

    ana = report.get("analysis")
    if isinstance(ana, dict):
        # R832 / R830 Q3 (row 421): said while above 0, never at 0; an unread count is said, never left out or printed as 0.
        na = ana.get("not_analysed_in_your_corpus")
        if ana.get("not_analysed_unread"):
            lines.append("## Analysis")
            lines.append("")
            lines.append("- The number of articles in your corpus not analysed yet could not be read.")
            lines.append("")
        elif isinstance(na, int) and na > 0:
            lines.append("## Analysis")
            lines.append("")
            lines.append(
                f"- {_fmt_count(na)} articles in your corpus were not analysed yet when this report was written "
                "(across the whole corpus, not just this import). The re-index runs in the background; until it has "
                "finished an article it stays readable and searchable, but some or all of its keywords, dates, places "
                "and people may not be there yet, so the analyses may leave it out or count it only in part."
            )
            lines.append("")

    qs = report.get("quarantine_summary")
    if qs:
        lines.append("## Quarantine screening")
        lines.append("")
        lines.append(
            f"- Scanned {_fmt_count(qs.get('scanned'))} of the newly-imported articles; "
            f"quarantined {_fmt_count(qs.get('quarantined'))} as likely non-article junk "
            f"({_fmt_count(qs.get('newly_written'))} newly stamped, "
            f"{_fmt_count(qs.get('already_quarantined'))} already flagged)."
        )
        by_reason = qs.get("by_reason") or {}
        for reason, n in sorted(by_reason.items()):
            lines.append(f"  - {reason}: {_fmt_count(n)}")
        lines.append("")

    # R448: a signing key the backup carried and the restore did not place is a change of identity the operator meets
    # later (the next export makes a new key), so it is said here, where the outcome is read, and not only in the JSON.
    side = report.get("side_files")
    keys = side.get("keys") if isinstance(side, dict) else None
    keys = keys if isinstance(keys, dict) else {}
    not_placed = keys.get("not_placed")
    if not_placed:
        lines.append("## Signing keys not restored")
        lines.append("")
        lines.append(
            "These files from the backup's keys folder were not placed on this install; each one stays in the backup, "
            "and the reason is given beside it. A signing key that is not placed is replaced by a new one the next "
            "time this install signs, so what it signs from then on is signed by a new identity; what the old key "
            "signed stays verifiable against its public key."
        )
        lines.append("")
        for entry in not_placed:
            if isinstance(entry, dict):
                lines.append(f"- {_md_code(entry.get('name'))}: {entry.get('reason')}")
        # R808: the files that are not keys this app creates are counted whole and listed only up to a cap
        other = keys.get("not_app_keys")
        if (
            isinstance(other, dict)
            and isinstance(other.get("count"), int)
            and isinstance(other.get("listed"), int)
            and other["count"] > other["listed"]
        ):
            lines.append(
                f"- and {_fmt_count(other['count'] - other['listed'])} more files that are not keys this app creates "
                f"({_fmt_count(other['count'])} in all), not listed one by one"
            )
        # R811 (3): what a signer's key not placed means when this install has no key of that signer
        notes = [str(n["note"]) for n in keys.get("notes") or () if isinstance(n, dict) and isinstance(n.get("note"), str)]
        if notes:
            lines.append("")
            lines.extend(notes)
        lines.append("")

    # Row 603: a settings or log file of the backup whose name is not one this app writes is not restored; said where the outcome is read
    refused_side = _refused_side_files(side if isinstance(side, dict) else {})
    if refused_side:
        lines.append("## Backup files not restored")
        lines.append("")
        lines.append(
            "These settings and log files in the backup do not have a name this app writes for them, so they were not "
            "written on this install; each one stays in the backup."
        )
        lines.append("")
        lines.extend(f"- {_md_code(n)}" for n in refused_side[:_REFUSED_SIDE_LISTED])
        if len(refused_side) > _REFUSED_SIDE_LISTED:
            lines.append(f"- and {_fmt_count(len(refused_side) - _REFUSED_SIDE_LISTED)} more, not listed one by one")
        lines.append("")

    # Row 1487 (R1188): an import never changes this computer's settings, so the settings files it left are named
    left_settings = _settings_files_left(side if isinstance(side, dict) else {})
    if left_settings:
        lines.append("## Settings not restored")
        lines.append("")
        lines.append(
            "An import never changes this computer's settings, so these settings files were left in the backup. Set your "
            "connection, proxy and other choices on this computer yourself."
        )
        lines.append("")
        lines.extend(f"- {_md_code(n)}" for n in left_settings)
        lines.append("")

    # R613: on an install that holds no passphrase a carried encrypted key is placed exactly as carried, never in the
    # clear, and it cannot sign here until it is unlocked; that is said where the outcome is read, with what stops
    # meanwhile, the backup export first (a backup is the operator's safety net, and every backup is signed).
    still_encrypted = [e for e in keys.get("still_encrypted") or () if isinstance(e, dict)]
    if still_encrypted:
        names = {_key_name(e.get("name")) for e in still_encrypted}
        opened_with = {str(e.get("opened_with")) for e in still_encrypted}
        lines.append("## Signing keys still encrypted")
        lines.append("")
        if _EVIDENCE_KEY in names:
            lines.append(
                "**Backups cannot be exported until the evidence key is unlocked.** Every backup is signed with "
                f"{_md_code(_EVIDENCE_KEY)}, so a backup export (and an evidence bundle export) stops with an error "
                "while that key is still encrypted."
            )
            lines.append("")
        lines.append(
            "This install holds no passphrase, so these signing keys from the backup were placed exactly as they were "
            "carried, still encrypted. They were not written in the clear. Each one is listed with the passphrase "
            "that opens it. To use them, set OO_KEY_PASSPHRASE to that passphrase and restart; until then, anything "
            "this install signs with them stops with an error that names the key."
        )
        if len(opened_with) > 1:
            lines.append("")
            lines.append(
                "These keys open with different passphrases, and OO_KEY_PASSPHRASE holds one, so only the keys that "
                "one opens can be unlocked at a time."
            )
        if names & _CUSTODY_KEYS:
            lines.append("")
            lines.append(
                "While the custody key is locked and chain-of-custody logging is on, each article collected logs a "
                "warning and its custody entry waits in the pending queue. The waiting entries are written, marked "
                "late, at the end of the first collection pass after the key is unlocked."
            )
        lines.append("")
        for entry in still_encrypted:
            opened = _OPENED_WITH.get(str(entry.get("opened_with")), _OPENED_WITH["given"])
            lines.append(f"- {_md_code(entry.get('name'))}: opens with {opened}")
        lines.append("")

    identities = keys.get("identities")
    if identities:
        lines.append("## Signing identity taken from the backup")
        lines.append("")
        lines.append(
            "This install had no key of its own for these signers, so it now signs as the install that made the "
            "backup. What it signs from now on carries the public key below, the same value its evidence bundles "
            "and custody records show."
            + (" A key listed above as still encrypted signs only once it is unlocked." if still_encrypted else "")
        )
        lines.append("")
        for entry in identities:
            if isinstance(entry, dict):
                lines.append(f"- {_md_code(entry.get('name'))}: Ed25519 public key {_md_code(entry.get('ed25519_public_key'))}")
        lines.append("")
        # R1142 (row 1304): the visible mark on a custody key that has no post-quantum half
        alone = keys.get("no_post_quantum_half")
        if isinstance(alone, list) and alone:
            lines.append(
                "Restored without a post-quantum half, because the backup holds none. What it signs is signed without a "
                "post-quantum half (Ed25519 only, not quantum-resistant) until this installation adds one:"
            )
            lines.append("")
            lines.extend(f"- {_md_code(name)}" for name in alone)
            lines.append("")

    return "\n".join(lines)


#: The evidence key: every backup and every evidence bundle is signed with it (R613's report section names it first).
_EVIDENCE_KEY = "keys/evidence_ed25519.pem"
#: The chain-of-custody signer's pair: while it is locked, ingest queues its entries as pending.
_CUSTODY_KEYS = frozenset({"keys/custody_ed25519.pem", "keys/custody_ml_dsa_65.key"})
#: The passphrase that opened a key still encrypted, BY ROLE (the restore records the role, never the passphrase).
_OPENED_WITH = {
    "backup": "the backup's passphrase",
    "corpus": "the passphrase of the backup's corpus",
    "backup and corpus": "the passphrase given for both the backup and its corpus",
    "given": "a passphrase this restore was given",
}


#: Plain words for the parts of an extraction engine's identity (R824, row 405). A part not listed here is shown by its code name, never
#: dropped: the report names every part that differs.
_ENGINE_PART_WORDS = {
    "schema": "the stamp format",
    "extractor": "the extractor",
    "gazetteer": "the extractor's place list",
    "indexer": "the extraction version",
    "data": "the stoplists, keyword rings or place lists (data files)",
    "python": "the Python version",
    "unicode": "the Unicode tables",
    "unrecognised": "a part this version of the app does not know",
}


def _engine_part(name: str) -> str:
    outer, _, inner = name.partition(":")
    if inner == "unrecognised":
        return _ENGINE_PART_WORDS["unrecognised"]
    if outer == "distributions" and inner:
        return f"the installed dictionary {inner}"
    if outer == "switches" and inner:
        return f"the setting {inner}"
    return _ENGINE_PART_WORDS.get(outer, name)


def _carry_markdown(lines: list[str], carry: dict[str, Any]) -> None:
    """Which already-extracted rows the import reused instead of extracting again (R24, R824), and, for the articles it could not reuse,
    WHAT differed between the engine that extracted them and this one. Counts and part names only, from the merge's own plan."""
    stages = (
        ("Keywords and dates", "planned", "stamped", "differences"),
        ("Places, people and organisations", "www_planned", "www_stamped", "www_differences"),
    )
    lines.append("## Extraction reused from the backup")
    lines.append("")
    if carry.get("reason"):
        lines.append(f"- Nothing was reused: {carry['reason']}.")
    for label, planned, stamped, diff_key in stages:
        lines.append(
            f"- {label}: {_fmt_count(carry.get(planned))} articles reused, of {_fmt_count(carry.get(stamped))} "
            "extracted by an engine identical to this one."
        )
        diff = carry.get(diff_key)
        if not isinstance(diff, dict):
            continue
        if diff.get("available") is False:
            lines.append("  - What differed for the other articles could not be worked out on this computer.")
            continue
        if not diff.get("articles"):
            continue
        lines.append(
            f"  - {_fmt_count(diff.get('articles'))} articles were extracted by a different engine and are extracted again here. "
            "What differs, by number of articles (an article can count under several):"
        )
        for name, n in sorted((diff.get("components") or {}).items(), key=lambda kv: (-int(kv[1] or 0), kv[0])):
            lines.append(f"    - {_engine_part(str(name))}: {_fmt_count(n)}")
        if diff.get("could_not_be_read"):
            lines.append(
                f"    - could not be read (the backup does not record what that engine was): {_fmt_count(diff['could_not_be_read'])}"
            )
    lines.append("")


def _key_name(value: object) -> str:
    """A manifest key name with ``/`` between its parts, whichever system wrote the backup (Windows writes ``\\``)."""
    return str(value).replace("\\", "/")


def _md_code(value: object) -> str:
    """``value`` as inline code that cannot break out of its line: a backtick and every character that is not
    printable (a newline, a control character, a line separator) is written as its ``\\uXXXX`` escape (``\\UXXXXXXXX``
    above U+FFFF, so where an escape ends is never in doubt). A name comes from the backup's manifest, which whoever made the backup wrote, so it is never pasted into the Markdown raw."""
    text = str(value)
    return "`" + "".join(ch if ch.isprintable() and ch != "`" else _escape(ch) for ch in text) + "`"


def _escape(ch: str) -> str:
    code = ord(ch)
    return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"


def _safe_report_path(filename: str) -> Path | None:
    """Resolve ``filename`` under the reports dir, refusing any path traversal (the same
    resolve()-and-contain check ``src/backup/folder_backup.py``'s ``_safe_member_path``
    uses). Rejects a name containing a path separator or ``..`` outright before ever
    touching the filesystem."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    base = _reports_dir()
    candidate = base / filename
    try:
        base_r = base.resolve()
        cand_r = candidate.resolve()
    except OSError:
        return None
    if cand_r != base_r and base_r not in cand_r.parents:
        return None
    return candidate


#: A report bigger than this is not parsed for its outcome during a listing --
#: the listing must stay cheap. Unknown is reported as unknown.
_OUTCOME_PARSE_MAX_BYTES = 4 * 1024 * 1024


#: Outcome strings that mean the run reached its commit point. Shared with the
#: Markdown renderer's own reading of the same field, so a listing and a rendered
#: report can never disagree about whether a run committed.
_COMMITTED_OUTCOMES = ("", "ok", "done", "success", "committed")


def _report_facts(p: Path, size_bytes: int) -> dict[str, Any]:
    """The facts a LISTING needs, from ONE parse of the report.

    ``outcome`` is ``"ok"`` / the report's own outcome / ``"unknown"``. A report with
    no ``outcome`` key at all predates that field and came from the success path (it
    is written after the commit), so it reads ``ok``. An unreadable or oversized one
    reads ``unknown`` -- never ``ok``, because guessing success is the one direction
    that misleads.

    ``articles`` is the figure the report itself headlines, in the ARTICLES unit --
    never a cross-table row-sum (the maintainer's own 2026-07-20 complaint). It is
    ABSENT when the report could not be read or carries no article figure: a 0 there
    would say "this import added nothing", which is a different fact from "we could
    not tell". ``articles_basis`` says which of two things the number IS --
    ``"merged"`` for a committed run, ``"planned"`` for one that did not complete,
    whose plan is computed before the commit point and describes what it WOULD have
    merged. Publishing the count without the basis is how a killed run's plan comes
    to be read as a corpus change.
    """
    if size_bytes > _OUTCOME_PARSE_MAX_BYTES:
        return {"outcome": "unknown"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a torn/half-written report is not a success
        return {"outcome": "unknown"}
    if not isinstance(data, dict):
        return {"outcome": "unknown"}
    outcome = str(data.get("outcome") or "ok")
    out: dict[str, Any] = {"outcome": outcome}
    stamp = data.get(_WRITTEN_AT_NS)
    if isinstance(stamp, int) and not isinstance(stamp, bool) and stamp > 0:
        out[_WRITTEN_AT_NS] = stamp
    if p.stem.split("-", 1)[0] == _LEFT_OUT_KIND:
        return {**out, **_left_out_facts(data)}
    # WHICH IMPORT RUN, and which backup of it (2026-09-26, I7): one run of several
    # backups leaves one report per backup, and the "Last import" line sums a run's
    # reports rather than quoting whichever backup happened to finish last.
    run = data.get("import_run")
    if isinstance(run, dict):
        if isinstance(run.get("id"), str) and run["id"]:
            out["run_id"] = run["id"]
        if run.get("label"):
            out["label"] = scrubbed_value(str(run["label"]))  # an older build's report is listed as it is read, so it is checked here
    # R729: pages the backup's living-source stores made this computer follow, so the
    # "Last import" line can say it where the outcome is read. Absent when none.
    living = data.get("living_sources")
    if isinstance(living, dict):
        with contextlib.suppress(TypeError, ValueError):
            followed = int(living.get("newly_followed") or 0)
            if followed > 0:
                out["newly_followed"] = followed
        # Lanes this backup still owes (deferred behind an import queue, or failed): the
        # line says so visibly, with what to do, until a later import merges them.
        owed = sum(
            1
            for x in living.get("lanes") or ()
            if isinstance(x, dict) and x.get("state") in ("deferred", "failed", "partial")
        ) or (1 if living.get("error") else 0)
        if owed:
            out["lanes_owed"] = owed
    committed = str(data.get("outcome") or "").lower() in _COMMITTED_OUTCOMES
    raw_plan = data.get("plan")
    plan: dict[str, Any] = raw_plan if isinstance(raw_plan, dict) else {}
    raw_articles = plan.get("articles")
    articles: dict[str, Any] = raw_articles if isinstance(raw_articles, dict) else {}
    n = articles.get("new")
    if n is None and isinstance(data.get("tally"), dict):
        tally = data["tally"]
        n = tally.get("new") if tally.get("new") is not None else tally.get("imported")
    if n is not None:
        try:
            out["articles"] = int(n)
        except (TypeError, ValueError):
            # A non-numeric figure is not a figure. Dropping it keeps the absent
            # case honest rather than coercing it to something plausible.
            return out
        out["articles_basis"] = "merged" if committed else "planned"
        dup = articles.get("duplicate")
        if dup is not None:
            # Same rule as the figure above: a non-numeric duplicate count is not a
            # count, and it is left ABSENT rather than coerced to a plausible zero.
            with contextlib.suppress(TypeError, ValueError):
                out["duplicates"] = int(dup)
    return out


#: Row 1246: the kind of the report that names the backups an import left out (``import_queue.LEFT_OUT_REPORT_KIND``).
_LEFT_OUT_KIND = "leftout"


#: Row 1246: the most left-out names one listing entry carries (the import queue's reload bound).
_LEFT_OUT_LISTED_MAX = 1000


def _left_out_facts(data: dict[str, Any]) -> dict[str, Any]:
    """Row 1246: what the history and the "Last import" line say of a left-out report: its run, and the backups it names,
    read back through the import queue's own sanitiser (the file is untrusted input, as the queue's persisted state is), each
    label checked again for a passphrase as a listed label always is. No article figure: a left-out backup added none, and a 0
    would read as a count."""
    from src.backup.import_queue import _left_out_for_status

    out: dict[str, Any] = {}
    run = data.get("import_run")
    if isinstance(run, dict) and isinstance(run.get("id"), str) and run["id"]:
        out["run_id"] = run["id"]
    # The count is every entry the run named (R1108); the names the listing carries stop at the queue's own bound, so a
    # planted report from someone else's backup cannot make one listing tens of megabytes (security read). The report itself,
    # opened from the history, names them all.
    every = _left_out_for_status(data.get("left_out"), capped=False)
    named = every[:_LEFT_OUT_LISTED_MAX]
    for lo in named:
        lo["label"] = scrubbed_value(lo["label"])
    out["left_out"] = named
    out["left_out_total"] = len(every)
    return out


def list_import_reports() -> list[dict[str, Any]]:
    """Every persisted report, newest first. Read-only; an empty/missing directory is
    simply an empty list (never an error -- a fresh install has no reports yet)."""
    d = _reports_dir()
    if not d.is_dir():
        return []
    out: list[dict[str, Any]] = []
    order: list[tuple[int, int, str]] = []
    for p in sorted(d.glob("*.json")):
        try:
            stat = p.stat()
        except OSError:
            continue
        # filename shape: <kind>-<timestamp>-<id>.json
        kind = p.stem.split("-", 1)[0]
        facts = _report_facts(p, stat.st_size)
        # newest first by when each was WRITTEN: the report's own stamp, else (a report from before row 137, or one that could
        # not be read) its mtime; equal stamps fall back to the mtime and then the filename, so the order is the same on every read
        written = facts.pop(_WRITTEN_AT_NS, None) or stat.st_mtime_ns
        order.append((written, stat.st_mtime_ns, p.name))
        out.append(
            {
                "filename": p.name,
                "kind": kind,
                # The kind alone CANNOT carry this: "restore-partial-…" splits to
                # kind "restore", identical to a fully-committed one, so a crashed
                # run listed as a normal one. Read the outcome out of the file --
                # a listing that erases the distinction is the conflation this
                # project forbids.
                # ONE parse, several facts: the outcome AND the article figure the
                # report headlines, so the quiet "last import" line (Q201 = a) and
                # the history list (Q222 = b) need no second read per entry.
                **facts,
                "created_at": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                "size_bytes": stat.st_size,
            }
        )
    return [r for _key, r in sorted(zip(order, out, strict=True), key=lambda kr: kr[0], reverse=True)]


def read_import_report(filename: str) -> dict[str, Any]:
    """Read + parse a persisted report by its exact filename. Raises ``FileNotFoundError``
    for an unknown/invalid/traversal-attempting name (never silently returns another
    file's contents)."""
    p = _safe_report_path(filename)
    if p is None or not p.is_file():
        raise FileNotFoundError(sentence.said("{filename}", filename=filename))
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data.pop(_WRITTEN_AT_NS, None)  # row 137: an ordering stamp, never part of the report shown or downloaded
    return data


_LANE_TITLES = {"wiki": "Wikipedia", "law": "Law", "osm": "Maps (OpenStreetMap)", "medical": "Medical papers (PubMed)"}


def _annotations_markdown(lines: list[str], mine: dict[str, Any]) -> None:
    """Row 1052 (R1024): your annotations and the backup's, merged by annotation; yours win on a conflict."""
    lines.append("## Your annotations")
    lines.append("")
    lines.append(
        f"- {_fmt_count(mine.get('added', 0))} added from the backup; {_fmt_count(mine.get('kept', 0))} of yours kept, none removed."
    )
    if mine.get("added") and mine.get("unsigned"):
        lines.append(
            "- This backup was not signed by this installation; its annotations were added because you had no annotations file here. "
            "Each is marked imported, and your exports never sign it as your own."
        )
    if mine.get("same"):
        lines.append(f"- {_fmt_count(mine['same'])} were already here.")
    if mine.get("conflicts"):
        lines.append(f"- {_fmt_count(mine['conflicts'])} were here with another note: your note was kept.")
    if mine.get("withheld"):
        lines.append(
            f"- {_fmt_count(mine['withheld'])} were not added: this backup was not signed by this installation, and your annotations "
            "go out signed as your own. They are held until you choose: Source integrity, Shared annotations, asks whether to add them, "
            "marked imported (never signed as yours), or let them go."
        )
    if mine.get("withheld_not_held"):
        lines.append(
            f"- {_fmt_count(mine['withheld_not_held'])} of those could not be held: the held annotations reached their limit. "
            "The backup still holds them."
        )
    if mine.get("refused"):
        lines.append(f"- {_fmt_count(mine['refused'])} in the backup were left out: not annotations, no date, or too large.")
    lines.append("")


def _living_sources_markdown(lines: list[str], living: dict[str, Any]) -> None:
    """R729: what the backup's living-source stores added here, and what they did not."""
    lines.append("## Living sources")
    lines.append("")
    followed = living.get("newly_followed")
    if followed:
        lines.append(
            f"**{_fmt_count(followed)} pages are newly followed on this computer.** The import fetched "
            "nothing: they join the ordinary schedule, and airplane mode, consent and the lane's own "
            "switch still decide whether anything is fetched."
        )
        lines.append("")
    if living.get("error"):
        lines.append(f"- Not merged ({living.get('error')}). The stores here are unchanged.")
    for lane in living.get("lanes") or ():
        if not isinstance(lane, dict):
            continue
        title = _LANE_TITLES.get(str(lane.get("kind")), "Unknown store")
        state = lane.get("state")
        if state not in ("merged", "partial"):
            lines.append(f"- {title}: not merged ({lane.get('reason') or state}). This store here is unchanged.")
            continue
        if state == "partial":
            lines.append(
                f"- {title}: merged in part in {lane.get('seconds')} s. **Some of it could not be copied because "
                "this computer's store was busy or could not be written; importing this backup again copies the rest.** "
                "What was copied stays."
            )
        else:
            lines.append(f"- {title}: merged in {lane.get('seconds')} s.")
        for table, counts in sorted((lane.get("tables") or {}).items()):
            if isinstance(counts, dict):
                shown = ", ".join(f"{k.replace('_', ' ')} {_fmt_count(v)}" for k, v in counts.items())
                lines.append(f"  - {table}: {shown}")
        budget = lane.get("budget")
        if isinstance(budget, dict) and budget.get("over"):
            lines.append(
                f"  - **This store is now over its budget**: it holds {_fmt_gb(budget.get('bytes'))} GB and its "
                f"budget is {_fmt_count(budget.get('budget_gb'))} GB. Nothing was removed. It fetches nothing new "
                "until it is back under budget or the budget is raised (Settings > Storage)."
            )
        newer = [str(c) for c in (lane.get("osm_newer_in_backup") or ()) if isinstance(c, str)]
        if newer:
            # R739: a country both computers hold keeps this computer's copy whole, even when
            # the backup's stands later; that is said, never done silently.
            noun = "country" if len(newer) == 1 else "countries"
            lines.append(
                f"  - **The backup holds a newer copy of {_fmt_count(len(newer))} {noun} this computer already has** "
                f"({', '.join(newer)}). This computer's copy was kept whole; nothing in it was replaced. Its daily "
                "update, or cutting the country again, brings it forward."
            )
        unfinished = [str(c) for c in (lane.get("osm_unfinished_here") or ()) if isinstance(c, str)]
        if unfinished:
            noun = "country" if len(unfinished) == 1 else "countries"
            lines.append(
                f"  - **The backup holds a finished copy of {_fmt_count(len(unfinished))} {noun} whose cut on this "
                f"computer never finished** ({', '.join(unfinished)}). This computer's copy was kept as it is; cutting "
                "the country again here finishes it."
            )
        med = lane.get("medical")
        if isinstance(med, dict):
            # R746: a paper both computers hold keeps this computer's row, and a row the backup holds in a
            # shape this build never writes is not copied; both are said, never done silently.
            med_newer = med.get("papers_backup_newer")
            if isinstance(med_newer, int) and med_newer > 0:
                lines.append(
                    f"  - **The backup holds a copy from a newer PubMed file of {_fmt_count(med_newer)} papers this computer "
                    "already has.** This computer's copy was kept whole; its next PubMed fetch reads that newer file itself."
                )
            refused = [(med.get(k), noun) for k, noun in (("papers_refused", "papers"), ("wanted_refused", "named identifiers"))]
            for n, noun in refused:
                if isinstance(n, int) and n > 0:
                    lines.append(
                        f"  - {_fmt_count(n)} {noun} in the backup were not copied: they were not in the form this "
                        "version writes."
                    )
        dropped = lane.get("warm_texts_dropped")
        if dropped:
            lines.append(
                f"  - {_fmt_count(dropped)} older page texts were not kept: a changed page keeps its latest "
                "and previous text only, as it does when this computer fetches them."
            )
    method = living.get("method")
    if method:
        lines.append("")
        lines.append(f"_{method}_")
    lines.append("")


#: Row 603: how many refused side files the report lists by name (the count covers every one).
_REFUSED_SIDE_LISTED = 50


def _settings_files_left(side: dict) -> list[str]:
    """The settings files of the backup a restore left there, as its report recorded them. Only names this app writes: a report can
    itself come from a backup."""
    from src.backup.artifact import _SETTINGS_FILES

    state = side.get("state")
    state = state if isinstance(state, dict) else {}
    out = []
    for name in _SETTINGS_FILES:
        entry = state.get(name)
        if isinstance(entry, dict) and entry.get("action") in ("not_restored", "kept-local"):
            out.append(name)
    return out


def _refused_side_files(side: dict) -> list[str]:
    """The names of the backup's settings (``state``) and log files a restore refused, as its report recorded them."""
    out: list[str] = []
    state = side.get("state")
    for name, entry in (state.items() if isinstance(state, dict) else ()):
        if not isinstance(entry, dict) or entry.get("action") != "refused":
            continue
        out.append(str(name))
    refused_logs = side.get("logs_refused")
    out.extend(str(n) for n in (refused_logs if isinstance(refused_logs, dict) else ()))
    return out
