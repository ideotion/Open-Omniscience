// Row 1152 (R1098): what the Conflict events panel says after a removal, run as the REAL app-conflict.js in a stub page.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// Pinned here: a removal names what it removed and any rows it left; a release that changed since the confirm is said to have
// changed and nothing removed; a failed removal never reads as a failed load; rows a stopped removal left are offered for
// clearing; a fetch's consent names the held release only when the fetched one is newer.

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-conflict.js"), "utf8");

function page({status, job, confirm = true, online = false}) {
  const els = {};
  const el = (id) => (els[id] = els[id] || {id, textContent: "", children: [], listeners: {}, style: {},
    setAttribute() {}, addEventListener(k, f) { this.listeners[k] = f; },
    appendChild(c) { this.children.push(c); }, replaceChildren(...c) { this.children = c; }});
  const posted = [];
  const asked = [];
  const ctx = {
    window: {confirm: (q) => { asked.push(q); return confirm; }},
    document: {getElementById: el, createElement: () => el("_" + Math.random())},
    ooLive: (e, f) => { e.textContent = f(); },
    ooIsoDate: (s) => String(s).slice(0, 10),
    ooSaidText: (o) => o.reason,
    api: async (url, opts) => {
      if (opts) { posted.push([url, JSON.parse(opts.body)]); return {started: true}; }
      return status;
    },
    pollJobStatus: async () => job,
    _jobStillRunning: () => false,
    ensureOnline: async (q) => { asked.push(q); return online; },
  };
  vm.createContext(ctx);
  vm.runInContext(SRC, ctx);
  return {w: ctx.window, els, el, posted, asked};
}

const HELD = {datasets: {ged: {held: true, version: "26.1", events: 300, countries: 1, no_coordinates: 0, no_country: 0,
  former_state: 0, origin: "file", loaded_at: "2026-12-18"}, candidate: {held: false, unheld_rows: 0}},
  releases: {ged: {version: "26.1"}, candidate: {version: "26.0.10"}}, last: {}};

(async () => {
  // A removal names the release and its count, and posts exactly what the confirm showed.
  let p = page({status: HELD, job: {state: "done", result: {state: "removed", dataset: "ged", version: "26.1", events: 300, rows_left: 0}}});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.ok(/26\.1/.test(p.asked[0]) && /300/.test(p.asked[0]), "the confirm names the version and the count");
  assert.deepStrictEqual(p.posted, [["/api/conflict/remove", {dataset: "ged", version: "26.1", events: 300, confirm: true}]]);
  assert.strictEqual(p.el("conflict-status").textContent, "Removed GED (final) version 26.1: 300 events.");

  // Rows left behind are counted and the way to clear them is named.
  p = page({status: HELD, job: {state: "done", result: {state: "removed", dataset: "ged", version: "26.1", events: 300, rows_left: 7}}});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.ok(/7 of its rows were not cleared yet/.test(p.el("conflict-status").textContent));

  // A release that changed since the confirm: nothing removed, said so.
  p = page({status: HELD, job: {state: "done", result: {state: "moved", dataset: "ged", version: "26.1"}}});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.ok(/Nothing was removed/.test(p.el("conflict-status").textContent));

  // A declined confirm posts nothing.
  p = page({status: HELD, job: {}, confirm: false});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.deepStrictEqual(p.posted, []);

  // A failed removal is a removal's failure, never "the load failed".
  const failed = {...HELD, last: {ok: false, origin: "remove", dataset: "ged", reason: "other", at: "2026-12-19T01:00:00"}};
  p = page({status: failed, job: {state: "error", error: "x", result: null}});
  await p.w.conflictRemove("ged", "26.1", 300);
  const said = p.el("conflict-status").textContent;
  assert.ok(/removal failed/i.test(said) && !/load failed/i.test(said), said);
  p = page({status: failed, job: {}});
  await p.w.loadConflict();
  assert.ok(/^Last removal \(GED \(final\), 2026-12-19\): The removal failed/.test(p.el("conflict-status").textContent));

  // Rows a stopped removal left are shown with a button that clears them (no version sent).
  const left = {...HELD, datasets: {...HELD.datasets, candidate: {held: false, unheld_rows: 12}}};
  p = page({status: left, job: {state: "done", result: {state: "cleared", dataset: "candidate", rows_removed: 12, rows_left: 0}}});
  await p.w.loadConflict();
  const cand = p.el("conflict-counts").children[1];
  const btn = cand.children.find((c) => /Clear 12 leftover rows/.test(c.textContent));
  assert.ok(btn, "the clear button is drawn");
  await btn.listeners.click();
  await new Promise((r) => setTimeout(r, 0));
  assert.deepStrictEqual(p.posted, [["/api/conflict/remove", {dataset: "candidate", confirm: true}]]);
  assert.strictEqual(p.el("conflict-status").textContent, "Cleared 12 leftover rows of Candidate (preliminary).");

  // The fetch consent names the held release only when the fetched one is newer (numbers, not text order).
  const older = {...HELD, datasets: {...HELD.datasets, candidate: {held: true, version: "26.0.9", events: 40}}};
  p = page({status: older, job: {}});
  await p.w.loadConflict();
  await p.w.conflictFetch("candidate");
  assert.ok(/replaces the Candidate \(preliminary\) release held now, version 26\.0\.9 \(40 events\)/.test(p.asked[0]), p.asked[0]);
  const newer = {...HELD, datasets: {...HELD.datasets, candidate: {held: true, version: "26.0.11", events: 40}}};
  p = page({status: newer, job: {}});
  await p.w.loadConflict();
  await p.w.conflictFetch("candidate");
  assert.ok(!/replaces/.test(p.asked[0]), "a held release newer than the fetched one is not said to be replaced");
  // The fetch sends what its consent named as held (R1098); a change meanwhile is said, and nothing replaced.
  p = page({status: older, online: true, job: {state: "done", result: {state: "held_changed", dataset: "candidate", version: "26.0.10"}}});
  await p.w.loadConflict();
  await p.w.conflictFetch("candidate");
  assert.deepStrictEqual(p.posted, [["/api/conflict/fetch", {dataset: "candidate", consent: true, held: "26.0.9:40"}]]);
  assert.ok(/changed since you confirmed.*Nothing was replaced/.test(p.el("conflict-status").textContent));

  // A removal a restore undid says the release is held again; a sweep that failed says so.
  p = page({status: HELD, job: {state: "done", result: {state: "held_again", dataset: "ged", version: "26.1", held_version: "26.1"}}});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.ok(/a restore made version 26\.1 the held release.*held again/.test(p.el("conflict-status").textContent));
  p = page({status: HELD, job: {state: "done", result: {state: "removed", dataset: "ged", version: "26.1", events: 300, rows_left: 4, sweep_failed: true}}});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.ok(/stopped on an error.*4 of its rows/.test(p.el("conflict-status").textContent));
  // A count that could not be taken is said, never drawn as nothing left.
  p = page({status: HELD, job: {state: "done", result: {state: "removed", dataset: "ged", version: "26.1", events: 300, rows_left: null, rows_left_unread: true}}});
  await p.w.conflictRemove("ged", "26.1", 300);
  assert.ok(/could not be counted/.test(p.el("conflict-status").textContent));
  console.log("conflict_remove_node_test: ok");
})().catch((e) => { console.error(e); process.exit(1); });
