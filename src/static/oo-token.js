/* Row 1078 (R1037): every state-changing request the app's own pages make carries the per-start action token.
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 *
 * The server refuses a POST, PUT, PATCH or DELETE that does not carry the token in the X-OO-Action-Token header
 * (src/api/main.py csrf_and_security_headers, src/api/action_token.py). This file is loaded FIRST on every page that runs a
 * script (tests/test_action_token_every_route_row1078.py pins that), and wraps window.fetch once: a same-origin request
 * with one of those methods gets the header, read once from GET /api/legal/action-token (which answers while locked too).
 * A request that already carries the header is left as it is. When the server answers that the token is stale (it
 * restarted, so it made a new one: the X-OO-Action-Token-Refused header), the token is read again and the request sent
 * once more; that refusal comes before any route runs, so nothing is done twice. A body that can be read only once (a
 * stream, or a Request object) is not sent again: the refusal is returned as it came.
 *
 * Row 1337: a browser keeps six connections to one address, shared by every tab, and a request past the sixth waits INSIDE the
 * browser: six slow reads held the airplane button for as long as they ran. So for the controls in PRESS (and the token read that
 * goes with one) every tab drops the reads it is still waiting for, the control goes out on a free connection, and the dropped
 * reads are sent again as soon as it has answered, or after HOLD_MS. The code that asked for a read sees none of this: it gets
 * the second answer. (A dropped read may still be running on the server, which can then call itself busy to the second one: api() in
 * app-core.js tries again, as it does for any busy answer.) Only a GET or HEAD whose answer has not begun is dropped; a write is not (one exception: OPENS), nor the few
 * exports the server makes one at a time (KEPT).
 *
 * Going offline also ends what was asked for BEFORE it and could still open the network (OPENS): such a request may be waiting inside
 * the browser, where the server cannot tell that it is the older one, so every tab drops the ones it is waiting for and answers their
 * callers with a refusal (OVERTAKEN).
 *
 * A press to go offline and a confirmed wipe also count when their page is closed at once (row 1491). Each goes to an address of its own, without a body: the web
 * server gives up a request that has one when its connection closes before it was read. keepalive lets the browser finish it, and the token is read when the page
 * loads, so a first press is one request. A press to go offline with no answer yet leaves its time in localStorage (UNCONFIRMED), and app-core.js looks for it at the
 * next load; an answer removes it, as does a later press to go online. A wipe leaves nothing: that would be a trace that one was asked for.
 *
 * The token is kept in this closure only: never in a URL, storage, the console or the DOM.
 */
