// Row 1364: what the page asks a local-model run to cover, run as REAL code from the shipped modules.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

"use strict";
const assert = require("assert");
const APP = require("./app_source.js").appJs();

function extract(name) {
  const at0 = APP.search(new RegExp("(?:async )?function " + name + "\\("));
  assert.ok(at0 !== -1, name + " not found -- was it renamed?");
  const open = APP.indexOf("{", APP.indexOf(")", at0));
  let d = 0, j = open;
  for (; j < APP.length; j++) {
    if (APP[j] === "{") d++;
    else if (APP[j] === "}" && --d === 0) { j++; break; }
  }
  return APP.slice(at0, j) + "\n";
}

const select = (params, lens) => new Function("anParams", "searchParams", "_anApplyLens", "window",
  ["_bulkParams", "_bulkSelection", "_reportReading", "_reportFilters"].map(extract).join("")
  + "return _bulkSelection('an');")(() => new URLSearchParams(params), () => { throw new Error("the other surface was read"); },
  (p) => { const q = new URLSearchParams(p); for (const [k, v] of Object.entries(lens || {})) q.set(k, v); return q; }, {});

// Every filter the page can carry goes along: the same ones the exports send, none dropped.
const all = { source: "Wire", language: "fr", start_date: "2024-01-01", end_date: "2024-12-31", langs: "fr,de", lang_basis: "asserted",
  sources: "3,4", countries: "FR", regions: "europe", collected_from: "2024-02-01", collected_to: "2024-03-01", words_min: "10",
  words_max: "900", sentiment: "negative", mentions_from: "1945-01-01", mentions_to: "1946-01-01", include_quarantined: "true" };
const sent = select({ query: " harbour ", ...all, near: "7", sort_by: "words" }, { expand: "false", ui_lang: "fr" });
assert.strictEqual(sent.query, "harbour");
assert.deepStrictEqual(sent.scope.filters, { ...all, words_min: 10, words_max: 900, include_quarantined: true });
assert.deepStrictEqual([sent.scope.expand, sent.scope.ui_lang, sent.scope.near], [false, "fr", 7]);
assert.deepStrictEqual(Object.keys(sent).sort(), ["query", "scope"], "a filter beside the scope would be refused");
// Filters alone choose articles; two of them alone, or nothing, do not.
assert.deepStrictEqual(select({ langs: "fr" }).scope.filters, { langs: "fr" });
assert.ok(!("query" in select({ langs: "fr" })));
for (const none of [{}, { query: "  " }, { lang_basis: "asserted" }, { include_quarantined: "true" }, { words_min: "0" }, { sort_by: "words" }]) {
  assert.strictEqual(select(none), null, JSON.stringify(none));
}
// A listed set goes as its ids and nothing else.
assert.deepStrictEqual(select({ article_ids: "5,9" }), { article_ids: [5, 9] });
// Both run paths, and both panels, ask this one function.
for (const [fn, n] of [["bulkLlmRun", 1], ["aiRunPromptStart", 1], ["bulkLlm", 1], ["aiRunPrompt", 1]]) {
  const body = extract(fn);
  assert.strictEqual(body.split("_bulkSelection(ctx)").length - 1, n, fn);
  assert.ok(!body.includes("_bulkParams("), fn + " reads the parameters by itself");
}
console.log("run_selection_node_test.js: OK");
