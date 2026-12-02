"""The export dialog's wiring (S04-03; R4, R5, Q208–Q213, Q218, Q219).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Source-level properties only — what the RENDERER does is proved by running it
(`tests/export_panel_node_test.js`, driven below), and what the page LOOKS like is
proved by the click-through. What is left for a source test is the wiring a rendered
panel cannot show: that the folder is allocated ONCE and reaches both phases, that a
resume re-enters the folder it paused in, and that a failure to write the summary is
not reported as a failed backup.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_helper import app_js, function_body, read_static, strip_comments

_ROOT = Path(__file__).resolve().parents[1]
_APP = app_js()
_HTML = read_static("index.html")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_export_panel_node_suite() -> None:
    proc = subprocess.run(
        ["node", str(_ROOT / "tests" / "export_panel_node_test.js")],
        capture_output=True,
        text=True, encoding="utf-8",
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "ok" in proc.stdout


def test_the_dated_folder_is_allocated_once_and_reaches_both_phases():
    from tests.js_source_helper import python_function_source

    run = function_body(_APP, "_uxRun")
    # R701: the export is ONE server-side job, and the job allocates the folder ONCE and
    # hands that one path to both phases. The destination box is the PARENT.
    assert 'const parent = (document.getElementById("ux-dest").value || "").trim();' in run
    # The start also carries what the export was asked for (the re-walk's J-1), so the
    # server records it in the folder beside the backup.
    assert "parent, corpus: wantCorpus, categories: blobs, inside," in run
    assert run.count("/api/backup/export/start") == 1
    assert "/api/backup/export-folder" not in run
    job = (_ROOT / "src/backup/export_job.py").read_text(encoding="utf-8")
    assert python_function_source(job, "start").count("allocate_export_folder(") == 1
    assert re.search(r"vol\.start_backup\(\s*dest,", python_function_source(job, "_run_volumes"))  # held since row 111: indented
    assert "fold.start(\n                dest," in python_function_source(job, "_run_folder"), (
        "the large-data phase does not get the same folder"
    )


def test_a_resume_re_enters_the_folder_it_paused_in():
    """A resumable job that re-reads its inputs instead of carrying them is where the
    extra state quietly drops: re-reading the destination box would allocate a SECOND
    dated folder and orphan the volumes already written into the first."""
    from tests.js_source_helper import python_function_source

    # R701: a resume names the folder and the SERVER continues there; it never allocates.
    resume = function_body(_APP, "_uxResume")
    assert 'const body = { dir: _uxExportDir || "" };' in resume
    assert '"/api/backup/export/resume"' in resume
    job = (_ROOT / "src/backup/export_job.py").read_text(encoding="utf-8")
    assert "allocate_export_folder" not in python_function_source(job, "resume")
    # …and after a page reload the folder comes back from the export job's own dest.
    recover = function_body(_APP, "_uxShowLastCompletedExportSummary")
    assert "_uxExportDir = dest;" in recover and "const dest = live ? s.dest : _uxLastExportDir();" in recover


def test_the_verify_choice_is_re_supplied_on_every_start_including_a_resume():
    run = function_body(_APP, "_uxRun")
    assert 'document.getElementById("ux-verify")' in run
    assert "const verifyAfterWrite = !vBox || vBox.checked;" in run, (
        "a missing checkbox must fall back to ON, which is the ruled default"
    )
    assert "verify_after_write: verifyAfterWrite" in run


def test_the_verify_control_is_present_and_checked_by_default():
    assert 'id="ux-verify"' in _HTML
    box = _HTML[_HTML.index('id="ux-verify"') - 400 : _HTML.index('id="ux-verify"') + 120]
    assert "checked" in box, "Q218 = a rules the default ON"
    # It carries its cost on the hover (the layered-disclosure convention).
    assert "doubles the time an export takes" in box


def test_the_summary_is_written_last_and_a_failure_is_not_a_failed_backup():
    # R701: the page waits for the ONE export job to end (both phases, server-side) and
    # only then runs the completion, which writes the summary -- so BACKUP_SUMMARY.md is
    # written after BOTH phases and can carry the verify verdict instead of promising one.
    watch = function_body(_APP, "_uxWatchExport")
    assert watch.index("_uxPoll(") < watch.index("_uxFinishExport(")
    assert 's.state === "paused"' in watch, "a paused export must not run the completion"
    for fn in ("_uxRun", "_uxResume"):
        assert "_uxWatchExport(" in function_body(_APP, fn), (
            f"{fn} must end on the same completion as a straight run"
        )
    finish = function_body(_APP, "_uxFinishExport")
    # The summary POST has its OWN try/catch: the bytes are on the drive and verified by
    # then, so a failure here degrades to a named note beside a completion line that
    # stands — never to "Backup failed".
    tail = finish[finish.index("/api/backup/export-summary") - 400 :]
    assert "The backup is written, but its summary file could not be:" in tail
    assert "Backup failed" not in strip_comments(finish)


def test_the_panel_renders_the_SERVER_S_facts_and_computes_no_figure_of_its_own():
    """A panel that recomputed a number would be a second source of truth for it, and
    the gate row's whole ask is that the panel and the file agree."""
    panel = function_body(_APP, "_uxRenderExportPanel")
    for banned in ("reduce(", "+ 1", "Math.round(100", "/ total"):
        assert banned not in panel, f"the panel computes {banned!r} rather than reading a fact"
    assert "facts.tables" in panel and "facts.attribution" in panel


