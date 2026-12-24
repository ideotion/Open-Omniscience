// Row 1078 (R1037): /static/oo-token.js, run as REAL code against a fake window.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// The server refuses every state-changing request without the per-start token, so the app's pages work only if this wrapper
// adds it to EVERY same-origin POST/PUT/PATCH/DELETE, leaves reads and other origins alone, never overrides a header a caller
// set, reads the token again once when the server says it is stale (and sends the request again only then, and only when the
// body can be sent twice). A source-level check cannot tell those apart, so the file itself is loaded and driven here.

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "oo-token.js"), "utf8");

function makeWorld(serverToken) {
  const calls = [];
  const state = { token: serverToken, tokenReads: 0 };
  function fakeFetch(input, init) {
    const url = typeof input === "string" ? input : input.url;
    const method = String((init && init.method) || (typeof input !== "string" && input.method) || "GET").toUpperCase();
    const headers = new Headers((init && init.headers) || (typeof input !== "string" ? input.headers : undefined));
    calls.push({ url, method, token: headers.get("X-OO-Action-Token") });
    if (url.endsWith("/api/legal/action-token")) {
      state.tokenReads++;
      return Promise.resolve(new Response(JSON.stringify({ token: state.token, header: "X-OO-Action-Token" }), { status: 200 }));
    }
    if (method !== "GET" && method !== "HEAD" && new URL(url, "http://127.0.0.1:8000/").origin === "http://127.0.0.1:8000"
        && headers.get("X-OO-Action-Token") !== state.token) {
      return Promise.resolve(new Response("{}", { status: 403, headers: { "X-OO-Action-Token-Refused": "1" } }));
    }
    return Promise.resolve(new Response("{}", { status: 200 }));
  }
  const window = { fetch: fakeFetch, location: { href: "http://127.0.0.1:8000/", origin: "http://127.0.0.1:8000" } };
  const ctx = vm.createContext({ window, Headers, Request, Response, ReadableStream, URL, Promise, String, Object });
  vm.runInContext(SRC, ctx);
  return { window, calls, state };
}

(async () => {
  // 1. a same-origin POST carries the server's token; the token is read once and kept
  {
    const w = makeWorld("T1");
    let r = await w.window.fetch("/api/x", { method: "POST", body: "{}" });
    assert.strictEqual(r.status, 200);
    r = await w.window.fetch("/api/y", { method: "delete" });
    assert.strictEqual(r.status, 200);
    const writes = w.calls.filter((c) => c.method !== "GET");
    assert.deepStrictEqual(writes.map((c) => c.token), ["T1", "T1"]);
    assert.strictEqual(w.state.tokenReads, 1, "the token is read once, not per request");
  }
  // 2. reads and other origins are left alone (no token sent anywhere else, no token read for them)
  {
    const w = makeWorld("T1");
    await w.window.fetch("/api/x");
    await w.window.fetch("/api/x", { method: "HEAD" });
    await w.window.fetch("https://elsewhere.example/api/x", { method: "POST" });
    assert.ok(w.calls.every((c) => c.token === null), JSON.stringify(w.calls));
    assert.strictEqual(w.state.tokenReads, 0);
  }
  // 3. a header the caller set is never replaced
  {
    const w = makeWorld("T1");
    await w.window.fetch("/api/x", { method: "PUT", headers: { "X-OO-Action-Token": "T1", "Content-Type": "application/json" } });
    assert.strictEqual(w.state.tokenReads, 0);
    assert.strictEqual(w.calls[0].token, "T1");
  }
  // 4. the server restarted: refused as stale, token read again, sent once more, and it passes
  {
    const w = makeWorld("T1");
    await w.window.fetch("/api/x", { method: "POST", body: "{}" });
    w.state.token = "T2";
    const r = await w.window.fetch("/api/x", { method: "POST", body: "{}" });
    assert.strictEqual(r.status, 200);
    assert.deepStrictEqual(w.calls.filter((c) => c.method === "POST").map((c) => c.token), ["T1", "T1", "T2"]);
    assert.strictEqual(w.state.tokenReads, 2);
  }
  // 5. a body that can be sent only once (a Request object) is not sent again: the refusal comes back as it came
  {
    const w = makeWorld("T1");
    await w.window.fetch("/api/x", { method: "POST", body: "{}" });
    w.state.token = "T2";
    const r = await w.window.fetch(new Request("http://127.0.0.1:8000/api/x", { method: "POST", body: "{}" }));
    assert.strictEqual(r.status, 403);
    assert.strictEqual(w.calls.filter((c) => c.method === "POST").length, 2);
  }
  // 6. the wrapper installs once (a second load does not wrap the wrapper)
  {
    const w = makeWorld("T1");
    const first = w.window.fetch;
    vm.runInContext(SRC, vm.createContext({ window: w.window, Headers, Request, Response, ReadableStream, URL, Promise, String, Object }));
    assert.strictEqual(w.window.fetch, first);
  }
  // 7. the token is never written anywhere but the request header
  const KEPT = /  function unconfirmed\(at\) \{\n.*\n  \}\n/;   // row 1491: the one place that keeps anything, and it is given only a time
  assert.ok(KEPT.test(SRC) && !/token|pending/i.test(SRC.match(KEPT)[0]) && (SRC.match(/unconfirmed\((?!at\)|0\)|Date\.now\(\)\))/g) || []).length === 0);
  assert.ok(!/localStorage\.|sessionStorage|console\.|[?&]token=|document\.cookie/.test(SRC.replace(KEPT, "")), "the token stays in the closure");
  console.log("oo-token node suite: 7 groups passed");
})().catch((e) => { console.error(e); process.exit(1); });
