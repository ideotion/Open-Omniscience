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
  constructor(shown) { this.kids = []; this.parentNode = null; this.shown = shown !== false; this.textContent = ""; this.style = {}; this.disabled = false; this.open = false; this.onclose = []; this.onclick = null; }
  appendChild(k) {
    if (k.parentNode) k.parentNode.kids = k.parentNode.kids.filter((x) => x !== k);
    k.parentNode = this; this.kids.push(k); return k;
  }
  contains(k) { for (let n = k; n; n = n.parentNode) if (n === this) return true; return false; }
  getClientRects() { for (let n = this; n; n = n.parentNode) if (!n.shown) return []; return [1]; }
  querySelector() { return this.reason; }
  showModal() { this.open = this.shown = true; }
  close() { this.open = this.shown = false; const l = this.onclose; this.onclose = []; l.forEach(([fn, o]) => { if (!(o && o.once)) this.onclose.push([fn, o]); fn(); }); }
  addEventListener(k, fn, o) { if (k === "close") this.onclose.push([fn, o]); }
  setAttribute() {}
}

function harness(answers, posted) {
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
  for (const id of ["gw-next", "gw-back", "gw-finish", "gw-close", "gw-stay-offline"]) nodes[id] = new El();
  const toasts = [], posts = [], timers = [], held = [], painted = [];
  const api = (p) => {
    if (answers && answers[p] === "hold") return new Promise((r) => held.push(r));
    if (answers && typeof answers[p] === "function") return Promise.resolve(answers[p]());
    return Promise.resolve(p === "/api/system/network" ? { online: false } : p === "/api/system/interfaces" ? { interfaces: [] } : {});
  };
  const document = { getElementById: (id) => nodes[id] || null };
  // _wireGuide is an IIFE that runs once at load: its real body, called here on the fake page.
  const src = "const _NET_CONSENT_READ_MS = 2000;\nlet _netConsentGen = 0, _netDisclosedIn = null;\n"
    + "const _GW_STEPS = ['depth', 'sources', 'finish']; let _gwIdx = 2;\n"
    + "let saved = () => Promise.resolve(); const _gwApplySourcePrefs = () => saved(), _gwApplyDepth = () => {}, _gwT = (x) => x;\n"
    + "const _gwPaint = () => { painted.push(_gwIdx); if (_GW_STEPS[_gwIdx] === 'finish') _gwRenderFinish(); }, _gwRenderStart = () => {};\n"
    + "const closeGuide = () => $('guide-wizard').close();\n"
    + ["_netConsentConfig", "_netDisclosureShown", "_netDisclose", "_gwRenderFinish", "ensureOnline", "_ensureOnlineAsk", "openGuide"].map(extract).join("")
    + extract("_wireGuide").replace("(function", "function")
    + "_wireGuide();\nreturn { ensureOnline, _gwRenderFinish, _netDisclosureShown, openGuide, step: (i) => { _gwIdx = i; }, saving: (p) => { saved = () => p; } };";
  const fns = new Function("api", "document", "window", "setTimeout", "$", "_renderNetLanes", "_paintNetwork", "_postGoOnline", "ooLive", "toast", "painted", src)(
    api, Object.assign(document, { querySelector: () => null }), {}, (fn) => { timers.push(fn); return timers.length; }, (id) => nodes[id] || null,
    () => { nodes["net-consent-lanes"].textContent = "THE LANES"; }, () => {}, async () => { posts.push(1); return posted !== false; },
    (el, render) => { el.textContent = render(); }, (m) => { toasts.push(m); }, painted);
  return { toasts, fns, nodes, posts, timers, held, painted };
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
  // THE POPUP KEEPS ITS LIST. Nothing the guide does later may take it out from under a live "Go online" (the first reads of
  // this change found three ways it could), and the click counts only beside the complete list.
  const popupKeepsIt = async (what, h, asked) => {
    const n = h.nodes; await tick();
    assert.strictEqual(n["net-consent"].open, true, what + ": the popup is not open");
    assert.ok(n["net-consent"].contains(n["net-consent-lanes"]), what + ": the popup lost its list");
    assert.strictEqual(n["net-consent-ok"].disabled, false, what);
    await n["net-consent-ok"].onclick();
    assert.strictEqual(await asked, true, what);
    assert.strictEqual(h.posts.length, 1, what);
  };
  {
    const h = harness(); let release;                       // Next is still saving when the guide is closed and the popup opened
    h.fns.step(1); h.fns.saving(new Promise((r) => { release = r; }));
    h.nodes["gw-next"].onclick(); await tick();
    h.nodes["guide-wizard"].close();
    const asked = h.fns.ensureOnline("Go", {}); await tick(); release();
    await popupKeepsIt("a slow save after Next", h, asked);
    assert.deepStrictEqual(h.painted, [], "a closed guide moved on to its last step");
  }
  {
    const h = harness();                                    // the popup is up while the guide is on its last step
    const asked = h.fns.ensureOnline("Go", {}); await tick();
    h.fns._gwRenderFinish();
    await popupKeepsIt("a redraw of the guide under the popup", h, asked);
  }
  {
    const h = harness(); h.nodes["guide-wizard"].close();   // the first-load order: the popup opens, then the guide wants to
    const asked = h.fns.ensureOnline("Go", {}); await tick();
    h.fns.openGuide();
    assert.strictEqual(h.nodes["guide-wizard"].open, false, "the guide opened on top of an open network question");
    await popupKeepsIt("the guide opening late", h, asked);
    assert.strictEqual(h.nodes["guide-wizard"].open, true, "the guide never opened once the question was answered");
  }
  {
    const h = harness(), n = h.nodes;                       // whatever else takes the element: nothing is sent, the list comes back
    const asked = h.fns.ensureOnline("Go", {}); await tick();
    other.appendChild(n["net-disclosure"]);
    await n["net-consent-ok"].onclick(); await tick();
    assert.strictEqual(h.posts.length, 0, "the popup went online without its list");
    await popupKeepsIt("a list taken away", h, asked);
  }
  // The guide's own button: closing the guide while its picks are being saved asks nothing and sends nothing; a refused
  // request gives the list and the button back; a closed popup gives them back too.
  {
    const h = harness(), n = h.nodes; let release;
    await h.fns._gwRenderFinish();
    h.fns.saving(new Promise((r) => { release = r; }));
    const clicked = n["gw-go-online"].onclick(); await tick();
    n["gw-stay-offline"].onclick(); release(); await clicked; await tick();
    assert.strictEqual(n["net-consent"].open, false, "Stay offline was answered with the network question");
    assert.strictEqual(h.posts.length, 0);
  }
  {
    const h = harness(), n = h.nodes;
    await h.fns._gwRenderFinish();
    n["guide-wizard"].shown = false;                        // forces the popup, which the reader then refuses
    const clicked = n["gw-go-online"].onclick(); await tick();
    assert.strictEqual(n["net-consent"].open, true);
    n["guide-wizard"].shown = true; n["net-consent-cancel"].onclick(); await clicked; await tick();
    assert.strictEqual(h.fns._netDisclosureShown(n["gw-disclosure"]), true, "the list did not come back to the guide");
    assert.strictEqual(n["gw-go-online"].disabled, false, "the guide's button stayed off");
  }
  {
    const h = harness(), n = h.nodes;                       // another caller's popup, over the guide's last step, is refused
    await h.fns._gwRenderFinish();
    const asked = h.fns.ensureOnline("Go", {}); await tick();
    n["net-consent-cancel"].onclick(); await asked; await tick();
    assert.strictEqual(h.fns._netDisclosureShown(n["gw-disclosure"]), true, "the popup closed and the guide stayed without its list");
    assert.strictEqual(n["gw-go-online"].disabled, false);
  }
  // A click that was taken back stays taken back, whatever was slow and whatever is drawn afterwards. Reopening the guide (or
  // Back, then Next) draws a new list, which vouches only for a click made beside it.
  const slowSave = (h, p) => { h.fns.saving(p); }, slowState = (h, p) => { h.state = p; };
  const leave = {
    "Stay offline": (n) => n["gw-stay-offline"].onclick(),
    "Stay offline, then the guide again": async (n, h) => { n["gw-stay-offline"].onclick(); n["guide-wizard"].showModal(); await h.fns._gwRenderFinish(); },
    "Back": (n) => n["gw-back"].onclick(),
    "Back, then Next": async (n, h) => { n["gw-back"].onclick(); h.fns.saving(Promise.resolve()); await n["gw-next"].onclick(); await tick(); },
  };
  for (const [slowName, slow] of [["the save", slowSave], ["the state read", slowState], ["a state read that fails", slowState]]) {
    for (const online of [false, true]) for (const [what, go] of Object.entries(leave)) {
      const h = harness({ "/api/system/network": () => (h.state || { online }) }), n = h.nodes; let release;
      const label = what + " during " + slowName + (online ? " (already online)" : "");
      await h.fns._gwRenderFinish();
      slow(h, new Promise((r, no) => { release = () => (/fails/.test(slowName) ? no(new Error("x")) : r({ online })); }));
      const clicked = n["gw-go-online"].onclick(); await tick();
      await go(n, h); release(); await clicked; await tick();
      assert.strictEqual(h.posts.length, 0, label + ": the withdrawn click went online");
      assert.strictEqual(n["net-consent"].open, false, label + ": the withdrawn click asked the network question");
      assert.strictEqual(h.toasts.length, 0, label + ": it said it was collecting");
      if (/again|Next/.test(what)) assert.strictEqual(n["gw-go-online"].disabled, false, label + ": the new list has no button");
    }
  }
  {
    const h = harness(null, false), n = h.nodes;            // the server refuses the guide's own request: list and button come back
    await h.fns._gwRenderFinish();
    await n["gw-go-online"].onclick(); await tick();
    assert.strictEqual(h.posts.length, 1);
    assert.strictEqual(n["guide-wizard"].open, true, "a refused request closed the guide");
    assert.strictEqual(n["gw-go-online"].disabled, false, "a refused request left the guide's button off");
  }
  // The guide draws its list only on its last step and only while it is open.
  for (const off of [(h) => h.fns.step(1), (h) => { h.nodes["guide-wizard"].open = false; }]) {
    const h = harness(), n = h.nodes; off(h); await h.fns._gwRenderFinish();
    assert.ok(!n["gw-disclosure"].contains(n["net-disclosure"]), "the guide took the list while it was not showing it");
  }
  // A second drawing starts from "not shown", so an earlier complete one never vouches for it.
  {
    let slow = false; const h = harness({ "/api/system/interfaces": () => (slow ? new Promise(() => {}) : { interfaces: [] }) }), n = h.nodes;
    await h.fns._gwRenderFinish(); slow = true; h.fns._gwRenderFinish(); await tick();
    assert.strictEqual(h.fns._netDisclosureShown(n["gw-disclosure"]), false, "the earlier list vouched for the one still being read");
  }
  // The airplane button is painted from _netOnline only once the server has said which state it is. Before that _netOnline is
  // the page's starting value, and a language event or the install window would paint "online" over an app that starts offline.
  {
    const lines = APP.split("\n").filter((l) => l.includes("_paintNetwork(_netOnline)") && !l.trim().startsWith("//"));
    assert.strictEqual(lines.length, 2, "a new repaint from _netOnline: it needs the same check\n" + lines.join("\n"));
    for (const line of lines) for (const known of [false, true]) {
      let painted = 0;
      new Function("_netStateKnown", "_netOnline", "_paintNetwork", "was", "open", line)(known, true, () => { painted += 1; }, false, true);
      assert.strictEqual(painted, known ? 1 : 0, (known ? "a known" : "an unknown") + " state: " + line.trim());
    }
  }
  // Until then the server is asked at once, and an answer that comes after another confirmed one is not painted over it.
  for (const known of [false, true]) for (const online of [false, true]) {
    const painted = [];
    await new Function("_netStateKnown", "api", "_paintNetwork", extract("_askFirstNetState") + "return _askFirstNetState();")(
      known, async (p) => { assert.strictEqual(p, "/api/system/network"); return { online }; }, (v) => painted.push(v));
    assert.deepStrictEqual(painted, known ? [] : [online]);
  }
  assert.ok(APP.includes('if (!_netStateKnown && typeof _askFirstNetState === "function") _askFirstNetState();'), "nothing asks for the first answer");
  console.log("net_disclosure_node_test.js: OK");
})().catch((e) => { console.error(e); process.exit(1); });
