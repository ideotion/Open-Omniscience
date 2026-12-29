// Row 1337: /static/oo-token.js keeps a browser connection free for the airplane button, Stop, the power button and the wipe.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// A browser keeps six connections to one address, shared by every tab; a request past the sixth waits inside it. The file is run as real code against a fake
// browser with exactly that limit, so a control that is not given room really does wait here.

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "oo-token.js"), "utf8");
const BASE = "http://127.0.0.1:8000";
const tick = (ms) => new Promise((go) => setTimeout(go, ms || 0));

// One browser: six connections, any number of tabs. `slow(path)` answers only when told to.
function makeBrowser() {
  const b = { sent: [], open: 0, line: [], slow: {}, channels: [], timers: [] };
  function pump() { while (b.open < 6 && b.line.length) b.line.shift()(); }
  b.fetch = (input, init) => new Promise((ok, no) => {
    const url = new URL(typeof input === "string" ? input : input.url, BASE);
    const method = String((init && init.method) || "GET").toUpperCase();
    const signal = init && init.signal;
    let started = false, over = false;
    const end = (fn, v) => { if (over) return; over = true; if (started) { b.open--; } else { b.line = b.line.filter((s) => s !== start); } fn(v); pump(); };
    if (signal && signal.aborted) return no(signal.reason);
    if (signal) signal.addEventListener("abort", () => end(no, signal.reason));
    function start() {
      started = true; b.open++;
      b.sent.push(method + " " + url.pathname);
      const body = url.pathname === "/api/legal/action-token" ? JSON.stringify({ token: "T" }) : "{}";
      const answer = () => end(ok, new Response(body, { status: 200 }));
      if (b.slow[url.pathname]) (b.held = b.held || []).push(answer); else setTimeout(answer, 0);
    }
    b.line.push(start); pump();
  });
  b.letGo = () => { const h = b.held || []; b.held = []; h.forEach((f) => f()); };
  b.tab = (withChannel, more) => {
    const window = { fetch: b.fetch, location: { href: BASE + "/", origin: BASE } };
    class BroadcastChannel {
      constructor(name) { this.name = name; b.channels.push(this); }
      postMessage(data) { for (const c of b.channels) if (c !== this && c.name === this.name) setTimeout(() => c.onmessage && c.onmessage({ data }), 0); }
    }
    const ctx = { window, Headers, Request, Response, ReadableStream, URL, Promise, String, Object, Set, Array, AbortController, setTimeout, clearTimeout, ...more };
    if (withChannel !== false) ctx.BroadcastChannel = BroadcastChannel;
    vm.runInContext(SRC, vm.createContext(ctx));
    return window;
  };
  return b;
}

const SIX = [0, 1, 2, 3, 4, 5];
const offline = (tab) => tab.fetch("/api/system/network", { method: "POST", body: "{}" });
// `ms` in steps of 10 that the event loop has to run one by one: a computer that stands still for a moment uses up one step, not the whole limit.
const steps = async (ms) => { for (let gone = 0; gone < ms; gone += 10) await tick(10); };
const within = (p, ms) => Promise.race([p, steps(ms).then(() => { throw new Error("it was still waiting after " + ms + " ms"); })]);

