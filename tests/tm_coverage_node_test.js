// The task manager's Coverage tab (row 1468): pressing it reads /api/scheduler/coverage and draws reach, tag by tag. The whole
// page script runs here over the page's real tab row, so a tab nothing opens cannot pass.
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const STATIC = path.join(__dirname, "..", "src", "static");
const HTML = fs.readFileSync(path.join(STATIC, "taskmanager.html"), "utf-8");
const JS = fs.readFileSync(path.join(STATIC, "taskmanager.js"), "utf-8");
const FR = JSON.parse(fs.readFileSync(path.join(STATIC, "locales", "fr.json"), "utf-8"));

class El {
  constructor(attrs) { this.attrs = attrs || {}; this.children = []; this.on = {}; this.innerHTML = ""; this.textContent = ""; this.style = { setProperty() {}, removeProperty() {} }; this.hidden = false; this.className = ""; this.classList = { toggle: (c, on) => { this[c] = on; }, add() {}, remove() {} }; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(ev, fn) { (this.on[ev] = this.on[ev] || []).push(fn); }
  click(target) { (this.on.click || []).forEach((fn) => fn({ target: target || this, preventDefault() {} })); }
  contains() { return false; }
  getBoundingClientRect() { return { height: 40, bottom: 0, right: 0 }; }
}
const tick = async () => { for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r)); };

function page(answers) {
  const nodes = {};
  for (const m of HTML.matchAll(/\bid="([\w-]+)"/g)) nodes[m[1]] = new El();
  const row = HTML.slice(HTML.indexOf('id="tm-tabs"'), HTML.indexOf("</nav>", HTML.indexOf('id="tm-tabs"')));
  nodes["tm-tabs"].children = [...row.matchAll(/data-panel="(\w+)"/g)].map((m) => new El({ "data-panel": m[1] }));
  const asked = [], docOn = {};
  let map = {};
  const OOI18N = { t: (s) => map[s] || s, tf: (s, v) => String(map[s] || s).replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])),
    current: () => "en", apply() {}, ready: Promise.resolve(), init: () => Promise.resolve(), setLang: async () => {} };
  const window = { OOI18N, ooAiPillState: () => ({}), addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
  const document = { getElementById: (id) => nodes[id] || null, addEventListener: (ev, fn) => { (docOn[ev] = docOn[ev] || []).push(fn); }, removeEventListener() {},
    documentElement: new El(), body: new El(), head: new El(), hidden: false, querySelectorAll: () => [], querySelector: () => null, createElement: () => new El() };
  const fetch = async (url) => {
    asked.push(url);
    const a = answers[url];
    if (a === undefined) return { ok: false, status: 500, statusText: "x", text: async () => "{}" };
    return { ok: true, status: 200, text: async () => JSON.stringify(a) };
  };
  const env = { window, document, OOI18N, fetch, localStorage: { getItem: () => null, setItem() {} }, location: { href: "", replace() {} }, navigator: { language: "en" },
    setTimeout: () => 1, setInterval: () => 1, clearTimeout() {}, ResizeObserver: undefined, confirm: () => false, console };
  new Function(...Object.keys(env), JS)(...Object.values(env));
  return { nodes, asked, tab: (n) => nodes["tm-tabs"].children.find((b) => b.getAttribute("data-panel") === n),
    french() { map = FR; (docOn["oo:langchange"] || []).forEach((fn) => fn({})); } };
}
const COV = { fresh_window_hours: 24, crawl_sources: 3, method: "Counts only, no score.", caveat: "Not completion.",
  totals: { total: 1200, reached: 300, fresh: 120, reach_pct: 0.25, fresh_pct: 0.1, failed: 7, failed_by_reason: { http_4xx: 5, no_http_status: 2 } },
  tags: [{ tag: "<b>law</b>", total: 10, reached: 0, fresh: 0, not_read: 10 }, { tag: "news", total: 1190, reached: 300, fresh: 120, failed: 8, failed_by_reason: { http_4xx: 5, no_http_status: 2, not_parsed: 1 } }] };

(async () => {
  {
    const p = page({ "/api/scheduler/coverage": COV });
    await tick();
    assert.ok(!p.asked.includes("/api/scheduler/coverage"), "the poll never reads the coverage");
    const body = p.nodes["cov-body"];
    p.tab("coverage").click();
    assert.ok(body.innerHTML.includes("Loading coverage…"));
    await tick();
    assert.strictEqual(p.nodes["p-coverage"].hidden, false, "the panel is shown");
    assert.strictEqual(p.nodes["p-processes"].hidden, true);
    const html = body.innerHTML;
    assert.ok(html.includes("300/1\u202f200 · 25%"), html);
    assert.ok(html.includes("Fresh in the last 24 hours"), "the window's own hours, not the letter N");
    assert.ok(html.includes("5 HTTP 4xx · 0 HTTP 5xx · 2 no HTTP status"), "why the failed checks failed");
    assert.strictEqual(html.split("1 answered but not read by the app").length, 2, "row 1341: named only where there is one");
    assert.ok(html.includes("Counts only, no score.") && html.includes("Not completion."), "the method and the caveat are on the page");
    assert.ok(html.includes("&lt;b&gt;law") && !html.includes("<b>law"), "a tag's name is text");
    assert.ok(html.indexOf("law") < html.indexOf(">news<"), "the server's order: least reached first");
    p.french();
    assert.ok(body.innerHTML.includes(FR["Collection coverage"].replace(/'/g, "&#39;")), "follows a language switch");
    const n = p.asked.filter((u) => u === "/api/scheduler/coverage").length;
    body.click({ closest: (sel) => (sel === "[data-cov-read]" ? {} : null) });
    await tick();
    assert.strictEqual(p.asked.filter((u) => u === "/api/scheduler/coverage").length, n + 1, "Refresh reads again");
  }
  {
    const p = page({});
    p.tab("coverage").click();
    await tick();
    assert.ok(p.nodes["cov-body"].innerHTML.includes("Coverage is unavailable right now.") && p.nodes["cov-body"].innerHTML.includes("data-cov-read"));
  }
  console.log("tm_coverage_node_test.js: OK");
})().catch((e) => { console.error(e); process.exit(1); });
