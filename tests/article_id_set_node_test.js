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

// Narrowing a set reads all of it, 900 ids at a time, and the line about a cut stays: it was taken from the part kept.
(async () => {
  const nop = () => {}, ids = Array.from({ length: 2000 }, (_, i) => i + 1);
  let asked = [], fails = false, answer = null, failLang = false;
  const said = [];
  const tab = { id: "t0", kind: "ids", ids, idsOf: 6000 };
  const env = { _anArtFacetSel: { source: null, language: "fr" }, _anIds: ids.slice(), _anTabs: [tab], _anActiveId: "t0",
    _anRenderStrip: nop, _anSaveTabs: nop, window: {}, _anFilterSummary: () => [], ooLiveHtml: nop,
    $: nop, esc: String, loadAnalysis: nop, anParams: nop, fmtNum: String, toast: (m) => said.push(m),
    api: async (url) => {
      const p = new URL(url, "http://x").searchParams, got = p.get("article_ids").split(",").map(Number);
      asked.push(got.length); if (fails && asked.length > 1) throw new Error("no");
      if (failLang) { if (p.get("facet") === "source") return { article_ids: got.slice(0, 5) }; throw new Error("no"); }
      assert.strictEqual(p.get("facet") + p.get("value"), "languagefr");
      return { article_ids: answer ? answer() : got.filter((n) => n % 2) };
    } };
  const src2 = `${extract("_anIdsCutText")}\nconst _anFacetDrillIds = async ${extract("_anFacetDrillIds")};
    return { apply: async ${extract("anApplyArticlesFilter")}, cut: () => _anIdsCutText((s, v) => v.shown + "/" + v.total),
      ids: () => _anIds, open: (id, set) => { _anActiveId = id; _anIds = set; } };`;
  const f = new Function(...Object.keys(env), src2)(...Object.values(env));
  fails = true; await f.apply();
  assert.deepStrictEqual([tab.ids.length, f.cut()], [2000, "2000/6000"], "a failed read narrows nothing");
  assert.deepStrictEqual(said.splice(0), ["Could not apply that: no"], "and says so");
  env._anArtFacetSel.source = "4"; fails = false; asked = []; failLang = true;
  await f.apply();
  assert.deepStrictEqual([tab.ids.length, said.splice(0).length], [2000, 1], "one filter of two is not applied alone");
  env._anArtFacetSel.source = null; failLang = false;
  fails = false; asked = []; await f.apply();
  assert.deepStrictEqual([asked, tab.ids.length, f.cut()], [[900, 900, 200], 1000, "2000/6000"]);
  await f.apply();
  assert.strictEqual(f.cut(), "2000/6000", "narrowed twice, the part kept is the first one");
  assert.ok(/idsKept: tb\.idsKept/.test(extract("_anSaveTabs")), "a saved tab keeps it");
  answer = () => [];
  await f.apply();
  assert.deepStrictEqual([f.ids().length, tab.ids.length, said], [1000, 1000, ["No matches."]], "narrowed to nothing, the set stays");
  answer = null;
  const going = f.apply(); f.open("t1", [7]); await going;
  assert.deepStrictEqual([f.ids(), tab.ids.length], [[7], 1000], "an answer for a tab left meanwhile is dropped");

  // Row 1475: the Indexed view calls 100 the first whole week, a partly counted one only when there is no other.
  const base = new Function(extract("_indexBase") + "\nreturn _indexBase;")();
  assert.deepStrictEqual([[{ v: 7, part: true }, { v: 0 }, { v: 36 }], [{ v: 7, part: true }], [{ v: 0 }], []].map(base), [36, 7, 1, 1]);
  console.log("article_id_set_node_test.js: OK");
})();
