// Row 1465: a chosen set longer than an analysis tab keeps says how many it kept (run by test_article_id_set_row1465.py).
"use strict";
const assert = require("assert");
const src = require("./app_source.js").appJs();
function extract(name) {
  const at = src.indexOf("function " + name + "(");
  assert.ok(at !== -1, name);
  let depth = 0;
  for (let j = src.indexOf(") {", at) + 2; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}" && --depth === 0) return src.slice(at, j + 1);
  }
}
const h = new Function("_AN_IDS_MAX", `let _anTabs = [], _anActiveId = null; const fmtNum = String;
  function _anSpawn(seed) { _anTabs.push(Object.assign({id: "t" + _anTabs.length}, seed)); _anActiveId = "t" + (_anTabs.length - 1); }
  ${extract("openAnalysisForIds")}\n${extract("_anIdsCutText")}
  return {open: openAnalysisForIds, cut: () => _anIdsCutText((s, v) => s.replace(/\\{(\\w+)\\}/g, (m, k) => v[k])), tab: () => _anTabs[_anTabs.length - 1]};`)(3);
h.open([1, 2, 3], "x");
assert.strictEqual(h.cut(), "", "a set that fits says nothing");
h.open([1, 2, 3, 4, 5], "y");
assert.deepStrictEqual(h.tab().ids, [1, 2, 3]);
assert.strictEqual(h.cut(), "Showing the first 3 of 5.");
assert.ok(extract("_anDrawArticles").includes('id="an-art-ids-cut"'));
console.log("article_id_set_node_test.js: OK");
