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

  function readToken(again) {
    if (again || !pending) {
      var p = plain("/api/legal/action-token", { cache: "no-store", credentials: "same-origin" })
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
    if (SAFE[method] || !sameOrigin(url)) return plain(input, init);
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
})();
