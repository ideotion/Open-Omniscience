"""
Absorption guard for the unified Import/Export consolidation (Slices 1-3).

The scattered backup/restore panels were collapsed into two dialogs. This test
asserts the dialogs still route to EVERY always-works capability (the "never lose a
tool" lesson), and that the redundant panels + the capped single-file CREATE UI are
gone. Reads the static sources — no browser needed.
"""

from __future__ import annotations

from pathlib import Path

from tests.js_source_helper import app_js

_STATIC = Path(__file__).resolve().parents[1] / "src" / "static"
_APP = app_js()
_HTML = (_STATIC / "index.html").read_text(encoding="utf-8")


def test_unified_dialogs_exist():
    for needle in ('id="ux-export"', 'id="ux-import"', "openUnifiedExport(", "openUnifiedImport("):
        assert needle in _HTML or needle in _APP, needle


def test_export_dialog_covers_the_streaming_backup_capabilities():
    # inventory + the two always-works engines the removed panels used
    # R701: the dialog starts ONE export job, which drives the two engines server-side.
    for ep in ("/api/backup/inventory", "/api/backup/export/start"):
        assert ep in _APP, ep
    exp = (Path(__file__).resolve().parents[1] / "src/backup/export_job.py").read_text(encoding="utf-8")
    assert "vol.start_backup(" in exp and "fold.start(" in exp
    # "Everything" is the default selection: a present category is CHECKED (field ask
    # 2026-07-02) so a backup covers corpus + wiki + maps + models unless unticked.
    #
    # UPDATED DELIBERATELY 2026-09-17, not loosened. This pinned the exact expression
    # ``(d.count || 0) > 0 ? "checked" : "disabled"``, which was the whole rule while
    # "has content" was the only thing that decided a tick. A member may now also be one
    # the export cannot yet WRITE (``exportable: false``), and such a member must never
    # be offered whatever it holds -- it would otherwise render CHECKED the moment it had
    # content, carry no categories, and write nothing, which is a tick that lies about
    # what the backup contains. Both halves are pinned, separately, so losing either one
    # fails by name rather than by a string that no longer matches anything.
    assert '(d.count || 0) > 0' in _APP, "the present-category default is gone"
    assert '"checked" : "disabled"' in _APP
    assert "d.exportable !== false" in _APP, "a member the export cannot write is offered"
    assert "offerable && (d.count || 0) > 0" in _APP, (
        "the tick no longer depends on BOTH content and exportability"
    )
    # Row 1742: Hugging Face models the backup would only name can be ticked too, or it would not name them.
    assert "(offerable && (d.hf_left_out || 0) > 0)" in _APP
    # ...and the reason a disabled member gives, so the row is never silently dead.
    assert "not_exportable_reason" in _APP


def test_import_dialog_covers_restore_and_ingest_capabilities():
    """The absorption gate, moved with the capability (2026-07-29).

    The dialog used to call the four restore/ingest endpoints DIRECTLY, in a
    client-side loop. That loop is now a server-side queue -- so asserting the
    endpoints still appear in app.js would fail for a reason that is not a
    regression, while asserting nothing would let the capabilities be silently
    lost. Both halves are checked instead: the dialog reaches the queue, and the
    queue still dispatches every one of the four kinds."""
    for ep in ("/api/backup/import-scan", "/api/backup/import-queue/start"):
        assert ep in _APP, ep
    queue = (
        Path(__file__).resolve().parents[1] / "src" / "backup" / "import_queue.py"
    ).read_text(encoding="utf-8")
    for call in (
        "get_volume_manager",       # the encrypted volume-set corpus restore
        "restore_legacy_path",      # legacy single-file archives
        "get_folder_manager",       # large data (wiki / maps / models)
        "get_import_manager",       # .eml newsletters
    ):
        assert call in queue, f"the queue lost the {call} capability"
    # And every kind the scan can surface has a runner -- a kind with no branch
    # would be queued and then silently do nothing.
    from src.backup.import_queue import KINDS

    for kind in KINDS:
        assert f"_run_{kind}" in queue, kind


