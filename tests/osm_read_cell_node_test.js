/**
 * Row 1365: the "Map data" cell of the country choice. What each state offers (nothing starts by itself), the time and the disk said
 * before a read, a consent before any download, and a wish to read noted only once that download was taken.
 *
 * The functions are EXTRACTED FROM THE SHIPPED SOURCE by name (the sibling-test convention); translations come from the real
 * locale files. Run by tests/test_osm_read_cost.py.
 *
 * Open Omniscience - Global Intelligence Platform for Investigative Journalism
 * Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
 */
"use strict";

const fs = require("fs");
const path = require("path");

const STATIC = path.join(__dirname, "..", "src", "static");
const MAP = fs.readFileSync(path.join(STATIC, "app-map.js"), "utf-8");
const LOCALE = (code) => JSON.parse(fs.readFileSync(path.join(STATIC, "locales", code + ".json"), "utf-8"));

let passed = 0;
function assert(cond, msg) { if (!cond) { console.error("FAIL: " + msg); process.exit(1); } }
async function test(name, fn) { await fn(); passed += 1; console.log("ok  - " + name); }

function extract(name) {
  const at = MAP.search(new RegExp("(async )?function " + name + "\\("));
  assert(at !== -1, "could not find " + name);
  let j = MAP.indexOf("{", MAP.indexOf(")", at)), depth = 0;
  for (; j < MAP.length; j++) {
    if (MAP[j] === "{") depth++;
    else if (MAP[j] === "}" && --depth === 0) return MAP.slice(at, j + 1);
  }
  assert(false, "unbalanced " + name);
}

const NAMES = ["_osmReadLive", "_osmDuration", "_osmReadEstimate", "_osmReadPill", "_osmReadButtons", "_osmReadNotes", "_osmPickLaneCell",
  "_osmReadAct", "osmReadStart", "osmReadStop", "osmReadClear", "osmReadIndexes", "osmDownloadAndRead"];

function build(lang, { lane = {}, reads = {}, downloads = {}, online = true, confirmed = true } = {}) {
  const loc = LOCALE(lang);
  const t = (s) => (loc[s] || s);
  const tf = (s, v) => t(s).replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : String(v[k])));
  const calls = [], asked = [];
  const env = {
    window: { OOI18N: { t, tf } }, OOI18N: { t, tf },
    esc: (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;"),
    humanBytes: (n) => n + " B", fmtNum: (n) => String(n), ooIsoDate: (s) => String(s).slice(0, 10), ooLtrIsolate: (s) => s,
    ooOsmUpdated: () => false, ooOsmUpdatesHtml: () => "", _osmPickLabel: (a3) => "<" + a3 + ">", _osmLaneByA3: () => lane, _osmReads: reads,
    _osmDlByCode: () => downloads, _osmPicker: { selected: [{ cc: "at", extract: { code: "europe" } }] },
    ensureOnline: async (what) => { asked.push(what); return online; },
    api: async (url, opt) => { calls.push([opt.method, url, JSON.parse(opt.body)]); return {}; },
    toast: () => {}, _failMsg: (m) => m, loadOsmPicker: () => {}, _osmPoll: () => {}, confirm: () => confirmed,
  };
  const out = new Function(...Object.keys(env), NAMES.map(extract).join("\n") + "\nreturn { " + NAMES.join(", ") + " };")(...Object.values(env));
  return { ...out, calls, asked };
}

