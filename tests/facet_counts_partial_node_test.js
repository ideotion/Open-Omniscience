// Row 1143 (R1077 (1), R864's treatment): facet chip counts made within part of the matches are said as lower bounds.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// The functions are EXTRACTED from the shipped modules and run as real code, so a renamed or broken one fails here.

"use strict";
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

const partialOf = new Function(extract("_anCountPartial") + "; return _anCountPartial;")();
assert.strictEqual(partialOf({corpus_n: 900, corpus_total: 4000, total_exact: true}), true);   // read fewer than matched
assert.strictEqual(partialOf({corpus_n: 300, corpus_total: 300, total_exact: false}), true);   // the total is a lower bound
assert.strictEqual(partialOf({corpus_n: 300, corpus_total: 300, total_exact: true}), false);   // every match read
assert.strictEqual(partialOf(null), false);

const chips = (data) => new Function("_anArtFacetData", "_anArtFacetSel", "esc", "ooLangCell", "_anCtlLabel", "window",
  extract("_anArtFacetChipsHtml") + "; return _anArtFacetChipsHtml();")(
  data, {source: "", language: ""}, (s) => String(s), (l) => l, (s) => s, {});
const rows = {sources: [{source_id: 1, name: "A", n: 12}], languages: [{language: "en", n: 40}]};
const cut = chips({...rows, partial: true, corpusN: 900});
assert.ok(cut.includes("≥12") && cut.includes("≥40"), cut);
assert.ok(cut.includes("an-art-facets-partial") && cut.includes("Counted among the 900 most relevant matched articles only"), cut);
const whole = chips({...rows, partial: false, corpusN: 52});
assert.ok(!whole.includes("≥") && !whole.includes("an-art-facets-partial"), whole);

// The drill's label says the same, through the list's own key.
const drill = extract("branchByFacet");
assert.ok(drill.includes('_anCountPartial(d) ? tf("At least {n} articles"'), "the drill label marks a lower bound");
console.log("facet_counts_partial_node_test: ok");
