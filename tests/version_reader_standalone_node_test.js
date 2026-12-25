// The version reader on the STANDALONE law reader page (row 1376), run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// That page (src/api/law.py) loads ooversions.js without the SPA's app-core.js, so the whole
// shipped file is loaded here with nothing of the SPA defined: no api(), no helper, only what a
// browser gives. A helper the component borrows from the SPA throws here, as it did on the page.

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "ooversions.js"), "utf8");
const BASE = "/api/law/documents/13";

function version(id, extra) {
  return Object.assign({
    id, label: "a revision", observed_at: "2026-05-01 09:30", valid_from: "2026-05-01 09:30", valid_to: null,
    partial: false, dating: "observed", has_text: true, delta_bytes: null, local_url: BASE + "/view?version=" + id,
    external_url: null, summary: null,
  }, extra || {});
}
const HELD = [
  version(8, { valid_from: "2026-05-20 09:30", delta_bytes: 412 }),
  version(7, { valid_to: "2026-05-20 09:30", delta_bytes: -36 }),
  version(6, { label: "first captured snapshot", valid_from: "2026-04-01 09:30", valid_to: "2026-05-01 09:30" }),
];
const COMPARE = {
  method: "line", changed: 1, added: 0, removed: 0, truncated: false, omitted_rows: 0,
  rows: [{ op: "chg", ln: 1, l: "Article 1 old", rn: 1, r: "Article 1 new" }], parts_reason: null,
  parts: [{ address: "s1", label: "Section 1", status: "changed" }, { address: "s2", label: "Section 2", status: "unchanged" }],
};

async function open(dir, held, to) {
  const asked = [], on = {};
  const attrs = Object.assign({ "data-ov-base": BASE }, to ? { "data-ov-to": to } : {});
  const host = {
    innerHTML: "", isConnected: true, classList: { add() {} }, setAttribute() {}, addEventListener(type, fn) { on[type] = fn; },
    contains() { return true; }, getAttribute: (a) => (a in attrs ? attrs[a] : null),
  };
  const document = {
    readyState: "complete", documentElement: { dir }, head: { appendChild() {} },
    getElementById() { return null; }, createElement() { return {}; }, addEventListener() {},
    querySelectorAll: (q) => (q === "[data-ov-base]" ? [host] : []),
  };
  const payload = {
    kind: "law", id: 13, title: "A law", language: "en", jurisdiction: "GBR", versions: held, total: held.length,
    permalink: null, parts_name: "provisions",
    identifier: { scheme: "ELI", value: "eli/x/1", url: "https://example.org/eli/x/1" },
    licence: { name: "OGL v3.0", url: "https://example.org/ogl", id: "ogl" }, provenance: { phrase: "official", body: "A body" },
    languages: [{ id: 13, language: "en", current: true }, { id: null, language: "cy", current: false }],
    method: "The method.", caveat: "The caveat.",
  };
  const fetch = async (url) => {
    asked.push(url);
    return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(url.includes("/compare?") ? COMPARE : payload)) };
  };
  vm.runInContext(SRC, vm.createContext({
    window: {}, document, fetch, location: { origin: "http://127.0.0.1:8000", assign() {} },
  }), { filename: "ooversions.js" });
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
  return { html: host.innerHTML, asked, on, host };
}

process.on("unhandledRejection", (e) => { console.error(e); process.exit(1); });

(async () => {
  const ltr = await open("ltr", HELD);
  assert.strictEqual(ltr.asked[0], BASE + "/versions");
  assert.ok(ltr.asked.some((u) => u.startsWith(BASE + "/compare?")), "the comparison was asked for");
  assert.ok(!ltr.html.includes("Loading"), "nothing is left on Loading");
  assert.ok(ltr.html.includes("+412 bytes") && ltr.html.includes("-36 bytes"), ltr.html);
  assert.ok(ltr.html.includes("Article 1 old") && ltr.html.includes("Article 1 new"), "both texts are drawn");

  // Beside Arabic text the signed number keeps its order, as on the SPA.
  const rtl = await open("rtl", HELD);
  assert.ok(rtl.html.includes("\u2068+412\u2069 bytes") && rtl.html.includes("\u2068-36\u2069 bytes"), "isolated under rtl");
  assert.ok(!ltr.html.includes("\u2068"), "left-to-right output is unchanged");

  // Row 1531: a law that went back to an earlier text. The version says when it held again, in the list and in its facts.
  const back = [HELD[0], HELD[1], version(6, { label: "first captured snapshot", valid_from: "2026-04-01", valid_to: "2026-05-01",
    again: [{ from: "2026-06-01", until: "2026-06-09" }, { from: "2026-07-02", until: null }] })];
  const returned = (await open("ltr", back, "6")).html;
  assert.ok(returned.includes("again from 2026-07-02, and still the text held</option>"), "the list names the last return");
  assert.ok(returned.includes("from 2026-04-01 until 2026-05-01 · again from 2026-06-01 until 2026-06-09 · again from 2026-07-02, and still the text held"),
    "the facts give every time the law had this text");

  // Opened on the oldest version: compared with the one that followed it, never with itself.
  const span = (r) => new URLSearchParams(r.asked.find((u) => u.includes("/compare?")).split("?")[1]);
  for (const [held, pin, from, next] of [[HELD, "6", "6", "7"], [HELD.slice(1), "6", "6", "7"], [HELD, "7", "6", "7"], [HELD, "8", "7", "8"]]) {
    const q = span(await open("ltr", held, pin));
    assert.deepStrictEqual([q.get("from"), q.get("to")], [from, next], "opened on version " + pin);
  }

  // The facts then describe the version on the page, until the reader picks another end.
  const link = (h) => h.match(/<dt>Permalink<\/dt><dd><a href="([^"]+)"/)[1];
  const oldest = await open("ltr", HELD, "6");
  assert.strictEqual(link(oldest.html), BASE + "/view?version=6");
  oldest.on.change({ target: { getAttribute: (a) => (a === "data-ov" ? "to" : null), value: "8" } });
  assert.strictEqual(link(oldest.host.innerHTML), BASE + "/view?version=8");
  assert.strictEqual(link((await open("ltr", HELD, "7")).html), BASE + "/view?version=7");

  console.log("version reader, standalone page: all checks passed");
})();
