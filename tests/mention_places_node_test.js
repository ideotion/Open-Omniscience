/**
 * Node test for the missing-countries notice (app-insights.js, ooMentionPlacesNote), extracted from the real module.
 * The negative space first: an unread status and a library with nothing missing say nothing and offer no button.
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
  let depth = 0;
  for (let k = APP.indexOf(") {", at) + 2; k < APP.length; k++) {
    if (APP[k] === "{") depth++;
    else if (APP[k] === "}") { depth--; if (depth === 0) return APP.slice(at, k + 1); }
  }
  assert(false, "unbalanced body for " + head);
}
const note = new Function(
  'const ooLabelText = (l, v) => l + ": " + v;\n' + extract("function ooMentionPlacesNote(") + "\nreturn ooMentionPlacesNote;")();
const t = (s) => s;
const tf = (s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? String(v[k]) : m));
const n = (v) => String(v);
const say = (s, refused) => note(s, !!refused, t, tf, n);

test("nothing to say: unread, or nothing missing", () => {
  assert(say(null) === null, "unread");
  assert(say({running: false, state: "idle", needed: false, walk: null}) === null, "nothing missing");
  assert(say({running: false, state: "done", needed: false, walk: null, result: {ended: "cancelled"}}) === null, "no claim without a finished fill");
});
test("needed and never begun: one line and the start button", () => {
  const r = say({running: false, state: "idle", needed: true, walk: null});
  assert(r.action === "start" && r.lines.length === 1 && r.lines[0].startsWith("Some keywords have no country"), JSON.stringify(r));
});
test("running: how many were checked, and a stop button", () => {
  const r = say({running: true, state: "running", needed: true, walk: {cursor: 40, end: 100}});
  assert(r.action === "stop", "stop");
  assert(r.lines[0] === "Filling in missing countries: Checked so far: 40%", r.lines[0]);
});
test("stopped, failed and refused each say which it was", () => {
  const stopped = say({running: false, state: "cancelled", needed: true, walk: {cursor: 40, end: 100}});
  assert(stopped.action === "start" && stopped.lines[1].startsWith("Stopped part way"), JSON.stringify(stopped));
  const failed = say({running: false, state: "error", needed: true, walk: {cursor: 40, end: 100}});
  assert(failed.lines[1].startsWith("It stopped on an error") && failed.lines.length === 2, JSON.stringify(failed));
  const refused = say({running: false, state: "idle", needed: true, walk: null}, true);
  assert(refused.lines[1].startsWith("Not started"), JSON.stringify(refused));
});
test("finished: both counts, and no button", () => {
  const r = say({running: false, state: "done", needed: false, walk: {cursor: 9, end: 9}, result: {ended: "filled", countries: 7, no_country: 2}});
  assert(r.action === null && r.lines[0].includes("given their country: 7.") && r.lines[0].endsWith("for their source: 2."), JSON.stringify(r));
});
test("needed again after a finished fill (a source got its country later): offered, and not called stopped", () => {
  const r = say({running: false, state: "done", needed: true, walk: {cursor: 9, end: 9, finished_at: "2026-12-24"}, result: {ended: "filled"}});
  assert(r.action === "start" && r.lines.length === 1, JSON.stringify(r));
});

// ---- the page around it, run whole with stand-ins for the page, the server and the clock
const start = APP.indexOf("const _PLACES_HOSTS"), end = APP.indexOf("// Insights indexing follows ingest", start);
assert(start !== -1 && end !== -1, "could not find the page part");
function page() {
  const calls = [], timers = [], store = {}, hosts = {};
  const el = () => { const e = {children: [], dataset: {}, style: {}, hidden: true, textContent: "",
    replaceChildren(...n) { e.children = n; }, appendChild(c) { e.children.push(c); }, addEventListener(_t, f) { e.click = f; }}; return e; };
  for (const id of ["ins-places", "home-places", "ux-imp-places"]) hosts[id] = el();
  const w = {status: null, post: {started: true}};
  const env = {
    $: (id) => hosts[id], document: {createElement: el}, window: {}, fmtNum: (v) => String(v), toast: (m) => calls.push("toast " + m),
    localStorage: {getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; }},
    api: async (url, o) => {
      calls.push((o && o.method === "POST" ? "POST " : "GET ") + url);
      if (o && o.method === "POST") return w.post;
      if (w.status === null) throw new Error("unread");
      return w.status;
    },
    setTimeout: (_f, ms) => { timers.push(ms); return timers.length; }, clearTimeout: () => { timers.length = 0; },
    _insLoaded: new Set(["trends", "map"]), loadTrends: () => calls.push("TRENDS"), loadMap: () => calls.push("MAP"),
    ooLabelText: (l, v) => l + ": " + v,
  };
  const names = Object.keys(env);
  const mod = new Function(...names, extract("function ooMentionPlacesNote(") + "\n" + APP.slice(start, end)
    + "\nreturn {loadMentionPlaces, fillMentionPlaces, dismissMentionPlaces, mentionPlacesImportStarts};")(...names.map((k) => env[k]));
  const words = (h) => h.children.map((c) => c.textContent + (c.children || []).map((b) => "[" + b.textContent + "]").join("")).join(" ");
  return {...mod, w, calls, timers, store, home: hosts["home-places"], ins: hosts["ins-places"], imp: hosts["ux-imp-places"], words};
}
const NEEDED = {running: false, state: "idle", needed: true, offer: true, walk: null};
const RUNNING = {running: true, state: "running", needed: true, offer: false, walk: {cursor: 40, end: 100}};
const DONE = {running: false, state: "done", needed: false, offer: false, walk: {cursor: 100, end: 100, finished_at: "x"},
  result: {ended: "filled", countries: 7, no_country: 2}};
async function atest(name, fn) { await fn(); passed += 1; console.log("ok  - " + name); }
(async () => {
  await atest("after a fill, trends and map are drawn again once, however often the page asks", async () => {
    const p = page(); p.w.status = NEEDED; await p.loadMentionPlaces("insights");
    p.w.status = RUNNING; await p.fillMentionPlaces(); await p.loadMentionPlaces("insights");
    p.w.status = DONE; for (let i = 0; i < 4; i++) await p.loadMentionPlaces("insights");
    assert(p.calls.filter((c) => c === "TRENDS").length === 1 && p.calls.filter((c) => c === "MAP").length === 1, p.calls.join());
  });
  await atest("a fill that ended before the next read is drawn again too", async () => {
    const p = page(); p.w.status = DONE; await p.fillMentionPlaces();
    assert(p.calls.filter((c) => c === "MAP").length === 1, p.calls.join());
  });
  await atest("Home: offered, dismissed, and it stays dismissed after a fill or a refusal", async () => {
    const p = page(); p.w.status = NEEDED; await p.loadMentionPlaces("home");
    assert(!p.home.hidden && p.words(p.home).includes("[Fill in the missing countries][Dismiss]"), p.words(p.home));
    p.dismissMentionPlaces(); assert(p.home.hidden, "hidden at once");
    await p.loadMentionPlaces("home"); assert(p.home.hidden, "and at the next visit");
    p.w.post = {started: false, reason: "import_running"}; p.w.status = {...NEEDED, offer: false};
    await p.fillMentionPlaces(); await p.loadMentionPlaces("home"); assert(p.home.hidden, "a refusal does not bring it back");
    p.w.status = DONE; p.w.post = {started: true}; await p.fillMentionPlaces(); await p.loadMentionPlaces("home");
    assert(p.home.hidden, "nor does a finished fill");
  });
  await atest("never offered on Home or in the report while the fill could not start", async () => {
    const p = page(); p.w.status = {...NEEDED, offer: false};
    await p.loadMentionPlaces("home"); await p.loadMentionPlaces("import"); await p.loadMentionPlaces("insights");
    assert(p.home.hidden && p.imp.hidden && !p.ins.hidden, "Insights alone keeps the notice");
    assert(p.timers[0] === 60000, "asked again until the analysis is done: " + p.timers);
    p.w.status = NEEDED; await p.loadMentionPlaces(); assert(!p.imp.hidden, "then offered");
    p.mentionPlacesImportStarts(); assert(p.home.hidden && p.imp.hidden, "a second import clears both");
  });
  await atest("a failed read keeps what is shown and is tried again", async () => {
    const p = page(); p.w.status = RUNNING; await p.loadMentionPlaces("home"); const was = p.words(p.home);
    p.w.status = null; await p.loadMentionPlaces();
    assert(p.words(p.home) === was && p.timers.join() === "6000", was + " / " + p.timers);
    const q = page(); q.w.status = NEEDED; await q.loadMentionPlaces("home"); q.w.status = null; await q.fillMentionPlaces();
    assert(q.timers.join() === "6000", "also right after the press: " + q.timers);
  });
  await atest("an answer older than the newest question is not drawn", async () => {
    const p = page(); p.w.status = NEEDED; const old = p.loadMentionPlaces("home"); p.w.status = RUNNING; const now = p.loadMentionPlaces("home");
    await now; await old;
    assert(p.words(p.home).includes("Checked so far: 40%") && p.timers.join() === "3000", p.words(p.home) + p.timers);
  });
  await atest("an answer that is not known yet changes nothing and is asked for again", async () => {
    const p = page(); p.w.status = Object.assign({}, NEEDED, {needed: false, offer: false, checking: true}); await p.loadMentionPlaces("home");
    assert(p.home.hidden && p.timers.join() === "3000", "asked again: " + p.timers);
    p.w.status = NEEDED; await p.loadMentionPlaces(); assert(!p.home.hidden, "then offered");
  });
  await atest("putting away the line about a finished fill does not put away a later offer", async () => {
    const p = page(); p.w.status = DONE; await p.loadMentionPlaces("home"); await p.fillMentionPlaces();
    assert(!p.home.hidden, "said on Home too"); p.dismissMentionPlaces(); assert(p.home.hidden, "put away");
    p.w.status = NEEDED; await p.loadMentionPlaces("home"); assert(!p.home.hidden, "a new need is offered");
  });
  await atest("a refusal is said until the fill could start", async () => {
    const p = page(); p.w.status = {...NEEDED, offer: false}; p.w.post = {started: false, reason: "import_running"};
    await p.loadMentionPlaces("insights"); await p.fillMentionPlaces();
    assert(p.words(p.ins).includes("Not started"), p.words(p.ins));
    p.w.status = NEEDED; await p.loadMentionPlaces("insights"); assert(!p.words(p.ins).includes("Not started"), p.words(p.ins));
  });
  console.log(passed + " passed");
})().catch((e) => { console.error("FAIL: " + (e && e.stack || e)); process.exit(1); });