(function () {
  "use strict";
  if (typeof window === "undefined" || typeof window.fetch !== "function" || window.fetch.__ooToken) return;
  var HEADER = "X-OO-Action-Token";
  var REFUSED = "X-OO-Action-Token-Refused";
  var SAFE = { GET: 1, HEAD: 1, OPTIONS: 1 };
  var plain = window.fetch.bind(window);
  var pending = null;

  // the task manager's Stop is the job "collect:current", whose colon encodeURIComponent writes as %3A
  var PRESS = { "/api/jobs/collect:current/cancel": 1, "/api/jobs/collect%3Acurrent/cancel": 1, "/api/system/network": 1, "/api/scheduler/stop": 1, "/api/system/shutdown": 1, "/api/safety/panic": 1 };
  var TOKEN_PATH = "/api/legal/action-token";
  // The server runs one of each at a time and refuses the next at once, so in all tabs together they cannot take all six.
  var KEPT = { "/api/articles/export": 1, "/api/diagnostics/source-quality": 1, "/api/diagnostics/keywords": 1 };
  var OPENS = { "/api/system/network": 1, "/api/scheduler/start": 1, "/api/scheduler/run-now": 1, "/api/system/unattended/start": 1, "/api/system/egress-window": 1, "/api/diagnostics/release-run": 1, "/api/diagnostics/release-run/resume": 1 };
  // two sentences the pages translate; they say what was pressed, not that the server has accepted it, which is not known yet
  var OVERTAKEN = { detail: { error: "Cancelled.", network: "Going offline — cutting new network requests…" } };
  var OFFLINE_URL = "/api/system/network/offline", WIPE_URL = "/api/safety/panic/confirmed";
  var UNCONFIRMED = "oo.net.offline-unconfirmed";
  var HOLD_MS = 1500;
  var waiting = new Set();   // the reads whose answer has not begun
  var opening = new Set();   // the requests that open the network and have no answer yet
  var presses = 0;           // the controls this tab is waiting on
  var hold = null;           // while reads stay off the connections: {over, end, timer}
  var tabs = null;
  try {
    tabs = new BroadcastChannel("oo-make-room");
    tabs.onmessage = function (e) {
      if (e.data === "offline") overtake(); else if (e.data === "press") makeRoom(); else if (!presses) goOn();
    };
  } catch (_e) { /* no such channel in this browser: this tab's own reads still make room */ }

  function tell(what) { try { if (tabs) tabs.postMessage(what); } catch (_e) { /* the control goes out all the same */ } }

  function makeRoom() {
    if (hold) clearTimeout(hold.timer);
    else { hold = {}; hold.over = new Promise(function (end) { hold.end = end; }); }
    hold.timer = setTimeout(goOn, HOLD_MS);
    Array.from(waiting).forEach(function (r) { r.drop(); });
  }

  function goOn() {
    if (!hold) return;
    var h = hold;
    hold = null;
    clearTimeout(h.timer);
    h.end();
  }

  function overtake() { Array.from(opening).forEach(function (r) { r.drop(); }); }

  // A request that opens the network: an answer, or OVERTAKEN when the app is sent offline from a page before there is one.
  function open(send, init) {
    var own = new AbortController(), overtaken = false;
    var mine = { drop: function () { overtaken = true; own.abort(); } };
    var next = {};
    if (init) for (var k in init) next[k] = init[k];
    next.signal = both(init && init.signal, own);
    opening.add(mine);
    return send(next).then(function (res) { opening.delete(mine); return res; }, function (e) {
      opening.delete(mine);
      if (!overtaken) throw e;
      return new Response(JSON.stringify(OVERTAKEN), { status: 409, headers: { "Content-Type": "application/json" } });
    });
  }

  function unconfirmed(at) {
    try { if (at) window.localStorage.setItem(UNCONFIRMED, String(at)); else window.localStorage.removeItem(UNCONFIRMED); } catch (_e) { /* no storage: the press goes out all the same */ }
  }

  // the same request without its body, at the address that says it; null when it is not one of the two, or not said in so many words
  function bare(path, init) {
    var body = init && init.body, url = null;
    if (typeof body !== "string") return null;
    if (path === "/api/system/network" && /^\s*\{\s*"online"\s*:\s*false\s*\}\s*$/.test(body)) url = OFFLINE_URL;
    if (path === "/api/safety/panic" && /^\s*\{\s*"confirm"\s*:\s*true\s*\}\s*$/.test(body)) url = WIPE_URL;
    if (!url) return null;
    var next = {};
    for (var k in init) if (k !== "body") next[k] = init[k];
    next.keepalive = true;
    return { url: url, init: next };
  }

  function press(send) {
    presses++;
    makeRoom();
    tell("press");
    function settled() { if (--presses === 0) { goOn(); tell("done"); } }
    var p;
    try { p = send(); } catch (e) { settled(); throw e; }
    p.then(settled, settled);
    return p;
  }

  // The caller's signal (if any) and ours: either ends the request, its body too. AbortSignal.any leaves nothing behind on a signal that outlives the request.
  function both(signal, own) {
    if (!signal) return own.signal;
    if (typeof AbortSignal !== "undefined" && AbortSignal.any) return AbortSignal.any([signal, own.signal]);
    if (signal.aborted) own.abort(signal.reason);
    else signal.addEventListener("abort", function () { own.abort(signal.reason); }, { once: true });
    return own.signal;
  }

  // what a fetch the caller aborted fails with; older browsers keep no reason on the signal
  function why(signal, e) { return signal.reason !== undefined ? signal.reason : (e || new DOMException("The operation was aborted.", "AbortError")); }

  function read(input, init, signal) {
    // resolves when `on` does, or as soon as the caller aborts; no listener stays behind on a signal that outlives the read
    function orLeft(on) {
      if (!signal) return on;
      return new Promise(function (go) {
        signal.addEventListener("abort", go, { once: true });
        on.then(function () { signal.removeEventListener("abort", go); go(); });
      });
    }
    function go() {
      if (signal && signal.aborted) return Promise.reject(why(signal));
      if (hold) return orLeft(hold.over).then(go);
      var own = new AbortController(), dropped = false;
      var mine = { drop: function () { dropped = true; own.abort(); } };
      var next = {};
      if (init) for (var k in init) next[k] = init[k];
      next.signal = both(signal, own);
      waiting.add(mine);
      return plain(input, next).then(function (res) {
        waiting.delete(mine);
        return res;
      }, function (e) {
        waiting.delete(mine);
        if (signal && signal.aborted) throw why(signal, e);
        if (!dropped) throw e;
        return go();
      });
    }
    return go();
  }

  function readToken(again) {
    if (again || !pending) {
      var p = plain(TOKEN_PATH, { cache: "no-store", credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (d) { return (d && typeof d.token === "string") ? d.token : ""; })
        .catch(function () { return ""; });
      pending = p;
      // a failed read is not kept (the next request tries again), unless a newer read has replaced it already
      p.then(function (t) { if (!t && pending === p) pending = null; });
    }
    return pending;
  }

  function sameOrigin(url) {
    try { return new URL(url, window.location.href).origin === window.location.origin; } catch (_e) { return false; }
  }

  function wrapped(input, init) {
    try { return wrap(input, init); } catch (e) { return Promise.reject(e); }  // as fetch does: a bad header rejects, never throws
  }

  function wrap(input, init) {
    var isRequest = typeof Request !== "undefined" && input instanceof Request;
    var method = String((init && init.method) || (isRequest ? input.method : "GET")).toUpperCase();
    var url = isRequest ? input.url : String(input);
    if (!sameOrigin(url)) return plain(input, init);
    var path = new URL(url, window.location.href).pathname;
    if (SAFE[method]) {
      if (typeof AbortController === "undefined" || method === "OPTIONS" || KEPT[path]) return plain(input, init);
      // The token read by a page is the first half of a wipe; ooNow marks the state read behind a click on the airplane button.
      if (path === TOKEN_PATH || (init && init.ooNow)) return press(function () { return plain(input, init); });
      return read(input, init, (init && init.signal) || (isRequest ? input.signal : null));
    }
    if (typeof AbortController === "undefined") return write(input, init, isRequest);
    // the one address that goes both ways: only a body that says online is a request to open
    var online = path === "/api/system/network" && /"online"\s*:\s*true/.test(String((init && init.body) || ""));
    var opens = path === "/api/system/network" ? online : OPENS[path] && method === "POST";
    var now = isRequest || method !== "POST" ? null : bare(path, init);
    var send = opens ? function () {
      return open(function (next) { return write(input, next, isRequest); }, init).then(function (res) { if (res.ok) unconfirmed(0); return res; });
    } : now ? function () { return write(now.url, now.init, false); } : function () { return write(input, init, isRequest); };
    if (now && now.url === OFFLINE_URL) {
      var sent = send;
      send = function () { unconfirmed(Date.now()); return sent().then(function (res) { unconfirmed(0); return res; }); };  // a refusal is an answer too: the page says it
    }
    if (!PRESS[path]) return send();
    if (!opens && path !== "/api/system/shutdown") { overtake(); tell("offline"); }
    return press(send);
  }

  function write(input, init, isRequest) {
    var headers = new Headers((init && init.headers) || (isRequest ? input.headers : undefined));
    if (headers.has(HEADER)) return plain(input, init);
    var body = init && init.body;
    var once = isRequest || (typeof ReadableStream !== "undefined" && body instanceof ReadableStream);
    function send(token) {
      var h = new Headers(headers);
      h.set(HEADER, token);
      var next = {};
      if (init) for (var k in init) next[k] = init[k];
      next.headers = h;
      return plain(input, next);
    }
    return readToken(false).then(function (token) {
      return send(token).then(function (res) {
        if (res.status !== 403 || once || !res.headers.get(REFUSED)) return res;
        return readToken(true).then(function (fresh) { return fresh && fresh !== token ? send(fresh) : res; });
      });
    });
  }
  wrapped.__ooToken = true;
  window.fetch = wrapped;
  if (window.addEventListener) window.addEventListener("load", function () { readToken(false); }, { once: true });
})();
