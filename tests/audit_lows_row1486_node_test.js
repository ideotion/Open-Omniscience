// Row 1486, the audit's low findings in the app's pages, run as the shipped code: the external-link question (A12-6), the
// language menu from the keyboard (A8b-4), the Overview tile and the related list (A13a-19, A13b-14), and what the updater
// says when the new version changes the dependencies (A10-17).
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const APP = require("./app_source.js").appJs();
const read = (f) => fs.readFileSync(path.join(__dirname, "..", "src", "static", f), "utf-8");

// Every function of the shipped modules starts a line, and ends at the first line that closes at its own indent.
function extract(name, from) {
  const m = (from || APP).match(new RegExp("^([ \\t]*)(?:async )?function " + name + "\\([\\s\\S]*?\\n\\1\\}", "m"));
  assert.ok(m, name + " not found: was it renamed?");
  return m[0];
}

// ------------------------------------------------------------------ A12-6: declining keeps the link closed
function event(type, href, button) {
  const e = { type, button: button || 0, prevented: false, stopped: false };
  const a = { href, classList: { contains: () => false } };
  e.target = { closest: () => a };
  e.preventDefault = () => { e.prevented = true; };
  e.stopImmediatePropagation = () => { e.stopped = true; };
  return e;
}
const OUT = "https://example.org/x", IN = "http://127.0.0.1:8000/api/x";
{
  const asked = [];
  let yes = false;
  const guard = new Function("window", "location", "confirm", extract("_externalLinkGuard") + "\nreturn _externalLinkGuard;")(
    {}, { hostname: "127.0.0.1" }, (m) => { asked.push(m); return yes; });
  for (const [type, button] of [["click", 0], ["auxclick", 1]]) {
    yes = false;
    let e = event(type, OUT, button); guard(e);
    assert.ok(e.prevented && e.stopped, type + ": declined, so the link must not open");
    yes = true;
    e = event(type, OUT, button); guard(e);
    assert.ok(!e.prevented && !e.stopped, type + ": accepted, so the browser follows it");
  }
  assert.strictEqual(asked.length, 4);
  assert.ok(asked.every((m) => m.split(/\s+/).some((w) => w === OUT)), "the question names the address");
  guard(event("click", IN)); guard(event("auxclick", OUT, 2));
  assert.strictEqual(asked.length, 4, "a page of the app and a right-click are not asked about");
}
{
  const on = {}, opened = [];
  let yes = false;
  const document = { addEventListener: (t, fn) => { on[t] = fn; }, body: { getAttribute: () => null } };
  new Function("window", "document", "location", read("ext-confirm.js"))(
    { confirm: () => yes, open: (u) => opened.push(u) }, document, { hostname: "127.0.0.1" });
  for (const [type, button] of [["click", 0], ["auxclick", 1]]) {
    yes = false;
    let e = event(type, OUT, button); on[type](e);
    assert.ok(e.prevented && !opened.length, type + ": declined in a reader, so nothing opens");
    yes = true;
    e = event(type, OUT, button); on[type](e);
    assert.deepStrictEqual(opened.splice(0), [OUT], type + ": accepted in a reader");
  }
}

// ------------------------------------------------------------------ A8b-4: the language menu from the keyboard
{
  const doc = { activeElement: null };
  const el = (attrs) => ({ attrs: attrs || {}, clicks: 0, getAttribute(k) { return this.attrs[k] || null; },
    setAttribute(k, v) { this.attrs[k] = v; }, focus() { doc.activeElement = this; }, click() { this.clicks++; } });
  const src = read("i18n.js"), at = src.indexOf("window.ooLangMenuKeys = ");
  assert.ok(at > 0);
  const window = {};
  new Function("window", "document", src.slice(at))(window, doc);
  const items = [el(), el({ "aria-current": "true" }), el()], button = el();
  const menu = { children: items, hidden: false, contains: (n) => items.includes(n) };
  const press = (key) => { const e = { key, prevented: false, preventDefault() { this.prevented = true; }, stopPropagation() {} }; menu.onkeydown(e); return e; };
  const open = () => { menu.hidden = false; window.ooLangMenuKeys(menu, button, true); };
  open();
  assert.strictEqual(button.attrs["aria-expanded"], "true");
  assert.strictEqual(doc.activeElement, items[1], "opening puts the focus on the language in use");
  for (const [key, want] of [["ArrowDown", 2], ["ArrowDown", 0], ["ArrowUp", 2], ["Home", 0], ["End", 2]]) {
    assert.ok(press(key).prevented); assert.strictEqual(doc.activeElement, items[want], key);
  }
  press("Enter");
  assert.strictEqual(items[2].clicks, 1);
  assert.ok(menu.hidden && doc.activeElement === button && button.attrs["aria-expanded"] === "false");
  items[1].attrs["data-on-keydown"] = "pickLang('fr')";   // the app's own menu: its binding picks, a script's click would not count
  open(); assert.ok(press(" ").prevented); assert.strictEqual(items[1].clicks, 0);
  for (const [key, prevented] of [["Escape", true], ["Tab", false]]) {
    open(); assert.strictEqual(press(key).prevented, prevented);
    assert.ok(menu.hidden && doc.activeElement === button, key + " closes and gives the focus back");
  }
  open(); assert.ok(!press("a").prevented && !menu.hidden, "another key is left alone");
}

