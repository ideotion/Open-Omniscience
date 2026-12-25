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

const NAMES = ["_osmReadLive", "_osmDuration", "_osmGoesOn", "_osmReadEstimate", "_osmReadPill", "_osmReadButtons", "_osmReadNotes", "_osmPickLaneCell",
  "_osmRefusal", "_osmReadAct", "osmReadStart", "osmReadStop", "osmReadClear", "osmReadIndexes", "_osmFileIsHere", "osmDownloadAndRead", "osmPickRemove"];

function build(lang, { lane = {}, reads = {}, updating = [], downloads = {}, online = true, confirmed = true, here = false, refuse = null } = {}) {
  const loc = LOCALE(lang);
  const t = (s) => (loc[s] || s);
  const tf = (s, v) => t(s).replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : String(v[k])));
  const calls = [], asked = [], said = [];
  const env = {
    window: { OOI18N: { t, tf } }, OOI18N: { t, tf },
    esc: (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/"/g, "&quot;"),
    humanBytes: (n) => n + " B", fmtNum: (n) => String(n), ooIsoDate: (s) => String(s).slice(0, 10), ooLtrIsolate: (s) => s,
    ooOsmUpdated: () => false, ooOsmUpdatesHtml: () => "", _osmPickLabel: (a3) => "<" + a3 + ">", _osmLaneByA3: () => lane, _osmReads: reads, _osmUpdating: updating,
    _osmDlByCode: () => downloads, _osmPicker: { selected: [{ cc: "at", alpha3: "AUT", extract: { code: "europe" } }] },
    ensureOnline: async (what) => { asked.push(what); return online; },
    api: async (url, opt) => { if (opt && refuse) throw refuse; if (!opt) return { selected: [{ cc: "at", on_disk: here }] }; calls.push([opt.method, url, JSON.parse(opt.body)]); return {}; },
    toast: (m) => said.push(m), _failMsg: (m) => m, loadOsmPicker: () => {}, _osmPoll: () => {}, confirm: (m) => { said.push(m); return confirmed; }, _osmPickSave: (codes) => { calls.push(["SAVE", codes]); },
  };
  const out = new Function(...Object.keys(env), NAMES.map(extract).join("\n") + "\nreturn { " + NAMES.join(", ") + " };")(...Object.values(env));
  return { ...out, calls, asked, said };
}

