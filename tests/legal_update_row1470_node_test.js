/* Row 1470: the page an installation meets when the legal documents changed since it accepted them.
   Runs the REAL src/static/unlock.js against a small stub page and a stub server. */
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm"), assert = require("assert");
const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "unlock.js"), "utf8");
const HTML = fs.readFileSync(path.join(__dirname, "..", "src", "static", "unlock.html"), "utf8");

function page({ state, update, docsFail, laterFail, notice, wrong }) {
  const els = {}, handlers = {}, posts = [], went = [];
  const el = (id) => els[id] || (els[id] = {
    id, textContent: "", innerHTML: "", value: "", disabled: false, checked: false, style: {}, focus(o) { els.focused = id; els.stay = !!(o && o.preventScroll); },
    _c: new Set(new RegExp(`id="${id}"[^>]*class="[^"]*\\bhidden\\b`).test(HTML) ? ["hidden"] : []),
    get classList() {
      const c = this._c;
      return { add: (x) => c.add(x), remove: (x) => c.delete(x), contains: (x) => c.has(x),
        toggle: (x, on) => ((on === undefined ? !c.has(x) : on) ? c.add(x) : c.delete(x)) };
    },
    appendChild() {}, append() {}, setAttribute() {}, addEventListener() {}, querySelector: (s) => (s === "button" ? el("first-button") : null),
    scrollIntoView() { els.scrolled = id; },
  });
  const srv = { update };
  const ok = (data) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(data) });
  const fetch = (url, opt) => {
    if (opt && opt.method === "POST") {
      if (wrong) return Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ detail: "no" }) });
      posts.push([url, JSON.parse(opt.body)]);
      if (url.endsWith("/later") && laterFail) return Promise.resolve({ ok: false, status: 500, json: () => Promise.resolve({ detail: "no" }) });
      srv.update = false;
      return ok({});
    }
    if (url === "/api/system/lock-state") return ok({ state });
    if (url === "/api/legal/consent") return ok({ update: srv.update });
    if (url === "/api/system/startup-status") return ok({ state: "idle", queryable: true });
    if (url.startsWith("/api/legal/documents")) {
      if (docsFail) return Promise.reject(new Error("offline page"));
      return ok({ version: "1.1", lang: "de", documents: [{ markdown: "# X" }], ui: {
        heading: "H", intro: "INTRO", update_heading: "UH", update_what: "WHAT", update_same: "SAME", update_later_btn: "LATER" }, url });
    }
    return ok({});
  };
  const document = {
    getElementById: (id) => (id === "data-scope-notice" && !notice ? null : el(id)), querySelector: () => el("card"), createElement: () => el("made" + Math.random()),
    addEventListener: (t, f) => { (handlers[t] = handlers[t] || []).push(f); }, documentElement: {}, body: el("body"),
  };
  const location = { search: "?corpus=7", replace: (u) => went.push(u) };
  const window = { OOI18N: { t: (s) => s, current: () => "de" }, location, addEventListener() {} };
  vm.runInNewContext(SRC, { window, document, fetch, location, localStorage: { getItem: () => null, setItem() {} },
    console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {}, OOI18N: window.OOI18N, URLSearchParams, navigator: {} });
  const settle = () => new Promise((r) => setTimeout(r, 20));
  const click = async (id) => { (handlers.click || []).forEach((f) => f({ target: el(id), isTrusted: true })); await settle(); };
  return { focused: () => els.focused, stays: () => els.stay, scrolled: () => els.scrolled, el, posts, went, settle, click, shown: (id) => !el(id)._c.has("hidden") };
}

(async () => {
  // with the shared-folder notice at the top of the card the page opens at its top, whichever view it opens on; without it, at the control
  for (const [o, id] of [[{ state: "fresh" }, "first-button"], [{ state: "locked" }, "pw"], [{ state: "encrypt-at-start" }, "as-pw1"], [{ state: "locked", update: true }, "lg-update"]]) {
    for (const notice of [true, false]) {
      const q = page(Object.assign({ notice }, o));
      await q.settle();
      assert.strictEqual(q.focused(), id);
      assert.strictEqual(q.stays(), notice, id);
      if (id !== "lg-update") continue;
      await q.click("lg-later");
      assert(q.focused() === "pw" && !q.stays(), "the view after the first one is scrolled to");
    }
  }
  // a refused passphrase: with the notice above the form, its message is brought into view; without it, nothing is scrolled
  for (const notice of [true, false]) {
    const q = page({ state: "locked", notice, wrong: true });
    await q.settle();
    await q.click("btn-unlock");
    assert.strictEqual(q.el("msg").textContent, "no");
    assert.strictEqual(q.scrolled(), notice ? "msg" : undefined);
  }
  // the start page keeps its place: its two buttons stand one above the other, and the lower one acts on one click
  const s = page({ state: "encrypt-at-start", notice: true, wrong: true });
  await s.settle();
  s.el("as-consent").checked = true;
  await s.click("btn-at-start");
  assert(s.shown("view-at-start") && s.el("as-msg").textContent && s.scrolled() === undefined);
  // a locked library: asked first, in the page's language, with what changed and without the decline that erases the library
  let p = page({ state: "locked", update: true });
  await p.settle();
  assert(p.shown("view-legal") && !p.shown("view-unlock"));
  assert.strictEqual(p.el("lg-heading").textContent, "UH");
  assert.strictEqual(p.el("lg-update-what").textContent, "WHAT");
  assert.strictEqual(p.focused(), "lg-update");
  assert(p.shown("lg-update") && p.shown("lg-later") && !p.shown("lg-decline"));
  await p.click("lg-accept");
  assert.deepStrictEqual(p.posts, [["/api/legal/consent", { version: "1.1" }]]);
  assert(!p.shown("view-legal") && p.shown("view-unlock") && !p.shown("view-history"), "then the passphrase, not the first-launch steps");

  // "Not now": no acceptance is sent, and the library opens as usual
  p = page({ state: "locked", update: true });
  await p.settle(); await p.click("lg-later");
  assert.deepStrictEqual(p.posts, [["/api/legal/consent/later", {}]]);
  assert(p.shown("view-unlock") && !p.shown("view-legal"));

  // "Not now" the server refused: it says so and stays
  p = page({ state: "locked", update: true, laterFail: true });
  await p.settle(); await p.click("lg-later");
  assert(p.shown("view-legal") && p.el("lg-msg").textContent === "no" && !p.el("lg-later").disabled);

  // an open library goes back to the app, with the link it came with
  p = page({ state: "unlocked-plaintext", update: true });
  await p.settle();
  assert(p.shown("view-legal"));
  await p.click("lg-accept");
  assert.deepStrictEqual(p.went, ["/?corpus=7"]);

  // the documents did not load: the way on is still there
  p = page({ state: "locked", update: true, docsFail: true });
  await p.settle();
  assert(p.shown("lg-later") && />Not now<\/button>/.test(HTML) && p.el("lg-later").textContent === "" && !p.shown("lg-decline"));

  // nothing changed: nothing is asked
  p = page({ state: "locked", update: false });
  await p.settle();
  assert(p.shown("view-unlock") && !p.shown("view-legal"));

  // a first launch is as before: language first, no "what changed", and its decline
  p = page({ state: "fresh", update: false });
  await p.settle();
  assert(p.shown("view-language") && !p.shown("view-legal"));
  console.log("ok");
})().catch((e) => { console.error(e); process.exit(1); });
