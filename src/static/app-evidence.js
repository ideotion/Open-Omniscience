/* app-evidence.js — the review before a signed evidence bundle is saved, and the message after
   (gate row K of RELEASE_0.5_GATE.md, brief S05-11 S5; R4's shape: what the file holds, listed)

   The "Export signed evidence" buttons (the Search tab's and the analysis window's) used to
   download at once and say "Signed bundle: N item(s)" in a toast that vanished. They now open
   a review first: how many articles and sources, what the file holds, that it is PLAINTEXT
   and what its signature does and does not prove, and which key signs. Saving is one more
   click. Afterwards the same dialog lists what was saved and the key to hand the recipient.

   THE REVIEW IS READ-ONLY. Its numbers come from POST /api/reports/evidence/plan, which
   creates no key, writes nothing and makes no network call: looking costs nothing.

   The renderers are pure (payload, t, tf) -> HTML so tests/evidence_review_node_test.js
   drives them in node; only openEvidenceReview, evidenceSave and _evidenceWire touch the DOM
   or the network (loopback).
*/
    let _evScope = null;      // the selection the dialog was opened on
    let _evPlan = null;       // the plan payload, so a language switch redraws without a fetch
    let _evDone = null;       // {filename, bytes, count, pub} once saved
    let _evWired = false;
    let _evSeq = 0;
    let _evAsking = null;   // row 1525: the review being asked for, {key, done}; the server makes one at a time

    // digit grouping like the rest of the app (fmtNum lives in another module; plain in node)
    function _evNum(n) { return (typeof fmtNum === "function") ? fmtNum(n, 0) : String(n); }

    function _evT() { return (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s); }
    function _evTf() {
      if (window.OOI18N && OOI18N.tf) return OOI18N.tf;
      return (s, vars) => String(s).replace(/\{(\w+)\}/g, (m, k) => (vars && k in vars ? vars[k] : m));
    }

    // What the file holds, one line each: the JSON keys are file structure (shown as code,
    // never translated, like a file name); the words beside them are the explanation.
    function evidenceMembersHtml(plan, t, tf) {
      // the field names are code: a left-to-right run, isolated so an RTL sentence does not
      // reorder them around its own punctuation
      const fields = "\u2066" + (plan.item_fields || []).join(", ") + "\u2069";
      return `<ul class="claim-members">`
        + `<li><code>manifest</code> <span class="muted">${esc(t("the bundle version, when it was made, the case name (your search query or the analysis label), how many articles, and the Merkle root that covers them"))}</span></li>`
        + `<li><code>manifest.items</code> <span class="muted">${esc(tf("one entry per article, with {fields}", {fields}))}</span></li>`
        + `<li><code>signature</code>, <code>public_key</code> <span class="muted">${esc(t("the signature over the manifest and the public key that made it"))}</span></li>`
        + `<li><code>algorithm</code> <span class="muted">${esc(t("the name of the signature scheme, ed25519"))}</span></li>`
        + (plan.dossier ? `<li><code>manifest.dossier</code> <span class="muted">${esc(t("the dossier of the item as the page shows it: how articles join it, every rail with its rows, the rails it does not join, the corpus passport and the licence lines that apply"))}</span></li>` : "")
        + `</ul>`;
    }

    // The dossier part of the file (S08-01 S2): which rails it carries, which it does not, how
    // much of a large dossier the file holds, and the licence lines that apply. Rail names come
    // from the dossier page's own list when it is loaded; in node the code is shown.
    function evidenceDossierHtml(plan, t, tf) {
      const d = plan.dossier;
      if (!d) return "";
      const name = (k) => (typeof _dossierRailName === "function") ? _dossierRailName(k, t) : String(k);
      const list = (keys) => (keys || []).map(name).join(", ");
      let html = `<h4>${esc(t("The dossier in the file"))}</h4>`
        + `<p>${esc(tf("Rails carried: {list}", {list: list(d.rails_carried)}))}</p>`;
      if ((d.rails_not_carried || []).length) {
        html += `<p class="muted">${esc(tf("Not joined, so not in the file: {list}", {list: list(d.rails_not_carried)}))}</p>`;
      }
      if (d.articles_bounded || d.articles_in_bundle < d.articles_total) {
        html += `<p class="card-caveat">${esc(tf("The dossier counts {total} articles; the file carries {n} of them, the most the page holds.", {total: _evNum(d.articles_total), n: _evNum(d.articles_in_bundle)}))}</p>`;
      }
      // The plaintext caveat names what the dossier part reveals (the security read): not only
      // article addresses, but the spellings that matched, places, map coordinates and lane pages.
      html += `<p class="card-caveat">${esc(t("The dossier part is plaintext too. Anyone who has the file can read the item's name, the names and keywords that matched it, its places, the map objects with their coordinates, and the Wikipedia pages this machine holds for it. Which pages you follow is not in the file."))}</p>`;
      const lic = d.attribution || [];
      html += `<div class="vsect">${esc(t("Licences"))}</div>`;
      // Each line is the server's English sentence looked up as a key (the backup panel's rule):
      // a licence line is a caveat about what the reader may do with the data, so it is visible.
      html += lic.length
        ? lic.map((l) => `<div dir="auto" title="${esc(tf("applies because: {signal}", {signal: l.because}))}">${esc(t(l.text))}</div>`).join("")
        : `<p class="muted">${esc(t("No licence line applies to what this file holds."))}</p>`;
      return html;
    }

    // Row 1178 (R1097): listed articles that are set aside (quarantined) or from a source being deleted are never
    // signed; the review says how many and why before anything is written, and the file records the same counts.
    function evidenceLeftOutHtml(plan, tf) {
      const lo = (plan && plan.left_out) || {};
      const q = Number(lo.quarantined) || 0, d = Number(lo.source_being_deleted) || 0;
      if (!(q + d)) return "";
      return `<p class="card-caveat">${esc(tf("{n} of the listed articles are left out and will not be in the file: {q} set aside (quarantined), {d} from a source being deleted. The file records these counts.", {n: _evNum(q + d), q: _evNum(q), d: _evNum(d)}))}</p>`;
    }

    // row 1178: a save of an explicit list or a dossier sends back what the review showed, so the server signs exactly
    // that or refuses; a search sends its selection unchanged (row 1135 checks it as it is read)
    function evidenceSaveBody(scope, plan) {
      const listed = scope && Array.isArray(scope.article_ids) && scope.article_ids.length;
      // row 1214: a search's save is checked against its review too (the set Search's reading matched then)
      if (!scope || !plan || !(listed || scope.dossier_qid || scope.query)) return scope;
      const lo = plan.left_out || {};
      const expected = {articles: Number(plan.articles) || 0,
        left_out: {quarantined: Number(lo.quarantined) || 0, source_being_deleted: Number(lo.source_being_deleted) || 0}};
      // row 1202: the reviewed set itself, so a swap that keeps the counts is refused too
      if (typeof plan.ids_sha256 === "string" && /^[0-9a-f]{64}$/.test(plan.ids_sha256)) expected.ids_sha256 = plan.ids_sha256;
      // row 1314: and how the search was read (NEAR distances, added forms), which is signed too
      if (typeof plan.reading_sha256 === "string" && /^[0-9a-f]{64}$/.test(plan.reading_sha256)) expected.reading_sha256 = plan.reading_sha256;
      // row 1319: and the dossier's own part of the file (its names, totals, places)
      if (typeof plan.dossier_sha256 === "string" && /^[0-9a-f]{64}$/.test(plan.dossier_sha256)) expected.dossier_sha256 = plan.dossier_sha256;
      // row 1332: and the key the review named, or that it said one would be made, or that the file there cannot be used
      const signer = plan.signer || {};
      if (signer.state === "none" || signer.state === "unreadable") expected.signer = signer.state;
      else if (typeof signer.ed25519_pub === "string" && /^[0-9a-f]{64}$/.test(signer.ed25519_pub)) expected.signer = signer.ed25519_pub;
      return Object.assign({}, scope, {expected});
    }

    // row 1261: an invisible character a reader typed or a ring holds (a bidi override or isolate, a zero-width or format
    // character, a control character, a filler) is shown as a visible escape such as <U+202E>, so it can never reorder or
    // hide what the review shows, nor close the isolate around a word early. The rules are methods.py's _shown: a joiner is
    // kept once where it shapes letters or an emoji (after ASCII only a non-joiner before an Arabic-script letter), a variation
    // selector once after a symbol, a digit or an ideograph, a sign that is drawn, and the tag runs of the three real flags.
    // Text that itself reads as an escape has its "<" escaped, so every escape shown is one.
    function evVisible(s) {
      // a line break or tab reads as a space, as the appendix prints it (one final break is dropped, as Python's splitlines does)
      const line = String(s == null ? "" : s).replace(/(?:\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029])$/, "")
        .replace(/\r\n|[\t\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/g, " ")
        .replace(/<(?=U\+[0-9A-F]{4,6}>)/g, "<U+003C>");
      const hidden = /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u2065\u2800\u3164\uffa0\ufff0-\ufff8\u{16fe4}\u{1d159}\u{e0000}-\u{e0fff}]/u;
      const takesSelector = /(?![\x00-\x7f])[\p{S}\p{P}\u2139\u3005-\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u{20000}-\u{3ffff}]|[0-9#*]/u;
      const drawn = /[\u0600-\u0605\u06dd\u070f\u0890\u0891\u08e2\u{110bd}\u{110cd}]/u;
      const flags = ["gbeng", "gbsct", "gbwls"].map((c) => Array.from(c, (x) => String.fromCodePoint(0xe0000 + x.charCodeAt(0))).join("") + "\u{e007f}");
      const chars = Array.from(line), joiner = (c) => c === "\u200c" || c === "\u200d";
      let out = "", before = "";
      for (let i = 0; i < chars.length; i++) {
        const ch = chars[i];
        const flag = ch === "\u{1f3f4}" ? flags.find((f) => chars.slice(i + 1, i + 7).join("") === f) : "";
        if (flag) { out += ch + flag; i += 6; before = "\u{e007f}"; continue; }
        const shown = joiner(ch) ? !joiner(before) && (before > "\x7f" || (ch === "\u200c" && before !== "" && /^[\u0620-\u064a\u066e-\u06d3]/.test(chars[i + 1] || "")))
          : drawn.test(ch) ? true : /[\ufe00-\ufe0f\u{e0100}-\u{e01ef}]/u.test(ch) ? takesSelector.test(before) : !hidden.test(ch);
        out += shown ? ch : "<U+" + ch.codePointAt(0).toString(16).toUpperCase().padStart(4, "0") + ">";
        before = ch;
      }
      return out;
    }

    // Row 1214 (R1101): how the search was read, as Search read it: the forms in other languages each word added (and
    // their languages), a word left as typed because it has several meanings, or expansion off. Text only.
    function evidenceReadingHtml(plan, t, tf) {
      const r = plan && plan.reading;
      if (!r) return "";
      // row 1315: the NEAR distance is signed with the search, so the review states it: the default, then each distance a
      // NEAR group in the search gives for itself
      const near = Number.isInteger(r.near) ? _evNum(r.near) : "";
      const given = (Array.isArray(r.near_in_query) ? r.near_in_query : []).filter(Number.isInteger).map((n) => _evNum(n)).join(", ");
      const facts = [];
      if (near) facts.push(given
        ? tf("NEAR distance (words): {n} by default; given in the search: {list}.", {n: near, list: given})
        : tf("NEAR distance (words): {n} by default.", {n: near}));
      // row 1322: the limit on added forms and the exact mode are signed too
      if (r.expand && Number.isInteger(r.forms_per_term)) facts.push(tf("Forms searched per word, at most: {n}.", {n: _evNum(r.forms_per_term)}));
      else if (r.expand && r.literal_cap === false) facts.push(t("Searching every form of the concept."));
      if (r.exact === true) facts.push(t("Accents and letter case must match exactly."));
      const factLine = facts.length ? `<p class="muted">${esc(facts.join(" "))}</p>` : "";
      if (!r.expand) return `<p class="muted">${esc(t("Other languages are not added, as in Search: only the words as typed are searched."))}</p>` + factLine;
      const terms = (r.expanded_terms || []).map((x) => {
        const langs = x.languages || {};
        // each word isolated (FSI…PDI) so a right-to-left form cannot reorder its neighbours
        const iso = (w) => "\u2068" + evVisible(w) + "\u2069";
        const parts = Object.keys(langs).sort().map((l) => l + ": " + (langs[l] || []).map(iso).join(", "));
        return iso(x.term) + " → " + parts.join("; ");
      });
      const several = r.not_expanded_several_senses || [];
      // row 1256: a phrase, a prefix, a NEAR group and a field filter are never widened (Search widens a whole word or a whole quoted phrase), whatever forms
      // their words have, so they are named as searched as typed and "added nothing" is never said of them
      const nw = (r.not_widened && typeof r.not_widened === "object") ? r.not_widened : {};
      const list = (v) => (Array.isArray(v) ? v : []);
      const unwidened = [].concat(list(nw.phrases).map((x) => "\u201c" + x + "\u201d"), list(nw.prefixes),
        list(nw.near_groups).map((x) => "NEAR(" + x + ")"), list(nw.field_filters)).map((w) => "\u2068" + evVisible(w) + "\u2069");
      // read B: "added nothing" only when no word was left as typed for its several meanings either
      let out = terms.length
        ? `<p class="muted">${esc(tf("Also searched in other languages, as in Search: {terms}", {terms: terms.join(" · ")}))}</p>`
        : (several.length || (r.not_expanded_single_letter || []).length || unwidened.length ? "" : `<p class="muted">${esc(t("The app's list of forms in other languages added nothing to this search."))}</p>`);
      if (unwidened.length) out += `<p class="muted">${esc(tf("Searched as typed: {terms}. Search widens a whole word or a whole quoted phrase, never the words inside a phrase, a prefix, a NEAR group or a filter such as author:name.", {terms: unwidened.join(", ")}))}</p>`;
      if (several.length) out += `<p class="muted">${esc(tf("Not widened, because each has several meanings: {terms}", {terms: several.map((w) => "\u2068" + evVisible(w) + "\u2069").join(", ")}))}</p>`;
      const letters = r.not_expanded_single_letter || [];
      if (letters.length) out += `<p class="muted">${esc(tf("Not widened, because each is a single letter (as in Search): {terms}", {terms: letters.map((w) => "\u2068" + evVisible(w) + "\u2069").join(", ")}))}</p>`;
      // read B: a meaning chosen in Search that the word does not have was ignored there, and the review says so too
      (r.senses_not_applied || []).forEach((pin) => {
        const word = String(pin).replace(/:[^:]*$/, "");
        out += `<p class="muted">${esc("\u2068" + evVisible(word) + "\u2069: " + t("The sense you chose is not one this word belongs to, so it was ignored."))}</p>`;
      });
      // row 1322: a meaning chosen in Search that was applied, by its concept's name where the record holds one
      const chosen = list(r.senses).map((pin) => {
        const m = /^([\s\S]*):([^:]*)$/.exec(String(pin)) || [null, String(pin), ""];
        const hit = (r.expanded_terms || []).find((x) => x && x.term === m[1]);
        return "\u2068" + evVisible(m[1]) + "\u2069 (\u2068" + evVisible((hit && hit.concept) || m[2]) + "\u2069)";
      });
      if (chosen.length) out += `<p class="muted">${esc(tf("Read with the meaning you chose: {terms}", {terms: chosen.join(", ")}))}</p>`;
      return out + factLine;
    }

    // Row 1223 (R1091): the filters that narrowed the search, as the server applied and the manifest records them (its
    // normalised form), each value isolated (FSI…PDI) so a right-to-left value cannot reorder its neighbours. A filter
    // the server states that this list does not name is shown under its own name, never dropped. Text only.
    function evidenceFiltersHtml(plan, t, tf) {
      const SHOWN = ["source", "language", "start_date", "end_date", "langs", "lang_basis", "source_ids",
        "countries", "regions", "collected_from", "collected_to", "words_min", "words_max", "sentiments",
        "mentions_from", "mentions_to", "provenance"];
      const f = plan && plan.filters;
      if (!f || typeof f !== "object") return "";
      // a value's invisible characters are shown as escapes first (row 1261), so it cannot close its isolate early and
      // reorder the rest of the line (security read s1)
      const iso = (w) => "\u2068" + evVisible(w) + "\u2069";
      const list = (v) => (Array.isArray(v) ? v : [v]).map(iso).join(", ");
      const has = (k) => f[k] != null && f[k] !== "";
      const range = (a, b) => (has(a) ? iso(f[a]) : "…") + " – " + (has(b) ? iso(f[b]) : "…");
      const basis = {asserted: t("asserted by the source only"), detected: t("detected by the app only")};
      const parts = [];
      if (has("source")) parts.push(t("Source") + ": " + iso(f.source));
      if (has("language")) parts.push(t("Language") + ": " + iso(f.language));
      if (has("start_date") || has("end_date")) parts.push(t("Published between") + ": " + range("start_date", "end_date"));
      if (has("langs")) parts.push(t("Languages") + ": " + list(f.langs) + (basis[f.lang_basis] ? " (" + basis[f.lang_basis] + ")" : ""));
      if (has("source_ids")) parts.push(t("Sources (by id)") + ": " + list(f.source_ids));
      if (has("countries")) parts.push(t("Countries") + ": " + list(f.countries));
      if (has("regions")) parts.push(t("Regions") + ": " + list(f.regions));
      if (has("collected_from") || has("collected_to")) parts.push(t("Collected between") + ": " + range("collected_from", "collected_to"));
      if (has("words_min") || has("words_max")) parts.push(t("Words") + ": " + range("words_min", "words_max"));
      if (has("sentiments")) parts.push(t("Sentiment") + ": " + list(f.sentiments));
      if (has("mentions_from") || has("mentions_to")) parts.push(t("Mentions a date between") + ": " + range("mentions_from", "mentions_to"));
      // row 1335: the analysis window's "Show" choice, in that control's own words (a kind with no button keeps its name)
      const kinds = {wikipedia: "Wikipedia", web: t("Web articles"), newsletter: t("Newsletters"), statistics: t("Statistics"), cited: t("Cited sources")};
      if (has("provenance")) parts.push(t("Show") + ": " + iso(kinds[f.provenance] || f.provenance));
      Object.keys(f).sort().forEach((k) => { if (!SHOWN.includes(k) && has(k)) parts.push(iso(k) + ": " + list(f[k])); });
      if (!parts.length) return "";
      return `<p class="muted">${esc(tf("Filters applied: {filters}", {filters: parts.join(" · ")}))}</p>`;
    }

    // scope is the selection the file will be written for: the case name it carries is the
    // scope's own, shown as written (an analysis over article ids may carry none)
    function evidenceReviewHtml(plan, t, tf, scope) {
      const signer = plan.signer || {};
      const caseName = scope && scope.case_name;
      const method = t("The file is one signed JSON document: the articles you selected as provenance entries (where each came from and the SHA-256 of its text), bound together by a Merkle root and signed with this install's evidence key, so anyone can check that nothing was changed.");
      return `<p class="claim-method">${esc(method)}</p>`
        + `<p><b>${esc(tf("Articles: {n}", {n: _evNum(plan.articles)}))}</b> · ${esc(tf("Sources: {n}", {n: _evNum(plan.sources)}))}</p>`
        // row 1223 (R1091): a search scope holds every article the query matched that passes the filters Search or the
        // analysis window applied, and the review names them; "every article the search matched" alone only when none did
        + (plan.scope_complete ? `<p class="muted">${esc(plan.filters
          ? t("Every article the search matched that passes every filter below is in the file, with the query read as Search reads it; none is left out for relevance.")
          : t("Every article the search matched is in the file, with the query read as Search reads it; none is left out for relevance. No filter narrowed the search."))}</p>` : "")
        + evidenceFiltersHtml(plan, t, tf)
        + evidenceReadingHtml(plan, t, tf)
        + evidenceLeftOutHtml(plan, tf)
        + `<h4>${esc(t("What the file holds"))}</h4>` + evidenceMembersHtml(plan, t, tf)
        + evidenceDossierHtml(plan, t, tf)
        + `<p class="card-caveat">${esc(t("Plaintext: the file is not encrypted. It lists each article's address, title and date, and anyone who has the file can read them. The articles' text is not in it, only its SHA-256."))}</p>`
        + `<p class="card-caveat">${esc(caseName
          ? tf("The case name written in the file, readable by anyone who has it: {name}", {name: "\u2068" + evVisible(caseName) + "\u2069"})
          : t("No case name is written in the file."))}</p>`
        + `<p class="card-caveat">${esc(signer.state === "unreadable"
          ? t("A key file is already on this machine but cannot be read as an Ed25519 key, so saving will fail. Nothing is replaced for you: move that file aside, or restore the right one.")
          : signer.exists
            ? t("It is signed with this install's evidence key. That proves this install made it, and the same key on every bundle you send links all of them to this install.")
            : t("This install has no evidence key yet. One is created on this machine when you save, and stays here. It proves this install made a bundle, and links every bundle it signs."))}</p>`
        + (signer.exists && signer.ed25519_pub
          ? `<p>${esc(t("The key that will sign:"))} <code class="claim-key">${esc(signer.ed25519_pub)}</code></p>` : "");
    }

    // The message after saving: what was saved, what the file holds, the key to hand over.
    function evidenceDoneHtml(plan, done, t, tf, fmtBytes) {
      return `<p>${esc(tf("Handed to your browser as {file}: {n} articles, {size}. Your browser chooses where it goes and may rename it.", {file: "⁨" + done.filename + "⁩", n: _evNum(done.count != null ? done.count : plan.articles), size: fmtBytes(done.bytes)}))}</p>`
        + `<h4>${esc(t("What the file holds"))}</h4>` + evidenceMembersHtml(plan, t, tf)
        + `<p>${esc(t("Signing key (Ed25519), to give the recipient some other way:"))} <code class="claim-key">${esc(done.pub || "")}</code></p>`
        + `<p class="hint">${esc(t("Anyone can check the file offline with scripts/verify_evidence.py, which needs only the file and the key."))}</p>`;
    }

    function _evPaint() {
      const t = _evT(), tf = _evTf();
      const body = $("evidence-body"), save = $("evidence-save"), close = $("evidence-close");
      if (!body || !_evPlan) return;
      const fmt = (typeof _fmtBytes === "function") ? _fmtBytes : ((n) => String(n));
      body.innerHTML = _evDone ? evidenceDoneHtml(_evPlan, _evDone, t, tf, fmt) : evidenceReviewHtml(_evPlan, t, tf, _evScope);
      if (save) save.hidden = !!_evDone;
      if (close) close.textContent = _evDone ? t("Close") : t("Cancel");
    }

    async function evidenceSave() {
      const t = _evT(), tf = _evTf();
      const status = $("evidence-status"), save = $("evidence-save");
      if (!_evScope || !_evPlan) return;
      const mine = _evSeq;   // the open this save belongs to
      if (save) save.disabled = true;
      if (status) status.textContent = t("Writing and signing the bundle…");
      try {
        const bundle = await api("/api/reports/evidence", {method: "POST", body: JSON.stringify(evidenceSaveBody(_evScope, _evPlan))});
        // closed, or reopened on another selection, while the file was being written: the
        // reader cancelled THIS one, so nothing downloads and nothing claims to be saved
        const dlg = $("evidence-review");
        if (mine !== _evSeq || !dlg || !dlg.open) return;
        const blob = new Blob([JSON.stringify(bundle, null, 2)], {type: "application/json"});
        const day = String((bundle.manifest || {}).generated_at || "").slice(0, 10);
        const filename = "evidence-bundle" + (day ? "-" + day : "") + ".json";
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = filename; a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 0);
        _evDone = {filename, bytes: blob.size, count: (bundle.manifest || {}).item_count, pub: bundle.public_key};
        if (status) status.textContent = "";
        _evPaint();
      } catch (e) {
        if (mine !== _evSeq) return;
        let said = evidenceScopeRefusal(e, _evTf()) || (t("The bundle could not be written:") + " " + ((e && e.message) || String(e)));
        // row 1178: the list changed since the review: read the review again, so it shows what a save would now hold
        // and the next save sends those counts (the stale ones would be refused every time)
        if (_evListChanged(e)) {
          try {
            const plan = await api("/api/reports/evidence/plan", {method: "POST", body: JSON.stringify(_evScope)});
            if (mine !== _evSeq) return;
            _evPlan = plan; _evPaint();
          } catch (e2) {
            if (mine !== _evSeq) return;
            said = evidenceScopeRefusal(e2, _evTf()) || said;   // e.g. every listed article is now left out
          }
        }
        if (status) status.textContent = said;
      } finally {
        // a save of a closed or reopened review never re-enables the button of the one open now
        if (save && mine === _evSeq) save.disabled = false;
      }
    }

    function _evidenceWire() {
      if (_evWired) return;
      _evWired = true;
      const on = (id, fn) => { const el = $(id); if (el) el.addEventListener("click", fn); };
      on("evidence-save", () => evidenceSave());
      on("evidence-close", () => { const d = $("evidence-review"); if (d && d.open) d.close(); });
      // however it closes (Cancel, Esc), a save still in flight no longer belongs to anything
      const dlg = $("evidence-review");
      if (dlg) dlg.addEventListener("close", () => { _evSeq++; });
      document.addEventListener("oo:langchange", () => { const d = $("evidence-review"); if (d && d.open) _evPaint(); });
    }

    function _evListChanged(err) {
      const d = err && err.detail;
      return !!(err && err.status === 409 && typeof d === "string"
        && (d.indexOf("refused: the library changed while this was being made (a listed article") === 0
          || d.indexOf("refused: the library changed since the review") === 0   // row 1214: a search's review
          || _evChangedPart(err)));
    }

    // What else changed since the review: "reading" (row 1314: the search is read another way, a new NEAR default or other
    // added forms), "dossier" (row 1319: the item's names, totals or places), "signer" (another key is there), or "".
    function _evChangedPart(err) {
      const d = err && err.status === 409 && typeof err.detail === "string" ? err.detail : "";
      if (d.indexOf("refused: how the search is read changed since the review") === 0) return "reading";
      if (d.indexOf("refused: the evidence signing key changed since the review") === 0) return "signer";
      return d.indexOf("refused: the item's dossier changed since the review") === 0 ? "dossier" : "";
    }

    // Row 1179: the server's whole refusal when the search's count ran past the statement deadline (evidence_scope.SCOPE_COUNT_TIMEOUT).
    const _EV_COUNT_TIMEOUT = "Counting the articles this search matches took too long, so nothing was written. Narrow the search (more words, or source: for one source) and try again.";

    // Row 1525: and the one when the whole read of the library ran past its limit (signed_read.READ_TIMEOUT).
    const _EV_READ_TIMEOUT = "Reading the library for this file took too long, so nothing was written. Choose fewer articles or narrow the search, and try again.";

    // Row 1525: and the one while another evidence file or appendix is being made (signed_read.ANOTHER_READ).
    const _EV_ANOTHER_READ = "Another evidence file or appendix is being made from your library. Wait for it to finish, then try again. Nothing was written.";

    // Row 1135 (R1078): a search scope too large for one file is refused with its exact count, before anything is
    // read or written. Said in the reader's language; any other failure keeps its own message. ``opts.noReview``: the
    // methods appendix has no review step, so a changed list is said as the articles selected, not what a review showed.
    function evidenceScopeRefusal(err, tf, opts) {
      const d = err && err.detail;
      const part = _evChangedPart(err);
      if (part === "dossier") return tf("The item's dossier changed since the review, so the file would not hold what the review showed. Nothing was written; try again.", {});
      // row 1321
      if (err && err.status === 422 && typeof d === "string" && d.indexOf("refused: the search, the case name or the notes hold") === 0) {
        return tf("The search, the case name or the notes hold a character that cannot be written as text (half of a split emoji or symbol). Nothing was written; retype it and try again.", {});
      }
      if (part === "signer") return tf("The evidence signing key changed since the review, so another key than the one shown would sign. Nothing was written; try again.", {});
      if (part === "reading") return tf("How the search is read changed since the review (its NEAR distance, or the forms in other languages it adds), so the file would not say what the review showed. Nothing was written; try again.", {});
      if (_evListChanged(err)) {
        return (opts && opts.noReview)
          ? tf("The library changed while this was being made, so the file would not hold the articles you selected. Nothing was written; try again.", {})
          : tf("The library changed while this was being made, so the file would not hold what the review showed. Nothing was written; try again.", {});
      }
      // row 1223: a view that includes quarantined items cannot be exported as shown (a file never holds them)
      if (err && err.status === 400 && d && d.reason === "quarantined_not_exported") {
        return tf("An evidence bundle or a methods appendix never holds items set aside as not articles (quarantined), so this view cannot be exported as shown. Turn off \"Include quarantined items\" and try again. Nothing was written.", {});
      }
      if (err && err.status === 422 && d && d.reason === "listed_all_left_out") {
        return tf("Every listed article is set aside (quarantined) or from a source being deleted, so nothing is left to sign. Nothing was written.", {});
      }
      if (err && err.status === 409 && typeof d === "string" && d.indexOf("refused: the library changed") === 0) {
        return tf("The library changed while this was being made, so it would not hold every article the search matched. Nothing was written; try again.", {});
      }
      // Row 1199: an evidence key file that is there but cannot be used (src/api/reporting.py KEY_UNUSABLE). The cause after the
      // lead is the key loader's own sentence and stays as it was written.
      const keyLead = "refused: the evidence signing key could not be used, so nothing was signed and no new key was made: ";
      if (err && err.status === 409 && typeof d === "string" && d.indexOf(keyLead) === 0) {
        return tf("The evidence signing key could not be used, so nothing was signed and no new key was made. The reason: {reason}", {reason: d.slice(keyLead.length)});
      }
      if (err && err.status === 503 && (d === _EV_COUNT_TIMEOUT || d === _EV_READ_TIMEOUT)) return tf(d, {});
      if (err && err.status === 429 && d === _EV_ANOTHER_READ) return tf(d, {});
      if (!err || err.status !== 413 || !d || d.reason !== "scope_too_large") return null;
      const vars = {n: _evNum(d.matching), max: _evNum(d.limit)};
      return d.kind === "ids"
        ? tf("This selection holds {n} articles; one evidence bundle or methods appendix holds at most {max}. Select fewer articles and try again. Nothing was written.", vars)
        : tf("This search matches {n} articles; one evidence bundle or methods appendix holds at most {max}. Narrow the search (more words, or source: for one source) and try again. Nothing was written.", vars);
    }

    // The two "Export signed evidence" buttons land here with their selection (a query, or
    // the analysed article ids). No selection: the same refusal the direct export gave.
    async function openEvidenceReview(sel) {
      const t = _evT();
      if (!sel) { toast(t("Enter a search query to scope the evidence bundle."), "err"); return; }
      _evidenceWire();
      // a second click on the same selection waits for the answer already asked for; another selection is asked next
      const key = JSON.stringify(sel);
      if (_evAsking && _evAsking.key === key && _evAsking.seq === _evSeq) return;
      const seq = ++_evSeq;
      while (_evAsking) {
        await _evAsking.done;
        if (seq !== _evSeq) return;
      }
      let plan, answered;
      _evAsking = {key, seq, done: new Promise((r) => { answered = r; })};
      try {
        try {
          plan = await api("/api/reports/evidence/plan", {method: "POST", body: key});
        } finally {
          _evAsking = null;
          answered();
        }
      } catch (e) {
        if (seq === _evSeq) toast(evidenceScopeRefusal(e, _evTf()) || _failMsg("Evidence export: {error}", e), "err");
        return;
      }
      if (seq !== _evSeq) return;
      _evScope = sel; _evPlan = plan; _evDone = null;
      const status = $("evidence-status"); if (status) status.textContent = "";
      const save = $("evidence-save"); if (save) save.disabled = false;
      _evPaint();
      const d = $("evidence-review");
      if (d && !d.open) d.showModal();
    }

