/**
 * Row 1668: both restore results say why Ollama models were not written, one whole sentence for each reason, and that they went
 * to the app's own folder, in each of the twelve languages.
 *
 * Both functions are EXTRACTED FROM THE SHIPPED SOURCE and run with the REAL locale files.
 * Run by tests/test_ollama_restore_target_row1668.py (and standalone).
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

const HEAD = "Restore incomplete — Ollama models not restored, or not all of them, because ";
const WHY = {
  "not-writable": HEAD + "this app cannot write to their folder",
  "no-space": HEAD + "the disk is full",
  "write-failed": HEAD + "their folder could not be used",
  "not-a-folder": HEAD + "their folder could not be used",
  "unresolved": HEAD + "their folder could not be used",
};
const WENT = "The Ollama models were put into the app's own model folder (models/ollama in your data folder). This app cannot write to another folder of Ollama models on this computer: if your Ollama does not list the restored models, it reads that other folder. To use them, let the app run Ollama itself (Settings → AI).";
const OTHER = "Restore incomplete — models not restored, because another folder of Ollama models on this computer, which this app cannot write to, has a different model of that name";
const rel = "manifests/registry.ollama.ai/library/m/latest";
for (const file of fs.readdirSync(path.join(STATIC, "locales"))) {
  const lang = file.replace(".json", "");
  const cat = JSON.parse(read("locales", file));
  const t = (k) => (cat[k] != null ? cat[k] : k);
  const tf = (s, v) => String(t(s)).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
  const OOI18N = { t, tf };
  for (const k of [...Object.values(WHY), WENT, OTHER]) assert(lang === "en" || t(k) !== k, lang + ": not translated: " + k);
  // eslint-disable-next-line no-new-func
  const [folder, artifact] = new Function("window", "OOI18N", "esc", "fmtNum",
    [extract("ooLabelText", CORE), extract("_hfTargetWhy", SRC), extract("_fbRefusalLines", SRC), extract("_uxImArtifactFileLines", SRC),
      "return [_fbRefusalLines, _uxImArtifactFileLines];"].join("\n"))({ OOI18N }, OOI18N, String, (n) => String(n));
  for (const [code, line] of Object.entries(WHY)) {
    const one = folder({ refused_targets: { models: code } }), two = artifact({ refused_targets: { models: code } }, t);
    assert(JSON.stringify(one) === JSON.stringify([t(line)]) && JSON.stringify(two.lines) === JSON.stringify([t(line)]), lang + ": " + code + ": " + JSON.stringify([one, two]));
    assert(two.incomplete === true, lang + ": the artifact restore is not called incomplete");
  }
  const went = artifact({ models_beside_another: true }, t);
  assert(JSON.stringify([folder({ models_beside_another: true }), went.lines]) === JSON.stringify([[t(WENT)], [t(WENT)]]) && !went.incomplete, lang + ": where they went");
  const two = artifact({ refused_other_model_total: 1, refused: [{ category: "models", rel, why: "another model of that name elsewhere" }] }, t);
  for (const lines of [folder({ refused_other_model: 1, refused_other_model_list: [{ category: "models", rel }] }), two.lines]) {
    assert(lines.length === 1 && lines[0].includes(t(OTHER)) && lines[0].includes("models/" + rel), lang + ": another model of that name: " + JSON.stringify(lines));
  }
  assert(two.incomplete === true, lang + ": a model left out and the artifact restore is not called incomplete");
  assert(folder({ models_beside_another: false }).length === 0 && artifact({}, t).lines.length === 0, lang + ": a clean restore says something");
}
console.log("ok");
