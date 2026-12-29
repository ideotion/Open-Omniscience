// Row 1390 (the older copies are listed below the panel since row 1497: tests/unencrypted_files_row1497_node_test.js): the at-rest panel's own renderer (_renderAtRest), lifted from the shipped file and run on doctor answers.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const src = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-backup.js"), "utf8");
const start = src.indexOf("function _atRestLaneWord");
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
    humanBytes: (n) => n + " B", _unencryptedDate: (f) => f.changed_at.replace("T", " ").replace("+00:00", " UTC"),
  };
  new Function(...Object.keys(deps), src.slice(start, end) + "\n_renderAtRest();")(...Object.values(deps));
  return nodes["atrest-state"].innerHTML;
}
const HEAD = "Your library, its custody log and its source stores are encrypted.";
const FILES = "Not encrypted: ordinary files";
const has = (html) => [HEAD, FILES].map((s) => html.includes(s));

assert.deepStrictEqual(has(draw("encrypted", { complete: true })), [true, true]);
// what is outside is said for every library that is not plaintext, finished or not, checked or not
for (const s of ["encrypted", "looks_encrypted", "busy", "unreadable", "not_this_key"]) {
  assert.deepStrictEqual(has(draw(s, {})), [false, true], s);
}
assert.deepStrictEqual(has(draw("encrypted", { pending: ["custody"] })), [false, true], "never the headline while one is pending");
// a plaintext library already says so on its own line, and an absent one has nothing to say
for (const s of ["plaintext", "absent", "n/a"]) assert.deepStrictEqual(has(draw(s, {})), [false, false], s);
assert.ok(!/every (store|database)( of your library)? is encrypted/i.test(src.slice(start, end).replace(/\/\/.*$/gm, "")), "the panel never says that every store is encrypted again");
// row 1619: unencrypted files beside a library kept in another folder are named, for a library that is not plaintext only
const BESIDE = /Beside your library are unencrypted files .*: law\.db, osm\.db\./;
assert.ok(BESIDE.test(draw("encrypted", { complete: true, beside_library: ["law.db", "osm.db"] })));
assert.ok(!/Beside your library/.test(draw("encrypted", { complete: true, beside_library: [] }) + draw("encrypted", {})));
assert.ok(!BESIDE.test(draw("plaintext", { beside_library: ["law.db", "osm.db"] })));
// row 1642: an unencrypted library the app does not use, in the data folder: named with path, size and date, and never beside the headline
const OLD = { old_library: { path: "/d/open_omniscience.db", bytes: 5, changed_at: "2023-11-14T22:13:20+00:00" } };
assert.ok(draw("encrypted", OLD).includes("lies in the data folder: /d/open_omniscience.db (5 B, last changed 2023-11-14 22:13:20 UTC)."));
assert.deepStrictEqual(has(draw("encrypted", OLD)), [false, true]);
assert.ok(!/unencrypted library/.test(draw("encrypted", { old_library: null }) + draw("plaintext", OLD)));
