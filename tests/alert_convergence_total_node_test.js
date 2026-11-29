// Row 502: the Home Alerts info tier counts every convergence the scan found and says how many it does not list,
// run as the REAL _renderHomeAlerts. Driven by tests/test_alert_convergence_total_row502.py.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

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

const box = { innerHTML: "" };
const tf = (s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
const render = new Function("window", "OOI18N", "$", "esc", "_tfn", "fmtNum", "ooLabelHtml", "ooIsoDateTime", "ooSaidText", "ooSaidHtml", "_hazardStripItem",
  extractFunction(SRC, "_renderHomeAlerts") + "\nreturn _renderHomeAlerts;")(
  { OOI18N: { t: (s) => s } }, { t: (s) => s }, () => box, (s) => String(s), tf, (n) => String(n), (a, b) => a + ": " + b, (s) => s,
  () => "", () => "", () => "<li>hazard</li>");

const conv = (i) => ({ place: "Place " + i, place_country: "fr", distinct_sources: 2, n_articles: 3 });
const page = (tier) => ({ hazards_available: false, tiers: { info: tier } });
const MORE = /(\d+) more space-time convergences are counted here but not listed\./;

// Nine found, five listed: the pill counts nine, the list shows five and names the four it leaves out.
render(page({ count: 9, hazards: [], watches: [], convergences: [1, 2, 3, 4, 5].map(conv), convergences_total: 9 }));
assert.ok(box.innerHTML.includes("Info · 9"), "the tier pill counts every convergence found");
assert.strictEqual((box.innerHTML.match(/Place \d/g) || []).length, 5, "the list stays capped");
assert.strictEqual((box.innerHTML.match(MORE) || [])[1], "4", "the line names the four not listed");

// All listed, or an older server with no total: no line.
render(page({ count: 2, hazards: [], watches: [], convergences: [1, 2].map(conv), convergences_total: 2 }));
assert.ok(!MORE.test(box.innerHTML), "no line when every convergence is listed");
render(page({ count: 2, hazards: [], watches: [], convergences: [1, 2].map(conv) }));
assert.ok(!MORE.test(box.innerHTML), "no line from a payload without a total");

console.log("alert_convergence_total_node_test: ok");
