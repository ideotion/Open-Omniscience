/**
 * Row 730: the restore summary has a sentence for each of two results it used to pass over: a file changed
 * by another program after it was placed, and a file placed but not read again.
 *
 * _fbRefusalLines is EXTRACTED FROM THE SHIPPED SOURCE and run with the REAL locale files.
 * Run by tests/test_restore_placed_row730.py (and standalone).
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";

const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "src", "static");
const SRC = fs.readFileSync(path.join(STATIC, "app-backup.js"), "utf-8");
const CORE = fs.readFileSync(path.join(STATIC, "app-core.js"), "utf-8");
const LOCALES = fs.readdirSync(path.join(STATIC, "locales")).filter((f) => /^[a-z]{2}\.json$/.test(f)).map((f) => f.slice(0, 2)).sort();
const LOCALE = (code) => JSON.parse(fs.readFileSync(path.join(STATIC, "locales", code + ".json"), "utf-8"));

function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }

function extract(name, src) {
  const head = "function " + name + "(";
  const at = src.indexOf(head);
  assert(at !== -1, "could not find " + head);
  const i = src.indexOf("{", src.indexOf(")", at));
  let depth = 0;
  for (let j = i; j < src.length; j++) {
    if (src[j] === "{") depth++;
    else if (src[j] === "}") { depth--; if (depth === 0) return src.slice(at, j + 1); }
  }
  assert(false, "unbalanced braces extracting " + name);
}

const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
// The three sentences, word for word as approved (2026-12-02).
const CHANGED = "Restore incomplete — some files were changed by another program after they were placed. They were left as found and are not counted as restored.";
const NOT_READ = "Restore incomplete — some files were placed but could not be read again to check them. They were left in place and are not counted as restored.";

assert(LOCALES.length === 12, "expected 12 locales, found " + LOCALES.length);
for (const lang of LOCALES) {
  const cat = LOCALE(lang);
  const t = (k) => (cat[k] != null ? cat[k] : k);
  const tf = (s, v) => String(t(s)).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
  const OOI18N = { t, tf };
  // eslint-disable-next-line no-new-func
  const lines = new Function("window", "OOI18N", "esc", "fmtNum",
    [extract("ooLabelText", CORE), extract("_fbRefusalLines", SRC), "return _fbRefusalLines;"].join("\n"))(
    { OOI18N }, OOI18N, esc, (n) => String(n));
  for (const key of [CHANGED, NOT_READ]) {
    assert(typeof cat[key] === "string" && cat[key].trim(), lang + ": no text for: " + key);
    assert(lang === "en" ? cat[key] === key : cat[key] !== key, lang + ": not translated (or English changed): " + key);
  }

  // (a) changed after placing: its own line, the count over every file, the named few, the remainder stated.
  const a = lines({ restored: 4, changed_after_placing: 3, changed_after_placing_list: [{ category: "wiki_dumps", rel: "a.bz2" }] });
  assert(a.length === 1 && a[0].startsWith(t(CHANGED)), lang + ": changed-after-placing line: " + JSON.stringify(a));
  assert(a[0].includes(tf("{n} files", { n: "3" })) && a[0].includes("wiki_dumps/a.bz2")
    && a[0].includes(tf("+ {n} more (not shown)", { n: 2 })), lang + ": changed-after-placing count or names: " + a[0]);

  // (b) placed, not read again: its own line; one file takes the singular frame; a count with no names still shows.
  const b = lines({ placed_not_read_back: 1, placed_not_read_back_list: [{ category: "models", rel: "blobs/x", why: "vanished" }],
    placed_not_read_back_by_why: { vanished: 1 } });
  assert(b.length === 1 && b[0].startsWith(t(NOT_READ)), lang + ": not-read-back line: " + JSON.stringify(b));
  assert(b[0].includes(tf("{n} file", { n: "1" })) && b[0].includes("models/blobs/x"), lang + ": not-read-back count or name: " + b[0]);
  const bare = lines({ placed_not_read_back: 7 });
  assert(bare.length === 1 && bare[0] === t(NOT_READ) + " " + tf("{n} files", { n: "7" }), lang + ": count without names: " + bare[0]);

  // A clean restore draws nothing.
  assert(lines({ restored: 9, changed_after_placing: 0, placed_not_read_back: 0, unread_total: 0, unread_by_why: {} }).length === 0,
    lang + ": a clean restore drew a line");
}
console.log("ok - restore summary row 730 (two sentences x 12 languages)");
