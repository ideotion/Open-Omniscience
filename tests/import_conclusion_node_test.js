/**
 * Node test for the multi-backup import CONCLUSION screen.
 *
 * THE DEFECT this pins shut: the header was the literal string "✓ Import
 * successful", unconditionally, and the aggregate folded in EVERY queued item
 * regardless of how it ended. `it.summary` is `{}` for an item that failed, and
 * `{}` is truthy, so `rep.plan || {}` sailed straight into the plan branch and the
 * failure landed in the totals as a silent zero. A six-backup run in which two
 * failed rendered identically to one in which none did -- same tick, same green
 * rule, same "Import successful", and nothing anywhere naming the two that did not
 * make it.
 *
 * THE OPPOSITE FAILURE IS EQUALLY DISHONEST and is pinned just as hard: a clean run
 * must NOT acquire a warning, and a single-item import must not grow a
 * "1 of 1 backups" line it has no use for. Every "it reports trouble here" below has
 * an "and it does NOT there" beside it.
 *
 * The functions are EXTRACTED FROM THE REAL app.js -- a re-typed copy would pass
 * while the shipped code was broken. Brace-matching starts at the BODY brace (after
 * the parentheses balance), because a default parameter carries a `{}` in the
 * signature and the naive extractor truncates the body to nothing, which would make
 * every assertion here pass vacuously (the recorded house lesson).
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";
const fs = require("fs");
const path = require("path");
// The engine is several ordered modules since 2026-08-20 (S-3); the helper reads the
// module list out of index.html, so this suite cannot come to read a subset of it.
const APP = require("./app_source.js").appJs();

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }
function test(name, fn) { fn(); passed += 1; console.log("ok  - " + name); }

function extract(head) {
  const at = APP.indexOf(head);
  assert(at !== -1, "could not find " + head);
  let p = 0, i = -1;
  for (let j = APP.indexOf("(", at); j < APP.length; j++) {
    if (APP[j] === "(") p++;
    else if (APP[j] === ")") { p--; if (p === 0) { i = APP.indexOf("{", j); break; } }
  }
  let depth = 0;
  for (let j = i; j < APP.length; j++) {
    if (APP[j] === "{") depth++;
    else if (APP[j] === "}") { depth--; if (depth === 0) return APP.slice(at, j + 1); }
  }
  assert(false, "unbalanced braces in " + head);
}

// The _UX_OUTCOME table is extracted too: it is the single place the badge, the
// aggregate filter and the headline agree about what "counted" means, so a
// stand-in here would let them drift apart unnoticed.
const outcomeTable = APP.slice(APP.indexOf("const _UX_OUTCOME = {"), APP.indexOf("function _uxOutcome"));

// Row 844: the item-state words, the real table (a row that says its state reads it; the checkpoint rows always did).
const stateLabelAt = APP.indexOf("const _UX_IM_STATE_LABEL = {");
assert(stateLabelAt !== -1, "could not find the state label table");
const stateLabelTable = APP.slice(stateLabelAt, APP.indexOf("};", stateLabelAt) + 2);

const src = [
  outcomeTable,
  stateLabelTable,
  extract("function _uxOutcome("),
  extract("function _uxFmtDur("),
  // B18: a duration is ONE keyed frame, isolated (R9); an already-merged backup states
  // its batch and date (R11); summary lines are label: value (R14). The real helpers.
  extract("function _uxDurIso("),
  extract("function _uxDurTf("),
  extract("function _uxMergedLine("),
  extract("function fmtDateTime("),
  extract("function ooLabelText("),
  // Row 832: the sentence an item a restart left undecided reads instead of "nothing imported".
  extract("function _uxImLandingUnknownLine("),
  // Row 859: the advice an interrupted newsletters or large-data item reads under its state.
  extract("function _uxImAgainSafeLine("),
  extract("function _uxPerItemView("),
  extract("function _uxCorpusDeltaView("),
  extract("function _uxStageLabel("),
  extract("function _uxFmtS("),
  extract("function _uxTimingsView("),
  extract("function _uxPlanExtras("),
  APP.slice(APP.indexOf("const _UX_KEYS_LOCKED = "), APP.indexOf("function _uxLockedKeyLines(")),  // row 1556: its sentences
  extract("function _uxLockedKeyLines("),
  // Row 1751: the things no backup holds, said at the end of an import of one.
  APP.slice(APP.indexOf("const _NOT_IN_BACKUP = ["), APP.indexOf("];", APP.indexOf("const _NOT_IN_BACKUP = [")) + 2),
  extract("function _notInBackupHtml("),
  extract("function _renderImportSummary("),
  // A per-item error is shown through the page's reading of the server's own sentence
  // (the 2026-09-26 leftovers, Y9), which writes its sizes through `_sizeText`: both are
  // extracted, with the tables they read, for the reason this harness exists.
  APP.slice(APP.indexOf("const _OO_SPACE_WHAT = {"), APP.indexOf("function ooServerText(")),
  extract("function ooServerText("),
  extract("function _sizeText("),
  // The counts go through the app's one number formatter, and a signed delta through the
  // shared left-to-right isolate (the 2026-09-27 leftovers, W9/W18): both are the real
  // shipped functions, extracted rather than stubbed.
  extract("function fmtNum("),
  APP.slice(APP.indexOf("const _LTR_ISOLATE = "), APP.indexOf("function _ltrIsolate(")),
  extract("function _ltrIsolate("),
  // The date spans go through the right-to-left isolate (2026-11-07, item 46 S4 b): the real helper, on a page with no
  // direction set, so it returns its input unchanged.
  "var document = {documentElement: {}};",
  extract("function ooLtrIsolate("),
  // Collaborators the renderer calls that are not what is under test.
  "function esc(s){return String(s==null?'':s).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));}",
  "function _v2PlanTable(p){return '<table data-plan></table>';}",
  "return { _renderImportSummary, _uxPerItemView, _uxFmtDur, _uxOutcome, _uxPlanExtras, _uxCorpusDeltaView, _uxImLandingUnknownLine, _uxImAgainSafeLine };",
].join("\n");

const mod = new Function("window", src)({});   // no OOI18N: t()/tf() take their fallbacks

function render(summaries, run) {
  const host = { innerHTML: "" };
  mod._renderImportSummary(host, summaries, run);
  return host.innerHTML;
}

const plan = (n, d, c) => ({ articles: { new: n, duplicate: d, conflict: c || 0 } });
const ok   = (title, n, d) => ({ title, state: "done", elapsed_s: 60, plan: plan(n, d) });

// --------------------------------------------------------------------------- //
test("a failed backup is NOT folded into the totals as a silent zero", () => {
  const html = render([
    ok("backup-a", 1000, 10),
    { title: "backup-b", state: "error", error: "volume 3 failed its checksum", elapsed_s: 12, plan: {} },
  ], { state: "error", elapsed_s: 900, items_done: 1, items_total: 2 });

  assert(!html.includes("Import successful"), "a run with a failure must not claim success");
  assert(html.includes("Import finished with errors"), "the failure must be in the header");
  assert(html.includes("1 of 2 backups imported"), "the n-of-m must be stated");
  assert(html.includes("backup-b"), "the failed backup must still be listed");
  assert(html.includes("volume 3 failed its checksum"), "its real error must be shown, not swallowed");
  // The totals cover only what completed, and say so.
  assert(html.includes("the 1 that completed"), "the aggregate's scope must be disclosed");
});

test("the end of an import names the things the backup did not hold, only when a backup came in (row 1751)", () => {
  const said = "An import does not bring these eight things";
  const run = { state: "done", elapsed_s: 60, items_done: 1, items_total: 1 };
  const html = render([{ ...ok("backup-a", 10, 0), kind: "corpus" }], run);
  assert(html.includes(said), "the import must say what the backup did not hold");
  for (const f of ["bulletin/editions", "import_reports", "rings/keyword_rings_local.yml", "keyword_filter.json", "briefing_draft.json", "briefing_dismissed.json, briefing_dismiss_reasons.json", "anchors.db", "custody_pending.jsonl, custody_pending.unreadable"]) {
    assert(html.includes(f + "</code>"), "its file must be named: " + f);
  }
  // Not for a backup that did not come in, a newsletters import, or an older single-file backup (that one can hold three of them).
  assert(!render([{ ...ok("b", 0, 0), kind: "corpus", state: "error", error: "x" }], { ...run, state: "error", items_done: 0 }).includes(said), "a failed item brought nothing");
  assert(!render([{ ...ok("n", 5, 0), kind: "newsletters" }], run).includes(said), "newsletters are not a backup");
  assert(!render([{ ...ok("z", 5, 0), kind: "legacy" }], run).includes(said), "an older single-file backup can hold three of them");
});

test("a clean run keeps the plain success header and grows NO warning", () => {
  const html = render([ok("backup-a", 1000, 10), ok("backup-b", 500, 5)],
                      { state: "done", elapsed_s: 900, items_done: 2, items_total: 2 });
  assert(html.includes("Import successful"), "a clean run must still read as successful");
  assert(!html.includes("finished with errors"), "no fabricated failure");
  assert(!html.includes("Import stopped"), "no fabricated stop");
  assert(!html.includes("that completed"), "no scope caveat when nothing was excluded");
  assert(html.includes("2 of 2 backups imported"), "the count line is still useful on a clean multi-run");
});

test("row 1231: a run that left backups out at its start is never called a success", () => {
  const html = render([ok("backup-a", 1000, 10)], { state: "done", elapsed_s: 900, items_done: 1, items_total: 1, left_out: 2 });
  assert(!html.includes("Import successful"), "no plain success: " + html.slice(0, 200));
  assert(html.includes("Import finished, some backups left out"), "the header says backups were left out");
  assert(html.includes("1 of 3 backups imported"), "the count includes the left-out backups");
  const clean = render([ok("backup-a", 1000, 10)], { state: "done", elapsed_s: 30, items_done: 1, items_total: 1, left_out: 0 });
  assert(clean.includes("Import successful") && !clean.includes("backups imported"), "none left out: unchanged");
});

test("a stopped run is stopped, not failed -- they are different words", () => {
  const html = render([
    ok("backup-a", 1000, 10),
    { title: "backup-b", state: "cancelled", elapsed_s: 0, plan: {} },
  ], { state: "stopped", elapsed_s: 300, items_done: 1, items_total: 2 });
  assert(html.includes("Import stopped"), "a cancelled item is a stop");
  assert(!html.includes("finished with errors"), "a deliberate stop is not an error");
});

test("a single-item import grows no n-of-m line and no per-backup table", () => {
  const html = render([ok("just-one", 42, 1)], { state: "done", elapsed_s: 30, items_done: 1, items_total: 1 });
  assert(html.includes("Import successful"), "still a success");
  assert(!html.includes("backups imported"), "an n-of-m line is noise for one item");
  assert(!html.includes("What each backup brought"), "a one-row comparison compares nothing");
});

test("the per-backup view names every item, with its own numbers and time", () => {
  const html = render([ok("older-set", 1000, 10), ok("newer-set", 250, 3)],
                      { state: "done", elapsed_s: 7200, items_done: 2, items_total: 2 });
  assert(html.includes("What each backup brought"), "the per-backup view renders for a multi-run");
  assert(html.includes("older-set") && html.includes("newer-set"), "every item is named");
  // fmtNum's grouping (U+202F), not the browser's locale "1,000" (W18).
  assert(html.includes("1\u202F000") && html.includes("250"), "each item's own count is printed, not only the total");
  assert(!html.includes("1,000"), "a count went through the browser's locale: " + html);
  assert(html.includes("\u20682\u00a0h\u00a00\u00a0min\u2069"), "the run's own measured elapsed time is shown");
});

test("an item that imported nothing gets no bar rather than a fake sliver", () => {
  const html = render([ok("brought-something", 1000, 0), ok("brought-nothing", 0, 0)],
                      { state: "done", elapsed_s: 60, items_done: 2, items_total: 2 });
  assert(html.includes("nothing imported"), "an empty item says so in words");
  // Exactly one bar row: the empty one must not draw a min-width segment that would
  // claim a contribution it never made.
  const bars = (html.match(/min-width:2px/g) || []).length;
  assert(bars === 1, `expected 1 bar for 2 items (one empty), got ${bars}`);
});

test("an absent per-item state is treated as counted, not demoted", () => {
  // _uxShowLastCompletedSummary reads jobs whose status was already "done" and
  // carries no per-item state. Demoting those would blank the recovered summary --
  // the exact regression the recovery path was built to fix.
  const html = render([{ title: "recovered", plan: plan(500, 5) }], undefined);
  assert(html.includes("Import successful"), "a stateless summary must not read as failed");
  assert(html.includes("500"), "its numbers must still be counted");
});

// --------------------------------------------------------------------------- //
// The "still indexing" caveat, driven END TO END: a real run_restore() report goes
// through the REAL producer (_uxPlanExtras) into the REAL renderer, exactly as the
// three push sites do it.
//
// THE DEFECT this pins shut, which shipped: the renderer read `reindex_deferred`
// from the day the deferral landed and NOTHING ever wrote it -- _uxPlanExtras is the
// one helper all three call sites spread, and it did not carry the key. So the
// caveat could not render on any path. The test that accompanied the change asserted
// only that the RENDERER reads the key; a reader with no producer satisfies that
// perfectly. Assert the chain, not one end of it.
//
// It matters more than a cosmetic line: deferring the re-index means "import
// finished" no longer means "fully indexed", and the change's own rationale says
// deferring SILENTLY is strictly worse than the three-hour wait it replaced.
const restoreReport = (rx) => ({
  plan: { articles: { new: 12778, duplicate: 3, conflict: 0 } },
  corpus_delta: null, reindexed: null, timings: null,
  reindex_deferred: rx,
});
const viaProducer = (rep, title) =>
  ({ title: title || "backup-a", state: "done", elapsed_s: 118.6,
     plan: rep.plan || {}, ...mod._uxPlanExtras(rep) });

// R68 (2026-09-29, maintainer = a): the finished summary no longer prints the backlog. It
// was drawn once, so its figure froze at the hand-off while the Indexing row above went on
// counting down, and two numbers for one fact read as a contradiction. What stays is the
// SENTENCE: indexing continues and what being un-indexed costs. The I6 "last snapshot,
// never a sum" rule now governs whether the sentence shows at all.
test("a deferred re-index is stated, with no frozen count", () => {
  const html = render([viaProducer(restoreReport({
    deferred: true, articles_pending: 12778, pending_unreadable_reason: null,
    started: true, job: "reindex-resume",
  }))], { state: "done", elapsed_s: 118.6, items_done: 1, items_total: 1 });

  assert(html.includes("Indexing continues in the background"), "the deferral must be stated");
  const c0 = html.indexOf(">", html.indexOf("card-caveat")) + 1;
  const cav = html.slice(c0, html.indexOf("</div>", c0));
  assert(!/[0-9]/.test(cav), "no frozen backlog figure beside the live row: " + cav);
  assert(html.includes("absent from analytics"), "and with what being un-indexed actually costs");
  assert(html.includes("card-caveat"), "it is a caveat about corpus completeness, styled as one");
});

test("an import with nothing deferred grows NO indexing caveat", () => {
  // The negative-space twin. A caveat that fires on every import is noise, and an
  // over-eager one reads as conservative while telling users their complete corpus
  // is incomplete -- a fabricated warning is as dishonest as a missing one.
  const html = render([viaProducer(restoreReport(null))],
                      { state: "done", elapsed_s: 60, items_done: 1, items_total: 1 });
  assert(html.includes("Import successful"), "still a clean success");
  assert(!html.includes("Indexing continues"), "no fabricated incompleteness");
});

test("an unreadable backlog still states the deferral and never renders a zero", () => {
  const html = render([viaProducer(restoreReport({
    deferred: true, articles_pending: null,
    pending_unreadable_reason: "database is locked", started: false,
  }))], { state: "done", elapsed_s: 90, items_done: 1, items_total: 1 });
  assert(html.includes("Indexing continues in the background"), html);
  assert(!html.includes("0 article"), "an unreadable count is not a measured zero");
});

test("the last snapshot decides: a measured empty last backlog grows no caveat", () => {
  const html = render([
    viaProducer(restoreReport({ deferred: true, articles_pending: 3600, started: false }), "a"),
    viaProducer(restoreReport({ deferred: true, articles_pending: 0, started: true }), "b"),
  ], { state: "done", elapsed_s: 400, items_done: 2, items_total: 2 });
  assert(!html.includes("Indexing continues"), "the run ended with nothing to index: " + html);
  assert(!html.includes("3\u202F600"), "an earlier snapshot is never printed");
});

test("I13/I12: the per-backup table lets a folder name wrap, and isolates it", () => {
  // At 375 px the one-line names held this table 130-170 px wider than the dialog
  // (measured in Chromium, 2026-09-26), clipping them at its edge.
  const name = "202609261808_OpenOmniscience_Backup_2";
  const html = render([ok(name, 1200, 0), ok("b", 1200, 0)],
                      { state: "done", elapsed_s: 13, items_done: 2, items_total: 2 });
  const cell = html.slice(html.indexOf("<tr>"), html.indexOf("</td>", html.indexOf("<tr>")));
  assert(cell.indexOf("<bdi>" + name + "</bdi>") !== -1, "the name is isolated: " + cell);
  assert(cell.indexOf("white-space:nowrap") === -1, "the name may wrap: " + cell);
});

// --------------------------------------------------------------------------- //
// The 2026-09-26 click-through's leftovers (batch B13).
const deferredReport = (fresh, pending) => ({
  plan: { articles: { new: fresh, duplicate: 0, conflict: 0 } },
  corpus_delta: null, reindexed: null, timings: null,
  reindex_deferred: pending === undefined ? null
    : { deferred: true, articles_pending: pending, started: true, job: "reindex-resume" },
});

test("R68: a deferred re-index prints no 'Articles awaiting indexing' line", () => {
  // Y4 made this line the server's backlog rather than the plan's new articles; R68 drops
  // it for a deferred re-index altogether, since the live Indexing row carries the count.
  const html = render([viaProducer(deferredReport(2400, 4300))],
                      { state: "done", elapsed_s: 7, items_done: 1, items_total: 1 });
  assert(!html.includes("Articles awaiting indexing"), html);
  assert(!html.includes("4\u202F300"), html);
  const live = render([viaProducer(deferredReport(2400))],
                      { state: "done", elapsed_s: 7, items_done: 1, items_total: 1,
                        rx: { backlog: { available: true, articles_pending: 5000 } } });
  assert(!live.includes("Articles awaiting indexing"), live);
  assert(live.includes("Indexing continues in the background"), live);
});

test("R68: an in-line re-index's real failures are still counted", () => {
  const html = render([{ title: "a", state: "done", elapsed_s: 5,
    plan: { articles: { new: 10, duplicate: 0, conflict: 0 } },
    reindexed: { failed: 3 } }], { state: "done", elapsed_s: 5, items_done: 1, items_total: 1 });
  assert(html.includes("Articles awaiting indexing: 3"), html);
});

test("R68: the all-types row-sum is in the hover, still labelled, not on the line", () => {
  const html = render([{ title: "a", state: "done", elapsed_s: 5,
    plan: { articles: { new: 10, duplicate: 0, conflict: 0 },
            keyword_mentions: { new: 400, duplicate: 0, conflict: 0 } } }],
    { state: "done", elapsed_s: 5, items_done: 1, items_total: 1 });
  const at = html.indexOf("database records, all types");
  assert(at !== -1, "still labelled: " + html);
  assert(html.slice(at - 60, at).includes('title="'), "it lives in a title (the hover): " + html.slice(at - 60, at + 40));
  assert(html.split("database records, all types").length === 2, "once, and only in the hover: " + html);
});

test("R68: a backup stopped mid-merge is drawn as stopped, not failed", () => {
  const html = render([{ title: "a", state: "stopped", elapsed_s: 5,
    error: "interrupted: stop requested", plan: { articles: {} } }],
    { state: "stopped", elapsed_s: 5, items_done: 0, items_total: 1 });
  assert(html.includes("Import stopped"), html);
  assert(!html.includes("finished with errors"), html);
  assert(!html.includes("stop requested"), "the interruption text is not drawn as an error: " + html);
});

test("Y4: a measured empty backlog grows no 'still indexing' caveat", () => {
  // A re-import whose every article was already here: 0 new, backlog measured at 0.
  const html = render([viaProducer(deferredReport(0, 0))],
                      { state: "done", elapsed_s: 7, items_done: 1, items_total: 1 });
  assert(!html.includes("Indexing continues"), "a caveat about work that does not exist: " + html);
  assert(!html.includes("awaiting indexing"), html);
});

test("Y1: a source's details wrap its folder name and scroll their own body", () => {
  const name = "202609261808_OpenOmniscience_Backup_2";
  const html = render([ok(name, 1200, 0), ok("b", 1200, 0)],
                      { state: "done", elapsed_s: 13, items_done: 2, items_total: 2 });
  const at = html.indexOf("<summary", html.indexOf("Details by source"));
  const blk = html.slice(at, html.indexOf("</details>", at));
  assert(/<summary[^>]*overflow-wrap:anywhere[^>]*><bdi>/.test(blk), "the summary name may wrap, isolated: " + blk);
  assert(blk.indexOf('<div style="overflow-x:auto">') !== -1, "the plan table scrolls in its own box: " + blk);
});

test("Y1: a date in the date-range row never breaks inside itself", () => {
  const snap = (a, b) => ({ articles: 1, sources: 1, languages: 1, countries: 0, keywords: 1, date_min: a, date_max: b });
  const html = mod._uxCorpusDeltaView(snap("2023-01-07", "2026-07-29"), snap("2023-01-07", "2026-09-26"), (x) => x);
  const row = html.slice(html.indexOf("Date range"));
  const dates = row.match(/<span dir="ltr" style="unicode-bidi:isolate;white-space:nowrap">[0-9-]{10}<\/span>/g) || [];
  assert(dates.length === 4, "each of the four dates is one isolated, unbreakable token: " + row);
});

test("W9: a signed corpus delta keeps its sign on the number's left in an RTL panel", () => {
  // A leading "+"/"-" is a weak bidi character: bare, it resolved to the Arabic
  // paragraph's direction and read "2,400+". Each delta is a first-strong isolate.
  const snap = (n) => ({ articles: n, sources: 5, languages: 2, countries: 3, keywords: 10, date_min: null, date_max: null });
  const html = mod._uxCorpusDeltaView(snap(100), snap(2500), (x) => x);
  assert(html.includes("⁨+2 400⁩"), "the growth is not isolated: " + html);
  const shrink = mod._uxCorpusDeltaView(snap(2500), snap(100), (x) => x);
  assert(shrink.includes("⁨-2 400⁩"), "a decrease is not isolated: " + shrink);
  assert(html.includes("⁨±0⁩"), "a zero delta is not isolated: " + html);
});

test("W7: the per-backup table is marked to stack at phone width", () => {
  const html = render([ok("202609261808_OpenOmniscience_Backup", 1000, 0), ok("b", 250, 0)],
                      { state: "done", elapsed_s: 60, items_done: 2, items_total: 2 });
  assert(/<table class="ux-peritem"/.test(html), "the per-item table carries no stacking hook: " + html);
});

test("Y1: a conflict sample (one JSON token) may break rather than widen the table", () => {
  const src2 = [extract("function _v2PlanTable("),
    "function esc(s){return String(s==null?'':s);}", "return _v2PlanTable;"].join("\n");
  const table = new Function("window", src2)({});
  const out = table({ sources: { new: 0, duplicate: 6, conflict: 1,
    conflicts: [{ domain: "icj-cij.org", incoming_name: "International Court of Justice" }] } });
  assert(/<td colspan="4"[^>]*overflow-wrap:anywhere/.test(out), out);
});

test("Y9: a per-item free-space refusal is written from the keyed frame", () => {
  const err = "Not enough free space for the restore: needs about 1.5 GB, only 200.0 MB free at /mnt/x. "
    + "Free up space or choose another location.";  // row 1073: a restore is not pointed at the volume backup
  const html = render([ok("a", 10, 0), { title: "b", state: "error", error: err, elapsed_s: 1, plan: {} }],
                      { state: "error", elapsed_s: 5, items_done: 1, items_total: 2 });
  assert(html.includes("Restore: not enough free space"), "the page's frame, not the server's words: " + html);
  assert(!html.includes("Not enough free space for the restore"), html);
});

test("row 1331: the export's refusal for the data folder's disk is written from its keyed frame", () => {
  const err = "Not enough free space on the disk of the app's data folder: the export needs about 1.5 GB there while it runs, "
    + "and only 200.0 MB is free. Free up space on that disk. Another backup drive does not help.";
  const html = render([ok("a", 10, 0), { title: "b", state: "error", error: err, elapsed_s: 1, plan: {} }],
                      { state: "error", elapsed_s: 5, items_done: 1, items_total: 2 });
  assert(html.includes("Not enough free space on the disk") && !html.includes("200.0 MB"), "the page's own sizes: " + html);
});

// ── the 2026-09-27 re-walk (B25) ─────────────────────────────────────────────
// The persisted per-item reports of the re-walk's cumulative run (rep-5..8.json):
// each item's "kept" is read against the corpus as that item found it, which the items
// before it had already grown, so the four overlap.
const qual = (kept, introQ, introD, engines, disagreed) => ({ _source_qualification: {
  introduced_qualified: introQ, introduced_disqualified: introD, adopted_qualified: 0,
  adopted_disqualified: 0, local_verdict_kept: kept, local_verdict_disagreed: disagreed || 0,
  engines: engines } });
const okq = (title, q) => ({ title, state: "done", elapsed_s: 5, plan: Object.assign(plan(10, 0), q) });
const CUMULATIVE = [
  okq("b5", qual(6400, 21, 1, { unrecorded: 1, v1: 21 })),
  okq("b6", qual(6422, 4, 0, { v1: 4 })),
  okq("b7", qual(6418, 0, 0, {})),
  okq("b8", qual(14, 0, 0, {})),
];
const RUN4 = { state: "done", elapsed_s: 60, items_done: 4, items_total: 4 };

test("I-1: per-backup 'already judged here' snapshots are never added up", () => {
  const html = render(CUMULATIVE, RUN4);
  assert(!/19.254/.test(html), "the four snapshots were summed into one figure: " + html);
  assert(html.includes("counted per backup"), "the aggregate must say why it shows no total: " + html);
  // each backup keeps ITS figure, in its own detail -- four lines, one per backup
  assert((html.match(/Already judged, kept: /g) || []).length === 4, html);
  for (const n of [/kept: 6.400/, /kept: 6.422/, /kept: 6.418/, /kept: 14</]) {
    assert(n.test(html), "a backup's own figure is missing: " + n);
  }
  // the counters that ARE disjoint across items still add up
  assert(html.includes("Qualified sources added: 25"), html);
  assert(html.includes("Arrived disqualified: 1"), html);
});

test("I-1: a single backup's snapshot is the run's and is stated in the aggregate", () => {
  const html = render([okq("one", qual(6400, 21, 1, { v1: 22 }, 3))],
                      { state: "done", elapsed_s: 5, items_done: 1, items_total: 1 });
  assert(/Already judged, kept: 6.400/.test(html), html);
  assert(html.includes("Backup disagreed, existing verdict kept: 3"), html);
  assert(!html.includes("counted per backup"), "one backup has nothing to overlap with: " + html);
});

test("I-2: the merge's 'unrecorded' sentinel is worded, a real version stays data", () => {
  const html = render(CUMULATIVE, RUN4);
  assert(html.includes("engine not recorded (1)"), html);
  assert(!/unrecorded \(/.test(html), "the backend's sentinel was printed as an engine name: " + html);
  assert(html.includes("v1 (25)"), "a criteria version is data and stays as it is: " + html);
});

test("_uxFmtDur refuses to invent a duration it does not have", () => {
  assert(mod._uxFmtDur(null) === "—", "a missing measurement is not 0 s");
  assert(mod._uxFmtDur(undefined) === "—", "undefined is not 0 s");
  assert(mod._uxFmtDur(-1) === "—", "a negative is not a duration");
  assert(mod._uxFmtDur(0) === "\u20680.0\u00a0s\u2069", "a real zero IS reportable");
  assert(mod._uxFmtDur(61585).includes("17\u00a0h"), "hours are readable, not '61585.0 s'");
});

// --------------------------------------------------------------------------- //
// Row 832 (DEC-2026-12-08-04): an item still STAGED when the app stopped reads back
// "interrupted" with cause "commit-not-recorded" -- its save may have landed. It has no
// error, so its row fell through to "nothing imported", which can be false.
const UNKNOWN_832 = "Interrupted by a restart before the result was recorded: this import may or may not have been saved. Importing it again is safe; anything already in your corpus is skipped.";
const interruptedRow = (title, cause) => ({
  title, state: "interrupted", elapsed_s: 30, plan: {}, ...(cause ? { discarded_cause: cause } : {}),
});
const run832 = { state: "interrupted", elapsed_s: 90, items_done: 2, items_total: 3 };

test("row 832: a restart-interrupted item says its save is unknown, never 'nothing imported'", () => {
  const html = render([interruptedRow("held-1", "commit-not-recorded"), ok("other", 10, 0)], run832);
  assert(html.includes(UNKNOWN_832), "the approved sentence is shown: " + html);
  assert(!html.includes("nothing imported"), "no 'nothing imported' for an undecided item: " + html);
});

test("row 832: a genuine 'nothing imported' keeps its words, and gains no sentence", () => {
  const html = render([ok("brought-something", 1000, 0), ok("brought-nothing", 0, 0)],
                      { state: "done", elapsed_s: 60, items_done: 2, items_total: 2 });
  assert(html.includes("nothing imported"), "an empty item still says so");
  assert(!html.includes(UNKNOWN_832), "no restart sentence on a run with no restart");
});

test("row 832: an interrupted item with another cause (or none) keeps 'nothing imported'", () => {
  const html = render([interruptedRow("killed-mid-run"), ok("other", 10, 0)], run832);
  assert(html.includes("nothing imported"), "a plain interrupted item is unchanged: " + html);
  assert(!html.includes(UNKNOWN_832), "only the commit-not-recorded cause reads the sentence");
});

test("row 832: an error outcome is unchanged", () => {
  const html = render([
    ok("backup-a", 1000, 10),
    { title: "backup-b", state: "error", error: "volume 3 failed its checksum", elapsed_s: 12, plan: {} },
  ], { state: "error", elapsed_s: 900, items_done: 1, items_total: 2 });
  assert(html.includes("volume 3 failed its checksum"), "the error text still shows");
  assert(!html.includes(UNKNOWN_832), "no restart sentence on an error");
});

test("row 836: an item killed in its own swap path reads the sentence, not 'nothing imported'", () => {
  const html = render([interruptedRow("committing", "app-stopped-before-commit-recorded"), ok("other", 10, 0)], run832);
  assert(html.includes(UNKNOWN_832), "the approved sentence is shown: " + html);
  assert(!html.includes("nothing imported"), "no 'nothing imported': " + html);
});

test("row 832: the helper answers for that one state and cause only", () => {
  const t = (s) => s;
  assert(mod._uxImLandingUnknownLine({ state: "interrupted", discarded_cause: "commit-not-recorded" }, t).includes(UNKNOWN_832), "yes");
  assert(mod._uxImLandingUnknownLine({ state: "interrupted", discarded_cause: "app-stopped-before-commit-recorded" }, t).includes(UNKNOWN_832), "yes (row 836)");
  for (const it of [{ state: "interrupted" }, { state: "discarded", discarded_cause: "commit-not-recorded" },
                    { state: "interrupted", discarded_cause: "group-discarded" }, { state: "done" }, null]) {
    assert(mod._uxImLandingUnknownLine(it, t) === "", "no sentence for " + JSON.stringify(it));
  }
});

// --------------------------------------------------------------------------- //
// Row 844: a large-data copy (kind "blobs") and a newsletters import write AS THEY GO (each file is placed, each chunk of
// newsletters committed, before the next), so one killed mid-run usually left something behind. After the restart its
// item is a plain "interrupted" with no cause, no error and no summary (import_queue._load_persisted), and its row read
// "nothing imported", which the app does not know. It says its state instead, in the word already shipped.
const killed844 = (title, kind) => ({ title, state: "interrupted", elapsed_s: 30, kind, tally: {} });

for (const kind of ["newsletters", "blobs"]) {
  test(`row 844: a ${kind} item killed mid-run never reads 'nothing imported'`, () => {
    const html = render([killed844("killed-part-way", kind), ok("other", 10, 0)], run832);
    assert(!html.includes("nothing imported"), "it wrote as it went, so 'nothing imported' is not known: " + html);
    assert(html.includes(">Interrupted<"), "its row says its state: " + html);
    assert(!html.includes(UNKNOWN_832), "no claim about a save that may have landed: that is the swap's sentence");
  });

  test(`row 844: a ${kind} item that ended any other way keeps its words`, () => {
    for (const state of ["cancelled", "error", "done"]) {
      const html = render([{ ...killed844("ended", kind), state }, ok("other", 10, 0)],
                          { state: "error", elapsed_s: 90, items_done: 1, items_total: 2 });
      assert(html.includes("nothing imported"), state + " is unchanged: " + html);
    }
  });
}

test("row 844: a held corpus backup killed mid-merge keeps 'nothing imported' (it never swaps)", () => {
  const html = render([{ ...interruptedRow("held"), kind: "corpus" }, ok("other", 10, 0)], run832);
  assert(html.includes("nothing imported"), "a merge that cannot have reached the corpus is unchanged: " + html);
});

// --------------------------------------------------------------------------- //
// Row 859: "Interrupted" alone gave no advice. A newsletters import or a large-data copy can be imported again: what is
// already stored is skipped and nothing is replaced, and its row says so, under the state. Not the row-832 sentence
// (an unknown save, "in your corpus"); no other state or kind reads it.
const AGAIN_859 = "Importing it again is safe: what is already here is skipped, and nothing is overwritten.";

for (const kind of ["newsletters", "blobs"]) {
  test(`row 859: an interrupted ${kind} item says importing it again is safe`, () => {
    for (const html of [render([killed844("killed-part-way", kind), ok("other", 10, 0)], run832),
                        render([killed844("only-one", kind)], { state: "interrupted", elapsed_s: 9, items_done: 0, items_total: 1 })]) {
      assert(html.includes(">Interrupted<"), "its row still says its state: " + html);
      assert(html.split(AGAIN_859).length === 2, "and the advice, once: " + html);
      assert(!html.includes(UNKNOWN_832), "not the unknown-save sentence: " + html);
    }
  });

  test(`row 859: a ${kind} item that ended any other way gains no advice`, () => {
    for (const state of ["cancelled", "error", "done", "stopped", "skipped", "queued"]) {
      const html = render([{ ...killed844("ended", kind), state }, ok("other", 10, 0)],
                          { state: "error", elapsed_s: 90, items_done: 1, items_total: 2 });
      assert(!html.includes(AGAIN_859), state + ": " + html);
    }
  });
}

test("row 859: an interrupted backup keeps its own words, and the helper answers for the two kinds only", () => {
  const html = render([{ ...interruptedRow("held"), kind: "corpus" },
                       { ...interruptedRow("undecided", "commit-not-recorded"), kind: "corpus" }, ok("other", 10, 0)], run832);
  assert(!html.includes(AGAIN_859), "a backup is not a copy that wrote as it went: " + html);
  const t = (s) => s;
  assert(mod._uxImAgainSafeLine({ state: "interrupted", kind: "newsletters" }, t) === AGAIN_859, "newsletters");
  assert(mod._uxImAgainSafeLine({ state: "interrupted", kind: "blobs" }, t) === AGAIN_859, "large data");
  for (const it of [null, {}, { state: "interrupted" }, { state: "interrupted", kind: "corpus" }, { state: "interrupted", kind: "legacy" },
                    { state: "stopped", kind: "newsletters" }, { state: "error", kind: "blobs" }]) {
    assert(mod._uxImAgainSafeLine(it, t) === "", "no advice for " + JSON.stringify(it));
  }
});

// --------------------------------------------------------------------------- //
// Row 857: a run of ONE item got no per-item table, so when that item did not complete the note "the rest are listed
// with their outcome" pointed at nothing: no row, no error text, no state. The one row is now drawn in that case.
const run857 = { state: "error", elapsed_s: 9, items_done: 0, items_total: 1 };
const LISTED = "the rest are listed with their outcome";
const rowOf = (html) => { const m = /<table class="ux-peritem"[^>]*>(.*?)<\/table>/.exec(html); return m ? m[1] : ""; };

test("row 857: a sole item that did not complete is listed, with its outcome", () => {
  const sole = {
    error: [{ title: "only-one", state: "error", error: "volume 3 failed its checksum", elapsed_s: 3, kind: "corpus", plan: {} }, "volume 3 failed its checksum"],
    interrupted: [{ ...interruptedRow("only-one"), kind: "corpus" }, "nothing imported"],
    unknown: [{ ...interruptedRow("only-one", "commit-not-recorded"), kind: "corpus" }, UNKNOWN_832],
    cancelled: [{ title: "only-one", state: "cancelled", elapsed_s: 0, kind: "corpus", plan: {} }, "nothing imported"],
    stopped: [{ title: "only-one", state: "stopped", error: "interrupted", elapsed_s: 2, kind: "corpus", plan: {} }, "nothing imported"],
    "killed newsletters": [killed844("only-one", "newsletters"), ">Interrupted<"],
    "killed large data": [killed844("only-one", "blobs"), ">Interrupted<"],
    "failed newsletters": [{ title: "only-one", state: "error", error: "the folder could not be read", elapsed_s: 1, kind: "newsletters", tally: {} }, "the folder could not be read"],
  };
  for (const [name, [item, outcome]] of Object.entries(sole)) {
    const html = render([item], run857);
    assert(html.includes(LISTED), name + ": the note is still made: " + html);
    const row = rowOf(html);
    assert(row.includes("only-one"), name + ": the item the note points at is listed: " + html);
    assert(row.includes(outcome), name + ": with its outcome (" + outcome + "): " + row);
    assert((html.match(/<tr>/g) || []).length === 1, name + ": one row");
    // One row compares with nothing: no "largest of the 1 items", and still no n-of-m line.
    assert(!html.includes("bars are relative") && !html.includes("backups imported"), name + ": " + html);
  }
});

test("row 857: a sole item that completed still grows no table, and no note", () => {
  for (const item of [ok("just-one", 42, 1), ok("empty", 0, 0), { title: "nl", state: "done", elapsed_s: 3, kind: "newsletters", tally: { stored: 5 } },
                      { title: "no-state", elapsed_s: 3, plan: plan(4, 0) }]) {
    const html = render([item], { state: "done", elapsed_s: 30, items_done: 1, items_total: 1 });
    assert(!html.includes("ux-peritem") && !html.includes("What each backup brought") && !html.includes(LISTED), html);
  }
  assert(mod._uxPerItemView([], (s) => s, (s) => s) === "", "no rows, no table");
});

test("row 857: several items keep the heading's scale note", () => {
  const html = render([ok("a", 10, 0), { title: "b", state: "error", error: "refused", elapsed_s: 1, plan: {} }],
                      { state: "error", elapsed_s: 9, items_done: 1, items_total: 2 });
  assert(html.includes("(bars are relative to the largest of the 2 items)") && html.includes(LISTED), html);
});

// Row 857 (review): a newsletters import or a large-data copy STOPPED or paused part way (row 498) keeps what it wrote
// and carries its tally; its row read "nothing imported" under its own caveat "only part of it was imported".
const PART = "Stopped before it finished, so only part of it was imported; import this part again.";
const stoppedPart = (kind, n) => ({
  title: "part-way", state: "stopped", elapsed_s: 12, kind, caveat: [PART], incomplete: true,
  tally: kind === "blobs" ? { restored: n, skipped: 0 } : { stored: n, duplicate: 0, empty: 0, errors: 0 },
});
for (const kind of ["newsletters", "blobs"]) {
  const figure = kind === "blobs" ? "5 files restored" : "5 newsletters stored";
  for (const [shape, others] of [["alone", []], ["among others", [ok("other", 10, 0)]]]) {
    test(`row 857: a ${kind} item stopped part way (${shape}) shows what it wrote and its state, never 'nothing imported'`, () => {
      const run = { state: "stopped", elapsed_s: 20, items_done: others.length, items_total: others.length + 1 };
      const row = rowOf(render([stoppedPart(kind, 5), ...others], run));
      assert(row.includes("part-way") && !row.includes("nothing imported"), row);
      assert(row.includes("Stopped · " + figure), "its state and its own figure: " + row);
      // With no figure held (stored 0, or a Stop that left no summary) the state word alone, as for a killed one.
      for (const item of [stoppedPart(kind, 0), { title: "part-way", state: "stopped", error: "interrupted", elapsed_s: 2, kind, tally: {} }]) {
        const bare = rowOf(render([item, ...others], run));
        assert(bare.includes(">Stopped<") && !bare.includes("nothing imported"), bare);
      }
      // The totals still cover only what completed: the part-way figure is on the row, not in the aggregate.
      const html = render([stoppedPart(kind, 5), ...others], run);
      assert(html.includes("the " + others.length + " that completed"), html);
      assert(!/>\s*5 (imported|new)/.test(html.replace(rowOf(html), "")), "not added to the totals: " + html);
    });
  }
}

test("row 857 (review): a stopped corpus backup keeps 'nothing imported', and a sole item that never ran draws no row", () => {
  const row = rowOf(render([{ title: "bk", state: "stopped", error: "interrupted", elapsed_s: 2, kind: "corpus", plan: plan(7, 0) }, ok("other", 10, 0)],
                           { state: "stopped", elapsed_s: 9, items_done: 1, items_total: 2 }));
  assert(row.includes("nothing imported") && !row.includes("7 articles imported"), row);
  for (const state of ["queued", "skipped"]) {
    const html = render([{ title: "never-ran", state, elapsed_s: 0, kind: "corpus", plan: {} }], { state: "stopped", elapsed_s: 1, items_done: 0, items_total: 1 });
    assert(!html.includes("ux-peritem"), state + ": " + html);
  }
});

// Row 1556: a restore places its keys before the item's end is known, so what it placed still encrypted is said however it ended.
const lockedRep = { plan: plan(3, 0), side_files: { keys: { still_encrypted: [{ name: "keys/evidence_ed25519.pem", opened_with: "backup" }] } } };
for (const state of ["done", "discarded", "stopped"]) {
  test("row 1556: a key placed still encrypted is named on the result of a " + state + " backup", () => {
    const html = render([{ title: "bk", state, elapsed_s: 2, kind: "corpus", ...mod._uxPlanExtras(lockedRep), plan: plan(3, 0) }],
      { state: state === "done" ? "done" : "error", elapsed_s: 9, items_done: state === "done" ? 1 : 0, items_total: 1 });
    assert(html.includes("evidence_ed25519.pem: opens with the backup&#39;s passphrase"), html);
    assert(html.includes("backups and evidence bundles cannot be exported"), html);
  });
}
test("row 1556: nothing is said when no key was placed still encrypted", () => {
  assert(!render([{ ...ok("bk", 3, 0), ...mod._uxPlanExtras({ plan: plan(3, 0) }) }], { state: "done", elapsed_s: 9, items_done: 1, items_total: 1 })
    .includes("still encrypted"));
});
test("row 1556: the sentences are read when drawn, so a language switch re-words them", () => {
  let mark = "A:";
  globalThis.OOI18N = { t: (x) => mark + x, tf: (x, v) => mark + x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m) };
  try {
    const m2 = new Function("window", src)({ OOI18N: globalThis.OOI18N });
    const rows = [{ ...ok("bk", 3, 0), ...m2._uxPlanExtras(lockedRep), plan: plan(3, 0) }];
    const draw = () => { const host = { innerHTML: "" }; m2._renderImportSummary(host, rows, { state: "done", elapsed_s: 9, items_done: 1, items_total: 1 }); return host.innerHTML; };
    assert(draw().includes("A:evidence_ed25519.pem: opens"));
    mark = "B:";
    assert(draw().includes("B:evidence_ed25519.pem: opens") && !draw().includes("A:"));
  } finally { delete globalThis.OOI18N; }
});

console.log(`\n${passed} passed`);
