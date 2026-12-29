/* app-ai-tools.js — qualification, AI backends, custody

   Source candidates and the qualification gates, the AI settings surface (pill,
   backends, vLLM lifecycle, model store), per-article summarize/translate/framing,
   and the chain-of-custody panel.

   PART OF THE UI ENGINE. src/static/app.js was decomposed into ordered modules
   (structural debt S-3; docs/design/APPJS_DECOMPOSITION_2026-08-20.md). They share
   ONE global scope -- there is no module system here, and 394 of these top-level names
   are called by inline on*= handlers, which resolve against the global scope and
   nothing else -- and they load in the order index.html lists them, boot last.

   The split was a pure CONTIGUOUS slice, verified at the split commit by
   concatenating the modules in load order and reproducing the pre-split file byte
   for byte. That check is spent now (these files are edited normally), but the rule
   it rested on still holds: DO NOT reorder a declaration across a module boundary.
   Function declarations would survive it, because they hoist; a const or let would
   not, and the failure is a TDZ error at load rather than anything a reader would
   spot in review. Add new code inside the module it belongs to.
*/
    async function loadCandidates() {
      try {
        const r = await api("/api/sources/candidates?status=candidate&limit=50");
        const panel = $("candidates-panel"), list = $("candidates-list");
        if (!panel || !list) return;
        if (!r.count) { panel.style.display = "none"; return; }
        panel.style.display = "";
        list.innerHTML = "<table><tr><th>Domain</th><th>Channel</th><th>Evidence</th><th>First seen</th><th><span class='sr-only'>Actions</span></th></tr>" +
          r.candidates.map(c => {
            const ev = c.channel === "citation"
              ? `cited by ${esc(c.evidence.distinct_citing_articles)} of your articles` + ooLinkReadingHtml(c.evidence.link_reading, true)
              : `catalog entry for ${ooCountryCell(c.evidence.country)} (you have ${esc(c.evidence.your_sources_there)} there)`;
            return `<tr><td>${esc(c.domain)}</td><td>${esc(c.channel)}</td><td>${ev}</td>` +
              `<td>${esc((c.first_seen || "").slice(0, 10))}</td>` +
              `<td><button class="secondary tiny" data-on-click="candidateAct(${c.id}, 'promote')">Promote (disabled)</button> ` +
              `<button class="ghost tiny" data-on-click="candidateAct(${c.id}, 'dismiss')">Dismiss</button></td></tr>`;
          }).join("") + "</table>";
      } catch (e) { /* candidates are optional surface; stay quiet */ }
    }
    async function candidateAct(id, action) {
      try {
        const r = await api(`/api/sources/candidates/${id}/${action}`, {method: "POST"});
        toast(action === "promote"
          ? _tfn("Promoted {domain} (created disabled — enable it below when ready).", { domain: r.promoted })
          : _tfn("Dismissed {domain}.", { domain: r.dismissed }));
        loadCandidates(); loadManagedSources();
      } catch (e) {
        toast(_failMsg(action === "promote" ? "Promote failed: {error}" : "Dismiss failed: {error}", e), "err");
      }
    }

    // Feed addresses PROPOSED for feed-less sources (row 463, R852). Found offline, on a start
    // page the crawl had already read. Nothing is fetched for a proposal; Accept sets that ONE source's feed address and the next
    // collection reads it like any feed. One click per proposal, never in bulk. The counts are
    // proposals only, kept apart from sources and from discovery candidates (R773).
    function _fpT(s) { return (window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s; }
    async function loadFeedProposals() {
      try {
        const r = await api("/api/sources/feed-proposals?status=proposed&limit=50");
        const panel = $("feed-proposals-panel"), list = $("feed-proposals-list"), cnt = $("feed-proposals-counts");
        if (!panel || !list) return;
        const c = r.counts || {};
        if (!(r.proposals || []).length && !c.accepted && !c.dismissed) { panel.style.display = "none"; return; }
        panel.style.display = "";
        if (cnt) cnt.textContent = _tfn("{proposed} proposed · {accepted} accepted · {dismissed} dismissed",
          { proposed: c.proposed || 0, accepted: c.accepted || 0, dismissed: c.dismissed || 0 });
        if (!(r.proposals || []).length) { list.innerHTML = ""; return; }
        list.innerHTML = "<table><tr><th>" + esc(_fpT("Source")) + "</th><th>" + esc(_fpT("Feed address")) +
          "</th><th>" + esc(_fpT("Where it came from")) + "</th><th><span class='sr-only'>" + esc(_fpT("Actions")) + "</span></th></tr>" +
          r.proposals.map(p => {
            const hostCls = p.other_host ? "card-caveat" : "muted";
            const hostLine = p.other_host
              ? _tfn("on another host than the source's site: {host}. Accepting it means the app will contact this other party when it collects the feed.", { host: p.host })
              : _tfn("host: {host}", { host: p.host });
            return `<tr><td>${esc(p.source_name || p.source_domain || "")}<div class="muted">${esc(p.source_domain || "")}</div></td>` +
              `<td><code>${esc(p.url)}</code><div class="${hostCls}">${esc(hostLine)}</div></td><td>${esc(_fpT("found on a page the crawl already read"))}</td>` +
              `<td><button class="secondary tiny" data-on-click="feedProposalAct(${Number(p.id)}, 'accept')">${esc(_fpT("Accept"))}</button> ` +
              `<button class="ghost tiny" data-on-click="feedProposalAct(${Number(p.id)}, 'dismiss')">${esc(_fpT("Dismiss"))}</button></td></tr>`;
          }).join("") + "</table>";
      } catch (e) { /* proposals are an optional surface; stay quiet */ }
    }
    async function feedProposalAct(id, action) {
      if (action !== "accept" && action !== "dismiss") return;
      try {
        const r = await api(`/api/sources/feed-proposals/${Number(id)}/${action}`, {method: "POST"});
        toast(action === "accept"
          ? _tfn("Feed address set for {name}. Nothing was fetched; it is read when this source is next collected.", { name: r.source_name || r.source_domain || "" })
          : _fpT("Proposal dismissed."));
        loadFeedProposals(); loadManagedSources();
      } catch (e) {
        toast(_failMsg(action === "accept" ? "Accept failed: {error}" : "Dismiss failed: {error}", e), "err");
      }
    }

    // Bulk source QUALIFICATION (2026-07-23 field-feedback S1.2): the manual catch-up
    // for the steady-state ride-along (5 candidates/pass — far too slow to drain a
    // Wikidata-discovery-scale backlog). Networked (each judgment trial-fetches a few
    // articles) -> the one consent popup; cancel lives in the task manager (kind
    // "qualify-sources-bulk"), same grammar as discoverWorld.
    // ---- The quality-gates panel (maintainer amendment 2026-08-03) ------------------
    // Renders ENTIRELY from GET /api/sources/qualification/config. The panel deliberately
    // holds no copy of the criteria or the bounds: a threshold described in two places
    // drifts, and then the UI explains a gate the engine no longer applies.
    //
    // Units and the hover explanation are NOT built here either. Invariant #17 already
    // marks any element carrying a translated `title` and opens the ONE shared #oo-tip
    // bubble on hover, keyboard focus or touch long-press. So each row just carries a
    // title; the shipped convention does the rest.
    let _qualCfg = null;

    function _qualShare(row) {
      // A share must never be printed as a bare 0.5 (the units principle). The unit string
      // already says "share ... (0-1)", so this adds the reading in percent beside it.
      const v = Number(row.value);
      return (row.unit || "").includes("(0–1)") && v >= 0 && v <= 1
        ? `${v} (${Math.round(v * 100)}% )`.replace(" )", ")")
        : String(row.value);
    }

    function _qualTunableHtml(row) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      // The hover carries the long form (impact + why the bound is where it is); the
      // visible surface keeps the value, the unit and the range present. Every sentence
      // the backend declares here is a key in all twelve locales: the panel renders the
      // engine's own vocabulary so it cannot drift, and t() is what stops it rendering
      // that vocabulary in English under every language (click-through, batch B12).
      const why = [row.impact, row.floor_reason].filter(Boolean).map((x) => t(x)).join(" — ");
      return `<div class="row" style="gap:8px;align-items:baseline;flex-wrap:wrap;margin:4px 0">
        <span title="${esc(why)}"><b>${esc(t(row.label))}</b></span>
        <span>${esc(_qualShare(row))}</span>
        <span class="muted">${esc(row.unit ? t(row.unit) : "")}</span>
        <span class="hint" title="${esc(t("The safe range. Outside it the value is corrected AND reported — never silently."))}">${t("safe range")} ${ooLtrIsolate(row.lo + "–" + row.hi)}</span>
      </div>`;
    }

    async function loadQualificationGates() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const host = $("qual-gates"), state = $("qual-state"), crit = $("qual-criteria");
      if (!host) return;
      try {
        const cfg = await api("/api/sources/qualification/config");
        _qualCfg = cfg;
        const c = cfg.counts || {};
        const cl = cfg.counts_labels || {};
        // Q1114 = a: the HEADLINE (`enabled AND qualified`) leads, because it is the one
        // number that answers "what is this app collecting from", and the verdict tallies
        // below it answer a different question. Each figure carries its own predicate in
        // the hover (invariant #17's one bubble), so a reader who notices the gap between
        // "collecting" and "qualified" can find out why instead of guessing at a
        // contradiction -- the gap is ordinary since judging began enabling sources.
        // "How many could the current floor actually disqualify" is worth more than any
        // control on the page: on the field corpus that number is zero.
        //
        // Keyed FRAMES, label before count: "4 qualifié" read as a singular after a plural
        // count in French, and an adjective after a number cannot agree with it in a
        // language that inflects when the app has no plural rules. A label ("qualifiées :
        // 4") names the category and needs none -- the house label:value shape. The
        // colons are the locale's own, inside the frame.
        const _n = (k) => `<b title="${esc(t(cl[k] || ""))}">${c[k] || 0}</b>`;
        state.innerHTML = _qualTfHtml("Collecting now: {n}", {n: _n("collecting")})
          + " · " + _qualTfHtml(
            "Judged so far — qualified: {qualified} · disqualified: {disqualified} · not yet judged: {unqualified}",
            {qualified: _n("qualified"), disqualified: _n("disqualified"), unqualified: _n("unqualified")});

        const en = $("qual-enabled");
        const perPass = (cfg.gates || []).flatMap(g => g.tunables || [])
          .find(r => r.key === "qualification_per_pass");
        if (en) en.checked = !!(perPass && Number(perPass.value) > 0);
        const hint = $("qual-enabled-hint");
        if (hint) {
          hint.textContent = (perPass && Number(perPass.value) > 0)
            ? `${perPass.value} ${t("sources per collection pass")}`
            : t("off — candidates stay unjudged; nothing is deleted and no verdict changes");
        }

        // B6 (2026-09-15): there are now TWO criteria that can disqualify, each with its
        // OWN absolute floor -- and one of them has none. So the floor is rendered PER
        // CRITERION rather than as a single number beside the list, and a criterion with no
        // floor says why instead of showing a blank where the other shows 0.5.
        //
        // Every sentence here is the engine's vocabulary and a key in all twelve locales
        // (click-through B14, Z5): the criterion's NAME (its id stays in the hover, where
        // a log line can be matched to it), its description, and the floor note sentence
        // by sentence. The floor's colon is the locale's (ooLabelText): "seuil absolu:
        // 0.5" lacked the French space.
        const floorBits = (x) => {
          if (!x.can_disqualify) return "";
          const val = (x.absolute_floor === null || x.absolute_floor === undefined)
            ? t("no absolute floor")
            : ooLabelText(t("absolute floor"), x.absolute_floor);
          const note = (x.absolute_floor_note_parts || (x.absolute_floor_note ? [x.absolute_floor_note] : []))
            .map((s) => t(s)).join(" ");
          return ` <span class="muted" title="${esc(note)}">· ${esc(val)}</span>`;
        };
        const floor = cfg.pathology_floor_status || {};
        // Q1107 = a: the floor is kept AND said to be unreachable, VISIBLY -- a number an
        // operator reads as a live threshold when it has never fired is the kind of quiet
        // overstatement the caveats rule exists for, so it is not behind a hover.
        const floorLine = (floor.reachable_in_the_field === false)
          ? `<div class="card-caveat" style="margin-top:8px" title="${esc(t(floor.measured || ""))}">`
            + esc(t(floor.label || "")) + `</div>`
          : "";
        crit.innerHTML = `<h3 style="margin:0 0 6px">${t("What the source gate looks at")}</h3>` +
          (cfg.criteria || []).map(x => `<div style="margin:6px 0">
            <span title="${esc(ooLabelText(x.name, t(x.desc || "")))}"><b>${esc(x.label ? t(x.label) : x.name)}</b></span>
            ${x.can_disqualify
              ? `<span class="warn" title="${esc(t("A criterion that can disqualify a source — it is an extraction-failure signature, not a judgement about what the source publishes. The others are style-ambiguous, so they can never exceed a watch flag; that cap is deliberate and is not adjustable."))}">${t("can disqualify")}</span>`
              // R844: link density only adds to another signature, never disqualifies alone
              : x.corroborates_only
                ? `<span class="muted" title="${esc(t("A corroborating signal: beside the furniture-repetition signature it marks a source failing, but on its own it is only a watch flag and can never disqualify a source."))}">${t("corroborates only")}</span>`
                : `<span class="muted">${t("watch only")}</span>`}${floorBits(x)}
          </div>`).join("") + floorLine;

        host.innerHTML = (cfg.gates || []).map(g => `<div class="panel" style="margin:10px 0">
          <h3 style="margin:0">${esc(t(g.question))}</h3>
          <p class="hint" style="margin:4px 0">${esc(t(g.note))} <span class="muted">${esc(_qualTf("Verdict: {verdict}", {verdict: t(g.verdict)}))}</span></p>
          ${(g.tunables || []).map(_qualTunableHtml).join("")}
        </div>`).join("");

        const scope = cfg.scope || {};
        const sh = $("qual-scope-shipped");
        if (sh) sh.checked = !!scope.scrape_app_provided_only;
        // A setting an operator had TURNED ON and that a ruling has since removed is
        // named, once, where that setting used to be. Silently narrower collection with
        // no explanation is the failure this exists to prevent.
        const ret = $("qual-scope-retired");
        if (ret) {
          const lines = scope.retired || [];
          ret.hidden = !lines.length;
          ret.textContent = lines.map((s) => t(s)).join(" ");
        }
        _qualScopeCount();
        loadAdmissionAudit();
        loadOverlayEditor();
      } catch (e) {
        state.textContent = _apiErrorMessage(e);
      }
    }

    // The live count for the current 2x2, so the toggles are concrete without a paragraph
    // of explanation. Loopback only.
    async function _qualScopeCount() {
      const tf = _qualTf;
      const out = $("qual-scope-count");
      if (!out) return;
      try {
        // `matched` is this endpoint's own name for "sources the current selection picks";
        // it runs select_sources, so it already reflects both scope toggles.
        const r = await api("/api/scheduler/targets");
        const n = r && r.matched;
        // ONE KEYABLE FRAME, not four fragments welded to two numbers. The old form
        // concatenated a lead-in phrase, n, the word for sources, an open parenthesis,
        // the word "of", and total -- an order no locale can change, and whose first and
        // third pieces carried no key at all. A Chromium walk in fr is what showed it,
        // because both i18n ratchets were green over it. `tf()` translates the FRAME and
        // interpolates the DATA afterwards.
        //
        // The old fragments are DESCRIBED above rather than pasted, and that is not
        // squeamishness: --audit-chrome scans raw source, so a quoted literal inside a
        // comment counts as an untranslatable UI string exactly as a live one does. The
        // first draft of this comment pasted the broken form verbatim, which added a
        // phantom entry to the count and sent five translators hunting for a surface
        // that does not exist.
        out.textContent = (n === undefined || n === null)
          ? "" : tf("This will scrape {n} sources (of {total} enabled).",
                    {n: n, total: r.total_enabled});
      } catch (e) { out.textContent = ""; }
    }

    async function qualSaveToggle(el) {
      // Off is 0; on restores the last non-zero value, defaulting to the shipped 5.
      const per = el.checked ? (_qualLastPerPass || 5) : 0;
      if (el.checked === false) {
        const rows = (_qualCfg && _qualCfg.gates || []).flatMap(g => g.tunables || []);
        const cur = rows.find(r => r.key === "qualification_per_pass");
        if (cur && Number(cur.value) > 0) _qualLastPerPass = Number(cur.value);
      }
      await _qualPut({qualification_per_pass: per});
    }
    let _qualLastPerPass = 5;

    async function qualSaveScope() {
      await _qualPut({
        scrape_app_provided_only: !!($("qual-scope-shipped") || {}).checked,
      });
    }

    // `OOI18N.tf` with an interpolating FALLBACK, mirroring `_govTf`. The identity
    // fallback this replaces (`((x) => x)`) returns the template unchanged, so a surface
    // rendered before i18n loads shows the reader a literal `{n}` -- a broken frame, which
    // is the one thing the composite-string discipline exists to prevent.
    // R845: "{n} sources with not enough data yet", saying how many of them have no dated article at all.
    function _qualNotEnough(nRaw, undatedRaw) {
      const n = Number(nRaw) || 0, m = Number(undatedRaw) || 0;
      if (n === 1) {
        return m > 0 ? _qualTf("{n} source with not enough data yet (it has no dated articles)", {n: fmtNum(n, 0)})
          : _qualTf("{n} source with not enough data yet", {n: fmtNum(n, 0)});
      }
      return m > 0
        ? _qualTf("{n} sources with not enough data yet ({m} of them have no dated articles)", {n: fmtNum(n, 0), m: fmtNum(m, 0)})
        : _qualTf("{n} sources with not enough data yet", {n: fmtNum(n, 0)});
    }
    function _qualTf(str, vars) {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf(str, vars)
        : String(str).replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m);
    }

    // `_qualTf` for a frame whose slots are MARKUP (a count carrying its own hover): the
    // frame is translated with a private-use marker in each slot, escaped as text, and
    // only then are the markers replaced by the markup -- so the words stay one key the
    // locale can reorder, and nothing a translation holds is ever read as HTML.
    function _qualTfHtml(str, html) {
      const keys = Object.keys(html || {});
      const marks = {};
      keys.forEach((k, i) => { marks[k] = "\uE000" + i + "\uE001"; });
      let out = esc(_qualTf(str, marks));
      keys.forEach((k, i) => { out = out.split("\uE000" + i + "\uE001").join(html[k]); });
      return out;
    }

    // THE ADMISSION AUDIT (ruling Q1101). Judging now enables a source by itself, so this
    // is the surface that makes each such decision visible and reversible. Loopback only
    // -- it reads this machine's own record and writes two columns of it, so there is no
    // egress and therefore no consent gate.
    function _admissionRow(e) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      // A label:value shape, never a sentence with the count inside it -- an interpolated
      // sentence cannot conjugate and cannot be keyed.
      const was = (e.prior_enabled === null || e.prior_enabled === undefined)
        ? t("never set")
        : (e.prior_enabled ? t("on") : t("off"));
      // Both stamps go through the app's shared date formatter (app language, the
      // reader's zone, one precision on every row) and are kept whole: printed raw, an
      // undo showed microseconds beside rows read to the second, and the ISO token broke
      // after its hyphen at 1440 px (click-through S8). The exact UTC stamp the server
      // sent stays in the hover. Raw only where the formatter is absent.
      const stamp = (iso) => {
        const shown = (typeof fmtDateTime === "function" && fmtDateTime(iso)) || String(iso);
        return `<span class="qual-when" style="white-space:nowrap" title="${esc(iso)}">⁨${esc(shown)}⁩</span>`;
      };
      const when = e.occurred_at ? stamp(e.occurred_at) : "";
      // A CONTROL THAT RENDERS CLAIMS ITS CAPABILITY. The endpoint refuses an undo whose
      // admission is no longer the decision in effect -- a later admission, or a later
      // verdict that replaced this one -- so drawing the button there would be the surface
      // lying twice: once by offering it, once in a refusal written for another entry
      // point. The server decides (`reversible`) and names the reason as a TOKEN, which is
      // keyed here rather than passed through, because a reason is prose for a reader.
      const blocked = {
        "already-undone": t("Already undone"),
        "later-admission-in-effect": t("A later admission of this source is in effect"),
        "later-verdict-in-effect": t("A later verdict replaced this one"),
        "source-no-longer-exists": t("This source no longer exists"),
      };
      const undone = e.undone
        ? `<span class="muted">${t("Undone")}${e.undone_at
            ? ` ${stamp(e.undone_at)}` : ""}</span>`
        : (e.reversible === false
          ? `<span class="muted">${esc(blocked[e.blocked_by] || t("Cannot be undone"))}</span>`
          : `<button class="secondary" data-undo="${esc(String(e.id))}">${t("Undo")}</button>`);
      // The three statuses are a CLOSED app vocabulary, not data, and the app already
      // keys `qualified`/`disqualified` -- so they go through t() like every other
      // vocabulary word. A Chromium walk in ar is what caught this: the raw English token
      // rendered inside an otherwise fully-translated line, which no source test and no
      // i18n gate can see (the value sits inside a composed node the DOM walker cannot
      // match). The DOMAIN beside it is data and stays untranslated, deliberately.
      const wasStatus = e.prior_status ? t(e.prior_status) : t("never judged");
      // TWO COLUMNS THAT WRAP, never one crushed column (click-through re-walk S-1/S-2).
      // The info column has a real BASIS, so when the action does not fit beside it the
      // row wraps and the action drops onto its own line. The S8 form (`flex:0 0 auto` on
      // the action, basis 0 on the info) could never wrap: at 375 px it squeezed the info
      // column to 46 px, printed the domain one word per line and pushed the nowrap stamp
      // 154 px out of its own column. The action may shrink, so "Undone" and its stamp can
      // break apart on a narrow screen; only the stamp itself stays whole.
      // THE FLOOR IS THE STAMP ITSELF, not a guessed width. A basis alone was a guess: 16em
      // (192 px at this 12 px size) is narrower than the stamp in en/es/pt/id, and 18em is
      // still narrower than it in JetBrains Mono (223 px in pt/es) -- the Terminal theme's
      // own face -- so between ~470 and ~640 px, where the row does not wrap and the info
      // column sits at its basis, the stamp spilled out of it (review of the fix). So
      // `min-width:auto` restores the flex item's own minimum (its min-content, which the
      // nowrap stamp sets) over `.row > div`'s 140px (0 on a phone), and the row wraps
      // before the stamp can leave its column in any language or face. The DOMAIN may
      // break anywhere, so a long one never becomes that minimum instead and pushes the
      // column past a phone's row; the 18em basis gives an ordinary domain room to stay
      // on one line.
      return `<div class="row" style="gap:10px;align-items:center;justify-content:space-between;padding:4px 0">
        <div style="flex:1 1 18em;min-width:auto">
          <strong style="overflow-wrap:anywhere">${esc(e.domain || e.name || "")}</strong>
          <span class="muted"> · ${ooLabelHtml(esc(t("Collection was")), esc(was))}`
        + ` · ${ooLabelHtml(esc(t("Status was")), esc(wasStatus))}`
        + ` · ${when}</span>
        </div>
        <div style="flex:0 1 auto">${undone}</div>
      </div>`;
    }

    async function loadAdmissionAudit() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = _qualTf;
      const host = $("qual-admission");
      if (!host) return;
      try {
        const d = await api("/api/sources/admission/audit?limit=25");
        const evs = d.events || [];
        if (!evs.length) {
          // An honest empty state, never a zeroed panel: no admissions yet and "we could
          // not read them" are different facts, and a failed read lands in catch below.
          host.textContent = t("Judging has not admitted any source on its own yet.");
          return;
        }
        // The exact total, never the length of the list -- the list is capped and the
        // count is not.
        const shown = tf("Showing {shown} of {total} admissions", {shown: evs.length, total: d.total});
        const undoneNote = d.undone_total
          ? ` · ${tf("{n} undone", {n: d.undone_total})}` : "";
        // The GAP, published as a gap: sources collection reaches that this audit has no
        // record of admitting (the shipped catalogue, an inherited stamp, a restore).
        // Drawn only when there IS one -- a caveat may claim only what the data exhibits.
        // The count is a SENTENCE, full stop inside the frame (the locale's own), because
        // the note follows it on the same line: without one the two read as one run-on
        // clause in every language (re-walk S-9). A full-width stop is its own spacing, so
        // no Latin space follows it (zh / ja read "。 此处" as a typo).
        const gapLine = tf("{n} of {total} collecting sources are not accounted for here.",
                           {n: d.unaccounted, total: d.collecting});
        const gap = (d.unaccounted > 0)
          ? `<div class="card-caveat" style="margin-top:8px">`
            + esc(gapLine) + (/[。！？]$/.test(gapLine) ? "" : " ")
            + `${esc(t(d.coverage_note || ""))}</div>`
          : "";
        host.innerHTML = `<div class="muted" style="margin-bottom:6px">${esc(shown)}${esc(undoneNote)}</div>`
          + evs.map(_admissionRow).join("")
          + `<div class="card-caveat" style="margin-top:8px">${esc(t(d.caveat || ""))}</div>`
          + gap;
        host.querySelectorAll("button[data-undo]").forEach((b) => {
          b.addEventListener("click", () => undoAdmission(b.getAttribute("data-undo"), b));
        });
      } catch (e) {
        host.textContent = _apiErrorMessage(e);
      }
    }

    async function undoAdmission(id, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (btn) btn.disabled = true;
      try {
        const r = await api(`/api/sources/admission/${encodeURIComponent(id)}/undo`, {method: "POST"});
        toast(t("Admission undone."), "ok");
        // The WHOLE panel, not the audit and the scope line alone: an undo changes the
        // "Collecting now" headline and the verdict tallies too, and refreshing only two
        // of the three left the headline contradicting the scope sentence right under
        // it until a reload (click-through S2). loadQualificationGates repaints the
        // headline and re-runs the scope count, the audit and the overlay editor --
        // the same refresh adopt and revert already use -- and _qualRefresh adds the
        // backlog line, which has its own loader (re-walk S-3).
        _qualRefresh();
      } catch (e) {
        toast(_apiErrorMessage(e), "err");
        if (btn) btn.disabled = false;
      }
    }

    // EVERY WRITE ON THIS PANEL REFRESHES BOTH OF ITS LOADERS. loadQualificationGates
    // repaints the headline, the scope line, the audit and the overlay editor; the
    // "Catch up the backlog" line has a loader of its own, and an undo, an adopt or a
    // revert that ran only the first left "5 candidates awaiting qualification" under a
    // headline that already said 6 until a reload (re-walk S-3, the class of F1). The
    // section opener and the language switch already call both; the writes call this.
    function _qualRefresh() {
      loadQualificationGates();
      if (typeof loadQualifyBulk === "function") loadQualifyBulk();
      if (typeof loadQualQueue === "function") loadQualQueue();
    }

    // THE QUALIFICATION QUEUE (R94, 2026-09-29: «a queue, not a calendar»). Rendered from
    // GET /api/sources/qualification/queue, which reads the SAME selectors the pass calls,
    // so this cannot describe an order the pass does not follow. Counts and domains only;
    // the one date is when the next qualified source JOINS the line, never a judging ETA.
    // R773 (2) and (4), row 249: whether world discovery is waiting for the line above, by the
    // numbers the ride-along itself reads, and how fast the line has actually moved. The
    // estimate is the MEASURED pace only: no first check in the window means no date, said so.
    function _qualDiscoveryRows(dg, pc, n, t, tf) {
      if (!dg || dg.backlog === undefined) return "";   // an older server: say nothing rather than guess
      const out = [];
      const state = !dg.ride_along_on
        ? t("Switched off in the scheduler settings.")
        : dg.paused
          ? tf("Paused: {n} found sites have not been checked yet, at or above the bound of {bound}. It resumes by itself once fewer wait.",
               {n: n(dg.backlog), bound: n(dg.bound)})
          : (Number(dg.bound) > 0
            ? tf("Running: {n} found sites have not been checked yet; it pauses at {bound}.", {n: n(dg.backlog), bound: n(dg.bound)})
            : t("Running, with no bound on the sources waiting."));
      out.push(`<div>` + ooLabelHtml(esc(t("World discovery")), esc(state)) + `</div>`);
      const held = dg.held_countries || [];
      if (dg.ride_along_on && held.length) {
        // Country CODES with the name in the hover (Q302, ooCountryCell); the count is its own waiting line.
        const shown = held.slice(0, 20).map((h) => `${ooCountryCell(h.country)} (${n(h.unjudged)})`);
        const more = held.length > 20 ? " " + esc(tf("and {n} more", {n: n(held.length - 20)})) : "";
        out.push(`<div class="muted">` + ooLabelHtml(
          `<span title="${esc(tf("A country with {bound} or more found sites not checked yet is skipped until fewer wait, then asked again.", {bound: n(dg.country_bound)}))}">${esc(t("Passed over until their line is shorter"))}</span>`,
          shown.join(", ") + more) + `</div>`);
      }
      if (pc && pc.days) {
        const est = (pc.eta_days === null || pc.eta_days === undefined)
          ? tf("No found site was checked for the first time in the last {days} days, so there is no estimate.", {days: n(pc.days)})
          : tf("{judged} found sites were checked for the first time in the last {days} days, about {per_day} a day: the {n} not checked yet would take about {eta} days.",
               {judged: n(pc.judged), days: n(pc.days), per_day: fmtNum(Number(pc.per_day) || 0, 1),
                n: n(dg.backlog), eta: fmtNum(Number(pc.eta_days) || 0, 0)});
        out.push(`<div>` + ooLabelHtml(
          `<span title="${esc(t("Counted from the qualification records: found sites whose first check, whatever its result, fell in the window, divided by the days the records cover (at most the window). A site already checked that gave nothing to judge yet is not counted as waiting: it is checked again later. The time assumes the pace stays as it was."))}">${esc(t("At the current pace"))}</span>`,
          esc(est)) + `</div>`);
      }
      return out.join("");
    }

    async function loadQualQueue() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = _qualTf;
      const host = $("qual-queue");
      if (!host) return;
      try {
        const d = await api("/api/sources/qualification/queue");
        const nw = d.new || {}, rc = d.rechecks || {}, wt = d.waiting || {}, pp = d.per_pass || {};
        const dg = d.discovery || {}, pc = d.pace || {};
        const n = (x) => fmtNum(Number(x) || 0, 0);
        // Each domain is ONE unit: inline-block keeps a name together where the line wraps (at the
        // commas, not mid-hostname at a hyphen -- which read as two names in a right-to-left
        // page, measured in Chromium in Arabic), and only a name wider than the panel breaks.
        const doms = (list) => (list || []).map((x) => `<span dir="ltr" style="display:inline-block;max-width:100%;overflow-wrap:anywhere">⁨${esc(String(x))}⁩</span>`).join(document.documentElement.dir === "rtl" ? "\u060c " : ", ");
        const dqDue = rc.disqualified_due_capped ? `${n(rc.disqualified_due)}+` : n(rc.disqualified_due);
        const rows = [
          `<div>` + ooLabelHtml(esc(t("1. New sources")),
            esc(tf("{n} waiting: {untried} never tried, {retried} tried without anything to judge yet",
                   {n: n(nw.total), untried: n(nw.untried), retried: n(nw.tried_without_evidence)})))
            + `</div>`,
          (nw.next && nw.next.length)
            ? `<div class="muted">` + ooLabelHtml(esc(t("Next up")), doms(nw.next)) + `</div>` : "",
          _qualDiscoveryRows(dg, pc, n, t, tf),
          `<div>` + ooLabelHtml(esc(t("2. Due to be checked again")),
            esc(rc.qualified_rechecks_on === false
              ? tf("{d} disqualified (re-checks of qualified sources are switched off)", {d: dqDue})
              : tf("{q} qualified, {d} disqualified", {q: n(rc.qualified_due), d: dqDue})))
            + `</div>`,
          (rc.flagged
            ? `<div>` + ooLabelHtml(esc(t("Checked first")),
                esc(tf("{n} sources whose verdict a backup disagrees with, checked ahead of the rest", {n: n(rc.flagged)}))) + `</div>`
            : ""),
          // R850 / R851: how many of the sources link density alone disqualified had their one re-check, and how many could not be told
          ((rc.recheck_once && rc.recheck_once.selected)
            ? `<div title="${esc(t("Chosen by recomputing the criteria from each source's stored articles, never from a stored verdict."))}">`
              + ooLabelHtml(esc(t("One-time re-check")),
                esc(tf("{rechecked} of {chosen} sources that link density alone disqualified have been re-checked once; {undetermined} could not be determined (too few stored articles).",
                       {rechecked: n(rc.recheck_once.rechecked), chosen: n(rc.recheck_once.chosen), undetermined: n(rc.recheck_once.not_determined)})))
              + `</div>`
            : ""),
          (rc.next && rc.next.length)
            ? `<div class="muted">` + ooLabelHtml(esc(t("Next up")), doms(rc.next.map((r) => r.domain))) + `</div>` : "",
          `<div>` + ooLabelHtml(esc(t("Not due yet")),
            esc(tf("{n} qualified sources", {n: n(wt.qualified)}))
            + (wt.next_joins_at
              ? " · " + esc(tf("the next one rejoins the line on {when}",
                               {when: (typeof fmtDateTime === "function" && fmtDateTime(wt.next_joins_at)) || wt.next_joins_at}))
              : ""))
            + `</div>`,
          `<div class="card-caveat" style="margin-top:6px">`
            + esc(tf("Each collection round judges up to {new} new sources and {rechecks} re-checks; new slots left unused go to re-checks. Catching up the backlog above works through the same line faster.",
                     {new: n(pp.new), rechecks: n(pp.rechecks)}))
            + (pp.auto ? " " + esc(t("Sized to this machine's memory and cores; the scheduler settings are the minimum.")) : "")
            + `</div>`,
        ];
        host.innerHTML = rows.join("");
      } catch (e) { host.textContent = _apiErrorMessage(e); }
    }

    // THE SHIPPED-OVERLAY EDITOR (ruling Q1106 = a): adopt / export / revert over the
    // verdicts that travel with the app. Loopback only -- the overlay is a FILE that came
    // with the install, so none of these four buttons reaches the network and none is
    // ensureOnline-gated. The merge is B5's "automate the script run within the
    // diagnostics": the same core the command line runs, reachable without a shell.
    async function loadOverlayEditor() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = _qualTf;
      const host = $("qual-overlay");
      if (!host) return;
      try {
        const d = await api("/api/sources/overlay");
        const f = d.file || {};
        if (!f.exists || !d.in_overlay) {
          // An install that ships no overlay behaves exactly as it did before the file
          // existed. Said plainly, because an empty panel would read as a failed read.
          host.textContent = t("This install ships no record of earlier verdicts, so there is nothing to adopt. Sources are judged here as they always were.");
          _overlayButtons(false, false);
          return;
        }
        const since = f.generated_at
          ? ` · ` + ooLabelHtml(esc(t("Measured up to")), `<span dir="ltr">⁨${esc(String(f.generated_at))}⁩</span>`) : "";
        // The counts the operator needs BEFORE pressing anything, each answering one
        // question: what the file holds, what this install already took from it, and what
        // adopting now would change. Kept apart -- a single total answers none of them.
        // Each shipped count is ONE keyed frame chosen by the count, as the bulk run's
        // own tally writes it: "{n} qualified" read "1 qualifiées" in French, a plural
        // adjective on a single verdict (click-through B19, Q11).
        const pair = (x, one, many) => {
          const n = Number(x) || 0;
          return tf(n === 1 ? one : many, {n: fmtNum(n, 0)});
        };
        const head = `<div>${esc(tf("{n} verdicts ship with this install", {n: d.in_overlay}))}`
          + ` (${esc(pair(d.shipped_qualified, "{n} source qualified", "{n} sources qualified"))}`
          + `, ${esc(pair(d.shipped_disqualified, "{n} source disqualified", "{n} sources disqualified"))})${since}</div>`
          + `<div>${esc(tf("{n} of them are in force here", {n: d.adopted_here}))}`
          + ` · ${esc(tf("{n} can be put back", {n: d.revertible}))}</div>`;
        const dec = d.declined || {};
        // A refusal with its reason, never a silent skip. Drawn only when there IS one.
        const declined = (dec.judged_here_since || dec.imported_since || dec.was_curated_before)
          ? `<div>` + ooLabelHtml(esc(t("Left alone by a revert")),
              (dec.judged_here_since
                ? esc(tf("{n} judged here since", {n: dec.judged_here_since})) + " " : "")
              + (dec.imported_since
                ? esc(tf("{n} with a newer imported verdict", {n: dec.imported_since})) + " " : "")
              + (dec.was_curated_before
                ? esc(tf("{n} that carried the catalogue's own stamp", {n: dec.was_curated_before})) : ""))
            + `</div>`
          : "";
        // THE PREVIEW. Adopting is a write, so both directions are on the screen first --
        // including the one a reader would not think to ask about, where a shipped
        // `disqualified` verdict takes a source OUT of collection.
        const preview = d.would_adopt
          ? `<div>` + ooLabelHtml(esc(t("Adopting now would")),
              esc(tf("stamp {n} sources", {n: d.would_adopt}))
              + (d.would_admit ? `, ${esc(tf("start collecting {n}", {n: d.would_admit}))}` : "")
              + (d.would_withdraw ? `, ${esc(tf("stop collecting {n}", {n: d.would_withdraw}))}` : ""))
            + `</div>`
          : `<div class="muted">${esc(t("Adopting now would change nothing: every shipped verdict is either already in force here or overruled by one this install reached itself."))}</div>`;
        const startup = d.adopting_at_startup
          ? t("Shipped verdicts are adopted at startup.")
          : t("Adopting at startup is off, so a revert holds. Adopt turns it back on.");
        host.innerHTML = head + declined + preview
          + `<div class="card-caveat" style="margin-top:8px">${esc(startup)} ${esc(t(d.caveat || ""))}</div>`;
        _overlayButtons(true, d.revertible > 0);
      } catch (e) {
        host.textContent = _apiErrorMessage(e);
        _overlayButtons(false, false);
      }
    }

    function _overlayButtons(canAdopt, canRevert) {
      const a = $("qual-ov-adopt"), r = $("qual-ov-revert");
      if (a) a.disabled = !canAdopt;
      if (r) r.disabled = !canRevert;
    }

    async function overlayAdopt(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = _qualTf;
      if (btn) btn.disabled = true;
      try {
        const r = await api("/api/sources/overlay/adopt", {method: "POST"});
        // ONE WHOLE SENTENCE PER ONE/MANY COMBINATION, chosen by the counts -- the pair()
        // idiom of loadOverlayEditor with two counts in the sentence. A single plural frame
        // toasted "1 sources started being collected" in English itself (re-walk S-11),
        // and fragments welded with "; " would fix English by taking the punctuation and
        // the word order away from every other locale.
        const n = Number(r.adopted) || 0, admitted = Number(r.admitted) || 0;
        const frame = (n === 1)
          ? (admitted === 1 ? "Adopted {n} verdict; {admitted} source started being collected."
            : "Adopted {n} verdict; {admitted} sources started being collected.")
          : (admitted === 1 ? "Adopted {n} verdicts; {admitted} source started being collected."
            : "Adopted {n} verdicts; {admitted} sources started being collected.");
        toast(tf(frame, {n: fmtNum(n, 0), admitted: fmtNum(admitted, 0)}), "ok");
        if (r.preference_held === false) {
          // Half an operation is worse than none if nobody is told which half.
          toast(t("The verdicts were adopted, but the startup preference could not be saved."), "err");
        }
        _qualRefresh();
      } catch (e) { toast(_apiErrorMessage(e), "err"); }
      finally { if (btn) btn.disabled = false; }
    }

    async function overlayRevert(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = _qualTf;
      if (!confirm(t("Put back every source the shipped verdicts stamped here, and stop adopting them at startup? Sources you have judged on this install are left exactly as they are, and the shipped file is not edited."))) return;
      if (btn) btn.disabled = true;
      try {
        const r = await api("/api/sources/overlay/revert", {method: "POST"});
        // One whole sentence per one/many combination, as the adopt toast (re-walk S-11).
        const n = Number(r.reverted) || 0, undone = Number(r.admissions_undone) || 0;
        const frame = (n === 1)
          ? (undone === 1 ? "Put back {n} source; {undone} admission undone."
            : "Put back {n} source; {undone} admissions undone.")
          : (undone === 1 ? "Put back {n} sources; {undone} admission undone."
            : "Put back {n} sources; {undone} admissions undone.");
        toast(tf(frame, {n: fmtNum(n, 0), undone: fmtNum(undone, 0)}), "ok");
        if (r.preference_held === false) {
          toast(t("The sources were put back, but the startup preference could not be saved, so the next start will adopt them again."), "err");
        }
        _qualRefresh();
      } catch (e) { toast(_apiErrorMessage(e), "err"); }
      finally { if (btn) btn.disabled = false; }
    }

    async function overlayExport(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (btn) btn.disabled = true;
      try {
        const res = await fetch("/api/diagnostics/source-qualification-export?fmt=yaml");
        if (!res.ok) throw new Error(_apiErrorMessage(await res.json().catch(() => null), res));
        _overlaySaveAs(await res.text(), "source_qualification.yml");
        toast(t("Exported what this install measured."), "ok");
      } catch (e) { toast(_apiErrorMessage(e), "err"); }
      finally { if (btn) btn.disabled = false; }
    }

    function _overlaySaveAs(text, filename) {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([text], {type: "text/yaml"}));
      a.download = filename;
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(a.href);
    }

    async function overlayMerge(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const out = $("qual-ov-merge-out");
      const picker = $("qual-ov-files");
      const body = new FormData();
      const files = (picker && picker.files) ? Array.from(picker.files) : [];
      files.forEach((f) => body.append("files", f, f.name));
      // This instance's own verdicts always go in: merging "everyone else" and calling the
      // result the record would drop what this machine measured.
      body.append("include_this_instance", "true");
      if (btn) btn.disabled = true;
      _qualMergeLast = null;
      _qualMergeRefusal = null;
      // "Merging…" and a failure are held through ooLive (row 367); a report or a keyed refusal is drawn by
      // _renderOverlayMerge, which the language switch already repaints, so the hold is released before it.
      if (out) ooLive(out, () => t("Merging…"));
      try {
        const res = await fetch("/api/diagnostics/source-qualification-merge",
                                {method: "POST", body});
        // The server's refusal is the answer the operator needs ("…: not valid JSON",
        // "no 'verdicts' list"), so it is read through the shared helper WITH the
        // response -- a plain-text error body parses to null and still says its status.
        // A refusal that carries its keyed frame (`detail_i18n` / `detail_vars`: the
        // core's sentence with the file name as a data slot) is written in the UI
        // language and KEPT, so a language switch redraws it as it does a report; the
        // English `detail` stays the command line's words (re-walk S-6).
        const d = await res.json().catch(() => null);
        if (!res.ok) {
          if (d && d.detail_i18n) _qualMergeRefusal = d;
          throw new Error((d && d.detail_i18n)
            ? _framedText(d.detail, d.detail_i18n, d.detail_vars, t) : _apiErrorMessage(d, res));
        }
        _qualMergeLast = d;
        if (out) ooLive(out, null);
        _renderOverlayMerge();
        _overlaySaveAs(d.overlay_yaml || "", "source_qualification.yml");
      } catch (e) {
        _qualMergeLast = null;
        if (out && _qualMergeRefusal) { ooLive(out, null); _renderOverlayMerge(); }
        else if (out) ooLive(out, () => _apiErrorMessage(e));
      } finally { if (btn) btn.disabled = false; }
    }

    // The last merge's report, KEPT so a language switch can repaint it from what it
    // already holds (the frozen-locale class, click-through S3): its lines are tf()
    // frames welded to the report's counts, which the i18n walker cannot re-derive.
    let _qualMergeLast = null;
    // The last KEYED refusal, kept for the same reason: a switch after a refused merge
    // must redraw the refusal in the new language, never leave the old one or paint an
    // earlier report over it. A refusal with no frame is data and is left as shown.
    let _qualMergeRefusal = null;
    function _renderOverlayMerge() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = _qualTf;
      const out = $("qual-ov-merge-out");
      const d = _qualMergeLast;
      if (out && !d && _qualMergeRefusal) {
        const r = _qualMergeRefusal;
        out.textContent = _framedText(r.detail, r.detail_i18n, r.detail_vars, t);
        return;
      }
      if (!out || !d) return;
      const rep = d.report || {};
      const conflicts = (rep.conflicts || []).length;
      const lines = [
        `<div>${esc(tf("{n} verdicts in the merged file", {n: d.merged_verdicts || 0}))}`
        + ` · ${esc(tf("{n} added", {n: rep.added || 0}))}`
        + ` · ${esc(tf("{n} updated", {n: rep.updated || 0}))}`
        + ` · ${esc(tf("{n} carried through untouched", {n: rep.carried_through_untouched || 0}))}</div>`,
        // The server names its own verdicts "this instance" (route "measured here"): that
        // one is a label, so it is keyed; an uploaded file's name is data and stays as is.
        `<div class="muted">${(rep.inputs || []).map((i) =>
          `${esc(i.route === "measured here" ? t("this instance") : i.name)} (${esc(String(i.verdicts))})`).join(" · ")}</div>`,
      ];
      // An input whose boot-repair record could not be read in full: the sources that repair
      // withdrew cannot be named, so they count above as measured corroboration (informed consent:
      // the warning is on the page, beside the numbers, never behind a toggle).
      const unreadable = (rep.inputs || []).filter((i) => i.repair_record_unreadable);
      if (unreadable.length) {
        lines.push(`<div class="card-caveat">${esc(tf(
          "The record of the boot repair could not be read in full for: {names}. Sources it withdrew may be counted here as measured, although an imported history decided them.",
          {names: unreadable.map((i) => (i.route === "measured here" ? t("this instance") : i.name)).join(", ")}))}</div>`);
      }
      if (conflicts) {
        // A disagreement between instances is a FINDING. Named, listed, and left at
        // whatever the existing file said -- never resolved on the operator's behalf.
        lines.push(`<div class="card-caveat">${esc(tf("{n} domains disagree across instances and were left unchanged", {n: conflicts}))}`
          + ` ${esc(t(d.conflicts_note || ""))}</div>`);
        lines.push(`<div class="muted" dir="ltr">${(rep.conflicts || []).slice(0, 20)
          .map((c) => esc(`${c.domain}: ${(c.verdicts || []).join(" / ")}`)).join("<br>")}</div>`);
      }
      lines.push(`<div class="card-caveat">${esc(t(d.note || ""))}</div>`);
      out.innerHTML = lines.join("");
    }

    async function _qualPut(body) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      // Loopback settings write with no egress side effect (save_settings only), so it is
      // never ensureOnline-gated -- same reasoning as the collection-speed knob.
      try {
        await api("/api/scheduler/config", {method: "PUT", body: JSON.stringify(body)});
        toast(t("Saved."), "ok");
        _qualRefresh();
      } catch (e) { toast(_apiErrorMessage(e), "err"); }
    }

    // The memory floor's refusal, in the UI language. Its REASON -- what this machine
    // measured, against which half of the floor -- arrives as a keyed frame beside the
    // English sentence (`reason_i18n` / `reason_vars`, src/config/machine_floor.py), and is
    // written by the job-line rules: the megabytes are formatted numbers, each clause is a
    // key. Printed raw it was an English parenthesis inside a French refusal (re-walk S-5).
    // A payload with no frame (an older server, a test double) still shows the English as
    // data, never nothing.
    function _qualDeclinedText(reason, env, frame, vars) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const why = reason ? _framedText(reason, frame, vars, t) : "";
      const lead = t("Qualification is declined on this machine: it is below the memory floor, so no candidate is judged.");
      // A full-width stop carries its own spacing; a Latin space after it reads as a typo.
      const sep = /[。！？]$/.test(lead) ? "" : " ";
      return lead
        + (why ? sep + "(" + why + ")" + " " : sep)
        + _qualTf("To run it anyway, restart the app with {env}=1.", { env: env || "OO_ALLOW_BIG_SCANS" });
    }

    // Row 367: the status line is a render over the status this read got (ooLive), so a language switch redraws it.
    // A run's last line (its tally, its refusal or its failure) belongs to the read that follows the run: that read
    // takes it and lets it go, so it is shown once instead of being replaced at once by the backlog line.
    let _qualifyBulkDone = null;
    function _qualifyBulkDeclined(st) {
      // FD03 b (2026-09-29): below the floor a pass judges against a bounded sample of
      // the newest articles, so the floor alone no longer stops anything. Only a
      // `declined` plan (even the sample does not fit) is a refusal; an older server
      // with no `cohort` block keeps the floor's own answer.
      const co = st.cohort || null, fl = st.floor || {};
      return co ? co.mode === "declined" : !!fl.declines;
    }
    function _qualifyBulkLine(st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (st.running) {
        // The job's line with its keyed frame, as the run's own progress writes it --
        // a panel opened mid-run showed the English detail on a translated page.
        return (st.detail ? _framedText(st.detail, st.detail_i18n, st.detail_vars, t) : t("Working…"))
          + (st.progress ? ` (${fmtNum(st.done, 0)}/${fmtNum(st.total, 0)})` : "");
      }
      const bl = st.backlog || {};
      const backlog = (bl.unqualified || 0) + (bl.due_disqualified || 0);
      // A SENTENCE, one keyed frame per count with its full stop inside: the decline
      // below follows on the same line, and "6 candidates awaiting qualification
      // Qualification is declined…" read as one run-on clause (re-walk S-12). The
      // singular frame also stops "1 candidates" in English.
      let line = backlog
        ? _qualTf(backlog === 1 ? "{n} candidate awaiting qualification." : "{n} candidates awaiting qualification.",
                  {n: fmtNum(backlog, 0)})
        : t("No candidates awaiting qualification.");
      // FD03 = a (2026-09-24): below the memory floor every qualification pass
      // declines. Said here, with the switch that lifts it, rather than left for
      // the operator to infer from a backlog that never moves.
      const fl = st.floor || {}, co = st.cohort || null;
      const sep = () => (/[。！？]$/.test(line) ? "" : " ");
      if (_qualifyBulkDeclined(st)) {
        line += sep() + _qualDeclinedText(fl.reason, fl.override_env, fl.reason_i18n, fl.reason_vars);
      } else if (co && co.mode === "sample") {
        line += sep()
          + _qualTf("This machine is below the memory floor, so candidates are judged against the newest {n} articles instead of the whole corpus.",
                    {n: fmtNum(co.sample_articles || 0, 0)});
      }
      return line;
    }

    async function loadQualifyBulk() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("qualify-bulk-status");
      if (!out) return;
      const done = _qualifyBulkDone;
      _qualifyBulkDone = null;
      try {
        const st = await api("/api/sources/qualify-bulk/status");
        const cancelBtn = $("qualify-bulk-cancel-btn");
        ooLive(out, () => (!st.running && done ? done() : _qualifyBulkLine(st)));
        if (st.running) {
          if (cancelBtn) cancelBtn.style.display = "";
        } else {
          const declined = _qualifyBulkDeclined(st);
          // A CONTROL THAT RENDERS CLAIMS ITS CAPABILITY (re-walk S-7): below the floor the
          // job declines, so the button that starts it is disabled and DESCRIBED BY the
          // line above it, which names the refusal and its override -- it used to open the
          // network-consent popup and offer to take the whole app online for a job that
          // then did nothing. Not a `title`: the i18n walker keeps a static element's
          // first-seen attribute as its English original and re-applies it on every pass,
          // so a title set here froze in the language it was first written in (measured:
          // English on the fr and ar pages). Only a state THIS loader set is lifted again,
          // so a run in flight keeps its own.
          const btn = $("qualify-bulk-btn");
          if (btn) {
            if (declined) {
              btn.disabled = true;
              btn.dataset.floorDeclined = "1";
              btn.setAttribute("aria-describedby", "qualify-bulk-status");
            } else if (btn.dataset.floorDeclined === "1") {
              btn.disabled = false;
              delete btn.dataset.floorDeclined;
              btn.removeAttribute("aria-describedby");
            }
          }
          if (cancelBtn) cancelBtn.style.display = "none";
        }
      } catch (e) {
        // a finished run's line is still the news when the read after it fails
        ooLive(out, () => (done ? done() : t("Could not load qualification status.")));
      }
    }
    async function qualifyBulkStart(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("qualify-bulk-status");
      // a render (row 367), so each line follows a language switch
      const say = (render) => { if (out) ooLive(out, render); };
      // the run's last line: kept for the status read that follows it (loadQualifyBulk, below)
      const end = (render) => { _qualifyBulkDone = render; say(render); };
      // THE REFUSAL COMES BEFORE THE CONSENT POPUP (re-walk S-7): a machine whose passes
      // decline (FD03 b: even the cohort sample does not fit) gets the named refusal, read
      // over loopback, never a popup for a job that cannot egress.
      try {
        const pre = await api("/api/sources/qualify-bulk/status");
        if (pre && (pre.cohort ? pre.cohort.mode === "declined" : (pre.floor && pre.floor.declines))) {
          if (typeof loadQualifyBulk === "function") loadQualifyBulk();
          return;
        }
      } catch (e) { /* the job's own decline still names itself */ }
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Qualify the source backlog — a background job that trial-fetches a few articles from each candidate to judge extraction validity")))
        return;
      if (btn) btn.disabled = true;
      say(() => t("Starting…"));
      try {
        const d = await api("/api/sources/qualify-bulk", {method: "POST"});
        if (d && d.started === false && d.job && d.job.state === "running") {
          say(() => t("Already running — see the task manager."));
        }
        const cancelBtn = $("qualify-bulk-cancel-btn");
        if (cancelBtn) cancelBtn.style.display = "";
        const st = await pollJobStatus("/api/sources/qualify-bulk/status", {
          intervalMs: 4000,
          onProgress: (s) => {
            if (!s) return;
            const p = s.progress ? ` ${fmtNum(s.done, 0)}/${fmtNum(s.total, 0)}` : "";
            // The job's line arrives with its keyed frame (detail_i18n / detail_vars), so
            // it is written in the UI language, not piped through in English (B19, Q12).
            say(() => (s.detail ? _framedText(s.detail, s.detail_i18n, s.detail_vars, t) : t("Working…")) + p);
          },
        });
        if (st && st.state === "error") {
          end(() => t("Qualification failed — see console"));
          console.error("qualifyBulkStart", st.error);
        } else if (_jobStillRunning(st)) {
          say(() => t("Still running in the background — see the task manager."));
        } else if (st && st.result && st.result.declined) {
          // A named refusal, never "0 qualified" read as a finished run (QUAL-1).
          const d = st.result.declined;
          end(() => _qualDeclinedText(d.reason, d.override_env, d.reason_i18n, d.reason_vars));
        } else if (st && st.result) {
          // Each count is ONE keyed frame chosen by the count, the noun inside it
          // (click-through B17, T12): a number welded to an adjective keyed in the
          // singular read "3 qualifié" in French, and a locale could not agree the word
          // with its number. The singular frame is for one, as the app's other pairs.
          const r = st.result;
          const tally = (x, one, many) => {
            const n = Number(x) || 0;
            return _qualTf(n === 1 ? one : many, {n: fmtNum(n, 0)});
          };
          end(() => tally(r.qualified, "{n} source qualified", "{n} sources qualified") + " · "
            + tally(r.disqualified, "{n} source disqualified", "{n} sources disqualified") + " · "
            + tally(r.no_evidence, "{n} source with no evidence yet", "{n} sources with no evidence yet")
            // R845: judged nothing until a source has 5 articles and one published in the last 180 days.
            + ((Number(r.not_enough_data) || 0) > 0 ? " · " + _qualNotEnough(r.not_enough_data, r.not_enough_data_undated) : "")
            + (r.paused_reason
              ? " — " + _framedText(r.paused_reason, r.paused_reason_i18n, r.paused_reason_vars, t) : ""));
        }
      } catch (e) {
        end(() => t("Qualification failed — see console"));
        console.error("qualifyBulkStart", e);
      } finally {
        if (btn) btn.disabled = false;
        loadQualifyBulk();
      }
    }
    async function qualifyBulkCancel() {
      try { await api("/api/sources/qualify-bulk/cancel", {method: "POST"}); }
      catch (e) { /* best-effort */ }
      loadQualifyBulk();
    }

    // WHAT SCOPES A REPORT: an exact article set, or a Boolean query -- and the
    // client used to be able to say only the second one.
    //
    // /api/reports/methods and /api/reports/evidence have ALWAYS accepted
    // `article_ids | query` (src/api/reporting.py, one _selection for both).
    // These two buttons sent `{query: q}` and nothing else, so on an id-seeded #an
    // corpus -- the exact set behind a Lead, a When/Where/Who facet drill, a card
    // corpus, anything opened through openAnalysisForIds -- `anQuery()` is empty and
    // both refused. The buttons render unconditionally, so the surface CLAIMED the
    // capability and declined it on click, and declined it with advice that was false
    // in that context: "Run a search first" to a reader looking at a 40-article Lead
    // corpus they had just opened. The signed EVIDENCE bundle is the one that stings,
    // being the chain-of-custody export, unavailable for the most evidentiary corpus
    // the window can hold.
    //
    // So the scope travels as the same URLSearchParams every other #an action passes
    // (anParams()), and the id set reaches the endpoint that was already waiting for
    // it. A bare string or no argument keeps the Search tab's behaviour exactly.
    // Returns null when nothing scopes the report, and the CALLER says so -- this
    // helper never toasts, so the two messages stay each button's own.
    // Row 1214 (R1101): how Search read the query (the one lens every search request carries: cross-language expansion,
    // its cap, the reader's language, sense choices; exact mode and NEAR from the advanced search), sent with a search
    // scope so the file holds exactly the article set Search showed.
    function _reportReading(p) {
      const base = new URLSearchParams(p || "");
      const q = (typeof _anApplyLens === "function") ? _anApplyLens(base) : base;
      const out = {expand: q.get("expand") !== "false", literal_cap: q.get("literal_cap") !== "false"};
      const lang = q.get("ui_lang") || ((window.OOI18N && OOI18N.current) ? OOI18N.current() : "");
      if (lang) out.ui_lang = lang;
      const senses = q.getAll("sense");
      if (senses.length) out.sense = senses;
      const ex = q.get("exact");
      if (ex === "true" || ex === "1") out.exact = true;
      const near = parseInt(q.get("near") || "", 10);
      if (!isNaN(near)) out.near = near;
      return out;
    }

    // Row 1223 (R1091): the filters the request carries beside its query (the Search tab's source, language and dates;
    // the analysis window's advanced set), sent with a search scope so the file holds the set the reader looked at and
    // its manifest names them. The names are /api/articles' own parameters; the server refuses one it does not know,
    // so a filter is never dropped on the way and the file never wider than the view. null when none is set.
    function _reportFilters(p) {
      const KEYS = ["source", "language", "start_date", "end_date", "langs", "lang_basis", "sources",
        "countries", "regions", "collected_from", "collected_to", "words_min", "words_max", "sentiment",
        "mentions_from", "mentions_to", "include_quarantined", "provenance"];
      const q = new URLSearchParams(p || "");
      const out = {};
      for (const k of KEYS) {
        const v = (q.get(k) || "").trim();
        if (!v) continue;
        if (k === "words_min" || k === "words_max") {
          const n = Number(v);
          out[k] = Number.isFinite(n) ? n : v;      // a non-number is the server's to refuse, never silently dropped
        } else if (k === "include_quarantined") {
          if (v === "true" || v === "1") out[k] = true;
        } else out[k] = v;
      }
      return Object.keys(out).length ? out : null;
    }
    function _withFilters(scope, p) {
      const f = _reportFilters(p);
      return f ? Object.assign(scope, {filters: f}) : scope;
    }

    function _reportScope(arg) {
      if (arg && typeof arg.get === "function") {          // URLSearchParams
        const ids = (arg.get("article_ids") || "")
          .split(",").map((x) => parseInt(x, 10)).filter((n) => !isNaN(n));
        if (ids.length) {
          // An id set has no query to name it, so the corpus's own visible label is
          // the honest case name -- never a fabricated one, and never the id list.
          const lab = ($("an-query") ? $("an-query").textContent : "").replace(/[“”"]/g, "").trim();
          // Row 1335: the "Show" choice narrows a listed set in the list, so it travels with it; no other filter does.
          const show = (arg.get("provenance") || "").trim();
          return Object.assign({article_ids: ids, case_name: lab || null}, show ? {filters: {provenance: show}} : {});
        }
        const q = (arg.get("query") || "").trim();
        return q ? _withFilters(Object.assign({query: q, case_name: q}, _reportReading(arg)), arg) : null;
      }
      const q = (arg != null ? String(arg) : ($("q") ? $("q").value : "")).trim();
      if (!q) return null;
      // the Search tab's own request: its query and its advanced reading, through the same lens
      const p = (arg == null && typeof searchParams === "function") ? searchParams() : new URLSearchParams({query: q});
      return _withFilters(Object.assign({query: q, case_name: q}, _reportReading(p)), p);
    }

    async function exportMethods(scope) {
      // RM-07: the *how* behind the current analysis, as a downloadable document.
      const sel = _reportScope(scope);
      if (!sel) { toast("Run a search first — the appendix records the query.", "err"); return; }
      try {
        const r = await api("/api/reports/methods",
          {method: "POST", body: JSON.stringify(sel)});
        const blob = new Blob([r.markdown], {type: "text/markdown"});
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "methods-appendix.md";
        document.body.appendChild(a); a.click(); a.remove();
        URL.revokeObjectURL(a.href);
        toast(`Methods appendix downloaded (${r.article_count} articles).`);
      } catch (e) {
        const refused = (typeof evidenceScopeRefusal === "function" && typeof _evTf === "function") ? evidenceScopeRefusal(e, _evTf(), {noReview: true}) : null;
        toast(refused || _failMsg("Methods export failed: {error}", e), "err");
      }
    }

    // The "AI" pill (B4, 2026-07-24 field-feedback Session B — was the "LLM" pill,
    // renamed + simplified: green/red by whether the ACTIVE backend [Ollama or vLLM,
    // dual-backend B1] is reachable, NO model count anymore). The local model is
    // refused under airplane mode (we boot offline), so a once-at-boot check goes
    // stale "offline". This re-checks on: boot, going online (_paintNetwork), opening
    // Settings → AI, after any LLM action, when the tab regains focus, and on click —
    // so it tracks a backend that started/stopped later.
    // Clicking GREEN opens Settings → AI (which also re-checks health); clicking RED
    // tries to START the preferred installed backend (vLLM first, since it is the one
    // this app can actually start/stop) and falls back to Settings → AI (the install
    // flow) when nothing can be started automatically.
    function openAiSettings() {
      showTab("settings");
      try { (_setSubtabs || { select: showSetCat }).select("models"); }
      catch (e) { showSetCat("models"); }
    }
    // Clicking the red AI pill should START the local AI, not merely navigate to a
    // panel (field report 2026-07-30: "clicking the AI button does not start vLLM, it
    // should start either vLLM or Ollama automatically and load the default model and
    // then turn green"). The previous version only ever tried vLLM, and only under four
    // simultaneous conditions -- so on an Ollama-only machine, or with no vLLM model
    // chosen, it silently fell through to opening Settings.
    //
    // WHERE THE LINE IS, and why it is not "do everything silently": starting a local
    // daemon is free, local and instantly reversible, so it happens automatically.
    // DOWNLOADING a model is multi-gigabyte network traffic that egresses CLEARNET via
    // the Ollama process (NOT through Tor) -- so it is offered, with its size, and
    // never begun by a single click on a status pill.
    async function aiPillStartOrInstall() {
      // ONE server-side decision, not a fourth copy of it.
      //
      // This used to re-derive "which backend do I start" in the browser from
      // vllm_can_launch / ollama.can_launch plus a settings read -- a fourth ordering
      // beside routing, provisioning and activation, and one with a real hole: if
      // llm_model_vllm was unset it fell through to Ollama even on a GPU machine whose
      // vLLM was installed and whose default weights were already downloaded. The
      // server now answers the question in one place (src/llm/activation.py), which is
      // also what the maintainer asked for: clicking this starts whichever backend
      // this machine should run, vLLM preferred where it can serve.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let act = null;
      try {
        toast(t("Starting the local AI…"));
        act = await api("/api/llm/activation/start", {method: "POST"});
      } catch (e) {
        toast(t("Could not start the local AI:") + " " + (e.message || e), "err");
        openAiSettings();
        return;
      }
      if (act.ready || act.started) {
        // A vLLM engine load takes tens of seconds, so "started" is not "answering"
        // and the detail says which -- never a bare spinner over an unknown wait.
        if (act.detail) toast(act.detail);
        if (act.backend === "ollama") await _aiPillEnsureModel(t);
        _aiPillSettle();
        return;
      }
      // A blocker is structural (nothing installed, weights not downloaded). It is
      // reported in words and the operator is sent to the flow that can fix it --
      // installing a BACKEND is a bigger, consented chain that lives in Settings.
      if (act.detail) toast(act.detail, "err");
      openAiSettings();
    }

    // A START IS NOT AN INSTANT, and the watcher has to outlive the thing it watches.
    //
    // This used to re-check at 800ms, 2.5s and 6s and then stop -- while the comment
    // three lines above it said, correctly, that a vLLM engine load "takes tens of
    // seconds" (it reaches CUDA-graph capture around t+67s). So on every machine where
    // the start took longer than six seconds the watcher gave up first, the pill stayed
    // red, and the backend only went green when something ELSE happened to re-check:
    // opening Settings -> AI, which calls loadLlmHealth() on subtab select. That is the
    // reported symptom exactly -- "it seems to work, but doesn't turn green, it turns
    // green only when I go to the setting's AI tab".
    //
    // A BOUNDED WATCHER THAT EXITS SILENTLY PUBLISHES ITS OWN TIMEOUT AS THE WORK'S
    // OUTCOME (the same defect the all-diagnostics watcher had). So this one: is bounded
    // by what the work actually costs rather than by a number that felt generous once;
    // backs off instead of hammering; and when it does give up it SAYS SO, because a red
    // pill left to speak for a start that may still be loading is a fabricated verdict.
    const _AI_SETTLE_MS = 150000;   // ~2.5 min -- comfortably past a vLLM engine load
    let _aiSettleCancel = null;
    function _aiPillSettle() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_aiSettleCancel) _aiSettleCancel();      // one watcher at a time
      let stopped = false;
      _aiSettleCancel = () => { stopped = true; };
      _aiStarting = true;
      _paintAiPill();                               // the pulse starts immediately
      const t0 = Date.now();
      let delay = 700;
      const done = () => { _aiStarting = false; _aiSettleCancel = null; };
      const tick = async () => {
        if (stopped) return;
        let up = false;
        try { const h = await api("/api/llm/health"); up = !!(h && h.available); }
        catch (e) { /* transient -- keep waiting, the bound below is the real limit */ }
        if (stopped) return;
        if (up) { done(); loadLlmHealth(); return; }
        if (Date.now() - t0 >= _AI_SETTLE_MS) {
          done();
          loadLlmHealth();                          // paint whatever is actually true
          toast(t("The local AI has not answered yet. It may still be loading — open AI settings for the details."), "err");
          return;
        }
        delay = Math.min(Math.round(delay * 1.4), 8000);
        setTimeout(tick, delay);
      };
      setTimeout(tick, delay);
    }

    // Returns true if a model is present (or a download was started). Offers the
    // default model when none is installed -- the "load the default model" half of the
    // ask, with the download offered rather than silently begun.
    async function _aiPillEnsureModel(t) {
      let d = null;
      try { d = await api("/api/llm/models"); } catch (e) { return false; }
      if ((d.installed || []).length) return true;
      if (!(d.ministral && d.ministral.tag)) return false;
      // The SAME backend-aware path as the button, never the Ollama-only one: on a
      // machine vLLM will serve, pulling the Ollama image would download the wrong
      // artifact and still leave the pill red.
      await installDefaultModel(null);
      return true;
    }
    async function aiPillClick() {
      try {
        const h = await api("/api/llm/health");
        if (h.available) { openAiSettings(); return; }
      } catch (e) { /* treat as offline — fall through */ }
      await aiPillStartOrInstall();
    }
    // ----------------------------------------------------------------------- //
    //  The pill has FOUR states, not two (maintainer 2026-08-12): "there's a
    //  difference between AI is active and ready, and AI is working".
    //
    //    off       nothing is serving            red + diagonal bar
    //    starting  a start we asked for is in flight   accent + breathing pulse
    //    ready     serving, idle                 green, still
    //    working   serving, mid-inference        green + travelling underline
    //
    //  Two rules hold across all four. The LABEL is always the constant "AI", so the
    //  footprint never moves and nothing to its right shifts (invariant #3). And the
    //  state is never carried by colour or motion ALONE: each has its own SHAPE, and
    //  the hover title says it in words -- which is also what keeps the pill readable
    //  under `prefers-reduced-motion`, where app.css disables every animation outright.
    // ----------------------------------------------------------------------- //
    let _aiStarting = false;      // a start we asked for has not settled yet
    let _aiHealth = null;         // last /api/llm/health payload (null = never read)
    let _aiBusyLocal = 0;         // inference THIS browser drives -- free, instant
    let _aiBusyServer = false;    // work the server reported (sweeps, batch holds)
    let _aiBusyLabel = null;      // what it is working on, for the hover title

    function _aiBusy() { return _aiBusyLocal > 0 || _aiBusyServer; }

    // Bracket anything in this browser that makes a model compute, so the pill
    // reports it INSTANTLY and without asking the server. The server cannot see a
    // bulk run driven straight from here anyway (it is a stream this page owns), and
    // a round trip to learn what we already know would be both slower and pointless.
    async function aiWorking(fn) {
      _aiBusyLocal++;
      _paintAiPill();
      try { return await fn(); }
      finally { _aiBusyLocal = Math.max(0, _aiBusyLocal - 1); _paintAiPill(); }
    }

    function _paintAiPill() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("llm");
      if (!el) return;
      el.style.cursor = "pointer";
      el.onclick = aiPillClick;
      // Constant footprint, never a count. The pill carries `data-i18n-dyn` (its hover is
      // state-driven, and the walker reverted it to the markup's "AI status"), so it
      // writes its own word through t() (click-through B19, Q7).
      el.textContent = t("AI");

      // STARTING outranks the last health reading on purpose: we know we just asked
      // for a start, which makes any earlier "offline" reading stale by definition.
      // Showing red through a start we ourselves triggered is what made the old pill
      // read as "it didn't work".
      if (_aiStarting) {
        el.className = "pill ai-starting";
        el.title = t("Starting the local AI… — a model load can take a minute");
        return;
      }
      const h = _aiHealth;
      if (h && h.available && _aiBusy()) {
        el.className = "pill ok ai-busy";
        // The label is written HERE, at paint time, from the keyed twin the server
        // sends beside it (the task-manager rows' own label_i18n / label_vars), so a
        // language switch rewrites it with no request. A model name is data.
        const busy = !_aiBusyLabel ? ""
          : (_aiBusyLabel.data != null ? _aiBusyLabel.data
            : (typeof _jobLabel === "function" ? _jobLabel(_aiBusyLabel, t) : t(_aiBusyLabel.label)));
        el.title = (busy ? busy + " — " : "") + t("AI is working right now");
        return;
      }
      // Everything the health answer alone decides (ready, unsuitable hardware, probe
      // failed, offline with its reason) comes from ONE function in ai-pill.js, which the
      // task manager's pill calls too (row 164): the two pages cannot drift apart again.
      // The reasoning for each state is written there, beside the code.
      const s = window.ooAiPillState(h, t);
      el.className = s.cls;
      el.title = s.title;
    }

    // Work the SERVER is doing (background sweeps, a batch holding the model) has to
    // be asked for -- but only where an answer is possible. Three gates keep this from
    // becoming the polling storm the 2026-07-01 field diagnostics found (F5: ~28.9k
    // /api/scheduler/activity calls overnight, contending with the encrypted store):
    //
    //   * it does not run at all unless a backend is actually SERVING -- an AI-off
    //     machine, which is most of them, pays nothing;
    //   * it stops while the tab is hidden;
    //   * /api/llm/activity reads only in-memory state (a dict and two counters behind
    //     locks). No DB, no subprocess, no socket -- which is the property that makes
    //     polling it defensible at all, and why it is a new endpoint rather than a
    //     second caller of the heavy activity route.
    let _aiActPollTimer = null;
    function _aiActShouldPoll() {
      return !!(_aiHealth && _aiHealth.available) && !document.hidden;
    }
    // Faster while something is running, because the interesting edge is the END of
    // the work; calm while idle, because nothing is expected to change.
    function _aiActCadence() { return _aiBusy() ? 4000 : 15000; }
    function _ensureAiActivityPoll() {
      if (_aiActPollTimer) { clearTimeout(_aiActPollTimer); _aiActPollTimer = null; }
      if (!_aiActShouldPoll()) {
        // The backend went away: drop the server-side claim rather than leaving a
        // stale "working" on a pill whose backend is gone.
        if (_aiBusyServer) { _aiBusyServer = false; _aiBusyLabel = null; _paintAiPill(); }
        return;
      }
      const tick = async () => {
        if (!_aiActShouldPoll()) { _aiActPollTimer = null; return; }
        try {
          const a = await api("/api/llm/activity");
          const was = _aiBusyServer;
          _aiBusyServer = !!(a && a.working);
          // A named task ("Translating → German: …") says the most; failing that the
          // MODEL is still a real fact worth putting in the title, and the counter
          // alone carries no words. Both come from the same payload — this composes
          // what is there, it does not invent a label when there is none.
          _aiBusyLabel = (a && a.label)
            ? { label: a.label, label_i18n: a.label_i18n || null, label_vars: a.label_vars || null }
            : ((a && (a.models || [])[0]) ? { data: String(a.models[0]) } : null);
          if (was !== _aiBusyServer) _paintAiPill();
          else if (_aiBusyServer) _paintAiPill();   // the label may have moved on
        } catch (e) { /* transient -- keep the last known state, never invent one */ }
        _aiActPollTimer = setTimeout(tick, _aiActCadence());
      };
      tick();
    }

    async function loadLlmHealth() {
      const el = $("llm");
      if (!el) return;
      try { _aiHealth = await api("/api/llm/health"); }
      catch (e) { _aiHealth = null; }    // null = the probe failed, never a fake "fine"
      // The pill writes its own words now (data-i18n-dyn): at boot this read can beat the
      // locale fetch, so it paints once the locale is in (OOI18N.ready), never in English.
      try { await (window.OOI18N && OOI18N.ready); } catch (e) { /* English fallback */ }
      _paintAiPill();
      _ensureAiActivityPoll();           // only polls while a backend is actually up
    }

    // --------------------------------------------------------------------- //
    //  Dual-backend + vLLM lifecycle panel (Settings -> AI, B1/B2/B4, 2026-07-24
    //  field-feedback Session B). Disclosed decision (never a silent switch),
    //  the install/start/stop controls, and honest "starting…" states (model
    //  load takes tens of seconds — never a fake instant green).
    // --------------------------------------------------------------------- //
    // ------------------------------------------------------------------ //
    //  ONE setup control (maintainer 2026-07-31, the Settings review). The AI
    //  tab used to scatter three separate installs across three panels -- the
    //  Ollama binary, vLLM, and the default model -- so "get local AI working"
    //  meant finding all three and knowing which applied to this machine. This
    //  box states the WHOLE remaining plan in one place and runs it from one
    //  button, choosing the backend from the hardware (vLLM where a dedicated
    //  GPU can serve it, Ollama otherwise) instead of asking the operator to.
    //
    //  NOTHING IS LOST (the Desk lesson): the per-component controls stay
    //  exactly where they were, and this box HIDES ITSELF once there is nothing
    //  left to do -- it is a shortcut past the scatter, never a replacement.
    //
    //  WHERE THE LINE IS, same as the pill's: starting a local daemon is free
    //  and reversible, so it just happens; DOWNLOADING is multi-gigabyte
    //  CLEARNET traffic (not through Tor), so the total is stated up front and
    //  the whole chain runs only after one explicit confirmation.
    // ------------------------------------------------------------------ //
    async function _aiSetupPlan() {
      // Every fact comes from the server. A failed read returns null so the box
      // hides rather than proposing a plan built on a guess.
      let b, dm;
      try {
        b = await api("/api/llm/backend");
        dm = await api("/api/llm/default-model");
      } catch (e) { return null; }
      const vllm = b.vllm || {};
      const oll = b.ollama || {installed: !!b.ollama_available, running: !!b.ollama_available};
      // THE TARGET IS THE SERVER'S PROVISIONING ANSWER, not a GPU probe read here.
      //
      // It used to be `gpu.available ? "vllm" : "ollama"`, which ignores the operator's
      // explicit choice in Settings entirely -- so switching a GPU machine to Ollama
      // left this card offering to install vLLM, the backend they had just moved away
      // from, while saying nothing about the one that was actually missing. That is the
      // maintainer's own case (2026-08-12: "if a user decides to switch from vLLM to
      // Ollama and the latter is neither detected nor installed, put the setup tool
      // back with the missing engine"). /default-model resolves through
      // _provisioning_backend, which honours the choice.
      const target = dm && dm.backend === "vllm" ? "vllm" : "ollama";
      const steps = [];
      if (target === "vllm" && !vllm.installed) {
        let s = null;
        try { s = await api("/api/llm/vllm/status"); } catch (e) { /* size stays unknown */ }
        steps.push({
          id: "install-vllm",
          label: "Install vLLM",
          size: (s && s.estimated_size_note) || "several GB",
        });
      }
      if (target === "ollama" && !oll.installed) {
        let s = null;
        try { s = await api("/api/llm/install/status"); } catch (e) { return null; }
        steps.push({
          id: "install-ollama",
          label: "Install Ollama",
          size: "",
          scripted: !!(s.platform && s.platform.scripted),
          download_url: (s.platform && s.platform.download_url) || "https://ollama.com/download",
        });
      }
      // THE MODEL STEP IS TRI-STATE, and reading it as a boolean is what kept this card
      // on screen for people who were finished (maintainer 2026-08-12: "when the local
      // AI is properly installed (including ministral download), remove Setup Local AI,
      // it's pointless"). It used to test `models.installed.length` -- the RUNNING
      // daemon's list -- so a stopped Ollama reported nothing and the card offered to
      // re-download a model already on the disk.
      //
      // `installed === null` means the probe could not answer, which is NOT "absent".
      // The honest move there is to propose nothing: a stopped-but-installed backend is
      // already handled by the hero card above, which says so and offers Start. Once it
      // starts, the probe answers and this card comes back if the model really is
      // missing. Offering several GB on an unreadable probe is the trap the store
      // panel's own note names.
      if (dm && dm.artifact && dm.installed === false) {
        steps.push({id: "model", label: "Download the default model",
                    artifact: dm.artifact, size: dm.size || "", note: dm.mechanism_note || "",
                    caveats: dm.caveats || []});
      }
      return {target, steps, backend: b, running: target === "vllm" ? !!vllm.running : !!oll.running};
    }

    // The setup card is drawn bare and held in three parts through ooLiveHtml/ooLive (row 367): the plan, the action
    // and the status line, so a run writing its status never drops the plan's hold. The action's render reads
    // `_aiSetupRunning`, so the button says "Working…" while a run is on and nothing writes into it.
    let _aiSetupRunning = false, _aiSetupAction = null;
    async function loadAiSetup() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("ai-setup-box");
      if (!box || _aiSetupRunning) return;   // never clobber a run's own output
      const plan = await _aiSetupPlan();
      if (!plan || !plan.steps.length) { box.style.display = "none"; box.innerHTML = ""; _aiSetupAction = null; return; }
      const backendName = plan.target === "vllm" ? "vLLM" : "Ollama";
      // macOS/Windows have no scripted Ollama install, so a "one click" button
      // there would be a promise the app cannot keep -- link the real installer.
      const manual = plan.steps.find((s) => s.id === "install-ollama" && !s.scripted);
      _aiSetupAction = () => _aiSetupActionHtml(manual);
      box.style.display = "";
      box.innerHTML =
        `<div class="panel" style="border-color:var(--accent);margin:0 0 10px">` +
        `<div id="ai-setup-plan"></div><div id="ai-setup-action"></div>` +
        `<div id="ai-setup-status" class="hint" style="margin-top:6px"></div></div>`;
      ooLiveHtml($("ai-setup-plan"), () =>
        `<strong>${esc(t("Set up local AI"))}</strong>` +
        `<p class="muted" style="margin:6px 0">` +
        esc(t("This machine will use")) + ` <b>${esc(backendName)}</b>. ` +
        esc(t("Remaining steps:")) + `</p><ul style="margin:4px 0 8px 18px">${_aiSetupRows(plan)}</ul>` +
        `<p class="card-caveat">${esc(t("The downloads go over the clear internet — not through this app's Tor proxy. They happen once; the model then runs fully offline."))}</p>`);
      ooLiveHtml($("ai-setup-action"), _aiSetupAction);
    }
    // the step labels are keys ("Install vLLM", "Download the default model"): drawn through t(), as runAiSetup does
    function _aiSetupRows(plan) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return plan.steps.map((s) => {
        const size = s.size ? ` <span class="muted">(${esc(s.size)})</span>` : "";
        const what = s.id === "model" ? `${esc(t(s.label))} — <code>${esc(s.artifact)}</code>` : esc(t(s.label));
        return `<li>${what}${size}</li>`;
      }).join("");
    }
    function _aiSetupActionHtml(manual) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return manual
        ? `<p><a href="${esc(manual.download_url)}" target="_blank" rel="noopener">${esc(t("Open ollama.com/download ↗"))}</a> ` +
          `<span class="muted">${esc(t("then return here — the rest is one click."))}</span></p>`
        : _aiSetupRunning
          ? `<p><button id="ai-setup-btn" data-on-click="runAiSetup(this)" disabled>${esc(t("Working…"))}</button></p>`
          : `<p><button id="ai-setup-btn" data-on-click="runAiSetup(this)">${esc(t("Set up local AI"))}</button></p>`;
    }
    function _aiSetupActionRedraw() {
      const el = $("ai-setup-action");
      if (el && _aiSetupAction) ooLiveHtml(el, _aiSetupAction);
    }

    async function runAiSetup(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const plan = await _aiSetupPlan();
      if (!plan || !plan.steps.length) { loadAiSetup(); return; }
      // ONE consent for the WHOLE chain, naming every artifact and its size --
      // the same "state the cost before the bytes" rule the per-step buttons
      // follow, asked once instead of three times.
      const lines = plan.steps.map((s) =>
        "• " + (s.id === "model" ? `${s.label}: ${s.artifact}` : s.label) + (s.size ? `  (${s.size})` : ""));
      const modelStep = plan.steps.find((s) => s.id === "model");
      const ok = confirm(
        t("Set up local AI on this machine?") + "\n\n" + lines.join("\n") + "\n\n" +
        t("This downloads over the clearnet — not through Tor.") +
        (modelStep && modelStep.note ? "\n" + modelStep.note : "") +
        (modelStep && modelStep.caveats.length ? "\n\n" + modelStep.caveats.join("\n") : "")
      );
      if (!ok) return;
      // ONE dialog for the WHOLE chain, shown here; the per-step calls below pass
      // alreadyAsked and do not ask again while the network it allowed is still in
      // place. The collector is not started: this allows the install to reach the
      // network, nothing else.
      if (!await ensureAiEgress(t("Set up local AI (downloads several GB over the clear internet)"))) return;
      // Each status line is a render, drawn through ooLive from what the run holds, so it follows a language switch
      // (row 367); the jobs' own progress words are shown as they came.
      const say = (render) => { const status = $("ai-setup-status"); if (status) ooLive(status, render); };
      _aiSetupRunning = true;
      _aiSetupActionRedraw();
      try {
        // The plan is a KNOWN, finite list, so "step i of N" is a real count, not
        // an invented percentage. Within a step we show the job's own reported
        // line and never synthesise a fraction: pip gives no reliable progress
        // figure, and the installer is explicit about never faking one.
        const total = plan.steps.length;
        let idx = 0;
        for (const step of plan.steps) {
          idx += 1;
          const i = idx;
          const head = () => {
            const label = t(step.label || step.id);
            return OOI18N && OOI18N.tf
              ? OOI18N.tf("Step {i} of {n} — {label}", {i, n: total, label})
              : `Step ${i} of ${total} — ${label}`;
          };
          const sayStep = (line) => say(() => (line ? `${head()} · ${line}` : head()));
          sayStep("");
          if (step.id === "install-vllm") {
            // Reuses the existing installer, 409-acknowledgement path included --
            // a resource warning must still be answerable here, not only from the
            // vLLM section's own button.
            const r = await _vllmInstallStart();
            if (!r) { say(() => t("Cancelled.")); return; }   // the operator declined the warning
            // AWAIT the install. Starting it is not finishing it: the POST returns
            // the moment the worker thread is spawned, so the chain used to race
            // straight on to downloading a model into a venv that did not exist
            // yet and starting a server whose backend was still installing.
            const done = await _followJob("/api/llm/vllm/install/status", sayStep);
            if (done.state === "error") {
              // Row 1127: a fixed refusal (the AI install window, airplane mode) is shown in the page's language.
              const why = done.error || done.detail || "";
              say(() => t("vLLM install failed:") + " " + (typeof ooServerText === "function" ? ooServerText(why) : why));
              return;   // never carry on into steps that need the backend
            }
            if (done.state === "cancelled") { say(() => (done.stopped_note ? t(done.stopped_note) : t("Cancelled."))); return; }
          } else if (step.id === "install-ollama") {
            // Ends in the "Install Ollama" box below: elevation is explicit and
            // may need a password this app must never pretend to have.
            say(() => t("Continue in the Install Ollama box below."));
            await prepareOllamaInstall({alreadyAsked: true});
            const installBox = $("llm-install-box");  // it is two sections further down the page than this button
            if (installBox && installBox.scrollIntoView) installBox.scrollIntoView({block: "center"});
            return;
          } else if (step.id === "model") {
            // The chain already took ONE consent covering this download, so the
            // per-button confirm would be a second ask for the same bytes.
            await _installDefaultModel(null, {confirmed: true});
            // Same defect as the vLLM step: this POST only STARTS a multi-GB
            // Hugging Face fetch. Without following it, the chain reported "Done."
            // while gigabytes were still arriving, and then tried to start a
            // server against weights that were not there yet.
            const done = await _followJob("/api/llm/default-model/status", sayStep);
            if (done.state === "error") {
              const why = done.error || done.detail || "";
              say(() => t("Model download failed:") + " " + (typeof ooServerText === "function" ? ooServerText(why) : why));
              return;
            }
            if (done.state === "cancelled") { say(() => (done.stopped_note ? t(done.stopped_note) : t("Cancelled."))); return; }
            // "idle" means the queue was never asked for this artifact -- the install
            // call refused (a missing prerequisite, say) and reported that itself.
            // Carrying on would start a server against weights that are not coming and
            // then print "Done.", which is the one outcome worse than a visible failure.
            if (done.state === "idle") {
              say(() => t("The model download never started — see the message above."));
              return;
            }
          }
        }
        // Free, local, reversible -- so it just happens, per the pill's own rule.
        say(() => t("Starting the local AI…"));
        try { await aiPillStartOrInstall(); } catch (e) { /* the panels report the real state */ }
        say(() => t("Done."));
      } catch (e) {
        const why = e.message || e;
        say(() => t("Setup failed:") + " " + why);
      } finally {
        _aiSetupRunning = false;
        _aiSetupActionRedraw();
        refreshAiPanels();
      }
    }

    // ----------------------------------------------------------------- //
    //  THE ONE LOCAL-AI CARD (2026-08-04 rework)
    //
    //  State, the single action, and the hardware the choice was made from --
    //  replacing a backend panel, a vLLM panel and an Ollama panel that each told
    //  a third of the story. Every fact is read from the server; a failed read
    //  says so rather than rendering a confident blank.
    // ----------------------------------------------------------------- //
    // The frame translates, the data does not: a fixed keyable template with
    // {named} holes, interpolated after lookup. A concatenated fragment ("running
    // on" + a name) cannot be keyed usefully -- word order and agreement differ per
    // language -- which is what OOI18N.tf exists for.
    function _tf(tpl, vars) {
      if (window.OOI18N && OOI18N.tf) return OOI18N.tf(tpl, vars);
      return String(tpl).replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
    }

    function _hwChips(gpu, cap) {
      // The label, the fallback value and every hover are keyed x12 (click-through B16,
      // V8): "Cores" and the two GPU sentences were the English left on a French card.
      // GPU / VRAM / RAM stay as written -- they are the same abbreviations in every locale.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const chip = (label, value, title) =>
        `<span class="pill" title="${esc(title || "")}"><span class="muted">${esc(label)}</span> ${esc(value)}</span>`;
      const out = [];
      if (gpu && gpu.available) {
        out.push(chip("GPU", gpu.name || t("detected"), t("A dedicated GPU was detected, so vLLM can serve here.")));
        // Sizes through the one localised writer (Y9), from bytes: the probe reports
        // MiB (nvidia-smi) and the RAM figure GiB (psutil / 1024**3), the same binary
        // steps `_sizeText` divides by, so the number is unchanged and only the unit's
        // written form follows the UI language. Whole GB for VRAM, as before.
        if (gpu.vram_mb) out.push(chip("VRAM", _sizeText(gpu.vram_mb * 1048576, () => 0), ""));
      } else {
        out.push(chip("GPU", t("none detected"),
          t("No dedicated GPU was found. vLLM needs one; Ollama runs on the CPU.")));
      }
      // Field names read from inference_capability()'s real payload, not assumed:
      // total_ram_gb / cpu_cores / unified_ram_gb. A missing one is omitted rather
      // than rendered as a blank chip.
      if (cap) {
        const ram = cap.total_ram_gb || cap.unified_ram_gb;
        // The method is a FIXED server sentence (backend.py _CAPABILITY_METHOD), keyed.
        if (ram) out.push(chip("RAM", _sizeText(ram * 1073741824, (i, v) => (v % 1 ? 1 : 0)), cap.method ? t(cap.method) : ""));
        if (cap.cpu_cores) out.push(chip(t("Cores"), String(cap.cpu_cores), ""));
      }
      return `<div class="row" style="gap:6px;flex-wrap:wrap;margin-top:6px">${out.join("")}</div>`;
    }

    async function loadAiHero() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("ai-hero");
      if (!box) return;
      let act = null, b = null, health = null;
      try {
        act = await api("/api/llm/activation");
        b = await api("/api/llm/backend");
      } catch (e) {
        _aiHeroRender = null;
        ooLiveHtml(box, () => `<p class="muted">${esc(t("Could not read the local AI state."))}</p>`);
        return;
      }
      try { health = await api("/api/llm/health"); } catch (e) { health = null; }
      const serving = !!(health && health.available);
      if (serving) _aiStartFailure = null;
      // The card is drawn through ooLiveHtml from these reads (row 367), so a language switch redraws it with no request.
      // The failure shown is the one known at this read; `_aiHeroStarting` draws the Start button as "Starting…".
      const fail = act.last_start || (serving ? null : _aiStartFailure);
      _aiHeroRender = () => _aiHeroHtml(act, b, health, fail);
      ooLiveHtml(box, _aiHeroRender);
    }
    let _aiHeroRender = null, _aiHeroStarting = false;
    function _aiHeroRedraw() {
      const box = $("ai-hero");
      if (box && _aiHeroRender) ooLiveHtml(box, _aiHeroRender);
    }
    function _aiHeroHtml(act, b, health, fail) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const name = act.backend === "vllm" ? "vLLM" : "Ollama";
      const serving = !!(health && health.available);
      // THREE states, not two: serving / installed-but-stopped / not set up. The
      // middle one is the whole reason "it won't start" was reported -- collapsing
      // it into "off" is what left the operator with nothing to press.
      let head, action = "";
      if (serving) {
        head = `<span class="ok">●</span> ` +
               esc(_tf("Ready — running on {backend}", {backend: name})) +
               ((health.installed_models || []).length
                  ? ` <span class="muted">${esc(health.installed_models[0])}</span>` : "");
        if (act.backend === "vllm") {
          action = `<button class="ghost" data-on-click="stopVllm(this)">${esc(t("Stop"))}</button>`;
        }
      } else if (act.can_start) {
        head = `<span class="warn">●</span> ` +
               esc(_tf("Installed but not running — {backend}", {backend: name}));
        action = _aiHeroStarting
          ? `<button data-on-click="aiStartNow(this)" disabled>${esc(t("Starting…"))}</button>`
          : `<button data-on-click="aiStartNow(this)">${esc(t("Start the local AI"))}</button>`;
      } else {
        head = `<span class="muted">●</span> ` + esc(t("Not set up on this machine yet"));
      }

      const why = act.chosen_because ? `<div class="hint" style="margin-top:4px">${esc(act.chosen_because)}</div>` : "";
      // A blocker is the actionable half: it names what is missing instead of
      // leaving a dead control and a spinner.
      const blocker = act.blocker
        ? `<div class="card-caveat" style="margin-top:6px">${esc(act.blocker)}</div>` : "";
      // A start that FAILED stays on the card, with the server's own first words.
      // Field report 2026-08-04: "vLLM doesn't seem to start" -- a toast is gone by
      // the time the operator goes looking for the reason, and a path to a log file
      // asks them to go and find it. The HEAD is the right end for a startup failure:
      // vLLM's EngineCore is a CHILD process, so its traceback prints before the
      // parent's stack.
      //
      // `act.last_start` is the SERVER's answer, so it survives a reload and catches a
      // death that happened long after the click (a CUDA OOM well into a model load).
      // The local one covers the moment before the next poll, and the backends whose
      // failures the vLLM-only tri-state cannot see.
      let failed = "";
      if (fail) {
        failed = `<div class="card-caveat" style="margin-top:6px">${esc(fail.detail || "")}`
               + `${fail.log_hint ? " " + esc(fail.log_hint) : ""}</div>`;
        if (fail.server_log_head) {
          failed += `<details style="margin-top:6px"><summary>${esc(t("What the server printed"))}</summary>`
                  + `<pre style="white-space:pre-wrap;overflow-x:auto;max-height:220px;font-size:12px">`
                  + `${esc(fail.server_log_head)}</pre></details>`;
        }
      }
      return `<div style="font-size:15px">${head}</div>` + why + blocker + failed +
        _hwChips(b.gpu || {}, b.hardware || null) +
        (action ? `<div class="row" style="gap:8px;margin-top:8px">${action}</div>` : "");
    }

    //: The last start that did not take, kept until one does. Cleared by loadAiHero
    //: the moment a backend actually serves, so a stale failure can never outlive it.
    let _aiStartFailure = null;

    async function aiStartNow(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The button sits in the held hero card, so it is redrawn as "Starting…" by the card's render (row 367).
      _aiHeroStarting = true; _aiHeroRedraw();
      try {
        const r = await api("/api/llm/activation/start", {method: "POST"});
        _aiStartFailure = (r.ready || r.started) ? null : r;
        if (r.detail) toast(r.detail, (r.ready || r.started) ? "" : "err");
      } catch (e) {
        toast(_apiErrorMessage ? _apiErrorMessage(e) : String(e), "err");
      } finally {
        _aiHeroStarting = false; _aiHeroRedraw();
        // A vLLM engine takes tens of seconds, so re-read a few times rather than
        // painting one snapshot that will be wrong in five seconds.
        [1000, 4000, 12000].forEach(ms => setTimeout(() => { loadAiHero(); loadLlmHealth(); }, ms));
      }
    }

    // Where the weights actually live. CONFIGURED and DETECTED are separate facts:
    // an env var reaches processes this app spawns, so a systemd-managed Ollama keeps
    // its own store, and saying "they are in the app folder" when they are not would
    // leave the operator no way to understand why.
    async function loadAiStore() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("ai-store-box");
      if (!box) return;
      let r = null;
      try { r = await api("/api/llm/model-store"); } catch (e) { _aiStoreRender = null; ooLiveHtml(box, () => ""); return; }
      // Drawn through ooLiveHtml from this read (row 367), so a language switch redraws it with no request. The two
      // move buttons' busy labels come from `_aiStoreBusy`, so a click never writes into the held box.
      _aiStoreRender = () => _aiStoreHtml(r);
      ooLiveHtml(box, _aiStoreRender);
    }
    let _aiStoreRender = null, _aiStoreBusy = null;   // null | "copy" | "reclaim"
    function _aiStoreRedraw() {
      const box = $("ai-store-box");
      if (box && _aiStoreRender) ooLiveHtml(box, _aiStoreRender);
    }
    function _aiStoreHtml(r) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Sizes through the app's ONE size writer (click-through B17, T8): this helper wrote
      // "GB" by hand, so the unit stayed English in every locale and "0.0 GB" was all a
      // few-megabyte store could say. _fmtBytes keys the unit and picks it by magnitude.
      const gb = (n) => (n === null || n === undefined) ? "" : ` <span class="muted">(${esc(_fmtBytes(n))})</span>`;
      let html = `<div>${esc(t("Models are stored in"))} <code>${esc(r.root)}</code></div>`;
      // The path IN USE leads when it is not the app's: printing the configured one
      // (near-empty) beside a size reads as "you have no models" to an operator whose
      // real store holds twenty GB, which is how "the app downloaded them into
      // ~/.ollama" gets discovered by opening a file manager instead of this panel.
      // Each "label: path" through the locale's own separator ("dossier de l'app, inutilisé :"),
      // never an English colon welded after the label (click-through B16, V14).
      if (r.ollama.in_app_folder === false) {
        html += `<div style="margin-top:2px">` + ooLabelHtml("Ollama", `<code>${esc(r.ollama.detected)}</code>`) +
                `${gb(r.ollama.detected_bytes)} <span class="muted">${esc(t("in use"))}</span></div>` +
                `<div class="muted">` + ooLabelHtml(esc(t("app folder, not in use")),
                  `<code>${esc(r.ollama.configured)}</code>`) + `${gb(r.ollama.bytes)}</div>`;
      } else {
        html += `<div style="margin-top:2px">` + ooLabelHtml("Ollama", `<code>${esc(r.ollama.configured)}</code>`) +
                `${gb(r.ollama.bytes)}</div>`;
      }
      html += `<div>` + ooLabelHtml("Hugging Face", `<code>${esc(r.huggingface.configured)}</code>`) +
              `${gb(r.huggingface.bytes)}</div>`;
      // A SPLIT is its own state, and it is the one the operator actually reported
      // ("models did download into ~/.ollama, yet there is another folder containing
      // ollama models in .../data/models/ollama"). It is NOT covered by the note above:
      // when the daemon is measurably reading the app folder, in_app_folder is true and
      // nothing was said at all, so a second folder full of models stayed orphaned with
      // no offer to consolidate. The button belongs to either state.
      if (r.ollama.split_note) {
        html += `<div class="card-caveat" style="margin-top:4px">${esc(r.ollama.split_note)}</div>`;
      }
      if (r.ollama.note) {
        html += `<div class="card-caveat" style="margin-top:4px">${esc(r.ollama.note)}</div>`;
      }
      if (r.ollama.note || r.ollama.split_note) {
        const busy = _aiStoreBusy ? " disabled" : "";
        html += `<div style="margin-top:4px"><button class="ghost tiny" data-on-click="migrateOllamaStore(this)"${busy}>` +
                esc(_aiStoreBusy === "copy" ? t("Copying…") : t("Move them into the app folder")) + `</button>`;
        // The reclaim is a SEPARATE button, and only after a copy has put every model in
        // the app folder. A copy alone does not finish the job the operator asked for --
        // the folder they wanted emptied is still full -- but folding the deletion into
        // the copy would make a destructive step the default, and an interrupted "move"
        // over a multi-GB store is how both copies get lost.
        html += ` <button class="ghost tiny" data-on-click="migrateOllamaStore(this, true)"${busy} ` +
                `title="${esc(t("Deletes only the files confirmed already copied into the app folder. Run the copy first."))}">` +
                esc(_aiStoreBusy === "reclaim" ? t("Deleting…") : t("…then delete the originals")) + `</button></div>`;
      }
      // The background service Ollama's own installer sets up (field report 2026-12-27: "it starts automatically in the
      // background as an admin process I can't control"). The command is shown, never run: it needs administrator rights.
      const svc = r.ollama.service;
      if (svc) {
        html += `<div class="card-caveat" style="margin-top:6px">` +
          esc(svc.at_boot ? t("Ollama is set up as a background service of this computer: it starts with the computer, under its own user.")
                          : _tf("An Ollama started by another user of this computer ({user}) is running.", {user: svc.user})) + " " +
          esc(t("The app cannot stop it, and the models it downloads go to the folder set for it, which may not be the app's.")) + `</div>`;
        if (svc.stop_command) {
          html += `<div style="margin-top:4px">` + esc(t("To let the app run Ollama itself, run this in a terminal, then start the local AI here. It asks for your password. Models already downloaded stay in the service's folder.")) +
            `<pre style="background:var(--bg2);padding:8px;border-radius:6px;font:12px ui-monospace,monospace;white-space:pre-wrap">${esc(svc.stop_command)}</pre></div>`;
        }
      }
      // Weights downloaded before the store moved here are still on the disk. Nothing
      // said so, so a model an operator already had reported "not downloaded" and its
      // start was refused -- which is what "vLLM doesn't seem to start" looked like.
      // No button: an HF cache uses symlinks into its own blobs/, so a copy that is
      // not symlink-aware would silently double the size or break the links. Naming
      // the folder is honest; a move this app has not built and tested would not be.
      if (r.huggingface.note) {
        html += `<div class="card-caveat" style="margin-top:4px">${esc(r.huggingface.note)}`
              + `${gb(r.huggingface.legacy_bytes)}</div>`;
      }
      return html;
    }

    // ---- Uninstall the local AI (maintainer 2026-08-12) --------------------- //
    //
    // THE PLAN IS READ BEFORE THE BUTTON IS DRAWN, and again before it acts, because
    // the plan IS the consent: how much each backend would free, and which pieces this
    // app cannot remove. The Ollama program was installed on the system with
    // administrator rights, so what is offered there is its removal commands, not a
    // button that pretends to run them.
    // Through the app's ONE size writer (row 367): this wrote "GB" by hand, English in every locale.
    function _gbytes(n) {
      return (n === null || n === undefined) ? "" : ` (${_fmtBytes(n)})`;
    }

    async function loadAiUninstall() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("ai-uninstall-box");
      if (!box) return;
      // Drawn through ooLive/ooLiveHtml (row 367). The plan, the checkbox's label and the status line are held one by
      // one, so an uninstall writing its status never drops the plan's hold, and the box (with the operator's tick) is
      // built once per read. The buttons' "Removing…" comes from `_aiUninstallBusy`, read by the plan's render.
      // The last uninstall's answer is drawn by the ONE read that follows it (refreshAiPanels) and then let go, so a
      // later read (another plan, a reinstall) never shows an old "Uninstalled." under it. The render below still holds it,
      // so a language switch repaints it until the next read.
      const status = _aiUninstallStatus;
      _aiUninstallStatus = null;
      let plan = null;
      try { plan = await api("/api/llm/uninstall/plan"); }
      catch (e) { _aiUninstallPlan = null; ooLive(box, () => t("Could not read what is installed.")); return; }
      const installed = plan.installed || [];
      if (!installed.length) {
        _aiUninstallPlan = null;
        // the last uninstall's answer stays under it: it is what says what was kept
        ooLiveHtml(box, () => `<div>${esc(t("Nothing to uninstall — no AI backend is installed on this machine."))}</div>` +
          (status ? `<div class="hint" style="margin-top:6px;white-space:pre-wrap">${esc(status())}</div>` : ""));
        return;
      }
      ooLive(box, null);
      box.innerHTML =
        `<div id="ai-uninstall-plan"></div>` +
        `<label class="small" style="display:block;margin-top:8px">` +
        `<input type="checkbox" id="ai-uninstall-models"> <span id="ai-uninstall-models-l"></span></label>` +
        `<div id="ai-uninstall-status" class="hint" style="margin-top:6px"></div>`;
      _aiUninstallPlan = () => _aiUninstallPlanHtml(plan);
      ooLiveHtml($("ai-uninstall-plan"), _aiUninstallPlan);
      ooLive($("ai-uninstall-models-l"), () => t("also delete the downloaded models in this app's folder"));
      const st = $("ai-uninstall-status");
      if (st && status) { st.style.whiteSpace = "pre-wrap"; ooLive(st, status); }
    }
    let _aiUninstallPlan = null, _aiUninstallBusy = "";   // the JSON of the backends being removed, or ""
    let _aiUninstallStatus = null;   // the last uninstall's answer, a render
    function _aiUninstallRedraw() {
      const el = $("ai-uninstall-plan");
      if (el && _aiUninstallPlan) ooLiveHtml(el, _aiUninstallPlan);
    }
    function _aiUninstallPlanHtml(plan) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      // A button's label: the backend's name is data (translate="no"), "Removing…" while this button's uninstall runs.
      const button = (backends, label) => {
        const key = JSON.stringify(backends), busy = _aiUninstallBusy === key;
        return `<button class="ghost tiny" data-on-click="uninstallAi(${esc(key)}, this)"${_aiUninstallBusy ? " disabled" : ""}>` +
          (busy ? esc(t("Removing…")) : label) + `</button>`;
      };
      const rows = (plan.backends || []).filter((b) => b.installed).map((b) => {
        const name = b.backend === "vllm" ? "vLLM" : "Ollama";
        const size = b.removable ? esc(_gbytes(b.bytes)) : "";
        const why = b.removable ? "" :
          `<div class="card-caveat" style="margin-top:2px">${esc(b.kept_reason || "")}</div>` +
          ((b.manual_removal || []).length
            ? `<pre style="white-space:pre-wrap;overflow-x:auto;font-size:12px;margin:4px 0">${esc(b.manual_removal.join("\n"))}</pre>`
            : "");
        return `<div style="margin-top:6px"><b>${esc(name)}</b>${size}` +
          (b.removable ? "" : ` <span class="muted">— ${esc(t("this app cannot remove it"))}</span>`) +
          `${why}<div style="margin-top:4px">` +
          button([b.backend], esc(tf("Uninstall {backend}", {backend: "\u0001"})).replace("\u0001", () => `<span translate="no">${esc(name)}</span>`)) +
          `</div></div>`;
      }).join("");
      // Offered only when BOTH are here, because that is when it is a different action
      // rather than a second name for the same one.
      const both = plan.both_installed
        ? `<div style="margin-top:8px">${button(["vllm", "ollama"], esc(t("Uninstall both backends")))}</div>` : "";
      const stores = (plan.stores || []).filter((st) => st.exists);
      const storeRows = stores.length
        ? `<div style="margin-top:8px">${esc(t("Downloaded models on this machine:"))}` +
          stores.map((st) =>
            `<div class="muted"><code>${esc(st.path)}</code>${esc(_gbytes(st.bytes))}` +
            // R786: the REASON rides with "kept", so a folder the app will not remove says why.
            (st.removable ? "" : ` — ${esc(st.kept_reason ? ooLabelText(t("kept"), st.kept_reason) : t("kept"))}`) +
            `</div>`).join("") + `</div>`
        : "";
      return `<div>${ooSaidHtml(plan, "method")}</div>` + rows + both + storeRows;
    }

    async function uninstallAi(backends, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // the status line is a render over what this uninstall answered, held through ooLive (row 367)
      // Kept as `_aiUninstallStatus`, so the re-read that follows (refreshAiPanels rebuilds this box) draws it again: the
      // rebuild used to wipe the answer the moment it was written. That read consumes it (loadAiUninstall).
      const say = (render) => {
        _aiUninstallStatus = render;
        const el = $("ai-uninstall-status");
        if (el) { el.style.whiteSpace = "pre-wrap"; ooLive(el, render); }
      };
      const delete_models = !!($("ai-uninstall-models") || {}).checked;
      // Re-read the plan rather than trusting the one the panel was drawn from: it may
      // be minutes old, and the numbers in this confirm are what is being consented to.
      let plan = null;
      try { plan = await api("/api/llm/uninstall/plan"); } catch (e) { plan = null; }
      const wanted = (((plan || {}).backends) || []).filter((b) => backends.indexOf(b.backend) >= 0);
      const lines = wanted.map((b) => {
        const name = b.backend === "vllm" ? "vLLM" : "Ollama";
        return b.removable
          ? `• ${name}${_gbytes(b.bytes)}`
          : `• ${name} — ${b.kept_reason || t("this app cannot remove it")}`;
      });
      if (delete_models) {
        for (const st of (((plan || {}).stores) || [])) {
          if (st.exists && st.removable) lines.push(`• ${st.kind}${_gbytes(st.bytes)} — ${st.path}`);
        }
      }
      if (!confirm(t("Uninstall the local AI? This cannot be undone.") + "\n\n" + lines.join("\n"))) return;
      _aiUninstallBusy = JSON.stringify(backends); _aiUninstallRedraw();
      try {
        const r = await api("/api/llm/uninstall", {
          method: "POST",
          body: JSON.stringify({backends, delete_models, confirm: true}),
        });
        // WHAT WAS KEPT IS REPORTED AS PROMINENTLY AS WHAT WENT. A button that says
        // "Uninstalled." whatever happened would leave an operator believing the
        // program is gone when it is still there and will still be serving next boot.
        const freed = r.freed_bytes ? _gbytes(r.freed_bytes).trim() : "";
        say(() => {
          let msg = r.complete
            ? t("Uninstalled.") + (freed ? " " + freed : "")
            : t("Partly uninstalled.") + (freed ? " " + freed : "");
          if ((r.kept || []).length) {
            msg += "\n" + r.kept.map((k) => `• ${k.what}: ${k.reason || ""}`).join("\n");
          }
          return msg;
        });
      } catch (e) {
        const why = _apiErrorMessage ? _apiErrorMessage(e) : String(e);
        say(() => t("Uninstall failed:") + " " + why);
      } finally {
        _aiUninstallBusy = ""; _aiUninstallRedraw();
        refreshAiPanels();
      }
    }

    async function migrateOllamaStore(btn, reclaim) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const ask = reclaim
        ? t("Delete the originals? Only files already confirmed present in the app folder are removed — anything that was not copied stays. This cannot be undone.")
        : t("Copy the existing models into the app folder? Nothing is deleted — the originals stay where they are until you remove them yourself.");
      if (!confirm(ask)) return;
      // The buttons sit in the held store box: they are redrawn busy by its render, never written into (row 367).
      _aiStoreBusy = reclaim ? "reclaim" : "copy"; _aiStoreRedraw();
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      try {
        const r = await api("/api/llm/model-store/migrate" + (reclaim ? "?reclaim=true" : ""), {method: "POST"});
        // Labelled counts, each locale's own words (row 367): this welded English counts onto every language.
        const n = (x) => fmtNum(x || 0, 0);
        toast(r.ok ? (reclaim
                        ? tf("Done. Copied: {copied} · originals removed: {removed}.", {copied: n(r.copied), removed: n(r.removed)})
                        : tf("Copied: {copied} · already there: {skipped}.", {copied: n(r.copied), skipped: n(r.skipped)}))
                   // Row 1004 (R1009): the content check before removal keeps every original, said in plain words.
                   : (r.why === "content-differs-before-removal"
                        ? (r.removed
                           // more than one source folder: another folder's originals may already be gone (said, never hidden)
                           ? tf("Originals deleted: {removed}. In at least one model folder, a copied file and its original no longer read as the same bytes just before deletion, or one could not be read, so every original in that folder was kept.", {removed: n(r.removed)})
                           : t("Nothing was deleted: just before deletion, a copied model file and its original no longer read as the same bytes, or one could not be read, so every original was kept. Either file may be damaged: check that the model works from its original folder before removing anything."))
                        // Row 1016 (R1060), Windows: a copy could not be held shut to writing and deleting before its check.
                        : r.why === "copy-not-held"
                          ? (r.removed
                             ? tf("Originals deleted: {removed}. In at least one model folder, another program had a copied file open for changing or deleting, or that file was no longer the one the app had checked, so every original in that folder was kept.", {removed: n(r.removed)}) + " " + t("It can also mean that this drive or the system would not let the app hold the copy shut to changes.")
                             : t("Nothing was deleted: just before deletion, another program had a copied model file open for changing or deleting, or that file was no longer the one the app had checked, so every original was kept. Close programs that may use the models folder and try again. If it happens again, check that the model works from its original folder before removing anything.") + " " + t("It can also mean that this drive or the system would not let the app hold the copy shut to changes."))
                          : (r.reason || t("Could not copy the models."))), r.ok ? "" : "err");
      } catch (e) {
        toast(_apiErrorMessage ? _apiErrorMessage(e) : String(e), "err");
      } finally {
        _aiStoreBusy = null; _aiStoreRedraw();
        loadAiStore();
      }
    }

    // The dual-use model list. One button per model; the artifact behind it is
    // whichever build the ACTIVE backend can use. A model with no verified build for
    // that backend renders DISABLED with its reason rather than vanishing.
    //
    // Drawn through ooLive/ooLiveHtml (row 367): the box is built once per read and its head, rows and status line are
    // held one by one, so a language switch repaints them and a download's status writing never drops the rows' hold.
    // A click's "Starting…" comes from `_mcStarting`, read by the rows' render, never written into the held rows.
    // The status line (`_mcStatus`, a render) survives the reads that happen WHILE a download runs, and the one read that
    // follows its end draws it and lets it go, so an old "Done." never sits under a later read.
    let _mcRows = null, _mcStatus = null, _mcFollowing = 0;
    const _mcStarting = new Set();   // the keys whose download is being started or followed
    function _mcRedraw() {
      const el = $("mc-rows");
      if (el && _mcRows) ooLiveHtml(el, _mcRows);
    }
    function _mcSay(render) {
      _mcStatus = render;
      const el = $("mc-status");
      if (el) ooLive(el, render);
    }
    async function loadModelCatalog() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("llm-catalog-box");
      if (!box) return;
      let c = null;
      try { c = await api("/api/llm/models/catalog"); } catch (e) { _mcRows = null; ooLive(box, () => ""); return; }
      const status = _mcStatus;
      if (!_mcFollowing) _mcStatus = null;
      ooLive(box, null);
      box.innerHTML =
        `<div id="mc-head"></div><div id="mc-rows"></div>` +
        `<div class="row" style="gap:8px;margin-top:8px;align-items:center">` +
        `<span id="mc-status" class="hint"></span></div>`;
      ooLiveHtml($("mc-head"), () =>
        `<div style="font-weight:600">${esc(t("Available models"))}</div>` +
        `<div class="hint" style="margin:2px 0 6px">${ooSaidHtml(c, "method")}</div>`);
      _mcRows = () => _modelCatalogRowsHtml(c);
      ooLiveHtml($("mc-rows"), _mcRows);
      const st = $("mc-status");
      if (st && status) ooLive(st, status);
    }
    function _modelCatalogRowsHtml(c) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return (c.models || []).map((m) => {
        const id = "mc-" + m.key;
        // WHERE A BUILD EXISTS AT ALL, shown on every row. Distinct from whether it
        // is usable on the backend running here: "Ollama only" is a fact about the
        // model, "not available for vllm" is a fact about this machine, and a reader
        // needs both to tell a model that was never published for their backend from
        // one that is simply discontinued.
        const only = m.only_label
          ? ` <span class="pill" title="${esc(t("This model has a verified build for one backend only."))}">${esc(t(m.only_label))}</span>`
          : "";
        if (!m.available) {
          // It exists elsewhere -- name where, and the identifier -- so the row is
          // informative rather than just a refusal.
          const elsewhere = m.other_artifact
            ? `<div class="hint"><code>${esc(m.other_artifact)}</code></div>` : "";
          // No control at all, not a DISABLED one. There is nothing here to act on,
          // and a dead tick-box is exactly the "useless element" this pass removes;
          // the row stays because WHY a model is missing is worth reading.
          return `<div class="row" style="gap:10px;align-items:flex-start;opacity:.65;margin:8px 0;` +
            `padding:8px;border:1px solid var(--line);border-radius:8px">` +
            `<span style="flex:1"><b>${esc(m.label)}</b>${only} <span class="muted">— ${esc(_tf("not available for {backend}", {backend: c.backend}))}</span>` +
            elsewhere +
            `<div class="hint">${esc(m.absent_reason || "")}</div></span></div>`;
        }
        // installed === null means the probe could not answer (a stopped daemon
        // genuinely does not know), which is not the same claim as "not installed".
        const bits = [m.size, m.licence, m.verification === "search-verified" ? t("identifier search-verified") : null]
          .filter(Boolean).map(esc).join(" · ");
        // ONE BIG BUTTON PER MODEL, and it DISAPPEARS once it has done its job
        // (maintainer 2026-08-09: "replace small tick boxes with big buttons ...
        // automatically remove useless elements of the UI such as a button to download
        // a model which is already downloaded"). A tick-box plus a shared "Download
        // selected" made choosing one model a two-step gesture and left a live control
        // on a row where there was nothing left to do.
        //
        // `installed === null` keeps its OWN answer rather than being folded into
        // either: a stopped daemon cannot tell us, and offering a download is the
        // honest move there -- downloading something already present is harmless,
        // whereas hiding the button on a guess would strand the operator.
        const busy = _mcStarting.has(m.key);
        const action = m.installed === true
          ? `<span class="pill ok">${esc(t("Downloaded"))}</span>`
          : `<button data-mckey="${esc(m.key)}"${busy ? " disabled" : ""} data-on-click="installOneModel(${esc(JSON.stringify(m.key))}, this)">` +
            `${esc(busy ? t("Starting…") : t("Download"))}</button>` +
            (m.installed === null
              ? ` <span class="hint">${esc(t("already present? — could not read"))}</span>` : "");
        // Row 612 (R903(2)): on the disk, but files it needs are not (a restore left them out, or a shard its index
        // names is missing). Never "Downloaded"; the Download button above stays, and the files are named.
        const gap = Array.isArray(m.incomplete_files) ? m.incomplete_files : [];
        const gapNames = gap.slice(0, 5).map((g) => String((g && g.file) || "")).join(", ") + (gap.length > 5 ? ", …" : "");
        // Row 618: under a revision pin on another revision than the one the server opens, a download cannot complete
        // the model, so the line says what will work instead of "download it again".
        const gapArgs = {n: m.incomplete_count || gap.length, files: gapNames};
        const gapText = m.pin_blocks_completion
          ? _tf("{n} of its files are not on this computer ({files}). A revision pin is set (OO_MODEL_REVISION), and a download of the pinned revision cannot complete it. Remove that setting, restart the app, then download it again.", gapArgs)
          : _tf("{n} of its files are not on this computer ({files}): a restore left them out or they are missing. Download it again to complete it.", gapArgs);
        const gapLine = gap.length
          ? ` <span class="pill warn">${esc(t("Incomplete"))}</span>` +
            `<div class="hint">${esc(gapText)}</div>`
          : "";
        return `<div class="row" id="${esc(id)}" style="gap:10px;align-items:flex-start;margin:8px 0;` +
          `padding:8px;border:1px solid var(--line);border-radius:8px">` +
          `<span style="flex:1"><b>${esc(m.label)}</b>` +
          `${m.is_default ? ` <span class="pill">${esc(t("default"))}</span>` : ""}${only}${gapLine}` +
          `<div class="hint"><code>${esc(m.artifact)}</code>${bits ? " · " + bits : ""}</div>` +
          (m.summary ? `<div class="hint">${esc(m.summary)}</div>` : "") + `</span>` +
          `<span style="flex:0 0 auto;white-space:nowrap">${action}</span></div>`;
      }).join("");
    }

    // One model, one click. Shares the SAME endpoint and the same egress consent as the
    // multi-key path it replaces -- only the gesture changed, not the contract.
    async function installOneModel(key, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!await ensureAiEgress(t("Download local models (over the clear internet)"))) return;
      if (_mcStarting.has(key)) return;   // already being started or followed
      _mcStarting.add(key); _mcFollowing++; _mcRedraw();
      // A status no read will follow (a refusal, a failure) is drawn where it is and not kept for a later read.
      let reread = false;
      try {
        const r = await api("/api/llm/models/install",
          {method: "POST", body: JSON.stringify({keys: [key]})});
        for (const ref of (r.refused || [])) {
          toast(`${ref.label || ref.key}: ${ref.reason || t("refused")}`, "err");
        }
        if (r.action === "nothing_to_do") {
          _mcSay(() => t("Nothing to download — it was refused."));
          return;
        }
        const queued = (r.queued || []).join(", ");
        _mcSay(() => t("Downloading:") + " " + queued);
        if (r.backend === "ollama") _llmPullStartPoll();
        const st = await _followJob(
          "/api/llm/models/install/status?backend=" + encodeURIComponent(r.backend || ""),
          (m) => _mcSay(() => t(m)));   // a bare job state ("running") is a key; a server detail is returned as is
        const detail = st.detail || "";
        _mcSay(st.state === "error"
          ? () => t("Download failed:") + " " + detail
          : st.stopped_note ? () => t(st.stopped_note)
            : detail ? () => detail : () => t("Done."));
        reread = true;
      } catch (e) {
        const msg = (e && e.message) || String(e);
        _mcSay(() => t("Download failed:") + " " + msg);
      } finally {
        _mcStarting.delete(key); _mcFollowing--;
        if (!reread && !_mcFollowing) _mcStatus = null;
        _mcRedraw();
      }
      if (!reread) return;
      // Repaint so the finished row loses its button and the picker gains the model; that read draws the status above.
      loadModelCatalog();
      loadLlmModels();
    }

    function refreshAiPanels() {
      loadAiHero(); loadAiStore(); loadModelCatalog(); syncAiCoordinator();
      loadAiSetup(); loadAiBackendPanel(); loadVllmStatusPanel();
      loadOllamaInstall(); loadLlmModels(); loadLlmHealth(); loadCustomModelBox();
      loadAiUninstall();
    }

    // A load that started BEFORE the operator's last pick holds the OLD stored value: letting it set the
    // select flipped the pick back for about a second until the load that follows the save corrected it
    // (measured in Chromium, the 2026-10-06 sweep). Each pick counts; a load only writes the select when
    // no pick happened since it started AND no save is still in flight (two quick picks: the first save's
    // reload can reach the server before the second save and would write the older value); and a save that
    // LANDED counts as a pick too, so every load that began before it is stale however late it answers.
    let _aiBackendPicks = 0;
    let _aiBackendSaving = 0;

    // Drawn through ooLiveHtml (row 367): the panel is a render over the status this read got, so a language switch
    // repaints it. A click's "Launching…" and the disabled Ollama buttons come from `_ollBusy`, read by the render; the
    // override box keeps the operator's live tick on a repaint (only a fresh read draws the server's value).
    let _abRender = null, _abFresh = false, _ollBusy = "";   // "" | "launch" | "release" | "stop"
    function _abRedraw() {
      const box = $("ai-backend-box");
      if (box && _abRender) ooLiveHtml(box, _abRender);
    }
    async function loadAiBackendPanel() {
      const picksAtStart = _aiBackendPicks;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("ai-backend-box");
      const sel = $("ai-backend-select");
      if (!box) return;
      // A load that a pick or a save overtook paints NOTHING (row 15): skipping only the select
      // left it rewriting the "Active backend" line and the override box from the old stored
      // value. The load that follows every save repaints the whole panel, so nothing is lost.
      const stale = () => picksAtStart !== _aiBackendPicks || _aiBackendSaving !== 0;
      try {
        const b = await api("/api/llm/backend");
        if (stale()) return;
        _abRender = () => _aiBackendHtml(b);
        _abFresh = true;
        ooLiveHtml(box, _abRender);
        if (sel) sel.value = b.stored_override || "auto";
      } catch (e) {
        if (stale()) return;
        _abRender = null;
        ooLiveHtml(box, () => `<p class="muted">${esc(t("Could not read the backend status."))}</p>`);
      }
    }
    function _aiBackendHtml(b) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const fresh = _abFresh; _abFresh = false;
      const gpu = b.gpu || {};
      const vllm = b.vllm || {};
      // Ollama is now reported as two INDEPENDENT facts (installed / running), so
      // "installed but stopped" is finally a state the UI can see. Older payloads
      // carried only `ollama_available`; fall back to it so a stale server still
      // renders truthfully rather than claiming "not installed".
      const oll = b.ollama || {installed: !!b.ollama_available, running: !!b.ollama_available,
                               can_launch: false};
      // Row 234: a refused address was never contacted, so "not running" would be a claim nobody measured.
      const ollTxt = oll.refused
        ? (oll.installed ? t("installed, not contacted") : t("not installed, not contacted"))
        : oll.installed
          ? (oll.running ? t("installed, running") : t("installed, not running"))
          : t("not installed");
      // HARDWARE SUITABILITY (2026-07-30). `hw` may be absent from an older
      // server payload — render nothing then, rather than claiming a verdict.
      const hw = b.hardware;
      let hwHtml = "";
      if (hw && typeof hw.practical === "boolean") {
        // A repaint keeps the operator's live tick: the save it started repaints from the server's answer.
        const live = $("ai-hw-override");
        const chk = (!fresh && live ? live.checked : hw.override_requested) ? " checked" : "";
        const line = hw.practical
          ? (hw.overridden
              // Practical ONLY because the operator forced it: say so plainly, so
              // an override is never mistaken for a hardware pass.
              ? `<p class="card-caveat">${esc(t("AI features are enabled by your override, not by this hardware."))} ${ooSaidHtml(hw, "reason")}</p>`
              : `<p class="hint">${esc(t("Hardware:"))}${hw.name ? " " + esc(hw.name) + " —" : ""} ${ooSaidHtml(hw, "reason")}</p>`)
          : `<p class="card-caveat">${esc(t("AI features are off by default on this hardware."))} ${ooSaidHtml(hw, "reason")}</p>`;
        // RULING 15 (2026-07-31): the tier between "refused" and "fine" -- a
        // CPU-only machine, a thin-VRAM card, a small unified-memory Mac. These
        // are EXPECTATIONS, not refusals, and this is the ONE place on the tab
        // that states them: the maintainer's review found the same "no GPU"
        // sentence repeated in four separate boxes, which reads as nagging and
        // buries the one statement that carries the actual consequence.
        const warns = (hw.warnings || []).length
          ? `<ul class="hint" style="margin:4px 0 4px 18px">` +
            hw.warnings.map((w) => `<li>${esc(w)}</li>`).join("") + `</ul>`
          : "";
        hwHtml = line + warns +
          `<p><label><input type="checkbox" id="ai-hw-override"${chk}` +
          ` data-on-change="setAllowImpracticalHw(this.checked)"> ` +
          `${esc(t("Run local AI anyway on this hardware"))}</label>` +
          ` <span class="muted">${esc(t("Your choice always wins — this is a default, never a block."))}</span></p>` +
          `<p class="hint">${ooSaidHtml(hw, "method")} ${ooSaidHtml(hw, "caveat")}</p>`;
      }
      return (
        `<p><b>${esc(t("Active backend:"))}</b> ${esc(b.backend)} <span class="muted">— ${ooSaidHtml(b, "reason")}</span></p>` +
        // The GPU is named here only when there IS one -- its absence is stated
        // ONCE, in the hardware block below, with the consequence attached.
        // (Repeating "not detected" here made it the first of four identical
        // sentences on this tab; maintainer review, 2026-07-31.)
        `<p class="hint">${gpu.available ? "GPU: " + esc(gpu.name || "detected") + " &middot; " : ""}` +
        `vLLM: ${vllm.installed ? "installed" : "not installed"}` +
        `${vllm.installed ? (vllm.running ? ", running" : ", not running") : ""}` +
        ` &middot; Ollama: ${esc(ollTxt)}</p>` +
        // Row 234: an OO_OLLAMA_URL on another computer is refused by the rule every local-AI call obeys; the app
        // neither contacts it nor starts a local Ollama for it, and says so here instead of a silent "not running".
        (oll.refused
          ? `<p class="card-caveat">${esc(t("This Ollama address is not on this computer, so the app does not contact it and does not start Ollama for it. The local AI only talks to this computer: set OO_OLLAMA_URL to 127.0.0.1, localhost or ::1."))}</p>`
          : "") +
        // A LAUNCH control, offered precisely when the software is present but not
        // answering (maintainer 2026-07-29). Shown only when it is honest to show:
        // `can_launch` is decided server-side so the rule lives in one place, and a
        // backend that is absent gets the install box instead, never a Launch button
        // that could only fail.
        (oll.can_launch
          ? `<p><button class="btn"${_ollBusy ? " disabled" : ""} data-on-click="launchOllama(this)">${esc(_ollBusy === "launch" ? t("Launching…") : t("Launch Ollama"))}</button>` +
            ` <span class="muted">${esc(t("starts the local Ollama service"))}</span></p>`
          : "") +
        // FREE THE GPU / STOP (the routes had no button). Release works on any running daemon and stops nothing; Stop only
        // on one this app started (can_stop is decided server-side). A summary or translation run in flight pauses first.
        (oll.running
          ? `<p><button class="tiny secondary"${_ollBusy ? " disabled" : ""} title="${esc(t("Ollama unloads its models and keeps running; the next request loads one again. A running summary or translation run pauses first."))}"` +
            ` data-on-click="releaseOllama(this)">${esc(t("Free the GPU"))}</button>` +
            (oll.can_stop
              ? ` <button class="tiny secondary"${_ollBusy ? " disabled" : ""} title="${esc(t("Stops the Ollama this app started. A running summary or translation run pauses first."))}"` +
                ` data-on-click="stopOllama(this)">${esc(t("Stop Ollama"))}</button>`
              : "") + `</p>`
          : "") +
        (b.vllm_can_launch
          ? `<p class="hint">${esc(t("vLLM is installed but not running — use Start in the vLLM section below."))}</p>`
          : "") +
        // V4: selection != capability. When neither backend can serve a request,
        // say so where the decision is disclosed, in the theme-aware caveat colour
        // (invariant #23's var(--caveat), AA-verified on all 17 themes).
        (b.no_backend
          ? `<p class="card-caveat">${esc(t("No AI backend is reachable right now — install or start one below."))}</p>`
          : "") +
        // HARDWARE SUITABILITY (2026-07-30, maintainer-ruled). Disclosed in BOTH
        // directions — never a silent block, never a silent enable — beside the
        // checkbox that reverses it. The caveat colour is invariant #23's
        // var(--caveat) (AA-verified on all 17 themes).
        hwHtml);
    }

    async function setAllowImpracticalHw(on) {
      // The operator's explicit "run it anyway" (2026-07-30). Loopback settings
      // PUT only — no egress, so never ensureOnline-gated (same class as the
      // top-bar rate knob). Repaints from the SERVER's re-computed verdict rather
      // than assuming the flip took, and refreshes the pill so its third state
      // (impractical vs offline) updates immediately.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        await api("/api/settings", {
          method: "PUT",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({llm_allow_impractical_hw: !!on}),
        });
        toast(on ? t("Local AI enabled on this hardware.") : t("Local AI back to the default for this hardware."));
      } catch (e) {
        toast(_failMsg("AI: {error}", e), "err");
      }
      loadAiBackendPanel();
      loadLlmHealth();
    }

    async function launchOllama(btn) {
      // Immediate feedback, then the REAL outcome from the server -- never an
      // optimistic green. The backend waits for the daemon to actually answer and
      // says so honestly if it did not, so a slow start reads as "still starting"
      // rather than as a ready server the next call would find unreachable.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The button sits in the held backend panel: it is redrawn busy by the panel's render, never written into (row 367).
      _ollBusy = "launch"; _abRedraw();
      try {
        const r = await api("/api/llm/ollama/start", {method: "POST"});
        if (r.started && r.ready) toast(t("Ollama is running."));
        else if (r.started) toast(r.note || t("Ollama was launched — it may still be starting."));
        else toast(t("Ollama was already running."));
      } catch (e) {
        toast(_failMsg("Ollama: {error}", e), "err");
      } finally {
        _ollBusy = ""; _abRedraw();
      }
      loadAiBackendPanel();
      loadLlmHealth();
    }

    // Free the GPU / Stop Ollama. The server pauses a running queued run after its article and acts then (R669);
    // its reply says which happened.
    async function _ollamaAct(btn, url, doneMsg) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _ollBusy = url.endsWith("/stop") ? "stop" : "release"; _abRedraw();
      try {
        const r = await api(url, {method: "POST"});
        if (r.deferred) toast(t("The running summary or translation run pauses first; the model is freed then. Resume it in the task manager."));
        else if (r.reason && !r.stopped && !(r.released || []).length) toast(t(r.reason));
        else toast(t(doneMsg));
      } catch (e) {
        toast(_failMsg("Ollama: {error}", e), "err");
      } finally {
        _ollBusy = ""; _abRedraw();
      }
      loadAiBackendPanel();
      loadLlmHealth();
    }
    function releaseOllama(btn) { return _ollamaAct(btn, "/api/llm/ollama/release", "Ollama released the GPU."); }
    function stopOllama(btn) { return _ollamaAct(btn, "/api/llm/ollama/stop", "Ollama stopped."); }

    async function setAiBackend(value) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _aiBackendPicks++;
      _aiBackendSaving++;
      try {
        await api("/api/settings", {method: "PUT", body: JSON.stringify({llm_backend: value})});
        toast(t("AI backend preference saved."));
      } catch (e) { toast(_failMsg("Backend: {error}", e), "err"); }
      finally { _aiBackendSaving--; _aiBackendPicks++; }  // a landed save invalidates every load that began before it
      loadAiBackendPanel();
      loadLlmHealth();
    }

    /** The plain-language notes under the vLLM server-log view: what the shown text leaves out and where a complete copy is.
     *  Pure (status payload in, strings out) so a node test drives the real function. */
    function vllmLogNotes(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const lg = (s && s.server_log) || {};
      const o = (s && s.start_outcome) || {};
      const out = [];
      if (lg.available && lg.scanned_whole === false) {
        out.push(t("The middle of this log was not read, because the log is large and this view refreshes often."));
      }
      if (lg.tail_note) out.push(String(lg.tail_note));
      if (lg.held_back_note) out.push(String(lg.held_back_note));
      if (o.preserved_log_path) out.push(t("A complete copy of this failed start, with the passphrase taken out:") + " " + o.preserved_log_path);
      else if (o.preserved_log_pending) out.push(String(o.preserved_log_reason));
      else if (o.preserved_log_reason) out.push(t("No complete copy of this failed start:") + " " + o.preserved_log_reason);
      return out;
    }

    // Drawn through ooLive/ooLiveHtml (row 367). The status box is a render over the status this read got. The install
    // box is built once per read with its sentence, button, cost and progress held one by one, so the cost line and the
    // progress writing never drop the button's hold; the button's "Starting the install…" comes from `_vllmInstalling`.
    // The progress line (`_vllmProgress`, a render) survives the reads made WHILE an install runs, and the one read that
    // follows its end draws it and lets it go.
    let _vllmInstalling = false, _vllmProgress = null, _vllmInstallBtn = null;
    function _vllmInstallRedraw() {
      const el = $("vllm-install-btn");
      if (el && _vllmInstallBtn) ooLiveHtml(el, _vllmInstallBtn);
    }
    function _vllmSay(render) {
      _vllmProgress = render;
      const el = $("vllm-install-progress");
      if (el) ooLive(el, render);
    }
    async function loadVllmStatusPanel() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("vllm-status-box");
      const installBox = $("vllm-install-box");
      if (!box) return;
      try {
        const s = await api("/api/llm/vllm/status");
        const progress = _vllmProgress;
        if (!_vllmInstalling) _vllmProgress = null;
        ooLiveHtml(box, () => _vllmStatusHtml(s));
        if (!s.installed) {
          if (!installBox) return;
          installBox.style.display = "";
          ooLive(installBox, null);
          if (!s.gpu || !s.gpu.available) {
            // States the CONSEQUENCE, not the detection: "no GPU" is said once, at
            // the top of this tab (maintainer review 2026-07-31). What is genuinely
            // needed here is why vLLM is not offered and what serves instead.
            ooLiveHtml(installBox, () =>
              `<p class="muted">${esc(t("vLLM needs a dedicated NVIDIA GPU, so it is not offered on this machine — installing it would put several GB into a backend that could never serve here. Ollama, above, is the path that works: local inference runs on the CPU."))}</p>`);
          } else {
            installBox.innerHTML =
              `<p class="muted">vLLM is not installed. This downloads ${esc(s.estimated_size_note || "several GB")} ` +
              `(vLLM + torch + the CUDA runtime) into a dedicated venv — never the app's own environment.</p>` +
              `<span id="vllm-install-btn"></span>` +
              ` <span id="vllm-install-cost" class="muted"></span>` +
              `<div id="vllm-install-progress" class="hint" style="margin-top:6px"></div>`;
            _vllmInstallBtn = () => _vllmInstallBtnHtml(s);
            ooLiveHtml($("vllm-install-btn"), _vllmInstallBtn);
            const pr = $("vllm-install-progress");
            if (pr && progress) ooLive(pr, progress);
            _vllmInstallCost();
          }
        } else if (installBox) {
          installBox.style.display = "none";
        }
        // (A `#vllm-start-btn` was given its disabled state and its reason here. No such element exists any more: it
        // went with `startVllm`, retired 2026-09-07 (PRH-09, below), and the Local AI card starts the backend now.)
      } catch (e) {
        ooLiveHtml(box, () => `<p class="muted">${esc(t("Could not read vLLM status."))}</p>`);
      }
    }
    function _vllmInstallBtnHtml(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      // The pinned version is data, outside the translated words.
      return _vllmInstalling
        ? `<button disabled>${esc(t("Starting the install…"))}</button>`
        : `<button data-on-click="installVllm(this)">${esc(t("Install vLLM"))}` +
          (s.verified_version ? ` (<span translate="no">${esc(s.verified_version)}</span>)` : "") + `</button>`;
    }
    function _vllmStatusHtml(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const parts = [];
      parts.push(s.installed ? "installed" : "not installed");
      if (s.installed) parts.push(s.running ? "running" : "not running");
      // GPU presence is NOT restated here. It is one of the four repetitions the
      // maintainer's 2026-07-31 review flagged, and the hardware block at the top
      // of this tab already states it once with its consequence. What this
      // section owes the operator is why ITS controls are unavailable, which the
      // install box and the Start button's title say directly.
      // The last start's own output, shown exactly when it is needed: installed but
      // not running (field report 2026-07-29 — a start that failed on a bad model id
      // or a CUDA OOM previously died with its reason discarded, leaving only a
      // permanent "not running").
      //
      // BOTH ENDS are rendered, in reading order (field report 2026-08-02). Only the
      // tail was shown, on the assumption that a CUDA OOM puts the numbers at the
      // end — true when a running server dies, false for a startup failure, where
      // vLLM's EngineCore child prints the reason FIRST and the parent then dumps
      // ~20 KB ending in "See root cause above". The operator's log was 29,855 bytes
      // and the reason sat in the 21,855 that were not shown.
      const lg = s.server_log || {};
      // What the log view does NOT show, said where it is read (the server states each one; the three that are
      // plain facts about the view are translated here).
      const notes = vllmLogNotes(s).map((n) => `<p class="muted">${esc(n)}</p>`).join("");
      const gap = lg.elided_bytes > 0
        ? `<p class="muted">${esc(OOI18N && OOI18N.tf
            ? OOI18N.tf("… {n} bytes not shown …", {n: fmtNum(lg.elided_bytes, 0)})
            : `… ${lg.elided_bytes} bytes not shown …`)}</p>`
        : "";
      const pre = (txt) => `<pre style="max-height:16em;overflow:auto;white-space:pre-wrap">${esc(txt)}</pre>`;
      const logBlock = (s.installed && !s.running && lg.available && ((lg.head || "") + (lg.tail || "")).trim())
        ? `<details style="margin-top:6px"><summary>${esc(t("Why it is not running — last server output"))}</summary>` +
          (lg.head ? pre(lg.head) + gap : "") +
          pre(lg.tail || "") +
          (lg.truncated ? `<p class="muted">${esc(t("Truncated — full log:"))} ${esc(lg.path || "")}</p>` : "") +
          notes +
          `</details>`
        : "";
      // R688: a server that answers but is neither vLLM nor a known relay gets the text, and the app cannot see where
      // that server sends it. Said here, only when such a server is the one configured; a known relay is named as
      // refused before the first generation is.
      const kindNote = s.server_kind === "other"
        ? `<p class="muted">${esc(t("The server at this address does not say it is vLLM. This app cannot see whether it sends your text to another computer."))}</p>`
        : s.server_kind === "relay"
          ? `<p class="muted">${esc(t("The server at the vLLM address lists its models as owned by OpenAI or LiteLLM, which is how a proxy to an online service describes itself, so it is refused: the text you give it could leave the machine. Point the vLLM address at a model running on this computer."))}</p>`
          : "";
      // R762: an address on another computer is refused by the same rule as every local-AI call, and the app
      // does not contact it; said here, where the address is shown, instead of a silent "not running".
      // R767: a name that is local only if the hosts file says so (ip6-localhost, localhost.localdomain) is refused
      // too, and the note names the address to use instead.
      const occ = s.port_occupant || {};
      const refusedNote = occ.state !== "refused" ? ""
        : occ.use_instead
          ? `<p class="card-caveat">${esc(t("This vLLM address uses a name that is on this computer only if its hosts file says so; otherwise it is looked up on the internet, so the app does not contact it. Use this address instead:"))} <code>${esc(occ.use_instead)}</code></p>`
          : `<p class="card-caveat">${esc(t("This vLLM address is not on this computer, so the app does not contact it. The local AI only talks to this computer: set OO_VLLM_URL to 127.0.0.1, localhost or ::1."))}</p>`;
      return `<p class="hint">${esc(parts.join(" · "))} &middot; ${esc(s.base_url || "")}</p>` + refusedNote + kindNote + logBlock;
    }

    // What the install would cost THIS machine, measured, beside the button BEFORE the click (#14e's spirit): one line,
    // the details one hover away. Read-only and local (the preflight opens no connection).
    async function _vllmInstallCost() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, o) => s.replace(/\{(\w+)\}/g, (m, k) => (o && o[k] != null) ? String(o[k]) : m));
      const el = $("vllm-install-cost");
      if (!el) return;
      try {
        const pf = await api("/api/llm/vllm/install/preflight");
        // held (row 367): the line's words follow a language switch; the hover is the server's own details
        ooLive(el, () => vllmCostLine(pf, t, tf));
        el.title = [].concat(pf.blocking || [], pf.warnings || [], pf.notes || []).map((w) => w.detail || w.check).join("\n\n");
      } catch (e) { ooLive(el, () => ""); }
    }
    /** The one cost line. Pure (preflight in, string out). A figure that was not measured is not shown. */
    function vllmCostLine(pf, t, tf) {
      const parts = [];
      const d = (pf && pf.disk) || {}, r = (pf && pf.ram) || {};
      if (d.measured) parts.push(tf("{free} GB free, needs {floor} GB", {free: d.free_gb, floor: d.floor_gb}));
      if (r.measured) parts.push(tf("{ram} GB RAM", {ram: r.total_gb}));
      const head = (pf && (pf.blocking || []).length) ? t("Cannot install here:")
        : (pf && (pf.warnings || []).length) ? t("Low resources:") : "";
      return (head ? head + " " : "") + parts.join(" · ");
    }

    // The install endpoint answers 409 with a machine-readable detail when the
    // resource preflight WARNS (low RAM / a RAM-backed unpack area). That is a
    // "state the cost, then let the operator decide" refusal, not a dead end --
    // without this the button is unclickable forever on exactly the machines the
    // preflight exists to warn (verified: a 6.03 GB host warns on every click).
    // A BLOCKING refusal (acknowledgeable:false) is never offered an override.
    async function _vllmInstallStart() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        return await api("/api/llm/vllm/install", {method: "POST", body: JSON.stringify({})});
      } catch (e) {
        const d = e && e.detail;
        if (!(e.status === 409 && d && typeof d === "object" && d.acknowledgeable)) throw e;
        const warnings = (d.warnings || []).map(w => "• " + (w.detail || w.check)).join("\n\n");
        const ok = confirm(
          (d.error || t("This machine is below a resource floor for a vLLM install.")) +
          "\n\n" + warnings + "\n\n" +
          t("Install anyway? The download is several GB and cannot be resumed if it fails."));
        if (!ok) return null;
        return await api("/api/llm/vllm/install",
          {method: "POST", body: JSON.stringify({acknowledge_low_resources: true})});
      }
    }

    // Follow a BackgroundJob to its END, reporting every progress line.
    //
    // WHY THIS EXISTS (field report 2026-08-01: "clicking install just changes the
    // button colour, users are left with no information whether the install is
    // really ongoing"): POST-ing a job endpoint only SPAWNS the worker thread and
    // returns at once. A caller that awaits the POST has started the work, not
    // finished it -- so it can neither show progress nor know the outcome. Both
    // multi-GB steps in the setup chain did exactly that.
    //
    // Resolves to the terminal status. Never throws for a job that merely FAILED --
    // the caller must be able to distinguish "failed" from "the poll itself broke",
    // so a failed job returns its status and a broken poll rejects.
    async function _followJob(statusUrl, onDetail) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let misses = 0;
      for (;;) {
        await new Promise((r) => setTimeout(r, 3000));
        let st;
        try {
          st = await api(statusUrl);
          misses = 0;
        } catch (e) {
          // A transient blip must not abandon a job that is still running and
          // still costing the operator bandwidth. Give up only on a sustained
          // outage, and say so rather than silently reporting success.
          if (++misses >= 5) throw new Error(t("Lost contact with the job.") + " " + (e.message || e));
          continue;
        }
        if (onDetail) {
          // A pull's line arrives with its keyed frame, so it is written in the page's language, percentage first.
          const line = st.detail_i18n
            ? (st.detail_model ? st.detail_model + " · " : "") + (st.percent == null ? "" : ooLtrIsolate(st.percent + "%") + " · ") + _framedText(st.detail, st.detail_i18n, st.detail_vars, t)
            : st.detail || st.state || "";
          if (line) onDetail(line);
        }
        if (st.state && st.state !== "running") return st;
      }
    }

    async function installVllm(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_vllmInstalling) return;
      // The button sits in a held node: it is redrawn busy by its render, never written into (row 367). The progress
      // line is a held render too, kept for the read that follows the install's end (`_vllmSay`).
      _vllmInstalling = true; _vllmInstallRedraw();
      let reread = false;
      try {
        // Was `await ensureOnline(...)` with the RESULT DISCARDED -- every sibling
        // call site does `if (!await ...) return;`, so declining the consent here
        // did not stop the install: it carried on to the backend, which refused,
        // and the operator saw "I clicked Stay offline and it tried anyway".
        // Fixed while switching to the egress window (collector stays stopped).
        if (!await ensureAiEgress(t("Install vLLM (downloads several GB over the clear internet)"))) {
          _vllmSay(() => t("Install cancelled."));
          return;
        }
        const started = await _vllmInstallStart();
        if (started === null) {  // the operator declined the resource warning
          _vllmSay(() => t("Install cancelled."));
          return;
        }
        _vllmSay(() => t("Installing — this can take several minutes…"));
        await _followJob("/api/llm/vllm/install/status", (m) => _vllmSay(() => t(m)));   // as in installOneModel
        reread = true;
      } catch (e) {
        const msg = (e && e.message) || String(e);
        _vllmSay(() => t("Failed:") + " " + msg);
      } finally {
        _vllmInstalling = false;
        if (!reread) _vllmProgress = null;
        _vllmInstallRedraw();
      }
      if (!reread) return;
      loadVllmStatusPanel();
      loadModelCatalog();  // the download button unblocks once vLLM exists
    }

    // RETIRED 2026-09-07 (PRH-09, resolved as RETIRE rather than the recorded
    // "prefill it"). `startVllm` read a model id out of `#vllm-model-input` -- an
    // element that exists NOWHERE in the tree -- so the read yielded "" and the
    // function's own guard toasted "Enter a model id first." on every possible click.
    // It had no callers either: the 2026-08-04 maintainer rework ("much more simple and
    // intuitive ... vLLM and Ollama installers should be fused together and
    // automatically installed based on hardware") made the Local AI card THE one
    // control, and it starts through `/api/llm/activation/start`, which decides the
    // backend server-side. So the inventory item read as a papercut ("the field is
    // never prefilled from the stored llm_model_vllm") and was really a dead function
    // reading a dead id.
    //
    // WHY NOT BUILD THE FIELD. Adding a model input plus a second start button beside
    // the fused card would put TWO surfaces in charge of which backend starts with
    // which model -- the routing-vs-provisioning confusion that shipped a field bug two
    // days before the fusion, and the reason the fusion happened. The operator's own
    // model still has its home: Settings -> Advanced -> AI -> "Run your own model",
    // which is where the one-model ruling asks for it.
    //
    // `POST /api/llm/vllm/start` is UNCHANGED and still reachable (activation calls
    // `start()` directly); only this unreachable caller is gone.

    async function stopVllm(btn) {
      if (btn) btn.disabled = true;
      try {
        await api("/api/llm/vllm/stop", {method: "POST", body: JSON.stringify({})});
        loadVllmStatusPanel();
        loadLlmHealth();
      } catch (e) { toast(_failMsg("Stop: {error}", e), "err"); }
      finally { if (btn) btn.disabled = false; }
    }

    function _llmMethodNote(method) {
      if (!method || !method.parts || method.parts < 2) return "";
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : null;
      const key = method.mode === "hierarchical"
        ? "Hierarchical summary over {n} parts — each part was summarised, then those summaries were summarised together."
        : "Translated in {n} parts — the article was split at paragraph boundaries and every part was translated.";
      const txt = tf ? tf(key, {n: method.parts}) : key.replace("{n}", () => method.parts);
      return `<div class="card-caveat">${esc(txt)}</div>`;
    }

    async function summarize(id, btn) {
      const cell = btn.parentElement.querySelector(".summary");
      cell.textContent = "Summarizing locally…";
      try {
        const r = await api(`/api/llm/articles/${id}/summarize`,
          {method: "POST", body: JSON.stringify({output_language: _uiLangName(),
            // the UI language CODE drives the native-output directive (remark 13) so a
            // single-article summary comes out in the UI language, like bulk/synthesis.
            ui_lang: (window.OOI18N && OOI18N.current) ? OOI18N.current() : "en"})});
        // LLM output is a model artifact — fluent, and capable of being wrong. Carry a
        // constant verify-against-the-source note (B1 disclosure; auto-translated x12 by
        // the i18n observer). Data is esc()'d (innerHTML).
        cell.innerHTML = `“${esc(r.result)}” <span class="muted">— ${esc(r.model)}</span>`
          + _llmMethodNote(r.method)
          + `<div class="hint muted">Generated by a local model — verify against the stored article.</div>`;
      } catch (e) { cell.textContent = ""; toast(_failMsg("Summarize: {error}", e), "err"); }
      loadLlmHealth();   // success or failure both tell us if Ollama is reachable now
    }

    async function translateArticle(id, btn) {
      const cell = btn.parentElement.querySelector(".summary");
      cell.textContent = "Translating locally…";
      try {
        const r = await api(`/api/llm/articles/${id}/translate`,
          // Default the target to the UI language (remark 13): "translation should be made
          // in the UI language", not always English.
          {method: "POST", body: JSON.stringify({target_language: _uiLangName()})});
        cell.innerHTML = `<span class="muted">[${esc(r.source_language ? ooLangName(r.source_language) : "?")}→${esc(ooLangName(r.target_language))}]</span> `
          + `${esc(r.result)} <span class="muted">— ${esc(r.model)}</span>`
          + _llmMethodNote(r.method)
          + `<div class="hint muted">Generated by a local model — verify against the stored article.</div>`;
      } catch (e) { cell.textContent = ""; toast(_failMsg("Translate: {error}", e), "err"); }
      loadLlmHealth();
    }

    // Framing comparison — moved into Insights, scoped to the explored term.
    // elId lets a second surface (the corpus window's Sentiment sub-tab) REUSE
    // this exact renderer + its English-only VADER disclosure (d.caveat) by
    // pointing it at a fresh host, instead of relocating the Insights DOM.
    // The analysis window's "N of these results not counted yet" line (app-analysis.js, a classic-script global);
    // absent when that file is not loaded, never a guessed count.
    function _aiNotCountedYetHtml(d) {
      return (typeof anNotCountedYetHtml === "function") ? anNotCountedYetHtml(d) : "";
    }
    async function loadFraming(term, elId) {
      const el = $(elId || "ins-framing");
      el.innerHTML = "<span class='muted'>Comparing how outlets frame this…</span>";
      try {
        const d = await api("/api/framing?query=" + encodeURIComponent(term));
        // R830 group D: the comparison leaves results still queued for screening out, and says how many.
        if (!d.framing || !d.framing.length) {
          el.innerHTML = _aiNotCountedYetHtml(d) + "<span class='muted'>Not enough coverage to compare framing for this term.</span>"; return;
        }
        const tLoc = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        const rows = d.framing.map(f => {
          // avg_tone is null when VADER could not read this outlet's coverage (it is an
          // ENGLISH lexicon). Render the honest gap -- never 0.00, never "neutral".
          const cls = f.tone_label === 'positive' ? 'ok' : f.tone_label === 'negative' ? 'err' : '';
          const tone = (f.avg_tone != null)
            ? `<span class="pill ${cls}">${esc(f.tone_label || '')} ${f.avg_tone.toFixed(2)}</span>`
            : `<span class="muted" title="${esc(tLoc('VADER is an English lexicon: tone is measured only for English coverage. No tone here means unmeasured — not neutral.'))}">—</span>`;
          // The outlet and its emphasised terms are DATA: data-i18n-dyn keeps the DOM walker
          // from translating a word that happens to equal an interface key (re-walk M-15).
          return `<tr><td data-i18n-dyn>${esc(f.source)}</td>
               <td>${tone}</td>
               <td class="muted">${f.article_count}</td>
               <td class="muted" style="font-size:12px" data-i18n-dyn>${(f.top_terms||[]).slice(0,6).map(esc).join(", ")}</td></tr>`;
        }).join("");
        // The caveat is the server's fixed English sentence, and a locale KEY (re-walk M-10):
        // left as its own text node so the DOM walker translates it and re-translates it
        // on a language switch, like the headers beside it. The table scrolls in its own box:
        // four columns of translated headers do not fit a 375 px phone in de or ru, and it
        // pushed the whole page sideways instead (the re-walk review of M-8).
        el.innerHTML = _aiNotCountedYetHtml(d) + `<div style="overflow-x:auto"><table><tr><th>Outlet</th><th>Tone (VADER)</th><th>#</th><th>Emphasised terms</th></tr>${rows}</table></div>
          <div class="hint">${ooSaidHtml(d, "caveat")}</div>`;
      } catch (e) {
        el.innerHTML = "<span class='muted'>Framing unavailable (needs the [analysis] extra installed).</span>";
      }
    }

    // The two "Export signed evidence" buttons open the review first (app-evidence.js): what the
    // file holds, that it is plaintext, which key signs. Saving is a second click there.
    function exportEvidence(scope) { return openEvidenceReview(_reportScope(scope)); }

    // -- Chain of custody --------------------------------------------------- //
    // One hover per value of HybridSigner.key_protection, in English: the i18n engine translates a
    // title by its English text, so each is keyed in the 12 locales (tests/test_custody_key_pill.py).
    // The value describes the keys IN USE: an ML-DSA file on disk while post-quantum signing is off is
    // not read, so it is not named (docs/SECURITY.md, "Stated limit").
    const _KEY_PROTECTION_TIPS = {
      "aes256gcm-scrypt": "The signing keys in use are encrypted at rest under your passphrase (scrypt, AES-256-GCM). " +
        "This protects a copied file or a machine that is switched off, never a compromised running session.",
      "pkcs8-pbkdf2": "A signing key in use is encrypted in an older form (PKCS8, PBKDF2) that costs far less to guess " +
        "against than the current one. The app re-encrypts it under scrypt each time it loads it, unless its file " +
        "cannot be replaced (a read-only folder, or a linked file). This protects a copied file, never a compromised " +
        "running session.",
      "plaintext-0600": "A signing key in use is stored unencrypted on disk (file mode 0600 on Linux and macOS). Keys " +
        "are encrypted at rest when the app has a passphrase (the database passphrase, or OO_KEY_PASSPHRASE). If this " +
        "shows while it has one, a key file could not be replaced (a read-only folder, or a linked file); the app " +
        "tries again each time it loads it.",
    };

    const _CUSTODY_NO_KEY_TIP = "No signing key exists yet. The first custody entry creates it, encrypted under your passphrase when the app has one.";
    const _CUSTODY_KEY_LOST_TIP = "The custody log has entries, but its signing key is not in the keys folder. Put the key back before the next entry: otherwise that entry creates a new key, and the log records the change without the old key's endorsement.";

    // Drawn through ooLiveHtml from this status (row 367), so a language switch redraws it with no request. Inside a held
    // node the page walker no longer looks, so every word here goes through t() (the pills and hovers were English
    // literals the walker translated; "Signing" and "Timestamps" had no key at all and were English everywhere).
    function renderCustodyStatus(s) {
      const el = $("custody-status");
      if (el) ooLiveHtml(el, () => _custodyStatusHtml(s));
    }
    function _custodyStatusHtml(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const id = s.signer || {};
      const trunc = (h) => h ? esc(h.slice(0, 16)) + "…" : "—";
      const pill = (cls, text, title) => `<span class="pill${cls ? " " + cls : ""}"${title ? ` title="${esc(title)}"` : ""}>${text}</span>`;
      const pqcPill = s.pqc_effective
        ? pill("ok", esc(t("hybrid (Ed25519 + ML-DSA)")))
        : (s.pqc_enabled && !s.pqc_available
            ? pill("warn", esc(t("requested, library not installed")))
            : pill("", esc(t("Ed25519 only"))));
      const otsPill = s.ots_effective
        ? pill("ok", esc(t("OpenTimestamps (Bitcoin)")))
        : (s.anchoring_mode === "opentimestamps" && !s.ots_available
            ? pill("warn", esc(t("requested, library not installed")))
            : pill("", esc(t("local-only"))));
      // The hover says what the key files hold, for the value the server reports (R484 (3)). The one
      // hover before told every install to set OO_KEY_PASSPHRASE: an encrypted install does not need
      // it, and the database passphrase wraps the keys too. A value with no entry gets no hover.
      const keyTip = Object.prototype.hasOwnProperty.call(_KEY_PROTECTION_TIPS, s.key_protection)
        ? t(_KEY_PROTECTION_TIPS[s.key_protection]) : "";
      // Reading this status never makes a key (R694): before the first entry there is none, and the pill says so.
      // A scheme id is data (translate="no"); "unreadable" is the server's English word, so it has its own sentence.
      const keyPill = s.keys_created === false
        ? (s.log_exists
          ? pill("warn", esc(t("keys: missing")), t(_CUSTODY_KEY_LOST_TIP))
          : pill("", esc(t("keys: none yet")), t(_CUSTODY_NO_KEY_TIP)))
        : s.key_protection === "unreadable"
          ? pill("warn", esc(t("keys: unreadable")), "")
          : pill(s.key_protection === "aes256gcm-scrypt" ? "ok" : "warn",
              esc(tf("keys: {protection}", {protection: "\u0001"}))
                .replace("\u0001", () => `<code translate="no">${esc(s.key_protection)}</code>`), keyTip);
      return ooLabelHtml(esc(t("Signing")), pqcPill) + " &nbsp; " + ooLabelHtml(esc(t("Timestamps")), otsPill) + " &nbsp;" + keyPill +
        `<div class="muted" style="font-size:12px;margin-top:4px" translate="no" dir="ltr">` +
        `Ed25519 pub ${trunc(id.ed25519_pub)}` +
        (id.ml_dsa_pub ? ` · ${esc(id.ml_dsa_variant)} pub ${trunc(id.ml_dsa_pub)}` : "") + `</div>` +
        // An unreadable settings store is not an unset one: the switches below then show defaults, not the saved choice.
        (s.store_unreadable ? `<div class="card-caveat" style="margin-top:4px">${esc(_custT(CUST_STORE_UNREADABLE))}</div>` : "") +
        // Row 1556: why the key cannot sign, and what opens it; the count is the queue's own, read with this status.
        (s.key_problem && Object.prototype.hasOwnProperty.call(CUST_KEY_PROBLEM, s.key_problem)
          ? `<div class="card-caveat" id="cust-key-problem" style="margin-top:4px">${esc(tf(CUST_KEY_PROBLEM[s.key_problem],
              { n: s.late && s.late.pending != null ? fmtNum(s.late.pending, 0) : "?" }))}</div>` : "") +
        // R1142 (row 1304): the mark on a custody key a restore placed without a post-quantum half.
        (s.restored_without_pq_half ? `<div class="card-caveat" style="margin-top:4px">${esc(tf(CUST_NO_PQ_HALF, { name: "custody_ed25519.pem" }))}</div>` : "") +
        // R717: the reason nothing post-quantum is signed here, and the fix, in plain words beside the switch.
        (s.pqc_enabled && !s.pqc_available
          ? `<div class="card-caveat" style="margin-top:4px">${esc(_custT(CUST_PQC_LIBRARY_MISSING))}</div>` : "");
    }

    const CUST_KEY_PROBLEM = {
      locked: "The custody key is encrypted and the app holds no passphrase for it, so no new custody record can be signed. " +
        "While automatic logging is on, the records of newly collected articles wait in a queue and are signed, marked as late, " +
        "once the key opens (waiting now: {n}). To open it, set OO_KEY_PASSPHRASE to the passphrase the key was encrypted with " +
        "(for a key restored from a backup, the one given for that backup or for the library in it) and restart the app. Then look " +
        "here again before you export anything: the app also encrypts its other signing keys with that passphrase at their next " +
        "use, so a mistyped one would lock them too. Keep it set at every start.",
      not_opened: "The passphrase the app holds does not open the custody key: the key was encrypted with another passphrase, " +
        "or its file was altered, and the app cannot tell which. No new custody record can be signed until it opens (waiting now: " +
        "{n}). Put back the passphrase it was encrypted with, or an intact copy of the key file. Keep a note of the passphrase set " +
        "now: other signing keys may already be encrypted with it. The app uses one passphrase for all its signing keys, so a key " +
        "encrypted with another one does not open.",
      damaged: "The custody key file could not be read as a key: it is empty, damaged or of another kind, or the app may not " +
        "open it. No new custody record can be signed until it is readable (waiting now: {n}). Put back an intact copy of the key file.",
    };
    const CUST_NO_PQ_HALF = "{name} was restored without a post-quantum half, because the backup holds none. What it signs is " +
      "signed without a post-quantum half (Ed25519 only, not quantum-resistant) until this installation adds one.";
    const CUST_PQC_LIBRARY_MISSING = "Post-quantum signing is on, but the post-quantum library is not installed here. A custody log " +
      "already signed with a post-quantum key signs nothing new until it is: new entries wait, and are signed, marked as late, once it is " +
      "installed (the 'pqc' extra). Nothing else in the app is held up. To stop using post-quantum signing, install the library " +
      "first and then turn the setting off, so the old post-quantum key can vouch for the change.";
    const CUST_ACCEPTED_UNENDORSED = "verified, but only by accepting a key change nothing vouches for (named below): it proves " +
      "nothing about who made that change";

    const CUST_STORE_UNREADABLE = "The custody settings could not be read, so automatic logging is off and each new entry is queued " +
      "until they can be read. The switches below show the defaults, not your saved choice.";
    const CUST_DRAIN_SETTINGS_UNREADABLE = "Nothing was recorded: the custody settings could not be read, so no entry is signed under " +
      "guessed preferences. The entries stay queued; try again once the settings can be read.";
    const CUST_DRAIN_QUEUE_UNREADABLE = "The queue of owed entries could not be read ({reason}), so the count of queued entries may be low.";
    function _custT(s) { return (window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s; }
    // What a drain could not do, said beside its result: an unread queue or unreadable settings are not "nothing owed".
    function _custDrainNotes(d) {
      const runs = [d.drained, d.drained_after_queue].filter(Boolean);
      const notes = [];
      if (runs.some((r) => r.settings_unreadable)) notes.push(_custT(CUST_DRAIN_SETTINGS_UNREADABLE));
      if (runs.some((r) => r.pqc_unavailable)) notes.push(_custT(CUST_PQC_LIBRARY_MISSING));  // R717
      const qerr = runs.find((r) => r.queue_read_error);
      if (qerr) notes.push(_qualTf(CUST_DRAIN_QUEUE_UNREADABLE, { reason: qerr.queue_read_error }));
      return notes.join(" ");
    }

    // The server's LAST-KNOWN anchoring_mode, tracked so saveCustody() can tell a
    // fresh opt-in (needs the consent flow below) apart from a resave of some other
    // field while OpenTimestamps was already on (does not -- see save_settings'
    // own docstring for why re-demanding consent every save would be a rubber
    // stamp, not an informed decision).
    let _custodyOtsWasOn = false;

    function applyCustodyToggles(s) {
      $("cust-pqc").checked = !!s.pqc_enabled;
      $("cust-ots").checked = s.anchoring_mode === "opentimestamps";
      _custodyOtsWasOn = $("cust-ots").checked;
      $("cust-autolog").checked = !!s.auto_log_on_ingest;
      $("cust-actor").value = s.default_actor || "";
      $("cust-ots-warn").style.display = $("cust-ots").checked ? "block" : "none";
    }

    async function loadCustody() {
      try {
        const s = await api("/api/custody/settings");
        renderCustodyStatus(s); applyCustodyToggles(s); _renderCustodyLate(s.late);
      } catch (e) { const el = $("custody-status"); if (el) ooLive(el, () => _failMsg("Custody settings unavailable: {error}", e)); }
    }

    // CUST-1 (2026-09-24): ingest entries a failure left owed are queued and written
    // later, each marked late; the gaps from before that are counted on request. Both
    // are said here, beside the chain they belong to.
    function _renderCustodyLate(L) {
      const el = $("cust-late");
      if (!el) return;
      L = L || {};
      // A count that could not be read is said, with the class of the failure the server names; it is not the same as "none" (a zero is a
      // fact, an unread count is not), and "not requested" is a reader that did not ask, not a failure.
      const unread = L.recorded_late == null && !!L.recorded_late_reason && L.recorded_late_reason !== "not requested";
      if (!L.pending && L.pending !== null && !L.recorded_late && !unread) { el.textContent = ""; return; }
      const p = L.pending === null ? "?" : (L.pending || 0);  // null: the queue file could not be read, which is not "none" (row 1556)
      // With nothing queued the frame must not open with "0 ... are queued": an unread count is then said on its own.
      let text = unread
        ? (p
          ? _qualTf("{p} ingest entries could not be written when their articles were stored and are queued; how many have been recorded late could not be read ({reason}).",
            { p, reason: L.recorded_late_reason })
          : _qualTf("How many ingest entries have been recorded late could not be read ({reason}).", { reason: L.recorded_late_reason }))
        : _qualTf("{p} ingest entries could not be written when their articles were stored and are queued; {r} have been recorded late, each marked so in its signed metadata.",
          { p, r: L.recorded_late == null ? "?" : L.recorded_late });
      // The moment the count was taken (or asked for): nothing here caches it, so a number never reads as a standing fact. The time is
      // written in the app language by the shared formatter (which answers nothing for an unparseable one); the value as sent is shown
      // where it does, never the browser's own locale.
      if (L.recorded_late_computed_at) {
        const when = (typeof fmtDateTime === "function" && fmtDateTime(L.recorded_late_computed_at)) || String(L.recorded_late_computed_at);
        text += " " + (unread ? _qualTf("Asked at {time}.", { time: when }) : _qualTf("Counted at {time}.", { time: when }));
      }
      el.textContent = text;
    }
    async function _custodyReconcile(body) {
      const d = await api("/api/custody/reconcile", { method: "POST", body: JSON.stringify(body) });
      _renderCustodyLate(d.late);
      return d;
    }
    async function custodyGapCheck(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("cust-result"), rec = $("cust-gap-record");
      if (btn) btn.disabled = true;
      try {
        const d = await _custodyReconcile({ scan: true });
        const sc = d.scan || {};
        // #cust-result is drawn through ooLive from this answer (row 367), so it follows a language switch.
        if (sc.since_article_id == null) {
          ooLive(out, () => t("The custody log has no ingest entry yet, so there is no start to measure gaps from."));
          if (rec) rec.style.display = "none";
          return;
        }
        ooLive(out, () => {
          const notes = _custDrainNotes(d);
          return _qualTf("{n} stored articles since the log's first ingest entry have no ingest entry ({checked} checked).",
            { n: sc.missing || 0, checked: sc.checked || 0 })
            + (sc.complete ? "" : " " + t("The scan stopped at its time budget; run it again to continue."))
            + (notes ? " " + notes : "");
        });
        if (rec) rec.style.display = sc.missing ? "" : "none";
      } catch (e) {
        ooLive(out, () => _apiErrorMessage(e));
      } finally { if (btn) btn.disabled = false; }
    }
    async function custodyGapRecord(btn) {
      const out = $("cust-result");
      if (btn) btn.disabled = true;
      try {
        const d = await _custodyReconcile({ scan: true, record_gaps: true });
        // Both drains write owed entries marked late: the gaps a refused drain left queued are written by the FIRST one of the next
        // press (R618), so counting only the second said "Recorded 0" for entries it had just written.
        const n = ((d.drained || {}).recorded || 0) + ((d.drained_after_queue || {}).recorded || 0);
        ooLive(out, () => {
          const notes = _custDrainNotes(d);
          return _qualTf("Recorded {n} entries, each marked late.", { n: n }) + (notes ? " " + notes : "");
        });
        if (btn) btn.style.display = "none";
      } catch (e) {
        ooLive(out, () => _apiErrorMessage(e));
      } finally { if (btn) btn.disabled = false; }
    }

    async function saveCustody() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const wantsOts = $("cust-ots").checked;
      // Turning OpenTimestamps ON is the one transition that starts a RECURRING,
      // silent, per-article network submission with no button click of its own
      // (P1 audit finding, UI invariant #14/#14e) -- there is no later moment to
      // gate the usual way, so the transactional confirmation has to happen HERE,
      // once, at the moment the operator opts in. Resaving other fields while it
      // was already on, or turning it off, needs neither dialog.
      const turningOn = wantsOts && !_custodyOtsWasOn;
      if (turningOn) {
        const ok = confirm(t("Turn on OpenTimestamps anchoring? From now on, every article this app ingests will submit a hash to public Bitcoin calendar servers — revealing your IP and the timing to those servers — for as long as this stays on. This repeats on every future ingest, not just once."));
        if (!ok) { $("cust-ots").checked = false; return; }
        // Also route through the app's one go-online consent mechanism (invariant
        // #14): if currently offline this asks first and lists local interfaces;
        // if already online it simply confirms so (no second, redundant dialog).
        const online = await ensureOnline(t("Enable OpenTimestamps anchoring (submits a hash to public calendar servers on every future ingest)"));
        if (!online) { $("cust-ots").checked = false; return; }
      }
      const body = {
        pqc_enabled: $("cust-pqc").checked,
        anchoring_mode: wantsOts ? "opentimestamps" : "local",
        auto_log_on_ingest: $("cust-autolog").checked,
        default_actor: $("cust-actor").value.trim() || null,
      };
      if (turningOn) body.ots_consent = true;
      try {
        const s = await api("/api/custody/settings", {method: "PUT", body: JSON.stringify(body)});
        renderCustodyStatus(s); applyCustodyToggles(s);
        if (s.pqc_enabled && !s.pqc_available)
          toast(_custT(CUST_PQC_LIBRARY_MISSING), "warn");
        else if (s.anchoring_mode === "opentimestamps" && !s.ots_available)
          toast("OpenTimestamps requested, but the 'timestamping' extra is not installed.", "warn");
        else toast("Custody settings saved.");
      } catch (e) {
        // The PUT was refused (e.g. a stale consent) -- the checkbox must not keep
        // showing a state the server never actually saved.
        if (turningOn) $("cust-ots").checked = false;
        toast(_failMsg("Save failed: {error}", e), "err");
      }
    }

    function custItem() {
      const id = $("cust-item").value.trim();
      if (!id) { toast("Enter an item id (e.g. article:42).", "err"); return null; }
      return id;
    }

    // Row 326: the Time cell of a custody entry. A stamped time is shown as recorded. An OpenTimestamps proof carries no
    // time in the record (nothing here writes one back once a block confirms it), so the cell says what the record holds
    // rather than the word "opentimestamps", and never claims it is unconfirmed; any other kind is shown as sent, as code.
    function custodyEntryTimeHtml(ts, t) {
      if (!ts) return "—";
      if (ts.asserted_time) return esc(ts.asserted_time);
      if (ts.kind === "opentimestamps") return esc(t("OpenTimestamps proof: no time is recorded here; verify the .ots proof to read its time"));
      return ts.kind ? `<code dir="ltr">${esc(ts.kind)}</code>` : "—";
    }

    // Row 327: the Action cell, in the reader's language. The set is closed (src/custody/log.py CustodyAction; the API
    // refuses any other value), so each action is worded; one this build does not know is shown as sent, as code.
    const _CUSTODY_ACTION_WORDS = {
      ingest: "Item ingested", access: "Item accessed", export: "Item exported", verify: "Item verified",
      annotate: "Item annotated", redact: "Item redacted", delete: "Item deleted", anchor: "Item anchored",
      key_rotation: "Signing key rotated",
    };
    function custodyActionHtml(action, t) {
      return Object.prototype.hasOwnProperty.call(_CUSTODY_ACTION_WORDS, action)
        ? esc(t(_CUSTODY_ACTION_WORDS[action])) : `<code dir="ltr">${esc(action)}</code>`;
    }
    // The Signature cell (its header said "Sig", which every locale read as "significance") names the algorithms the signature actually carries (src/custody/signing.py sign()): "hybrid" is
    // Ed25519 plus ML-DSA, with the ML-DSA variant the record names. Algorithm names are not translated.
    function custodySigHtml(sig) {
      const alg = sig && sig.algorithm;
      if (alg === "ed25519") return "Ed25519";
      if (alg === "hybrid") {
        const v = String((sig.ml_dsa && sig.ml_dsa.variant) || "");
        const m = /^ml_dsa_(\d+)$/.exec(v);  // signing.py _MLDSA_VARIANT, e.g. ml_dsa_65 -> ML-DSA-65
        return esc("Ed25519 + " + (m ? "ML-DSA-" + m[1] : (v || "ML-DSA")));
      }
      return alg ? `<code dir="ltr">${esc(alg)}</code>` : "?";
    }

    // Row 351: the entries table is drawn here in the reader's language (headers, Action and Time cells), so the i18n
    // walker keeps out (it would cache the first language as "the English" and freeze it) and a language switch repaints
    // it from the entries kept on the table, with no fetch (custodyEntriesRepaint, from the oo:langchange listener).
    function custodyEntriesPaint(host, entries) {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      host.setAttribute("data-i18n-dyn", "");
      host._ooCustEntries = entries;
      host.innerHTML = `<tr><th>#</th><th>${esc(tr("Action"))}</th><th>${esc(tr("Actor"))}</th><th>${esc(tr("Time"))}</th>`
        + `<th>${esc(tr("Signature"))}</th></tr>` +
        entries.map(e =>
          `<tr><td>${esc(String(e.seq))}</td><td>${custodyActionHtml(e.action, tr)}</td><td translate="no">${esc(e.actor||"—")}</td>
           <td class="muted" style="font-size:12px">${custodyEntryTimeHtml(e.timestamp, tr)}</td>
           <td><span class="pill" translate="no">${custodySigHtml(e.signature)}</span></td></tr>`).join("");
    }
    function custodyEntriesRepaint() {
      const host = $("cust-entries");
      if (host && Array.isArray(host._ooCustEntries)) custodyEntriesPaint(host, host._ooCustEntries);
    }

    async function viewChain() {
      const id = custItem(); if (!id) return;
      const trf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      try {
        const d = await api("/api/custody/" + encodeURIComponent(id));
        // A reply without its entries list fails loudly in the paint (as before row 351), never as an empty chain.
        custodyEntriesPaint($("cust-entries"), d.entries);
        ooLive($("cust-result"), () => trf("Custody entries: {n}", { n: d.entry_count }));
      } catch (e) {
        const host = $("cust-entries"); host._ooCustEntries = null; host.innerHTML = "";
        toast(_failMsg("View chain: {error}", e), "err");
      }
    }

    // Row 382 (R800): a chain verifies against the keys its own entries carry, which shows only that it is unchanged
    // since they signed it. The one comparison the app can make is with its OWN custody key: "this installation" or
    // "another installation", a plain fact, never a warning; "Signed by key" when this installation's key is unread.
    // Plain text: the caller escapes it.
    function custodySignerWords(signedBy, key) {
      const k = String(key || "");
      if (!/^[0-9a-f]{64}$/i.test(k)) return "";
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, n) => (v && v[n] != null) ? String(v[n]) : m));
      const FP_HEX = 16;  // a key fingerprint's first hex digits, not a date (the raw-date ratchet counts literal 0,16 slices)
      const fp = "\u2068" + k.slice(0, FP_HEX) + "\u2069";
      if (signedBy === "this-installation") return tf("Signed by this installation, key {fp}", { fp });
      if (signedBy === "another-installation") return tf("Signed by another installation, key {fp}", { fp });
      return tf("Signed by key {fp}", { fp });
    }

    async function verifyChain() {
      const id = custItem(); if (!id) return;
      try {
        const d = await api("/api/custody/" + encodeURIComponent(id) + "/verify");
        // R716: a chain that verifies only by accepting a key change nothing vouches for never reads as a plain "verified".
        // Drawn through ooLiveHtml (row 367). "verified" is checked against the keys the log itself records, so it
        // proves the log unchanged, never who signed it: the hover says so (R800); row 382 adds whose key signed it, in the
        // closure so a language switch redraws it too.
        ooLiveHtml($("cust-result"), () => {
          const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
          const signer = d.verified ? custodySignerWords(d.signed_by, d.signer_key) : "";
          const by = signer ? ' <span class="cust-signer">' + esc(signer) + '</span>' : "";
          return d.verified && d.accepted_unendorsed
            ? '<span class="pill warn">' + esc(_custT(CUST_ACCEPTED_UNENDORSED)) + '</span> '
              + esc((d.notes||[]).join("; ")) + by
            : d.verified
            ? `<span class="pill ok" title="${esc(t("Checked against the keys recorded in the log itself: this shows the log has not changed since it was signed, not who signed it."))}">`
              + esc(t("verified")) + "</span> " + esc(t("chain intact, signatures valid.")) + by
              + ((d.notes||[]).length ? " " + esc(d.notes.join("; ")) : "")
            : '<span class="pill err">' + esc(t("FAILED")) + "</span> " + esc((d.issues||[]).join("; "));
        });
      } catch (e) { toast(_failMsg("Verify: {error}", e), "err"); }
    }

    async function exportCustody() {
      const id = $("cust-item").value.trim();
      try {
        const bundle = await api("/api/custody/export" + (id ? "?item_id=" + encodeURIComponent(id) : ""), {method: "POST"});
        const blob = new Blob([JSON.stringify(bundle, null, 2)], {type: "application/json"});
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "custody-bundle.json"; a.click();
        toast(`Bundle: ${bundle.entry_count} entr${bundle.entry_count===1?"y":"ies"} — verify with scripts/verify_custody.py`);
      } catch (e) { toast(_failMsg("Export: {error}", e), "err"); }
    }

    // Row 322: the anchor result in the reader's language. The receipt's English ``detail`` carries the caveat (a local anchor
    // is NOT independent third-party proof; an OpenTimestamps submission is pending until Bitcoin confirms it), so each known
    // provider's caveat is said here x12 at full strength, and the provider name is data. A provider this build has no words
    // for keeps its English detail, shown as data under a label, never as the caveat.
    function custodyAnchorResultHtml(r, t, tf) {
      const fill = tf || ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const provider = String((r && r.provider) || "");
      const head = esc(fill("Anchored via {provider}", { provider: "\u0001" }))
        .replace("\u0001", () => `<span class="pill ok"><code dir="ltr">${esc(provider)}</code></span>`);
      const vars = (r && r.detail_vars) || {};
      let say = "";
      if (provider === "local") {
        say = esc(t("Recorded in the local anchor book. This proves only that this tool stored the root on this machine; it is NOT independent third-party proof."));
      } else if (provider === "opentimestamps") {
        const counts = Number.isFinite(vars.calendars_reached) && Number.isFinite(vars.calendars_total)
          ? esc(fill("Submitted to {reached} of {total} OpenTimestamps calendars.", { reached: String(vars.calendars_reached), total: String(vars.calendars_total) })) + " "
          : "";
        say = counts + esc(t("Not yet confirmed in Bitcoin: until it is, this is not a proof of time. Verify the .ots proof independently with the ots client or a Bitcoin node."));
      } else if (r && r.detail) {
        say = ooLabelHtml(esc(t("Receipt")), `<code dir="ltr">${esc(String(r.detail))}</code>`);
      }
      return head + (say ? ` — ${say}` : "");
    }

    async function anchorRoot() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const root = $("cust-root").value.trim();
      if (!root) { toast("Enter a Merkle root (hex).", "err"); return; }
      const provider = $("cust-ots").checked ? "opentimestamps" : "local";
      // "local" is fully offline (a row in the local anchor book) and needs no
      // gate; "opentimestamps" is real, IP-revealing egress to public calendar
      // servers, so it goes through the same one consent mechanism every other
      // network-triggering button in this app uses (invariant #14).
      if (provider !== "local" && !(await ensureOnline(t("Anchor this Merkle root into Bitcoin via OpenTimestamps")))) return;
      try {
        const r = await api("/api/custody/anchor",
          {method: "POST", body: JSON.stringify({merkle_root: root, provider, consent: provider !== "local"})});
        ooLiveHtml($("cust-result"), () => custodyAnchorResultHtml(r, t, (window.OOI18N && OOI18N.tf) ? OOI18N.tf : null));
      } catch (e) { toast(_failMsg("Anchor: {error}", e), "err"); }
    }

