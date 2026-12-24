// Row 1390: the at-rest panel's own renderer (_renderAtRest), lifted from the shipped file and run on doctor answers.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-backup.js"), "utf8");
const start = src.indexOf("function _renderAtRest");
const end = src.indexOf("async function encryptCorpus", start);
assert.ok(start > 0 && end > start, "the renderer moved");

function draw(corpus, atRest) {
  const nodes = { "atrest-state": { innerHTML: "" }, "atrest-encrypt": { style: {} } };
  const tfw = (s, v) => String(s).replace(/\{(\w+)\}/g, (_, k) => v[k]);
  const doc = {
    at_rest: Object.assign({ complete: false, pending: [], not_this_key: [], unchecked: [], busy: [], key_held: true,
      plaintext_snapshots: [], export_leftovers: [] }, atRest),
    corpus: { state: corpus }, custody_log: { state: "absent" }, lanes: {}, driver: true, signing_keys: { files: [] },
  };
  const deps = {
    window: {}, $: (id) => nodes[id], _atRestDoc: doc, esc: String, tfw, tf: tfw, fmtNum: String,
    ooLabelHtml: (a, b) => a + ": " + b, t: (s) => s, OOI18N: undefined,
  };
  new Function(...Object.keys(deps), src.slice(start, end) + "\n_renderAtRest();")(...Object.values(deps));
  return nodes["atrest-state"].innerHTML;
}
const HEAD = "Your library, its custody log and its source stores are encrypted.";
const COPIES = "files named pre-encrypt-….db and pre-restore-….db";
const KEEP = "Keep anchors.db and the keys folder";
const FILES = "Not encrypted: ordinary files";
const has = (html) => [HEAD, COPIES, KEEP, FILES].map((s) => html.includes(s));

assert.deepStrictEqual(has(draw("encrypted", { complete: true })), [true, true, true, true]);
// what is outside is said for every library that is not plaintext, finished or not, checked or not
for (const s of ["encrypted", "looks_encrypted", "busy", "unreadable", "not_this_key"]) {
  assert.deepStrictEqual(has(draw(s, {})), [false, true, true, true], s);
}
assert.deepStrictEqual(has(draw("encrypted", { pending: ["custody"] })), [false, true, true, true], "never the headline while one is pending");
// a plaintext library already says so on its own line, and an absent one has nothing to say
for (const s of ["plaintext", "absent", "n/a"]) assert.deepStrictEqual(has(draw(s, {})), [false, false, false, false], s);
assert.ok(!/every (store|database)/i.test(src.slice(start, end).replace(/\/\/.*$/gm, "")), "the panel never says 'every' again");
