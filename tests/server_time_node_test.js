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
const body = ["ooTimeIsZoneless", "ooServerTime", "fmtAgo", "fmtRelative", "fmtDateTime"].map((n) => extractFunction(SRC, n)).join("\n")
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

// asGiven (the opt-out for a provider's own string) is read exactly as before.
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

// Row 500 (R863): the GDACS time on the Home strip is read as UTC (its own RSS labels dates GMT); a value with an
// explicit zone keeps that zone. Run as the real strip item, with stubs only for what it does not decide.
const stripBody = ["ooTimeIsZoneless", "ooServerTime", "fmtAgo", "_hazardStripItem"].map((n) => extractFunction(SRC, n)).join("\n")
  + "\nreturn _hazardStripItem;";
const esc = (x) => String(x).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const strip = new Function("window", "OOI18N", "Date", "esc", "HAZARD_GLYPH", "hazardTypeLabel", "hazardMagLabel", "extLink", stripBody)(
  { OOI18N: { t: (s) => s } }, Object.assign({ t: (s) => s }, OOI18N), Pinned, esc, {}, (x) => x, () => "", () => "");
const when = (html) => (html.match(/· ([^<]*)<\/span>/) || [])[1];
const note = (html) => /title="GDACS gives this time with no time zone\. It is read as UTC/.test(html);
const gd = (time) => strip({ type: "flood", place: "X", source: "gdacs", time });
// Zone-less GDACS value, two hours before NOW in UTC: two hours ago in every reader's zone, with the note.
assert.strictEqual(when(gd("2026-11-29T02:00:00")), "2 h ago", TZ + ": a zone-less GDACS time is read as UTC");
assert.ok(note(gd("2026-11-29T02:00:00")), TZ + ": the zone-less reading carries its method note");
// Explicit zones win and carry no note: 02:00Z, and 11:00+09:00 (the same moment), and 21:00-05:00 the day before.
for (const v of ["2026-11-29T02:00:00Z", "2026-11-29T11:00:00+09:00", "2026-11-28T21:00:00-05:00"]) {
  assert.strictEqual(when(gd(v)), "2 h ago", TZ + ": an explicit zone is kept " + v);
  assert.ok(!note(gd(v)), TZ + ": no UTC-assumption note on " + v);
}
// An offset is not overruled into UTC: 02:00+09:00 is 17:00Z the day before, 11 h before NOW.
assert.strictEqual(when(gd("2026-11-29T02:00:00+09:00")), "11 h ago", TZ + ": +09:00 is not read as UTC");
assert.strictEqual(when(strip({ type: "flood", place: "X", time: "" })), undefined, TZ + ": no time, no clause");
// No asGiven caller remains on these helpers.
assert.strictEqual((SRC.match(/fmt(?:Ago|Relative|DateTime|Local)\([^()]*, true\)/g) || []).length, 0, "no asGiven caller");
assert.strictEqual(SRC.split("function ooServerTime(").length - 1, 1, "exactly one ooServerTime");

console.log("server_time_node_test (" + TZ + "): ok");
