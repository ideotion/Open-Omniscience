"""The ONE "Field data" button (maintainer, 2026-11-09).

«Simplify the field test button, I want just a single button to push on, updated as instances move
on, that will help you have field based information. For now, let's start with sources and articles.
one single button, one or several files are downloaded and I take care of sending them back to you.
Remove all information around this, no need.»

So: one button beside Diagnostics, no list, no counts, no explanatory block; what it saves is the
FIELD_DATA_EXPORTS list in app-diagnostics.js (sources and articles first), every entry a loopback,
read-only export that already exists and scrubs what it writes.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from tests.js_source_helper import array_literal, function_body, function_source, object_literal

STATIC = Path(__file__).resolve().parent.parent / "src" / "static"


def _html() -> str:
    return (STATIC / "index.html").read_text(encoding="utf-8")


def _js() -> str:
    return (STATIC / "app-diagnostics.js").read_text(encoding="utf-8")


def _at(html: str, needle: str) -> int:
    m = re.search(re.escape(needle), html)
    assert m, needle
    return m.start()


def test_one_button_and_a_status_line_and_nothing_else_around_it():
    html = _html()
    assert html.count('id="field-data-btn"') == 1
    assert 'data-on-click="downloadFieldData(this)"' in html
    # the row is the button and its status line: no hint, no list, no count
    row = re.search(r'<div class="row"[^>]*>\s*(<button[^>]*id="field-data-btn".*?)</div>', html, re.S)
    assert row, "the Field data row"
    assert re.findall(r"<(\w+)[ >]", row.group(1)) == ["button", "span"], row.group(1)
    assert 'id="field-data-status"' in row.group(1)
    # it sits in the Diagnostics section, after the parts bar (only the bar's own buttons go above it)
    diag = _at(html, 'data-adv="diagnostics"')
    end = diag + re.search(r"\n    </details>", html[diag:]).start()
    assert diag < _at(html, 'id="parts-bar"') < _at(html, 'id="field-data-btn"') < end


def test_the_field_checks_panel_and_the_two_temp_buttons_are_gone():
    html = _html()
    for gone in ('data-adv="fieldchecks"', 'id="field-checks-box"', 'id="fc-open-link"', 'id="fc-count"',
                 'id="source-samples-btn"', "ooOpenUrl('/api/diagnostics/source-quality?download=1')"):
        assert gone not in html, gone
    js = _js()
    for gone in ("fieldChecksLoad", "_fcRun", "_fcPaintCount", "downloadSourceSamples", "#source-samples-btn"):
        assert gone not in js, gone
    shell = (STATIC / "app-shell.js").read_text(encoding="utf-8")
    assert "fieldChecks" not in shell and "fieldchecks" not in object_literal(shell, "_ADV_LOADERS")
    assert "_fcPaintCount" not in (STATIC / "app-boot.js").read_text(encoding="utf-8")


def test_sources_and_articles_come_first_and_every_export_is_a_loopback_read():
    js = _js()
    exports = array_literal(js, "FIELD_DATA_EXPORTS")
    urls = re.findall(r'url: "([^"]+)"', exports)
    # Sources and articles first (2026-11-09); the cards file joined them on 2026-11-14 (Lane X).
    assert urls == [
        "/api/diagnostics/source-quality?download=1",
        "/api/diagnostics/source-samples?after=",
        "/api/diagnostics/field-cards",
        "/api/diagnostics/source-qualification-export?download=1",
        "/api/diagnostics/field-candidate-sources",
        "/api/osm/change-files",
        "/api/wiki/lane/counters",
        "/api/diagnostics/law-coverage?download=1",
        "/api/diagnostics/elections-floor",
        "/api/climate/fetch-record",
        # The import's own record (row 414, 2026-11-24): run journals, import reports, the re-index drain's metrics.
        "/api/diagnostics/field-run-journal",
        "/api/diagnostics/field-import-reports",
        "/api/diagnostics/field-drain-status",
        # Keyword rows per normalized term, counts only (row 531, R870).
        "/api/diagnostics/field-keyword-fanout",
    ]
    # same-origin paths only: nothing the button saves goes online
    assert all(u.startswith("/api/") for u in urls)
    # several instances send their files back together: every name carries the press time and the instance
    names = re.findall(r'name: "([^"]+)"', exports)
    assert len(names) == 14 and all(n.startswith("oo-field-{press}-") for n in names), names
    # the cards export reads article text and the candidate list groups the article table, so both are POSTs (R694)
    assert 'method: "POST", url: "/api/diagnostics/field-cards"' in exports
    assert 'method: "POST", url: "/api/diagnostics/field-candidate-sources"' in exports
    run = function_body(js, "downloadFieldData")
    # row 839: both kinds go through the one asker (it asks a busy export again), which holds the function's only fetch
    assert "ask(ex.url, ex.method ? {method: ex.method} : undefined)" in run and "ask(ex.url + after)" in run
    assert run.count("fetch(") == 1 and "await fetch(url, init)" in run
    assert "ensureOnline(" not in run
    # a cursor that does not advance ends the walk; the button is given back whatever happens
    assert "!(Number(nxt) > after)" in run
    assert "finally" in run and "btn.disabled = false" in run


def test_every_saved_file_is_cut_to_an_uploadable_size():
    """2026-11-14: «create smaller files» -- about half the parts would not upload. Both kinds of export go through
    one saver that cuts anything over FIELD_PART_BYTES into numbered pieces, and the server's sample cap matches it."""
    js = _js()
    m = re.search(r"const FIELD_PART_BYTES = (\d+) \* 1000;", js)
    assert m and int(m.group(1)) * 1000 <= 500_000
    run = function_body(js, "downloadFieldData")
    assert run.count("await _fieldSaveParts(await r.blob()") == 2 and "_fieldSave(await r.blob()" not in run
    saver = function_body(js, "_fieldSaveParts")
    assert "blob.slice(" in saver and "-part-" in saver and "-of-" in saver
    # one piece at a time (a tight loop of downloads loses some), numbers padded to the width of the count
    assert "await pause()" in saver and "String(n).length" in saver
    assert run.count("named(ex.name, r)") == 2 and 'r.headers.get("X-OO-Instance")' in run
    from src.api.diagnostics.source_samples import SAMPLE_ZIP_MAX_BYTES
    assert int(m.group(1)) * 1000 == SAMPLE_ZIP_MAX_BYTES


