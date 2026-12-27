// Where src/static/data-volume.js puts the notice about a data folder shared with other files: in the lock page's own flow, at the top of
// its card, never laid over its controls; at the bottom of the window in the app.
"use strict";
const assert = require("assert"), fs = require("fs"), path = require("path"), vm = require("vm");
const SRC = fs.readFileSync(path.join(__dirname, "../src/static/data-volume.js"), "utf8");

function node(tag) {
  const n = { tag, kids: [], style: {}, attrs: {}, id: "", text: "",
    set textContent(v) { this.text = String(v); this.kids = []; }, get textContent() { return this.text + this.kids.map((k) => k.textContent).join(""); },
    setAttribute(k, v) { this.attrs[k] = v; }, appendChild(k) { this.kids.push(k); return k; },
    insertBefore(k, at) { const i = this.kids.indexOf(at); this.kids.splice(i < 0 ? this.kids.length : i, 0, k); return k; }, get firstChild() { return this.kids[0] || null; },
    replaceChildren(...k) { this.kids = k; this.text = ""; }, addEventListener(t, f) { this["on" + t] = f; },
    querySelectorAll(t) { return this.kids.filter((k) => k.tag === t); },
    remove() { for (const h of [body, ...body.kids]) h.kids = h.kids.filter((x) => x !== this); } };
  return n;
}
let body;
async function run(page, broad) {
  body = node("body");
  const holder = node("div"), form = node("form");
  if (page === "app") holder.id = "main";
  holder.kids.push(form);
  body.kids.push(holder);
  const find = (n, id) => (n.id === id ? n : n.kids.map((k) => find(k, id)).find(Boolean) || null);
  const document = { readyState: "complete", body, createElement: node, createTextNode: (t) => { const n = node("#"); n.text = t; return n; },
    getElementById: (id) => find(body, id), querySelector: (s) => (page === "lock" && s === "body > .card" ? holder : null), addEventListener() {} };
  const fetch = async () => ({ ok: true, json: async () => ({ watched: false, other_data_folder: false,
    data_folder_scope: { broad, reason: "shared_folder", whole_folders: ["annotations", "bench"] } }) });
  const tops = [], history = { scrollRestoration: "auto" };
  vm.runInNewContext(SRC, { window: { scrollTo: (x, y) => tops.push([x, y]) }, history, navigator: { platform: "Linux" }, document, fetch, setInterval, clearInterval, Array, String });
  await new Promise((r) => setTimeout(r, 0));
  return { note: document.getElementById("data-scope-notice"), holder, form, tops, history };
}
(async () => {
  let r = await run("lock", true);
  assert.ok(r.note, "the lock page says it");
  assert.deepStrictEqual(r.holder.kids, [r.note, r.form], "in the card, above its controls");
  assert.deepStrictEqual(r.tops, [[0, 0]], "a small window shows it first");
  assert.strictEqual(r.history.scrollRestoration, "manual", "a reload does not put the page back past it");
  assert.ok(!/position|z-index/.test(r.note.style.cssText), "part of the page, laid over nothing: " + r.note.style.cssText);
  assert.ok(r.note.textContent.includes("also holds files this app did not write") && r.note.textContent.includes("(annotations, bench)"), r.note.textContent);
  r.note.kids[r.note.kids.length - 1].onclick();
  assert.deepStrictEqual(r.holder.kids, [r.form], "Hide takes it away for this page");
  r = await run("app", true);
  assert.strictEqual(body.kids[1], r.note, "the app: at the end of the body");
  assert.deepStrictEqual([r.tops, r.history.scrollRestoration], [[], "auto"], "the app's page is not scrolled");
  assert.ok(/position:fixed;.*bottom:16px/.test(r.note.style.cssText));
  for (const page of ["lock", "app"]) assert.ok(!(await run(page, false)).note, "a folder of its own: no notice");
  console.log("shared-folder notice: all checks passed");
})().catch((e) => { console.error(e); process.exit(1); });
