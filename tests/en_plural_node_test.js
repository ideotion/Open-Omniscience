// Row 510: an English reader gets the English plural form, on every en.json value that has one. Run as the shipped
// engine (the plural block, t() and tf() EXTRACTED from i18n.js). Driven by tests/test_en_plural_row510.py.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const I18N = fs.readFileSync(path.join(__dirname, "..", "src", "static", "i18n.js"), "utf-8");
const { pluralBlock } = require("./i18n_engine_node.js");
const EN = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "src", "static", "locales", "en.json"), "utf-8"));

function extract(name) {
  const at = I18N.indexOf("function " + name + "(");
  assert.ok(at !== -1, name + " not found -- was it renamed?");
  const open = I18N.indexOf("{", I18N.indexOf(")", at));
  let d = 0, j = open;
  for (; j < I18N.length; j++) {
    if (I18N[j] === "{") d++;
    else if (I18N[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return I18N.slice(at, j);
}
let lang = "en";
const E = new Function("map", "current", "EN", pluralBlock() + "\n" + ["t", "tf"].map(extract).join("\n")
  + "\nsetEnPlurals(EN); return { t: t, tf: tf, pluralForms: pluralForms, setEnPlurals: setEnPlurals };")({}, () => lang, EN);

const MARK = /\[(zero|one|two|few|many|other)\]/;
const keys = Object.keys(EN).filter((k) => k !== "_meta" && typeof EN[k] === "string" && EN[k].charAt(0) === "[");
assert.ok(keys.length >= 13, "the en.json plural values are found (" + keys.length + ")");
const rules = new Intl.PluralRules("en");
for (const k of keys) {
  const forms = E.pluralForms(EN[k]);
  assert.ok(forms, "en.json value is a well-formed plural value with [other]: " + k);
  for (const cat of Object.keys(forms)) assert.ok(cat === "one" || cat === "other", "English has only one/other: " + k);
  for (const n of [0, 1, 2, 5, 21, 1000]) {
    const got = E.tf(k, { n: n, count: n });
    assert.ok(!MARK.test(got), "no raw marker reaches an English reader: " + k + " n=" + n);
    const want = (forms[rules.select(n)] != null ? forms[rules.select(n)] : forms.other).replace(/\{(\w+)\}/g, (m, v) => v === "n" || v === "count" ? String(n) : m);
    assert.strictEqual(got.replace(/\{(\w+)\}/g, "{}"), want.replace(/\{(\w+)\}/g, "{}"), "English form for n=" + n + ": " + k);
  }
  // t() (and so the DOM walker's English) is unchanged: English text is its own key.
  assert.strictEqual(E.t(k), k, "t() is unchanged for English: " + k);
}

// The case that started it.
const conv = "{n} more space-time convergences are counted here but not listed.";
assert.strictEqual(E.tf(conv, { n: 1 }), "1 more space-time convergence is counted here but not listed.");
assert.strictEqual(E.tf(conv, { n: 4 }), "4 more space-time convergences are counted here but not listed.");
// A key with no plural value reads as before.
assert.strictEqual(E.tf("{n} mentions", { n: 1 }), "1 mentions");
// Another language never takes the English forms: an untranslated key falls back to the English template.
lang = "fr";
assert.strictEqual(E.tf(conv, { n: 1 }), "1 more space-time convergences are counted here but not listed.");
// No en.json (offline first load, a failed fetch): the English template, as before.
lang = "en"; E.setEnPlurals(null);
assert.strictEqual(E.tf(conv, { n: 1 }), "1 more space-time convergences are counted here but not listed.");

// Wiring: English loads the plural values on boot and on a switch, and nothing else reads them.
assert.ok(/if \(code === "en"\) \{ map = \{\}; meta = \{\}; await loadEnPlurals\(\); \}/.test(I18N), "setLang('en') loads them");
assert.ok(/else \{ loadEnPlurals\(\)\.then\(_enPluralsArrived\); \}/.test(extract("init")), "init loads them for English without waiting");
assert.ok(/lang: "en", boot: true/.test(extract("_enPluralsArrived")) && /current\(\) !== "en"/.test(extract("_enPluralsArrived")),
  "when they arrive, an English boot sends the boot langchange so early surfaces repaint");
assert.ok(!/await loadEnPlurals/.test(extract("init")), "an English first paint never waits for en.json");
assert.strictEqual((I18N.match(/enPlural\(/g) || []).length, 2, "one definition, one reader (tf)");
assert.ok(extract("tf").includes("enPlural(s)") && !extract("t").includes("enPl"), "tf reads them, t does not");

console.log("en_plural_node_test: ok (" + keys.length + " values)");
