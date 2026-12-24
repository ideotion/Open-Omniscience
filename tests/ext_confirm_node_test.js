// Row 1330: /static/ext-confirm.js, the external-link confirm of the pages that do not load the app, run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// The guard acted only on links with the "ext" class, and one link without it opened wikipedia.org unasked.

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "ext-confirm.js"), "utf8");

function press(href, { cls = "", type = "click", button = 0, attrs = {}, answer = false, host = "127.0.0.1" } = {}) {
  const seen = { asked: [], opened: [], prevented: false };
  const listeners = {};
  const document = {
    addEventListener: (t, f) => { listeners[t] = f; },
    body: { getAttribute: (k) => (k in attrs ? attrs[k] : null) },
  };
  const window = { confirm: (m) => { seen.asked.push(m); return answer; }, open: (u, target, how) => { seen.opened.push(u); seen.how = [target, how]; } };
  vm.runInContext(SRC, vm.createContext({ window, document, URL, location: { hostname: host } }));
  const a = { href, classList: { contains: (c) => cls.split(" ").includes(c) } };
  const target = { closest: (sel) => (sel === "a[href]" ? a : null) };
  listeners[type]({ type, button, target, preventDefault: () => { seen.prevented = true; } });
  return seen;
}

const WIKI = "https://en.wikipedia.org/w/index.php?oldid=123456789";
for (const how of [{}, { type: "auxclick", button: 1 }]) {
  const no = press(WIKI, how);
  assert.ok(no.prevented && no.asked.length === 1 && no.opened.length === 0, "a link with no class asks, and No opens nothing");
  assert.ok(no.asked[0].includes(WIKI), "the question shows the whole address");
}
assert.deepStrictEqual(press(WIKI, { answer: true }).opened, [WIKI], "Yes opens it once");
assert.deepStrictEqual(Array.from(press(WIKI, { answer: true }).how), ["_blank", "noopener"], "in a new tab that cannot reach this one");
assert.strictEqual(press("http://example.org/", { cls: "ext" }).asked.length, 1);
assert.strictEqual(press("http://127.0.0.1:9/", { cls: "a ext" }).asked.length, 1, "a link marked as outside always asks");
assert.strictEqual(press("https://[bad").asked.length, 1, "an address that cannot be read asks");
assert.strictEqual(press("HTTPS://EXAMPLE.ORG/").asked.length, 1, "the scheme in capitals too");
assert.strictEqual(press("https://127.0.0.1.evil.example/").asked.length, 1, "a host that only begins like this machine");
assert.strictEqual(press("https://localhost@evil.example/").asked.length, 1, "a sign-in part is no host");
assert.strictEqual(press(WIKI, { type: "auxclick", button: 2 }).asked.length, 0, "a right click opens a menu, not the link");
for (const own of ["http://127.0.0.1:8000/api/articles/2/view", "http://localhost:8000/", "mailto:a@example.org"]) {
  const r = press(own);
  assert.ok(!r.asked.length && !r.prevented, own + " is left to the browser");
}
assert.ok(!press("http://desk.lan:8000/x", { host: "desk.lan" }).asked.length, "the host the page came from");
const own = press(WIKI, { attrs: { "data-ext-question": "Q ?", "data-ext-note": "N." } }).asked[0];
assert.strictEqual(own, "Q ?\n\n" + WIKI + "\n\nN.", "a bulletin asks in its own words");
assert.ok(press(WIKI, { attrs: { "data-ext-confirm": "law" } }).asked[0].startsWith("Open the official source"));
console.log("ext_confirm_node_test: all checks passed");
