// One disclosure for every way of going online, run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// ensureOnline (app-core.js) opens the consent popup unless the caller's own screen already carries the popup's complete
// disclosure. The functions are EXTRACTED from the shipped module; the DOM is the smallest one that has parents and
// visibility, and only the network answers, the lane renderer and the POST are stubs.

"use strict";
const assert = require("assert");
const APP = require("./app_source.js").appJs();

function extract(name) {
  const at0 = APP.search(new RegExp("(?:async )?function " + name + "\\("));
  assert.ok(at0 !== -1, name + " not found -- was it renamed?");
  const start = APP.lastIndexOf("\n", at0) + 1;
  const open = APP.indexOf("{\n", at0);
  let d = 0, j = open;
  for (; j < APP.length; j++) {
    if (APP[j] === "{") d++;
    else if (APP[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return APP.slice(start, j) + "\n";
}

class El {
  constructor(shown) { this.kids = []; this.parentNode = null; this.shown = shown !== false; this.textContent = ""; this.style = {}; this.disabled = false; this.open = false; }
  appendChild(k) {
    if (k.parentNode) k.parentNode.kids = k.parentNode.kids.filter((x) => x !== k);
    k.parentNode = this; this.kids.push(k); return k;
  }
  contains(k) { for (let n = k; n; n = n.parentNode) if (n === this) return true; return false; }
  getClientRects() { for (let n = this; n; n = n.parentNode) if (!n.shown) return []; return [1]; }
  querySelector() { return this.reason; }
  showModal() { this.open = this.shown = true; }
  close() { this.open = this.shown = false; }
}

function harness(answers) {
  const nodes = {
    "net-consent": new El(false), "net-consent-disclosure": new El(), "net-disclosure": new El(), "net-consent-lanes": new El(),
    "net-consent-ifaces": new El(), "net-consent-ok": new El(), "net-consent-cancel": new El(),
    "guide-wizard": new El(), "gw-disclosure": new El(), "gw-go-online": new El(),
  };
  nodes["net-consent"].reason = new El();
  nodes["net-consent"].appendChild(nodes["net-consent-disclosure"]);
  nodes["net-consent-disclosure"].appendChild(nodes["net-disclosure"]);
  nodes["net-disclosure"].appendChild(nodes["net-consent-lanes"]);
  nodes["net-disclosure"].appendChild(nodes["net-consent-ifaces"]);
  nodes["guide-wizard"].appendChild(nodes["gw-disclosure"]);
  nodes["guide-wizard"].open = true;
  const posts = [], timers = [], held = [];
  const api = (p) => {
    if (answers && answers[p] === "hold") return new Promise((r) => held.push(r));
    return Promise.resolve(p === "/api/system/network" ? { online: false } : p === "/api/system/interfaces" ? { interfaces: [] } : {});
  };
  const document = { getElementById: (id) => nodes[id] || null };
  const src = "const _NET_CONSENT_READ_MS = 2000;\nlet _netConsentGen = 0, _netDisclosedIn = null;\n"
    + ["_netConsentConfig", "_netDisclosureShown", "_netDisclose", "_gwRenderFinish", "ensureOnline", "_ensureOnlineAsk"].map(extract).join("")
    + "return { ensureOnline, _gwRenderFinish, _netDisclosureShown };";
  const fns = new Function("api", "document", "window", "setTimeout", "$", "_renderNetLanes", "_paintNetwork", "_postGoOnline", "ooLive", "toast", src)(
    api, document, {}, (fn) => { timers.push(fn); return timers.length; }, (id) => nodes[id] || null,
    () => { nodes["net-consent-lanes"].textContent = "THE LANES"; }, () => {}, async () => { posts.push(1); return true; },
    (el, render) => { el.textContent = render(); }, () => {});
  return { fns, nodes, posts, timers, held };
}
const tick = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

(async () => {
  // The guide's last step: the popup's own element is on it, complete, before its button can be pressed; one click goes online.
  {
    const h = harness(), n = h.nodes;
    const drawn = h.fns._gwRenderFinish();
    assert.strictEqual(n["gw-go-online"].disabled, true, "the guide's button is live before the list is drawn");
    assert.strictEqual(h.fns._netDisclosureShown(n["gw-disclosure"]), false, "an unfinished disclosure counts as shown");
    await drawn;
    assert.ok(n["gw-disclosure"].contains(n["net-consent-lanes"]), "the lane list is not on the guide's last step");
    assert.strictEqual(n["net-consent-lanes"].textContent, "THE LANES");
    assert.strictEqual(n["gw-go-online"].disabled, false, "the guide's button stayed off after the list was drawn");
    assert.strictEqual(await h.fns.ensureOnline("Go", { shownIn: n["gw-disclosure"] }), true);
    assert.strictEqual(h.posts.length, 1);
    assert.strictEqual(n["net-consent"].open, false, "a second dialog asked the same question");
  }
  // Naming a screen is not enough. In every one of these the popup opens, with the list in it, and nothing is sent.
  const other = new El();
  const cases = [
    ["the disclosure was never drawn", async () => {}, (n) => n["gw-disclosure"]],
    ["the disclosure is still being read", async (h) => { h.fns._gwRenderFinish(); }, (n) => n["gw-disclosure"], { "/api/system/interfaces": "hold" }],
    ["the screen that holds it is hidden", async (h) => { await h.fns._gwRenderFinish(); h.nodes["guide-wizard"].shown = false; }, (n) => n["gw-disclosure"]],
    ["another screen is named", async (h) => { await h.fns._gwRenderFinish(); }, () => other],
    ["a bare true is given for the screen", async (h) => { await h.fns._gwRenderFinish(); }, () => true],
    ["the old skipDialog option is given", async (h) => { await h.fns._gwRenderFinish(); }, () => undefined],
    ["the element was taken away", async (h) => { await h.fns._gwRenderFinish(); other.appendChild(h.nodes["net-disclosure"]); }, (n) => n["gw-disclosure"]],
  ];
  for (const [what, before, screen, answers] of cases) {
    const h = harness(answers), n = h.nodes;
    await before(h); await tick();
    const asked = h.fns.ensureOnline("Go", { shownIn: screen(n), skipDialog: true });
    await tick();
    assert.strictEqual(h.posts.length, 0, what + ": it went online without the list");
    assert.strictEqual(n["net-consent"].open, true, what + ": the popup did not open");
    assert.ok(n["net-consent"].contains(n["net-consent-lanes"]), what + ": the popup opened without the list");
    n["net-consent-cancel"].onclick();
    assert.strictEqual(await asked, false);
    // The guide draws it again after a refusal, so its list comes back and its button with it.
    if (!answers) {
      n["guide-wizard"].shown = true;
      await h.fns._gwRenderFinish();
      assert.strictEqual(h.fns._netDisclosureShown(n["gw-disclosure"]), true, what + ": the guide's list did not come back");
    }
  }
  // An answer that lands after the popup took the element does not mark the guide's screen as complete.
  {
    const h = harness({ "/api/system/interfaces": "hold" }), n = h.nodes;
    h.fns._gwRenderFinish(); await tick();
    h.fns.ensureOnline("Go", {}); await tick();
    h.held.shift()({ interfaces: [] }); await tick();
    assert.strictEqual(h.fns._netDisclosureShown(n["gw-disclosure"]), false);
    assert.strictEqual(n["gw-go-online"].disabled, true, "a late answer gave the guide's button back while the popup held the list");
  }
  console.log("net_disclosure_node_test.js: OK");
})().catch((e) => { console.error(e); process.exit(1); });
