/**
 * Node test for row 553's PURE renderers (R880 point 4 as ruled 2026-11-29): the library-change notice
 * (app-diagnostics.js) and the import run's library-change lines (app-backup.js). Extracted from the real
 * modules and executed, so what is checked is what the shipped code SAYS.
 *
 * The negative space first: an unread payload, an unchanged one and a count of 0 say nothing; an unread
 * count never shows a number; dates are never named; the button's scope is "full" only when sentiment
 * is among the counts the change feeds.
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";
const APP = require("./app_source.js").appJs();

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }
function test(name, fn) { fn(); passed += 1; console.log("ok  - " + name); }

function extract(head) {
  const at = APP.indexOf(head);
  assert(at !== -1, "could not find " + head);
  let p = 0, i = -1;
  for (let k = at; k < APP.length; k++) {
    const c = APP[k];
    if (c === "(") p++;
    else if (c === ")") { p--; if (p === 0) { i = APP.indexOf("{", k); break; } }
  }
  assert(i !== -1, "could not find the body brace of " + head);
  let depth = 0;
  for (let k = i; k < APP.length; k++) {
    if (APP[k] === "{") depth++;
    else if (APP[k] === "}") { depth--; if (depth === 0) return APP.slice(at, k + 1); }
  }
  assert(false, "unbalanced body for " + head);
}

const src = [
  extract("function ooLibraryChangeLibs("),
  extract("function _libFeedWord("),
  extract("function ooLibraryChangeNotice("),
  extract("function _uxImLibraryLines("),
  "function fmtNum(n){return String(n);}",
  "return { ooLibraryChangeNotice, _uxImLibraryLines, ooLibraryChangeLibs };",
].join("\n");
const mod = new Function(src)();
const t = (s) => s;
const tf = (s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? String(v[k]) : m));
const LIBS = [{ name: "simplemma", before: "1.1.2", after: "1.2.0" }];

test("nothing to say: unread, unchanged, or a mix that is gone", () => {
  assert(mod.ooLibraryChangeNotice(null, t, tf) === null, "null payload");
  assert(mod.ooLibraryChangeNotice({ available: false }, t, tf) === null, "unread payload");
  assert(mod.ooLibraryChangeNotice({ available: true, changed: false, articles: 0 }, t, tf) === null, "unchanged");
  assert(mod.ooLibraryChangeNotice({ available: true, changed: true, articles: 0, libraries: LIBS, feeds: ["keywords"] }, t, tf) === null,
    "a count of 0 means the mix is gone");
});

test("a read count is shown exactly, with the libraries and only the counts they feed", () => {
  const n = mod.ooLibraryChangeNotice({ available: true, changed: true, articles: 1234, libraries: LIBS, feeds: ["keywords"] }, t, tf);
  assert(n.lines.length === 1, "one line");
  assert(n.lines[0].indexOf("1234 articles were analysed with the earlier versions") !== -1, n.lines[0]);
  assert(n.lines[0].indexOf("simplemma 1.1.2 → 1.2.0") !== -1, n.lines[0]);
  assert(/mix both: keywords\.$/.test(n.lines[0]), n.lines[0]);
  assert(n.lines[0].indexOf("date") === -1, "dates are never named");
  assert(n.lines[0].indexOf("update") === -1, "no cause the app cannot know");
  assert(n.scope === "keywords", "keywords alone need only the keyword pass");
});

test("an unread count says so and shows no number", () => {
  const n = mod.ooLibraryChangeNotice({ available: true, changed: true, articles: null, libraries: LIBS, feeds: ["keywords"] }, t, tf);
  assert(n.lines[0].indexOf("could not be read") !== -1, n.lines[0]);
  assert(!/\d+ articles/.test(n.lines[0]), "no number in place of the unread count");
});

test("sentiment needs the full pass; a language change says re-analysis keeps it", () => {
  const n = mod.ooLibraryChangeNotice({ available: true, changed: true, articles: 3,
    libraries: [{ name: "vaderSentiment", before: null, after: "3.3.2" }, { name: "py3langid", before: "0.2", after: "0.3" }],
    feeds: ["sentiment", "languages"] }, t, tf);
  assert(n.scope === "full", "sentiment is only recomputed by a full pass");
  assert(n.lines[0].indexOf("vaderSentiment not installed → 3.3.2") !== -1, n.lines[0]);
  assert(/mix both: sentiment, deduced languages\.$/.test(n.lines[0]), n.lines[0]);
  assert(n.lines.length === 2 && n.lines[1].indexOf("keeps the language already deduced") !== -1, "the language line");
});

test("the import run: a backup analysed with other libraries is said first, by name only", () => {
  const st = { items: [
    { kind: "corpus", state: "done", summary: { report: { plan: { _derived_carry: { differences: { libraries: { articles: 5, names: ["simplemma"] } } } } } } },
    { kind: "corpus", state: "done", summary: { report: { plan: { _derived_carry: { differences: { libraries: { articles: 2, names: ["janome", "simplemma"] } } } } } } },
    { kind: "blobs", state: "done", summary: null },
  ] };
  const out = mod._uxImLibraryLines(st, null, t, tf);
  assert(out.length === 1, "one line for the run");
  assert(out[0].text.indexOf("7 articles in this backup") === 0, out[0].text);
  assert(out[0].text.indexOf("(janome, simplemma)") !== -1, out[0].text);
  assert(out[0].ok === false, "a cost, not a check mark");
  assert(mod._uxImLibraryLines({ items: [] }, null, t, tf).length === 0, "no line without one");
});

test("the boot drain: the count and the libraries, or that the count could not be read", () => {
  const rx = { library_change: { changed: true, articles: 9, libraries: LIBS } };
  const out = mod._uxImLibraryLines({ items: [] }, rx, t, tf);
  assert(out.length === 1 && out[0].text.indexOf("after 9 imported articles were analysed") !== -1, out[0] && out[0].text);
  assert(out[0].text.indexOf("simplemma 1.1.2 → 1.2.0") !== -1, out[0].text);
  const unread = mod._uxImLibraryLines({ items: [] }, { library_change: { changed: true, articles: null, libraries: LIBS } }, t, tf);
  assert(unread[0].text.indexOf("Their number could not be read") !== -1 && !/\d+ imported/.test(unread[0].text), unread[0].text);
  assert(mod._uxImLibraryLines({ items: [] }, { library_change: null }, t, tf).length === 0, "nothing found at boot, nothing said");
});

test("a change only in the language detector offers no button (a re-index keeps each deduction)", () => {
  const n = mod.ooLibraryChangeNotice({ available: true, changed: true, articles: 4,
    libraries: [{ name: "py3langid", before: "0.2", after: "0.3" }], feeds: ["languages"] }, t, tf);
  assert(n.scope === null, "no re-analysis is offered for what it cannot change");
  assert(n.lines.length === 2, "the keeps-the-deduction line is said");
});

test("the dismissal signature is the raw versions, the same in every language", () => {
  const lc = { available: true, changed: true, articles: 1, libraries: [{ name: "vaderSentiment", before: null, after: "3" }], feeds: ["sentiment"] };
  const a = mod.ooLibraryChangeNotice(lc, t, tf).sig;
  const b = mod.ooLibraryChangeNotice(lc, (s) => "«" + s + "»", tf).sig;
  assert(a === b, a + " vs " + b);
});

test("the import run: a library change beside an unreadable engine is not given as a count", () => {
  const st = { items: [
    { kind: "corpus", state: "done", summary: { report: { plan: { _derived_carry: { differences: { libraries: { articles: 500, names: ["simplemma"], unread: 2000 } } } } } } },
  ] };
  const out = mod._uxImLibraryLines(st, null, t, tf);
  assert(out.length === 1 && out[0].text.indexOf("their number could not be read") !== -1, out[0] && out[0].text);
  assert(out[0].text.indexOf("500") === -1, "the partial sum is not shown");
});

test("row 1003: no library named but articles from an unrecorded earlier analysis: the exact count, a full pass offered", () => {
  const p = { available: true, changed: false, articles: 0, libraries: [], feeds: [], earlier_articles: 4321, current_articles: 7, current_engine: "k1-abc" };
  const n = mod.ooLibraryChangeNotice(p, t, tf);
  assert(n && n.lines.length === 2, "two lines");
  assert(n.lines[0].indexOf("may mix both") !== -1 && /Articles with the earlier analysis: 4321\.$/.test(n.lines[0]), n.lines[0]);
  assert(n.lines[1].indexOf("not in this count") !== -1, "the uncounted articles are named");
  assert(n.scope === "full" && n.sig === "earlier:k1-abc", "full pass; the dismissal is for this engine only");
  const none = mod.ooLibraryChangeNotice({ ...p, current_articles: 0 }, t, tf);
  assert(none.lines[0].indexOf("The articles analysed so far") === 0 && none.lines[0].indexOf("may mix both") === -1, "no mix is claimed before one exists: " + none.lines[0]);
  for (const v of [0, null, undefined, -1, "x"]) {
    assert(mod.ooLibraryChangeNotice({ ...p, earlier_articles: v }, t, tf) === null, "nothing for " + v);
  }
  assert(mod.ooLibraryChangeNotice({ available: false, earlier_articles: 9 }, t, tf) === null, "an unread payload says nothing");
});

test("row 1003: a known library change keeps its own notice", () => {
  const n = mod.ooLibraryChangeNotice({ available: true, changed: true, articles: 5, libraries: LIBS, feeds: ["keywords"], earlier_articles: 9 }, t, tf);
  assert(n.lines[0].indexOf("libraries on this computer changed") !== -1, n.lines[0]);
});

console.log(`${passed} passed`);