/* --- Check a file (Lane M, R684): two server checks that had no button.

   Evidence & custody tab, one file picker: an evidence bundle (.json) goes to
   POST /api/reports/evidence/verify (Merkle root + Ed25519 signature, and the signer's key
   when the reader pastes it); an image goes to POST /api/verify/image-metadata (format, size,
   EXIF, GPS). Both are loopback: the file is read on this machine, nothing is stored and
   nothing leaves it, so no consent gate applies (#14 gates egress). GPS is shown to the
   reader only.

   The renderers are pure (payload, t, tf) -> HTML; tests/file_check_node_test.js drives them.
*/
    // The server's reasons are English sentences; each known one maps to a translated line.
    // An unknown reason is shown as sent, never dropped.
    function bundleCheckHtml(res, t, tf) {
      const reason = String((res && res.reason) || "");
      if (res && res.verified) {
        const pinned = /pinned trusted key/.test(reason);
        return `<p><b>${esc(t("Bundle verified"))}</b> · ${esc(pinned
          ? t("signature valid, signed by the key you gave")
          : t("signature valid; paste the signer's key to prove who signed it"))}</p>`;
      }
      const known = [
        [/^the file gives the same field twice/, t("The file gives the same field twice, so two programs could read different content in it. It is refused, whatever its signature says.")],  // row 1489
        [/^no manifest/, t("This file is not an evidence bundle (no manifest).")],
        [/untrusted key/, t("Signed by a different key than the one you gave.")],
        [/merkle root mismatch/, t("Changed since signing: an entry was altered, added or removed.")],
        [/^malformed bundle/, t("This file is not in the shape of an evidence bundle.")],
        // row 1178 (before the generic /malformed/ below, which would otherwise take it)
        [/^left_out is malformed/, t("The counts of left-out articles in the file are damaged.")],
        [/malformed/, t("The signature or the key in the file is damaged.")],
        [/signature does not match/, t("The signature does not match: the file was changed, or signed with another key.")],
        // row 1135: the counts a bundle states are checked against what it holds
        [/^item count mismatch/, t("The file states a different number of entries than it holds.")],
        [/^scope is not marked complete/, t("The file does not say it holds every article its search matched.")],
        [/^scope count mismatch/, t("The search's match count in the file differs from the number of articles it holds.")],
      ];
      const hit = known.find(([rx]) => rx.test(reason));
      return `<p><b>${esc(t("Verification failed"))}</b> · ${esc(hit ? hit[1] : reason)}</p>`;
    }

    // [deg, min, sec] + "N"/"S"/"E"/"W" -> signed decimal degrees, or null when unreadable
    function gpsDecimal(dms, ref) {
      if (!Array.isArray(dms) || dms.length !== 3 || dms.some((x) => typeof x !== "number" || !isFinite(x))) return null;
      const v = dms[0] + dms[1] / 60 + dms[2] / 3600;
      return (ref === "S" || ref === "W") ? -v : v;
    }

    function imageCheckHtml(meta, t, tf) {
      // row 1261: a file's own text, with its invisible characters shown; the NUL padding cameras write at the end is dropped
      // (counted back from the end: a pattern would rescan a long run of them that something follows)
      const shown = (v) => {
        const s = String(v == null ? "" : v);
        let n = s.length;
        while (n && s.charCodeAt(n - 1) === 0) n--;
        return evVisible(s.slice(0, n));
      };
      const exif = (meta && meta.exif) || {}, gps = (meta && meta.gps) || {};
      const lines = [];
      lines.push(`<b>${esc(shown(meta.format || "?"))}</b> · ${esc(tf("{w} × {h} px", {w: meta.width, h: meta.height}))}`);
      const taken = shown(exif.DateTimeOriginal) || shown(exif.DateTimeDigitized) || shown(exif.DateTime);
      lines.push(esc(taken ? tf("Date in the file: {d}", {d: taken}) : t("No date in the file.")));
      const cam = [exif.Make, exif.Model].map(shown).filter(Boolean).join(" ").trim();
      if (cam) lines.push(esc(tf("Camera: {c}", {c: cam})));
      if (shown(exif.Software)) lines.push(esc(tf("Software: {s}", {s: shown(exif.Software)})));
      const lat = gpsDecimal(gps.GPSLatitude, gps.GPSLatitudeRef), lon = gpsDecimal(gps.GPSLongitude, gps.GPSLongitudeRef);
      if (lat != null && lon != null) {
        lines.push(esc(tf("Location in the file: {lat}, {lon}", {lat: lat.toFixed(5), lon: lon.toFixed(5)})));
      } else if (Object.keys(gps).length) {
        lines.push(esc(t("Location tags present but unreadable.")));
      }
      if (!meta.has_exif) lines.push(esc(t("No EXIF metadata: platforms often strip it, so this alone proves nothing.")));
      const keys = Object.keys(exif).sort();
      const all = keys.length
        ? `<details><summary>${esc(tf("All tags ({n})", {n: keys.length}))}</summary><table class="mini">`
          + keys.map((k) => `<tr><td><code>${esc(shown(k))}</code></td><td>${esc(shown(typeof exif[k] === "object" ? JSON.stringify(exif[k]) : exif[k]))}</td></tr>`).join("")
          + `</table></details>`
        : "";
      return `<p>${lines.join("<br>")}</p>`
        + `<p class="card-caveat">${esc(t("Metadata can be edited: weigh it, it is not proof. Read here only, nothing stored."))}</p>` + all;
    }

    async function custodyCheckFile(file) {
      const t = _evT(), tf = _evTf();
      const out = $("cust-check-result");
      if (!out || !file) return;
      out.textContent = t("Checking…");
      try {
        // the browser leaves the type empty for some images (HEIC on Linux, RAW): the name decides then
        const isImage = /^image\//.test(file.type || "")
          || (!file.type && /\.(jpe?g|png|gif|webp|tiff?|heic|heif|bmp)$/i.test(file.name || ""));
        if (isImage) {
          const fd = new FormData();
          fd.append("file", file, file.name);
          const r = await fetch("/api/verify/image-metadata", {method: "POST", body: fd});
          const d = await r.json().catch(() => ({}));
          if (!r.ok) {
            const det = d && d.detail;
            throw new Error(Array.isArray(det) ? det.map((x) => (x && x.msg) || String(x)).join("; ") : (det || r.statusText));
          }
          out.innerHTML = imageCheckHtml(d, t, tf);
          return;
        }
        const text = await file.text();
        let bundle;
        try { bundle = JSON.parse(text); } catch (e) { bundle = null; }
        if (!bundle || typeof bundle !== "object") { out.textContent = t("Choose an evidence bundle (.json) or an image."); return; }
        const keyEl = $("cust-check-key");
        // the bundle's key is lowercase hex; a key pasted in capitals is the same key
        const key = keyEl ? keyEl.value.trim().toLowerCase() : "";
        const res = await api("/api/reports/evidence/verify", {method: "POST", body: signedFileBody(text, {trusted_public_key: key || null})});
        out.innerHTML = bundleCheckHtml(res, t, tf);
      } catch (e) {
        out.textContent = t("The file could not be checked:") + " " + ((e && e.message) || String(e));
      }
    }

    (function _custodyCheckWire() {
      if (typeof document === "undefined") return;
      const wire = () => {
        const inp = $("cust-check-file");
        if (!inp || inp.dataset.wired) return;
        inp.dataset.wired = "1";
        const btn = $("cust-check-btn");
        if (btn) btn.addEventListener("click", () => inp.click());
        inp.addEventListener("change", () => { const f = inp.files && inp.files[0]; if (f) custodyCheckFile(f); inp.value = ""; });
      };
      if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wire); else wire();
    })();
