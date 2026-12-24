// The two-folder notice of src/static/data-volume.js: both folders named once unlocked, neither while locked, nothing when there is one.
"use strict";
const assert = require("assert"), fs = require("fs"), path = require("path"), vm = require("vm");
const SRC = fs.readFileSync(path.join(__dirname, "../src/static/data-volume.js"), "utf8");

function node(tag) {
  return { tag, kids: [], style: {}, attrs: {}, id: "", text: "",
    set textContent(v) { this.text = String(v); this.kids = []; }, get textContent() { return this.text + this.kids.map((k) => k.textContent).join(""); },
    setAttribute(k, v) { this.attrs[k] = v; }, appendChild(k) { this.kids.push(k); return k; },
    replaceChildren(...k) { this.kids = k; this.text = ""; }, addEventListener(t, f) { this["on" + t] = f; }, remove() { body.kids = body.kids.filter((x) => x !== this); } };
}
let body;
async function run(folders) {
  body = node("body");
  const find = (n, id) => (n.id === id ? n : n.kids.map((k) => find(k, id)).find(Boolean) || null);
  const asked = [];
  const document = { readyState: "complete", body, createElement: node, createTextNode: (t) => { const n = node("#"); n.text = t; return n; },
    getElementById: (id) => find(body, id), addEventListener() {} };
  const fetch = async (u) => {
    asked.push(u);
    if (u.endsWith("/data-volume")) return { ok: true, json: async () => ({ watched: false, data_folder_scope: { broad: false }, other_data_folder: folders !== undefined }) };
    return folders ? { ok: true, json: async () => folders } : { ok: false };
  };
  const window = {};
  vm.runInNewContext(SRC, { window, document, fetch, setInterval, clearInterval, Array, String });
  for (let i = 0; i < 20; i++) await null;
  await new Promise((r) => setTimeout(r, 0));
  return { note: document.getElementById("data-other-notice"), asked };
}
(async () => {
  const evil = "/mnt/<img src=x>{folder}";
  let r = await run({ opened: "/app/data", recorded_not_opened: evil });
  assert.ok(r.note && r.note.textContent.includes("Opened: /app/data") && r.note.textContent.includes("Recorded, not opened: " + evil), r.note && r.note.textContent);
  assert.ok(r.note.textContent.includes("Nothing was moved, merged or deleted."));
  r.note.kids[r.note.kids.length - 1].onclick();
  assert.strictEqual(body.kids.length, 0, "Hide takes it away for this page");
  r = await run(null);
  assert.ok(r.note.textContent.includes("once the library is unlocked") && !r.note.textContent.includes("Opened:"));
  r = await run(undefined);
  assert.ok(!r.note && r.asked.length === 1, "one folder: no notice and no second request");
  console.log("two-folder notice: all checks passed");
})().catch((e) => { console.error(e); process.exit(1); });