def test_the_button_is_wired_through_the_one_dispatcher():
    on = (STATIC / "oo-on.js").read_text(encoding="utf-8")
    table = object_literal(on, "EVENT_ACTION_NAMES")
    click_row = re.search(r"click:\s*\[(.*?)\]", table, re.S)
    assert click_row and '"downloadFieldData"' in click_row.group(1)


def test_an_export_refused_as_busy_is_asked_again_as_the_server_says_in_node():
    """Row 839: ``tests/field_data_busy_retry_node_test.js`` EXECUTES the shipped button code against exports that answer 429."""
    proc = subprocess.run(
        ["node", str(Path(__file__).resolve().parent / "field_data_busy_retry_node_test.js")],  # noqa: S607
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "checks passed" in proc.stdout


def test_the_done_line_names_the_exports_still_refused_as_busy_in_twelve_languages():
    """Row 839, the sentence approved 2026-12-09: keyed in the 12 locales with its placeholder, translated outside English,
    and the Done line builds the names with the app's own list joiner from the ends of the file names (no path, no address)."""
    import json

    key = "Not saved, the app was busy: {names}."
    locales = sorted((STATIC / "locales").glob("*.json"))
    assert len(locales) == 12
    for path in locales:
        value = json.loads(path.read_text(encoding="utf-8")).get(key)
        assert isinstance(value, str) and value.count("{names}") == 1, path.name
        assert (value == key) == (path.stem == "en"), path.name
    run = function_body(_js(), "downloadFieldData")
    assert f'tf("{key}", {{names: ooListJoin(miss)}})' in run
    assert 'name.replace("oo-field-{press}-", "")' in run
    # the server's busy words are no longer read for the line: the sentence says it once
    assert "body.detail" not in run and '"HTTP " + r.status)' in run


def test_a_refused_page_of_a_paged_export_says_the_later_pieces_are_missing_too_in_twelve_languages():
    """Row 855: a cursor page refused for good ends the walk, so the pieces after it are not saved either and their count
    is unknown. Its name in the Not saved line is "{name} and the ones after it", keyed in the 12 locales; the node suite
    executes it, and shows an export that is one file keeps its plain name."""
    import json

    key = "{name} and the ones after it"
    locales = sorted((STATIC / "locales").glob("*.json"))
    assert len(locales) == 12
    for path in locales:
        value = json.loads(path.read_text(encoding="utf-8")).get(key)
        assert isinstance(value, str) and value.count("{name}") == 1, path.name
        assert (value == key) == (path.stem == "en"), path.name
    run = function_body(_js(), "downloadFieldData")
    # every name, flagged or not, is its own left-to-right run (two names side by side in a right-to-left line)
    assert "const nm = _ltrIsolate(m.name)" in run and f'tf("{key}", {{name: nm}})' in run


def test_a_press_that_stops_still_names_the_exports_refused_as_busy():
    """Row 860: a network error or an HTTP 500 ended the press with "Stopped after {files} files: {why}" alone, which
    dropped the names already collected as not saved. The stopped line now carries the same "Not saved" sentence, built
    by the one helper the Done line uses (no new sentence, no new locale key); the node suite executes both lines."""
    run = function_source(_js(), "downloadFieldData")
    # one builder of the sentence, used by the Done line and by the stopped line
    assert run.count('tf("Not saved, the app was busy: {names}."') == 1
    assert run.count("notSaved(gone)") == 2
    stopped = run[run.rindex("} catch (e) {"):run.rindex("} finally {")]
    assert "gone = skipped.slice()" in stopped and "notSaved(gone)" in stopped
    assert 'tf("Stopped after {files} files: {why}"' in stopped
