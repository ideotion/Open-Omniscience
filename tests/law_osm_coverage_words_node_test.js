// The Law screen's coverage line is made of the stored counts only (app-gov-law.js), run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// Two different answers of /api/law/status must give two different lines, and the words follow the language.

"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-gov-law.js"), "utf-8");
const at = SRC.indexOf("function _lawCoverageLine(");
assert.ok(at !== -1, "_lawCoverageLine not found -- was it renamed?");
const code = SRC.slice(at, SRC.indexOf("function _renderLawCoverage(", at));
const line = new Function("esc", "fmtNum", "ooCountryCell", code + "; return _lawCoverageLine;")(
  (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;"),
  (n) => String(n),
  (cc) => `<span title="name of ${cc}">${cc}</span>`,
);
const fill = (s, v) => s.replace(/\{(\w+)\}/g, (m, k) => v[k]);
const text = (h) => h.split(/<[^>]*>/).join("");
const en = (s) => text(line(s, fill));

assert.strictEqual(en({ documents: 23, tracked: 4, jurisdictions: { FR: 20, GB: 3 } }),
  "Law documents in the list: 23 · jurisdictions: 2 · with a copy stored: 4 · FR 20 · GB 3");
assert.strictEqual(en({ documents: 1, tracked: 0, jurisdictions: { DE: 1 } }),
  "Law documents in the list: 1 · jurisdictions: 1 · with a copy stored: 0 · DE 1");
assert.strictEqual(en({ documents: 0, tracked: 0, jurisdictions: {} }),
  "Law documents in the list: 0 · jurisdictions: 0 · with a copy stored: 0");

const DE = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "src", "static", "locales", "de.json"), "utf-8"));
const de = text(line({ documents: 2, tracked: 1, jurisdictions: { DE: 2 } }, (s, v) => fill(DE[s], v)));
assert.strictEqual(de, "Rechtsdokumente in der Liste: 2 · Rechtsräume: 1 · mit gespeicherter Kopie: 1 · DE 2");
console.log("law_osm_coverage_words_node_test.js: OK");