const EST = { seconds: 5400, disk_bytes: 6200, method: "How." };
const ROW = { cc: "at", alpha3: "AUT", extract: { code: "europe" }, on_disk: false, file_bytes: 100, buildings: true, read_after_download: false, read_estimate: EST };
const buttons = (html) => [...html.matchAll(/data-on-click="(\w+)\(/g)].map((m) => m[1]);

(async () => {
  await test("no file here: the one button downloads and reads, with the time and the disk said first", () => {
    const html = build("en")._osmPickLaneCell(ROW);
    assert(buttons(html).join() === "osmDownloadAndRead", html);
    assert(html.includes("Reading takes about 1.5 h and 6200 B of disk (estimate)."), html);
    assert(html.includes("Not read yet") && html.includes('type="checkbox" checked'), html);
  });

  await test("the file is here: it is read on a press, and the page offers no download", () => {
    assert(buttons(build("en")._osmPickLaneCell({ ...ROW, on_disk: true })).join() === "osmReadStart", "read");
  });

  await test("a country whose size is not known says so instead of a figure", () => {
    const html = build("en")._osmPickLaneCell({ ...ROW, read_estimate: null });
    assert(html.includes("cannot be estimated for this country") && !/about .* of disk/.test(html), html);
  });

  await test("while it runs there is only Stop, the percentage, and a buildings tick that cannot be moved", () => {
    const html = build("en", { reads: { AUT: { alpha3: "AUT", state: "running", phase: "read", percent: 41.9, kept: 7 } } })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(buttons(html).join() === "osmReadStop", html);
    assert(html.includes("Reading 41%") && html.includes('title="7 objects kept so far"') && html.includes("disabled"), html);
  });

  await test("a stopped first read can go on or be removed", () => {
    const lane = { AUT: { alpha3: "AUT", status: "ingesting", unfinished: true, percent_read: 63.2 } };
    const html = build("en", { lane })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(buttons(html).join() === "osmReadStart,osmReadClear" && html.includes("Continue reading") && html.includes("Stopped at 63%"), html);
  });

  await test("a country already read is offered again only when a new read would change something", () => {
    const done = { alpha3: "AUT", status: "complete", extract_bytes: 100, left_out: [], vintage: "2026-12-17", counts: {} };
    const cell = (c, r) => build("en", { lane: { AUT: { ...done, ...c } } })._osmPickLaneCell({ ...ROW, on_disk: true, ...r });
    assert(buttons(cell({}, {})).length === 0, "nothing new");
    assert(buttons(cell({}, { file_bytes: 101 })).join() === "osmReadStart", "another file");
    assert(buttons(cell({}, { buildings: false })).join() === "osmReadStart", "the other choice");
    assert(buttons(cell({ left_out: ["building"] }, { buildings: false })).length === 0, "that choice, read");
    const gone = cell({ missing: 12 }, {});
    assert(buttons(gone).join() === "osmReadStart" && gone.includes("12 objects went with a country that was removed"), gone);
  });

  await test("a second read that stopped can go on, and with its file deleted the file is offered again", () => {
    const lane = { AUT: { alpha3: "AUT", status: "complete", unfinished: true, percent_read: 40, extract_bytes: 100, counts: {} } };
    assert(buttons(build("en", { lane })._osmPickLaneCell({ ...ROW, on_disk: true })).join() === "osmReadStart", "goes on");
    assert(buttons(build("en", { lane })._osmPickLaneCell(ROW)).join() === "osmDownloadAndRead", "no way out without the file");
  });

  await test("a country whose search and map were not finished offers to prepare them, file or no file", async () => {
    const lane = { AUT: { alpha3: "AUT", status: "complete", extract_bytes: 100, indexes_missing: true, counts: {} } };
    assert(buttons(build("en", { lane })._osmPickLaneCell(ROW)).join() === "osmReadIndexes", "no file");
    const b = build("en", { lane });
    assert(buttons(b._osmPickLaneCell({ ...ROW, on_disk: true })).join() === "osmReadIndexes", "the same file");
    await b.osmReadIndexes("at", {});
    assert(b.asked.length === 0 && JSON.stringify(b.calls) === JSON.stringify([["POST", "/api/osm/countries/at/read", { indexes_only: true }]]), JSON.stringify(b.calls));
  });

  await test("objects stored with a neighbour are said, with the neighbour's name escaped", () => {
    const lane = { AUT: { alpha3: "AUT", status: "complete", extract_bytes: 100, counts: { shared: { DEU: { n: 1, w: 2, r: [5, 6] } } } } };
    const html = build("en", { lane })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(html.includes("5 objects on the border are stored with &lt;DEU>."), html);
  });

  await test("declining the one consent downloads nothing and notes no wish", async () => {
    const b = build("en", { online: false });
    await b.osmDownloadAndRead("at", {});
    assert(b.asked.length === 1 && b.calls.length === 0, JSON.stringify(b.calls));
  });

  await test("accepting it starts that region's download, then notes the read", async () => {
    const b = build("en");
    await b.osmDownloadAndRead("at", {});
    assert(JSON.stringify(b.calls) === JSON.stringify([
      ["POST", "/api/geo/downloads/start", { code: "europe" }],
      ["POST", "/api/osm/countries/at/read", { after_download: true }]]), JSON.stringify(b.calls));
  });

  await test("a download already running is not asked for a second time", async () => {
    const b = build("en", { downloads: { europe: { status: "downloading" } } });
    await b.osmDownloadAndRead("at", {});
    assert(b.asked.length === 0 && b.calls.length === 1, JSON.stringify(b.calls));
  });

  await test("reading and stopping are local; removing asks first", async () => {
    const b = build("en");
    await b.osmReadStart("at", {}); await b.osmReadStop("at", {}); await b.osmReadClear("at", {});
    assert(b.asked.length === 0 && b.calls.map((c) => c[1]).join() === "/api/osm/countries/at/read,/api/osm/countries/at/read/stop,/api/osm/countries/at/read/clear", JSON.stringify(b.calls));
    const no = build("en", { confirmed: false });
    await no.osmReadClear("at", {});
    assert(no.calls.length === 0, "declined");
  });

  await test("it is translated: French, and Arabic", () => {
    const fr = build("fr")._osmPickLaneCell(ROW), ar = build("ar")._osmPickLaneCell(ROW);
    assert(fr.includes("Télécharger et lire") && fr.includes("Bâtiments"), fr);
    assert(ar.includes("التنزيل والقراءة"), ar);
  });

  console.log(passed + " passed");
})();
