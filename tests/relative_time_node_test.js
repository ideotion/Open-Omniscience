// The task manager's Last run and Next pass times (row 478), run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// EXTRACTED from the shipped modules rather than re-typed. Driven from tests/test_relative_time_row478.py.
// "Last run" passed a PAST moment to fmtRelative, which only handles the future, so it always read "any moment now".

"use strict";

const assert = require("assert");
const SRC = require("./app_source.js").appJs();

function extractFunction(src, name) {
  const at = src.indexOf("function " + name + "(");
  assert.ok(at !== -1, name + " not found -- was it renamed?");
  const open = src.indexOf("{", src.indexOf(")", at));
  let d = 0, j = open;
  for (; j < src.length; j++) {
    if (src[j] === "{") d++;
    else if (src[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return src.slice(at, j);
}

const NOW = Date.parse("2026-11-28T21:00:00Z");
const seen = [];
const OOI18N = { tf: (s, v) => { seen.push(s); return s.replace(/\{(\w+)\}/g, (m, k) => v[k]); } };
function load(name) {
  class Pinned extends Date { static now() { return NOW; } }
  return new Function("window", "OOI18N", "Date", extractFunction(SRC, name) + "\nreturn " + name + ";")({ OOI18N }, OOI18N, Pinned);
}
const fmtRelative = load("fmtRelative"), fmtAgo = load("fmtAgo");
const iso = (mins) => new Date(NOW + mins * 60000).toISOString();

// The future, each phrase one keyed frame.
assert.strictEqual(fmtRelative(iso(25)), "in ~25 min");
assert.strictEqual(fmtRelative(iso(120)), "in ~2 h");
assert.strictEqual(fmtRelative(iso(135)), "in ~2 h 15 min");
assert.strictEqual(fmtRelative(iso(0)), "any moment now");
for (const k of ["in ~{n} min", "in ~{h} h", "in ~{h} h {m} min", "any moment now"]) assert.ok(seen.includes(k), "untranslated: " + k);

// The past: what the Last run row must say.
assert.strictEqual(fmtAgo(iso(-180)), "3 h ago");
assert.strictEqual(fmtAgo(iso(-12)), "12 min ago");
assert.strictEqual(fmtRelative(iso(-180)), "any moment now", "fmtRelative stays future-only, so it must never get a past time");

// The wiring: Last run reads fmtAgo, Next pass reads fmtRelative.
const sched = extractFunction(SRC, "_renderSchedule");
assert.ok(/row\(t\("Last run"\), `<span title="\$\{esc\(fmtLocal\(a\.last_run\)\)\}">\$\{esc\(fmtAgo\(a\.last_run\)\)\}<\/span>`\)/.test(sched), "Last run uses fmtAgo");
assert.ok(!/fmtRelative\(a\.last_run\)/.test(SRC), "no past time goes through fmtRelative");
assert.ok(/fmtRelative\(a\.next_run\)/.test(sched), "Next pass still uses fmtRelative");

console.log("relative_time_node_test: ok");
