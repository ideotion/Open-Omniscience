/**
 * Row 546 (R879): the page side of the 5 s window read. The functions are EXTRACTED FROM THE REAL
 * src/static/app-core.js and app-home.js by name (the sibling-test convention), never re-typed.
 *
 * * A deadline-hit keyword answer (503, detail.not_read) costs exactly ONE request, throws an error marked
 *   notRead carrying the note's counts, and its message is the note plus "These figures were not read yet.".
 * * While the window was seen open: a POLLED keyword read issues no request, and no keyword read is retried.
 * * A keyword answer without the note clears that; other paths are untouched.
 * * The not-read block draws the line and ONE button, and two clicks while the read runs start one read.
 * * Home's trending strip on a deadline hit renders the not-read block, never a generic error line, in one request.
 *
 * Run by tests/test_window_read_ui_row546.py (and standalone: node tests/window_read_node_test.js).
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";

const fs = require("fs");
const path = require("path");
const APP = require("./app_source.js").appJs();
const HOME = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-home.js"), "utf-8");

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }
async function test(name, fn) { await fn(); passed += 1; console.log("ok  - " + name); }

function extract(name, decl, src) {
  const SRC = src || APP;
  const head = decl || ("function " + name + "(");
  const at = SRC.indexOf(head);
  assert(at !== -1, "could not find " + head);
  let p = 0, i = -1;
  for (let j = SRC.indexOf("(", at); j < SRC.length; j++) {
    if (SRC[j] === "(") p++;
    else if (SRC[j] === ")") { p--; if (p === 0) { i = SRC.indexOf("{", j); break; } }
  }
  assert(i !== -1, "could not find the body of " + head);
  let depth = 0;
  for (let j = i; j < SRC.length; j++) {
    if (SRC[j] === "{") depth++;
    else if (SRC[j] === "}") { depth--; if (depth === 0) return SRC.slice(at, j + 1); }
  }
  assert(false, "unbalanced braces extracting " + name);
}

function fakeRes(status, body, headers) {
  const h = headers || {"Content-Type": "application/json"};
  return {
    status, ok: status >= 200 && status < 300, statusText: "S" + status,
    headers: { get(n) { const k = Object.keys(h).find((x) => x.toLowerCase() === n.toLowerCase()); return k ? h[k] : null; } },
    text: async () => (typeof body === "string" ? body : JSON.stringify(body)),
  };
}

// A tiny DOM: enough for textContent, appendChild, createElement, a click listener and querySelector by class.
function makeEl(tag) {
  const el = {
    tagName: tag || "div", children: [], attrs: {}, listeners: {}, disabled: false, hidden: false, className: "",
    _text: "", innerHTML: "",
    setAttribute(k, v) { this.attrs[k] = v; },
    appendChild(c) { this.children.push(c); return c; },
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
    click() { (this.listeners.click || []).forEach((fn) => fn({})); },
    querySelector(sel) {
      const cls = sel.replace(/^\./, "");
      const walk = (n) => {
        for (const c of n.children) {
          if (String(c.className).split(/\s+/).includes(cls)) return c;
          const f = walk(c); if (f) return f;
        }
        return null;
      };
      return walk(this);
    },
    get textContent() { return this._text + this.children.map((c) => c.textContent).join(" "); },
    set textContent(v) { this._text = String(v); this.children = []; this.innerHTML = ""; },
  };
  return el;
}

const KW = extract("ooWindowNoteText") + "\n" + (APP.match(/const OO_KW_VIEW_RE = [^\n]*\n/) || [""])[0]
  + "let _ooKwWindowSeenOpen = false;\n"
  + ["ooKwWindowSeenOpen", "_ooKwSeen", "ooNotReadText", "ooNotReadError", "ooReadNowPath", "ooNotReadPaint", "ooKwNotRead"]
    .map((n) => extract(n)).join("\n");

function sandbox(fetchImpl, extraSrc, extraEnv) {
  const src = `
    const document = this.document;
    const window = {};
    function $(id) { return document.getElementById(id); }
    const esc = (s) => String(s == null ? "" : s);
    let setTimeout = (fn) => { fn(); return 0; };
    let fetch = (...a) => this._fetch(...a);
    let _bumpInflight = () => {}, _noteReachable = () => {}, _noteServerBusy = () => {}, _noteBusyRetry = () => {};
    const _API_MAX_RETRIES = 4, _API_MAX_RETRIES_POLLED = 1, _API_RETRY_MAX_MS = 8000;
    const fmtNum = (x) => String(x);
    ${extract("_apiErrorMessage")}
    ${KW}
    ${extract("api", "async function api(")}
    ${extraSrc || ""}
    this.api = api; this.ooNotReadPaint = ooNotReadPaint; this.seen = () => _ooKwWindowSeenOpen;
    this.ooReadNowPath = ooReadNowPath;
    if (typeof loadHomeTrends === "function") { this.loadHomeTrends = loadHomeTrends; this.pollHomeTrends = pollHomeTrends; }
  `;
  const els = {};
  const doc = {
    getElementById: (id) => els[id] || null,
    createElement: (t) => makeEl(t),
  };
  const sb = Object.assign({ document: doc, _fetch: fetchImpl, els }, extraEnv || {});
  // eslint-disable-next-line no-new-func
  new Function(src).call(sb);
  return sb;
}

const NOT_READ = {detail: {error: "These figures were not read yet.", not_read: true, rebuilding: {done: 5, total: 50}}};

async function run() {
  await test("a deadline-hit keyword answer is ONE request and an error marked notRead, worded as note + line", async () => {
    let calls = 0;
    const sb = sandbox(async () => { calls += 1; return fakeRes(503, NOT_READ); });
    let err = null;
    try { await sb.api("/api/insights/trend?term=x"); } catch (e) { err = e; }
    assert(err && err.notRead === true, "not marked notRead: " + (err && err.message));
    assert(err.rebuilding.done === 5 && err.rebuilding.total === 50, "the note's counts are lost");
    assert(calls === 1, "a not-read answer was re-asked: " + calls + " requests");
    assert(/Keyword figures are being rebuilt/.test(err.message) && /These figures were not read yet\./.test(err.message),
      "message: " + err.message);
    assert(/5 of 50 imported articles analysed\./.test(err.message), "progress line missing: " + err.message);
    assert(sb.seen() === true, "the window is not remembered as open");
  });

  await test("while seen open a POLLED keyword read issues no request at all", async () => {
    let calls = 0;
    const sb = sandbox(async () => { calls += 1; return calls === 1 ? fakeRes(503, NOT_READ) : fakeRes(200, {windows: []}); });
    try { await sb.api("/api/insights/trend?term=x"); } catch (_e) { /* expected */ }
    let err = null;
    try { await sb.api("/api/insights/trending-windows?limit=4", {polled: true}); } catch (e) { err = e; }
    assert(calls === 1, "a polled keyword read went out while the window was open: " + calls);
    assert(err && err.notRead, "the skipped poll must answer not-read, never stale figures");
    // a polled read of something else is untouched
    await sb.api("/api/scheduler/status", {polled: true});
    assert(calls === 2, "a non-keyword poll was blocked");
  });

  await test("while seen open a keyword 429 is not retried (one request)", async () => {
    let calls = 0;
    const sb = sandbox(async () => {
      calls += 1;
      if (calls === 1) return fakeRes(200, {terms: [], rebuilding: {}});
      return fakeRes(429, {detail: "busy"}, {"Content-Type": "application/json", "Retry-After": "2"});
    });
    await sb.api("/api/insights/top");
    assert(sb.seen() === true, "an answer carrying the note must mark the window open");
    let err = null;
    try { await sb.api("/api/insights/top"); } catch (e) { err = e; }
    assert(err && err.status === 429, "the refusal must reach the caller");
    assert(calls === 2, "a keyword read was retried while the window was open: " + calls + " requests");
  });

  await test("a keyword answer without the note clears it; polls then go out", async () => {
    let calls = 0;
    const sb = sandbox(async () => { calls += 1; return calls === 1 ? fakeRes(503, NOT_READ) : fakeRes(200, {windows: []}); });
    try { await sb.api("/api/insights/graph?level=family"); } catch (_e) { /* expected */ }
    await sb.api(sb.ooReadNowPath("/api/insights/graph?level=family"));
    assert(sb.seen() === false, "a full answer with no note must clear the window state");
    await sb.api("/api/insights/trending-windows?limit=4", {polled: true});
    assert(calls === 3, "the poll did not go out after the window closed");
  });

  await test("outside the keyword views a 503 is the ordinary error, unmarked", async () => {
    const sb = sandbox(async () => fakeRes(503, NOT_READ));
    let err = null;
    try { await sb.api("/api/database/stats"); } catch (e) { err = e; }
    assert(err && !err.notRead && sb.seen() === false, "a non-keyword path must not read the keyword window state");
  });

  await test("the block draws the line and ONE button; two clicks while the read runs start one read", async () => {
    const sb = sandbox(async () => fakeRes(200, {}));
    const host = makeEl();
    let reads = 0, release;
    sb.ooNotReadPaint(host, {done: 1, total: 2}, () => { reads += 1; return new Promise((r) => { release = r; }); });
    assert(/These figures were not read yet\./.test(host.textContent), "line missing: " + host.textContent);
    const btn = host.querySelector(".oo-read-now");
    assert(btn && /Read them now \(this slows the import's analysis while it runs\)/.test(btn.textContent), "button missing");
    btn.click();
    await new Promise((r) => setImmediate(r));
    btn.click();
    await new Promise((r) => setImmediate(r));
    assert(reads === 1, "two clicks started " + reads + " reads");
    release();
    await new Promise((r) => setImmediate(r));
    await new Promise((r) => setImmediate(r));
    assert(btn.disabled === false, "the button stays disabled after the read settled");
  });

  await test("Home's strip on a deadline hit: one request, the not-read block, never a generic error line", async () => {
    let calls = 0;
    const extra = `
      const t = (s) => s;
      let _homeTrendTerms = [], _homeTrendCaveat = "", _homeTrendLang = "";
      function uiLangCode() { return "en"; }
      function tgtLangParam() { return ""; }
      function _renderOverviewTrends() {}
      function _syncHomeSubtabs() {}
      function ooLiveHtml(el, f) { el.innerHTML = f(); }
      let _homeTrendsFails = 0, _homeTrendsNextAt = 0;
      const _HOME_TRENDS_BASE_MS = 60000, _HOME_TRENDS_MAX_MS = 600000;
      ${extract("homeTrendsNoteResult", "function homeTrendsNoteResult(", HOME)}
      let _homeTrendsMode = null;
      ${extract("loadHomeTrends", "async function loadHomeTrends(", HOME)}
      function pollHomeTrends() { return loadHomeTrends(); }
    `;
    const sb = sandbox(async () => { calls += 1; return fakeRes(503, NOT_READ); }, extra);
    const panel = makeEl(), box = makeEl();
    panel.hidden = true;
    sb.els["home-trends-panel"] = panel; sb.els["home-trends"] = box;
    await sb.loadHomeTrends();
    assert(calls === 1, "requests: " + calls);
    assert(box.querySelector(".oo-not-read"), "the not-read block is not drawn");
    assert(/These figures were not read yet\./.test(box.textContent), "line missing: " + box.textContent);
    assert(!/err|failed|Could not/i.test(box.innerHTML + box.textContent.replace(/not read yet/, "")), "a generic error was drawn");
    assert(panel.hidden === false, "the panel holding the note stays hidden");
    // The Home refresh tick while the window is open: no request, the block kept as it is.
    await sb.pollHomeTrends();
    assert(calls === 1, "the Home poll re-asked a keyword read while the window was open");
    assert(box.querySelector(".oo-not-read"), "the poll cleared the block");
  });

  console.log(passed + " window-read checks passed");
}

run().catch((e) => { console.error("FAIL: " + (e && e.stack || e)); process.exit(1); });