(async () => {
  // 1. the fake browser really holds a seventh request (without room being made)
  {
    const b = makeBrowser(); b.slow["/api/slow"] = 1;
    SIX.forEach(() => b.fetch("/api/slow"));
    await assert.rejects(within(b.fetch("/api/other", { method: "POST" }), 60), /still waiting/);
  }
  // 2. six slow reads in this tab: each control goes out at once, and every read is answered in the end
  for (const p of ["/api/system/network", "/api/scheduler/stop", "/api/system/shutdown", "/api/safety/panic"]) {
    const b = makeBrowser(); b.slow["/api/slow"] = 1;
    const tab = b.tab();
    const reads = SIX.map(() => tab.fetch("/api/slow"));
    await tick(5);
    const r = await within(tab.fetch(p, { method: "POST", body: "{}" }), 300);
    assert.strictEqual(r.status, 200);
    b.slow = {}; b.letGo();
    const all = await within(Promise.all(reads), 500);
    assert.ok(all.every((x) => x.status === 200), "the code that asked for a read sees only its answer");
    assert.strictEqual(b.sent.filter((s) => s === "GET /api/slow").length, 12, "each dropped read is sent again, once");
  }
  // 3. the six reads are in ANOTHER tab
  {
    const b = makeBrowser(); b.slow["/api/slow"] = 1;
    const other = b.tab(), tab = b.tab();
    const reads = SIX.map(() => other.fetch("/api/slow"));
    await tick(5);
    assert.strictEqual((await within(offline(tab), 300)).status, 200);
    b.slow = {}; b.letGo();
    await within(Promise.all(reads), 500);
  }
  // 4. a write is never dropped, nor an export the server makes one at a time; both are sent once
  {
    const b = makeBrowser(); b.slow["/api/write"] = 1; b.slow["/api/articles/export"] = 1;
    const tab = b.tab();
    const kept = [tab.fetch("/api/write", { method: "POST", body: "{}" }), tab.fetch("/api/articles/export?format=csv")];
    await tick(5);
    await within(offline(tab), 300);
    b.letGo();
    await within(Promise.all(kept), 300);
    assert.strictEqual(b.sent.filter((s) => /write|export/.test(s)).length, 2);
  }
  // 5. the caller's own abort still works: while the read runs, and while it stands aside for a control
  {
    const b = makeBrowser(); b.slow["/api/slow"] = 1; b.slow["/api/system/network"] = 1;
    const tab = b.tab();
    const one = new AbortController(), two = new AbortController();
    const first = tab.fetch("/api/slow", { signal: one.signal });
    const second = tab.fetch("/api/slow", { signal: two.signal });
    await tick(5);
    one.abort(new Error("the page moved on"));
    await assert.rejects(within(first, 100), /moved on/);
    const press = offline(tab);
    await tick(20);
    two.abort(new Error("the page moved on"));
    await assert.rejects(within(second, 100), /moved on/);
    b.letGo(); await press;
    assert.strictEqual(b.sent.filter((s) => s === "GET /api/slow").length, 2, "an aborted read is not sent again");
    // a reason that is no Error arrives as it is, also when the page leaves in the same moment as a press
    const three = new AbortController();
    const third = tab.fetch("/api/slow", { signal: three.signal });
    await tick(5);
    const again = offline(tab);
    three.abort("the page's own reason");
    await assert.rejects(within(third, 100), (e) => e === "the page's own reason");
    await tick(5); b.letGo(); await within(again, 300);
  }
  // 6. a control that never answers does not hold the reads for good
  {
    const b = makeBrowser(); b.slow["/api/system/network"] = 1;
    const tab = b.tab();
    offline(tab);
    await tick(20);
    const t = Date.now();
    await within(tab.fetch("/api/x"), 3000);
    assert.ok(Date.now() - t > 500, "it stood aside first");
  }
  // 7. a read that fails by itself fails for its caller, and a browser without BroadcastChannel still makes room in its own tab
  {
    const b = makeBrowser(); b.slow["/api/slow"] = 1;
    const tab = b.tab(false);
    const reads = SIX.map(() => tab.fetch("/api/slow"));
    await tick(5);
    await within(offline(tab), 300);
    b.slow = {}; b.letGo();
    await within(Promise.all(reads), 500);
    const real = b.fetch;
    const broken = { fetch: () => Promise.reject(new TypeError("failed to fetch")), location: { href: BASE + "/", origin: BASE } };
    vm.runInContext(SRC, vm.createContext({ window: broken, Headers, Request, Response, ReadableStream, URL, Promise, String, Object, Set, Array, AbortController, setTimeout, clearTimeout }));
    await assert.rejects(broken.fetch("/api/x"), /failed to fetch/);
    assert.ok(real);
  }
  // 8. the read behind a click on the airplane button (ooNow) and the token read of a wipe get room too; an ordinary state poll does not take it from others
  {
    for (const go of [(t) => t.fetch("/api/system/network", { ooNow: true }), (t) => t.fetch("/api/legal/action-token")]) {
      const b = makeBrowser(); b.slow["/api/slow"] = 1;
      const tab = b.tab();
      SIX.forEach(() => tab.fetch("/api/slow"));
      await tick(5);
      assert.strictEqual((await within(go(tab), 300)).status, 200);
    }
    const b = makeBrowser(); b.slow["/api/slow"] = 1;
    const tab = b.tab();
    const reads = SIX.map(() => tab.fetch("/api/slow"));
    await tick(5);
    const poll = tab.fetch("/api/system/network");
    await tick(30);
    assert.strictEqual(b.sent.filter((s) => s === "GET /api/slow").length, 6);
    b.slow = {}; b.letGo();
    await Promise.all(reads.concat(poll));
  }
  // 9. the task manager's Stop is a control too, in both spellings of its address
  for (const id of ["collect:current", encodeURIComponent("collect:current")]) {
    const b = makeBrowser(); b.slow["/api/slow"] = 1;
    const tab = b.tab();
    SIX.forEach(() => tab.fetch("/api/slow"));
    await tick(5);
    assert.strictEqual((await within(tab.fetch("/api/jobs/" + id + "/cancel", { method: "POST" }), 300)).status, 200);
  }
  // 10. going offline from a page overtakes an earlier request to go online that still waits inside the browser, in every tab; its caller gets the server's own refusal
  {
    const on = JSON.stringify({ online: true });
    for (const [p, body] of [["/api/scheduler/run-now"], ["/api/scheduler/start"], ["/api/system/unattended/start", "{}"], ["/api/system/network", on],
      ["/api/system/egress-window", "{}"], ["/api/diagnostics/release-run", "{}"], ["/api/diagnostics/release-run/resume", "{}"]]) {
      for (const [stop, how] of [["/api/system/network", JSON.stringify({ online: false })], ["/api/scheduler/stop"], ["/api/jobs/collect%3Acurrent/cancel"], ["/api/safety/panic", "{}"]]) {
        for (const same of [true, false]) {
          const b = makeBrowser();
          const one = b.tab(), two = same ? one : b.tab();
          await one.fetch("/api/warm", { method: "POST" }); await two.fetch("/api/warm", { method: "POST" });   // both tabs hold the token
          b.slow["/api/write"] = 1;
          const writes = SIX.map(() => one.fetch("/api/write", { method: "POST" }));   // writes are never dropped, so the six are full
          await tick(5);
          const go = one.fetch(p, { method: "POST", body });
          await tick(5);
          const off = two.fetch(stop, { method: "POST", body: how });
          const res = await within(go, 300);
          assert.strictEqual(res.status, 409, p);
          assert.strictEqual((await res.json()).detail.error, "Cancelled.");
          b.slow = {}; b.letGo();
          assert.strictEqual((await within(off, 500)).status, 200);
          await Promise.all(writes);
          assert.deepStrictEqual(b.sent.filter((s) => s === "POST " + p).length, p === stop ? 1 : 0, p + " after " + stop);
        }
      }
    }
  }
  // 11. nothing else is overtaken: a later start goes out, going online and shutting down overtake nothing, and a caller's own abort keeps its reason
  {
    const b = makeBrowser(); const tab = b.tab();
    await offline(tab);
    assert.strictEqual((await tab.fetch("/api/scheduler/start", { method: "POST" })).status, 200);
    b.slow["/api/scheduler/start"] = 1;
    const go = tab.fetch("/api/scheduler/start", { method: "POST" });
    await tick(5);
    await tab.fetch("/api/system/network", { method: "POST", body: JSON.stringify({ online: true }) });
    await tab.fetch("/api/system/shutdown", { method: "POST", body: "{}" });
    b.slow = {}; b.letGo();
    assert.strictEqual((await within(go, 300)).status, 200);
    b.slow["/api/scheduler/run-now"] = 1;
    const mine = new AbortController();
    const mineGo = tab.fetch("/api/scheduler/run-now", { method: "POST", signal: mine.signal });
    await tick(5);
    mine.abort(new Error("mine"));
    await assert.rejects(within(mineGo, 300), /mine/);
  }
  // 12. "Scrape now": nothing is waited for between the consent and the start, so an airplane press made while its question waits is not undone
  {
    const page = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-sources.js"), "utf8");
    const at = page.indexOf("async function schedulerRunNow(");
    const body = page.slice(at, page.indexOf("\n    }\n", at) + 6);
    let online = true, answer;
    const log = [];
    const ctx = {
      window: {}, console, setInterval: () => 0, clearInterval: () => {}, renderSchedStatus: () => {}, toast: () => {}, _startRefusalMsg: () => "",
      ensureOnline: async () => { log.push("consent " + online); return online; },
      arbitrate: () => { log.push("question"); return new Promise((go) => { answer = go; }); },
      api: async (p) => { log.push(p); online = true; return {}; },
    };
    vm.runInContext(body + "\nthis.run = schedulerRunNow;", vm.createContext(ctx));
    const run = ctx.run();
    await tick(5);
    online = false;   // the airplane press
    answer(true);
    await run;
    assert.deepStrictEqual(log, ["question", "consent false"]);
    assert.strictEqual(online, false);
  }
  // 13. nothing is left on a caller's signal that outlives its reads, and an abort still reaches a read, held or under way
  {
    const { getEventListeners } = require("events");
    const b = makeBrowser(); const tab = b.tab(true, { AbortSignal });
    const mine = new AbortController();
    for (let i = 0; i < 20; i++) await tab.fetch("/api/x", { signal: mine.signal });
    b.slow["/api/slow"] = 1;
    const slow = [tab.fetch("/api/slow", { signal: mine.signal }), tab.fetch("/api/slow", { signal: mine.signal })];
    await tick(5);
    b.slow["/api/scheduler/stop"] = 1;
    const stop = tab.fetch("/api/scheduler/stop", { method: "POST" });   // the reads are dropped and wait
    await tick(5);
    assert.ok(getEventListeners(mine.signal, "abort").length <= 2);
    b.slow = {}; b.letGo();
    await stop; await Promise.all(slow);
    assert.strictEqual(getEventListeners(mine.signal, "abort").length, 0);
    b.slow["/api/slow"] = 1;
    const last = tab.fetch("/api/slow", { signal: mine.signal });
    await tick(5);
    mine.abort(new Error("mine"));
    await assert.rejects(within(last, 300), /mine/);
  }
  console.log("oo-make-room node suite: 13 groups passed");
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
