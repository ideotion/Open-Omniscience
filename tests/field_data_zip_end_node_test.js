/**
 * The Field data button and a streamed zip that did not end as a whole one (row 786).
 *
 * The source-quality zip is streamed while it is made, so its status line and headers leave before the work is
 * done. Two endings the button could not tell from a good one: the server stopped early and finished the zip with
 * a manifest that says so (memory short, or an error), and the body simply ending with no end-of-archive record
 * (behind the app's middleware a failure after the first bytes is still a clean 200). Both were saved and the line
 * said "Done".
 *
 * This suite EXECUTES the shipped `_fieldZipEnd`, `_fieldSaveParts` and `downloadFieldData` (extracted from the
 * module by name) against a fetch that answers 200 with each kind of ending. The endings are the last bytes of
 * zips the server's own writer made (handed in by tests/test_source_quality_export_memory.py as OO_ZIP_TAILS, hex), and
 * hand-made ones when run alone.
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";
const APP = require("./app_source.js").appJs();

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }

function extract(head) {
  const at = APP.indexOf(head);
  assert(at !== -1, "could not find " + head);
  const i = APP.indexOf("{", APP.indexOf(")", at));
  let depth = 0;
  for (let j = i; j < APP.length; j++) {
    if (APP[j] === "{") depth++;
    else if (APP[j] === "}") { depth--; if (depth === 0) return APP.slice(at, j + 1); }
  }
  assert(false, "unbalanced braces in " + head);
}

function constant(name) {
  const m = APP.match(new RegExp("const " + name + " = [^;]+;"));
  assert(m, "could not find the constant " + name);
  return m[0];
}

function eocd(comment) {
  const c = Buffer.from(comment, "latin1");
  const rec = Buffer.alloc(22);
  rec.writeUInt32LE(0x06054b50, 0);
  rec.writeUInt16LE(c.length, 20);
  return Buffer.concat([Buffer.alloc(300, 0x61), rec, c]);
}
const given = process.env.OO_ZIP_TAILS ? JSON.parse(process.env.OO_ZIP_TAILS) : null;
const TAILS = given
  ? Object.fromEntries(Object.entries(given).map(([k, hex]) => [k, Buffer.from(hex, "hex")]))
  : {whole: eocd(""), stopped: eocd("oo-stopped"), broken: Buffer.alloc(300, 0x61)};

const saved = [];
const out = {text: ""};
const sandbox = `
  const FIELD_PART_BYTES = 200 * 1000;
  ${constant("FIELD_BUSY_TRIES")}
  ${constant("FIELD_BUSY_WAIT_MS")}
  const window = {};
  const location = {port: "8000"};
  const $ = () => OUT;
  const ooLive = (el, render) => { el.text = render(); };
  ${extract("function ooListJoin(")}
  ${constant("_LTR_ISOLATE")}
  ${extract("function _ltrIsolate(")}
  ${extract("function _fieldZipEnd(")}
  ${extract("async function _fieldSaveParts(")}
  function _fieldSave(blob, name) { SAVED.push({name, size: blob.size}); }
  ${extract("async function downloadFieldData(")}
  return {_fieldZipEnd, downloadFieldData, setExports: (e) => { FIELD_DATA_EXPORTS = e; }};
`;
const api = new Function("OUT", "SAVED", "fetch", "setTimeout", "let FIELD_DATA_EXPORTS = [];" + sandbox)(
  out, saved, (url) => FETCH(url), (fn) => { fn(); return 0; });
let FETCH = null;

function answer(bytes) {
  return async () => ({ok: true, status: 200, headers: {get: () => null}, blob: async () => new Blob([bytes])});
}

async function press(exports, answers) {
  saved.length = 0;
  out.text = "";
  api.setExports(exports);
  const calls = [];
  FETCH = (url) => { calls.push(url); return answers[url](); };
  const btn = {disabled: false};
  await api.downloadFieldData(btn);
  assert(btn.disabled === false, "the button is given back");
  return calls;
}

const ZIP = {kind: "file", url: "/api/diagnostics/source-quality?download=1", name: "oo-field-{press}-source-quality.zip", zipEnd: true};
const NEXT = {kind: "file", url: "/next", name: "oo-field-{press}-next.json"};

async function main() {
  // the reading of the tail itself
  for (const [kind, bytes] of Object.entries(TAILS)) {
    const tail = new Uint8Array(bytes.subarray(Math.max(0, bytes.length - 64)));
    assert(api._fieldZipEnd(tail) === kind, `${kind}: read as ${api._fieldZipEnd(tail)}`);
    passed += 1;
  }
  assert(api._fieldZipEnd(new Uint8Array(0)) === "broken" && api._fieldZipEnd(new Uint8Array(10)) === "broken", "an empty or tiny body is broken");
  // the token somewhere else than in the archive comment marks nothing
  assert(api._fieldZipEnd(new Uint8Array(Buffer.concat([Buffer.from("oo-stopped"), TAILS.whole]).subarray(-64))) === "whole", "token not in the comment");
  assert(api._fieldZipEnd(new Uint8Array(Buffer.from("oo-stopped"))) === "broken", "the token with no end record is broken");
  passed += 1;

  // a whole zip: saved, Done, nothing added
  let calls = await press([ZIP, NEXT], {[ZIP.url]: answer(TAILS.whole), "/next": answer(Buffer.from("{}"))});
  assert(saved.length === 2 && calls.length === 2, "whole: both exports saved: " + out.text + JSON.stringify(saved));
  assert(out.text === "Done: 2 files.", "whole: " + out.text);
  passed += 1;

  // a zip the server ended early: saved (it opens and says what is missing), and the line says partial
  calls = await press([ZIP, NEXT], {[ZIP.url]: answer(TAILS.stopped), "/next": answer(Buffer.from("{}"))});
  assert(saved.length === 2 && calls.length === 2, "stopped: both exports saved");
  assert(out.text === "Done: 2 files. (stopped early — partial)", "stopped: " + out.text);
  passed += 1;

  // a body with no end record: NOT saved, the failure line, nothing after it fetched
  calls = await press([NEXT, ZIP, NEXT], {[ZIP.url]: answer(TAILS.broken), "/next": answer(Buffer.from("{}"))});
  assert(saved.length === 1 && saved[0].name.endsWith("-next.json"), "broken: the zip is not saved: " + JSON.stringify(saved));
  assert(calls.length === 2, "broken: the exports after it are not fetched");
  assert(out.text === "Stopped after 1 files: Incomplete", "broken: " + out.text);
  passed += 1;

  // an export that is not a streamed zip is saved as before, whatever its bytes
  calls = await press([NEXT], {"/next": answer(TAILS.broken)});
  assert(saved.length === 1 && out.text === "Done: 1 files.", "unchecked export: " + out.text);
  passed += 1;

  // Row 798: the source-quality export is already running (another tab): it is refused with a 429 and the server's
  // busy sentence. The other exports are still saved, and the line names the one that was not (row 839).
  const BUSY = "server busy — too many heavy analytics requests in flight";
  const refused = async () => ({ok: false, status: 429, headers: {get: () => null},
    json: async () => ({detail: BUSY}), blob: async () => new Blob([])});
  calls = await press([ZIP, NEXT], {[ZIP.url]: refused, "/next": answer(Buffer.from("{}"))});
  assert(calls.length === 2, "busy: the export after the refused one is still fetched");
  assert(saved.length === 1 && saved[0].name.endsWith("-next.json"), "busy: the other export is saved: " + JSON.stringify(saved));
  assert(out.text === "Done: 1 files. Not saved, the app was busy: \u2068source-quality.zip\u2069.", "busy: " + out.text);
  passed += 1;

  // a 429 with no readable body reads the same: the body is not what the line is made of
  const bare = async () => ({ok: false, status: 429, headers: {get: () => null}, json: async () => { throw new Error("no json"); }});
  calls = await press([NEXT, ZIP], {[ZIP.url]: bare, "/next": answer(Buffer.from("{}"))});
  assert(saved.length === 1 && out.text === "Done: 1 files. Not saved, the app was busy: \u2068source-quality.zip\u2069.", "busy, no body: " + out.text);
  passed += 1;

  // Row 860: an export refused as busy, then a zip with no end record: the press stops, and the stopped line still
  // names the refused export (it used to drop it); the broken zip is not called busy
  const OTHER = {kind: "file", url: "/other", name: "oo-field-{press}-other.json"};
  calls = await press([OTHER, NEXT, ZIP, NEXT], {"/other": refused, [ZIP.url]: answer(TAILS.broken), "/next": answer(Buffer.from("{}"))});
  assert(saved.length === 1 && calls.length === 3, "busy then broken: " + JSON.stringify(calls));
  assert(out.text === "Not saved, the app was busy: \u2068other.json\u2069. Stopped after 1 files: Incomplete", "busy then broken: " + out.text);
  passed += 1;

  console.log(`${passed} checks passed`);
}
main().catch((e) => { console.error("FAIL: " + (e && e.stack || e)); process.exit(1); });