def test_dialogs_have_a_real_progress_bar_and_import_summary():
    # honest <progress> bars (never a fake %) + a post-import summary
    assert 'id="ux-bar"' in _HTML and 'id="ux-imp-bar"' in _HTML
    assert 'id="ux-imp-summary"' in _HTML
    # the poller paints the bar from the manager's real status, indeterminate when
    # no total is known (the volume engine streams) — never a fabricated number
    assert "_uxPaintBar" in _APP and "_uxProgressView" in _APP
    assert "removeAttribute(\"value\")" in _APP  # indeterminate = no fake %
    # the import can be sent to the background (jobs keep running, task manager shows
    # them) so the user isn't trapped in the modal — field ask 2026-07-02
    assert 'id="ux-imp-bg"' in _HTML and "_uxImBackground" in _APP
    assert "openTaskManager" in _APP
    # a rule-of-three time-remaining ESTIMATE on the long byte-based copies (folder
    # restore) — the maintainer's ask: humans prefer an approximate ETA to none. It is
    # marked approximate ("~ … left") and computed from wall-clock elapsed × remaining.
    assert "_uxRuleOfThree" in _APP
    assert "elapsed * (1 - frac) / frac" in _APP
    # the corpus MERGE phase reports step N/M so it gets a determinate bar + the same
    # rule-of-three ETA (field ask 2026-07-02) instead of an indeterminate spinner
    assert "p.merge_steps" in _APP
    # the import summary reuses the merge-plan table (new / already-present / conflicts)
    assert "_renderImportSummary" in _APP and "_v2PlanTable" in _APP
    # and leads with a prominent aggregate "backup successful" view: imported +
    # deduplicated totals (real backend counts) + the additive-restore honesty note
    assert "Import successful" in _APP
    assert '"imported"' in _APP and '"deduplicated"' in _APP
    assert "Additive restore: nothing in your corpus was replaced or deleted." in _APP


def test_post_import_headline_is_articles_first_never_a_cross_table_row_sum():
    """Root-cause fix (maintainer field report 2026-07-20, after merging a 10 GB
    corpus: "4,855,433 imported… I'm sure it doesn't contain 5 million articles"):
    the old headline summed EVERY merged TABLE (articles, keyword mentions, links,
    dates, custody rows, …) under the single unlabeled word "imported". The redesign
    must lead with ARTICLES specifically, keep the old cross-table row-sum ONLY under
    an explicit "database records, all types" label, and never re-introduce an
    unlabeled sum of every plan table."""
    fn = _APP[_APP.index("function _renderImportSummary("):]
    fn = fn[: fn.index("\n    }\n")]
    # the headline is built from plan.articles specifically, not a sum over every key
    assert "p.articles" in fn or "art.new" in fn
    assert 'art.new || 0' in fn
    # the old bug pattern (summing every value in the plan with no per-table split)
    # may still exist ONLY as the explicitly-labeled catch-all, never unlabeled
    assert "database records, all types" in fn
    # a tally-only run (newsletters/large-data, no per-table plan) keeps ITS own
    # original generic stat -- this redesign must not regress that shipped path
    assert "sawPlan" in fn


def test_post_import_per_type_breakdown_is_labeled_not_a_row_sum():
    """The per-table detail must surface as INDIVIDUALLY labeled counts (ruling
    2026-07-20's exact list), not folded back into one number."""
    fn = _APP[_APP.index("function _renderImportSummary("):]
    fn = fn[: fn.index("\n    }\n")]
    for key in (
        "sources", "keywords", "keyword_mentions", "article_links",
        "law_documents", "wiki_pages", "article_analyses",
    ):
        assert f'"{key}"' in fn, key
    for label in ("Sources", "Keywords", "Keyword mentions", "Links", "Law docs", "Wiki pages", "Analyses", "Events"):
        assert f't("{label}")' in fn, label


