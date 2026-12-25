/* Row 1470: the page an installation meets when the legal documents changed since it accepted them.
   Runs the REAL src/static/unlock.js against a small stub page and a stub server. */
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm"), assert = require("assert");
const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "unlock.js"), "utf8");
const HTML = fs.readFileSync(path.join(__dirname, "..", "src", "static", "unlock.html"), "utf8");

function page({ state, update, docsFail, laterFail, notice, wrong, other }) {
  const els = {}, handlers = {}, posts = [], went = [];
  const el = (id) => els[id] || (els[id] = {
    id, textContent: "", innerHTML: "", value: "", disabled: false, checked: false, style: {}, focus(o) { els.focused = id; els.stay = !!(o && o.preventScroll); },
    _c: new Set(new RegExp(`id="${id}"[^>]*class="[^"]*\\bhidden\\b`).test(HTML) ? ["hidden"] : []),
    get classList() {
      const c = this._c;
      return { add: (x) => c.add(x), remove: (x) => c.delete(x), contains: (x) => c.has(x),
        toggle: (x, on) => ((on === undefined ? !c.has(x) : on) ? c.add(x) : c.delete(x)) };
    },
    appendChild() {}, append() {}, setAttribute() {}, addEventListener(t, f) { this["on" + t] = f; }, after(b) { els.after = b; }, querySelector: (s) => (s === "button" ? el("first-button") : null),
    scrollIntoView() { els.scrolled = id; },
  });
  el("view-preparing").children = ["prep-heading", "prep-unlocked", "prep-note", "prep-bar", "prep-phase", "prep-elapsed", "prep-recovery"].map(el);
  el("view-at-start").children = ["btn-at-start", "btn-at-start-skip", "as-msg"].map(el);
  const srv = { update };
  const ok = (data) => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(data) });
  const fetch = (url, opt) => {
    if (opt && opt.method === "POST") {
      // another window's encryption runs: this answer waits behind it, then is refused
      if (other) return new Promise((r, lost) => { other.lose = (to) => { state = to; other.runs = false; lost(new Error("Failed to fetch")); }; other.end = (to) => { state = to; other.runs = false; r({ ok: !!other.answer, status: other.code || (other.answer ? 200 : 409), json: () => Promise.resolve(other.answer || { detail: other.detail || "this start was not asked to encrypt" }) }); }; });
      if (wrong) return Promise.resolve({ ok: false, status: 403, json: () => Promise.resolve({ detail: "no" }) });
      posts.push([url, JSON.parse(opt.body)]);
      if (url.endsWith("/later") && laterFail) return Promise.resolve({ ok: false, status: 500, json: () => Promise.resolve({ detail: "no" }) });
      srv.update = false;
      return ok({});
    }
    if (url === "/api/system/lock-state") return ok({ state, encrypting: !!(other && other.runs) });
    if (url === "/api/legal/consent") return ok({ update: srv.update });
    if (url === "/api/system/startup-status" && other && other.status === null) return Promise.reject(new Error("no answer"));
    if (url === "/api/system/startup-status") return ok((other && other.status) || { state: "idle", queryable: true });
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
  const enter = async (target, repeat) => { (handlers.keydown || []).forEach((f) => f({ key: "Enter", isTrusted: true, repeat: !!repeat, target, preventDefault() { els.stopped = target.id; } })); await settle(); };
  return { enter, stopped: () => els.stopped, below: () => els.after, focused: () => els.focused, stays: () => els.stay, scrolled: () => els.scrolled, el, posts, went, settle, click, shown: (id) => !el(id)._c.has("hidden") };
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
  // row 1604: Enter on any button, or on the mode selector, is not also the form's; in a passphrase field, or with nothing focused, it still is
  const inside = (id) => { const at = HTML.indexOf(`<div id="${id}"`), next = HTML.indexOf('<div id="view-', at + 5); return HTML.slice(at, next < 0 ? undefined : next); };
  const tagged = (tag, id) => ({ id, tagName: tag.toUpperCase(), closest: (sel) => (sel.split(",").map((x) => x.trim()).includes(tag) ? {} : null) });
  for (const [view, state, url, fields] of [["view-unlock", "locked", "/api/system/unlock", ["pw"]],
    ["view-create", "fresh", "/api/system/create-db", ["pw1", "pw2"]], ["view-at-start", "encrypt-at-start", "/api/system/encrypt-at-start", ["as-pw1", "as-pw2"]]]) {
    const fresh = async () => {
      const q = page({ state });
      await q.settle();
      for (const v of ["view-unlock", "view-create", "view-at-start"]) q.el(v).classList.toggle("hidden", v !== view);
      q.el("as-consent").checked = true;
      return q;
    };
    const controls = [...inside(view).matchAll(/<(button|select)\b[^>]*\bid="([^"]+)"/g)].map((m) => [m[1], m[2]]);
    assert(controls.length >= { "view-unlock": 4, "view-create": 1, "view-at-start": 2 }[view], view + ": " + controls);
    for (const [tag, id] of controls.concat([["button", "a notice's Hide"], ["a[href]", "a link"], ["dialog", "the disconnected drive's box"]])) {
      const q = await fresh();
      await q.enter(tagged(tag, id));
      assert.deepStrictEqual(q.posts, [], view + ", Enter on " + id);
    }
    for (const f of fields.concat(["body"])) {
      assert(f === "body" || new RegExp(`<input[^>]*id="${f}"`).test(inside(view)), f);
      const q = await fresh();
      await q.enter(tagged(f === "body" ? "body" : "input", f), true);
      assert.deepStrictEqual(q.posts, [], view + ", Enter held down, in " + f);
      await q.enter(tagged(f === "body" ? "body" : "input", f));
      assert.deepStrictEqual(q.posts.map((x) => x[0]), [url], view + ", Enter in " + f);
    }
  }
  // row 1604: "Start without encrypting" while another window's encryption runs: the page says encrypting only while that runs, then what
  // happened, and that stays until the person goes on; no typed passphrase waits with it
  const later = (ms) => new Promise((r) => setTimeout(r, ms));
  const NOW = /^The library is now encrypted with the passphrase typed at this start: keep it/;
  for (const status of [undefined, null]) {  // the start-up status answers, or cannot be read
    const other = { status }, q = page({ state: "encrypt-at-start", other });
    await q.settle();
    q.el("as-pw1").value = q.el("as-pw2").value = "typed";
    other.runs = true;
    await q.click("btn-at-start-skip");
    await q.settle();
    assert(/^encrypting the library/.test(q.el("prep-phase").textContent), q.el("prep-phase").textContent);
    other.runs = false;
    await later(1100);
    assert.strictEqual(q.el("prep-phase").textContent, "opening the database", "the run is over, the answer is not here yet");
    other.end("unlocked-encrypted");
    await later(100);
    assert(q.below().disabled, "the second click of a double click does not pass it");
    await later(1200);
    assert(NOW.test(q.el("prep-unlocked").textContent) && q.shown("prep-unlocked"));
    assert(q.shown("view-preparing"));
    for (const id of ["prep-heading", "prep-note", "prep-bar", "prep-phase", "prep-elapsed"]) assert(!q.shown(id), id + ": nothing beside it says that something runs");
    assert.deepStrictEqual([q.el("as-pw1").value, q.el("as-pw2").value], ["", ""]);
    assert.deepStrictEqual([q.went, q.focused(), q.below().textContent, q.below().disabled], [[], "prep-unlocked", "Continue", false]);
    q.below().onclick({ isTrusted: false });
    await q.settle();
    assert.deepStrictEqual(q.went, []);
    q.below().onclick({ isTrusted: true });
    await q.settle();
    assert.deepStrictEqual(q.went, ["/"]);
  }
  // the library was encrypted there and then did not open: the lock screen says that it is encrypted, also when the answer was lost
  const THERE = /^This start was answered in another window: the library is now encrypted with the passphrase typed there/;
  const KEEP = /^The library is now encrypted\. Keep the passphrase it was encrypted with/;
  const FAILED = "The library is now encrypted with this passphrase, but the app could not open it.", MIGRATION = "a country-form migration of this store started and did not finish";
  for (const [button, how, said] of [["btn-at-start-skip", {}, NOW], ["btn-at-start-skip", { lost: 1 }, NOW], ["btn-at-start", {}, THERE], ["btn-at-start", { lost: 1 }, KEEP],
    ["btn-at-start", { code: 400, detail: "passphrases do not match" }, THERE], ["btn-at-start", { code: 503, detail: "opening" }, THERE], ["btn-at-start", { code: 403, detail: "page" }, THERE],
    ["btn-at-start", { code: 400, detail: "Nothing was changed." }, KEEP], ["btn-at-start", { code: 500, detail: FAILED }, /^The library is now encrypted with this passphrase, but/],
    ["btn-at-start", { code: 409, detail: MIGRATION }, /^The library is now encrypted\. Keep .* a country-form migration/]]) {
    const other = Object.assign({}, how), q = page({ state: "encrypt-at-start", other });
    await q.settle();
    q.el("as-consent").checked = true;
    await q.click(button);
    if (how.lost) other.lose("locked"); else other.end("locked");
    await later(100);
    assert(q.shown("view-unlock") && said.test(q.el("msg").textContent), button + JSON.stringify(how) + ": " + q.el("msg").textContent);
  }
  // refused for its own reason, then another window's "Encrypt now" ran: never said to be this page's passphrase
  {
    const other = { code: 400, detail: "Nothing was changed." }, q = page({ state: "encrypt-at-start", other });
    await q.settle();
    q.el("as-consent").checked = true;
    await q.click("btn-at-start");
    other.end("unlocked-encrypted");
    await later(100);
    assert(KEEP.test(q.el("prep-unlocked").textContent), q.el("prep-unlocked").textContent);
  }
  // lost on the way, and the unencrypted library did not open: the start-up's own words, not the network's
  {
    const other = { status: { state: "error", error: "The app could not open the library. Restart the app." } }, q = page({ state: "encrypt-at-start", other });
    await q.settle();
    await q.click("btn-at-start-skip");
    other.lose("unlocked-plaintext");
    await later(100);
    assert.strictEqual(q.el("as-msg").textContent, "The app could not open the library. Restart the app.");
  }
  // an answer that was taken and has something to say: it stays too, and nothing is written beside it
  for (const [button, answer, said] of [["btn-at-start", { partial: "x" }, /^The library is now encrypted with this passphrase and stays open/], ["btn-at-start-skip", { request_removed: false }, /^The request to encrypt at start could not be removed/]]) {
    const other = { answer }, q = page({ state: "encrypt-at-start", other });
    await q.settle();
    q.el("as-consent").checked = true;
    q.el("as-pw1").value = "typed";
    await q.click(button);
    other.end("unlocked-plaintext");
    await later(100);
    const phase = q.el("prep-phase").textContent = "unwritten";
    await later(1200);
    assert(said.test(q.el("prep-unlocked").textContent) && q.el("as-pw1").value === "" && q.went.length === 0);
    assert.strictEqual(q.el("prep-phase").textContent, phase);
  }
  // an "Encrypt now" that was lost and one more that came second: the passphrase in use may be this page's own, so it is never said to be another
  {
    const other = {}, q = page({ state: "encrypt-at-start", other });
    await q.settle();
    q.el("as-consent").checked = true;
    await q.click("btn-at-start");
    other.lose("encrypt-at-start");
    await later(100);
    await q.click("btn-at-start");
    other.end("locked");
    await later(100);
    assert(KEEP.test(q.el("msg").textContent), q.el("msg").textContent);
  }
  // "Start without encrypting" failed and the start page is back: the same button has the focus, so Enter tries that again
  {
    const q = page({ state: "encrypt-at-start", wrong: true });
    await q.settle();
    await q.click("btn-at-start-skip");
    assert(q.shown("view-at-start") && q.focused() === "btn-at-start-skip");
    await q.enter(tagged("button", "btn-at-start-skip"));
    assert.strictEqual(q.stopped(), undefined, "a press is the button's");
    await q.enter(tagged("button", "btn-at-start-skip"), true);
    assert.strictEqual(q.stopped(), "btn-at-start-skip", "a key held down is not pressed again");
  }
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
