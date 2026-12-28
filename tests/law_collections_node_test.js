// The "Collect a country's laws" panel (row 1367, app-gov-law.js), run as REAL code.
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// What is pinned: no request leaves before the person agreed (list: the one consent popup; collecting: a confirm that names the recurring
// requests, then the popup), each request carries `consent: true`; the two counts stand side by side with no percentage; the caveat that
// the live site was never read shows until a law is held; a title from the publisher's file is text, never markup; a slow answer to an
// older search never draws over a newer one.
//
// The functions are EXTRACTED from the shipped app-gov-law.js; only the network, the DOM and the shared helpers are stubs.

"use strict";
const assert = require("assert");
const APP = require("./app_source.js").appJs();
const from = APP.indexOf("let _lawCollect = null;"), to = APP.indexOf("async function lawSetWatched(");
assert.ok(from !== -1 && to > from, "the collection block moved: find it again");
const src = APP.slice(from, to);
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
const tf = (s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]);
const tick = () => new Promise((r) => setImmediate(r));

function sandbox({ agree = true, online = true, answer = () => ({}) } = {}) {
  const els = {}, log = { asked: [], requests: [], toasts: [] };
  const $ = (id) => (els[id] = els[id] || { id, value: "", innerHTML: "", hidden: true });
  const helpers = {
    $, esc, _govTf: tf, ooFetchModeStopText: () => "MODE CHANGED", window: {}, fmtNum: (n) => String(n), fmtDateTime: (d) => "D(" + String(d).slice(0, 10) + ")",
    ooCountryCell: (v) => "CC(" + esc(v) + ")", ooLabelHtml: (a, b) => a + ": " + b, extLink: (u, l) => `<a href="${esc(u)}">${esc(l)}</a>`,
    ooLiveHtml: (el, f) => { el.innerHTML = f(); }, ooLive: (el, f) => { el.textContent = f(); }, toast: (m) => log.toasts.push(m),
    confirm: (m) => { log.asked.push(["confirm", m]); return agree; }, ensureOnline: async (m) => { log.asked.push(["popup", m]); return online; },
    api: async (url, o) => { if (o && o.method) log.requests.push([url, o.body ? JSON.parse(o.body) : null]); return answer(url, o); },
    showTab() {}, govShowLaw() {},
  };
  const names = Object.keys(helpers);
  const h = new Function(...names, src + "\nreturn { lawCollectHtml, loadLawCollect, lawListHtml, lawListRead, lawCollectStart, lawListSearch, lawListPick, set(v) { _lawCollect = v; } };")(
    ...names.map((n) => helpers[n]));
  return { h, log, els, $ };
}
const BLOCK = {
  key: "de-gii", country: "de", language: "de", publisher: "Gesetze im Internet", host: "www.gesetze-im-internet.de", licence: null, collecting: false,
  scope: "acts", list_read_at: "2026-12-24T12:00:00Z", listed: 6155, held: 0, waiting: 0, picked: 2, per_pass: 25, failures: {},
  kinds: { act: { listed: 1891, held: 0 }, regulation: { listed: 4199, held: 0 } }, no_longer_listed_held: 0,
};
const t = (s) => s;
const CAVEAT = "never on its live site";