def test_post_import_corpus_delta_view_is_wired():
    """The dedicated CORPUS-DELTA view (before -> after per dimension) is rendered
    from the backend's cheap-counter snapshot (never a post-merge whole-table
    re-scan) and reaches the renderer through every push site."""
    assert "_uxCorpusDeltaView" in _APP
    dv = _APP[_APP.index("function _uxCorpusDeltaView("):]
    dv = dv[: dv.index("\n    }\n")]
    for label in ("Articles", "Sources", "Languages", "Countries", "Keywords", "Date range", "Before", "After"):
        assert f't("{label}")' in dv, label
    # _uxPlanExtras carries corpus_delta (+ the re-index / events signals) from a
    # run_restore() report into every summaries.push() call site
    assert "function _uxPlanExtras(" in _APP
    extras = _APP[_APP.index("function _uxPlanExtras("):]
    extras = extras[: extras.index("\n    }\n")]
    assert "r.corpus_delta" in extras
    assert "r.reindexed" in extras
    assert "_uxPlanExtras(rep)" in _APP


def test_post_import_positive_but_honest_growth_line_uses_i18n_template():
    """Positive-but-honest framing (ruling: "imports should give positive
    feedback") — the delta itself is the good news, via a fixed OOI18N.tf template
    (never string-concatenated, so it stays translatable) with real deltas only."""
    fn = _APP[_APP.index("function _renderImportSummary("):]
    fn = fn[: fn.index("\n    }\n")]
    assert "Your corpus grew by {articles} articles from {sources} new sources spanning {languages} new languages." in fn


def test_post_import_work_induced_queue_never_claims_unbuilt_qualification():
    """(3) WORK INDUCED, stated honestly: new sources, articles still awaiting
    indexing, discovery candidates. The qualification LIFECYCLE (ledger ruling,
    same-day amend) is NOT yet built in this codebase (no qualification-status
    column/gate exists), so a new source must be reported plainly -- never as
    "awaiting qualification", which would fabricate a queue state the app cannot
    actually enforce."""
    fn = _APP[_APP.index("function _renderImportSummary("):]
    fn = fn[: fn.index("\n    }\n")]
    assert 't("New sources")' in fn
    assert 't("Articles awaiting indexing")' in fn
    assert 't("Discovery candidates")' in fn
    # "qualification" may appear in explanatory CODE COMMENTS (documenting the
    # deferral), but must never be user-facing text: no t("...qualification...")
    import re as _re
    assert not _re.search(r't\(\s*"[^"]*qualification[^"]*"', fn, _re.I)


def test_import_restores_each_volume_set_from_its_own_scanned_path():
    # root-cause fix: a nested volume set restores from c.path, not the scanned parent
    assert "c.path" in _APP
    assert "blob_roots" in _APP  # blobs grouped by their parent root for folder/restore


def test_import_failure_surfaces_the_real_error_not_see_console():
    # the swallowed "Import failed — see console" is replaced by the backend detail
    assert "Import failed:" in _APP


def test_redundant_panels_were_collapsed():
    # the two panels fully covered by the dialogs are gone from the UI
    assert 'id="folder-backup-panel"' not in _HTML
    assert 'id="vbackup-panel"' not in _HTML


def test_capped_single_file_create_ui_is_removed():
    # the option that fails at scale is no longer offered as a CREATE control
    assert "v2Backup(false)" not in _HTML
    assert "Download full backup" not in _HTML


def test_legacy_single_file_restore_is_kept_for_migration():
    """Restoring an EXISTING single-file backup stays reachable (data-safety).

    2026-07-31 (Settings review, ruling 7): the dedicated upload PANEL was removed, so
    this no longer asserts v2Preview(). The property it protects is unchanged and is now
    carried by the unified Import, which is the stronger route anyway — it discovers a
    legacy archive nested anywhere in a scanned folder instead of requiring the operator
    to know where it is. Assert the whole chain, because a break in any link would strand
    old backups exactly as deleting the panel outright would have."""
    # the scan surfaces it, the dialog offers it, the queue has a runner for that kind
    assert "legacy_backup" in (_STATIC.parents[0] / "backup" / "import_scan.py").read_text(encoding="utf-8")
    assert 'id="ux-i-legacy"' in _APP and 'kind: "legacy"' in _APP
    queue = (_STATIC.parents[0] / "backup" / "import_queue.py").read_text(encoding="utf-8")
    assert '"legacy"' in queue and "def _run_legacy(" in queue and "restore_legacy_path" in queue