const EST = { seconds: 5400, index_seconds: 1800, disk_bytes: 6200, method: "How." };
const ROW = { cc: "at", alpha3: "AUT", extract: { code: "europe" }, on_disk: false, file_bytes: 100, buildings: true, read_after_download: false, read_estimate: EST };
const buttons = (html) => [...html.matchAll(/data-on-click="(\w+)\(/g)].map((m) => m[1]);

(async () => {
  await test("no file here: the one button downloads and reads, with the time and the disk said first", () => {
    const html = build("en")._osmPickLaneCell(ROW);
    assert(buttons(html).join() === "osmDownloadAndRead", html);
    assert(html.includes("Reading time: 1.5 h; disk needed: 6200 B (estimate)."), html);
    assert(html.includes("Not read yet") && html.includes('type="checkbox" checked'), html);
  });

  await test("the file is here: it is read on a press, and the page offers no download", () => {
    assert(buttons(build("en")._osmPickLaneCell({ ...ROW, on_disk: true })).join() === "osmReadStart", "read");
  });

  await test("a country whose size is not known says so instead of a figure", () => {
    const html = build("en")._osmPickLaneCell({ ...ROW, read_estimate: null });
    assert(html.includes("cannot be estimated for this country") && !/disk needed/.test(html), html);
  });

  await test("while it runs there is only Stop, the percentage, and a buildings tick that cannot be moved", () => {
    const html = build("en", { reads: { AUT: { alpha3: "AUT", state: "running", phase: "read", percent: 41.9, kept: 7, what: "read" } } })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(buttons(html).join() === "osmReadStop", html);
    assert(html.includes("Reading 41%") && html.includes('title="7 objects kept so far"') && html.includes("disabled"), html);
  });

  await test("a stopped first read can go on or be removed", () => {
    const lane = { AUT: { alpha3: "AUT", status: "ingesting", unfinished: true, unfinished_bytes: 100, removable: true, percent_read: 50 } };
    const html = build("en", { lane })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(buttons(html).join() === "osmReadStart,osmReadClear" && html.includes("Continue reading") && html.includes("Stopped at 50%"), html);
    assert(html.includes("Reading time: 60 min; disk needed: 3100 B") && html.includes("disabled"), html);   // what is left; the choice stays
    assert(!buttons(build("en", { lane: { AUT: { ...lane.AUT, removable: false } } })._osmPickLaneCell({ ...ROW, on_disk: true })).includes("osmReadClear"), "tracked");
    const other = build("en", { lane })._osmPickLaneCell({ ...ROW, on_disk: true, file_bytes: 101 });
    assert(other.includes("Read from the start") && other.includes("Reading time: 1.5 h"), other);
  });

  await test("a country already read is offered again only when a new read would change something", () => {
    const done = { alpha3: "AUT", status: "complete", extract_bytes: 100, left_out: [], vintage: "2026-12-17", counts: {} };
    const cell = (c, r) => build("en", { lane: { AUT: { ...done, ...c } } })._osmPickLaneCell({ ...ROW, on_disk: true, ...r });
    assert(buttons(cell({}, {})).length === 0, "nothing new");
    assert(buttons(cell({}, { file_bytes: 101 })).join() === "osmReadStart", "another file");
    assert(buttons(cell({}, { buildings: false })).join() === "osmReadStart", "the other choice");
    assert(buttons(cell({ left_out: ["building"] }, { buildings: false })).length === 0, "that choice, read");
    const gone = cell({ missing: 12 }, {});
    assert(buttons(gone).join() === "osmReadStart" && gone.includes("12 objects that were stored with a neighbouring country are no longer there"), gone);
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

  await test("objects that went with another country can be brought back without the file here", () => {
    const lane = { AUT: { alpha3: "AUT", status: "complete", missing: 3, extract_bytes: 100, counts: {} } };
    assert(buttons(build("en", { lane })._osmPickLaneCell(ROW)).join() === "osmDownloadAndRead", "no way to read it again");
  });

  await test("while a daily update runs on it, a country offers nothing and does not read as stopped", () => {
    const lane = { AUT: { alpha3: "AUT", status: "complete", unfinished: true, percent_read: 43, extract_bytes: 100, counts: {} } };
    const html = build("en", { lane, updating: ["AUT"] })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(buttons(html).length === 0 && !html.includes("Stopped"), html);
  });

  await test("a stop that was taken shows as one, and is not offered twice", () => {
    const html = build("en", { reads: { AUT: { alpha3: "AUT", state: "running", phase: "read", stopping: true, what: "read" } } })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(buttons(html).length === 0 && html.includes("Stopping"), html);
  });

  await test("a wish to read does not hide the button once the file is here", () => {
    assert(buttons(build("en")._osmPickLaneCell({ ...ROW, on_disk: true, read_after_download: true })).join() === "osmReadStart", "hidden");
  });

  await test("a file that arrived since the page was drawn is not downloaded, nor asked about, again", async () => {
    const b = build("en", { downloads: { europe: { status: "done" } }, here: true });
    await b.osmDownloadAndRead("at", {});
    assert(b.asked.length === 0 && b.calls.length === 1 && b.calls[0][1].endsWith("/read"), JSON.stringify(b.calls));
    // The file was deleted by hand since: it is asked about and downloaded again.
    const gone = build("en", { downloads: { europe: { status: "done" } } });
    await gone.osmDownloadAndRead("at", {});
    assert(gone.asked.length === 1 && gone.calls[0][1] === "/api/geo/downloads/start", JSON.stringify(gone.calls));
  });

  await test("a read stopped near its end still says the time its search and map take, and a second read claims no disk", () => {
    const at = (c) => build("en", { lane: { AUT: { alpha3: "AUT", unfinished: true, unfinished_bytes: 100, percent_read: 99.6, counts: {}, ...c } } })._osmPickLaneCell({ ...ROW, on_disk: true });
    assert(at({ status: "ingesting" }).includes("Reading time: 30 min;"), at({ status: "ingesting" }));
    const again = at({ status: "complete", unfinished: false, extract_bytes: 7 });
    assert(again.includes("Reading time: 1.5 h (estimate).") && !again.includes("disk needed"), again);
  });

  await test("the jobs are asked for before the rows, so one that ends between the two is not missed", async () => {
    const order = [];
    const load = new Function("window", "$", "api", "_osmLoadReads", "_renderOsmPicker", "loadOsmHistory", "let _osmPicker, _osmLane;\n" + extract("loadOsmPicker") + "\nreturn loadOsmPicker;")(
      {}, () => ({}), async (url) => { order.push(url.split("?")[0]); return {}; }, async () => { order.push("reads"); }, () => order.push("drawn"), () => {});
    await load();
    assert(order.join() === "reads,/api/osm/picker,/api/osm/lane,drawn", order.join());
  });

  await test("a page opened while a download runs, or while a read waits for one, keeps asking", async () => {
    const run = async (downloads, selected) => {
      const seen = { timers: 0, picker: 0 };
      const load = new Function("window", "$", "api", "setInterval", "loadOsmPicker", "_renderOsmList", "_renderOsmPicker", "_renderOsmHistory", "selected",
        "let _osmRegions = [], _osmDownloads = [], _osmListDrawn = false, _osmPollTimer = null; const _osmPicker = { selected };\n"
        + ["_osmDlLive", "_osmReadWaits", "_osmPollStart", "loadOsmMap"].map(extract).join("\n") + "\nreturn loadOsmMap;")(
        {}, (id) => (id === "osm-region-list" ? {} : null), async (url) => (url.endsWith("regions") ? { regions: [] } : { downloads }), () => { seen.timers += 1; return 1; },
        () => { seen.picker += 1; }, () => {}, () => {}, () => {}, selected);
      return { load, seen };
    };
    for (const [downloads, selected, timers, picker] of [
      [[{ code: "europe", status: "downloading" }], [], 1, 0], [[{ code: "europe", status: "done" }], [{ read_after_download: true }], 1, 1],
      [[{ code: "europe", status: "done" }], [{}], 0, 0]]) {
      const { load, seen } = await run(downloads, selected);
      await load();
      assert(seen.timers === timers && seen.picker === picker, JSON.stringify([downloads, selected, seen]));
    }
  });

  await test("the rows are asked for again when one country ends, though another is still read", async () => {
    const src = extract("_osmLoadReads");
    const env = { answers: [{ jobs: [{ alpha3: "AUT", state: "running" }, { alpha3: "DEU", state: "queued" }], updating: ["LUX"] },
      { jobs: [{ alpha3: "AUT", state: "running" }, { alpha3: "DEU", state: "queued" }], updating: ["LUX"] },
      { jobs: [{ alpha3: "AUT", state: "done" }, { alpha3: "DEU", state: "running" }], updating: ["LUX"] },
      { jobs: [{ alpha3: "AUT", state: "done" }, { alpha3: "DEU", state: "running" }], updating: [] }] };
    const load = new Function("api", "setInterval", "clearInterval", "_osmReadTick",
      "let _osmReads = {}, _osmUpdating = [], _osmReadTimer = null;\n" + extract("_osmReadLive") + "\n" + src + "\nreturn _osmLoadReads;")(
      async () => env.answers.shift(), () => 1, () => {}, () => {});
    const got = [await load(), await load(), await load(), await load()];
    assert(got.join() === "false,false,true,true", got.join());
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

  await test("a refusal is said in the reader's language, without the lead of a failure", async () => {
    const why = "There is not enough free disk to read this country. Free some space, then read it.";
    const fr = build("fr", { refuse: Object.assign(new Error(why), { status: 409, detail: why }) });
    await fr.osmReadStart("at", {});
    assert(fr.said[0] === LOCALE("fr")[why] && fr.said[0] !== why, String(fr.said));
    const broken = build("fr", { refuse: Object.assign(new Error("x"), { status: 500, detail: "x" }) });
    await broken.osmReadStart("at", {});
    assert(broken.said[0] === "Reading failed: {error}", String(broken.said));
  });

  await test("a read that waits for other work on the map data says that it waits", () => {
    const b = build("en", { reads: { AUT: { state: "running", phase: "waiting", what: "read" } } });
    assert(b._osmPickLaneCell(ROW).includes("Waiting its turn"), "waiting");
  });

  await test("a country with a read that is not finished leaves the list only after a question", () => {
    const some = { AUT: { alpha3: "AUT", status: "ingesting", unfinished: true } };
    const no = build("en", { lane: some, confirmed: false });
    no.osmPickRemove("at");
    assert(no.said.length === 1 && no.calls.length === 0, "asked, and kept");
    const yes = build("en", { reads: { AUT: { state: "running", what: "read" } } });
    yes.osmPickRemove("at");
    assert(yes.said.length === 1 && yes.calls.length === 1, "asked, and taken off");
    const failed = build("en", { lane: { AUT: { alpha3: "AUT", status: "failed", unfinished: false } }, confirmed: false });
    failed.osmPickRemove("at");
    assert(failed.said.length === 1 && failed.calls.length === 0, "a first read that failed still holds what it read");
    const whole = build("en", { lane: { AUT: { alpha3: "AUT", status: "complete", unfinished: false } } });
    whole.osmPickRemove("at");
    assert(whole.said.length === 0 && whole.calls.length === 1, "nothing to ask");
  });

  console.log(passed + " passed");
})();
