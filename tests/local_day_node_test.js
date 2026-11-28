// The reader's local calendar day (rows 472/473), run as REAL code with the timezone offset pinned.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// EXTRACTED from the shipped app-core.js rather than re-typed. Driven from tests/test_local_day_rows472_473.py.
// The offset is pinned by a Date subclass handed to the extracted code, so the result never depends on the
// machine's own timezone (CI runs in UTC, where the UTC-day bug cannot show).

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

// offsetMin follows getTimezoneOffset(): minutes to ADD to local time to reach UTC (New York winter = +300).
function load(offsetMin, nowMs) {
  class PinnedDate extends Date {
    getTimezoneOffset() { return offsetMin; }
    static now() { return nowMs === undefined ? Date.now() : nowMs; }
  }
  const body = extractFunction(SRC, "ooLocalDay") + "\nreturn ooLocalDay;";
  return new Function("Date", body)(PinnedDate);
}

const at = (iso) => Date.parse(iso);

// West of UTC, evening: 20:00 on 28 Nov in New York is already 01:00 on the 29th in UTC.
const westEvening = at("2026-11-29T01:00:00Z");
assert.strictEqual(new Date(westEvening).toISOString().slice(0, 10), "2026-11-29", "the UTC day the old code sent");
assert.strictEqual(load(300)(westEvening), "2026-11-28", "the reader's day in New York is still the 28th");

// East of UTC, morning: 07:00 on 28 Nov in Tokyo is still 22:00 on the 27th in UTC.
const eastMorning = at("2026-11-27T22:00:00Z");
assert.strictEqual(new Date(eastMorning).toISOString().slice(0, 10), "2026-11-27", "the UTC day the old code sent");
assert.strictEqual(load(-540)(eastMorning), "2026-11-28", "the reader's day in Tokyo is already the 28th");

// At UTC the two agree, and a half-hour zone lands on the right side of midnight.
assert.strictEqual(load(0)(at("2026-11-28T23:59:00Z")), "2026-11-28");
assert.strictEqual(load(-330)(at("2026-11-28T18:29:00Z")), "2026-11-28", "India, 23:59 local");
assert.strictEqual(load(-330)(at("2026-11-28T18:30:00Z")), "2026-11-29", "India, 00:00 local");

// No argument means now, read through the same pinned clock.
assert.strictEqual(load(300, westEvening)(), "2026-11-28", "the default is the reader's today");

// One definition across the whole engine, and the three callers use it.
assert.strictEqual(SRC.split("function ooLocalDay(").length - 1, 1, "exactly one ooLocalDay");
assert.ok(/const today = ooLocalDay\(\);/.test(SRC), "the agenda's from= is the local day");
// The markets brush keeps its own dayOf because ooChart is extracted standalone by a dozen chart suites; it must
// stay the SAME arithmetic, so a drift in either copy fails here.
const SHIFT = "new Date(d.getTime() - d.getTimezoneOffset() * 6e4).toISOString().slice(0, 10)";
assert.ok(extractFunction(SRC, "ooLocalDay").includes("return " + SHIFT), "ooLocalDay's shift");
assert.ok(SRC.includes("const dayOf = (ms) => {\n        const d = new Date(ms);\n        return " + SHIFT), "dayOf's shift is the same");
assert.strictEqual((SRC.match(/\$\{ooLocalDay\(\)\}/g) || []).length, 2, "both synthesis exports stamp the local day");
assert.ok(!/new Date\(\)\.toISOString\(\)\.slice\(0, 10\)/.test(SRC), "no surface stamps today's UTC date any more");

console.log("local_day_node_test: ok");