def test_backup_poll_is_job_state_as_truth_not_transport_failure():
    """B5 (field-test Item 9): a dropped /volumes/status poll must NOT print a fatal
    "Backup failed" over a healthy running job. The poll retries transport hiccups with
    backoff and shows an honest "connection hiccup — retrying"; only a backend-reported
    error/cancelled STATE is a real failure."""
    poll = _APP[_APP.index("function _uxPoll("):]
    poll = poll[: poll.index("\n    }\n")]
    # a transport catch retries (does not reject on the first failed poll)
    assert "Connection hiccup" in poll
    assert "MAX_FAILS" in poll and "fails++" in poll
    # only a backend error/cancelled state rejects
    assert 'state === "error"' in poll and 'state === "cancelled"' in poll
    assert 'state === "failed"' in poll, "the export job's failed state (R701) must end the poll"
    # the START request is ALSO job-state-as-truth: a lost start response consults /status
    # before declaring failure, so a running job never shows a fatal "Backup failed".
    assert "_uxStartThenPoll" in _APP
    starter = _APP[_APP.index("async function _uxStartThenPoll("):]
    starter = starter[: starter.index("\n    }\n")]
    assert "await api(statusUrl)" in starter and "throw e" in starter
    # every start/resume goes through it (no bare await api(.../start) left) -- R701: the
    # one export job's start and resume
    assert "() => api(\"/api/backup/export/start\"" in _APP
    assert "() => api(\"/api/backup/export/resume\"" in _APP


def test_backup_pause_resume_and_paused_label_are_wired():
    """B5: paused != complete. The export dialog exposes Pause/Resume, and a paused job
    shows the paused label (never "Backup complete")."""
    assert 'id="ux-pause"' in _HTML and "_uxPauseResume" in _APP
    assert "_uxShowPaused" in _APP and "Backup paused." in _APP
    # R701: pause and resume address the ONE export job, which pauses its live phase and
    # resumes it in the same folder, never re-doing finished work
    assert "/api/backup/export/pause" in _APP and "/api/backup/export/resume" in _APP


def test_backup_verify_job_is_wired_into_the_import_dialog():
    """B5: the shipped verify job is reachable — verify a backup's integrity without
    restoring (the live corpus untouched), reporting bad/missing volumes + recoverability."""
    assert "_uxImVerify" in _APP and "_uxRenderVerify" in _APP
    assert "/api/backup/v2/volumes/verify" in _APP
    assert 'data-on-click="_uxImVerify(this)"' in _HTML
    # honest report fields (no score): bad/missing volumes + parity recoverability
    assert "bad_volumes" in _APP and "recoverable" in _APP


def test_reopening_the_import_dialog_offers_the_last_run_without_re_rendering_it():
    """The 2026-07-16 field report's need, under the 2026-09-15 ruling that changed
    the SHAPE of the answer.

    THE NEED (unchanged): a large restore runs for hours as a background job, so the
    tab is very likely closed or reloaded before it finishes -- and openUnifiedImport()
    used to blank #ux-imp-summary on every reopen, discarding the result forever. The
    old fix recovered each job manager's last completed summary and re-rendered the
    WHOLE report on reopen (`_uxShowLastCompletedSummary`).

    THE RULING (R1, Q201 = a): reopening shows a FRESH page, and ONE quiet line
    linking the persisted import report. That is not a weaker answer to the same
    need -- the persisted report survives the tab, the process and the machine, where
    a process-wide singleton's last summary survived only until the next job started.

    So this guard checks what the SURVIVOR does, which is what licenses the removal:
    the line exists, it is wired into the opener, it reads the reports endpoint, and
    it LINKS the report rather than re-rendering it. Weakening it to "the feature is
    gone" would authorise quietly dropping the capability next time."""
    from tests.js_source_helper import function_body, strip_comments

    assert "_uxShowLastCompletedSummary" not in strip_comments(_APP), (
        "the re-rendered last-run summary is retired by R1; a reader must not find it back"
    )
    assert "async function _uxImLastLine(" in _APP
    fn = function_body(_APP, "_uxImLastLine")
    assert "/api/backup/import-reports" in fn, "the line reads the persisted reports"
    # The NEWEST RUN is the subject (I7, 2026-09-26): one report per backup, so the
    # newest report alone named the last backup's 1,200 of a 4,800-article import.
    # _uxImRunSummary folds the newest report's run together (behaviour pinned in
    # tests/import_stages_node_test.js).
    assert "_uxImLastLineHtml(_uxImRunSummary(reports)" in fn, "the NEWEST run is the subject"
    assert "reports[0]" in function_body(_APP, "_uxImRunSummary")
    # a failed READ renders nothing -- never a fabricated "no imports yet"
    assert 'host.innerHTML = ""' in fn
    # the line itself LINKS the report; it does not re-render it
    line = function_body(_APP, "_uxImLastLineHtml")
    assert "import-reports/${encodeURIComponent(rep.filename)}" in line
    assert "_renderImportSummary" not in line
    # openUnifiedImport() must actually call it (wiring, not just a dangling helper),
    # and must blank the line first so a stale one cannot survive a reopen.
    # strip_comments FIRST: a mutation that commented the call out (`// _uxImLastLine();`)
    # left the needle in the raw source and passed this assertion unchanged (measured
    # 2026-09-16 -- one of two survivors in the S04-02 mutation matrix). A substring test
    # against un-stripped source cannot tell a call from a note about a call.
    opener = strip_comments(function_body(_APP, "openUnifiedImport"))
    assert "_uxImLastLine()" in opener
    assert 'document.getElementById("ux-imp-last").innerHTML = ""' in opener