// Both pages' own menu, over the shipped helper: the keyboard state follows the menu however it is opened and closed.
for (const [page, from] of [["the app", APP], ["the task manager", read("taskmanager.js")]]) {
  const calls = [], on = [];
  const child = () => ({ getAttribute: () => "fr", addEventListener() {}, focus() { calls.push("focus"); } });
  const menu = { hidden: true, style: {}, children: [child()], innerHTML: "", contains: (n) => n === "in the menu" };
  const button = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, focus() {}, contains: (n) => n === "the button",
    getBoundingClientRect: () => ({ bottom: 0, left: 0, right: 0 }) };
  const get = (id) => (id === "lang-menu" ? menu : button);
  const document = { getElementById: get, documentElement: { dir: "ltr" }, activeElement: null,
    addEventListener: (_t, fn) => on.push(fn), removeEventListener: (_t, fn) => { on.splice(on.indexOf(fn), 1); } };
  const window = { innerWidth: 100 }, i18n = read("i18n.js");
  new Function("window", "document", i18n.slice(i18n.indexOf("window.ooLangMenuKeys = ")))(window, document);
  const list = [["en", "E", "English"], ["fr", "F", "Français"]];
  const env = { window, document, $: get, esc: String, ooLangMenuKeys: window.ooLangMenuKeys, LANGS_12: list, TM_LANGS: list,
    _langCur: () => "fr", pickLang() {} };
  const toggle = new Function(...Object.keys(env), extract("toggleLangMenu", from) + "\nreturn toggleLangMenu;")(...Object.values(env));
  const press = () => toggle({ stopPropagation() {}, currentTarget: button });
  const click = (target) => on.slice().forEach((fn) => fn({ target }));   // what the page's own listeners see first
  const state = () => [menu.hidden, button.attrs["aria-expanded"], on.length];
  press();
  assert.deepStrictEqual([state(), calls], [[false, "true", 1], ["focus"]], page + ": opened, said and focused");
  assert.strictEqual((menu.innerHTML.match(/aria-current="true"/g) || []).length, 1, page);
  if (from === APP) assert.strictEqual((menu.innerHTML.match(/data-on-key="Enter Space" data-on-keydown="pickLang/g) || []).length, 2);
  click("in the menu"); assert.ok(!menu.hidden, page);
  click("the button"); press();
  assert.deepStrictEqual(state().slice(0, 2), [true, "false"], page + ": the button closes its own menu");
  press(); click("elsewhere");
  assert.deepStrictEqual(state(), [true, "false", 0], page + ": a click elsewhere closes it, and no listener is left");
}

// ------------------------------------------------------------------ A13a-19 and A13b-14
const esc = (s) => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;");
const TEXT = { window: {}, esc, _tfn: (s) => s, anNotCountedYetHtml: () => "", ooLtrIsolate: (s) => s, fmtNum: String };
const run = (name) => new Function(...Object.keys(TEXT), extract(name) + "\nreturn " + name + ";")(...Object.values(TEXT));
{
  const overview = run("_anOverviewHtml");
  const www = { where: { places: [{ name: "PL-LON", place_name: "London" }] }, who: { entities: [{ name: "Red Cross" }] } };
  const html = overview({ www });
  assert.ok(html.includes("London · Red Cross") && !html.includes("Nothing extracted yet"), html);
  assert.ok(overview({ www: { where: { places: [] }, who: { entities: [] } } }).includes("Nothing extracted yet"));
  assert.ok(overview({ www: null }).includes("Nothing extracted yet"));
}
{
  const members = Array.from({ length: 20 }, (_, i) => ({ id: i + 1, title: "Copy " + (i + 1), source: "S" }));
  const html = run("_anRelatedHtml")({ clusters: [{ size: 20, distinct_sources: 2, members }] }, {});
  for (const m of members) assert.ok(html.includes(`/api/articles/${m.id}/view`), "every copy is listed: " + m.id);
}

// ------------------------------------------------------------------ A10-17
{
  const box = { hidden: true, kids: [], replaceChildren(...k) { this.kids = k; } };
  const env = { $: () => box, _updT: () => (s) => s, _updReason: () => "", ooLive: (el, f) => { el.textContent = f(); }, document: { createElement: () => ({}) } };
  const paint = new Function(...Object.keys(env), extract("_updPaintInstall") + "\nreturn _updPaintInstall;")(...Object.values(env));
  const install = { can_apply: true, manual_steps: ["one", "two"] };
  paint(install, null);
  assert.ok(box.hidden);
  paint(install, { status: "dependencies_changed" });
  assert.ok(!box.hidden && box.kids[1].textContent === "one\ntwo" && box.kids[0].textContent === "To update it yourself:");
  const calls = APP.match(/^\s+_updPaintInstall\(.*$/gm) || [];
  assert.ok(calls.length === 2 && calls.every((c) => c.includes(", _updLastResult)")), "both callers hand the last result over");
  assert.ok(!/git pull/.test(extract("_updLastSay")), "a git pull leaves the releases");
}
console.log("audit_lows_row1486_node_test.js: OK");
