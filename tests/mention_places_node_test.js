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
  assert(r.action === "start" && r.lines.length === 1 && r.lines[0].startsWith("Some keywords have lost"), JSON.stringify(r));
});
test("running: how many were checked, and a stop button", () => {
  const r = say({running: true, state: "running", needed: true, walk: {cursor: 40, end: 100}});
  assert(r.action === "stop", "stop");
  assert(r.lines[0] === "Filling in missing countries: Keyword mentions checked: 40 of 100", r.lines[0]);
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
  assert(r.action === null && r.lines[0].includes("filled in: 7.") && r.lines[0].endsWith("no country: 2."), JSON.stringify(r));
});
console.log(passed + " passed");