def test_reopening_the_export_dialog_recovers_the_last_completed_backup():
    """Audit finding 2026-07-17: the same field report 2026-07-16 root cause the
    Import dialog was fixed for ("after a successful run, the interface doesn't
    show the result") applies to the EXPORT dialog too. A large export can run for
    hours as a background job, so the tab is very likely closed/reloaded before it
    finishes -- and openUnifiedExport() unconditionally blanked #ux-progress on
    every reopen, discarding the "Backup complete" result forever. Each job
    manager is a process-wide singleton whose last completed state survives any
    number of page reloads, so the dialog-open handler must recover and render it
    -- never just wipe it."""
    assert "_uxShowLastCompletedExportSummary" in _APP
    fn = _APP[_APP.index("async function _uxShowLastCompletedExportSummary("):]
    fn = fn[: fn.index("\n    }\n")]
    # R701: the ONE export job's status (only ever a backup), re-attached when running;
    # a paused run is shown as paused, never as complete.
    assert "/api/backup/export/status" in fn
    assert '"running"' in fn and '"paused"' in fn and '"done"' in fn
    # openUnifiedExport() must actually call it (wiring, not just a dangling helper)
    opener = _APP[_APP.index("async function openUnifiedExport("):]
    opener = opener[: opener.index("\n    }\n")]
    assert "_uxShowLastCompletedExportSummary()" in opener


def test_llm_models_are_integrated_not_a_separate_panel():
    # the separate .oomodels panel + its handlers are gone
    assert "<h2>Local LLM models (separate backup)</h2>" not in _HTML
    assert "modelsBackupExport" not in _APP and "modelsBackupImport" not in _APP
    # Models are now a MEMBER of the unified dialogs (export checklist + import scan).
    # The checklist row ids are built from the server's member list rather than written
    # out here (S04-03, Q219's member hook), so the anchor is the template plus the
    # member declaration -- a literal "ux-c-models" would pin a spelling that no longer
    # exists in the source and would go stale again the next time the list moves.
    assert "ux-c-${id}" in _APP  # the checklist row template
    from src.backup.inventory import _BLOB_MEMBERS

    models = [m for m in _BLOB_MEMBERS if m[0] == "models"]
    assert models, "the export inventory no longer offers an LLM-models member"
    assert set(models[0][2]) == {"models", "hf_models"}, (
        "the models member must carry BOTH stores -- the tick has always exported both, "
        "and the size shown beside it is the sum over exactly this list"
    )
    assert "b.models" in _APP  # import scan shows the models blobs
    assert 'models: "models"' in _APP  # import restores the models category (blob_roots mapping)


