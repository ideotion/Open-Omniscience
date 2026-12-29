/**
 * Row 792: api()'s `conditional` option and the Home feed's use of it, run as real code.
 *
 * The functions are EXTRACTED from the shipped modules by name (a re-typed copy would pass
 * while the shipped code was broken). Run by tests/test_briefing_conditional_ui_row792.py
 * (and standalone: `node tests/briefing_conditional_node_test.js`).
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";

const APP = require("./app_source.js").appJs();

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }
function test(name, fn) {
  return Promise.resolve().then(fn).then(() => { passed += 1; console.log("ok  - " + name); });
}

function extract(name, decl) {
  const head = decl || ("function " + name + "(");
  const at = APP.indexOf(head);
  assert(at !== -1, "could not find " + head);
  let p = 0, i = -1;
  for (let j = APP.indexOf("(", at); j < APP.length; j++) {
    if (APP[j] === "(") p++;
    else if (APP[j] === ")") { p--; if (p === 0) { i = APP.indexOf("{", j); break; } }
  }
  assert(i !== -1, "could not find the body of " + head);
  let depth = 0;
  for (let j = i; j < APP.length; j++) {
    if (APP[j] === "{") depth++;
    else if (APP[j] === "}") { depth--; if (depth === 0) return APP.slice(at, j + 1); }
  }
  assert(false, "unbalanced braces extracting " + name);
}

function kwWindowSrc() {
  const re = APP.match(/const OO_KW_VIEW_RE = [^\n]*\n/);
  assert(re, "could not find OO_KW_VIEW_RE");
  return re[0] + "let _ooKwWindowSeenOpen = false;\n" + extract("ooWindowNoteText") + "\n" + extract("_ooKwSeen") + "\n"
    + extract("ooNotReadText") + "\n" + extract("ooNotReadError") + "\n";
}

function fakeRes({status, headers = {}, body = ""}) {
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: {
      get(name) {
        const key = Object.keys(headers).find((k) => k.toLowerCase() === String(name).toLowerCase());
        return key == null ? null : headers[key];
      },
    },
    statusText: "Status " + status,
    text: async () => body,
  };
}

function makeApiSandbox(fetchImpl) {
  const src = `
    let setTimeout = (fn) => { fn(); return 0; };
    let fetch = (...args) => this._fetchImpl(...args);
    const window = {};  // the page's own object: api() asks it whether a wipe ran (row 1627)
    let _bumpInflight = () => {};
    let _noteReachable = () => {};
    let _noteServerBusy = () => {};
    let _noteBusyRetry = () => {};
    const _API_MAX_RETRIES = 4;
    const _API_MAX_RETRIES_POLLED = 1;
    const _API_RETRY_MAX_MS = 8000;
    ${extract("_apiErrorMessage")}
    ${kwWindowSrc()}
    ${extract("api", "async function api(")}
    this.api = api;
  `;
  const sandbox = { _fetchImpl: fetchImpl };
  // eslint-disable-next-line no-new-func
  new Function(src).call(sandbox);
  return sandbox;
}

const JSON_H = {"Content-Type": "application/json"};
const PATH = "/api/briefing?target_lang=en";

async function run() {
  await test("the first call sends no tag and fills the holder; the next sends it and a 304 returns the held answer", async () => {
    const sent = [];
    const body = JSON.stringify({generated_at: "g1", cards: [{id: "a"}]});
    const sandbox = makeApiSandbox(async (path, init) => {
      sent.push(init.headers["If-None-Match"] || null);
      if (init.headers["If-None-Match"] === '"t1"') return fakeRes({status: 304, headers: {ETag: '"t1"'}});
      return fakeRes({status: 200, headers: {...JSON_H, ETag: '"t1"'}, body});
    });
    const holder = {};
    const first = await sandbox.api(PATH, {polled: true, conditional: holder});
    assert(sent[0] === null, "the first call must not send If-None-Match, sent " + sent[0]);
    assert(holder.etag === '"t1"' && holder.path === PATH && holder.text === body, "the holder was not filled: " + JSON.stringify(holder));
    first.cards.push({id: "changed by a caller"});
    const second = await sandbox.api(PATH, {polled: true, conditional: holder});
    assert(sent[1] === '"t1"', "the second call must send the held tag, sent " + sent[1]);
    assert(JSON.stringify(second) === body, "a 304 must return the held answer, got " + JSON.stringify(second));
    assert(second !== first, "a 304 must not hand back an object an earlier caller holds");
    assert(holder.etag === '"t1"', "a 304 keeps the holder");
  });

  await test("`conditional` never reaches fetch and the Content-Type header stays", async () => {
    let seen = null;
    const sandbox = makeApiSandbox(async (path, init) => { seen = init; return fakeRes({status: 200, headers: JSON_H, body: "{}"}); });
    await sandbox.api(PATH, {conditional: {path: PATH, etag: '"t"', text: "{}"}});
    assert(!("conditional" in seen) && !("polled" in seen), "an option of ours rode along to fetch");
    assert(seen.headers["Content-Type"] === "application/json" && seen.headers["If-None-Match"] === '"t"', JSON.stringify(seen.headers));
  });

  await test("a tag held for another path is not sent", async () => {
    let inm = "unset";
    const sandbox = makeApiSandbox(async (path, init) => {
      inm = init.headers["If-None-Match"] || null;
      return fakeRes({status: 200, headers: {...JSON_H, ETag: '"t2"'}, body: "{}"});
    });
    const holder = {path: "/api/briefing?target_lang=fr", etag: '"t1"', text: "{}"};
    await sandbox.api(PATH, {conditional: holder});
    assert(inm === null, "a tag of another path was sent: " + inm);
    assert(holder.path === PATH && holder.etag === '"t2"', "the holder must now describe this path");
  });

  await test("an answer without an ETag empties the tag, so the next call is unconditional", async () => {
    const sent = [];
    const sandbox = makeApiSandbox(async (path, init) => {
      sent.push(init.headers["If-None-Match"] || null);
      return fakeRes({status: 200, headers: JSON_H, body: "{}"});
    });
    const holder = {path: PATH, etag: '"t1"', text: "{}"};
    await sandbox.api(PATH, {conditional: holder});
    await sandbox.api(PATH, {conditional: holder});
    assert(sent[0] === '"t1"' && sent[1] === null, "sent " + JSON.stringify(sent));
  });

  await test("a failed answer leaves the holder as it was", async () => {
    const sandbox = makeApiSandbox(async () => fakeRes({status: 500, headers: JSON_H, body: '{"detail":"x"}'}));
    const holder = {path: PATH, etag: '"t1"', text: '{"a":1}'};
    let threw = false;
    try { await sandbox.api(PATH, {conditional: holder}); } catch (e) { threw = true; }
    assert(threw && holder.etag === '"t1"' && holder.text === '{"a":1}', "holder after a 500: " + JSON.stringify(holder));
  });

  await test("a 304 nobody asked for is still an error", async () => {
    const sandbox = makeApiSandbox(async () => fakeRes({status: 304}));
    let threw = null;
    try { await sandbox.api(PATH); } catch (e) { threw = e; }
    assert(threw && threw.status === 304, "an unrequested 304 must not resolve");
  });

  await test("the 1.5 s repoll asks nothing while the tab is hidden, and asks once it is shown", async () => {
    const timers = [];
    const loads = [];
    const document = {hidden: true};
    // eslint-disable-next-line no-new-func
    const make = new Function("setTimeout", "document", "loadBriefing",
      "let _briefRepoll = null;\n" + extract("_scheduleBriefRepoll") + "\nreturn _scheduleBriefRepoll;");
    const schedule = make((fn, ms) => { timers.push({fn, ms}); return timers.length; }, document, () => loads.push(1));
    schedule();
    assert(timers.length === 1 && timers[0].ms === 1500, "one 1.5 s timer");
    timers.shift().fn();
    assert(loads.length === 0, "a hidden tab fetched the briefing");
    assert(timers.length === 1, "the hidden tab must keep waiting (one timer), has " + timers.length);
    document.hidden = false;
    timers.shift().fn();
    assert(loads.length === 1 && timers.length === 0, "shown again: one fetch, no extra timer");
  });
}

run()
  .then(() => { console.log(passed + " briefing-conditional checks passed"); })
  .catch((e) => { console.error("FAIL (unexpected): " + (e && e.stack || e)); process.exit(1); });
