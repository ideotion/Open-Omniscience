/**
 * Node test for the import run view (row 440): the hero card, the Detailed view's
 * figures and the top-bar pill.
 *
 * The functions are EXTRACTED FROM THE REAL module and EXECUTED, as in
 * import_stages_node_test.js. Most checks are negative space: no percentage without
 * the server's step counts, no phase bar without a counter, no 0 where a read failed,
 * no figure for a field the server did not send, and no pill brought back by a run
 * that has already ended.
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";
const APP = require("./app_source.js").appJs();

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }
function test(name, fn) { fn(); passed += 1; console.log("ok  - " + name); }

function extract(head) {
  const at = APP.indexOf(head);
  assert(at !== -1, "could not find " + head);
  let p = 0, i = -1;
  for (let k = at; k < APP.length; k++) {
    const c = APP[k];
    if (c === "(") p++;
    else if (c === ")") { p--; if (p === 0) { i = APP.indexOf("{", k); break; } }
  }
  assert(i !== -1, "could not find the body brace of " + head);
  let depth = 0;
  for (let k = i; k < APP.length; k++) {
    if (APP[k] === "{") depth++;
    else if (APP[k] === "}") { depth--; if (depth === 0) return APP.slice(at, k + 1); }
  }
  assert(false, "unbalanced body for " + head);
}
function constLine(head) {
  const at = APP.indexOf(head);
  assert(at !== -1, "could not find " + head);
  return APP.slice(at, APP.indexOf(";", at) + 1);
}

const src = [
  constLine("const _UX_IM_FAILED_STATES"),
  // Row 837: an item whose outcome is unknown is counted apart from the failed ones.
  constLine("const _UX_IM_UNKNOWN_CAUSES"),
  extract("function _uxImOutcomeUnknown("),
  // ...and its hover is the approved row-832 sentence, from the function that owns it.
  extract("function _uxImLandingUnknownLine("),
  extract("function _uxImUnknownHover("),
  extract("function _uxImRunModel("),
  extract("function _uxImRunTitle("),
  extract("function _uxImPctHover("),
  extract("function _uxImPctText("),
  extract("function _uxImRingSvg("),
  extract("function _uxImHeroHtml("),
  extract("function _uxImFactsRows("),
  extract("function _uxImElapsedText("),
  extract("function _uxImTimeLeftLines("),
  "let _ooImpPillHideT = null;",
  "let _ooImpRunSeen = false; const PLACES = [];",
  "function mentionPlacesImportStarts() { PLACES.push('starts'); }",
  "function loadMentionPlaces(where) { PLACES.push(where); }",
  extract("function _ooImportPillPaint("),
].join("\n");

// The page's own helpers, reduced to what the extracted code calls.
const tf = (s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
const t = (s) => s;
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const fmtNum = (n) => String(n);
const ooLabelHtml = (a, b) => a + ": " + b;
const ooLabelText = (a, b) => a + ": " + b;
const _uxImDur = (s) => s + " s";
const _uxImPhaseBits = (live) => (live && live.progress && live.progress.phase) ? "PHASE:" + live.progress.phase : "";
const _uxVolPhase = (p) => "PHASE:" + p;
const fmtDateTime = () => "WHEN";
const _fmtBytes = (n) => n + " B";
const _uxDurIso = (s) => s;

function pillDom() {
  const els = {
    "imp-pill": { hidden: true, className: "", title: "", attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } },
    "imp-pill-pct": { textContent: "" },
    "imp-pill-arc": { attrs: {}, style: {}, setAttribute(k, v) { this.attrs[k] = v; } },
  };
  return els;
}
let DOM = pillDom();
const timers = [];
const sandbox = {
  window: {}, document: { getElementById: (id) => DOM[id] || null },
  setTimeout: (fn, ms) => { timers.push(ms); return timers.length; }, clearTimeout: () => {},
};
const fn = new Function("tf", "t", "esc", "fmtNum", "ooLabelHtml", "ooLabelText", "_uxImDur", "_uxImPhaseBits",
  "_uxVolPhase", "fmtDateTime", "_fmtBytes", "_uxDurIso", "window", "document", "setTimeout", "clearTimeout",
  src + "\nreturn { _uxImRunModel, _uxImRunTitle, _uxImHeroHtml, _uxImFactsRows, _ooImportPillPaint, _uxImPctText, _uxImElapsedText, _uxImTimeLeftLines, PLACES };");
const M = fn(tf, t, esc, fmtNum, ooLabelHtml, ooLabelText, _uxImDur, _uxImPhaseBits, _uxVolPhase, fmtDateTime, _fmtBytes, _uxDurIso,
  sandbox.window, sandbox.document, sandbox.setTimeout, sandbox.clearTimeout);

function run(extra) {
  return Object.assign({
    state: "running", cursor: 1, elapsed_s: 60, stages_done: 1, stages_total: 4,
    items: [
      { id: "a", label: "B1", kind: "corpus", state: "done" },
      { id: "b", label: "B2", kind: "corpus", state: "running" },
      { id: "c", label: "B3", kind: "corpus", state: "queued" },
    ],
    live: { progress: { phase: "merging", merge_step: 50, merge_steps: 200 } },
  }, extra || {});
}

test("the percentage is the server's step count, rounded DOWN", () => {
  const m = M._uxImRunModel(run({ stages_done: 6, stages_total: 7 }));
  assert(m.pct === 85, "6 of 7 steps reads 85, never a rounded-up 86: " + m.pct);
  assert(M._uxImRunModel(run({ stages_done: 3, stages_total: 3, state: "done" })).pct === 100, "3 of 3 is 100");
});

test("no step counts, no percentage: never one taken from the item count", () => {
  const st = run(); delete st.stages_done; delete st.stages_total;
  const m = M._uxImRunModel(st);
  assert(m.pct === null && m.stepsTotal === null, "an older server publishes no steps");
  const html = M._uxImHeroHtml(m, t, tf);
  assert(html.indexOf('<span class="imp-ring-pct">—</span>') !== -1, "the ring reads a dash, not a percentage");
  assert(html.indexOf("steps not reported") !== -1, "it says the steps are not reported");
  assert(html.indexOf('style="display:none"') !== -1, "the ring's arc is not drawn over nothing");
});

test("the current phase's bar is drawn only over a counter", () => {
  const measured = M._uxImHeroHtml(M._uxImRunModel(run()), t, tf);
  assert(/role="progressbar"[^>]*aria-valuenow="25"/.test(measured), "50 of 200 merge steps is a 25% bar");
  assert(measured.indexOf("PHASE:merging") !== -1, "the phase is named");
  assert(measured.indexOf("imp-pbar-ind") === -1, "a measured phase is not drawn indeterminate");
  const st = run({ live: { progress: { phase: "swap" } } });
  const unmeasured = M._uxImHeroHtml(M._uxImRunModel(st), t, tf);
  assert(unmeasured.indexOf("imp-pbar-ind") !== -1, "a phase with no counter is indeterminate");
  assert(unmeasured.indexOf("aria-valuenow") === -1, "and carries no value");
  assert(unmeasured.indexOf("publishes no counter") !== -1, "and says why");
});

test("a run that starts clears the put-away notice about countries, and its end offers the fill once, on Home and in the report", () => {
  M.PLACES.length = 0;
  M._ooImportPillPaint(run(), false); M._ooImportPillPaint(run(), false);
  assert(M.PLACES.join() === "starts", M.PLACES.join());
  M._ooImportPillPaint(run({ state: "done" }), false); M._ooImportPillPaint(run({ state: "done" }), false);
  assert(M.PLACES.join() === "starts,home,import", M.PLACES.join());
});

// Row 837: the two states rows 832 and 836 call undecided (the app stopped before the result was recorded).
const SENTENCE_832 = "Interrupted by a restart before the result was recorded: this import may or may not have been saved. Importing it again is safe; anything already in your corpus is skipped.";
const UNKNOWN_837 = [
  { id: "u1", state: "interrupted", discarded_cause: "commit-not-recorded" },
  { id: "u2", state: "interrupted", discarded_cause: "app-stopped-before-commit-recorded" },
];

test("row 837: an unknown-outcome item is counted under Unknown, never under Failed", () => {
  const items = [{ id: "a", state: "done" }, { id: "b", state: "error" },
    // a held item killed mid-merge carries no cause: it cannot have changed the corpus and stays failed
    { id: "c", state: "interrupted" }, { id: "d", state: "discarded", discarded_cause: "group-discarded" },
    { id: "e", state: "cancelled" }].concat(UNKNOWN_837);
  const m = M._uxImRunModel(run({ state: "interrupted", items, cursor: -1 }));
  assert(m.tally.unknown === 2 && m.tally.failed === 4 && m.tally.done === 1, "tally " + JSON.stringify(m.tally));
  const sum = Object.keys(m.tally).reduce((n, k) => n + m.tally[k], 0);
  assert(sum === m.total && m.total === items.length, "every item is counted once: " + sum + " of " + m.total);
  const html = M._uxImHeroHtml(m, t, tf);
  assert(html.indexOf('<span class="imp-chip imp-chip-warn" title="' + esc(SENTENCE_832) + '">Unknown: 2</span>') !== -1,
    "the hero has its own Unknown chip, with the row-832 sentence as its hover: " + html);
  assert(html.split(esc(SENTENCE_832)).length === 2, "and no other chip carries that hover");
  assert(html.indexOf("Failed: 4") !== -1 && html.indexOf("Failed: 6") === -1, "and Failed no longer includes them");
  DOM = pillDom();
  M._ooImportPillPaint(run({ items: [{ id: "x", state: "running" }], cursor: 0 }), false);   // the pill is in sight
  M._ooImportPillPaint(run({ state: "interrupted", items, cursor: -1 }), false);
  const title = DOM["imp-pill"].title;
  assert(title.indexOf("Unknown: 2") !== -1 && title.indexOf("Failed: 4") !== -1, "the pill says both counts: " + title);
});

test("row 837: only unknown items: no Failed count at all, and a zero Unknown is not shown", () => {
  const m = M._uxImRunModel(run({ state: "interrupted", items: [{ id: "a", state: "done" }].concat(UNKNOWN_837), cursor: -1 }));
  assert(m.tally.failed === 0 && m.tally.unknown === 2, "tally " + JSON.stringify(m.tally));
  const html = M._uxImHeroHtml(m, t, tf);
  assert(html.indexOf("Failed") === -1 && html.indexOf("Unknown: 2") !== -1, html);
  assert(html.indexOf("imp-tone-err") !== -1, "an interrupted run keeps its tone");
  DOM = pillDom();
  M._ooImportPillPaint(run({ items: [{ id: "x", state: "running" }], cursor: 0 }), false);
  M._ooImportPillPaint(run({ state: "interrupted", items: [{ id: "a", state: "done" }].concat(UNKNOWN_837), cursor: -1 }), false);
  assert(DOM["imp-pill"].title.indexOf("Failed") === -1 && DOM["imp-pill"].title.indexOf("Unknown: 2") !== -1, DOM["imp-pill"].title);
  assert(DOM["imp-pill"].className === "imp-pill imp-pill-err" && DOM["imp-pill-pct"].textContent === "!", "the pill keeps its ending");
  // zero: like every other zero count but Done, no chip and no pill line
  const failedOnly = M._uxImRunModel(run({ state: "error", items: [{ id: "a", state: "error" }, { id: "b", state: "interrupted" }], cursor: -1 }));
  assert(failedOnly.tally.unknown === 0 && failedOnly.tally.failed === 2, "tally " + JSON.stringify(failedOnly.tally));
  assert(M._uxImHeroHtml(failedOnly, t, tf).indexOf("Unknown") === -1, "no Unknown chip at zero");
  assert(M._uxImHeroHtml(M._uxImRunModel(run()), t, tf).indexOf("Unknown") === -1, "nor on a clean run");
});

test("row 837: a damaged cause (not a string) is no known cause: the item stays failed", () => {
  for (const cause of [["commit-not-recorded"], { "commit-not-recorded": 1 }, 1, null, "toString", "constructor"]) {
    const m = M._uxImRunModel(run({ state: "interrupted", items: [{ id: "a", state: "interrupted", discarded_cause: cause }], cursor: -1 }));
    assert(m.tally.unknown === 0 && m.tally.failed === 1, JSON.stringify(cause) + " -> " + JSON.stringify(m.tally));
  }
});

test("row 837: a finished run holding an unknown item is not a clean finish (as before the split)", () => {
  const m = M._uxImRunModel(run({ state: "done", items: [{ id: "a", state: "done" }, UNKNOWN_837[0]], cursor: -1 }));
  assert(M._uxImRunTitle(m, t) === "Import finished with errors", M._uxImRunTitle(m, t));
  assert(M._uxImHeroHtml(m, t, tf).indexOf("imp-tone-err") !== -1, "the hero is not the ok tone");
});

test("re-indexed articles count as the phase's counter too", () => {
  const m = M._uxImRunModel(run({ live: { progress: { phase: "reindexing", reindex_done: 30, reindex_total: 120 } } }));
  assert(m.phaseFrac === 0.25, "30 of 120 articles");
});

test("the tally keeps done, skipped and failed apart, and shows no failure chip at zero", () => {
  const st = run({ items: [
    { id: "a", state: "done" }, { id: "b", state: "skipped" }, { id: "c", state: "error" },
    { id: "d", state: "interrupted" }, { id: "e", state: "staged" }, { id: "f", state: "queued" } ], cursor: -1 });
  const m = M._uxImRunModel(st);
  assert(m.tally.done === 1 && m.tally.skipped === 1 && m.tally.failed === 2 && m.tally.staged === 1 && m.tally.waiting === 1,
    "tally " + JSON.stringify(m.tally));
  const html = M._uxImHeroHtml(m, t, tf);
  assert(html.indexOf("Failed: 2") !== -1 && html.indexOf("Merged — not yet saved: 1") !== -1, "warnings are chips");
  const clean = M._uxImHeroHtml(M._uxImRunModel(run()), t, tf);
  assert(clean.indexOf("Failed") === -1, "no failure chip when nothing failed");
});

test("a finished run that left a backup behind does not read as finished", () => {
  const m = M._uxImRunModel(run({ state: "done", items: [{ id: "a", state: "done" }, { id: "b", state: "error" }] }));
  assert(M._uxImRunTitle(m, t) === "Import finished with errors", M._uxImRunTitle(m, t));
  const ok = M._uxImRunModel(run({ state: "done", items: [{ id: "a", state: "done" }] }));
  assert(M._uxImRunTitle(ok, t) === "Import finished", "a clean run");
  assert(M._uxImRunTitle(M._uxImRunModel(run({ state: "interrupted" })), t) === "Import interrupted", "interrupted");
});

test("the hover says what the percentage counts", () => {
  const html = M._uxImHeroHtml(M._uxImRunModel(run()), t, tf);
  assert(/title="The percentage counts import steps/.test(html), "the ring's hover names its unit");
  // Row 1663: the time left is set apart from the card (its own empty line here), so the card itself claims none.
  assert(html.indexOf('<div class="imp-hero-left"></div>') !== -1, "the line for the time left starts empty");
  assert(!/ left[^"]/.test(html.replace('<div class="imp-hero-left"></div>', "")) && html.indexOf("remaining") === -1, "no time remaining in the card");
});

test("row 1663: the steps inside a backup move the percentage; an older server's counts still read", () => {
  const m = M._uxImRunModel(run({ stages_done: 0, stages_total: 2, steps_done: 7, steps_total: 47 }));
  assert(m.pct === 14 && m.stepsDone === 7 && m.stepsTotal === 47, JSON.stringify([m.pct, m.stepsDone, m.stepsTotal]));
  assert(M._uxImHeroHtml(m, t, tf).indexOf("7 of 47 import steps") !== -1, "and the words count the same steps");
  assert(M._uxImRunModel(run({ stages_done: 1, stages_total: 4 })).pct === 25, "whole items where the server sends no steps");
  const rows = M._uxImFactsRows({ stages_done: 0, stages_total: 2, steps_done: 7, steps_total: 47 }, t, tf);
  assert(rows.some((r) => r[1] === "7 of 47"), "the figures too: " + JSON.stringify(rows));
});

test("row 1663: a time is said only where it is measured, as an estimate; otherwise the reason", () => {
  const say = (tl, extra) => M._uxImTimeLeftLines(M._uxImRunModel(run(Object.assign({ time_left: tl }, extra))), t, tf);
  const step = { label: "Filing keywords", done: 34, total: 100, eta_seconds: 7230 };
  let l = say({ step, past: null });
  assert(l.length === 2 && l[0] === "Filing keywords: 34% done, about 7260 s left in this step (an estimate, at the speed of its last batches).", l[0]);
  assert(/^Time left for the whole backup: not known\./.test(l[1]), l[1]);
  l = say({ step: Object.assign({}, step, { eta_seconds: 200 }), past: null });
  assert(l[0].indexOf("about 3 min left") !== -1, "minutes only below an hour: " + l[0]);
  l = say({ step: Object.assign({}, step, { eta_seconds: 0.2 }), past: null });
  assert(l[0].indexOf("about 1 s left") !== -1, "never 0 s: " + l[0]);
  l = say({ step: Object.assign({}, step, { eta_seconds: null }), past: null });
  assert(l[0] === "Filing keywords: 34% done. The time left is not measured yet.", l[0]);
  l = say({ step: Object.assign({}, step, { eta_seconds: null, late: true }), past: null });
  assert(l[0] === "Filing keywords: 34% done. The current batch is taking longer than estimated, so the time left is not known.", l[0]);
  l = say({ step: { label: "x", done: null, total: 100, eta_seconds: null }, past: null });
  assert(l[0] === "x: how far it is and the time left are not measured.", l[0]);
  l = say({ step: null, past: null });
  assert(l.length === 1 && /^Time left: not known\./.test(l[0]) && !/\d/.test(l[0]), "a reason, and no number: " + l[0]);
  l = say({ step: null, past: { started_at: "d", bytes: 5, seconds: 60, this_bytes: 9 } });
  assert(l[1] === "For comparison: in the import of WHEN, the steps after this one took 60 s. That backup's library was 5 B; this one's is 9 B.", l[1]);
  assert(say(null).length === 0, "nothing for an older server or a run that imports no backup now");
  assert(say({ step, past: null }, { state: "stopped" }).length === 0, "nothing once the run has ended");
});

test("the run's figures leave out what the server did not send", () => {
  const rows = M._uxImFactsRows({ elapsed_s: 5, items_total: 2, items_staged: 0 }, t, tf);
  const keys = rows.map((r) => r[0]);
  assert(keys.indexOf("Merged — not yet saved") === -1, "zero staged is not a figure");
  assert(keys.indexOf("Import steps finished") === -1, "no steps published, no steps row");
  assert(keys.indexOf("Written to your corpus") === -1, "no committed count published, no row");
  const full = M._uxImFactsRows(run({ items_committed: 1, items_staged: 2, checkpoint: { k: 3 }, started_at: 1 }), t, tf);
  const fk = full.map((r) => r[0]);
  for (const k of ["Started", "Import steps finished", "Written to your corpus", "Merged — not yet saved", "Merge steps"]) {
    assert(fk.indexOf(k) !== -1, "row " + k);
  }
});

test("the elapsed time is not part of the card's HTML, so a tick does not rewrite it", () => {
  const a = M._uxImHeroHtml(M._uxImRunModel(run({ elapsed_s: 60 })), t, tf);
  const b = M._uxImHeroHtml(M._uxImRunModel(run({ elapsed_s: 61 })), t, tf);
  assert(a === b, "same card one second later");
  assert(M._uxImElapsedText(M._uxImRunModel(run({ elapsed_s: 61 })), t) === "Elapsed: 61 s", "filled in apart");
  assert(M._uxImElapsedText(M._uxImRunModel(run({ elapsed_s: null })), t) === "", "nothing when unsent");
});

test("an ended run shows no current-backup figures", () => {
  const keys = M._uxImFactsRows(run({ state: "stopped", live: { progress: { phase: "merging", merge_step: 14, merge_steps: 14, phase_index: 3, phase_total: 3 } } }), t, tf).map((r) => r[0]);
  assert(keys.indexOf("Merge steps") === -1 && keys.indexOf("Phase of the current backup") === -1, keys.join(","));
});

test("the pill shows the step percentage while a run runs", () => {
  DOM = pillDom();
  M._ooImportPillPaint(run({ stages_done: 2, stages_total: 8 }));
  const pill = DOM["imp-pill"];
  assert(pill.hidden === false, "shown");
  assert(DOM["imp-pill-pct"].textContent === "25%", DOM["imp-pill-pct"].textContent);
  assert(pill.title.indexOf("Import steps finished: 2 of 8") !== -1, "the hover counts steps: " + pill.title);
  assert(pill.title.indexOf("The percentage counts import steps") !== -1, "and says what they are");
  assert(pill.attrs["aria-label"] && pill.attrs["aria-label"].length > 0, "it has an accessible name");
  assert(DOM["imp-pill-arc"].attrs["stroke-dasharray"] === "25 75", "the arc is the same share");
});

test("a failed read says so: never 0%, never blank", () => {
  DOM = pillDom();
  M._ooImportPillPaint(run());
  M._ooImportPillPaint(null, true);
  const pill = DOM["imp-pill"];
  assert(pill.hidden === false, "the pill stays");
  assert(DOM["imp-pill-pct"].textContent === "?", "a question mark, not 0%");
  assert(/could not be read/.test(pill.title) && /could not be read/.test(pill.attrs["aria-label"]), "and the words");
  assert(DOM["imp-pill-arc"].style.display === "none", "and no arc");
  DOM = pillDom();
  M._ooImportPillPaint(null, true);
  assert(DOM["imp-pill"].hidden === true, "a failed read with no run in sight shows nothing");
});

test("a run that has ended never brings the pill back, and one seen ending leaves after a while", () => {
  DOM = pillDom();
  M._ooImportPillPaint(run({ state: "done", items: [{ id: "a", state: "done" }] }));
  assert(DOM["imp-pill"].hidden === true, "a finished run read at boot or on a reopen shows no pill");
  DOM = pillDom();
  timers.length = 0;
  M._ooImportPillPaint(run());
  M._ooImportPillPaint(run({ state: "done", stages_done: 4, items: [{ id: "a", state: "done" }] }));
  assert(DOM["imp-pill"].hidden === false && DOM["imp-pill-pct"].textContent === "✓", "the ending shows");
  assert(timers.length === 1, "one timer to clear the slot, no poll");
});

test("row 1231: a run that left backups out at its start never reads as a clean finish", () => {
  const lo = [{ label: "x", why: "wrong", reason: null }, { label: "y", why: "wrong", reason: null }];
  const m = M._uxImRunModel(run({ state: "done", cursor: -1, items: [{ id: "a", state: "done" }], left_out: lo }));
  assert(m.tally.leftOut === 2, "counted from left_out: " + JSON.stringify(m.tally));
  assert(M._uxImRunTitle(m, t) === "Import finished, some backups left out", M._uxImRunTitle(m, t));
  const html = M._uxImHeroHtml(m, t, tf);
  assert(html.indexOf("Left out: 2") !== -1 && html.indexOf("imp-tone-warn") !== -1 && html.indexOf("imp-tone-ok") === -1, "a warn chip and tone");
  const failed = M._uxImRunModel(run({ state: "done", cursor: -1, items: [{ id: "a", state: "error" }], left_out: lo }));
  assert(M._uxImRunTitle(failed, t) === "Import finished with errors", "a failure still reads as errors");
  DOM = pillDom();
  M._ooImportPillPaint(run());
  M._ooImportPillPaint(run({ state: "done", stages_done: 4, cursor: -1, items: [{ id: "a", state: "done" }], left_out: lo }));
  assert(DOM["imp-pill-pct"].textContent === "!", "no tick in the top bar: " + DOM["imp-pill-pct"].textContent);
  assert(DOM["imp-pill"].title.indexOf("Left out: 2") !== -1, "and the hover counts them: " + DOM["imp-pill"].title);
  assert(M._uxImRunModel(run()).tally.leftOut === 0, "none sent, none counted");
});

test("the pill and the hero have no poll of their own", () => {
  const pillSrc = extract("function _ooImportPillPaint(") + extract("async function ooImportPillBoot(")
    + extract("function _uxImRenderHero(");
  assert(pillSrc.indexOf("setInterval") === -1, "no interval");
  assert((pillSrc.match(/api\(/g) || []).length === 1, "one read, at start-up only");
});

console.log(passed + " passed");