# --------------------------------------------------------------------------- #
#  Compartmented exports (field ask 2026-08-10)
#
#  "add the option to export only models, or only offline maps, or only Wikipedia
#  dumps (or all three): backups should not force user to backup articles and allow
#  them to make compartmented backups"
#
#  The category checkboxes already existed and the folder-backup engine already took
#  a `categories` list -- what forced the corpus in was the UI: its checkbox was
#  rendered `checked disabled`, and _uxRun ran the volumes phase unconditionally.
# --------------------------------------------------------------------------- #
def _ux_run_src() -> str:
    from tests.js_source_helper import function_body, strip_comments

    return strip_comments(function_body(_APP, "_uxRun"))


def test_the_corpus_checkbox_can_actually_be_unticked():
    """THE ask. It was `checked disabled`, so the only way to copy models/maps/dumps was
    to re-encrypt and re-write the whole corpus beside them."""
    import re

    from tests.js_source_helper import function_body, strip_comments

    # Drawn by _uxPaintInventory since B18 (R10), so a language switch can redraw it.
    src = strip_comments(function_body(_APP, "_uxPaintInventory"))
    tag = re.search(r'<input type="checkbox" id="ux-c-corpus"[^>]*>', src)
    assert tag, "the corpus checkbox is gone from the export inventory"
    assert "disabled" not in tag.group(0), (
        "the corpus checkbox is disabled again — a backup once more forces the articles"
    )
    assert "checked" in tag.group(0), (
        "the corpus must still be CHECKED by default: compartmenting is the opt-in, and a "
        "backup that quietly stopped including the corpus is the dangerous direction"
    )


def test_a_corpus_less_export_skips_the_volumes_phase():
    import re

    src = _ux_run_src()
    from tests.js_source_helper import python_function_source

    # R701: the page sends the choice; the export job plans its phases from it.
    assert "corpus: wantCorpus" in src
    job = (Path(__file__).resolve().parents[1] / "src/backup/export_job.py").read_text(encoding="utf-8")
    start = python_function_source(job, "start")
    assert re.search(r"\[PHASE_VOLUMES\] if want_corpus else \[\]", start), (
        "the volumes (corpus) phase is not behind the corpus choice"
    )


def test_the_passphrase_is_required_only_when_the_corpus_is_included():
    """The large-data files are public, re-downloadable blobs copied as-is, so demanding
    a passphrase for a models-only export asks for a secret that protects nothing."""
    import re

    src = _ux_run_src()
    assert re.search(r"if \(wantCorpus && !pass\)", src), (
        "the passphrase is still demanded for an export that carries no corpus"
    )


def test_an_empty_selection_is_refused_rather_than_written():
    import re

    src = _ux_run_src()
    assert re.search(r"!wantCorpus && !blobs\.length", src), (
        "an export with nothing selected would write a destination folder that looks "
        "like a backup and holds nothing"
    )


def test_the_corpus_data_safety_gate_survives_the_change():
    """Deselecting the corpus must not weaken the gate for the case where it IS selected:
    a corpus the user asked for still cannot be silently skipped behind a success
    message (the 2026-07-14 field defect)."""
    from tests.js_source_helper import python_function_source

    # R701: the gate moved server-side, unchanged: done, backup, THIS folder.
    job = (Path(__file__).resolve().parents[1] / "src/backup/export_job.py").read_text(encoding="utf-8")
    src = python_function_source(job, "_run_volumes") + python_function_source(job, "_ours")
    for needle in ('if state != "done":', 'st.get("mode") == "backup"', '_same_path(str(st["dest"]), dest)',
                   'st.get("started_at") == started'):
        assert needle in src, f"the corpus data-safety gate lost its {needle!r} check"


def test_the_completion_message_names_what_the_backup_actually_holds():
    """Now that the corpus can be left out, a bare "Backup complete" would let a
    models-only export read months later as a full one, and the reader has no other way
    to tell. The completion is one helper since W1 (a resumed large-data copy ends there
    too), and _uxRun fixes what the export carries at its start."""
    from tests.js_source_helper import function_body, strip_comments

    assert "_uxExportIncluded = { corpus: wantCorpus, blobs: blobs.slice() };" in _ux_run_src()
    src = strip_comments(function_body(_APP, "_uxFinishExport"))
    assert 't("Included:")' in src, "the completion line does not say what is in the backup"
    for label in ('t("Corpus")', 't("LLM models")', 't("Offline maps")', 't("Wikipedia dumps")'):
        assert f"included.push({label})" in src, f"{label} is never named in the summary"
