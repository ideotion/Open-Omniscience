/**
 * A model that a closed folder of the live store may already hold is not placed, and both restore results say so in the
 * page's language, with the count and the names, and call the restore incomplete.
 *
 * Both functions are EXTRACTED FROM THE SHIPPED SOURCE and run with the REAL locale files.
 * Run by tests/test_ollama_manifests_v2.py (and standalone).
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";

const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "src", "static");
const read = (...p) => fs.readFileSync(path.join(STATIC, ...p), "utf-8");
const SRC = read("app-backup.js"), CORE = read("app-core.js");

function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }

function extract(name, src) {
  const at = src.indexOf("function " + name + "(");
  assert(at !== -1, "could not find " + name);
  const i = src.indexOf("{", src.indexOf(")", at));
  let depth = 0;
  for (let j = i; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}" && --depth === 0) return src.slice(at, j + 1);
  }
  assert(false, "unbalanced braces extracting " + name);
}

const MAIN = "Restore incomplete — models not restored, because a model of that name may already be in a folder of Ollama's models on this computer that this app is not allowed to open";
const REMEDY = "Let the app read that folder, then import again";
const rel = "manifests-v2/ollama.com/library/m/latest";
for (const lang of ["en", "fr", "ar", "ja"]) {
  const cat = JSON.parse(read("locales", lang + ".json"));
  const t = (k) => (cat[k] != null ? cat[k] : k);
  const tf = (s, v) => String(t(s)).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
  const OOI18N = { t, tf };
  assert(lang === "en" || (t(MAIN) !== MAIN && t(REMEDY) !== REMEDY), lang + ": a line is not translated");
  // eslint-disable-next-line no-new-func
  const [folder, artifact] = new Function("window", "OOI18N", "esc", "fmtNum",
    [extract("ooLabelText", CORE), extract("_fbRefusalLines", SRC), extract("_uxImArtifactFileLines", SRC),
      "return [_fbRefusalLines, _uxImArtifactFileLines];"].join("\n"))({ OOI18N }, OOI18N, String, (n) => String(n));
  const one = folder({ refused_closed: 9, refused_closed_list: [{ category: "models", rel }] });
  const two = artifact({ refused_closed_total: 9, refused: [{ category: "models", rel, why: "perhaps in a closed model folder" }], incomplete: true }, t);
  assert(two.incomplete === true, lang + ": the artifact restore is not called incomplete");
  // An artifact's second import is skipped as already merged, so "import again" is said for a folder only.
  assert(one.length === 2 && one.pop() === t(REMEDY), lang + ": the folder restore does not say what to do");
  for (const lines of [one, two.lines]) {
    assert(lines.length === 1, lang + ": expected one line, got " + JSON.stringify(lines));
    assert(lines[0].includes(t(MAIN)) && lines[0].includes("9") && lines[0].includes("models/" + rel), lang + ": " + lines[0]);
    assert(lines[0].includes(tf("+ {n} more (not shown)", { n: 8 })), lang + ": the names left out are not counted: " + lines[0]);
  }
  assert(folder({ refused_closed: 0 }).length === 0 && artifact({}, t).lines.length === 0, lang + ": a clean restore says something");
}
console.log("ok");
