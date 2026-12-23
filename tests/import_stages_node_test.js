/**
 * Node test for the import lifecycle's PURE renderers (`S04-02`, Q201-Q206, Q222).
 *
 * WHY BEHAVIOURAL AND NOT A SOURCE GREP. Every claim below is of the form "this line
 * SAYS X" or "this row does NOT claim Y", and a substring assertion over app-backup.js
 * proves only that a token appears somewhere in the slice -- the recorded trap that
 * `read the field and throw it away` keeps every needle and changes the output. So the
 * functions are EXTRACTED FROM THE REAL module and EXECUTED; a re-typed copy would
 * pass while the shipped code was broken.
 *
 * THE NEGATIVE SPACE IS MOST OF IT. A stage with no counter must render indeterminate
 * rather than a percentage; an unread re-index status must say so rather than show 0;
 * a run that has not saved must not say the import files can be removed. Each of those
 * has its positive twin beside it, because an over-eager refusal invents an outage as
 * dishonestly as a fabricated number invents progress.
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
  // Start brace-matching at the BODY brace: scan forward until the PARENTHESES
  // balance, then take the next "{" (the recorded default-parameter trap).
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

// All THREE tables, from the item-state labels through the stage labels: a stage row in an
// ENDED state is labelled from _UX_IM_STATE_LABEL, so slicing only the stage table left the
// renderer reaching for a name that was not in the module.
const stageTable = APP.slice(
  APP.indexOf("const _UX_IM_STATE_LABEL = {"),
  APP.indexOf("function _uxRowNode("),
);
assert(stageTable.indexOf("verify_stage:") !== -1, "the stage-label table did not extract");
assert(stageTable.indexOf("_UX_IM_ENDED") !== -1, "the ended-state table did not extract");
assert(stageTable.indexOf("interrupted:") !== -1, "the item-state labels did not extract");

const src = [
  stageTable,
  extract("function _uxRowNode("),
  extract("function _uxPatchRow("),
  extract("function _uxPruneRows("),
  extract("function _uxVolPhase("),
  extract("function _uxImReindexBits("),
  // 2026-09-27 re-walk (B25, I-7): stage 4's dot reads the status its text reads.
  extract("function _uxImReindexDot("),
  extract("function _uxImStatements("),
  // 2026-09-28 walk: the analytics statement on its own (an ended run reuses it), and
  // the "nothing of this import reached the corpus" test stages 3 and 4 read.
  extract("function _uxImAnalyticsStatement("),
  extract("function _uxImStageLines("),
  extract("function _uxImNothingMerged("),
  // Row 837: what makes an item's outcome unknown (the statements and "nothing merged" read it).
  APP.slice(APP.indexOf("const _UX_IM_UNKNOWN_CAUSES"), APP.indexOf(";", APP.indexOf("const _UX_IM_UNKNOWN_CAUSES")) + 1),
  extract("function _uxImOutcomeUnknown("),
  // Row 553: the library-change lines go first in the rendered statements.
  extract("function _uxImLibraryLines("),
  extract("function ooLibraryChangeLibs("),
  extract("function _uxImRenderStatements("),
  extract("function _uxImRenderStages("),
  extract("function _uxImLastLineHtml("),
  extract("function _uxImCheckpointHtml("),
  extract("function _uxImHistoryHtml("),
  // 2026-09-26 (batch B1): the reopen's decision, the run summary behind the "Last
  // import" line, and the guarded start -- all pure, or pure but for the one `api`
  // call the stub below answers.
  extract("function _uxImStage4Owed("),
  extract("function _uxImFreshView("),
  extract("function _uxImRunSummary("),
  extract("function _uxImInterruptedHtml("),
  extract("function _uxImLeftOutHtml("),
  extract("function _uxImRenderFresh("),
  extract("async function _uxImStartGuarded("),
  // 2026-09-26 leftovers (B13): the re-index figures are written by the app's one number
  // writer (Y3), and the "Last import" line reads only FINISHED runs' reports (Y7).
  extract("function fmtNum("),
  extract("function _uxImFinishedReports("),
  // Row 837: the stage row's Unknown count is label: value, through the page's own frame.
  "function ooLabelText(label, value) { return String(label) + ': ' + String(value); }",
  extract("function _uxImLandingUnknownLine("),
  extract("function _uxImUnknownHover("),
  "let _uxImLastStatus = null; let _uxImView = null;",
  "let __api = null; function api(u, o) { return __api(u, o); }",
  "function __setApi(f) { __api = f; }",
  "function esc(s){return String(s==null?'':s).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));}",
  "function fmtDateTime(x){return 'DATE';}",
  "return { _uxImReindexBits, _uxImStatements, _uxImRenderStages, _uxImLastLineHtml,"
  + " _uxImCheckpointHtml, _uxImHistoryHtml, _uxPatchRow, _uxPruneRows,"
  + " _uxImStage4Owed, _uxImFreshView, _uxImRunSummary, _uxImRenderFresh,"
  + " _uxImStartGuarded, _uxImFinishedReports, _uxImAnalyticsStatement, _uxImRenderStatements, __setApi, view: () => _uxImView };",
].join("\n");

function makeNode() {
  const attrs = {};
  const node = {
    innerHTML: "", dataset: {}, children: [], style: {},
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    appendChild(c) { c._parent = node; node.children.push(c); return c; },
    remove() { const p = node._parent; if (p) p.children = p.children.filter((c) => c !== node); },
  };
  return node;
}
const dom = {};
function resetDom() {
  for (const id of ["ux-imp-stages", "ux-imp-statements", "ux-imp-queue",
                    "ux-imp-queue-note", "ux-imp-queue-rows"]) dom[id] = makeNode();
}
const document = { getElementById: (id) => dom[id] || null, createElement: () => makeNode() };
const mod = new Function("window", "document", src)({}, document);

const t = (s) => s;
const tf = (s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
const html = (id) => dom[id].children.map((c) => c.innerHTML).join("\n");
// The row's visible TEXT. A numeric assertion over raw markup is a non-unique needle
// by construction -- the state dot carries `border-radius:50%`, so "this row shows no
// percentage" matched the dot and failed against correct code on its first run.
const text = (id) => html(id).replace(/<[^>]*>/g, " ");

// ── stage 4's line: three states that must not collapse ──────────────────────
test("an unread re-index status says so and never shows a zero", () => {
  const out = mod._uxImReindexBits(null, t, tf);
  assert(out.indexOf("could not be read") !== -1, "an unread status must say so");
  assert(!/\b0\b/.test(out), "it must not print a count it does not have: " + out);
});

test("an unreadable BACKLOG is distinguished from an unread job", () => {
  const out = mod._uxImReindexBits({ state: "idle", backlog: { available: false } }, t, tf);
  assert(out.indexOf("backlog could not be read") !== -1, out);
});

test("a measured empty backlog says complete", () => {
  const out = mod._uxImReindexBits(
    { state: "idle", backlog: { available: true, articles_pending: 0 } }, t, tf);
  assert(out.indexOf("complete") !== -1, out);
  assert(out.indexOf("could not") === -1, "a measured zero must not read as unread");
});

test("a pending backlog states the real figure", () => {
  const out = mod._uxImReindexBits(
    { state: "idle", backlog: { available: true, articles_pending: 12340 } }, t, tf);
  assert(/12[ ,\u202f\u00a0]?340/.test(out), out);
});

test("a running drain reports the job's own measured progress", () => {
  const out = mod._uxImReindexBits(
    { state: "running", done: 40, total: 100, backlog: { available: true, articles_pending: 60 } },
    t, tf);
  assert(out.indexOf("resuming re-index") !== -1, out);
  assert(out.indexOf("40") !== -1 && out.indexOf("100") !== -1, out);
});

test("a running drain with no total says it is resuming and invents no numerator", () => {
  const out = mod._uxImReindexBits({ state: "running", done: 0, total: 0 }, t, tf);
  assert(out.indexOf("resuming re-index") !== -1, out);
  assert(out.indexOf(" of ") === -1, "no denominator exists, so none may be drawn: " + out);
});

// R824 (row 405): the three counts per stage, from the backlog's own stamps.
test("a pending backlog adds carried, extracted here and awaiting per stage", () => {
  const bk = { available: true, articles_pending: 7, stages: {
    kw: { carried: 90, extracted_here: 3, awaiting: 0 },
    www: { carried: 0, extracted_here: 86, awaiting: 7 } } };
  const out = mod._uxImAnalyticsStatement({ state: "idle" }, { state: "idle", backlog: bk }, t, tf);
  assert(out.length === 3, JSON.stringify(out));
  assert(out[1].text.indexOf("Keywords and dates, articles reused from the backup: 90;") === 0 && out[1].ok === true, out[1].text);
  assert(out[2].text.indexOf("extracted on this computer: 86; still to extract: 7")  !== -1 && out[2].ok === false, out[2].text);
});

test("stamps older than the record are counted apart, never as extracted here", () => {
  const bk = { available: true, articles_pending: 5, stages: {
    kw: { carried: 0, extracted_here: 0, not_recorded: 40, awaiting: 0 } } };
  const out = mod._uxImAnalyticsStatement({ state: "idle" }, { state: "idle", backlog: bk }, t, tf);
  const joined = out.map((l) => l.text).join(" | ");
  assert(joined.indexOf("extracted on this computer: 0;") !== -1, joined);
  assert(joined.indexOf("40 more articles were extracted before this version began recording")  !== -1, joined);
});

test("a backlog without stage counts draws no stage line, never zeros", () => {
  const out = mod._uxImAnalyticsStatement({ state: "idle" }, { state: "idle", backlog: { available: true, articles_pending: 4 } }, t, tf);
  assert(out.length === 1, JSON.stringify(out));
});

// ── the three statements (Q203) ──────────────────────────────────────────────
const RX_CLEAN = { state: "idle", backlog: { available: true, articles_pending: 0 } };
const RX_PENDING = { state: "idle", backlog: { available: true, articles_pending: 900 } };

test("nothing saved yet: the files must be kept and closing costs work", () => {
  const out = mod._uxImStatements({ items: [{ kind: "corpus", state: "staged" }] }, RX_CLEAN, t, tf);
  assert(out[0].ok === false && out[0].text.indexOf("Keep the import files") === 0, out[0].text);
  assert(out[1].ok === false && out[1].text.indexOf("Closing the app now") === 0, out[1].text);
});

test("every item saved: the files can go and the app can be closed", () => {
  const out = mod._uxImStatements({ items: [{ kind: "corpus", state: "done" }] }, RX_CLEAN, t, tf);
  assert(out[0].ok === true && out[0].text.indexOf("can be removed") !== -1, out[0].text);
  assert(out[1].ok === true && out[1].text.indexOf("Safe to close") === 0, out[1].text);
  assert(out[1].text.indexOf("re-index") !== -1, "it must say what resumes: " + out[1].text);
});

test("ONE unsaved item is enough to withhold both statements", () => {
  const out = mod._uxImStatements(
    { items: [{ kind: "corpus", state: "done" }, { kind: "corpus", state: "staged" }] },
    RX_CLEAN, t, tf);
  assert(out[0].ok === false && out[1].ok === false, "a group is saved or it is not");
});

test("a still-running blobs item withholds both safety statements", () => {
  // THE ADVERSARIAL FINDING, 2026-09-16. _uxImScan pre-checks every box, so a real
  // folder yields corpus + blobs + newsletters from ONE click, all pointing at the same
  // source. The corpus restore finishes first (seconds); the blobs copy can run for
  // hours. Filtering the statements to the restore kinds announced "the import files can
  // be removed" while that copy was still reading the folder it names.
  const out = mod._uxImStatements(
    { items: [{ kind: "corpus", state: "done" }, { kind: "blobs", state: "running" }] },
    RX_CLEAN, t, tf);
  assert(out[0].ok === false, "the folder is still being read: " + out[0].text);
  assert(out[1].ok === false, "closing now would abandon the copy: " + out[1].text);
});

test("a FAILED blobs item also withholds them -- in the other direction", () => {
  // Not merely "nothing is running": the folder still holds something that never
  // arrived, so "everything they carried is in your corpus" is false either way.
  const out = mod._uxImStatements(
    { items: [{ kind: "corpus", state: "done" }, { kind: "blobs", state: "error" }] },
    RX_CLEAN, t, tf);
  assert(out[0].ok === false, out[0].text);
});

test("a whole run that succeeded does make both statements", () => {
  const out = mod._uxImStatements(
    { items: [{ kind: "corpus", state: "done" }, { kind: "blobs", state: "done" },
              { kind: "newsletters", state: "skipped" }] },
    RX_CLEAN, t, tf);
  assert(out[0].ok === true && out[1].ok === true, "nothing is left to wait for");
});

test("a blobs-only run does not claim its corpus is saved", () => {
  const out = mod._uxImStatements({ items: [{ kind: "blobs", state: "done" }] }, RX_CLEAN, t, tf);
  assert(out[0].ok === false, "there is no corpus import here to have saved");
});

test("analytics: pending, complete and unreadable are three different sentences", () => {
  const pending = mod._uxImStatements({ items: [{ kind: "corpus", state: "done" }] }, RX_PENDING, t, tf)[2];
  const done = mod._uxImStatements({ items: [{ kind: "corpus", state: "done" }] }, RX_CLEAN, t, tf)[2];
  const unread = mod._uxImStatements({ items: [{ kind: "corpus", state: "done" }] }, null, t, tf)[2];
  assert(pending.ok === false && pending.text.indexOf("900") !== -1, pending.text);
  assert(pending.text.indexOf("no keywords") !== -1, "the consequence is the point: " + pending.text);
  assert(done.ok === true && done.text.indexOf("complete") !== -1, done.text);
  assert(unread.ok === false && unread.text.indexOf("could not be read") !== -1, unread.text);
  assert(unread.text !== done.text && unread.text !== pending.text, "three states, three sentences");
});

// ── the four stage rows (Q202) ───────────────────────────────────────────────
const STAGES = [
  { n: 1, key: "verify_stage", state: "done", done: 2, total: 2, failed: 0, measured: true },
  { n: 2, key: "merge_swap", state: "running", done: 1, total: 2, failed: 0, measured: true,
    phase: "merging", phase_stage_is_exact: true },
  { n: 3, key: "search_index", state: "pending", done: 0, total: 1, measured: false,
    reason: "SQLite publishes no progress" },
  { n: 4, key: "reindex", state: "external", measured: false, reads: "/x" },
];

test("all four rows render, in order, each named", () => {
  resetDom();
  mod._uxImRenderStages({ stages: STAGES }, RX_CLEAN, t, tf);
  const rows = dom["ux-imp-stages"].children;
  assert(rows.length === 4, "expected four rows, got " + rows.length);
  assert(rows.map((r) => r.getAttribute("data-row-key")).join(",")
         === "verify_stage,merge_swap,search_index,reindex", "row order");
  const body = html("ux-imp-stages");
  for (const label of ["Check the backup", "Merge it into your corpus",
                       "Merge the search index", "Re-index the imported"]) {
    assert(body.indexOf(label) !== -1, "missing row label: " + label);
  }
});

test("a measured row shows its real fraction", () => {
  resetDom();
  mod._uxImRenderStages({ stages: STAGES }, RX_CLEAN, t, tf);
  assert(html("ux-imp-stages").indexOf("1 of 2 backups") !== -1, html("ux-imp-stages"));
});

test("the search-index row draws NO number at all", () => {
  resetDom();
  mod._uxImRenderStages({ stages: [STAGES[2]] }, RX_CLEAN, t, tf);
  const out = text("ux-imp-stages");
  assert(out.indexOf("3.") !== -1, "the row is drawn: " + out);
  assert(!/\d+ of \d+/.test(out), "an unmeasured stage must not show a fraction: " + out);
  assert(!/\d+\s*%/.test(out), "nor a percentage: " + out);
});

test("stage 4 links the task manager (Q204)", () => {
  resetDom();
  mod._uxImRenderStages({ stages: [STAGES[3]] }, RX_CLEAN, t, tf);
  assert(html("ux-imp-stages").indexOf("openTaskManager()") !== -1, html("ux-imp-stages"));
});

test("an older server with no stages gets NO rows rather than four empty ones", () => {
  resetDom();
  mod._uxImRenderStages({}, RX_CLEAN, t, tf);
  assert(dom["ux-imp-stages"].children.length === 0);
  assert(dom["ux-imp-stages"].innerHTML === "");
});

test("a failed count is shown beside the fraction, never folded into it", () => {
  resetDom();
  mod._uxImRenderStages({ stages: [{ ...STAGES[0], done: 1, total: 3, failed: 2 }] }, RX_CLEAN, t, tf);
  const out = html("ux-imp-stages");
  assert(out.indexOf("1 of 3 backups") !== -1, out);
  assert(out.indexOf("2 failed") !== -1, out);
});

// ── Q206: patched in place, and the no-write property ────────────────────────
test("row 837: an unknown count is shown apart from the failed one, and not at zero", () => {
  resetDom();
  mod._uxImRenderStages({ stages: [{ ...STAGES[0], done: 1, total: 4, failed: 1, unknown: 2 }] }, RX_CLEAN, t, tf);
  const out = text("ux-imp-stages");
  assert(out.indexOf("1 of 4 backups") !== -1 && out.indexOf("1 failed") !== -1 && out.indexOf("Unknown: 2") !== -1, out);
  // Its hover is the approved row-832 sentence, unchanged.
  assert(/title="Interrupted by a restart before the result was recorded: this import may or may not have been saved\. Importing it again is safe; anything already in your corpus is skipped\.">Unknown: 2</.test(html("ux-imp-stages")), html("ux-imp-stages"));
  resetDom();
  mod._uxImRenderStages({ stages: [{ ...STAGES[0], done: 1, total: 3, failed: 2, unknown: 0 }] }, RX_CLEAN, t, tf);
  assert(text("ux-imp-stages").indexOf("Unknown") === -1, "no Unknown at zero");
});

test("an unchanged row is not rewritten at all", () => {
  const host = makeNode();
  const el = mod._uxPatchRow(host, "k", "sig-1", "<b>one</b>");
  let writes = 0;
  Object.defineProperty(el, "innerHTML", {
    get() { return "<b>one</b>"; }, set(_v) { writes += 1; }, configurable: true,
  });
  mod._uxPatchRow(host, "k", "sig-1", "<b>one</b>");
  assert(writes === 0, "an identical signature must not touch the DOM");
  mod._uxPatchRow(host, "k", "sig-2", "<b>two</b>");
  assert(writes === 1, "a changed signature must write exactly once");
  assert(host.children.length === 1, "patching must not append a second node");
});

test("a row that leaves the list is pruned, and the others survive", () => {
  const host = makeNode();
  mod._uxPatchRow(host, "a", "1", "A");
  mod._uxPatchRow(host, "b", "1", "B");
  mod._uxPruneRows(host, ["a"]);
  assert(host.children.length === 1 && host.children[0].getAttribute("data-row-key") === "a");
});

// ── Q201: the quiet line ─────────────────────────────────────────────────────
test("the last-import line states the count and links the report", () => {
  const out = mod._uxImLastLineHtml(
    { filename: "restore-x.json", created_at: "2026-09-12T10:45:00Z", articles: 12340,
      articles_basis: "merged", outcome: "ok" }, t, tf);
  assert(out.indexOf("Last import") !== -1, out);
  // Grouped by fmtNum (U+202F), never the browser's locale (the 2026-09-27 leftovers, W18).
  assert(out.indexOf("12 340 articles") !== -1 && out.indexOf("12,340") === -1, out);
  assert(out.indexOf("import-reports/restore-x.json") !== -1, out);
  assert(out.indexOf("did not complete") === -1, "a clean run must not be labelled: " + out);
});

test("R729: newly followed pages and owed living sources are stated on the line", () => {
  const out = mod._uxImLastLineHtml(
    { filename: "r.json", created_at: "x", outcome: "ok", newly_followed: 4, lanes_owed: 1 }, t, tf);
  assert(out.indexOf("4 pages newly followed") !== -1, out);
  assert(out.indexOf("Living sources not merged yet") !== -1, out);
  assert(out.indexOf("Import this backup again") !== -1, "the hover says what to do: " + out);
  const clean = mod._uxImLastLineHtml({ filename: "r.json", created_at: "x", outcome: "ok" }, t, tf);
  assert(clean.indexOf("Living sources") === -1 && clean.indexOf("newly followed") === -1, clean);
});

test("a report with no article figure prints no number", () => {
  const out = mod._uxImLastLineHtml(
    { filename: "r.json", created_at: "2026-09-12T10:45:00Z", outcome: "unknown" }, t, tf);
  assert(!/\d+ articles/.test(out), "an absent figure must not become 0: " + out);
  assert(out.indexOf("did not complete") !== -1, "an unknown outcome is labelled: " + out);
});

test("an aborted run's figure is labelled PLANNED, never merged", () => {
  const out = mod._uxImLastLineHtml(
    { filename: "r.json", created_at: "x", articles: 686896, articles_basis: "planned",
      outcome: "killed" }, t, tf);
  assert(out.indexOf("planned") !== -1, out);
});

test("no report at all renders nothing", () => {
  assert(mod._uxImLastLineHtml(null, t, tf) === "");
  assert(mod._uxImLastLineHtml({}, t, tf) === "");
});

// ── Q216: the checkpoint sentence ────────────────────────────────────────────
test("K = 3 states what a stop before a save costs", () => {
  const out = mod._uxImCheckpointHtml(3, t, tf);
  assert(out.indexOf("every 3 backups") !== -1, out);
  assert(out.indexOf("nothing is durable") !== -1, "the cost is the point: " + out);
});

test("K = 1 promises nothing about losing work", () => {
  const out = mod._uxImCheckpointHtml(1, t, tf);
  assert(out.indexOf("as soon as it finishes") !== -1, out);
  assert(out.indexOf("nothing is durable") === -1, "at K=1 there is nothing to warn about: " + out);
});

test("an unread K makes no claim at all", () => {
  for (const bad of [null, undefined, 0, -1, "x"]) {
    assert(mod._uxImCheckpointHtml(bad, t, tf) === "", "K=" + bad);
  }
});

// ── Q222: the history list ───────────────────────────────────────────────────
test("an empty history is an honest empty state, not a blank", () => {
  const out = mod._uxImHistoryHtml([], t, tf);
  assert(out.indexOf("No imports recorded yet") !== -1, out);
});

test("a history row names its outcome and labels a planned figure", () => {
  const out = mod._uxImHistoryHtml([
    { filename: "a.json", created_at: "x", kind: "restore", articles: 10, articles_basis: "merged", outcome: "ok" },
    { filename: "b.json", created_at: "y", kind: "restore", articles: 99, articles_basis: "planned", outcome: "killed" },
    { filename: "c.json", created_at: "z", kind: "restore", outcome: "unknown" },
  ], t, tf);
  assert(out.indexOf("10 articles") !== -1, out);
  assert(out.indexOf("99 articles planned") !== -1, out);
  assert(out.indexOf("article count not recorded") !== -1, "an absent count says so: " + out);
  assert(out.indexOf("killed") !== -1 && out.indexOf("unknown") !== -1, out);
  assert(out.indexOf("import-reports/b.json") !== -1, out);
});


test("a stage row on an ENDED run says which ending, never just a grey pending", () => {
  // The backend distinguishes "two still to come" from "the app died after two"; the
  // renderer drew both grey with the same text, so the distinction existed and could not
  // be seen. The four words come from _UX_IM_STATE_LABEL, already shipped x12.
  const ended = { n: 1, key: "verify_stage", state: "interrupted", done: 2, total: 4,
                  failed: 2, measured: true, unit: "backups" };
  resetDom();
  mod._uxImRenderStages({ stages: [ended] }, RX_CLEAN, t, tf);
  const got = html("ux-imp-stages");
  assert(got.indexOf("Interrupted") !== -1, "the ending is not named: " + got);
  // The DOT, not any red on the row: since I9 (2026-09-26) the "2 failed" count is red
  // TEXT rather than the toast box, so a bare "var(--err)" needle also matches a pending
  // row that merely reports failures -- a non-unique needle, the recorded trap.
  assert(got.indexOf("background:var(--err)") !== -1, "an interrupted run is drawn as if pending");
  // ...and the real progress is still there beside it, never replaced by the ending.
  assert(text("ux-imp-stages").indexOf("2 of 4") !== -1, got);

  resetDom();
  mod._uxImRenderStages({ stages: [{ ...ended, state: "pending" }] }, RX_CLEAN, t, tf);
  const live = html("ux-imp-stages");
  assert(live.indexOf("Interrupted") === -1, "a live run must not claim an ending");
  assert(live.indexOf("background:var(--err)") === -1, "a live run is not an error");
});

// ── I2 (2026-09-26): analytics are complete AFTER stage 4, never at the start ─
const RUN_START = { state: "running",
                    items: [{ kind: "corpus", state: "running" }, { kind: "corpus", state: "queued" }] };

test("I2: a run in flight never says analytics are complete", () => {
  // THE WALK: "✓ Analytics are complete — every imported article is indexed" at
  // "0/4 imported". An empty backlog then is a fact about the corpus BEFORE the import.
  const s = mod._uxImStatements(RUN_START, RX_CLEAN, t, tf)[2];
  assert(s.ok === false, "a check mark at 0 of 4 imported: " + s.text);
  assert(s.text.indexOf("once the re-index (stage 4) finishes") !== -1, s.text);
});

test("I2: row 4 of a run in flight reads 'not started', not 'complete'", () => {
  assert(mod._uxImReindexBits(RX_CLEAN, t, tf, RUN_START) === "not started",
    mod._uxImReindexBits(RX_CLEAN, t, tf, RUN_START));
  resetDom();
  mod._uxImRenderStages({ ...RUN_START, stages: [STAGES[3]] }, RX_CLEAN, t, tf);
  const out = text("ux-imp-stages");
  assert(out.indexOf("not started") !== -1 && out.indexOf("complete") === -1, out);
});

test("I2: a drain still running holds the statement back even at a zero backlog", () => {
  const s = mod._uxImStatements({ state: "done", items: [{ kind: "corpus", state: "done" }] },
    { state: "running", done: 4800, total: 4800, backlog: { available: true, articles_pending: 0 } },
    t, tf)[2];
  assert(s.ok === false, "stage 4 is still going: " + s.text);
});

test("I2: ...and the finished run's measured zero still says complete (the twin)", () => {
  const st = { state: "done", items: [{ kind: "corpus", state: "done" }] };
  assert(mod._uxImStatements(st, RX_CLEAN, t, tf)[2].ok === true, "an over-eager refusal invents an outage");
  assert(mod._uxImReindexBits(RX_CLEAN, t, tf, st) === "complete");
});

// ── I1 / I3 (2026-09-26): what a REOPEN shows (R1 fresh page; Q204/Q205 stage 4) ─
const DONE_RUN = { state: "done", items: [{ kind: "corpus", state: "done" }],
                   stages: STAGES.map((s) => ({ ...s, state: "done" })) };
const RX_DRAINING = { state: "running", done: 1200, total: 4800,
                      backlog: { available: true, articles_pending: 3600 } };

test("I3: a finished run with nothing owed reopens onto a fresh page", () => {
  const v = mod._uxImFreshView(DONE_RUN, RX_CLEAN);
  assert(!v.full && !v.interrupted && !v.stage4, JSON.stringify(v));
  resetDom();
  mod._uxPatchRow(dom["ux-imp-queue-rows"], "old", "x", "a row the last opening drew");
  mod._uxImRenderFresh(DONE_RUN, RX_CLEAN, t, tf);
  assert(dom["ux-imp-queue"].style.display === "none", "the run box is not shown at all");
  assert(dom["ux-imp-queue-rows"].children.length === 0, "the previous run's rows are gone");
  assert(dom["ux-imp-stages"].children.length === 0, "no stage rows");
  assert(dom["ux-imp-statements"].innerHTML === "", "no statements");
  assert(mod.view() === "fresh", "the view says which page it is");
});

test("I1/I3: a stage 4 still owed stands alone beside the quiet line, and says so", () => {
  for (const rx of [RX_PENDING, RX_DRAINING]) {
    const v = mod._uxImFreshView(DONE_RUN, rx);
    assert(!v.full && v.stage4 && !v.interrupted, JSON.stringify(v));
    resetDom();
    mod._uxImRenderFresh(DONE_RUN, rx, t, tf);
    assert(dom["ux-imp-queue"].style.display === "", "the stage-4 row is shown");
    const keys = dom["ux-imp-stages"].children.map((c) => c.getAttribute("data-row-key"));
    assert(keys.join(",") === "reindex", "stage 4 ALONE, never the whole run again: " + keys);
    const stm = dom["ux-imp-statements"].innerHTML;
    assert((stm.match(/<div>/g) || []).length === 1, "only the analytics statement: " + stm);
    assert(stm.indexOf("Safe to close") === -1, stm);
    assert(dom["ux-imp-queue-rows"].children.length === 0, "no per-backup rows");
  }
  resetDom();
  mod._uxImRenderFresh(DONE_RUN, RX_DRAINING, t, tf);
  assert(text("ux-imp-stages").indexOf("resuming re-index") !== -1, text("ux-imp-stages"));
});

test("I3: an interrupted run keeps its one red line on the fresh page", () => {
  const st = { state: "interrupted", items: [{ kind: "corpus", state: "interrupted" }] };
  const v = mod._uxImFreshView(st, RX_CLEAN);
  assert(v.interrupted && !v.full && !v.stage4, JSON.stringify(v));
  resetDom();
  mod._uxImRenderFresh(st, RX_CLEAN, t, tf);
  assert(html("ux-imp-queue-note").indexOf("start it again") !== -1, html("ux-imp-queue-note"));
  assert(html("ux-imp-queue-note").indexOf('class="note') === -1, "coloured text, not the toast box");
});

test("row 1231: a finished run that left backups out names them again on a reopen", () => {
  const st = { state: "done", items: [{ kind: "corpus", state: "done" }],
               left_out: [{ label: "B2", why: "wrong", reason: null }, { label: "B3", why: "unchecked", reason: "this backup has no signature" }] };
  const v = mod._uxImFreshView(st, RX_CLEAN);
  assert(v.leftOut && !v.full && !v.interrupted && !v.stage4, JSON.stringify(v));
  resetDom();
  mod._uxImRenderFresh(st, RX_CLEAN, t, tf);
  assert(dom["ux-imp-queue"].style.display === "", "the box is shown for them");
  const note = html("ux-imp-queue-note");
  assert(note.indexOf("B2") !== -1 && note.indexOf("B3") !== -1 && note.indexOf("Left out of this import") !== -1, note);
  assert(dom["ux-imp-queue-rows"].children.length === 0, "no per-backup rows");
  assert(!mod._uxImFreshView(DONE_RUN, RX_CLEAN).leftOut, "none left out, nothing drawn");
});

test("I1/I3: a running run is the full view, and nothing at all is not a run", () => {
  assert(mod._uxImFreshView(RUN_START, RX_CLEAN).full === true);
  const none = mod._uxImFreshView({ state: "idle", items: [] }, RX_PENDING);
  assert(!none.full && !none.interrupted && !none.stage4, "no run, no stage 4 to show");
});

test("I1: stage 4 is owed while draining or with a measured backlog; unknown is not owed", () => {
  assert(mod._uxImStage4Owed(RX_DRAINING) === true);
  assert(mod._uxImStage4Owed({ state: "paused" }) === true);
  assert(mod._uxImStage4Owed(RX_PENDING) === true);
  assert(mod._uxImStage4Owed(RX_CLEAN) === false);
  assert(mod._uxImStage4Owed(null) === false);
  assert(mod._uxImStage4Owed({ state: "idle", backlog: { available: false } }) === false);
});

// ── I7 (2026-09-26): the "Last import" line is the RUN, not its last backup ───
const rep = (over) => ({ filename: "restore-x.json", created_at: "2026-09-26T18:11:00Z",
                         articles: 1200, articles_basis: "merged", outcome: "ok", run_id: "r1", ...over });

test("I7: the newest run's reports are summed into ONE import", () => {
  const s = mod._uxImRunSummary([
    rep({ filename: "restore-4.json" }), rep({ filename: "restore-3.json" }),
    rep({ filename: "restore-2.json" }), rep({ filename: "restore-1.json" }),
    rep({ filename: "restore-old.json", run_id: "r0", articles: 99 }),
  ]);
  assert(s.articles === 4800, "four 1,200-article backups are one 4,800-article import: " + s.articles);
  assert(s.filename === "restore-4.json", "the link stays the newest report");
  const line = mod._uxImLastLineHtml(s, t, tf);
  assert(line.indexOf("4 800 articles") !== -1 && !/1[, ]?200 articles/.test(line), line);
});

test("I7: a member with no figure, or only a PLANNED one, makes the total unknown", () => {
  const a = mod._uxImRunSummary([rep({}), rep({ articles: null })]);
  assert(a.articles === null, "a part is not the whole: " + a.articles);
  const b = mod._uxImRunSummary([rep({}), rep({ articles_basis: "planned", outcome: "killed" })]);
  assert(b.articles === null && b.outcome === "killed", JSON.stringify(b));
  assert(mod._uxImLastLineHtml(b, t, tf).indexOf("did not complete") !== -1);
});

test("I7: an older report with no run id is quoted exactly as before", () => {
  const old = rep({ run_id: undefined, articles: 933 });
  assert(mod._uxImRunSummary([old, rep({})]) === old, "no run id, no grouping");
  assert(mod._uxImRunSummary([]) === null);
});

test("I7/I12: the history names each backup, isolated for right-to-left pages", () => {
  const out = mod._uxImHistoryHtml([rep({ label: "202609261808_OpenOmniscience_Backup_2", kind: "restore" })], t, tf);
  assert(out.indexOf("<bdi") !== -1 && out.indexOf("202609261808_OpenOmniscience_Backup_2") !== -1, out);
});

// ── The 2026-09-26 click-through's leftovers (batch B13) ──
test("Y3: the resuming re-index writes its counts with the app's one number writer", () => {
  const out = mod._uxImReindexBits(
    { state: "running", done: 1200, total: 4800, backlog: { available: true, articles_pending: 3600 } }, t, tf);
  // fmtNum groups with a narrow no-break space in every locale; the raw integers
  // ("1200 of 4800") and the browser-locale form ("1,200", which half the locales read
  // as a decimal) are both wrong.
  assert(out.indexOf("1\u202f200 of 4\u202f800") !== -1, out);
  const left = mod._uxImReindexBits(
    { state: "idle", backlog: { available: true, articles_pending: 12340 } }, t, tf);
  assert(left.indexOf("12\u202f340") !== -1 && left.indexOf("12,340") === -1, left);
});

test("Y7: a running import's partial reports are not the LAST import", () => {
  // Reports land as each item commits, so mid-run the newest ones are THIS run's.
  const started = Date.parse("2026-09-27T01:28:00Z") / 1000;
  const reports = [
    rep({ label: "this-run-b", created_at: "2026-09-27T01:28:07+00:00", run_id: "r2" }),
    rep({ label: "this-run-a", created_at: "2026-09-27T01:28:03+00:00", run_id: "r2" }),
    rep({ label: "last-run-b", created_at: "2026-09-27T01:22:07+00:00", run_id: "r1" }),
    rep({ label: "last-run-a", created_at: "2026-09-27T01:22:03+00:00", run_id: "r1" }),
  ];
  const running = mod._uxImFinishedReports(reports, { state: "running", started_at: started });
  assert(running.map((r) => r.label).join() === "last-run-b,last-run-a", JSON.stringify(running.map((r) => r.label)));
  // Once the run has ended every report is a finished import's, and nothing is dropped.
  assert(mod._uxImFinishedReports(reports, { state: "done", started_at: started }).length === 4);
  assert(mod._uxImFinishedReports(reports, null).length === 4, "an unread status drops nothing");
  // And the line itself reads through the filter: the fix is not a helper nobody calls.
  const body = extract("async function _uxImLastLine(");
  assert(/_uxImFinishedReports\(/.test(body), "the Last import line does not filter the running run's reports");
});

// ── the 2026-09-27 re-walk (B25) ─────────────────────────────────────────────
// I-7: the queue reports stage 4 as "external" by design (it does not own the
// re-index), and a dot keyed on that state stayed not-started grey through the whole
// drain -- beside a line counting up to "complete". The dot reads what the line reads.
function reindexDot(rx, run) {
  resetDom();
  mod._uxImRenderStages(Object.assign({ stages: STAGES }, run), rx, t, tf);
  const row = dom["ux-imp-stages"].children.find((r) => r.getAttribute("data-row-key") === "reindex");
  return (row.innerHTML.match(/background:([^;"]+)/) || [])[1];
}

test("I-7: stage 4's dot is the running colour while the re-index drains", () => {
  const rx = { state: "running", done: 1200, total: 4800, backlog: { available: true, articles_pending: 3600 } };
  assert(reindexDot(rx, { state: "done" }) === "var(--accent)", reindexDot(rx, { state: "done" }));
});

test("I-7: done when the measured backlog is empty after the run, a warning when work is owed", () => {
  assert(reindexDot(RX_CLEAN, { state: "done" }) === "var(--ok)", reindexDot(RX_CLEAN, { state: "done" }));
  assert(reindexDot(RX_PENDING, { state: "done" }) === "var(--warn)", reindexDot(RX_PENDING, { state: "done" }));
});

test("I-7: unread, unreadable and not-yet-started stay grey -- no colour the line does not claim", () => {
  assert(reindexDot(null, { state: "done" }) === "var(--muted)", "an unread status is not a state");
  assert(reindexDot({ state: "idle", backlog: { available: false } }, { state: "done" }) === "var(--muted)");
  // an empty backlog while the run is still in flight reads "not started" (I2), so grey
  assert(reindexDot(RX_CLEAN, { state: "running" }) === "var(--muted)");
  // ...and the other rows still take their colour from their own state
  resetDom();
  mod._uxImRenderStages({ stages: STAGES, state: "running" }, RX_CLEAN, t, tf);
  const first = dom["ux-imp-stages"].children[0].innerHTML;
  assert(first.indexOf("background:var(--ok)") !== -1, "stage 1 is done: " + first);
});

test("I-4: the status dot's gap is on its inline END, so RTL keeps it off the label", () => {
  resetDom();
  mod._uxImRenderStages({ stages: STAGES }, RX_CLEAN, t, tf);
  const body = html("ux-imp-stages");
  assert(body.indexOf("margin-inline-end:6px") !== -1, body);
  assert(!/margin-right/.test(body), "a physical margin lands on the dot's outer side in RTL: " + body);
  // the per-backup rows draw the same dot in a renderer this suite does not run
  // (line comments stripped: the one explaining the fix names the old property)
  const queue = extract("function _uxImRenderQueue(").replace(/^\s*\/\/.*$/gm, "");
  assert(queue.indexOf("margin-inline-end:6px") !== -1 && !/margin-right/.test(queue),
    "the per-backup rows' dot still carries a physical margin");
});

// ── 2026-09-28 walk: a run that ENDED without saving everything ─────────────
// A wrong passphrase failed both backups in a second, and the finished run then read
// "3. Merge the search index — done", "4. Re-index the imported articles — complete",
// "✓ Analytics are complete — every imported article is indexed", and kept promising
// "until this import is saved" beside two red rows.
const FAILED_RUN = { state: "error", items: [{ kind: "corpus", state: "error" }, { kind: "corpus", state: "error" }] };
const ENDED_STAGES = [
  { n: 1, key: "verify_stage", state: "error", done: 0, total: 2, failed: 2, measured: true },
  { n: 2, key: "merge_swap", state: "error", done: 0, total: 2, failed: 2, measured: true },
  { n: 3, key: "search_index", state: "done", done: 1, total: 1, measured: false },
  { n: 4, key: "reindex", state: "external", measured: false, reads: "/x" },
];

test("walk: a run that brought nothing in says so, and promises no save", () => {
  const out = mod._uxImStatements(FAILED_RUN, RX_CLEAN, t, tf);
  assert(out.length === 2, "no analytics claim about an import that imported nothing: " + JSON.stringify(out));
  assert(out[0].ok === false && out[0].text.indexOf("Nothing from this import reached your corpus") === 0, out[0].text);
  assert(out[1].ok === false && out[1].text.indexOf("import them again") !== -1, out[1].text);
  assert(!out.some((l) => /until this import is saved|Closing the app now|Analytics are complete/.test(l.text)),
    "a statement about a run in flight survived its end: " + JSON.stringify(out));
});

test("walk: stages 3 and 4 of that run have nothing to do, and do not say done", () => {
  resetDom();
  mod._uxImRenderStages({ ...FAILED_RUN, stages: ENDED_STAGES }, RX_CLEAN, t, tf);
  const out = text("ux-imp-stages");
  assert(out.indexOf("— done") === -1 && out.indexOf("complete") === -1, "a failed import claims finished stages: " + out);
  assert((out.match(/nothing to do — no backup was imported/g) || []).length === 2, out);
  // ...and the backlog an EARLIER import left is still a fact, stated as one.
  resetDom();
  mod._uxImRenderStages({ ...FAILED_RUN, stages: ENDED_STAGES }, RX_PENDING, t, tf);
  const owed = text("ux-imp-stages");
  assert(owed.indexOf("900") !== -1, "a real backlog was hidden behind 'nothing to do': " + owed);
});

// Row 837: a backup killed during its own swap may be in the corpus, so "no backup was imported" is not known.
const UNKNOWN_STAGES = [
  { n: 1, key: "verify_stage", state: "interrupted", done: 0, total: 1, failed: 0, unknown: 1, measured: true },
  { n: 2, key: "merge_swap", state: "interrupted", done: 0, total: 1, failed: 0, unknown: 1, measured: true },
  { n: 3, key: "search_index", state: "interrupted", done: 0, total: 1, measured: false },
  { n: 4, key: "reindex", state: "external", measured: false, reads: "/x" },
];
test("row 837: a run whose only backup has an unknown outcome never says 'no backup was imported'", () => {
  for (const cause of ["commit-not-recorded", "app-stopped-before-commit-recorded"]) {
    const st = { state: "interrupted", items: [{ kind: "corpus", state: "interrupted", discarded_cause: cause }], stages: UNKNOWN_STAGES };
    resetDom();
    mod._uxImRenderStages(st, RX_PENDING, t, tf);
    let out = text("ux-imp-stages");
    assert(out.indexOf("Unknown: 1") !== -1 && out.indexOf("nothing to do") === -1, cause + ": " + out);
    assert(out.indexOf("900 articles left to re-index") !== -1, "stage 4 says what the backlog measures: " + out);
    resetDom();
    mod._uxImRenderStages(st, null, t, tf);
    out = text("ux-imp-stages");
    assert(out.indexOf("nothing to do") === -1 && out.indexOf("could not be read") !== -1, "an unread job says so: " + out);
  }
  // A plain interruption (a held backup killed mid-merge: no cause) cannot have changed the corpus, and keeps its words.
  resetDom();
  mod._uxImRenderStages({ state: "interrupted", items: [{ kind: "corpus", state: "interrupted" }],
    stages: UNKNOWN_STAGES.map((r) => (r.unknown ? { ...r, unknown: 0, failed: 1 } : r)) }, RX_CLEAN, t, tf);
  assert(text("ux-imp-stages").indexOf("nothing to do — no backup was imported") !== -1, text("ux-imp-stages"));
});

test("row 837: a run holding an unknown-outcome item never says the corpus is unchanged or what must be imported again", () => {
  const U = { kind: "corpus", state: "interrupted", discarded_cause: "app-stopped-before-commit-recorded" };
  const U2 = { kind: "corpus", state: "interrupted", discarded_cause: "commit-not-recorded" };
  const KEEP = "Keep the import files to import them again.";
  const banned = /Nothing from this import reached your corpus|once the cause is fixed|have to be imported again|can be removed/;
  const one = (got) => got.length === 1 && got[0] === KEEP;
  const texts = (items, rx, state) => mod._uxImStatements({ state: state || "interrupted", items }, rx, t, tf).map((l) => l.text);
  // Only unknown: the advice to keep the files, alone; the row-832 sentence is on the item's row and the run's line.
  assert(one(texts([U], RX_CLEAN)) && one(texts([U2], RX_PENDING)) && one(texts([U, U2], RX_CLEAN)), JSON.stringify(texts([U], RX_CLEAN)));
  assert(mod._uxImStatements({ state: "interrupted", items: [U] }, RX_CLEAN, t, tf)[0].ok === false, "advice, not a check mark");
  // Unknown + failed: no backup is known saved, so the same one line (the failed item's row carries its error).
  for (const bad of ["error", "cancelled", "discarded", "interrupted"]) {
    assert(one(texts([U, { kind: "corpus", state: bad }], RX_CLEAN)), bad + ": " + JSON.stringify(texts([U, { kind: "corpus", state: bad }], RX_CLEAN)));
  }
  // Unknown + done: what holds whatever the unknown item did.
  for (const items of [[{ kind: "corpus", state: "done" }, U], [{ kind: "legacy", state: "skipped" }, U2, { kind: "corpus", state: "error" }]]) {
    const got = texts(items, RX_CLEAN);
    assert(got.length === 3 && got[0] === KEEP
      && got[1] === "Safe to close or update the app — the re-index picks up where it left off on the next start."
      && got[2] === "Analytics are complete — every imported article is indexed.", JSON.stringify(got));
    assert(!got.some((x) => banned.test(x)), JSON.stringify(got));
    const owed = texts(items, RX_PENDING);
    assert(owed[0] === KEEP && owed[1].indexOf("Safe to close") === 0 && owed[2].indexOf("Analytics are still catching up: 900") === 0 && !owed.some((x) => banned.test(x)), JSON.stringify(owed));
  }
  // A damaged cause is no known cause, and a plain interruption (no cause) keeps its two statements, word for word.
  for (const it of [{ kind: "corpus", state: "interrupted" }, { kind: "corpus", state: "interrupted", discarded_cause: ["commit-not-recorded"] }]) {
    const plain = texts([it], RX_CLEAN);
    assert(plain.length === 2 && plain[0] === "Nothing from this import reached your corpus — it is exactly as it was before."
      && plain[1] === "Keep the import files: once the cause is fixed, import them again.", JSON.stringify(plain));
  }
  // The fresh page draws the analytics lines alone ("reindex"): two lines stand before them, as in every other shape.
  resetDom();
  mod._uxImRenderStatements({ state: "interrupted", items: [{ kind: "corpus", state: "done" }, U] }, RX_PENDING, t, tf, "reindex");
  const alone = dom["ux-imp-statements"].innerHTML;
  assert(alone.indexOf("Analytics are still catching up: 900") !== -1 && alone.indexOf("Safe to close") === -1 && alone.indexOf("Keep the import") === -1, alone);
  resetDom();
  mod._uxImRenderStatements({ state: "interrupted", items: [U] }, RX_PENDING, t, tf, "reindex");
  assert(dom["ux-imp-statements"].innerHTML === "", "and an only-unknown run has no analytics line to draw: " + dom["ux-imp-statements"].innerHTML);
  const part = texts([{ kind: "corpus", state: "done" }, { kind: "corpus", state: "interrupted" }], RX_CLEAN);
  assert(part[0].indexOf("Keep the import files of the backups that did not finish") === 0, "a run with no unknown item is unchanged: " + JSON.stringify(part));
});

// Row 856: a newsletters item commits as it goes (import_job: a chunk at a time), so a run whose backups all failed can
// still have written to the corpus. "It is exactly as it was before" is then false (stored > 0) or not known (the item
// was killed or failed part way and holds no count, row 844).
test("row 856: a run whose newsletters item may have stored something never says the corpus is as it was before", () => {
  const NOTHING = "Nothing from this import reached your corpus — it is exactly as it was before.";
  const FIX = "Keep the import files: once the cause is fixed, import them again.";
  const KEEP = "Keep the import files to import them again.";
  const bad = { kind: "corpus", state: "error" };
  const nl = (state, tally) => ({ kind: "newsletters", state, ...(tally ? { summary: { tally } } : {}) });
  const texts = (items, state) => mod._uxImStatements({ state: state || "error", items }, RX_CLEAN, t, tf).map((l) => l.text);
  const may = [
    nl("done", { stored: 3, duplicate: 1 }),      // it stored three: the sentence would be false
    nl("stopped", { stored: 1 }),                 // paused or stopped part way (row 498), one already stored
    nl("interrupted"),                            // killed mid-run: no count is held
    nl("error"),                                  // failed mid-run: the chunks before the failure were committed
    { kind: "newsletters", state: "stopped", error: "interrupted" },   // Stop while a chunk raised: no summary, earlier chunks committed
  ];
  for (const it of may) {
    for (const items of [[bad, it], [it, bad], [{ kind: "legacy", state: "cancelled" }, it, { kind: "blobs", state: "done" }]]) {
      const got = texts(items);
      assert(got.length === 1 && got[0] === FIX, JSON.stringify(it) + ": " + JSON.stringify(got));
      assert(mod._uxImStatements({ state: "error", items }, RX_CLEAN, t, tf)[0].ok === false, "advice, not a check mark");
    }
    // A stopped run names no cause to fix, as before; and nothing is claimed about the corpus either way.
    const stopped = texts([{ kind: "corpus", state: "stopped" }, it], "stopped");
    assert(stopped.length === 1 && stopped[0] === KEEP, JSON.stringify(stopped));
    assert(!texts([bad, it]).some((x) => /reached your corpus|is in your corpus|can be removed|Analytics/.test(x)), "no claim the other way");
  }
  // Known to have stored nothing, or never started: the sentence holds and stays, word for word.
  const none = [
    nl("done", { stored: 0, duplicate: 4 }), nl("done", {}), nl("done"), nl("skipped"), nl("cancelled"), nl("queued"),
    nl("stopped", { stored: 0 }), nl("done", { stored: "x" }), nl("stopped", {}),
    { kind: "blobs", state: "stopped", error: "interrupted" },   // a large-data copy stopped with no summary: not the corpus
  ];
  for (const it of none) {
    const got = texts([bad, it]);
    assert(got.length === 2 && got[0] === NOTHING && got[1] === FIX, JSON.stringify(it) + ": " + JSON.stringify(got));
  }
  // A large-data copy places files beside the corpus and never writes it: however it ended, the sentence stays.
  for (const state of ["done", "error", "interrupted", "stopped", "cancelled"]) {
    const got = texts([bad, { kind: "blobs", state, summary: { restored: 5, tally: { stored: 5 } } }]);
    assert(got.length === 2 && got[0] === NOTHING, "blobs " + state + ": " + JSON.stringify(got));
  }
  // A backup that did land decides the run's words as before, whatever the newsletters did.
  const part = texts([{ kind: "corpus", state: "done" }, bad, nl("interrupted")]);
  assert(part[0].indexOf("Keep the import files of the backups that did not finish") === 0 && part.length === 3, JSON.stringify(part));
  // The stage rows speak of BACKUPS, which stays true: none was imported.
  resetDom();
  mod._uxImRenderStages({ state: "error", items: [bad, bad, nl("done", { stored: 3 })], stages: ENDED_STAGES }, RX_CLEAN, t, tf);
  assert((text("ux-imp-stages").match(/nothing to do — no backup was imported/g) || []).length === 2, text("ux-imp-stages"));
});

test("walk: a run that saved part of its backups names the ones to import again", () => {
  const st = { state: "error", items: [{ kind: "corpus", state: "done" }, { kind: "corpus", state: "error" }] };
  const out = mod._uxImStatements(st, RX_CLEAN, t, tf);
  assert(out[0].ok === false && out[0].text.indexOf("did not finish") !== -1, out[0].text);
  assert(out[1].ok === true && out[1].text.indexOf("Safe to close") === 0, "nothing is in flight any more: " + out[1].text);
  assert(out[2] && out[2].text.indexOf("Analytics") === 0, "the backup that landed still owes stage 4: " + JSON.stringify(out));
  resetDom();
  mod._uxImRenderStages({ ...st, stages: ENDED_STAGES }, RX_CLEAN, t, tf);
  assert(text("ux-imp-stages").indexOf("nothing to do") === -1, "one backup did land: " + text("ux-imp-stages"));
});

test("walk: a STOPPED run that saved nothing names no cause to fix", () => {
  const st = { state: "stopped", items: [{ kind: "corpus", state: "stopped" }, { kind: "corpus", state: "cancelled" }] };
  const out = mod._uxImStatements(st, RX_CLEAN, t, tf);
  assert(out[0].text.indexOf("Nothing from this import reached your corpus") === 0, out[0].text);
  assert(out[1].text === "Keep the import files to import them again.", out[1].text);
});

test("walk: a status with no run state is never read as a finished run", () => {
  // The in-flight fixtures above carry no `state`; neither may the new branch.
  const out = mod._uxImStatements({ items: [{ kind: "corpus", state: "error" }] }, RX_CLEAN, t, tf);
  assert(out[0].text.indexOf("Keep the import files until") === 0, out[0].text);
});

// ── I8 (2026-09-26): a refused Verify never adopts the import's own restore ──
async function asyncTests() {
  const refused = () => Promise.reject(new Error("409 a job is already running"));
  mod.__setApi(async () => ({ state: "running", mode: "restore" }));
  let threw = null;
  try { await mod._uxImStartGuarded(refused, "/status", "verify"); } catch (e) { threw = e; }
  assert(threw && /409/.test(threw.message),
    "a live RESTORE is not the verify we asked for; the refusal must surface");
  passed += 1; console.log("ok  - I8: a live job of another mode is not the one we started");

  mod.__setApi(async () => ({ state: "running", mode: "verify" }));
  await mod._uxImStartGuarded(refused, "/status", "verify");   // resolves: it IS ours
  passed += 1; console.log("ok  - I8: a lost START over our own live verify is still accepted");

  mod.__setApi(async () => ({ state: "running", mode: "restore" }));
  await mod._uxImStartGuarded(refused, "/status");              // no mode: unchanged
  passed += 1; console.log("ok  - I8: a caller that names no mode keeps the old guard");
}

// ── Row 1246: the backups an import left out stay named in the history and counted on the line ──
const lo = (over) => ({ filename: "leftout-x-r1.json", created_at: "2026-12-22T10:00:00Z", kind: "leftout",
                        outcome: "leftout", run_id: "r1", left_out_total: 2,
                        left_out: [{ label: "two<b>", why: "wrong", reason: null, with: ["large_data"] },
                                   { label: "three", why: "unchecked", reason: "unsigned", with: [] }], ...over });

test("1246: a run's left-out report is counted on the line, never in its articles or its outcome", () => {
  const s = mod._uxImRunSummary([rep({ filename: "restore-2.json" }), rep({ filename: "restore-1.json" }), lo()]);
  assert(s.articles === 2400 && s.articles_basis === "merged", "the two that ran are the whole total: " + JSON.stringify(s));
  assert(s.outcome === "ok" && s.left_out_total === 2, JSON.stringify(s));
  const line = mod._uxImLastLineHtml(s, t, tf);
  assert(line.indexOf("Left out: 2") !== -1 && /2.400 articles/.test(line), line);
  assert(line.indexOf("did not complete") === -1, "leaving backups out is not a failed run: " + line);
  const none = mod._uxImLastLineHtml(mod._uxImRunSummary([rep({}), rep({})]), t, tf);
  assert(none.indexOf("Left out") === -1, "nothing left out, nothing said: " + none);
});

test("1246: one backup ran beside the left-out ones: its own figure and outcome, as before", () => {
  const s = mod._uxImRunSummary([rep({ articles: 700, articles_basis: "planned", outcome: "killed" }), lo()]);
  assert(s.articles === 700 && s.articles_basis === "planned" && s.outcome === "killed" && s.left_out_total === 2, JSON.stringify(s));
  const line = mod._uxImLastLineHtml(s, t, tf);
  assert(line.indexOf("700 articles planned") !== -1 && line.indexOf("did not complete") !== -1 && line.indexOf("Left out: 2") !== -1, line);
});

test("1246: a left-out report listed first never takes over the line of a run that failed", () => {
  const s = mod._uxImRunSummary([lo(), rep({ filename: "restore-2.json", outcome: "killed" }), rep({ filename: "restore-1.json" })]);
  assert(s.filename === "restore-2.json" && s.kind !== "leftout" && s.outcome === "killed" && s.left_out_total === 2, JSON.stringify(s));
  assert(mod._uxImLastLineHtml(s, t, tf).indexOf("did not complete") !== -1);
});

test("1246: a run where only the left-out report exists claims no articles and no failure", () => {
  const s = mod._uxImRunSummary([lo()]);
  const line = mod._uxImLastLineHtml(s, t, tf);
  assert(line.indexOf("Left out: 2") !== -1, line);
  assert(line.indexOf("articles") === -1 && line.indexOf("did not complete") === -1, line);
});

test("1246: the history names each left-out backup, why, and what went with it, escaped", () => {
  const out = mod._uxImHistoryHtml([lo(), rep({ label: "one", kind: "restore" })], t, tf);
  assert(out.indexOf("Left out: 2") !== -1, out);
  assert(out.indexOf("passphrase is wrong") !== -1 && out.indexOf("two&lt;b&gt;") !== -1 && out.indexOf("two<b>") === -1, out);
  assert(out.indexOf("could not be authenticated (unsigned)") !== -1 && out.indexOf(">three<") !== -1, out);
  assert(out.indexOf("the large data in its folder") !== -1, out);
  assert(out.indexOf("import-reports/leftout-x-r1.json") !== -1, out);
  const row = out.slice(0, out.indexOf("one"));
  assert(row.indexOf("articles") === -1 && row.indexOf("not recorded") === -1, "a left-out row has no article figure: " + row);
});

asyncTests().then(
  () => console.log("\n" + passed + " passed"),
  (e) => { console.error("FAIL: " + (e && e.message)); process.exit(1); },
);
