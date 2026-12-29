// The corpus encryption, panic wipe, free-space overwrite and uninstall results follow a language switch (row 366(c)).
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// Each function is EXTRACTED from the shipped module and drawn through the shipped ooLive helper, with the shipped t() over
// the shipped locales; a line drawn in one language is switched by ooLiveRepaint alone, with no request.

"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const APP = require("./app_source.js").appJs();
const { engine } = require("./i18n_engine_node.js");

function extractFrom(src, name) {
  const re = new RegExp("(?:async )?function " + name + "\\(");
  const m = re.exec(src);
  assert.ok(m, name + " not found -- was it renamed?");
  const at = m.index;
  let i = src.indexOf("(", at), depth = 0;
  for (; i < src.length; i++) {
    if (src[i] === "(") depth++;
    else if (src[i] === ")") { depth--; if (depth === 0) { i++; break; } }
  }
  const open = src.indexOf("{", i);
  let d = 0, j = open;
  for (; j < src.length; j++) {
    if (src[j] === "{") d++;
    else if (src[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return src.slice(at, j);
}
const locale = (l) => JSON.parse(fs.readFileSync(path.join(__dirname, "..", "src", "static", "locales", l + ".json"), "utf-8"));

class Text {
  constructor(v) { this.nodeValue = String(v); this.parentNode = null; }
  get textContent() { return this.nodeValue; }
}
class El {
  constructor(tag) { this.nodeName = tag; this.childNodes = []; this.attrs = {}; this.parentNode = null; this._html = null; this.style = {}; this.disabled = false; this.dataset = {}; }
  append(...nodes) { for (const n of nodes) { const c = typeof n === "string" ? new Text(n) : n; c.parentNode = this; this.childNodes.push(c); } this._html = null; }
  appendChild(n) { this.append(n); return n; }
  get isConnected() { return true; }
  hasAttribute(a) { return Object.prototype.hasOwnProperty.call(this.attrs, a); }
  setAttribute(a, v) { this.attrs[a] = String(v); }
  removeAttribute(a) { delete this.attrs[a]; }
  replaceChildren(...nodes) { this.childNodes = nodes; this._html = null; for (const c of nodes) c.parentNode = this; }
  set innerHTML(h) { this.replaceChildren(); this._html = String(h); }
  get innerHTML() { return this._html == null ? "" : this._html; }
  set textContent(v) { this.replaceChildren(new Text(v)); }
  get textContent() {
    if (this._html != null) {
      // the text a page shows for this markup: everything outside a tag (a character walk, not a regex rewrite)
      let out = "", inTag = false;
      for (const ch of this._html) {
        if (ch === "<") inTag = true;
        else if (ch === ">" && inTag) inTag = false;
        else if (!inTag) out += ch;
      }
      return out;
    }
    return this.childNodes.map((c) => c.textContent).join("");
  }
}


// The esc the page uses, so an apostrophe or a quote in a translation is compared as the page writes it.
const esc = (x) => String(x).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const ESCAPED = (s) => esc(s);

// Row 1288: the page's own map of why an app folder is kept, as the page declares it.
function refusedMap(src) {
  const at = src.indexOf("const _APP_FOLDER_REFUSED = {");
  assert.ok(at >= 0, "_APP_FOLDER_REFUSED not found -- was it renamed?");
  const end = src.indexOf("};", at);
  return src.slice(at, end + 2);
}
function libraryMap(src) {   // row 1499
  const at = src.indexOf("const _LIBRARY_LINES = {");
  assert.ok(at >= 0, "_LIBRARY_LINES not found -- was it renamed?");
  return src.slice(at, src.indexOf("};", at) + 2);
}
function oneLine(src, name) {   // R1208: a one-line const, as the page declares it
  const m = src.match(new RegExp("const " + name + " = [^\\n]+"));
  assert.ok(m, name + " not found -- was it renamed?");
  return m[0];
}

function harness(byId) {
  const map = Object.assign({}, locale("en"));
  let lang = "en";
  const OOI18N = engine(map, () => lang);
  const asked = { confirm: [], prompt: [], toast: [], requests: [], overlay: [], exports: 0 };
  const pages = [];
  const answers = { "/api/legal/action-token": { token: "t", header: "X-OO-Action-Token" } };  // row 1034
  let typed = null;
  const window = { OOI18N, console: { warn() {} } };
  const document = { createElement: (tag) => new El(tag.toUpperCase()), getElementById: (id) => byId[id] || null, querySelectorAll: (q) => pages.filter((p) => q.includes(p.sel)) };
  const names = ["_ooLiveWatch", "_ooLiveMark", "_ooLiveForeign", "_ooLiveDrop", "_ooLiveDraw", "_ooLiveTake", "ooLive", "ooLiveHtml",
    "ooLiveRepaint", "_uninstallSel", "_panicScrubHtml", "_wipePageStorage", "_wipeHeaders", "_clearWipedPages", "ooOverwriteAnswer", "_uninstallLibraryParts", "panicWipe", "secureErase", "uninstallApp", "encryptCorpus", "appShutdown"];
  const src = ["const _ooLiveNodes = new Set();", "let _ooLiveObs = null;", "let _panicPaint = null;", "let _panicScrubs = [];", "let _panicOverwriting = false;",
    "const _atRestDoc = {};", refusedMap(APP), libraryMap(APP), 'let _uninstallLibPath = "";',
    ...["_DATA_BUT_LIBRARY", "_VENV_DATA", "_uninstallVenvData", "_uninstallLibraryLeft", "_uninstallPlanUrl"].map((n) => oneLine(APP, n)), ...names.map((n) => extractFrom(APP, n)),
    "const onUninstallMode = () => {};", "const shown = (p) => { _uninstallLibPath = p; };",
    "return { shown, ooLiveRepaint, panicWipe, secureErase, uninstallApp, encryptCorpus, appShutdown, _clearWipedPages, _uninstallSel };"].join("\n");
  const api = async (url) => { asked.requests.push(url); const a = answers[url.split("?")[0]]; if (a instanceof Error) throw a; return a; };
  const fns = new Function("window", "document", "console", "OOI18N", "$", "api", "ooServerText", "esc", "MutationObserver", "confirm",
    "prompt", "toast", "localStorage", "fmtNum", "humanBytes", "_fmtBytes", "_failMsg", "_terminalOverlay", "openUnifiedExport",
    "loadAtRestState", src)(
    window, document, window.console, OOI18N, (id) => byId[id] || null, api, (s) => String(s), esc, undefined,
    (m) => { asked.confirm.push(m); return true; }, (m) => { asked.prompt.push(m); return typed; }, (m) => { asked.toast.push(m); },
    { removeItem() {} }, (n) => String(n), (n) => n + " B", (n) => n + " B", (k, e) => (e && e.message ? k + "|" + e.message : k), (m) => { asked.overlay.push(m); }, () => { asked.exports += 1; }, () => {});
  return {
    fns, asked, pages, window, byId, fr: locale("fr"),
    answer: (url, v) => { answers[url] = v; },
    type: (w) => { typed = w; },
    panel: (e) => { byId["uninstall-panel"] = e; },
    switchTo: (l) => { lang = l; for (const k of Object.keys(map)) delete map[k]; Object.assign(map, locale(l)); fns.ooLiveRepaint(); },
  };
}

const HOLDER_EN = "Another program had the database open during the erase, so the erase may be incomplete: that program may have written the database’s key material back to the disk. Close that program or restart the computer, then run a full overwrite of free disk space below.";
const REC_EN = "Your store was not encrypted, so a full disk-overwrite is recommended before you stop.";
const PS_EN = "The unencrypted main database was overwritten in full.";

async function main() {
  // The panic wipe's result, and a free-space overwrite listed under it, follow a switch with no request.
  {
    const box = new El("DIV");
    const h = harness({ "panic-result": box });
    h.type("WIPE");
    h.answer("/api/safety/panic", { encrypted_corpus: false, other_holder: "held", files_wiped: 2, files_seen: 2, limit: "L",
      corpus_encryption: "not_encrypted", plaintext_store: { form: "plaintext", state: "overwritten" } });
    await h.fns.panicWipe();
    for (const en of [HOLDER_EN, REC_EN, PS_EN, "erase may be incomplete", "Single pass"]) assert.ok(box.innerHTML.includes(esc(en)), en);
    h.answer("/api/safety/secure-erase", { passes: 3, bytes_written: 9, limit: "L2", scrub_folder: "/s", reserve_bytes: 1 });
    await h.fns.secureErase(3);
    assert.ok(box.innerHTML.includes(">overwritten<"), "the overwrite is listed under the wipe");
    assert.ok(box.innerHTML.includes(esc(HOLDER_EN)), "and the wipe's result stays above it");
    const n = h.asked.requests.length;
    h.switchTo("fr");
    for (const en of [HOLDER_EN, REC_EN, PS_EN, "erase may be incomplete", "Single pass", "overwritten"]) {
      assert.ok(h.fr[en] && h.fr[en] !== en, "a French line exists for " + en);
      assert.ok(box.innerHTML.includes(esc(h.fr[en])), "the result follows the switch: " + en);
      assert.ok(!box.innerHTML.includes(esc(en)), "no English left: " + en);
    }
    assert.ok(box.innerHTML.includes("3×"), "the overwrite stays listed");
    assert.strictEqual(h.asked.requests.length, n, "a repaint never asks the server again");
    // a new wipe replaces the overwrites listed under the last one
    await h.fns.panicWipe();
    assert.ok(!box.innerHTML.includes("3×"));
  }
  // An overwrite whose free space could not be used says so, and follows a switch.
  {
    const box = new El("DIV");
    const h = harness({ "panic-result": box });
    h.answer("/api/safety/secure-erase", { scrub_not_done: "other_drive" });
    await h.fns.secureErase(1);
    const en = "Free disk space was not overwritten: the folder above the erased data folder is on another drive, so writing there would not reach the erased data.";
    assert.ok(box.innerHTML.includes(esc(en)));
    h.switchTo("de");
    assert.ok(box.innerHTML.includes(esc(locale("de")[en])));
  }
  // The uninstall dialog asks in the operator's language; the typed word stays the ASCII UNINSTALL; the result follows a switch.
  {
    const box = new El("DIV");
    const h = harness({ "uninstall-result": box, "uninstall-mode": { value: "minimal" } });
    h.switchTo("fr");
    h.type("UNINSTALL");
    h.answer("/api/safety/uninstall/plan", { venv: "/app/.venv", venv_kept: null, app_folder_refused: null });
    h.answer("/api/safety/uninstall", { scheduled: true, note: "N" });
    await h.fns.uninstallApp();
    const fr = h.fr;
    assert.ok(h.asked.confirm[0].startsWith(fr["UNINSTALL: remove the virtualenv and desktop launchers, then stop the server."]));
    assert.ok(h.asked.confirm[0].includes(fr["Your data is KEPT."]) && h.asked.confirm[0].endsWith(fr["Continue?"]));
    assert.strictEqual(h.asked.prompt[0], fr["To confirm, type UNINSTALL in capitals:"]);
    assert.ok(h.asked.prompt[0].includes("UNINSTALL"));
    assert.ok(box.innerHTML.includes(esc(fr["uninstalling"])));
    h.switchTo("ja");
    assert.ok(box.innerHTML.includes(esc(locale("ja")["uninstalling"])), "the result follows the switch");
  }
  {
    const box = new El("DIV");
    const h = harness({ "uninstall-result": box });
    h.type("UNINSTALL");
    h.answer("/api/safety/uninstall", { scheduled: false });
    await h.fns.uninstallApp();
    assert.strictEqual(box.textContent, "Nothing to remove.");
    h.switchTo("fr");
    assert.strictEqual(box.textContent, h.fr["Nothing to remove."]);
  }
  // R1208: a wipe whose plan cannot be read, or whose library is no longer the one the box was ticked for, asks nothing and goes nowhere.
  for (const plan of [new Error("down"), { library: { what: "erase", path: "/other.db", copies: [] } },
    { library: { what: "not_erased", path: "/lib.db", copies: [] } }]) {
    const box = new El("DIV");
    const h = harness({ "uninstall-result": box, "uninstall-mode": { value: "secure" }, "uninstall-library": { checked: true } });
    h.fns.shown("/lib.db");
    h.answer("/api/safety/uninstall/plan", plan);
    await h.fns.uninstallApp();
    assert.deepStrictEqual([h.asked.confirm, h.asked.prompt], [[], []]);
    assert.ok(!h.asked.requests.includes("/api/safety/uninstall"));
    assert.ok(box.textContent.includes("Nothing was removed"), box.textContent);
  }
  // Row 1627: after a panic wipe the app counts as locked and gives no plan. The data-wiping uninstall still runs, offers no backup of what is
  // gone, and a refusal is said in the page's language. The power button's refusal is said too, and never as "shutting down".
  {
    const box = new El("DIV");
    const h = harness({ "uninstall-result": box, "uninstall-mode": { value: "secure" }, "uninstall-passes-select": { value: "3" }, "uninstall-passes": { style: { display: "" } } });
    assert.strictEqual(h.fns._uninstallSel().passes, 3);
    const busy = "The free disk space is still being overwritten. Shut down the app when that has finished.";
    const refused = Object.assign(new Error(busy), { status: 409 });
    h.window._ooWiped = true;
    assert.strictEqual(h.fns._uninstallSel().passes, null, "the overwrite after a wipe is the wipe's own: the uninstall would leave it out without a word");
    h.answer("/api/safety/uninstall/plan", Object.assign(new Error("locked"), { status: 503 }));
    h.answer("/api/safety/uninstall", refused);
    h.answer("/api/system/shutdown", refused);
    h.type("WIPE");
    h.switchTo("fr");
    await h.fns.uninstallApp();
    assert.strictEqual(h.asked.exports, 0, "no backup is offered of a library that is gone");
    assert.ok(h.asked.requests.includes("/api/safety/uninstall"), "the uninstall is asked for without a plan");
    assert.ok(h.asked.toast.some((m) => m.endsWith("|" + h.fr[busy])), JSON.stringify(h.asked.toast));
    h.asked.toast.length = 0;
    await h.fns.appShutdown();
    assert.deepStrictEqual([h.asked.toast, h.asked.overlay], [[h.fr[busy]], []]);
    // The pages that showed the library are emptied; the panel with the result and the uninstall stays.
    const panel = new El("DIV"), page = new El("DIV"), other = new El("DIV");
    for (const p of [page, other]) { p.sel = "#main > .tab-page"; p.kids = null; p.replaceChildren = (...k) => { p.kids = k; }; }
    page.contains = (x) => x === panel; other.contains = () => false;
    h.panel(panel); h.pages.push(page, other);
    h.fns._clearWipedPages();
    assert.strictEqual(h.byId["uninstall-passes"].style.display, "none", "a choice made before the wipe is not left standing");
    assert.ok(page.kids.includes(panel) && page.kids.length === 2 && other.kids.length === 1);
  }

  // Row 1288: a plan with nothing to remove asks no confirm and says why, in the operator's language, following a switch.
  {
    const box = new El("DIV");
    const h = harness({ "uninstall-result": box, "uninstall-mode": { value: "minimal" } });
    h.switchTo("fr");
    h.answer("/api/safety/uninstall/plan", { removable: false, venv: null, venv_kept: null, venv_link: null,
      app_folder_refused: null, install_refused: { path: "/env/site-packages", why: "python_packages" } });
    await h.fns.uninstallApp();
    assert.strictEqual(h.asked.confirm.length, 0, "nothing would go: no confirm asks to go ahead");
    assert.strictEqual(h.asked.prompt.length, 0);
    assert.ok(box.textContent.startsWith(h.fr["Nothing will be removed."]), box.textContent);
    assert.ok(box.textContent.includes("/env/site-packages") && box.textContent.includes("pip uninstall open-omniscience"), box.textContent);
    h.switchTo("ja");
    assert.ok(box.textContent.startsWith(locale("ja")["Nothing will be removed."]), "the reasons follow the switch");
  }
  // The corpus encryption message follows a switch.
  {
    const msg = new El("DIV");
    const panel = { querySelector: (sel) => (sel === "#atrest-msg" ? msg : sel === "#atrest-consent" ? { checked: false } : { value: "" }) };
    const h = harness({});
    await h.fns.encryptCorpus({ closest: () => panel });
    assert.strictEqual(msg.textContent, "Tick the consent box first.");
    h.switchTo("fr");
    assert.strictEqual(msg.textContent, h.fr["Tick the consent box first."]);
  }
  // Row 1642: a finished encryption is confirmed also when an old library the app does not use is what keeps "encrypted" false.
  for (const [atRest, said] of [[{ stores_encrypted: true }, 1], [{ stores_encrypted: false }, 0]]) {
    const msg = new El("DIV");
    const panel = { querySelector: (sel) => (sel === "#atrest-msg" ? msg : sel === "#atrest-consent" ? { checked: true } : { value: "a long passphrase" }) };
    const h = harness({});
    h.answer("/api/system/encrypt-db", { encrypted: false, reports: {}, at_rest: atRest });
    await h.fns.encryptCorpus({ closest: () => panel });
    assert.strictEqual(h.asked.toast.filter((m) => m.startsWith("Encrypted. Your passphrase is now required")).length, said);
  }
  console.log("erase_live_text_366c_node_test.js: OK");
}

main().catch((e) => { console.error(e); process.exit(1); });
