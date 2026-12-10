/**
 * The Field data button and an export refused as busy (row 839).
 *
 * Since row 798 one diagnostics export of each kind runs at a time and a second is refused with a 429; the heavy
 * guard refuses the same way. The button skipped the refused export at once, so one press beside another tab's
 * export (or a moment of load) came back a file short. A 429 is a refusal before any work, and since row 794 it
 * carries a Retry-After when the server has a figure: the button now waits as that header says and asks again
 * before it skips, within bounds (a few tries per export, a total of waiting per press, a floor of 1 s, no wait
 * at all without a figure, and none once the status line has left the page).
 *
 * This suite EXECUTES the shipped `downloadFieldData` (extracted from the module by name, with its own two
 * constants) against a fetch that answers 429, with a timer that records every wait instead of sleeping and a clock
 * the timer moves.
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

const PAUSE_MS = 400;   // the button's own pause between downloads: not a busy wait
const saved = [];
const waits = [];       // every busy-wait slice, in ms
const out = {text: ""};
const sandbox = `
  const FIELD_PART_BYTES = 200 * 1000;
  ${constant("FIELD_BUSY_TRIES")}
  ${constant("FIELD_BUSY_WAIT_MS")}
  const window = {};
  let OOI18N;
  const location = {port: "8000"};
  const $ = () => OUT;
  const ooLive = (el, render) => { el.text = render(); };
  ${extract("function ooListJoin(")}
  ${constant("_LTR_ISOLATE")}
  ${extract("function _ltrIsolate(")}
  ${extract("async function _fieldSaveParts(")}
  function _fieldSave(blob, name) { SAVED.push({name, size: blob.size}); }
  ${extract("async function downloadFieldData(")}
  return {downloadFieldData, TRIES: FIELD_BUSY_TRIES, CAP: FIELD_BUSY_WAIT_MS, setExports: (e) => { FIELD_DATA_EXPORTS = e; },
    setI18n: (x) => { window.OOI18N = OOI18N = x; }};
`;
let ON_WAIT = null;
// The clock the button reads: each busy-wait timer moves it by its own length, or by TIMER_TAKES_MS when set (a
// throttled background tab, where a 1 s timer fires much later).
let CLOCK = 0, TIMER_TAKES_MS = null;
class FakeDate extends Date { static now() { return CLOCK; } }
const api = new Function("OUT", "SAVED", "fetch", "setTimeout", "Date", "let FIELD_DATA_EXPORTS = [];" + sandbox)(
  out, saved, (url, init) => FETCH(url, init),
  (fn, ms) => {
    if (ms !== PAUSE_MS) { waits.push(ms); CLOCK += TIMER_TAKES_MS == null ? ms : TIMER_TAKES_MS; if (ON_WAIT) ON_WAIT(); }
    fn(); return 0;
  }, FakeDate);
let FETCH = null;
let FETCH_THROWS = {};   // url -> a function that throws: the request itself fails (a network error)

const BUSY = "server busy — too many heavy analytics requests in flight";
// The sentence the maintainer approved (2026-12-09): the Done line names what is still refused after the retries, by
// the end of the file name it would have had. The server's busy words are no longer repeated beside it.
// Row 855: every name is its own left-to-right run (U+2068 ... U+2069, the app's _ltrIsolate), and a refused page of a
// paged export says the pieces after it are missing too.
const I = (name) => "\u2068" + name + "\u2069";
const AFTER = (name) => I(name) + " and the ones after it";
const NOT_SAVED = (...names) => "Not saved, the app was busy: " + names.join(", ") + ".";
const ok = () => ({ok: true, status: 200, headers: {get: () => null}, blob: async () => new Blob(["{}"])});
const busy = (retryAfter) => ({ok: false, status: 429,
  headers: {get: (h) => (h === "Retry-After" ? retryAfter : null)},
  json: async () => ({detail: BUSY}), blob: async () => new Blob([])});

// answers: url -> a list of answers, the last one repeated
async function press(exports, answers) {
  saved.length = 0; waits.length = 0; out.text = ""; delete out.isConnected; ON_WAIT = null;
  api.setExports(exports);
  const calls = [];
  FETCH = async (url, init) => {
    const seen = calls.filter((c) => c.url === url).length;
    calls.push({url, method: init && init.method});
    if (FETCH_THROWS[url]) FETCH_THROWS[url]();
    const list = answers[url];
    return list[Math.min(seen, list.length - 1)];
  };
  const btn = {disabled: false};
  await api.downloadFieldData(btn);
  assert(btn.disabled === false, "the button is given back");
  return calls;
}
const sum = () => waits.reduce((a, b) => a + b, 0);
const count = (calls, url) => calls.filter((c) => c.url === url).length;

const A = {kind: "file", method: "POST", url: "/a", name: "oo-field-{press}-a.zip"};
const B = {kind: "file", url: "/b", name: "oo-field-{press}-b.json"};
const C = {kind: "cursor", url: "/c?after=", next: "X-Next", name: "oo-field-{press}-c-{n}.zip"};

async function main() {
  assert(api.TRIES >= 1 && api.TRIES <= 5 && api.CAP > 0 && api.CAP <= 120000, "the bounds are small");

  // refused once with Retry-After: 2, then free: waited 2 s, asked again (same method), saved, nothing said of busy
  let calls = await press([A, B], {"/a": [busy("2"), ok()], "/b": [ok()]});
  assert(count(calls, "/a") === 2 && calls[1].method === "POST", "retry: asked again the same way: " + JSON.stringify(calls));
  assert(sum() === 2000 && waits.every((ms) => ms > 0 && ms <= 1000), "retry: waited what the server said, in slices: " + waits);
  assert(saved.length === 2 && saved[0].name.endsWith("-a.zip"), "retry: the refused export is saved: " + JSON.stringify(saved));
  assert(out.text === "Done: 2 files.", "retry: " + out.text);
  passed += 1;

  // still busy after every try: bounded, then skipped as before with the server's words; the next export is saved
  calls = await press([A, B], {"/a": [busy("2")], "/b": [ok()]});
  assert(count(calls, "/a") === 1 + api.TRIES, "bounded: " + count(calls, "/a") + " asks");
  assert(sum() === 2000 * api.TRIES, "bounded: waited " + sum());
  assert(saved.length === 1 && out.text === "Done: 1 files. " + NOT_SAVED(I("a.zip")), "bounded: " + out.text);
  passed += 1;

  // no Retry-After, or one that is not a number of seconds: no figure, so no wait and no second ask
  for (const h of [null, "", "soon", "Wed, 09 Dec 2026 10:00:00 GMT", "-3", "Infinity"]) {
    calls = await press([A, B], {"/a": [busy(h), ok()], "/b": [ok()]});
    assert(count(calls, "/a") === 1 && waits.length === 0, "no figure (" + h + "): asked once, no wait");
    assert(saved.length === 1 && out.text === "Done: 1 files. " + NOT_SAVED(I("a.zip")), "no figure (" + h + "): " + out.text);
  }
  passed += 1;

  // Retry-After: 0 is never a busy loop: each wait is at least 1 s, and the tries stay bounded
  calls = await press([A], {"/a": [busy("0")]});
  assert(count(calls, "/a") === 1 + api.TRIES && sum() === 1000 * api.TRIES, "zero: " + count(calls, "/a") + " asks, waited " + sum());
  passed += 1;

  // a stated wait longer than the press may wait is not started: skipped at once
  calls = await press([A, B], {"/a": [busy(String(api.CAP / 1000 + 1)), ok()], "/b": [ok()]});
  assert(count(calls, "/a") === 1 && waits.length === 0 && out.text === "Done: 1 files. " + NOT_SAVED(I("a.zip")), "too long: " + out.text);
  passed += 1;

  // the total is per press: once it is spent, a later refused export is skipped without a wait
  const half = String(api.CAP / 2000);
  calls = await press([A, B], {"/a": [busy(half), busy(half), busy(half)], "/b": [busy(half), ok()]});
  assert(sum() === api.CAP && count(calls, "/a") === 3 && count(calls, "/b") === 1, "total: waited " + sum() + " " + JSON.stringify(calls));
  assert(saved.length === 0 && out.text === "Done: 0 files. " + NOT_SAVED(I("a.zip"), I("b.json")), "total: " + out.text);
  passed += 1;

  // the cursor export: a refused page is asked again and the walk goes on from the same cursor
  const page = (next) => ({ok: true, status: 200, headers: {get: (h) => (h === "X-Next" ? next : null)}, blob: async () => new Blob(["z"])});
  calls = await press([C, B], {"/c?after=0": [page("5")], "/c?after=5": [busy("1"), page(null)], "/b": [ok()]});
  assert(count(calls, "/c?after=5") === 2 && sum() === 1000, "cursor: the page is asked again");
  assert(saved.length === 3 && saved[1].name.endsWith("-c-002.zip") && out.text === "Done: 3 files.", "cursor: " + out.text + JSON.stringify(saved));
  passed += 1;

  // a cursor page still refused: the piece that was not saved is named by its number, and named once; what was saved
  // before it stays saved, and the sentence says nothing when nothing was skipped (the "Done: N files." lines above).
  // Row 855: the walk stops there, so the pieces after it are not saved either; their count is the server's, so the
  // name says "and the ones after it". An export that is one file keeps its plain name.
  calls = await press([C, A, A], {"/c?after=0": [page("5")], "/c?after=5": [busy(null)], "/a": [busy(null)]});
  assert(saved.length === 1 && out.text === "Done: 1 files. " + NOT_SAVED(AFTER("c-002.zip"), I("a.zip")), "named: " + out.text);
  assert(out.text.indexOf(BUSY) === -1 && out.text.indexOf("/") === -1 && out.text.indexOf("oo-field-") === -1, "named: no server words, path or address: " + out.text);
  passed += 1;

  // Row 855: page 2 refused through every retry while a page 3 exists: page 1 stays saved, nothing is written for
  // page 2, the later cursor is never asked, and the line says the pieces after page 2 are missing too
  calls = await press([C, B], {"/c?after=0": [page("5")], "/c?after=5": [busy("1")], "/c?after=9": [page(null)], "/b": [ok()]});
  assert(count(calls, "/c?after=5") === 1 + api.TRIES && count(calls, "/c?after=9") === 0, "later page: " + JSON.stringify(calls));
  assert(saved.length === 2 && saved[0].name.endsWith("-c-001.zip") && saved[1].name.endsWith("-b.json"), "later page: " + JSON.stringify(saved));
  assert(out.text === "Done: 2 files. " + NOT_SAVED(AFTER("c-002.zip")), "later page: " + out.text);
  passed += 1;

  // the first page refused: how many pieces there would have been is just as unknown, so the same words
  calls = await press([C, A], {"/c?after=0": [busy(null)], "/a": [busy(null)]});
  assert(saved.length === 0 && out.text === "Done: 0 files. " + NOT_SAVED(AFTER("c-001.zip"), I("a.zip")), "first page: " + out.text);
  passed += 1;

  // In Arabic (right to left) with two names, the second a refused page: each name is isolated, so the two do not
  // join into one left-to-right run, and the words about the later pieces follow the SECOND name in logical order.
  const AR = JSON.parse(require("fs").readFileSync(require("path").join(__dirname, "..", "src", "static", "locales", "ar.json"), "utf8"));
  const arTf = (k, v) => String(AR[k]).replace(/\{(\w+)\}/g, (m, name) => (v && v[name] != null ? String(v[name]) : m));
  api.setI18n({t: (k) => AR[k], tf: arTf});
  calls = await press([A, C], {"/a": [busy(null)], "/c?after=0": [page("5")], "/c?after=5": [busy(null)]});
  api.setI18n(undefined);
  const arAfter = AR["{name} and the ones after it"].replace("{name}", "");
  assert(/[\u0600-\u06FF]/.test(arAfter) && arAfter.indexOf("{") === -1, "arabic: the fragment is translated: " + arAfter);
  const first = out.text.indexOf(I("a.zip")), second = out.text.indexOf(I("c-002.zip"));
  assert(first !== -1 && second > first, "arabic: each name is isolated: " + JSON.stringify(out.text));
  assert(out.text.slice(first + I("a.zip").length, second).indexOf(arAfter.trim()) === -1, "arabic: nothing about later pieces after the first name");
  assert(out.text.slice(second + I("c-002.zip").length).startsWith(arAfter), "arabic: the fragment follows the second name: " + JSON.stringify(out.text));
  assert((out.text.match(/\u2068/g) || []).length === 2 && (out.text.match(/\u2069/g) || []).length === 2, "arabic: two isolates: " + JSON.stringify(out.text));
  passed += 1;

  // the status line leaves the page during a wait: the wait is given up, no further ask of that export
  const run = (async () => {
    saved.length = 0; waits.length = 0; out.text = ""; delete out.isConnected;
    api.setExports([A]);
    let asks = 0;
    FETCH = async () => { asks += 1; return busy("30"); };
    ON_WAIT = () => { if (waits.length === 2) out.isConnected = false; };
    await api.downloadFieldData({disabled: false});
    ON_WAIT = null;
    return asks;
  })();
  const asks = await run;
  assert(asks === 1 && waits.length === 2, "gone: " + asks + " asks, " + waits.length + " slices");
  delete out.isConnected;
  passed += 1;

  // a throttled tab: every 1 s timer really takes 30 s. The time that passed is what counts, for the wait (10 s is
  // over after one slice) and for the press total (60 s): two slices, not thirty, and the press ends within the
  // total plus at most one stretched slice.
  TIMER_TAKES_MS = 30000;
  const t0 = CLOCK;
  calls = await press([A, B], {"/a": [busy("10")], "/b": [ok()]});
  TIMER_TAKES_MS = null;
  assert(waits.length === 2 && count(calls, "/a") === 3, "throttled: " + waits.length + " slices, " + count(calls, "/a") + " asks");
  assert(CLOCK - t0 <= api.CAP + 30000, "throttled: the press waited " + (CLOCK - t0) + " ms");
  assert(saved.length === 1 && out.text === "Done: 1 files. " + NOT_SAVED(I("a.zip")), "throttled: " + out.text);
  passed += 1;

  // any other failure is not retried
  calls = await press([A, B], {"/a": [{ok: false, status: 503, headers: {get: () => "1"}}], "/b": [ok()]});
  assert(count(calls, "/a") === 1 && waits.length === 0 && out.text === "Stopped after 0 files: HTTP 503", "503: " + out.text);
  passed += 1;

  // Row 860. A press that stops part way (an HTTP 500, a network error) still names what was refused as busy before
  // the stop, in the same sentence as the Done line, ahead of the reason (which is data and stays last).
  calls = await press([A, B, A], {"/a": [busy(null)], "/b": [{ok: false, status: 500, headers: {get: () => null}}]});
  assert(count(calls, "/a") === 1, "stopped: nothing is asked after the stop: " + JSON.stringify(calls));
  assert(saved.length === 0 && out.text === NOT_SAVED(I("a.zip")) + " Stopped after 0 files: HTTP 500", "stopped: " + out.text);
  passed += 1;

  // a refused page of the paged export, then a network error on a later export: the page keeps its "and the ones
  // after it" words, what was saved is counted, and the exports never asked are not called busy
  const down = () => { throw new TypeError("Failed to fetch"); };
  FETCH_THROWS = {"/b": down};
  calls = await press([C, A, B, A], {"/c?after=0": [page("5")], "/c?after=5": [busy(null)], "/a": [ok()], "/b": [ok()]});
  FETCH_THROWS = {};
  assert(saved.length === 2 && count(calls, "/a") === 1, "stopped, paged: " + JSON.stringify(saved));
  assert(out.text === NOT_SAVED(AFTER("c-002.zip")) + " Stopped after 2 files: Failed to fetch", "stopped, paged: " + out.text);
  assert(out.text.indexOf("b.json") === -1, "stopped, paged: only refused exports are called busy: " + out.text);
  passed += 1;

  // nothing was refused before the stop: the line is the plain one (the 503 case above), with no empty sentence
  calls = await press([B, A], {"/b": [ok()], "/a": [{ok: false, status: 500, headers: {get: () => null}}]});
  assert(saved.length === 1 && out.text === "Stopped after 1 files: HTTP 500", "stopped, none refused: " + out.text);
  passed += 1;

  // in Arabic the two sentences are the locale's own, in that order, and the name is still isolated
  api.setI18n({t: (k) => AR[k], tf: arTf});
  calls = await press([A, B], {"/a": [busy(null)], "/b": [{ok: false, status: 500, headers: {get: () => null}}]});
  api.setI18n(undefined);
  assert(out.text === arTf("Not saved, the app was busy: {names}.", {names: I("a.zip")}) + " "
    + arTf("Stopped after {files} files: {why}", {files: 0, why: "HTTP 500"}), "stopped, arabic: " + JSON.stringify(out.text));
  passed += 1;

  console.log(`${passed} checks passed`);
}
main().catch((e) => { console.error("FAIL: " + (e && e.stack || e)); process.exit(1); });
