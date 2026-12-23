/**
 * Node test for the import run's TAIL PHASE — the one that has no item in flight.
 *
 * THE FIELD REPORT (2026-08-11). An import's dialog read "1/1 imported · 1h 55m" with
 * its only item "Done · 1h 44m", and underneath it "Background collection is paused for
 * this whole import" — while one core sat at 100%. Nothing was wrong with the backend:
 * `ImportQueueManager._tune_after_run` merges the search index after the last item,
 * inside the same exclusive window, and publishes `live = {phase: "tuning"}` with a
 * comment saying exactly why it must not be silent. The renderer had nowhere to put it —
 * the live block is emitted INSIDE a row whose item is `running`, and by then no item is.
 * A second, independent reason it could not have shown: `_uxImLive` read
 * `live.progress.phase`, and the run's own live dict is flat (there is no sub-job to
 * mirror), so even a row would have rendered an empty string.
 *
 * THE OPPOSITE FAILURE IS EQUALLY DISHONEST and is pinned just as hard: a finished run
 * must NOT claim a phase is still running, and a run with an item genuinely in flight
 * must not grow a second copy of that item's phase in the header.
 *
 * The functions are EXTRACTED FROM THE REAL app.js — a re-typed copy would pass while the
 * shipped code was broken. Brace-matching starts at the BODY brace (after the parentheses
 * balance), per the recorded house lesson about default parameters.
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

// The state-label table, taken from the real file rather than restated: it is what
// turns an item's state into the word the operator reads, and a stand-in here would
// let the two drift.
// BOUNDED ON THE NEXT DECLARATION, not on a distant one: slicing to
// `function _uxImRenderQueue(` used to be correct and stopped being so the moment a
// second table and the patch helpers were added between the two -- the recorded
// "a slice that runs to the next top-level declaration sweeps in unrelated code"
// trap, which here presented as a duplicate-declaration SyntaxError rather than as
// a silent over-run, because the sweep also re-declared what is extracted below.
const stateTable = APP.slice(
  APP.indexOf("const _UX_IM_STATE_LABEL = {"),
  APP.indexOf("const _UX_IM_STAGE_LABEL = {"),
);
assert(stateTable.indexOf("done:") !== -1, "the state-label table did not extract");

// The four stage-row labels (Q202 = a) and the chain's re-index cache, both read by
// _uxImRenderQueue's helpers. Sliced, not retyped, for the same reason as above.
const stageTable = APP.slice(
  APP.indexOf("const _UX_IM_STAGE_LABEL = {"),
  APP.indexOf("function _uxRowNode("),
);
assert(stageTable.indexOf("verify_stage:") !== -1, "the stage-label table did not extract");
const rxState = APP.slice(
  APP.indexOf("let _uxImRx = null, _uxImRxAt = 0;"),
  APP.indexOf("let _uxImRx = null, _uxImRxAt = 0;") + "let _uxImRx = null, _uxImRxAt = 0;".length,
);
assert(rxState.length > 10, "the chain's re-index cache declaration did not extract");

const src = [
  "function ooLtrIsolate(s){return String(s==null?'':s);} function ooLtrPct(s){return String(s==null?'':s);}",
    extract("function _uxVolPhase("),
  extract("function _uxImPhaseBits("),
  extract("function _uxImLive("),
  extract("function _uxImDur("),
  // B18 (R14): the queue row's elapsed time goes through the shared keyed, isolated
  // duration frames -- the real helpers, extracted.
  extract("function _uxDurIso("),
  extract("function _uxDurTf("),
  stateTable,
  stageTable,
  // The chain's own state, extracted rather than stubbed: _uxImRenderQueue reads
  // _uxImRx (the re-index job's last status) to fill stage 4, and a stand-in would
  // let this copy drift from the shipped declaration.
  rxState,
  extract("function _uxPatchRow("),
  extract("function _uxPruneRows("),
  extract("function _uxRowNode("),
  extract("function _uxImReindexBits("),
  extract("function _uxImStatements("),
  extract("function _uxImAnalyticsStatement("),
  extract("function _uxImStageLines("),
  extract("function _uxImNothingMerged("),
  // Row 837: what makes an item's outcome unknown (the statements and "nothing merged" read it).
  APP.slice(APP.indexOf("const _UX_IM_UNKNOWN_CAUSES"), APP.indexOf(";", APP.indexOf("const _UX_IM_UNKNOWN_CAUSES")) + 1),
  extract("function _uxImOutcomeUnknown("),
  // Row 553: the statements open with the library-change lines.
  extract("function _uxImLibraryLines("),
  extract("function ooLibraryChangeLibs("),
  extract("function _uxImRenderStatements("),
  extract("function _uxImRenderStages("),
  extract("function _uxImLeftOutHtml("),
  extract("function _uxImRenderQueue("),
  extract("function _uxImEndToast("),
  // Row 859: the advice an interrupted newsletters or large-data row reads.
  extract("function _uxImAgainSafeLine("),
  // The interrupted line the header shares with the fresh page (I9), and the two pieces
  // of chain state the renderer now writes -- declared here, not left to sloppy-mode
  // globals, so a typo in the shipped name fails this suite instead of passing it.
  extract("function _uxImInterruptedHtml("),
  // Row 832: the line beside it when a backup of the run may have been saved.
  extract("function _uxImLandingUnknownRunHtml("),
  "let _uxImLastStatus = null; let _uxImView = null;",
  extract("function _jobRow("),
  extract("function _fmtBytes("),
  // ...and _fmtBytes writes through the shared localised formatter (P8), the same trap.
  extract("function _sizeText("),
  // A queue row's error reads through the page's rendering of the server's sentence
  // (the 2026-09-26 leftovers, Y9): extracted with the tables it reads, the same trap.
  APP.slice(APP.indexOf("const _OO_SPACE_WHAT = {"), APP.indexOf("function ooServerText(")),
  extract("function ooServerText("),
  // _jobRow calls these two (PERF-09's rate line). Extracted rather than stubbed,
  // for the reason this whole harness exists: a stand-in would let the copy under
  // test drift from the shipped code. Adding a call to a function this suite
  // extracts in ISOLATION makes every such suite part of that change -- this one
  // went red on CI with "ReferenceError: _rateNote is not defined" the moment
  // _jobRow gained the call.
  extract("function _rateNote("),
  extract("function _fmtDur("),
  extract("function fmtNum("),
  // And the cause line S04-08's S5 added to the row (why a download is paused or
  // failed) -- the same trap, sprung again the day that call landed.
  extract("function _jobWhy("),
  // ...and a fourth (click-through B17, T5/T11): the whole-number percent and the keyed
  // label frame the row now draws through.
  extract("function _jobPct("),
  extract("function _jobLabel("),
  "function esc(s){return String(s==null?'':s).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));}",
  "function fmtDateTime(ms){return 'DATE';}",
  "function _isDownloadKind(k){return false;}",
  "function _dlKey(j){return j.id;}",
  // ...and a third time (M5): _jobRow reads the set of LOCAL job kinds, whose resume
  // needs no consent popup. The real statement, sliced to its own semicolon.
  (() => {
    const at = APP.indexOf("const _LOCAL_JOB_KINDS");
    assert(at !== -1, "could not find const _LOCAL_JOB_KINDS");
    return APP.slice(at, APP.indexOf(";", at) + 1);
  })(),
  "return { _uxImRenderQueue, _uxImEndToast, _uxImLive, _uxImPhaseBits, _uxVolPhase, _jobRow, _uxImInterruptedHtml, _uxImLandingUnknownRunHtml };",
].join("\n");

// A DOM small enough to be obviously faithful: the elements the renderer asks for,
// plus the handful of node operations the patch-in-place renderer uses (Q206 = a).
// `children`, `appendChild`, `remove`, `dataset` and get/setAttribute are the whole
// surface -- anything more would be a browser, and anything less would make the
// renderer unrunnable rather than testable.
function makeNode() {
  const attrs = {};
  const node = {
    innerHTML: "", style: {}, disabled: false, value: 0, max: 1,
    dataset: {}, children: [],
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    appendChild(c) { c._parent = node; node.children.push(c); return c; },
    remove() {
      const par = node._parent;
      if (par) par.children = par.children.filter((c) => c !== node);
    },
  };
  return node;
}
const dom = {};
function resetDom() {
  for (const id of ["ux-imp-queue", "ux-imp-queue-rows", "ux-imp-queue-note",
                    "ux-imp-stop", "ux-imp-run", "ux-imp-bar",
                    "ux-imp-stages", "ux-imp-statements"]) {
    dom[id] = makeNode();
  }
}
const document = { getElementById: (id) => dom[id] || null, createElement: () => makeNode() };

const mod = new Function("window", "document", src)({}, document);  // no OOI18N: t() is identity

// Q206 = a: rows are PATCHED IN PLACE now, so the host's own innerHTML stays empty
// and the content lives on its children. Reading the host directly would report an
// empty string for a correctly-rendered list -- a false negative that reads exactly
// like a broken renderer.
function childHtml(id) { return dom[id].children.map((c) => c.innerHTML).join(""); }

// The HEADER is patched the same way since I9 (2026-09-26): a "head" part that carries
// the elapsed seconds and changes every tick, and a "body" part that does not.
function render(st) { resetDom(); mod._uxImRenderQueue(st); return childHtml("ux-imp-queue-note"); }

const DONE_ITEM = { label: "backup-a", kind: "corpus", state: "done", elapsed_s: 6240, path: "/x" };
const RUNNING_ITEM = { label: "backup-a", kind: "corpus", state: "running", elapsed_s: 60, path: "/x" };
const TUNING = { phase: "tuning", own_the_machine: true, detail: "merging the search index after the import" };
const TUNING_LABEL = "Merging the search index";

// The field shape: one item, done; the search-index merge still running.
const TAIL_RUN = {
  state: "running", items: [DONE_ITEM], items_done: 1, items_total: 1,
  stages_done: 1, stages_total: 2, elapsed_s: 6960, collection_paused: true, live: TUNING,
};

// --------------------------------------------------------------------------- //
//  the defect: a run whose items are all done, still working
// --------------------------------------------------------------------------- //
test("the tail phase reaches the header when no item is in flight", () => {
  const note = render(TAIL_RUN);
  assert(note.indexOf(TUNING_LABEL) !== -1,
    "the header must NAME the phase that is still running — this is the reported defect");
});

test("the flat live dict is read at all (it has no sub-job to nest under)", () => {
  // Directly, so a regression in the reader is attributed to the reader rather than
  // reaching us through the renderer as a vague empty header.
  const flat = mod._uxImPhaseBits(TUNING, (s) => s);
  assert(flat.indexOf(TUNING_LABEL) !== -1, "a flat {phase} live must render its phase");
});

test("a nested sub-job live still renders (the shape that already worked)", () => {
  const nested = mod._uxImLive({ state: "running", progress: { phase: "merging" } }, (s) => s);
  assert(nested.indexOf("Merging") !== -1, "the mirrored sub-job shape must keep working");
});

// --------------------------------------------------------------------------- //
//  the bar: never full while the run is still working
// --------------------------------------------------------------------------- //
test("the run bar is short of full while the search index is still merging", () => {
  render(TAIL_RUN);
  const bar = dom["ux-imp-bar"];
  assert(bar.style.display === "", "the bar must be shown while the run is going");
  assert(bar.max > 0 && bar.value < bar.max,
    `the bar must not read full while a stage is left (got ${bar.value}/${bar.max})`);
});

test("the bar counts the stages the server published, inventing nothing", () => {
  render(TAIL_RUN);
  assert(dom["ux-imp-bar"].value === 1 && dom["ux-imp-bar"].max === 2,
    "value and max are the server's own stage counts");
});

test("an older server with no stage counts gets no bar rather than a wrong one", () => {
  const st = Object.assign({}, TAIL_RUN);
  delete st.stages_done; delete st.stages_total;
  render(st);
  assert(dom["ux-imp-bar"].style.display === "none",
    "falling back to the item count would restore the very 100% being corrected");
});

test("a finished run hides the bar rather than parking it at full", () => {
  render(Object.assign({}, TAIL_RUN, { state: "done", stages_done: 2, collection_paused: false }));
  assert(dom["ux-imp-bar"].style.display === "none", "no run, no run bar");
});

// --------------------------------------------------------------------------- //
//  the twins: neither a fabricated phase nor a duplicated one
// --------------------------------------------------------------------------- //
test("a finished run never claims a phase is still running", () => {
  const note = render(Object.assign({}, TAIL_RUN, { state: "done", collection_paused: false }));
  assert(note.indexOf(TUNING_LABEL) === -1,
    "a done run must not inherit the tail line from a stale live dict");
});

test("an item genuinely in flight keeps its phase in its own row, not the header", () => {
  resetDom();
  mod._uxImRenderQueue({
    state: "running", items: [RUNNING_ITEM], items_done: 0, items_total: 1,
    stages_done: 0, stages_total: 2, elapsed_s: 60, collection_paused: true,
    live: { state: "running", progress: { phase: "merging" } },
  });
  const note = childHtml("ux-imp-queue-note");
  const rows = childHtml("ux-imp-queue-rows");
  assert(note.indexOf("Merging") === -1, "the header must not duplicate a running item's phase");
  assert(rows.indexOf("Merging") !== -1, "the running item's own row still carries it");
});

test("a running run with no phase at all adds nothing", () => {
  const note = render(Object.assign({}, TAIL_RUN, { live: null }));
  assert(note.indexOf(TUNING_LABEL) === -1,
    "with no phase published there is nothing to claim — an empty live must stay silent");
});

// --------------------------------------------------------------------------- //
//  batch B1 (2026-09-26): the header, the rows, and what they must not say
// --------------------------------------------------------------------------- //
const STAGED_RUN = {
  state: "running", elapsed_s: 7, collection_paused: true, items_staged: 2,
  checkpoint: { k: 3 }, items_done: 2, items_total: 4, stages_done: 0, stages_total: 4,
  items: [
    { id: "0", label: "b1", kind: "corpus", state: "staged", stage: 2, stage_applicable: true },
    { id: "1", label: "b2", kind: "corpus", state: "staged", stage: 2, stage_applicable: true },
    { id: "2", label: "b3", kind: "corpus", state: "running", stage: 1, stage_applicable: true },
    { id: "3", label: "b4", kind: "corpus", state: "queued", stage_applicable: true },
  ],
};

test("I9: no status line in the header is the toast box", () => {
  // THE WALK: the staged line was `<span class="note">` -- 11 px padding, a shadow and a
  // slide-in -- so it overlapped "0/4 imported" and re-animated on every 1 s tick.
  const note = render(STAGED_RUN);
  assert(note.indexOf("Merged, not yet saved") !== -1, "the staged line is still said: " + note);
  assert(note.indexOf('class="note') === -1, "the toast class overlaps the line above: " + note);
});

test("I9: a tick that only moves the clock rewrites the clock and nothing else", () => {
  resetDom();
  mod._uxImRenderQueue(STAGED_RUN);
  const host = dom["ux-imp-queue-note"];
  const keys = host.children.map((c) => c.getAttribute("data-row-key"));
  assert(keys.join(",") === "head,body", "the header is two patched parts: " + keys);
  const body = host.children[1];
  let writes = 0;
  const kept = body.innerHTML;
  Object.defineProperty(body, "innerHTML", {
    get() { return kept; }, set(_v) { writes += 1; }, configurable: true,
  });
  mod._uxImRenderQueue(Object.assign({}, STAGED_RUN, { elapsed_s: 8 }));
  assert(writes === 0, "the staged line was rewritten (and its animation replayed) by a clock tick");
  assert(host.children[0].innerHTML.indexOf("\u20688\u00a0s\u2069") !== -1, "the clock itself did move");
});

test("I12: a backup's folder name is isolated from the surrounding text direction", () => {
  resetDom();
  mod._uxImRenderQueue(Object.assign({}, STAGED_RUN, {
    items: [{ id: "0", label: "202609261808_OpenOmniscience_Backup_2", kind: "corpus", state: "done" }],
  }));
  const rows = childHtml("ux-imp-queue-rows");
  assert(rows.indexOf("<bdi>202609261808_OpenOmniscience_Backup_2</bdi>") !== -1, rows);
});

test("Y2/Y9: a row's error is the dialog's inline error line, in the page's words", () => {
  // THE WALK: the per-item error rode the toast box (`.note` -- padding, shadow and a
  // slide-in) inside a dialog row, and a free-space refusal read in English in every
  // locale. It is the dialog's own error colour now, and the sentence is re-written.
  resetDom();
  mod._uxImRenderQueue(Object.assign({}, STAGED_RUN, {
    state: "done",
    items: [{ id: "0", label: "b1", kind: "corpus", state: "error",
              error: "Not enough free space for the restore: needs about 1.5 GB, only 200.0 MB free at /mnt/x. "
                + "Free up space or choose another location." }],  // row 1073: a restore is not pointed at the volume backup
  }));
  const rows = childHtml("ux-imp-queue-rows");
  assert(rows.indexOf('class="note') === -1, "the toast class in a dialog row: " + rows);
  assert(rows.indexOf("color:var(--err)") !== -1, "the error keeps its colour: " + rows);
  assert(rows.indexOf("Restore: not enough free space") !== -1, rows);
});

test("walk 2026-09-28: a wrong passphrase reads in the page's words, not the server's", () => {
  // The commonest failure there is arrived as English on the French, German and Arabic
  // pages alike. Both shapes the server sends -- bare, and prefixed by merge.py.
  for (const error of ["could not restore this backup: wrong passphrase or the file has been altered",
                       "wrong passphrase or the file has been altered"]) {
    resetDom();
    mod._uxImRenderQueue(Object.assign({}, STAGED_RUN, {
      state: "error", items: [{ id: "0", label: "b1", kind: "corpus", state: "error", error }],
    }));
    const rows = childHtml("ux-imp-queue-rows");
    assert(rows.indexOf("Could not open this backup: the passphrase is wrong, or its files have been altered.") !== -1, rows);
    assert(rows.indexOf("wrong passphrase or the file") === -1, "the server's sentence is still drawn: " + rows);
  }
});

test("I13: a long folder name may wrap rather than run out of a 375 px dialog", () => {
  resetDom();
  mod._uxImRenderQueue(STAGED_RUN);
  assert(childHtml("ux-imp-queue-rows").indexOf("overflow-wrap:anywhere") !== -1,
    childHtml("ux-imp-queue-rows"));
});

test("I14: a finished backup does not also read 'stage 2 of 4'", () => {
  resetDom();
  mod._uxImRenderQueue(Object.assign({}, STAGED_RUN, {
    state: "done",
    items: [
      { id: "0", label: "b1", kind: "corpus", state: "done", stage: 2, stage_applicable: true },
      { id: "1", label: "b2", kind: "corpus", state: "error", stage: 1, stage_applicable: true },
    ],
  }));
  const rows = childHtml("ux-imp-queue-rows");
  assert(rows.indexOf("stage ") === -1, "'Done · stage 2 of 4' says finished and half-way: " + rows);
});

test("I14: ...while a backup on its way, or waiting for its checkpoint, keeps its stage", () => {
  resetDom();
  mod._uxImRenderQueue(STAGED_RUN);
  const rows = dom["ux-imp-queue-rows"].children.map((c) => c.innerHTML);
  assert(rows[0].indexOf("stage 2 of 4") !== -1, "a staged backup waits in stage 2: " + rows[0]);
  assert(rows[2].indexOf("stage 1 of 4") !== -1, "a running backup is in stage 1: " + rows[2]);
  assert(rows[3].indexOf("stage ") === -1, "a queued backup has no stage yet: " + rows[3]);
});

// --------------------------------------------------------------------------- //
//  the task-manager row: counts are counts, bytes are bytes
// --------------------------------------------------------------------------- //
test("a counted job renders counts, not bytes", () => {
  const row = mod._jobRow(
    { id: "import-queue", kind: "import", label: "Finishing the import", state: "running",
      progress: { done: 1, total: 2, unit: "stages", percent: 50.0 }, actions: [] },
    {}, (s) => s);
  assert(row.indexOf("1 / 2 stages") !== -1, "the unit travelling with the numbers must be used");
  assert(row.indexOf(" B ") === -1 && row.indexOf(" B<") === -1,
    "a stage count is not a byte count");
  assert(row.indexOf("50%") !== -1, "the percentage is the server's own");
});

test("a byte job still renders bytes", () => {
  const row = mod._jobRow(
    { id: "dump:en", kind: "dump", label: "en dump", state: "running",
      progress: { done: 1048576, total: 4194304, unit: "bytes", percent: 25.0 }, actions: [] },
    {}, (s) => s);
  // Each size rides in its own bidi isolate since P8 (2026-09-26), with a no-break space
  // before its unit; strip the one and read the other as a space.
  assert(/1(\.0)? MB \/ 4(\.0)? MB/.test(row.replace(/[\u2068\u2069]/g, "").replace(/\u00a0/g, " ")), `bytes must keep their formatter (got ${row})`);
});

// CHANGED in click-through B19 (Q12). This test pinned "no unit = bytes" as the historic
// default. Since B17 every producer in src/api/jobs.py and src/jobs/background.py names
// its unit -- bytes included -- so the only rows that still reach this branch carry a
// number nobody named, and reading it as bytes is what drew "3 B / 12 B" on a count. A
// count that claims nothing is the honest default; the byte case above keeps its unit.
test("a job with no unit at all is a plain count, never bytes", () => {
  const row = mod._jobRow(
    { id: "x", kind: "dump", label: "x", state: "running",
      progress: { done: 3, total: 12, percent: 25.0 }, actions: [] },
    {}, (s) => s);
  assert(row.indexOf("3 / 12") !== -1, `an unnamed number is shown as the count it is (got ${row})`);
  assert(!/\bB\b|KB|MB/.test(row.replace(/[⁨⁩]/g, "")), `no byte unit is invented (got ${row})`);
});

// --------------------------------------------------------------------------- //
//  R360: what the pause is and is not, said where the person is looking
// --------------------------------------------------------------------------- //
const PAUSED_SENTENCE = "Background collection is paused for this whole import";
const OTHER_WORK = "Other background work is not paused";
const UNCONFIRMED = "It could not be confirmed that background collection had stopped";
const HOVER_START = "Paused: the collection loop, the Collect now button, the saving of Wikipedia updates, and the index and count builds and the AI language detection the app starts by itself (the builds start again after the import, the language detection with the next collection pass).";  // row 1110: the app's own builds pause too

test("R360: a running import says collection is paused AND that other work is not", () => {
  const note = render(Object.assign({}, TAIL_RUN, { collection_exit_unconfirmed: false }));
  assert(note.indexOf(PAUSED_SENTENCE) !== -1, "the claim is still made where nothing contradicts it: " + note);
  assert(note.indexOf(OTHER_WORK) !== -1, "the caveat is on the same visible line as the claim, never behind a toggle: " + note);
  assert(note.indexOf(UNCONFIRMED) === -1, "nothing was left unconfirmed: " + note);
});

test("R360: the long form rides on the line as its hover", () => {
  const note = render(TAIL_RUN);
  const at = note.indexOf('title="' + HOVER_START);
  assert(at !== -1, "the line carries the long form as its translated title: " + note);
  const title = note.slice(at, note.indexOf('"', at + 7));
  for (const word of ["Not paused:", "background jobs you started (the import first waits for them to finish)", "AI sweeps", "start-up upkeep", "(the Collection switch, the Start button, or switching the network back on) is not blocked", "Before it makes each copy", "up to 10 minutes", "settings, agenda and interface choices"]) {
    assert(title.indexOf(word) !== -1, "the hover names " + word + ": " + title);
  }
});

test("R360: ...and a restore that copied the library with a pass still running does not claim a pause", () => {
  const note = render(Object.assign({}, TAIL_RUN, { collection_exit_unconfirmed: true }));
  assert(note.indexOf(PAUSED_SENTENCE) === -1, "a restore found a pass still writing; the dialog must not claim a pause: " + note);
  assert(note.indexOf(UNCONFIRMED) !== -1, "it says instead that a pause could not be confirmed: " + note);
  assert(note.indexOf(OTHER_WORK) !== -1, "and still says other work is not paused: " + note);
});

test("R360: the unconfirmed statement outlives the run (the loss does)", () => {
  const note = render(Object.assign({}, TAIL_RUN, { state: "done", collection_paused: false, collection_exit_unconfirmed: true, live: null }));
  assert(note.indexOf(UNCONFIRMED) !== -1, "a finished run keeps saying it: " + note);
  assert(note.indexOf(OTHER_WORK) === -1, "but does not tell a finished run that work is still running: " + note);
});

test("R360: a finished, confirmed run says nothing about a pause", () => {
  const note = render(Object.assign({}, TAIL_RUN, { state: "done", collection_paused: false, live: null }));
  assert(note.indexOf(PAUSED_SENTENCE) === -1 && note.indexOf(UNCONFIRMED) === -1 && note.indexOf(OTHER_WORK) === -1,
    "nothing to say once the run is over and nothing was left unconfirmed: " + note);
});

const NOT_PAUSED_AT_ALL = "Background collection could not be paused for this import";
const WAITING = "Waiting for background collection to finish what it is writing";

test("R360: the dialog withdraws its pause during the item that found otherwise, not only after it", () => {
  // collection_exit_unconfirmed is true while the item is STILL RUNNING (live set, no summary): the loss is happening now.
  const note = render(Object.assign({}, TAIL_RUN, { state: "running", collection_exit_unconfirmed: true }));
  assert(note.indexOf(PAUSED_SENTENCE) === -1 && note.indexOf(UNCONFIRMED) !== -1 && note.indexOf(OTHER_WORK) !== -1, note);
});

test("R360: a pause that could not be established is said, with the caveat, where the risk is largest", () => {
  const note = render(Object.assign({}, TAIL_RUN, { collection_paused: false, collection_window_failed: true }));
  assert(note.indexOf(NOT_PAUSED_AT_ALL) !== -1, "the dialog says collection was not paused: " + note);
  assert(note.indexOf(PAUSED_SENTENCE) === -1, "and does not claim it was: " + note);
  assert(note.indexOf("can be lost") !== -1, "the caveat is on the same visible line: " + note);
  assert(note.indexOf('title="' + HOVER_START) !== -1, "the long form is its hover: " + note);
});

test("R360: a window failure said about a run that is over is not repeated", () => {
  const note = render(Object.assign({}, TAIL_RUN, { state: "done", collection_paused: false, collection_window_failed: true, live: null }));
  assert(note.indexOf(NOT_PAUSED_AT_ALL) === -1, "the run is over; there is nothing still running to warn about: " + note);
});

test("R360: the wait for a running pass is said while it happens, with the time spent and no promise of the rest", () => {
  const note = render(Object.assign({}, TAIL_RUN, { collection_exit_wait: { elapsed_s: 125, bound_s: 600, still: ["a collection pass or maintenance run"] } }));
  assert(note.indexOf(WAITING) !== -1, "the person is told what the stage is waiting for: " + note);
  assert(note.indexOf("up to 10 minutes") !== -1, "with the bound that applies: " + note);
  assert(/2\s*min\s*5\s*s/.test(note.slice(note.indexOf(WAITING))), "and the time spent so far: " + note);
  assert(!/left|remaining|ETA/i.test(note.slice(note.indexOf(WAITING))), "never an estimate of the time left: " + note);
  assert(note.indexOf(PAUSED_SENTENCE) === -1, "while the stage waits, the pause is not yet true and the dialog does not say it is: " + note);
  assert(note.indexOf(OTHER_WORK) !== -1, "the caveat about the rest of the background work stays on the line: " + note);
  assert(note.split(OTHER_WORK).length === 2, "and is said once, not once per line: " + note);
});

test("R360: a failed window with a wait beside it says the caveat once (inside the failure line), not twice", () => {
  const note = render(Object.assign({}, TAIL_RUN, { collection_window_failed: true, collection_paused: false,
    collection_exit_wait: { elapsed_s: 30, bound_s: 600, still: ["a collection pass or maintenance run"] } }));
  assert(note.indexOf(NOT_PAUSED_AT_ALL) !== -1 && note.indexOf(WAITING) !== -1, note);
  assert(note.indexOf(OTHER_WORK) === -1, "the failure line already carries the caveat; the waiting line must not repeat it: " + note);
  assert(note.indexOf(PAUSED_SENTENCE) === -1, note);
});

test("R360: a wait that ended, with the pass gone, goes back to the pause sentence", () => {
  const note = render(Object.assign({}, TAIL_RUN, { collection_exit_wait: null }));
  assert(note.indexOf(PAUSED_SENTENCE) !== -1 && note.indexOf(WAITING) === -1, note);
});

test("R360: nothing is said about waiting when no wait is in progress", () => {
  assert(render(TAIL_RUN).indexOf(WAITING) === -1);
  assert(render(Object.assign({}, TAIL_RUN, { collection_exit_wait: null })).indexOf(WAITING) === -1);
  assert(render(Object.assign({}, TAIL_RUN, { state: "done", collection_exit_wait: { elapsed_s: 5, bound_s: 600, still: [] } })).indexOf(WAITING) === -1,
    "a finished run is not waiting for anything");
});

test("Row 823: the hover says Wikipedia updates are paused now (row 819), and no longer lists them as not paused", () => {
  const note = render(TAIL_RUN);
  const at = note.indexOf('title="' + HOVER_START);
  assert(at !== -1, "the hover starts with what is paused, Wikipedia updates included: " + note);
  const title = note.slice(at, note.indexOf('"', at + 7));
  const notPaused = title.slice(title.indexOf("Not paused:"), title.indexOf(". ", title.indexOf("Not paused:")));
  assert(notPaused.length > 20 && notPaused.indexOf("Wikipedia") === -1, "Wikipedia is not in the not-paused list: " + notPaused);
  assert(title.indexOf("wait in a limited buffer and are saved after it") !== -1, "what happens to the changes meanwhile is said: " + title);
});

const SWAP_WAIT = "Waiting for another job to finish writing before the import is put in place. You can stop the import at any time.";

test("Row 823: while the swap waits for another job, the dialog says so with the time waited", () => {
  const note = render(Object.assign({}, TAIL_RUN, { swap_wait: { elapsed_s: 3725 } }));
  assert(note.indexOf(SWAP_WAIT) !== -1, "the person is told what the swap stage is waiting for: " + note);
  const tail = note.slice(note.indexOf(SWAP_WAIT) + SWAP_WAIT.length);
  assert(/^ · \u2068?1\s*h\s*2\s*min/.test(tail), "and the time waited so far, from the server's clock: " + tail.slice(0, 40));
  assert(!/left|remaining|ETA/i.test(tail.slice(0, 40)), "never an estimate of the time left: " + tail.slice(0, 40));
});

test("Row 823: no swap-wait sentence when the swap is not waiting, or the run is over", () => {
  assert(render(TAIL_RUN).indexOf(SWAP_WAIT) === -1, "an absent field says nothing");
  assert(render(Object.assign({}, TAIL_RUN, { swap_wait: null })).indexOf(SWAP_WAIT) === -1, "null says nothing");
  assert(render(Object.assign({}, TAIL_RUN, { state: "done", swap_wait: { elapsed_s: 9 } })).indexOf(SWAP_WAIT) === -1,
    "a finished run is not waiting for anything");
});

test("R360: an older server that sends no such field keeps the sentence", () => {
  const note = render(TAIL_RUN);
  assert(note.indexOf(PAUSED_SENTENCE) !== -1, "an absent field is not a contradiction: " + note);
});

// --------------------------------------------------------------------------- //
// Row 832 (DEC-2026-12-08-04): after a restart, an item that was still staged reads
// "interrupted" with cause "commit-not-recorded". Its row and the run's interrupted line
// say its save may or may not have landed; other items and runs keep their words.
const S832 = "Interrupted by a restart before the result was recorded: this import may or may not have been saved. Importing it again is safe; anything already in your corpus is skipped.";
const RESTARTED_RUN = {
  state: "interrupted", elapsed_s: 40, items_done: 1, items_total: 3, stages_done: 1, stages_total: 4,
  items: [
    { id: "0", label: "b1", kind: "corpus", state: "interrupted", discarded_cause: "commit-not-recorded", stage_applicable: true },
    { id: "1", label: "b2", kind: "corpus", state: "interrupted", stage_applicable: true },
    { id: "2", label: "b3", kind: "corpus", state: "error", error: "volume 3 failed its checksum", stage_applicable: true },
  ],
};

test("row 832: the undecided item's own row carries the sentence, the others do not", () => {
  resetDom();
  mod._uxImRenderQueue(RESTARTED_RUN);
  const rowHtml = dom["ux-imp-queue-rows"].children.map((c) => c.innerHTML);
  assert(rowHtml.length === 3, "three rows: " + rowHtml.length);
  assert(rowHtml[0].includes(S832), "the commit-not-recorded row says its save is unknown: " + rowHtml[0]);
  assert(!rowHtml[1].includes(S832), "a plain interrupted row is unchanged: " + rowHtml[1]);
  assert(!rowHtml[2].includes(S832) && rowHtml[2].includes("volume 3 failed its checksum"),
    "an error row keeps its error and gains nothing: " + rowHtml[2]);
});

test("row 832: the run's interrupted line adds the sentence once, only when an item is undecided", () => {
  const t = (s) => s;
  const note = render(RESTARTED_RUN);
  assert(note.split(S832).length === 2, "said exactly once in the header: " + note);
  assert(note.includes("start it again"), "the run's own line stays");
  const withIt = mod._uxImLandingUnknownRunHtml(t, RESTARTED_RUN);
  assert(withIt.includes(S832), "the helper says it: " + withIt);
  const without = mod._uxImLandingUnknownRunHtml(t, Object.assign({}, RESTARTED_RUN, { items: RESTARTED_RUN.items.slice(1) }));
  assert(without === "", "no undecided item, no sentence: " + without);
  assert(mod._uxImLandingUnknownRunHtml(t) === "", "no status at all, no sentence");
  assert(!mod._uxImInterruptedHtml(t).includes(S832), "the interrupted line itself is unchanged");
});

// Row 836: an item killed while running its OWN swap comes back with cause
// "app-stopped-before-commit-recorded" (import_queue._load_persisted) and reads the same
// sentence; a held item killed mid-merge carries no cause and keeps its plain words.
test("row 836: an item killed in its own swap path reads the same sentence; a held one does not", () => {
  resetDom();
  mod._uxImRenderQueue({
    state: "interrupted", elapsed_s: 40, items_done: 0, items_total: 2, stages_done: 0, stages_total: 4,
    items: [
      { id: "0", label: "b1", kind: "corpus", state: "interrupted", stage_applicable: true, commits_itself: false },
      { id: "1", label: "b2", kind: "corpus", state: "interrupted", discarded_cause: "app-stopped-before-commit-recorded",
        stage_applicable: true, commits_itself: true },
    ],
  });
  const rowHtml = dom["ux-imp-queue-rows"].children.map((c) => c.innerHTML);
  assert(!rowHtml[0].includes(S832), "a held item killed mid-merge keeps its words: " + rowHtml[0]);
  assert(rowHtml[1].includes(S832), "the committing item's row says its save is unknown: " + rowHtml[1]);
});

// Row 859: a newsletters import or a large-data copy the app stopped under reads "Interrupted" with no cause and no
// error. Its row adds what to do; a backup's row, and a row that ended another way, do not.
const S859 = "Importing it again is safe: what is already here is skipped, and nothing is overwritten.";
test("row 859: an interrupted newsletters or large-data row says importing it again is safe", () => {
  resetDom();
  mod._uxImRenderQueue({
    state: "interrupted", elapsed_s: 40, items_done: 0, items_total: 5, stages_done: 0, stages_total: 4,
    items: [
      { id: "0", label: "nl", kind: "newsletters", state: "interrupted", stage_applicable: false },
      { id: "1", label: "files", kind: "blobs", state: "interrupted", stage_applicable: false },
      { id: "2", label: "b1", kind: "corpus", state: "interrupted", stage_applicable: true },
      { id: "3", label: "b2", kind: "corpus", state: "interrupted", discarded_cause: "commit-not-recorded", stage_applicable: true },
      { id: "4", label: "nl2", kind: "newsletters", state: "cancelled", stage_applicable: false },
    ],
  });
  const rowHtml = dom["ux-imp-queue-rows"].children.map((c) => c.innerHTML);
  assert(rowHtml.length === 5, "five rows: " + rowHtml.length);
  for (const i of [0, 1]) {
    assert(rowHtml[i].split(S859).length === 2, "the advice, once, on its own row: " + rowHtml[i]);
    assert(rowHtml[i].includes("Interrupted") && !rowHtml[i].includes(S832), "under its state, without the unknown-save sentence: " + rowHtml[i]);
  }
  assert(!rowHtml[2].includes(S859), "a backup killed mid-merge keeps its words: " + rowHtml[2]);
  assert(!rowHtml[3].includes(S859) && rowHtml[3].includes(S832), "an undecided backup keeps its own sentence: " + rowHtml[3]);
  assert(!rowHtml[4].includes(S859), "a cancelled newsletters row gains nothing: " + rowHtml[4]);
});

// Row 1232: the header counts the backups the run left out at its start, and the closed-window toast never says complete.
test("row 1232: the header total counts the left-out backups", () => {
  const lo = [{ label: "b2", why: "wrong", reason: null }, { label: "b3", why: "wrong", reason: null }];
  const html = render({ state: "done", elapsed_s: 30, items_done: 1, items_total: 1, stages_done: 1, stages_total: 1,
    items: [DONE_ITEM], left_out: lo });
  assert(html.includes("1 of 3 backups imported"), "the two left out are in the total: " + html);
  assert(html.includes("b2") && html.includes("b3"), "and named: " + html);
  const clean = render({ state: "done", elapsed_s: 30, items_done: 1, items_total: 1, stages_done: 1, stages_total: 1,
    items: [DONE_ITEM] });
  assert(clean.includes("1 of 1 backups imported"), "none left out: the total is the items: " + clean);
});

test("row 1232: the closed-window end toast names a run that left backups out, never complete", () => {
  const t = (s) => s;
  const lo = [{ label: "b2", why: "wrong", reason: null }];
  const pick = (st, sm) => JSON.stringify(mod._uxImEndToast(st, sm, t));
  assert(pick({ state: "done", left_out: lo }, []) === JSON.stringify(["Import finished, some backups left out", "err"]), pick({ state: "done", left_out: lo }, []));
  assert(pick({ state: "done", left_out: [] }, []) === JSON.stringify(["Import complete.", undefined]), "none left out: complete");
  assert(pick({ state: "done", left_out: lo }, [{ incomplete: true }]).includes("Import incomplete"), "files left out still first (R778)");
  assert(pick({ state: "stopped", left_out: lo }, []).includes("Import stopped."), "a stop says stopped");
  assert(pick({ state: "error", left_out: lo }, []).includes("errors"), "an error says errors");
  assert(mod._uxImEndToast({ state: "running" }, [], t) === null, "a running run raises none");
});

console.log(`\n${passed} passed`);
