// The signed-evidence review's renderers, run as REAL code (gate row K, brief S05-11 S5).
//
// Open Omniscience - Global Intelligence Platform for Investigative Journalism
// Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
//
// The review is what stands between a click and a file that leaves the machine, so most
// checks are refusals:
//
//   * it says the file is PLAINTEXT, beside the numbers and before the button, not in a hover;
//   * it says what the signature proves and that one key on every bundle links them all;
//   * with no key yet it says one will be created, instead of showing an empty key;
//   * it lists what the file holds, and names the item fields it was given (the wire, not a
//     re-typed list), with the JSON keys shown as code, never translated;
//   * after saving it names the file, the size and the key to hand over, and how to check it
//     offline;
//   * nothing it says scores, ranks or vouches for the articles.
//
// EXTRACTED from the shipped module rather than re-typed.

const assert = require("assert");
const fs = require("fs");
const path = require("path");

const SRC = fs.readFileSync(path.join(__dirname, "..", "src", "static", "app-evidence.js"), "utf-8");

function extract(name) {
  const at = SRC.indexOf("function " + name + "(");
  assert.ok(at !== -1, name + " not found -- was it renamed?");
  let i = SRC.indexOf("(", at), depth = 0;
  for (; i < SRC.length; i++) {
    if (SRC[i] === "(") depth++;
    else if (SRC[i] === ")") { depth--; if (depth === 0) { i++; break; } }
  }
  const open = SRC.indexOf("{", i);
  let d = 0, j = open;
  for (; j < SRC.length; j++) {
    if (SRC[j] === "{") d++;
    else if (SRC[j] === "}") { d--; if (d === 0) { j++; break; } }
  }
  return SRC.slice(at, j);
}

const FNS = ["_evNum", "evVisible", "evidenceLeftOutHtml", "evidenceSaveBody", "_evListChanged", "_evChangedPart", "evidenceMembersHtml", "evidenceDossierHtml", "evidenceReadingHtml", "evidenceFiltersHtml", "evidenceReviewHtml", "evidenceDoneHtml", "evidenceScopeRefusal"];
const src =
  "function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/\"/g, '&quot;'); }\n" +
  ["_EV_COUNT_TIMEOUT", "_EV_READ_TIMEOUT", "_EV_ANOTHER_READ"].map((n) => SRC.match(new RegExp("const " + n + " = \"[^\"]+\";"))[0]).join("\n") + "\n" +
  FNS.map(extract).join("\n") + "\n" +
  "module.exports = {" + FNS.join(", ") + "};";
const R = (() => {
  const m = { exports: {} };
  new Function("module", "exports", src)(m, m.exports);
  return m.exports;
})();