def test_the_panel_owns_its_own_translation_because_it_carries_DATA():
    """A table NAME is data. The string-matching i18n walker rendered `articles` as
    `\u0645\u0642\u0627\u0644\u0629` in the facts table on the Arabic click-through — a translated
    table name claims a table that does not exist. The panel is therefore opted out of
    the walker and translates itself, which also keeps the walker from caching an
    already-translated render as "the original English".
    """
    assert '<div id="ux-summary" data-i18n-dyn>' in _HTML, (
        "the completion panel must be opted out of the i18n DOM walker"
    )
    # Opting out means nothing redraws it on a language switch unless the panel does.
    assert 'document.addEventListener("oo:langchange"' in _APP
    panel = function_body(_APP, "_uxRenderExportPanel")
    assert "_uxExportFacts = facts;" in panel, (
        "the facts must be retained, or a language switch has nothing to redraw"
    )
    # …and the panel's own strings go through the keyed helpers, never raw English.
    assert 't("Encrypted volumes")' in panel and 't("Destination")' in panel


def test_member_sizes_come_from_the_inventory_and_the_categories_from_the_member():
    """Q219: the size shown before the export starts is the size the export writes."""
    # The checklist is drawn by _uxPaintInventory since B18 (R10), so a language switch
    # can redraw its counts; _uxLoadInventory fetches and hands the payload to it.
    assert "_uxPaintInventory(inv, t, false)" in function_body(_APP, "_uxLoadInventory")
    inv = function_body(_APP, "_uxPaintInventory")
    assert "inv.members" in inv, "the dialog no longer reads the server's member list"
    assert 'data-cats="' in inv, "a member must carry the categories its tick exports"
    run = function_body(_APP, "_uxRun")
    assert "el.dataset.cats" in run, "the run must take the categories from the member row"
    for hardcoded in ('blobs.push("hf_models")', 'blobs.push("osm_regions")'):
        assert hardcoded not in run, (
            "a second copy of the member→category mapping is how the size shown beside "
            "the models tick came to count only one of its two stores"
        )


# --------------------------------------------------------------------------- #
#  The 2026-09-26 delegated click-through, row J (J3 and J9)
# --------------------------------------------------------------------------- #
def _locale(lang: str) -> dict:
    import json

    return json.loads(read_static(f"locales/{lang}.json"))


def test_paths_keep_their_own_direction_in_the_arabic_dialog():
    """J3: in the RTL dialog a path's leading slash was drawn at its far end, and the
    example folder name in the hint read with its date AFTER the name -- the opposite of
    the folder the export actually makes."""
    import re

    tag = re.search(r'<input id="ux-dest"[^>]*>', _HTML)
    assert tag and 'dir="ltr"' in tag.group(0), "the destination input inherits the page direction"
    # Every "Backup complete →" path: the one completion helper (a straight run and a resumed
    # copy both end there since W1) and the reopened dialog.
    for fn in ("_uxFinishExport", "_uxShowLastCompletedExportSummary"):
        body = function_body(_APP, fn)
        i = body.index('t("Backup complete →")')
        assert '<span dir="ltr"' in body[i : i + 200], f"{fn} draws the path without an LTR isolate"
    # The hint is translated as ONE string (a split would force the example to the end
    # of the sentence in every SOV language), so the isolate lives in the Arabic value.
    hint = "Each export makes its own dated folder here, named like 202609121045_OpenOmniscience_Backup."
    assert "⁨202609121045_OpenOmniscience_Backup⁩" in _locale("ar")[hint]


def test_the_progress_prefix_takes_the_locale_s_own_separator():
    """J9: "Corpus: Préparation…" -- French puts a space before the colon, and the
    prefix and ": " were glued together in code, out of the locale's reach."""
    poll = function_body(_APP, "_uxPoll")
    assert 'tf("{prefix}: {text}"' in poll
    assert '${esc(ui.prefix)}: `' not in poll, "the separator is hardcoded again"
    assert _locale("fr")["{prefix}: {text}"] == "{prefix} : {text}"
    assert _locale("zh")["{prefix}: {text}"] == "{prefix}：{text}"


def test_the_export_surface_wording_the_click_through_flagged():
    """J9: French agreement and case, and one Arabic word for the corpus."""
    fr = _locale("fr")
    assert fr["no files"] == "aucun fichier", "'Files copied' needs the masculine"
    assert fr["none"] == "aucune", "the shared 'none' (parity) is feminine and must stay so"
    assert fr["LLM models"][0].isupper(), fr["LLM models"]
    panel = function_body(_APP, "_uxRenderExportPanel")
    assert 'row(t("Files copied"), esc(t("no files")))' in panel
    ar = _locale("ar")
    assert ar["corpus"] == ar["Corpus"], "the checklist and the Elapsed row name the corpus differently"
    parity = (
        "The corpus is written as encrypted volumes plus parity. Parity (corruption recovery) "
        "requires the analysis extra (numpy); otherwise the backup is volumes only."
    )
    assert ar["Corpus"] in ar[parity] and "المتن" not in ar[parity]
