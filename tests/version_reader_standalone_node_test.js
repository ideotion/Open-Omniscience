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
    partial: false, dating: "observed", has_text: true, delta_bytes: null, local_url: BASE + "/view?revision=" + id,
    external_url: null, summary: null,
  }, extra || {});
}
const TWO = [
  version(8, { valid_from: "2026-05-20 09:30", delta_bytes: 412 }),
  version(7, { valid_to: "2026-05-20 09:30", delta_bytes: -36 }),
];
const COMPARE = {
  method: "lines", changed: 1, added: 0, removed: 0, truncated: false, omitted_rows: 0,
  rows: [{ op: "chg", ln: 1, l: "Article 1 old", rn: 1, r: "Article 1 new" }], parts: null, parts_reason: null,
};

async function open(dir) {
  const asked = [];
  const attrs = { "data-ov-base": BASE };
  const host = {
    innerHTML: "", isConnected: true, classList: { add() {} }, setAttribute() {}, addEventListener() {},
    contains() { return true; }, getAttribute: (a) => (a in attrs ? attrs[a] : null),
  };
  const document = {
    readyState: "complete", documentElement: { dir }, head: { appendChild() {} },
    getElementById() { return null; }, createElement() { return {}; }, addEventListener() {},
    querySelectorAll: (q) => (q === "[data-ov-base]" ? [host] : []),
  };
  const payload = {
    kind: "law", id: 13, title: "A law", language: "en", jurisdiction: "GBR", versions: TWO, total: 2,
    permalink: null, identifier: null, licence: null, provenance: null, languages: [], parts_name: "provisions",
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
  return { html: host.innerHTML, asked };
}

process.on("unhandledRejection", (e) => { console.error(e); process.exit(1); });

(async () => {
  const ltr = await open("ltr");
  assert.strictEqual(ltr.asked[0], BASE + "/versions");
  assert.ok(ltr.asked.some((u) => u.startsWith(BASE + "/compare?")), "the comparison was asked for");
  assert.ok(!ltr.html.includes("Loading"), "nothing is left on Loading");
  assert.ok(ltr.html.includes("+412 bytes") && ltr.html.includes("-36 bytes"), ltr.html);
  assert.ok(ltr.html.includes("Article 1 old") && ltr.html.includes("Article 1 new"), "both texts are drawn");

  // Beside Arabic text the signed number keeps its order, as on the SPA.
  const rtl = await open("rtl");
  assert.ok(rtl.html.includes("\u2068+412\u2069 bytes") && rtl.html.includes("\u2068-36\u2069 bytes"), "isolated under rtl");
  assert.ok(!ltr.html.includes("\u2068"), "left-to-right output is unchanged");

  console.log("version reader, standalone page: all checks passed");
})();