const t = (s) => s;
const tf = (s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]);
const decode = (s) => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, "\"")
  .replace(/&#39;/g, "'").replace(/&amp;/g, "&");
const visible = (html) => decode(String(html).replace(/<[^>]*>/g, " ")).replace(/\s+/g, " ").trim();

const FIELDS = ["id", "url", "canonical_url", "source_id", "title", "published_at", "stored_hash", "content_sha256"];
const PLAN = { bundle_version: "oo-evidence-1", articles: 14, sources: 5, item_fields: FIELDS, text_included: false,
  signer: { exists: true, ed25519_pub: "ab".repeat(32) } };

const SCOPE_Q = { query: "border AND crossing", case_name: "border AND crossing" };
const review = visible(R.evidenceReviewHtml(PLAN, t, tf, SCOPE_Q));
assert.ok(review.includes("Articles: 14") && review.includes("Sources: 5"), review);
assert.ok(review.includes("Plaintext: the file is not encrypted."), review);
assert.ok(review.includes("The articles' text is not in it, only its SHA-256."), review);
assert.ok(review.includes("It is signed with this install's evidence key.") && review.includes("links all of them"), review);
assert.ok(review.includes("id, url, canonical_url, source_id, title, published_at, stored_hash, content_sha256"), review);
assert.ok(review.includes("manifest") && review.includes("signature") && review.includes("public_key"), review);
assert.ok(!review.includes("created on this machine"), "a key that exists is not 'created'");
// the case name is shown as the file will carry it, isolated; an analysis with no label carries none
assert.ok(review.includes("the case name (your search query or the analysis label)"), review);
assert.ok(review.includes("The case name written in the file, readable by anyone who has it: ⁨border AND crossing⁩"), review);
const noName = visible(R.evidenceReviewHtml(PLAN, t, tf, { article_ids: [1, 2], case_name: null }));
assert.ok(noName.includes("No case name is written in the file.") && !noName.includes("The case name written"), noName);
assert.ok(!visible(R.evidenceReviewHtml(PLAN, t, tf)).includes("The case name written"), "no scope: claims no name");
// the file's fourth member is listed
assert.ok(review.includes("algorithm the name of the signature scheme, ed25519"), review);
// the key that WILL sign is shown before saving, so it can be checked
assert.ok(review.includes("The key that will sign: " + "ab".repeat(32)), review);

// no key yet: say one will be made, and that it stays here
const fresh = visible(R.evidenceReviewHtml(Object.assign({}, PLAN, { signer: { exists: false, ed25519_pub: null } }), t, tf));
assert.ok(fresh.includes("no evidence key yet") && fresh.includes("created on this machine when you save"), fresh);
assert.ok(!fresh.includes("It is signed with this install's evidence key."), fresh);
assert.ok(!fresh.includes("The key that will sign"), "no key yet: none is shown");
// a key file is there but unusable: never promise that one is created
const bad = visible(R.evidenceReviewHtml(Object.assign({}, PLAN, { signer: { exists: true, state: "unreadable", ed25519_pub: null } }), t, tf, SCOPE_Q));
assert.ok(bad.includes("cannot be read as an Ed25519 key, so saving will fail"), bad);
assert.ok(!bad.includes("created on this machine") && !bad.includes("It is signed with") && !bad.includes("The key that will sign"), bad);
// digit grouping goes through the app formatter when it is there
const G = (() => { const m = { exports: {} }; new Function("fmtNum", "module", "exports", src)((n) => "#" + n, m, m.exports); return m.exports; })();
assert.ok(visible(G.evidenceReviewHtml(PLAN, t, tf)).includes("Articles: #14 · Sources: #5"));
// no fields on the wire: still a well-formed line, never "undefined"
const bare = visible(R.evidenceReviewHtml({ articles: 1, sources: 1, signer: {} }, t, tf));
assert.ok(!bare.includes("undefined") && !bare.includes("null"), bare);

// the JSON keys are code (never translated); the explanation beside them is text
const members = R.evidenceMembersHtml(PLAN, t, tf);
assert.ok(members.includes("<code>manifest</code>") && members.includes("<code>manifest.items</code>"), members);
assert.strictEqual((members.match(/<li>/g) || []).length, 4);

// caveats are on the page as plain paragraphs, not in a title attribute
const html = R.evidenceReviewHtml(PLAN, t, tf);
assert.strictEqual((html.match(/class="card-caveat"/g) || []).length, 3);
assert.ok(!/title=/.test(html), "the caveats do not hide in a hover");

// after saving
const done = visible(R.evidenceDoneHtml(PLAN, { filename: "evidence-bundle-2026-09-30.json", bytes: 5120, count: 14, pub: "cd".repeat(32) },
  t, tf, (n) => "B(" + n + ")"));
assert.ok(done.includes("Handed to your browser as ⁨evidence-bundle-2026-09-30.json⁩: 14 articles, B(5120). Your browser chooses where it goes and may rename it."), done);
assert.ok(!done.includes("Saved"), "the page cannot know the file was saved");
// a bundle with no item_count falls back to the plan's count, never "undefined"
const noCount = visible(R.evidenceDoneHtml(PLAN, { filename: "f.json", bytes: 1, count: undefined, pub: "cd" }, t, tf, (n) => n));
assert.ok(noCount.includes("f.json⁩: 14 articles") && !noCount.includes("undefined"), noCount);
assert.ok(done.includes("Signing key (Ed25519), to give the recipient some other way:") && done.includes("cd".repeat(32)), done);
assert.ok(done.includes("scripts/verify_evidence.py") && done.includes("What the file holds"), done);
assert.ok(done.indexOf("Handed") < done.indexOf("What the file holds") && done.indexOf("What the file holds") < done.indexOf("Signing key"), done);

// the file name is text, never markup
const hostile = R.evidenceDoneHtml(PLAN, { filename: "<img src=x onerror=1>.json", bytes: 1, count: 1, pub: "<b>k</b>" }, t, tf, (n) => n);
assert.ok(!hostile.includes("<img") && !hostile.includes("<b>k"), hostile);

// nothing vouches for the articles
const all = review + " " + fresh + " " + done;
assert.ok(!/\b(score[sd]?|rating|rank(ed|ing)?|grade[sd]?|credib\w*|trustworth\w*|reliab\w*|verified)\b/i.test(all), all);

// S08-01 S2: a dossier's file says which rails it carries, which it does not, how much of a large
// dossier it holds, and the licence lines that apply, visible (not in a hover); a plain bundle says
// none of it.
const DPLAN = Object.assign({}, PLAN, { articles: 2, dossier: {
  qid: "Q9", label: "Zedport", rails_carried: ["news", "places", "map"], rails_not_carried: ["agenda"],
  articles_total: 7000, articles_in_bundle: 5000, articles_bounded: true,
  attribution: [{ key: "openstreetmap", text: "Map data © OpenStreetMap contributors, ODbL.", because: "table:places" }] } });
const dr = R.evidenceReviewHtml(DPLAN, t, tf, { dossier_qid: "Q9", case_name: "Zedport · Q9" });
const dv = visible(dr);
assert.ok(dv.includes("manifest.dossier the dossier of the item as the page shows it"), dv);
assert.ok(dv.includes("The dossier in the file") && dv.includes("Rails carried: news, places, map"), dv);
assert.ok(dv.includes("Not joined, so not in the file: agenda"), dv);
assert.ok(dv.includes("The dossier counts 7000 articles; the file carries 5000 of them"), dv);
assert.ok(dv.includes("Licences") && dv.includes("Map data © OpenStreetMap contributors, ODbL."), dv);
assert.ok(dv.includes("The dossier part is plaintext too.") && dv.includes("the map objects with their coordinates")
  && dv.includes("Which pages you follow is not in the file."), dv);
assert.ok(dr.includes('title="applies because: table:places"'), "the signal rides the hover");
assert.ok(dv.indexOf("The dossier in the file") < dv.indexOf("Plaintext"), "the dossier part comes before the caveats");
const dnone = visible(R.evidenceReviewHtml(Object.assign({}, DPLAN, { dossier: Object.assign({}, DPLAN.dossier,
  { attribution: [], articles_bounded: false, articles_in_bundle: 7000, rails_not_carried: [] }) }), t, tf));
assert.ok(dnone.includes("No licence line applies to what this file holds.") && !dnone.includes("the file carries"), dnone);
assert.ok(!dnone.includes("Not joined, so not in the file"), dnone);
assert.ok(!review.includes("manifest.dossier") && !review.includes("The dossier in the file"), "a plain bundle names no dossier");
const dhostile = R.evidenceDossierHtml({ dossier: Object.assign({}, DPLAN.dossier, { rails_carried: ["<img src=x>"],
  attribution: [{ text: "<b>x</b>", because: '"><img>' }] }) }, t, tf);
assert.ok(!dhostile.includes("<img") && !dhostile.includes("<b>x"), dhostile);
assert.ok(!/\b(score[sd]?|rating|rank(ed|ing)?|grade[sd]?|credib\w*|trustworth\w*|reliab\w*|verified)\b/i.test(dv), dv);

// Row 1135 (R1078): a scope too large for one file is refused with its exact count, in the reader's words; a list of
// ids is not called a search; a selection the library changed under says so; anything else keeps its own message.
const refusal = (status, detail) => R.evidenceScopeRefusal(Object.assign(new Error("x"), { status, detail }), tf);
const big = refusal(413, { reason: "scope_too_large", kind: "query", matching: 1050000, limit: 100000 });
assert.ok(big.startsWith("This search matches 1050000 articles") && big.includes("at most 100000")
  && big.includes("Nothing was written") && !big.includes("date range"), big);
const listed = refusal(413, { reason: "scope_too_large", kind: "ids", matching: 7, limit: 5 });
assert.ok(listed.startsWith("This selection holds 7 articles") && !listed.includes("search"), listed);
assert.ok(refusal(409, "refused: the library changed while this was being made (x)").startsWith("The library changed"));
assert.strictEqual(refusal(413, { reason: "something_else", matching: 1, limit: 1 }), null);
assert.strictEqual(refusal(500, { reason: "scope_too_large", matching: 1, limit: 1 }), null);
assert.strictEqual(refusal(409, "The evidence signing key cannot be used: x"), null);
// Row 1199: an unusable evidence key, in the reader's words, with the loader's own cause kept after it; only a 409 says it.
const keyLead = "refused: the evidence signing key could not be used, so nothing was signed and no new key was made: ";
const unusable = refusal(409, keyLead + "the file is damaged.");
assert.strictEqual(unusable, "The evidence signing key could not be used, so nothing was signed and no new key was made. The reason: the file is damaged.");
assert.strictEqual(refusal(500, keyLead + "x"), null);
assert.strictEqual(refusal(409, "x " + keyLead + "y"), null, "the lead counts only at the start");
assert.strictEqual(R.evidenceScopeRefusal(null, tf), null);
// Row 1525: the whole read past its limit, and a second read beside a running one, are said through the translator.
const spoken = (status, detail) => R.evidenceScopeRefusal(Object.assign(new Error("x"), { status, detail }), (s) => "<" + s + ">");
const readTooLong = "Reading the library for this file took too long, so nothing was written. Choose fewer articles or narrow the search, and try again.";
const another = "Another evidence file or appendix is being made from your library. Wait for it to finish, then try again. Nothing was written.";
assert.strictEqual(spoken(503, readTooLong), "<" + readTooLong + ">");
assert.strictEqual(spoken(429, another), "<" + another + ">");
assert.strictEqual(spoken(500, readTooLong), null);
assert.strictEqual(spoken(429, "another refusal"), null);
const completeLine = "Every article the search matched is in the file, with the query read as Search reads it; none is left out for relevance. No filter narrowed the search.";
assert.ok(visible(R.evidenceReviewHtml(Object.assign({}, PLAN, { scope_complete: true }), t, tf, null)).includes(completeLine));
assert.ok(!visible(R.evidenceReviewHtml(PLAN, t, tf, null)).includes(completeLine), "an id list makes no such claim");

// Row 1178 (R1097): a listed selection names, before signing, how many listed articles are left out and why; a list
// with none left out says nothing; a list with every article left out, or one the library changed under, is refused
// in the reader's words.
const lo = visible(R.evidenceReviewHtml(Object.assign({}, PLAN, { left_out: { quarantined: 2, source_being_deleted: 1 } }), t, tf, null));
assert.ok(lo.includes("3 of the listed articles are left out and will not be in the file: 2 set aside (quarantined), 1 from a source being deleted. The file records these counts."), lo);
assert.ok(lo.indexOf("Articles: 14") < lo.indexOf("left out") && lo.indexOf("left out") < lo.indexOf("Plaintext"), lo);
assert.strictEqual(R.evidenceLeftOutHtml(Object.assign({}, PLAN, { left_out: { quarantined: 0, source_being_deleted: 0 } }), tf), "");
assert.strictEqual(R.evidenceLeftOutHtml(PLAN, tf), "");
assert.ok(!R.evidenceLeftOutHtml({ left_out: { quarantined: "<b>", source_being_deleted: 1 } }, tf).includes("<b>"));
assert.ok(refusal(422, { reason: "listed_all_left_out", quarantined: 1, source_being_deleted: 0 }).startsWith("Every listed article is set aside"));
const lc = refusal(409, "refused: the library changed while this was being made (a listed article was removed, set aside or brought back), so the file would not hold what the review showed. Nothing was written; try again.");
assert.ok(lc.includes("would not hold what the review showed") && !lc.includes("search"), lc);
// the methods appendix has no review step: a changed list is said as the articles selected
const lcm = R.evidenceScopeRefusal(Object.assign(new Error("x"), { status: 409, detail: "refused: the library changed while this was being made (a listed article was removed, set aside or brought back), so the file would not hold what the review showed. Nothing was written; try again." }), tf, { noReview: true });
assert.ok(lcm.includes("would not hold the articles you selected") && !lcm.includes("review"), lcm);
assert.strictEqual(refusal(422, { reason: "other" }), null);
const DG0 = "b".repeat(64);
// the save of a list sends back what the review showed; a search sends its selection unchanged
const LS = { article_ids: [3, 4], case_name: null };
assert.deepStrictEqual(R.evidenceSaveBody(LS, { articles: 2, left_out: { quarantined: 1, source_being_deleted: 0 } }),
  { article_ids: [3, 4], case_name: null, expected: { articles: 2, left_out: { quarantined: 1, source_being_deleted: 0 } } });
assert.deepStrictEqual(R.evidenceSaveBody(LS, { articles: 2 }).expected.left_out, { quarantined: 0, source_being_deleted: 0 });
// row 1214: a search's save is checked against its review as well (the set Search's reading matched then)
assert.deepStrictEqual(R.evidenceSaveBody(SCOPE_Q, { articles: 14, ids_sha256: DG0 }),
  Object.assign({}, SCOPE_Q, { expected: { articles: 14, left_out: { quarantined: 0, source_being_deleted: 0 }, ids_sha256: DG0 } }));
assert.ok(!("expected" in SCOPE_Q), "the search selection itself is not changed");
assert.strictEqual(R.evidenceSaveBody({ case_name: "x" }, PLAN).expected, undefined, "nothing to scope, nothing added");
// row 1202: the reviewed set's digest rides along when the plan gives one, and a malformed one is not sent
const DG = "a".repeat(64);
assert.strictEqual(R.evidenceSaveBody(LS, { articles: 2, ids_sha256: DG }).expected.ids_sha256, DG);
assert.ok(!("ids_sha256" in R.evidenceSaveBody(LS, { articles: 2, ids_sha256: "<b>" }).expected));
assert.ok(!("ids_sha256" in R.evidenceSaveBody(LS, { articles: 2 }).expected));
// row 1314: so does the digest of how the search was read
assert.strictEqual(R.evidenceSaveBody(SCOPE_Q, { articles: 14, reading_sha256: DG }).expected.reading_sha256, DG);
assert.ok(!("reading_sha256" in R.evidenceSaveBody(SCOPE_Q, { articles: 14, reading_sha256: "<b>" }).expected));
// row 1319: and the dossier's
assert.strictEqual(R.evidenceSaveBody({ dossier_qid: "Q9" }, { articles: 4, dossier_sha256: DG }).expected.dossier_sha256, DG);
assert.ok(!("dossier_sha256" in R.evidenceSaveBody({ dossier_qid: "Q9" }, { articles: 4, dossier_sha256: 7 }).expected));
// the key the review named rides along: its public half, or that none was there yet
assert.strictEqual(R.evidenceSaveBody(LS, { articles: 2, signer: { state: "ok", ed25519_pub: DG } }).expected.signer, DG);
assert.strictEqual(R.evidenceSaveBody(LS, { articles: 2, signer: { state: "none", ed25519_pub: null } }).expected.signer, "none");
assert.strictEqual(R.evidenceSaveBody(LS, { articles: 2, signer: { state: "unreadable", ed25519_pub: null } }).expected.signer, "unreadable");
assert.ok(!("signer" in R.evidenceSaveBody(LS, { articles: 2, signer: { state: "<b>", ed25519_pub: "x" } }).expected));
assert.ok(refusal(409, "refused: the evidence signing key changed since the review, so another key than the one shown would sign. Nothing was written; try again.").startsWith("The evidence signing key changed since the review"));
// row 1321
assert.ok(refusal(422, "refused: the search, the case name or the notes hold a character that cannot be written as text (half of a split emoji or symbol). Nothing was written; retype it and try again.").startsWith("The search, the case name or the notes hold"));
// a dossier's save is checked against its review too
const DS = { dossier_qid: "Q9", lang: "en" };
assert.deepStrictEqual(R.evidenceSaveBody(DS, { articles: 4, left_out: { quarantined: 1, source_being_deleted: 2 } }).expected,
  { articles: 4, left_out: { quarantined: 1, source_being_deleted: 2 } });
assert.ok(!("expected" in LS), "the dialog's own selection is not changed");

console.log("evidence review node test: all checks passed");

// Row 1178: a save refused because the list changed reads the review again, so the next save sends the current
// counts; a save of a closed review touches nothing. Run as real code with a stub page and server.
(async () => {
  // Row 1525: the server makes one review at a time, so a second click on the same selection asks nothing more and the first
  // answer opens the review; another selection is asked when the first answer is in, and only its review is shown.
  const page = () => {
    const sent = [], said = [], waits = [], shown = [], dlg = { open: false, showModal() { this.open = true; shown.push(m.scope()); } };
    const api = (url, opts) => { sent.push(JSON.parse(opts.body)); return new Promise((ok, no) => waits.push([ok, no])); };
    const m = new Function("$", "api", "_evT", "_evTf", "_evPaint", "_evidenceWire", "toast", "_failMsg", "evidenceScopeRefusal",
      "let _evScope = null, _evPlan = null, _evDone = null, _evSeq = 0, _evAsking = null;\nasync " + extract("openEvidenceReview") +
      "\nreturn { open: openEvidenceReview, scope: () => _evScope };")(
      (id) => (id === "evidence-review" ? dlg : null), api, () => t, () => tf, () => {}, () => {}, (x) => said.push(x), (x) => x, () => null);
    return { m, sent, said, waits, shown };
  };
  const tick = () => new Promise((r) => setTimeout(r, 0));
  let q = page();
  const first = q.m.open({ query: "a" });
  await q.m.open({ query: "a" });
  assert.strictEqual(q.sent.length, 1, "the second click asks nothing more");
  q.waits[0][0]({ articles: 1 });
  await first;
  assert.deepStrictEqual([q.shown, q.said], [[{ query: "a" }], []]);
  q = page();
  const left = q.m.open({ query: "a" }), next = q.m.open({ query: "b" }), last = q.m.open({ query: "c" });
  await tick();
  assert.strictEqual(q.sent.length, 1, "asked one after the other");
  q.waits[0][1](new Error("x"));
  await left; await next; await tick();
  assert.deepStrictEqual(q.sent, [{ query: "a" }, { query: "c" }], "a selection left behind is not asked for");
  q.waits[1][0]({ articles: 1 });
  await last;
  assert.deepStrictEqual([q.shown, q.said], [[{ query: "c" }], []], "and its failure is not said");
  q.waits.length = 0;
  const again = q.m.open({ query: "c" });
  await tick();
  assert.strictEqual(q.sent.length, 3, "once answered, the same selection can be asked again");
  q.waits[0][1](new Error("x"));
  await again;
  assert.strictEqual(q.said.length, 1);

  const names = ["_evNum", "_evListChanged", "_evChangedPart", "evidenceScopeRefusal", "evidenceSaveBody", "evidenceSave"];
  const LC = "refused: the library changed while this was being made (a listed article was removed, set aside or brought back), so the file would not hold what the review showed. Nothing was written; try again.";
  const make = (replies) => {
    const els = { "evidence-status": { textContent: "" }, "evidence-save": { disabled: false, hidden: false } };
    const sent = [];
    const env = { painted: 0 };
    const api = async (url, opts) => {
      sent.push([url, JSON.parse(opts.body)]);
      let r = replies.shift();
      if (typeof r === "function") r = await r();
      if (r instanceof Error) throw r;
      return r;
    };
    const body = "let _evScope = null, _evPlan = null, _evSeq = 0;\n" +
      names.map((n) => (n === "evidenceSave" ? "async " : "") + extract(n)).join("\n") +
      "\nfunction esc(s) { return String(s); }\n" +
      "return { save: evidenceSave, set: (s, p) => { _evScope = s; _evPlan = p; }, plan: () => _evPlan, bump: () => { _evSeq++; } };";
    const M = new Function("$", "api", "_evT", "_evTf", "_evPaint", "fmtNum", body)(
      (id) => els[id], api, () => t, () => tf, () => { env.painted++; }, undefined);
    return { M, els, sent, env };
  };
  const err = (status, detail) => Object.assign(new Error("x"), { status, detail });
  const P1 = { articles: 3, left_out: { quarantined: 0, source_being_deleted: 0 } };
  const P2 = { articles: 2, left_out: { quarantined: 1, source_being_deleted: 0 } };
  const L = { article_ids: [1, 2, 3] };

  let k = make([err(409, LC), P2]);
  k.M.set(L, P1);
  await k.M.save();
  assert.deepStrictEqual(k.sent.map((s) => s[0]), ["/api/reports/evidence", "/api/reports/evidence/plan"]);
  assert.deepStrictEqual(k.sent[0][1].expected, P1);
  assert.ok(!("expected" in k.sent[1][1]), "the review is read for the selection itself");
  assert.strictEqual(k.M.plan(), P2);
  assert.ok(k.env.painted === 1 && k.els["evidence-status"].textContent.startsWith("The library changed"), k.els["evidence-status"].textContent);
  assert.ok(!k.els["evidence-save"].disabled && !k.els["evidence-save"].hidden, "the next save can be made");

  k = make([err(409, LC), err(422, { reason: "listed_all_left_out", quarantined: 3, source_being_deleted: 0 })]);
  k.M.set(L, P1);
  await k.M.save();
  assert.ok(k.els["evidence-status"].textContent.startsWith("Every listed article is set aside"), k.els["evidence-status"].textContent);
  assert.strictEqual(k.M.plan(), P1);

  // row 1314: another reading of the search is named as that, and the review is read again so it shows the new one
  k = make([err(409, "refused: how the search is read changed since the review (its NEAR distance, or the forms in other languages it adds), so the file would not say what the review showed. Nothing was written; try again."), P2]);
  k.M.set({ query: "q" }, P1);
  await k.M.save();
  assert.ok(k.els["evidence-status"].textContent.startsWith("How the search is read changed since the review"), k.els["evidence-status"].textContent);
  assert.ok(k.sent.length === 2 && k.M.plan() === P2 && k.env.painted === 1);

  // row 1319: a dossier that changed is named as that, and its review is read again
  k = make([err(409, "refused: the item's dossier changed since the review, so the file would not hold what the review showed. Nothing was written; try again."), P2]);
  k.M.set({ dossier_qid: "Q9" }, P1);
  await k.M.save();
  assert.ok(k.els["evidence-status"].textContent.startsWith("The item's dossier changed since the review"), k.els["evidence-status"].textContent);
  assert.ok(k.sent.length === 2 && k.M.plan() === P2);

  // a search refusal is not re-read
  k = make([err(409, "refused: the library changed while this was being made (an article of the search was removed)")]);
  k.M.set({ query: "q" }, P1);
  await k.M.save();
  assert.strictEqual(k.sent.length, 1);

  // the review is closed while the save is in flight: nothing is re-read, and the button of the review open now is
  // left as it is
  let release;
  const gate = new Promise((r) => { release = r; });
  k = make([() => gate.then(() => err(409, LC))]);
  k.M.set(L, P1);
  const pending = k.M.save();
  k.M.bump();
  k.els["evidence-save"].disabled = true;
  release();
  await pending;
  assert.strictEqual(k.sent.length, 1, "no re-read for a closed review");
  assert.ok(k.els["evidence-save"].disabled && k.els["evidence-status"].textContent === "Writing and signing the bundle…");
  console.log("evidence save refresh node test: all checks passed");
})().catch((e) => { console.error(e); process.exit(1); });

// --- row 1214: the review says how Search read the query ------------------------ //
const unI = (s) => s.replace(/[\u2068\u2069]/g, "");
const rd = (reading) => unI(visible(R.evidenceReadingHtml({ reading }, t, tf)));
assert.strictEqual(R.evidenceReadingHtml({}, t, tf), "", "an id list has no reading to show");
assert.ok(rd({ expand: false }).includes("Other languages are not added, as in Search"));
const wide = rd({ expand: true, expanded_terms: [{ term: "climate", languages: { fr: ["climat"], de: ["klima"] } }],
  not_expanded_several_senses: ["bank"] });
assert.ok(wide.includes("Also searched in other languages, as in Search: climate → de: klima; fr: climat"), wide);
assert.ok(wide.includes("Not widened, because each has several meanings: bank"), wide);
assert.ok(rd({ expand: true, expanded_terms: [] }).includes("forms in other languages added nothing"));
const missed = rd({ expand: true, expanded_terms: [], senses_not_applied: ["bank:Q1"] });
assert.ok(missed.includes("bank: The sense you chose is not one this word belongs to, so it was ignored.") &&
  missed.includes("forms in other languages added nothing"), "a meaning Search ignored is named in the review, as Search names it");
// row 1315: the review states the NEAR distance the file will be signed with, expansion on or off
assert.ok(rd({ expand: true, near: 10, near_in_query: [] }).includes("NEAR distance (words): 10 by default."));
assert.ok(rd({ expand: false, near: 25, near_in_query: [3, 7] }).includes("NEAR distance (words): 25 by default; given in the search: 3, 7."));
assert.ok(!rd({ expand: true, near: "<b>" }).includes("NEAR distance"), "a distance that is not a number is not shown");
assert.ok(rd({ expand: true, near: 10, near_in_query: "junk" }).includes("NEAR distance (words): 10 by default."));
// row 1322: the applied meaning, the limit on added forms and the exact mode are signed, so the review states them
const pinned = rd({ expand: true, forms_per_term: 40, senses: ["bank:Q22687", "a:b:Q2"], expanded_terms: [{ term: "bank", concept: "financial bank", languages: { fr: ["banque"] } }] });
assert.ok(pinned.includes("Read with the meaning you chose: bank (financial bank), a:b (Q2)") && pinned.includes("Forms searched per word, at most: 40."), pinned);
assert.ok(rd({ expand: true, literal_cap: false, forms_per_term: null }).includes("Searching every form of the concept."));
const exactR = rd({ expand: false, exact: true, near: 10, forms_per_term: 40 });
assert.ok(exactR.includes("Accents and letter case must match exactly.") && !exactR.includes("Forms searched per word"), exactR);
assert.ok(!R.evidenceReadingHtml({ reading: { expand: true, senses: ["<img src=x>:<b>"] } }, t, tf).includes("<img"));
const letter = rd({ expand: true, expanded_terms: [], not_expanded_single_letter: ["d"] });
assert.ok(letter.includes("Not widened, because each is a single letter (as in Search): d") &&
  !letter.includes("forms in other languages added nothing"), "a lone letter is named, never hidden behind silence or a false 'no forms'");
// rows 1256/1257: a phrase, a prefix and a NEAR group are never widened, so they are named as searched as typed and
// "added nothing" is never said of them (the audit's NEAR(climate x, 3) case)
const nearQ = rd({ expand: true, expanded_terms: [], not_widened: { phrases: ["sea level"], prefixes: ["climat*"], near_groups: ["climate x"], field_filters: ["author:climate"] } });
assert.ok(nearQ.includes("Searched as typed: \u201csea level\u201d, climat*, NEAR(climate x), author:climate. Search widens a whole word or a whole quoted phrase, never the words inside a phrase, a prefix, a NEAR group or a filter such as author:name.") &&
  !nearQ.includes("forms in other languages added nothing"), nearQ);
assert.ok(rd({ expand: true, expanded_terms: [], not_widened: { phrases: [], prefixes: [], near_groups: [] } }).includes("forms in other languages added nothing"));
assert.ok(rd({ expand: true, expanded_terms: [], not_widened: "junk" }).includes("forms in other languages added nothing"), "a malformed record shows nothing new");
assert.ok(rd({ expand: true, expanded_terms: [], not_widened: { phrases: 5, prefixes: "ab", near_groups: null } }).includes("forms in other languages added nothing"), "a list that is not a list is empty");
const onlySeveral = rd({ expand: true, expanded_terms: [], not_expanded_several_senses: ["bank"] });
assert.ok(onlySeveral.includes("Not widened") && !onlySeveral.includes("forms in other languages added nothing"),
  "a word left as typed for its meanings has forms: the review never says no word has any");
const rtl = R.evidenceReadingHtml({ reading: { expand: true, expanded_terms: [{ term: "x", languages: { ar: ["مناخ"] } }] } }, t, tf);
assert.ok(rtl.includes("\u2068مناخ\u2069"), "a right-to-left form is isolated");
const esc1 = R.evidenceReadingHtml({ reading: { expand: true, expanded_terms: [{ term: "<b>", languages: {} }] } }, t, tf);
assert.ok(!esc1.includes("<b>") && esc1.includes("&lt;b&gt;"), "a term is escaped, never markup");
console.log("evidence_review_node_test row 1214: reading assertions passed");

// Row 1223 (R1091): a search narrowed by filters says the file holds the matches that pass them, names each filter as
// the server applied it, and never says "every article the search matched" alone; an unnamed filter is shown, not dropped.
const FILTERED = Object.assign({}, PLAN, { scope_complete: true, filters: { source: "Le Monde", language: "fr",
  start_date: "2024-01-01", langs: ["fr", "de"], lang_basis: "asserted", source_ids: [3, 7], countries: ["FR"],
  collected_to: "2024-06-30", words_min: 100, sentiments: ["negative"], mentions_from: "2023-01-01", future_key: "x" } });
const fr = visible(R.evidenceReviewHtml(FILTERED, t, tf, null));
assert.ok(fr.includes("Every article the search matched that passes every filter below is in the file") && !fr.includes(completeLine), fr);
for (const want of ["Source: \u2068Le Monde\u2069", "Language: \u2068fr\u2069", "Published between: \u20682024-01-01\u2069 – …",
  "Languages: \u2068fr\u2069, \u2068de\u2069 (asserted by the source only)", "Sources (by id): \u20683\u2069, \u20687\u2069",
  "Countries: \u2068FR\u2069", "Collected between: … – \u20682024-06-30\u2069", "Words: \u2068100\u2069 – …",
  "Sentiment: \u2068negative\u2069", "Mentions a date between: \u20682023-01-01\u2069 – …", "\u2068future_key\u2069: \u2068x\u2069"])
  assert.ok(fr.includes(want), "missing " + JSON.stringify(want) + " in " + fr);
assert.ok(fr.indexOf("passes every filter below") < fr.indexOf("Filters applied:"), fr);
assert.strictEqual(R.evidenceFiltersHtml(PLAN, t, tf), "", "no filters, no line");
for (const [k, said] of [["cited", "Cited sources"], ["wikipedia", "Wikipedia"], ["law", "law"]])   // row 1335
  assert.ok(visible(R.evidenceFiltersHtml({ filters: { provenance: k } }, t, tf)).includes("Show: \u2068" + said + "\u2069"), k);
const escF = R.evidenceFiltersHtml({ filters: { source: "<img src=x>" } }, t, tf);
assert.ok(!escF.includes("<img") && escF.includes("&lt;img"), "a filter value is escaped, never markup");
const qr = refusal(400, { reason: "quarantined_not_exported", error: "x" });
assert.ok(qr && qr.includes("Include quarantined items") && qr.includes("Nothing was written"), qr);
const ALL_BIDI = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069";
const bidi = R.evidenceFiltersHtml({ filters: { source: "abc" + ALL_BIDI + "def", regions: ["x" + ALL_BIDI + "y"],
  ["k" + ALL_BIDI]: "v" + ALL_BIDI } }, t, tf);
const inner = bidi.split("\u2068").slice(1).map((p) => p.split("\u2069")[0]);
assert.ok(inner.length >= 4 && inner.every((p) => !/[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/.test(p)),
  "every directional control in a value or name is shown as an escape, so none can close its isolate or reorder the line");
const SAID = Array.from(ALL_BIDI, (c) => "&lt;U+" + c.charCodeAt(0).toString(16).toUpperCase().padStart(4, "0") + "&gt;").join("");
assert.ok(bidi.includes("\u2068abc" + SAID + "def\u2069") && bidi.includes("\u2068x" + SAID + "y\u2069") && bidi.includes("\u2068k" + SAID + "\u2069: \u2068v" + SAID + "\u2069"), bidi);
console.log("evidence_review_node_test row 1223: filter assertions passed");
// row 1261: an invisible control typed into the query or held by a ring is shown as a visible escape, never as is, so
// it cannot reorder or hide what the review shows nor close the isolate around a word early; joiners are kept
{
  const ctl = rd({ expand: true, expanded_terms: [{ term: "a\u202eb", languages: { fr: ["c\u2069d"] } }],
    not_expanded_several_senses: ["e\u200bf"], not_widened: { phrases: ["g\u200dh", "\u0915\u094d\u200d\u0937"], prefixes: [], near_groups: [] } });
  assert.ok(ctl.includes("a<U+202E>b") && ctl.includes("c<U+2069>d") && ctl.includes("e<U+200B>f"), ctl);
  assert.ok(ctl.includes("\u0915\u094d\u200d\u0937"), "a zero-width joiner shapes letters and is kept");
  assert.ok(ctl.includes("g<U+200D>h"), "straight after ASCII it shapes nothing and is shown");
  assert.ok(!/[\u202a-\u202e\u2066\u2067\u200b]/.test(ctl), "no bidi or zero-width control reaches the review");
  assert.strictEqual(R.evVisible("x\ty\u0007"), "x y<U+0007>");
  assert.strictEqual(R.evVisible(null), "");
}
// row 1261 reads: line breaks read as spaces like the appendix; invisible letters (not controls) are shown too
assert.strictEqual(R.evVisible("a\r\nb\u2028c\u0085d"), "a b c d");
assert.strictEqual(R.evVisible("x\u034fy\u3164z\u2764\ufe0f"), "x<U+034F>y<U+3164>z\u2764\ufe0f");
assert.strictEqual(R.evVisible("a\n"), "a");
// the same rules as methods.py's _shown: hidden data in selectors, reserved and blank code points shown; real uses kept
assert.strictEqual(R.evVisible("a\u{e0100}b\ufe0f\u2800\u2065\u{e0fff}"), "a<U+E0100>b<U+FE0F><U+2800><U+2065><U+E0FFF>");
for (const kept of ["\u845b\u{e0100}\u57ce", "1\ufe0f\u20e3", "\u{1f3f3}\ufe0f\u200d\u{1f308}", "\u0645\u06cc\u200c\u062e"]) assert.strictEqual(R.evVisible(kept), kept);
assert.strictEqual(R.evVisible("\u845b\u{e0100}\u{e0101}"), "\u845b\u{e0100}<U+E0101>");
assert.strictEqual(R.evVisible("a\n\n"), "a ");
// row 1261, third read: drawn signs, real flags and Persian suffixes stay; joiner runs and look-alike escapes do not
const FLAG = "\u{1f3f4}\u{e0067}\u{e0062}\u{e0065}\u{e006e}\u{e0067}\u{e007f}";
for (const kept of ["\u2139\ufe0f x", "\u0642 \u06dd", "#\ufe0f\u20e3", "PDF\u200c\u0647", FLAG + "\u200dx"]) assert.strictEqual(R.evVisible(kept), kept);
assert.strictEqual(R.evVisible("\u0436\u200d\u200cb"), "\u0436\u200d<U+200C>b");
assert.strictEqual(R.evVisible("a.\ufe00 <U+202E>"), "a.<U+FE00> <U+003C>U+202E>");
assert.ok(R.evVisible(FLAG.slice(0, -2)).includes("<U+E0067>"));
