// S08-02 S2 / R1085: the KPI BARS in Settings → Diagnostics, run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// The refusals a diff does not show: a measure no run recorded reads "not measured yet" (never 0, never a number); a bar
// is drawn as a number only when the snapshot carries one WITH its provenance, which rides the hover; otherwise "no bar set
// yet"; the method rides a hover title; the caveat line is visible; K13's blocks each get their own line and their own
// bar; hostile strings are escaped. The functions are EXTRACTED from the shipped module, never re-typed.

const assert = require("assert");
const APP = require("./app_source.js").appJs();

function extract(name) {
  const at = APP.indexOf("function " + name + "(");
  assert.ok(at !== -1, name + " not found -- was it renamed?");
  let i = APP.indexOf("(", at), depth = 0;
  for (; i < APP.length; i++) {
    if (APP[i] === "(") depth++;
    else if (APP[i] === ")") { depth--; if (depth === 0) { i++; break; } }
  }
  const open = APP.indexOf("{", i);
  let d = 0, j = open;
  for (; j < APP.length; j++) {
    if (APP[j] === "{") d++;
    else if (APP[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return APP.slice(at, j);
}
function constDecl(name) {
  const at = APP.indexOf("const " + name + " = {");
  assert.ok(at !== -1, name + " not found");
  let d = 0, j = APP.indexOf("{", at);
  for (; j < APP.length; j++) {
    if (APP[j] === "{") d++;
    else if (APP[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return APP.slice(at, j) + ";";
}

const src = constDecl("_KPI_VERDICT") + constDecl("_KPI_VERTICAL") + extract("kpiFramesText") + extract("_kpiBarCell") + extract("_kpiRecordedCell")
  + extract("kpiBarsHtml") + "\nreturn kpiBarsHtml;";
const kpiBarsHtml = new Function(src)();

const esc = s => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const H = {
  t: s => s,
  tf: (s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m),
  esc, fmt: v => String(v), date: v => String(v).slice(0, 10), label: (l, v) => l + ": " + v,
};
const text = html => html.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ");

// 1. Nothing recorded: "not measured yet", no bar, never a number; the method is a hover title; the caveat is visible.
const nm = {id: "K5", name: "Keyword noise", value: null, n: null, as_of: null, verdict: "not-measurable-here",
  target: "pending-ruling-V1-6", bar: null, method: "no keyword-engine run has recorded its list"};
let html = kpiBarsHtml({metrics: [nm], caveat: "NO composite"}, H);
let txt = text(html);
assert.ok(txt.includes("K5 Keyword noise"), txt);
assert.ok(txt.includes("KPI bar: no bar set yet"), txt);
assert.ok(txt.includes("value: not measured yet · not measurable here"), txt);
assert.ok(!/\b0\b/.test(txt.replace("K5", "")), "nothing recorded is never drawn as 0: " + txt);
assert.ok(html.includes('title="no keyword-engine run has recorded its list"'), "the method rides a hover title");
assert.ok(html.includes('title="A bar is set only from values that real runs recorded, never from a guess."'));
assert.ok(/<div class="card-caveat"[^>]*>Each measure stands alone/.test(html), "the caveat line is visible");
// A target that is still a ruling is never drawn as if it were a bar.
assert.ok(!txt.includes("pending-ruling"), txt);

// 2. A recorded value with no bar: the value, n and date beside "no bar set yet".
const rec = {id: "K7", name: "Date recall", value: 0.62, n: 1500, as_of: "2026-12-01T10:00:00+00:00", bar: null,
  verdict: "measured-no-bar", target: "pending-ruling-V1-6", method: "share of articles"};
txt = text(kpiBarsHtml({metrics: [rec]}, H));
assert.ok(txt.includes("KPI bar: no bar set yet · value: 0.62 · n = 1500 · as of: 2026-12-01 · measured, no target set yet"), txt);

// 3. A bar set from a recorded run: the number, its unit, and the run it came from on hover.
const barred = Object.assign({}, rec, {bar: {value: 0.6, unit: "share", provenance: {run: "dates-2026-12-01",
  corpus: "the maintainer's corpus", date: "2026-12-01", machine: "reference VM", release: "0.7.0"}}});
html = kpiBarsHtml({metrics: [barred]}, H);
txt = text(html);
assert.ok(txt.includes("KPI bar: 0.6 share · value: 0.62 · n = 1500 · as of: 2026-12-01 · not judged against this bar yet"), txt);
assert.ok(!txt.includes("no target set yet"), "a set bar never sits beside \"no target set yet\"");
assert.ok(html.includes("title=\"Set from the run dates-2026-12-01 on the maintainer&#39;s corpus, 2026-12-01, on reference VM (0.7.0).\""), html);
// A bar without provenance is refused, drawn as no bar at all.
const unproven = Object.assign({}, rec, {bar: {value: 0.6, unit: "share"}});
assert.ok(text(kpiBarsHtml({metrics: [unproven]}, H)).includes("KPI bar: no bar set yet"));
const nanBar = Object.assign({}, rec, {bar: {value: "0.6", provenance: barred.bar.provenance}});
assert.ok(text(kpiBarsHtml({metrics: [nanBar]}, H)).includes("KPI bar: no bar set yet"), "a bar that is not a number is refused");

// 4. K13: each lane and vertical on its own line with its own bar; not recorded reads "not measured yet".
const k13 = {id: "K13", name: "Vertical coverage", value: 1, n: 3, as_of: "2026-11-18", verdict: "measured-no-bar",
  target: "pending", bar: null, method: "1 of the 3", verticals: [
    {vertical: "law", state: "recorded", as_of: "2026-11-18T10:00:00+00:00", bar: null, method: "the law report"},
    {vertical: "osm", state: "not-measured", bar: null, reason: "no OpenStreetMap country has been cut"},
    {vertical: "wiki", state: "recorded", bar: {value: 40, unit: "editions", provenance: {run: "r", corpus: "c",
      date: "2026-12-02", machine: "m", release: "0.7.0"}}, method: "the wiki report"},
  ]};
html = kpiBarsHtml({metrics: [k13]}, H);
txt = text(html);
assert.ok(txt.includes("Law · KPI bar: no bar set yet · recorded: 2026-11-18"), txt);
assert.ok(txt.includes("OpenStreetMap · KPI bar: no bar set yet · value: not measured yet"), txt);
assert.ok(txt.includes("Wikipedia · KPI bar: 40 editions · recorded"), txt);
assert.ok(html.includes('title="no OpenStreetMap country has been cut"'), "a block's reason rides its hover");
assert.ok(html.includes('title="the law report"'));


// 4b. A measure the V1 board already judges against a stated target shows THAT target as its bar, with its verdict, never
// "no bar set yet" (the System tab shows the same target for the same snapshot).
const ruled = {id: "K11", name: "i18n completeness", value: 100, n: 12, as_of: null, verdict: "green", bar: null,
  target: "min 100% ×12", method: "minimum locale key-coverage"};
html = kpiBarsHtml({metrics: [ruled]}, H);
txt = text(html);
assert.ok(txt.includes("target: min 100% ×12 · value: 100 · n = 12 · meets its target"), txt);
assert.ok(!txt.includes("KPI bar"), "a stated target is never drawn as a bar a run set");
assert.ok(!txt.includes("no bar set yet"), txt);
assert.ok(html.includes('title="The target the V1 board states for this measure."'));
// A K13 block with no method has an EMPTY title of its own, so its parent's method never shows on it.
html = kpiBarsHtml({metrics: [{id: "K13", name: "V", value: null, verdict: "not-measurable-here", target: "pending-ruling-V1-6",
  method: "PARENT", verticals: [{vertical: "climate", state: "not-measured"}]}]}, H);
assert.ok(/<div class="kpi-bar-block"[^>]*title=""/.test(html), html);

// 4b. A run that recorded its sample but no value: n and the date still show, the value reads "not measured yet".
txt = text(kpiBarsHtml({metrics: [{id: "K8", name: "S", value: null, n: 0, as_of: "2026-12-02T00:00:00+00:00",
  verdict: "not-measurable-here", target: "pending-ruling-V1-6"}]}, H));
assert.ok(txt.includes("value: not measured yet · n = 0 · as of: 2026-12-02"), txt);

// 5. No metrics: an honest line, never an empty div.
assert.ok(text(kpiBarsHtml({}, H)).includes("No measures could be read."));
assert.ok(text(kpiBarsHtml(null, H)).includes("No measures could be read."));

// 6. Hostile strings are escaped.
html = kpiBarsHtml({metrics: [{id: "<b>", name: "<img src=x onerror=1>", value: null, method: '"><script>',
  bar: {value: 1, unit: "<u>", provenance: {run: "<s>", corpus: "c", date: "d", machine: "m", release: "r"}}}]}, H);
for (const raw of ["<img", "<script", "<u>", "<s>", "<b><"]) assert.ok(!html.toLowerCase().includes(raw), raw + " " + html);

console.log("kpi bars: all assertions passed");
