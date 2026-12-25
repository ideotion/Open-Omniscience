// What scopes a Methods appendix / signed Evidence bundle — run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// /api/reports/methods and /api/reports/evidence have always accepted
// `article_ids | query` (one _select_articles serves both). The client sent only
// `{query}`, so on an id-seeded #an corpus — the exact set behind a Lead, a facet
// drill, anything from openAnalysisForIds — both buttons refused, and refused with
// advice that was false there ("Run a search first" to someone already looking at a
// Lead's articles). The buttons render unconditionally, so the surface claimed a
// capability it declined on click.
//
// Executed rather than grepped, for the reason recorded the same day: a source
// assertion that `article_ids` is MENTIONED survives a resolver that reads the field
// and drops it.

const assert = require("assert");
const APP = require("./app_source.js").appJs();

function extract(name) {
  const at = APP.indexOf("function " + name + "(");
  assert.ok(at !== -1, name + " not found -- was it renamed?");
  const open = APP.indexOf("{", APP.indexOf(")", at));
  let d = 0, j = open;
  for (; j < APP.length; j++) {
    if (APP[j] === "{") d++;
    else if (APP[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return APP.slice(at, j);
}

// $() is the app's id lookup; the two ids this resolver can touch are stubbed.
// Row 1214: a query scope also carries Search's own reading (expansion, cap, senses,
// NEAR) through _reportReading, so the file holds the set Search showed. `lens`, when
// given, stands in for the analysis window's _anApplyLens; `sp` for searchParams().
function build(stubs, lens, sp) {
  const src =
    "const _els = " + JSON.stringify(stubs) + ";\n" +
    "const window = {};\n" +
    "function $(id){ return Object.prototype.hasOwnProperty.call(_els, id)" +
    " ? {textContent: _els[id], value: _els[id]} : null; }\n" +
    (lens ? "const _anApplyLens = " + lens + ";\n" : "") +
    (sp ? "const searchParams = " + sp + ";\n" : "") +
    extract("_reportReading") + "\n" +
    extract("_reportFilters") + "\n" + extract("_withFilters") + "\n" +
    extract("_reportScope") + "\nreturn _reportScope;";
  return new Function(src)();
}
const READ = {expand: true, literal_cap: true};   // the default reading: Search's own

// --- an id-seeded corpus reaches the endpoint that was already waiting for it --- //
const withIds = build({"an-query": "“Rare earth supply”"});
const ids = withIds(new URLSearchParams("article_ids=4,17,102"));
assert.deepStrictEqual(ids.article_ids, [4, 17, 102],
  "the exact article set must travel as article_ids");
assert.ok(!("query" in ids), "an id set must not also claim a query it does not have");
assert.strictEqual(ids.case_name, "Rare earth supply",
  "the corpus's own visible label names the bundle -- never a fabricated name");

// --- the label's typographic quotes are stripped, not carried into the bundle --- //
assert.strictEqual(build({"an-query": '"Plain quotes"'})(
  new URLSearchParams("article_ids=1,2")).case_name, "Plain quotes");

// --- no label is honest silence, never an invented case name ------------------- //
const unlabelled = build({"an-query": ""})(new URLSearchParams("article_ids=9"));
assert.strictEqual(unlabelled.case_name, null,
  "with nothing to name it, the bundle carries no case name rather than a made-up one");
assert.deepStrictEqual(unlabelled.article_ids, [9]);

// --- a query-defined corpus: the query, and (row 1223) the filters beside it ---------- //
const q = build({})(new URLSearchParams("query=lithium+mining&source=x"));
assert.deepStrictEqual(q, Object.assign({query: "lithium mining", case_name: "lithium mining"}, READ, {filters: {source: "x"}}),
  "row 1223: the source filter rides with the query (row 1180 sent the query alone and the file held every source)");
assert.ok(!("article_ids" in q));

// --- the Search tab's own call shapes keep working exactly ---------------------- //
assert.deepStrictEqual(build({q: "cobalt"})(undefined),
  Object.assign({query: "cobalt", case_name: "cobalt"}, READ), "no argument reads the Search tab input");
assert.deepStrictEqual(build({q: "  cobalt  "})(undefined).query, "cobalt");
assert.deepStrictEqual(build({})("typed string"),
  Object.assign({query: "typed string", case_name: "typed string"}, READ), "a bare string still scopes");

// --- row 1214: the lens Search applied travels with the query ------------------- //
const LENS = "(q) => { q.set('expand', 'false'); q.set('literal_cap', 'false'); q.set('ui_lang', 'fr');" +
  " q.append('sense', 'bank:r1'); q.append('sense', 'bat:r2'); return q; }";
assert.deepStrictEqual(build({}, LENS)(new URLSearchParams("query=bank")),
  {query: "bank", case_name: "bank", expand: false, literal_cap: false, ui_lang: "fr", sense: ["bank:r1", "bat:r2"]},
  "expansion off, cap off, language and every pinned sense travel as Search sent them");
assert.deepStrictEqual(build({}, null)(new URLSearchParams("query=x&exact=true&near=12")),
  Object.assign({query: "x", case_name: "x"}, READ, {exact: true, near: 12}),
  "exact mode and an explicit NEAR distance travel too");
assert.deepStrictEqual(build({}, null)(new URLSearchParams("query=x&near=abc")),
  Object.assign({query: "x", case_name: "x"}, READ), "an unparsable NEAR is not sent");
// the Search tab (no argument) reads through searchParams(), not a bare query
const SP = "() => new URLSearchParams('query=cobalt&exact=1')";
assert.deepStrictEqual(build({q: "cobalt"}, null, SP)(undefined),
  Object.assign({query: "cobalt", case_name: "cobalt"}, READ, {exact: true}));

// --- nothing to scope returns null, so the CALLER owns its own message ---------- //
assert.strictEqual(build({q: ""})(undefined), null);
assert.strictEqual(build({q: "   "})(undefined), null);
assert.strictEqual(build({})(new URLSearchParams("source=reuters")), null,
  "filters alone scope nothing -- a source filter is not a corpus");
assert.strictEqual(build({})(new URLSearchParams("query=")), null);

// --- a malformed id list does not silently become an empty set ------------------ //
assert.strictEqual(build({})(new URLSearchParams("article_ids=,,")), null,
  "no parsable id and no query is nothing to scope -- never an empty bundle");
assert.deepStrictEqual(
  build({"an-query": "x"})(new URLSearchParams("article_ids=5,bad,7")).article_ids, [5, 7],
  "unparsable entries are dropped, the real ids still travel");

// --- row 1223 (R1091): the filters beside the query travel with it, so the file holds the set the reader saw ----- //
const SPF = "() => new URLSearchParams('query=cobalt&source=Reuters&language=fr&start_date=2024-01-01&end_date=2024-03-31')";
assert.deepStrictEqual(build({q: "cobalt"}, null, SPF)(undefined),
  Object.assign({query: "cobalt", case_name: "cobalt"}, READ,
    {filters: {source: "Reuters", language: "fr", start_date: "2024-01-01", end_date: "2024-03-31"}}),
  "the Search tab's source, language and dates are carried, under the names /api/articles reads");
const an = build({})(new URLSearchParams("query=cobalt&langs=fr,de&lang_basis=asserted&sources=3,7&countries=FR" +
  "&regions=Europe&collected_from=2024-01-01&collected_to=2024-02-01&words_min=100&words_max=900&sentiment=negative" +
  "&mentions_from=2023-01-01&mentions_to=2023-12-31&include_quarantined=true&sort_by=date&sort_dir=asc&near=4"));
assert.deepStrictEqual(an.filters, {langs: "fr,de", lang_basis: "asserted", sources: "3,7", countries: "FR",
  regions: "Europe", collected_from: "2024-01-01", collected_to: "2024-02-01", words_min: 100, words_max: 900,
  sentiment: "negative", mentions_from: "2023-01-01", mentions_to: "2023-12-31", include_quarantined: true},
  "the analysis window's advanced set is carried whole (include-quarantined too, for the server to refuse)");
assert.ok(!("sort_by" in an.filters) && !("near" in an.filters), "order and the reading are not filters");
assert.ok(!("filters" in build({})(new URLSearchParams("query=cobalt&source=&language= "))),
  "an empty filter is no filter: the scope carries none");
assert.strictEqual(build({})(new URLSearchParams("query=x&words_min=abc")).filters.words_min, "abc",
  "a value that is not a number goes to the server to refuse, never silently dropped");
assert.ok(!("filters" in build({"an-query": "x"})(new URLSearchParams("article_ids=4&source=Reuters"))),
  "an id set is exported as listed: no filter rides with it");
// row 1335: but the "Show" choice narrows both kinds of scope, as it narrows the list
assert.deepStrictEqual(build({"an-query": "x"})(new URLSearchParams("article_ids=4&source=Reuters&provenance=cited")),
  {article_ids: [4], case_name: "x", filters: {provenance: "cited"}});
assert.deepStrictEqual(build({})(new URLSearchParams("query=x&provenance=wikipedia")).filters, {provenance: "wikipedia"});
{
  // row 1465: and the list's order, so a file is in the order the list shows
  const run = (kind, sort, byKeyword) => new Function("const _anProvenance = " + JSON.stringify(kind) + ", _anKwSort = " + !!byKeyword + ";\n" +
    "function $(id) { return {value: id === 'an-adv-sort' ? " + JSON.stringify(sort || "") + " : 'asc'}; }\n" +
    "function anParams() { return new URLSearchParams('query=x&langs=fr'); }\n" + extract("_anListSort") + "\n" + extract("anExportParams") +
    "\nreturn anExportParams().toString();")();
  assert.strictEqual(run("cited"), "query=x&langs=fr&provenance=cited");
  assert.strictEqual(run(""), "query=x&langs=fr", "All adds nothing");
  assert.strictEqual(run("", "title"), "query=x&langs=fr&sort_by=title&sort_dir=asc");
  assert.strictEqual(run("", "", true), "query=x&langs=fr&sort_by=keyword_count&sort_dir=desc");
  // the choice is named beside the buttons, hidden under All, and drawn through ooLive so a language switch redraws it
  const paint = (kind) => new Function("const _anProvenance = " + JSON.stringify(kind) + ", el = {}, window = {};\n" +
    "function $(id) { return id === 'an-export-show' ? el : null; }\n" +
    "function ooLive(e, render) { e.live = render; }\nfunction ooLabelText(l, v) { return l + ': ' + v; }\n" +
    extract("_anShowKinds") + "\n" + extract("_anPaintExportShow") + "\n_anPaintExportShow(); return el;")();
  assert.deepStrictEqual([paint("cited").hidden, paint("cited").live()], [false, "Show: Cited sources"]);
  assert.deepStrictEqual([paint("").hidden, paint("").live()], [true, ""]);
}

// --- the keys sent are every filter the analysis window's builder can set (read o1): a filter added there later and
// not here would make the file wider than the view, which the server cannot see --- //
{
  const ANA = require("fs").readFileSync(require("path").join(__dirname, "..", "src", "static", "app-analysis.js"), "utf-8");
  const m = /const ADV_KEYS = (\[[^\]]*\]);/.exec(ANA);
  assert.ok(m, "ADV_KEYS not found in app-analysis.js -- was it renamed?");
  const adv = new Function("return " + m[1])().filter((k) => k !== "exact" && k !== "near");
  const sent = build({})(new URLSearchParams("query=x&" + adv.map((k) => k + "=" + (k.startsWith("words") ? "1" : "true")).join("&"))).filters;
  assert.deepStrictEqual(Object.keys(sent).sort(), adv.slice().sort(),
    "every advanced-search filter (ADV_KEYS but the reading's exact and near) is sent with an export");
}

console.log("report_scope_node_test: all assertions passed");