(async () => {
  // ---- what is said ----------------------------------------------------------------------------------------------------
  {
    const { h } = sandbox();
    const html = h.lawCollectHtml(BLOCK, t, tf);
    assert.ok(html.includes("0 held of 6155 listed by the publisher on D(2026-12-24)") && !html.includes("%"), html);
    assert.ok(html.includes("acts and codes: 0 held of 1891") && html.includes("Licence not recorded"));
    assert.ok(html.includes(CAVEAT) && html.includes("card-caveat"), "the untested live read is said, in the open");
    assert.ok(html.includes(`<option value="acts" selected>Acts and codes, by their titles (1891)`) && html.includes(`Only the laws I pick below (2)`));
    assert.ok(h.lawCollectHtml({ ...BLOCK, held: 1 }, t, tf).includes(CAVEAT), "a page of the law, tracked by hand, is no reading of the file");
    assert.ok(!h.lawCollectHtml({ ...BLOCK, held: 1, read_from_file: true }, t, tf).includes(CAVEAT), "gone once a law was read");
    const unread = h.lawCollectHtml({ ...BLOCK, list_read_at: null, listed: null, kinds: undefined }, t, tf);
    assert.ok(unread.includes("has not been read here yet") && !unread.includes("Start collecting"), "nobody agrees to an unknown number");
    const failing = h.lawCollectHtml({ ...BLOCK, collecting: true, waiting: 7, failures: { robots: 3 }, paused_until: "2999-01-01T00:00:00Z",
      pause_reason: "<img src=x>", list_error: "<b>x</b>", list_tried_at: "2026-12-25T00:00:00Z", no_longer_listed_held: 4 }, t, tf);
    for (const s of ["7 chosen laws are still to be read, at most 25", "robots.txt <b>3</b>", "Paused until D(2999-01-01)",
      "&lt;img src=x&gt;", "&lt;b&gt;x&lt;/b&gt;", "4 held laws are no longer on the list", "Stop collecting"]) assert.ok(failing.includes(s), s + " in " + failing);
    assert.ok(!/undefined|NaN|null/.test(html + unread + failing));
  }
  // ---- nothing leaves before the person agreed ---------------------------------------------------------------------------
  {
    const { h, log, $ } = sandbox({ online: false });
    await h.lawListRead("de-gii", {});
    assert.deepStrictEqual([log.requests.length, log.asked.length], [0, 1]);
    assert.ok($("law-collect-msg").textContent.includes("you stayed offline"));
  }
  for (const [agree, online, asked, requests] of [[false, true, 1, 0], [true, false, 2, 0], [true, true, 2, 1]]) {
    const { h, log, $ } = sandbox({ agree, online, answer: () => ({ collections: [BLOCK] }) });
    h.set({ collections: [BLOCK] });
    Object.assign($("law-scope-de-gii"), { value: "all", selectedIndex: 0, options: [{ textContent: "Everything listed (6155)" }] });
    await h.lawCollectStart("de-gii", {});
    assert.deepStrictEqual([log.asked.length, log.requests.length], [asked, requests], `agree=${agree} online=${online}`);
    assert.strictEqual(log.asked[0][0], "confirm");
    for (const s of ["www.gesetze-im-internet.de", "every collection pass", "up to 25", "the 6155 you chose", "once a month", "Everything listed (6155)"]) assert.ok(log.asked[0][1].includes(s), s);
    if (requests) assert.deepStrictEqual(log.requests[0], ["/api/law/collections/de-gii/start", { scope: "all", consent: true }]);
  }
  for (const [result, words] of [[{ status: "read", listed: 9, added: 2 }, "9 laws, 2 of them new"], [{ status: "error", offline: true }, "Airplane mode is on"],
    [{ status: "error", offline: true, released: true }, "airplane mode was on"], [{ status: "error", offline: true, fetch_mode_changed: true }, "MODE CHANGED"],
    [{ status: "deferred" }, "asks for a pause"], [{ status: "error", detail: "x" }, "could not be read"]]) {
    const { h, log, $ } = sandbox({ answer: () => ({ collections: [BLOCK], result }) });
    await h.lawListRead("de-gii", {});
    assert.deepStrictEqual(log.requests[0], ["/api/law/collections/de-gii/list", { consent: true }]);
    assert.ok($("law-collect-msg").textContent.includes(words), $("law-collect-msg").textContent);
  }
  {   // a choice not sent yet is still chosen after a redraw (a pick, a language switch)
    const { h, $ } = sandbox();
    $("law-scope-de-gii").value = "picked";
    assert.ok(h.lawCollectHtml(BLOCK, t, tf).includes(`<option value="picked" selected>`));
  }
  {   // the page's own slow report never draws over the answer to Start
    const waiting = [];
    const { h, $ } = sandbox({ answer: (url, o) => (o && o.method ? { collections: [{ ...BLOCK, collecting: true }] } : new Promise((r) => waiting.push(r))) });
    h.set({ collections: [BLOCK] });
    const page = h.loadLawCollect();
    Object.assign($("law-scope-de-gii"), { value: "acts", selectedIndex: 0, options: [{ textContent: "x" }] });
    await h.lawCollectStart("de-gii", {});
    waiting[0]({ collections: [BLOCK] }); await page;
    assert.ok($("law-collect").innerHTML.includes("Stop collecting"), "still collecting on screen");
  }
  // ---- the list search ----------------------------------------------------------------------------------------------------
  const entry = (o) => ({ key: "gg", title: "Grundgesetz", kind: "act", page: "https://www.gesetze-im-internet.de/gg/", picked: false, document_id: null, ...o });
  {
    const { h } = sandbox();
    const html = h.lawListHtml({ lang: "de", total: 60, entries: [entry({ title: "<script>x</script>", key: "a'b\"c" }), entry({ document_id: 5 }),
      entry({ outcome: "not-the-law", asked_at: "2026-12-24T00:00:00Z", detail: "<i>d</i>" }), entry({ unlisted_at: "2026-12-24T00:00:00Z" })] }, t, tf);
    assert.ok(!html.includes("<script") && !html.includes("<i>d") && html.includes(`<bdi lang="de">Grundgesetz</bdi>`), html);
    assert.ok(html.includes("/api/law/documents/5/view") && html.includes("the answer was not the law"));
    assert.strictEqual(html.split("pick this law").length - 1, 2, "a held law and one no longer listed offer no pick");
    assert.ok(html.includes("4 of 60 shown") && html.includes("lawListSearch(true)"));
    assert.ok(h.lawListHtml({ total: 0, entries: [] }, t, tf).includes("names no such law"));
  }
  {
    const waiting = [];
    const { h, $ } = sandbox({ answer: (url) => new Promise((r) => waiting.push([url, r])) });
    h.set({ collections: [BLOCK] });
    $("law-collect-q").value = "old"; const a = h.lawListSearch();
    $("law-collect-q").value = "new"; const b = h.lawListSearch();
    waiting[1][1]({ total: 1, entries: [entry({ title: "NEW" })] }); await b;
    waiting[0][1]({ total: 1, entries: [entry({ title: "OLD" })] }); await a; await tick();
    assert.ok($("law-collect-entries").innerHTML.includes("NEW") && !$("law-collect-entries").innerHTML.includes("OLD"));
    $("law-collect-q").value = "typed, not searched";
    const c = h.lawListSearch(true);
    assert.ok(waiting[2][0].includes("?q=new&"), waiting[2][0]);
    assert.ok(waiting[2][0].endsWith("&limit=50&offset=1"), waiting[2][0]);
    waiting[2][1]({ total: 2, entries: [entry({ key: "x", title: "MORE" })] }); await c;
    assert.ok(/NEW[^]*MORE/.test($("law-collect-entries").innerHTML), "the next page is added to the first");
  }
  console.log("law_collections_node_test.js: OK");
})().catch((e) => { console.error(e); process.exit(1); });
