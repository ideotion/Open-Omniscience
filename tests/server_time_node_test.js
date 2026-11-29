// Server-written zone-less times read as UTC (row 496), run as REAL code. Run once per TZ by
// tests/test_server_time_row496.py (America/New_York and Asia/Tokyo), so the reader's offset is pinned.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// EXTRACTED from the shipped modules rather than re-typed.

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

const TZ = process.env.TZ;
assert.ok(TZ === "America/New_York" || TZ === "Asia/Tokyo", "run through the pytest driver, which pins TZ");
const NOW = Date.parse("2026-11-29T04:00:00Z");
const RealDate = Date;
class Pinned extends RealDate { static now() { return NOW; } }
const OOI18N = { tf: (s, v) => s.replace(/\{(\w+)\}/g, (m, k) => v[k]), current: () => "en" };
const body = ["ooServerTime", "fmtAgo", "fmtRelative", "fmtDateTime"].map((n) => extractFunction(SRC, n)).join("\n")
  + "\nreturn {ooServerTime, fmtAgo, fmtRelative, fmtDateTime};";
const H = new Function("window", "OOI18N", "Date", body)({ OOI18N }, OOI18N, Pinned);

// The defect: an app-written UTC time with no zone, two hours before NOW.
const naive = "2026-11-29T02:00:00";
assert.strictEqual(H.fmtAgo(naive), "2 h ago", TZ + ": a pass two hours ago reads two hours ago");
assert.strictEqual(H.fmtAgo(naive + ".296866"), "2 h ago", TZ + ": microseconds too");
assert.strictEqual(H.fmtAgo("2026-11-29T02:00"), "2 h ago", TZ + ": minutes only too");
assert.strictEqual(H.fmtRelative("2026-11-29T04:30:00"), "in ~30 min", TZ + ": a future server time");
const fmt = (d) => new Intl.DateTimeFormat("en", { year: "numeric", month: "long", day: "numeric", hour: "2-digit", minute: "2-digit" }).format(d);
assert.strictEqual(H.fmtDateTime(naive), fmt(new RealDate(naive + "Z")), TZ + ": the clock shown is the UTC moment in local time");
// What the old code said, so the test proves the zone matters here.
assert.notStrictEqual(H.fmtDateTime(naive, true), H.fmtDateTime(naive), TZ + ": the old reading differs");

// asGiven (a provider's own string, e.g. GDACS) is read exactly as before.
assert.strictEqual(H.ooServerTime("x").toString(), new RealDate("x").toString());
assert.strictEqual(H.fmtAgo(naive, true), TZ === "Asia/Tokyo" ? "11 h ago" : "just now", TZ + ": asGiven keeps the old (local) reading");
assert.strictEqual(H.fmtDateTime(naive, true), fmt(new RealDate(naive)), TZ + ": asGiven parses as the browser always did");

// Byte-identical to today's output for everything that is not the zone-less shape.
for (const v of ["2026-11-29", "2026-11-29T02:00:00+02:00", "2026-11-29T02:00:00Z", "2026-11-29T02:00:00.5Z",
                 "2026-11-29 02:00:00", NOW - 3600e3, "", null, undefined, "unknown"]) {
  const a = H.ooServerTime(v), b = new RealDate(v);
  assert.ok(String(a.getTime()) === String(b.getTime()), TZ + ": ooServerTime changed " + JSON.stringify(v));
  assert.strictEqual(H.fmtDateTime(v), H.fmtDateTime(v, true), TZ + ": fmtDateTime changed " + JSON.stringify(v));
  assert.strictEqual(H.fmtAgo(v), H.fmtAgo(v, true), TZ + ": fmtAgo changed " + JSON.stringify(v));
  assert.strictEqual(H.fmtRelative(v), H.fmtRelative(v, true), TZ + ": fmtRelative changed " + JSON.stringify(v));
}

// The one third-party time on these helpers keeps its old reading, and it is the only asGiven caller.
assert.ok(SRC.includes('const when = h.time ? esc(fmtAgo(h.time, true)) : "";'), "the hazard strip reads GDACS times as given");
assert.strictEqual((SRC.match(/fmt(?:Ago|Relative|DateTime|Local)\([^()]*, true\)/g) || []).length, 1, "one asGiven caller");
assert.strictEqual(SRC.split("function ooServerTime(").length - 1, 1, "exactly one ooServerTime");

console.log("server_time_node_test (" + TZ + "): ok");
