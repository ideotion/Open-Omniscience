// The marks on what the earlier near-identical method made, drawn by the REAL functions (app-home.js, extracted, not re-typed).
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

const assert = require("assert");
const fs = require("fs");
const path = require("path");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-home.js"), "utf-8");

function extract(name) {
  const at = SRC.indexOf("async function " + name + "(");
  assert.ok(at !== -1, name + " not found -- was it renamed?");
  let depth = 0, j = SRC.indexOf("{", at);
  for (; j < SRC.length; j++) {
    if (SRC[j] === "{") depth++;
    else if (SRC[j] === "}" && --depth === 0) return SRC.slice(at, j + 1);
  }
  throw new Error("no end of " + name);
}

const m = {exports: {}};
new Function("module", `
  const EL = {};
  // An element is its innerHTML, and what the page put after its first child.
  function make(id) {
    let html = "";
    return {value: "", added: [], get innerHTML() { return html; }, set innerHTML(v) { html = v; this.added = []; },
      get firstElementChild() { return {after: (el) => this.added.push(el)}; }};
  }
  function $(id) { return EL[id] || (EL[id] = make(id)); }
  const document = {createElement: (tag) => ({tag})};
  function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"); }
  const window = {OOI18N: {}}, OOI18N = window.OOI18N;
  OOI18N.tf = (s, v) => "[" + s.replace("{n}", v.n) + "]";
  function ooLive(el, render) { el.textContent = render(); }
  let answer;
  const posted = [];
  async function api(url, opts) { if (opts) posted.push([url, JSON.parse(opts.body)]); return answer; }
  function toast() {}
  function _failMsg(s) { return s; }
  async function loadBriefing() {}
  function updateDraftCount() {}
  function cardTitle(c) { return c.title; }
  function cardText(c, f) { return c[f]; }
  function ooSaidHtml(d, f) { return esc(d[f]); }
  ${extract("renderDraft")}
  ${extract("loadActors")}
  ${extract("collapseAction")}
  ${extract("cardCollapse")}
  module.exports = {EL, set(a) { answer = a; }, renderDraft, loadActors, collapseAction, cardCollapse, posted};
`)(m);
const H = m.exports;

(async () => {
  const card = {id: "a", title: "T", summary: "S"};
  H.set({items: [{card, notes: ["old <b>", "host"]}, {card: {...card, id: "b"}}]});
  await H.renderDraft();
  let html = H.EL["draft-items"].innerHTML;
  assert.ok(html.includes('<div class="card-caveat">old &lt;b&gt;</div><div class="card-caveat">host</div>'), html);
  assert.strictEqual(html.split("card-caveat").length, 3, "only the first card is marked");

  const actor = {signature: "s", sources: ["x", "y"], size: 2, shared_stories: 1, applied: true, applied_earlier_method: true};
  H.set({caveat: "c", earlier_method_note: "NOTE", applied_earlier_unmatched: 2, actors: [actor, {...actor, applied_earlier_method: false}]});
  await H.loadActors();
  html = H.EL["actors-list"].innerHTML;
  assert.strictEqual(html.split("NOTE").length, 2, "one of the two actors is marked");
  const box = H.EL["actors-list"], kept = () => box.added.map((p) => p.tag + "." + p.className + " " + p.textContent).join();
  assert.ok(kept().startsWith("p.hint [Collapses") && kept().includes("no group found now: 2.") && kept().includes("every other collapse too"));
  assert.ok(!html.includes("host"), "no host is named");

  H.set({actors: [], applied_earlier_unmatched: 1});
  await H.loadActors();
  assert.ok(kept().includes("no group found now: 1."), "said when no group is found at all");
  H.set({actors: [], applied_earlier_unmatched: 0});
  await H.loadActors();
  assert.strictEqual(kept(), "");

  // Both "apply" buttons hand back the method their proposal named.
  H.set({actors: [{...actor, applied: false}], near_identical_method: "m-1", applied_earlier_unmatched: 0});
  await H.loadActors();
  assert.ok(H.EL["actors-list"].innerHTML.includes("collapseAction(&quot;s&quot;, true, &quot;m-1&quot;)"));
  await H.collapseAction("s", true, "m-1");
  await H.cardCollapse("s", true, "m-1");
  const sent = {signature: "s", near_identical_method: "m-1"};
  assert.deepStrictEqual(H.posted, [["/api/integrity/collapse/apply", sent], ["/api/integrity/collapse/apply", sent]]);
  console.log("near_dup_marks: ok");
})().catch((e) => { console.error(e); process.exit(1); });
