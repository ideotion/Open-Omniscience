/* app-insights.js — Insights

   Families, the concept browse, super-groups, the keyword explorer, cited sources,
   convergences and watches, plus the trend windowing they share.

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
    function _trendBucketMs(key) {
      const wk = /^(\d{4})-W(\d{2})$/.exec(key);   // ISO week -> its Monday (UTC)
      if (wk) {
        const jan4 = Date.UTC(+wk[1], 0, 4);
        const dow = (new Date(jan4).getUTCDay() + 6) % 7;
        return jan4 - dow * 864e5 + (+wk[2] - 1) * 7 * 864e5;
      }
      if (/^\d{4}-\d{2}$/.test(key)) return Date.parse(key + "-01");
      return Date.parse(key);
    }
    function _trendBucketIso(key) {
      const ms = _trendBucketMs(key);
      return isFinite(ms) ? new Date(ms).toISOString().slice(0, 10) : null;
    }
    // Row 1475: the weeks of a trend only part of which is counted (`part_counted`: the running one, and those a chosen
    // range cuts). Their points are drawn faint, and this line under the chart names them, so a drop there is not read as
    // a fall. "" when every drawn week is whole.
    function ooPartCountedLine(keys) {
      const days = [...new Set((keys || []).map(_trendBucketIso).filter(Boolean))].sort();
      if (!days.length) return "";
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      return `<div class="hint part-counted">${esc(tf("Weeks that start on these dates are only partly counted (still running, or cut by the chosen dates), so a lower figure there is not a fall: {weeks}", {weeks: days.join(", ")}))}</div>`;
    }
    function ooTrendPoints(d) {
      const part = new Set((d && d.part_counted) || []);
      return ((d && d.points) || []).map((pt) => ({t: pt.date, v: pt.count, part: part.has(pt.date)}));
    }
    // Span (oldest -> newest bucket) as ISO dates, to bound the ooTimeScope.
    function _trendSpan(points) {
      let min = null, max = null;
      for (const p of (points || [])) {
        const iso = _trendBucketIso(p.date);
        if (!iso) continue;
        if (min === null || iso < min) min = iso;
        if (max === null || iso > max) max = iso;
      }
      return {min, max};
    }
    // Keep only buckets whose start falls in [from,to] (ISO YYYY-MM-DD); the
    // points keep their original resolution — no downsampling, ever.
    function _windowTrendPoints(points, from, to) {
      if (!from && !to) return points || [];
      const fromMs = from ? Date.parse(from) : -Infinity;
      const toMs = to ? Date.parse(to) : Infinity;
      return (points || []).filter(p => {
        const ms = _trendBucketMs(p.date);
        return isFinite(ms) && ms >= fromMs && ms <= toMs;
      });
    }
    // Default window = the last 1 year anchored to the data's MAX (never "now"),
    // or the whole span if it covers less than a year — mirrors mktDefaultWindow.
    function _trendDefaultWindow(span) {
      if (!span.min || !span.max) return {from: span.min, to: span.max};
      const maxD = new Date(span.max + "T00:00:00Z");
      const yearAgo = new Date(maxD); yearAgo.setUTCFullYear(maxD.getUTCFullYear() - 1);
      const from = yearAgo.toISOString().slice(0, 10);
      return {from: from > span.min ? from : span.min, to: span.max};
    }
    // Build (or rebuild) an ooTimeScope over a trend point series in `box`.
    // `redraw(windowedPoints)` re-renders the chart from the CLIENT-FILTERED
    // full-resolution points (invariant #16 — never downsampled/thinned; the
    // existing ooChart renderer is handed the windowed points unchanged).
    // ooTimeScope itself degrades loudly ("not enough data for a time range")
    // when the span is unusable. Returns the initial {from,to} so the caller's
    // first paint matches the control.
    function _buildTrendScope(box, points, redraw) {
      if (!box) return {from: null, to: null};
      const span = _trendSpan(points);
      if (!span.min || !span.max || span.min === span.max) {
        ooTimeScope(box, {});           // honest "not enough data" message
        return {from: null, to: null};  // caller paints the full (tiny) series
      }
      const def = _trendDefaultWindow(span);
      ooTimeScope(box, {
        min: span.min, max: span.max, from: def.from, to: def.to,
        onChange: ({from, to}) => redraw(_windowTrendPoints(points, from, to)),
      });
      return def;
    }

    let _insSubtabs = null, _setSubtabs = null;

    // -- Insights (keyword & entity analytics) ------------------------------ //
    const _insLoaded = new Set();

    function showInsightCat(cat) {
      // Button/ARIA state is owned by the ooSubtabs component (universal grammar);
      // this callback only switches the panel + lazy-loads the section once.
      document.querySelectorAll("#tab-insights .ins-view").forEach(v =>
        v.style.display = (v.id === "ins-" + cat) ? "" : "none");
      if (!_insLoaded.has(cat)) {
        _insLoaded.add(cat);
        if (cat === "trends") { loadTrends(); paintWeatherSignals(); }
        if (cat === "map") loadMap();
        if (cat === "sources") loadCitedSources();
        if (cat === "families") loadFamilies();
        if (cat === "supergroups") loadSuperGroups();
        if (cat === "convergence") loadConvergences();
        if (cat === "watches") loadWatches();
        if (cat === "lunar") loadLunar();
        // R685 (app-patterns.js): the full pattern lists, and people and organisations corpus-wide.
        if (cat === "patterns" && typeof loadPatternsOverview === "function") loadPatternsOverview();
        if (cat === "who" && typeof loadWho === "function") loadWho();
      }
    }

    // -- Corpus landscape: super-families by semantic kind (the "zoom out") --- //
    const _KIND_GROUPS = [
      {key: "person",   label: "People",  match: k => k === "person"},
      {key: "org",      label: "Orgs",    match: k => k === "org"},
      {key: "location", label: "Places",  match: k => k === "location"},
      {key: "entity",   label: "Other entities", match: k => !["person", "org", "location", "term"].includes(k)},
      {key: "term",     label: "Themes",  match: k => k === "term"},
    ];
    let _landscapeLoaded = false;
    async function loadLandscape(force) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const now = force === "now";  // row 546: the not-read block's one read (a forced reload too)
      if (_landscapeLoaded && !force) return;
      // insights-landscape-headers-hardcoded (P1): _KIND_GROUPS' labels
      // (People/Orgs/Places/Other entities/Themes) were injected with no t()
      // wrapper anywhere below, so they stayed hardcoded English regardless of
      // the active UI language.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("ins-landscape");
      box.innerHTML = '<div class="muted" style="margin-top:8px">Loading…</div>';
      try {
        const d = await api(kwP("/api/insights/top?group=true&limit=200" + tgtLangParam()));
        _landscapeLoaded = true;
        const fams = d.terms || [];
        if (!fams.length) { box.innerHTML = '<div class="muted" style="margin-top:8px">No families yet. Articles are indexed on their own as they arrive.</div>'; return; }
        const cols = _KIND_GROUPS.map(g => {
          const items = fams.filter(f => g.match(f.kind)).slice(0, 16);
          if (!items.length) return "";
          const max = Math.max(...items.map(f => f.mentions), 1);
          const chips = items.map(f => {
            const scale = 0.82 + 0.5 * (f.mentions / max);     // size by prominence
            const fam = f.variants > 1;
            // The hover is keyed frames with formatted numbers (re-walk M-11); the button
            // opts out of the walker because its title is already in the reader's language,
            // and the langchange repaint (forced for the landscape) redraws it.
            const tip = (fam ? _kwTf("family of {n}: {members}", {n: fmtNum(f.variants),
                members: (f.members || []).map(m => m.term).join(", ")}) + " · " : "")
              + _kwTf("{n} mentions — click to zoom in", {n: fmtNum(f.mentions)});
            return `<button class="ls-chip" data-i18n-dyn style="font-size:${(11.5*scale).toFixed(1)}px"
              title="${esc(tip)}"
              data-on-click="pickTerm(${esc(JSON.stringify(f.term))})">${kwLabelHtml(f, {inButton: true})}${fam ? `<span class="muted"> ·${f.variants}</span>` : ""}</button>${kwSensesAfterHtml(f)}${kwQidHtml(f, {noDossier: true})}`;
          }).join("");
          return `<div class="ls-col"><div class="ls-h">${esc(t(g.label))} <span class="muted">${items.length}</span></div><div class="ls-chips">${chips}</div></div>`;
        }).join("");
        box.innerHTML = `<div class="ls-grid">${cols}</div>`;
      } catch (e) {
        if (e && e.notRead && ooKwNotRead(box, e, () => loadLandscape("now"))) return;
        box.innerHTML = `<div class="muted" style="margin-top:8px">Could not load: ${esc(e.message)}</div>`;
      }
    }

    // -- Keyword families: Insights DATA VIEW (read-only; invariant #8 content-first) -- //
    // 2026-07-18 field fix: curation (merge/split/overrides) relocated to Settings ->
    // Keywords (loadFamilyCuration below) -- this view shows the grouped data only, no
    // plumbing (checkboxes/Merge/✕ chips). Nothing lost: every control still exists there.
    function _famMemberList(f) {
      return (f.members || []).map(m => `<span translate="no">${esc(m.term)}</span>`).join(", ");
    }

    async function loadFamilies(now) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const list = $("fam-list");
      list.innerHTML = '<div class="muted">Loading…</div>';
      const kind = $("fam-kind").value;
      try {
        // 2026-07-18 field fix (§0 row 1): the kind filter is applied SERVER-SIDE, before
        // the limit -- `kind` here is always "entity" or "non_term" (never blank), so the
        // response already contains only non-term rows. NO client-side re-filter: a
        // filter-after-limit trim is exactly the bug this replaces (it silently starved
        // the entity view down to whatever stray rows survived a term-dominated top-N).
        const top = await api(kwP(`/api/insights/top?group=true&limit=80&kind=${encodeURIComponent(kind)}` + tgtLangParam()));
        const fams = top.terms || [];
        list.innerHTML = fams.length ? fams.map(f => `<div class="fam-row">
            <div class="fam-body"><div><b>${kwLabelHtml(f)}</b> <span class="pill">${esc(kwKindLabel(f.kind))}</span>
              ${f.manual ? '<span class="pill ok">manual</span>' : ""}
              ${f.ring_id ? `<button class="pill lvl-group" title="${esc(lvlTitle("group"))}" data-on-click="openConceptMap(${esc(JSON.stringify(f.ring_id))})">group</button>` : ""}
              <span class="muted">· ${esc(_kwTf("{n} mentions", {n: fmtNum(f.mentions)}))}</span></div>
              <div class="fam-chips muted">${_famMemberList(f)}</div></div></div>`
          ).join("") : '<div class="muted">No entity families yet. Articles are indexed on their own as they arrive.</div>';
      } catch (e) {
        if (e && e.notRead && ooKwNotRead(list, e, () => loadFamilies(true))) return;
        list.innerHTML = `<div class="muted">Could not load families: ${esc(e.message)}</div>`;
      }
    }

    // -- Settings -> Keywords: entity family CURATION (merge/split; relocated 2026-07-18) -- //
    // Only rows where a DECISION exists are shown: multi-member (variants>1), a group merge
    // (ring_id), or a family carrying a manual override -- never thousands of single-member
    // rows with nothing to do (§0 row 6).
    async function loadFamilyCuration(now) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const list = $("famc-list");
      if (!list) return;
      list.innerHTML = '<div class="muted">Loading…</div>';
      try {
        const [top, ov] = await Promise.all([
          api(kwP(`/api/insights/top?group=true&limit=200&kind=non_term` + tgtLangParam())),
          api("/api/insights/family/overrides"),
        ]);
        const overridden = new Set((ov.families || []).flatMap(f => f.members || []));
        const fams = (top.terms || []).filter(f =>
          f.variants > 1 || f.ring_id || f.manual ||
          (f.members || []).some(m => overridden.has(m.normalized)));
        list.innerHTML = fams.length ? fams.map(f => {
          const norms = JSON.stringify((f.members || []).map(m => m.normalized));
          const single = (f.members || []).length <= 1;
          const chips = (f.members || []).map(m =>
            `<button class="fam-chip" data-norm="${esc(m.normalized)}" data-kind="${esc(f.kind)}"
               data-single="${single ? "1" : "0"}"
               data-on-click="familySplit(this)"
               title="${single ? "nothing to split -- this family has only one member" : "split this form out"}"
               ><span translate="no">${esc(m.term)}</span>${single ? "" : " ✕"}</button>`).join("");
          // S3 (2026-07-18 default-on brief, conservative + browser-unverified per fork-3/Q6a):
          // a family collapsed in part by lemmatization (families.py conflated_by=["lemma"])
          // carries a small, honest marker -- reversible via the split control above, never a score.
          const lemmaTag = (f.conflated_by || []).includes("lemma")
            ? '<span class="pill" title="This grouping merges a form via lemmatization (e.g. study/studied). Split any member out above if a merge looks wrong.">conflated by lemma</span>'
            : "";
          return `<div class="fam-row">
            <input type="checkbox" class="fam-pick" data-norms="${esc(norms)}" data-kind="${esc(f.kind)}" data-label="${esc(f.term)}" aria-label="${esc(f.term)}" translate="no">
            <div class="fam-body"><div><b>${kwLabelHtml(f)}</b> <span class="pill">${esc(kwKindLabel(f.kind))}</span>
              ${f.manual ? '<span class="pill ok">manual</span>' : ""}
              ${f.ring_id ? `<button class="pill lvl-group" title="${esc(lvlTitle("group"))}" data-on-click="openConceptMap(${esc(JSON.stringify(f.ring_id))})">group</button>` : ""}
              ${lemmaTag}
              <span class="muted">· ${esc(_kwTf("{n} mentions", {n: fmtNum(f.mentions)}))}</span></div>
              <div class="fam-chips">${chips}</div></div></div>`;
        }).join("") : '<div class="muted">No families with a decision to review — grouping is fully automatic so far.</div>';
        renderFamOverrides(ov);
      } catch (e) {
        if (e && e.notRead && ooKwNotRead(list, e, () => loadFamilyCuration(true))) return;
        list.innerHTML = `<div class="muted">Could not load families: ${esc(e.message)}</div>`;
      }
    }

    function renderFamOverrides(ov) {
      const box = $("fam-overrides");
      if (!box) return;
      if (!ov.families || !ov.families.length) { box.innerHTML = ""; return; }
      box.innerHTML = `<h2 style="font-size:13px;margin:0 0 6px">Your manual overrides</h2>` +
        ov.families.map(f => `<div class="fam-ov">
          <span>${f.split ? "split" : "merge"}: <b>${esc(f.label || f.family_key)}</b>
            <span class="muted">${esc((f.members || []).join(", "))}</span></span>
          <button class="ghost tiny" data-members="${esc(JSON.stringify(f.members || []))}" data-on-click="familyResetGroup(this)">reset</button>
        </div>`).join("");
    }

    async function familySplit(btn) {
      if (btn.dataset.single === "1") {
        toast("Nothing to split — this family has only one member.");
        return;  // guarded no-op (§0 row 7): a single-member family has no meaningful split
      }
      try {
        await api("/api/insights/family/split", {method: "POST",
          body: JSON.stringify({normalized: btn.dataset.norm, kind: btn.dataset.kind})});
        toast("Split out."); loadFamilyCuration();
      } catch (e) { toast(_failMsg("Split failed: {error}", e), "err"); }
    }

    async function familyMerge() {
      const picks = [...document.querySelectorAll(".fam-pick:checked")];
      if (picks.length < 2) { toast("Tick at least two families to merge.", "err"); return; }
      const norms = picks.flatMap(p => JSON.parse(p.dataset.norms));
      const label = prompt("Name for the merged family:", picks[0].dataset.label || "");
      if (label === null) return;
      try {
        const r = await api("/api/insights/family/merge", {method: "POST",
          body: JSON.stringify({normalized: norms, label: label.trim() || undefined, kind: picks[0].dataset.kind})});
        const st = $("famc-status"); if (st) st.textContent = `Merged ${r.merged.length} forms into “${r.label}”.`;
        toast("Merged."); loadFamilyCuration();
      } catch (e) { toast(_failMsg("Merge failed: {error}", e), "err"); }
    }

    async function familyResetGroup(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Clear every override you set on this family? The automatic grouping returns."))) return;
      const members = JSON.parse(btn.dataset.members);
      try {
        for (const n of members) await api("/api/insights/family/override?normalized=" + encodeURIComponent(n), {method: "DELETE"});
        toast("Override cleared."); loadFamilyCuration();
      } catch (e) { toast(_failMsg("Reset failed: {error}", e), "err"); }
    }

    // -- Super-groups: groups of families ----------------------------------- //
    // Item #8 (an ooViz technique on a real surface): an honest DUMBBELL of a ring's
    // per-country distinct-ARTICLE spread vs total MENTIONS — the gap is amplification
    // (how many mentions per article), NEVER a fabricated curve. Counts only; built with the
    // ooViz.linearScale + niceTicks primitives (like renderStatMap templates choroplethData).
    // Every country in the payload is drawn, capped at _DUMBBELL_MAX with the drop DISCLOSED
    // (no silent truncation — the honesty rule).
    const _DUMBBELL_MAX = 15;
    function ringDumbbellSvg(rows, names, ringId) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (typeof ooViz === "undefined" || !ooViz.linearScale || !ooViz.niceTicks) return "";
      const data = (rows || []).filter(r => r.country && ((r.mentions || 0) || (r.articles || 0)))
        .sort((a, b) => (b.mentions || 0) - (a.mentions || 0));
      if (!data.length) return "";
      const shown = data.slice(0, _DUMBBELL_MAX), dropped = data.length - shown.length;
      const maxV = Math.max(1, ...shown.map(r => Math.max(r.mentions || 0, r.articles || 0)));
      const padL = 96, padR = 44, padT = 8, rowH = 22, W = 340;
      const H = padT * 2 + shown.length * rowH + 22;
      const x = ooViz.linearScale(0, maxV, padL, W - padR);
      const grid = ooViz.niceTicks(0, maxV, 4).map(v => {
        const gx = x(v).toFixed(1);
        return `<line x1="${gx}" y1="${padT}" x2="${gx}" y2="${(padT + shown.length * rowH).toFixed(1)}" stroke="var(--border-soft)" stroke-width="1"/>`
          + `<text x="${gx}" y="${(padT + shown.length * rowH + 14).toFixed(1)}" text-anchor="middle" font-size="9" fill="var(--muted)">${esc(String(v))}</text>`;
      }).join("");
      // §D: every bar drills into the exact corpus (group's keyword ids ∩ that
      // country -> article ids), when ringId is supplied.
      const bars = shown.map((r, i) => {
        const cy = (padT + i * rowH + rowH / 2).toFixed(1);
        const xa = x(r.articles || 0), xm = x(r.mentions || 0);
        const lo = Math.min(xa, xm).toFixed(1), hi = Math.max(xa, xm).toFixed(1);
        // Q302 in an SVG: the axis label is the alpha-3 CODE, and the title attribute IS the
        // hover, so the localised NAME goes there -- same split as `ooCountryCell`,
        // expressed in the two SVG nodes that play those parts. The server's own
        // `names` map wins over the browser's when it has an entry (it is the one
        // that knows a code this app made up), and `ooCountryName` is the fallback
        // rather than an uppercased alpha-2, which was never the name it claimed.
        const cc = esc(ooCountryCode(r.country) || String(r.country || "").toUpperCase());
        const nm = esc((names && names[ooCountryKey(r.country)]) || ooCountryName(r.country, "") || cc);
        const clickable = ringId
          ? ` style="cursor:pointer" data-on-click="_conceptDrillCountry(${esc(JSON.stringify(ringId))},${esc(JSON.stringify(r.country))})"` : "";
        return `<g${clickable} title="${nm}">`
          + `<text x="${padL - 6}" y="${(+cy + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--fg)">${cc}</text>`
          + `<line x1="${lo}" y1="${cy}" x2="${hi}" y2="${cy}" stroke="var(--muted)" stroke-width="2" opacity="0.5"/>`
          + `<circle cx="${xa.toFixed(1)}" cy="${cy}" r="4" fill="var(--accent)" title="${nm}: ${r.articles} ${esc(t("articles"))}"></circle>`
          + `<circle cx="${xm.toFixed(1)}" cy="${cy}" r="4" fill="var(--muted)" title="${nm}: ${r.mentions} ${esc(t("mentions"))}"></circle></g>`;
      }).join("");
      const legend = `<div class="hint" style="margin-top:2px"><span style="color:var(--accent)">●</span> ${esc(t("articles"))} · <span style="color:var(--muted)">●</span> ${esc(t("mentions"))}`
        + (dropped ? ` · <span class="muted">${esc(t("+ {n} more (not shown)").replace("{n}", () => dropped))}</span>` : "") + `</div>`;
      return `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="${esc(t("Per-country articles vs mentions"))}" style="max-width:${W}px;height:auto">${grid}${bars}</svg>${legend}`;
    }
    // Cross-language ring -> per-language mention breakdown, indexed from /top?group=true
    // (best-effort: only rings that fall in the fetched top-N carry a language breakdown).
    let _ringLangIndex = {};

    // -- Concept-map §D: the two-tier circled browse ------------------------------
    // Replaces the flat 540-item <select> with super-group chips (⦾⦾) -> click one
    // -> its member group (ring) chips (⦾) below, an "Ungrouped concepts" bucket so
    // no ring is ever unreachable, and a type-ahead filter. State kept module-level
    // so a refresh (loadSuperGroups) or a deep link (openConceptMap) can re-render
    // without re-fetching.
    let _conceptSupergroups = [], _conceptRings = [];
    let _conceptActiveBucket = null;   // a super-group id, "_ungrouped_", or null
    let _conceptSelectedRing = null;   // the currently-mapped group (ring) id, or null
    let _conceptFilterQ = "";
    let _conceptPendingRing = null;    // openConceptMap's deep-link target, applied once data loads

    function _conceptRingToSupers() {
      // ring_id -> [{id, name}] -- a ring MAY belong to several super-groups; it is
      // shown under every one (plural membership, never silently picking one).
      const idx = {};
      _conceptSupergroups.forEach((sg) => (sg.members || []).forEach((m) => {
        if (!m.ring_id) return;
        (idx[m.ring_id] = idx[m.ring_id] || []).push({ id: sg.id, name: sg.name });
      }));
      return idx;
    }

    function _conceptMatches(label) {
      if (!_conceptFilterQ) return true;
      return (label || "").toLowerCase().includes(_conceptFilterQ);
    }

    // Row 367: the browse is drawn from what it holds (the super-groups, the rings, the bucket and ring chosen), so a
    // language switch draws it again through repaintConceptBrowse, from app-boot's ONE oo:langchange listener; a browse
    // never drawn is left alone and nothing is read.
    let _conceptDrawn = false;
    function repaintConceptBrowse() { if (_conceptDrawn) renderConceptBrowse(); }
    function renderConceptBrowse() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const supersHost = $("sg-concept-supers"), groupsHost = $("sg-concept-groups"),
        crumbHost = $("sg-concept-crumb");
      if (!supersHost || !groupsHost) return;
      _conceptDrawn = true;
      const ringToSupers = _conceptRingToSupers();
      const groupedRingIds = new Set(Object.keys(ringToSupers));
      const ungrouped = _conceptRings.filter((r) => !groupedRingIds.has(r.id));

      // Tier 1: every super-group, plus a synthetic "Ungrouped concepts" bucket
      // (only when at least one ring has no super-group parent).
      const superChips = _conceptSupergroups
        .filter((sg) => _conceptMatches(sg.name))
        .map((sg) => `<button class="chip lvl-super${_conceptActiveBucket === sg.id ? " active" : ""}"
           data-on-click="selectConceptBucket(${sg.id})" title="${esc(lvlTitle("super"))}">⦾⦾ ${esc(sg.name)}</button>`)
        .join(" ");
      const ungroupedChip = ungrouped.length && _conceptMatches(t("Ungrouped concepts"))
        ? `<button class="chip${_conceptActiveBucket === "_ungrouped_" ? " active" : ""}"
             data-on-click="selectConceptBucket('_ungrouped_')">${esc(t("Ungrouped concepts"))} <span class="muted">${ungrouped.length}</span></button>`
        : "";
      supersHost.innerHTML = (superChips || ungroupedChip)
        ? superChips + (ungroupedChip ? " " + ungroupedChip : "")
        : `<div class="muted">${esc(t("No super-groups yet."))}</div>`;

      // Tier 2: the active bucket's group (ring) chips.
      let members = [];
      if (_conceptActiveBucket === "_ungrouped_") members = ungrouped;
      else if (_conceptActiveBucket) {
        const sg = _conceptSupergroups.find((s) => s.id === _conceptActiveBucket);
        const ringIds = new Set((sg && sg.members || []).filter((m) => m.ring_id).map((m) => m.ring_id));
        members = _conceptRings.filter((r) => ringIds.has(r.id));
      }
      groupsHost.innerHTML = members.length
        ? members.filter((r) => _conceptMatches(r.id) || _conceptMatches((r.languages || []).join("/")))
            // A break opportunity after each "/" and a chip no wider than its row: a ring
            // in many languages joined "(ara/deu/eng/…)" into one unbreakable word, and at
            // 375 px that chip pushed the page 6 px sideways (row R, R8).
            .map((r) => `<button class="chip lvl-group${_conceptActiveBucket && r.id === _conceptSelectedRing ? " active" : ""}"
               style="max-width:100%;overflow-wrap:anywhere"
               data-on-click="selectConceptGroup(${esc(JSON.stringify(r.id))})" title="${esc(lvlTitle("group"))}">⦾ ${esc(r.id)}
               <span class="muted">(${(r.languages || []).map((l) => ooLangCell(l)).join("/<wbr>")})</span></button>`).join(" ")
        : (_conceptActiveBucket ? `<div class="muted">${esc(t("No groups in this bucket."))}</div>` : "");

      // The clickable path breadcrumb (reuses the shared component from §B).
      const crumbSegs = [];
      if (_conceptActiveBucket && _conceptActiveBucket !== "_ungrouped_") {
        const sg = _conceptSupergroups.find((s) => s.id === _conceptActiveBucket);
        if (sg) crumbSegs.push({ level: "super", label: sg.name, onClick: () => selectConceptBucket(sg.id) });
      } else if (_conceptActiveBucket === "_ungrouped_") {
        crumbSegs.push({ level: "keyword", label: t("Ungrouped concepts"), onClick: () => selectConceptBucket("_ungrouped_") });
      }
      if (_conceptSelectedRing) crumbSegs.push({ level: "group", label: _conceptSelectedRing, onClick: () => selectConceptGroup(_conceptSelectedRing) });
      if (crumbHost) crumbHost.innerHTML = lvlBreadcrumb(crumbSegs);
    }

    function selectConceptBucket(id) {
      _conceptActiveBucket = id;
      _conceptSelectedRing = null;
      renderConceptBrowse();
    }
    function selectConceptGroup(ringId) {
      _conceptSelectedRing = ringId;
      renderConceptBrowse();
      showRingMap(ringId);
    }
    function filterConceptBrowse(qstr) {
      _conceptFilterQ = (qstr || "").trim().toLowerCase();
      renderConceptBrowse();
    }
    // The deep link every ⦾ group chip in the app can call: jump to Insights ->
    // Groups, land on the right bucket (the ring's FIRST super-group, else the
    // Ungrouped bucket), and open its map -- mirrors openSupergroup's deferred
    // scroll-to-target pattern for when the data hasn't loaded yet.
    function openConceptMap(ringId) {
      _conceptPendingRing = ringId;
      showTab("insights");
      if (_insSubtabs) _insSubtabs.select("supergroups"); else showInsightCat("supergroups");
      if (_insLoaded.has("supergroups")) _conceptApplyPending();
    }
    function _conceptApplyPending() {
      if (!_conceptPendingRing) return;
      const ringId = _conceptPendingRing; _conceptPendingRing = null;
      const ringToSupers = _conceptRingToSupers();
      const parents = ringToSupers[ringId];
      selectConceptBucket(parents && parents.length ? parents[0].id : "_ungrouped_");
      selectConceptGroup(ringId);
      const el = $("sg-ringmap"); if (el && el.scrollIntoView) el.scrollIntoView({ behavior: "smooth", block: "center" });
    }

    // What the ring map last drew, so a language switch redraws its legend, caveat and
    // worldview picker (t()'d at render, out of the walker's reach) from the payload it
    // already holds -- never a fetch (row R, R4).
    let _ringMapLast = null;
    // The newest load's ticket: an answer that arrives after a newer group was picked (or the picker was cleared)
    // is dropped, so a slow response never paints over the group the reader chose last.
    let _ringSeq = 0;
    // What the host shows while no map is being drawn (empty after a clear, the loading line, not found, an error),
    // so a draw that finishes late can put it back after the map it painted over it.
    let _ringHostNote = "";
    function repaintRingMapFromCache() {
      const host = $("sg-ringmap");
      // _ringMapLast is non-null only while the host shows exactly that payload (it is cleared when another
      // group starts loading and when one is not found), so the EMPTY states -- which draw no svg and carry the
      // caveat -- repaint in the new language too.
      if (!_ringMapLast || !host) return;
      showRingMap(_ringMapLast.ringId, _ringMapLast.d);
    }
    // Item #4: render a cross-language ring's coverage on the ooMap component — where the
    // concept is covered (by the producing source's country) + its per-language split.
    // Counts only, no score; unknown country is shown honestly, never mapped or guessed.
    // `cached` is a payload this map already drew (the language-switch redraw): no fetch.
    async function showRingMap(ringId, cached) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // A template, so the FRAME translates and the two numbers stay data. Guarded on
      // tf EXISTING rather than falling back to identity: an identity fallback would
      // render the literal "{shown}" to the reader (the broken-frame rule).
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : null;
      const host = $("sg-ringmap"), detail = $("sg-ringmap-detail");
      if (!host) return;
      if (!ringId) { _ringSeq++; _ringHostNote = ""; host.innerHTML = ""; if (detail) detail.innerHTML = ""; _ringMapLast = null; return; }
      const ticket = cached ? _ringSeq : ++_ringSeq;
      if (!cached) {
        _ringMapLast = null;
        host.innerHTML = _ringHostNote = `<div class="muted">${esc(t("Loading…"))}</div>`;
        if (detail) detail.innerHTML = "";
      }
      try {
        const d = cached || await api("/api/insights/ring-countries?ring_id=" + encodeURIComponent(ringId));
        if (ticket !== _ringSeq) return;  // a newer pick (or a cleared picker) owns the host now
        if (!d.found) { host.innerHTML = _ringHostNote = `<div class="muted">${esc(t("No cross-country coverage for this concept yet."))}</div>`; return; }
        _ringMapLast = { ringId, d };
        const values = {}, names = {}; let unloc = null;
        (d.countries || []).forEach(c => {
          if (!c.country) { unloc = c; return; }            // unlocated bucket — never mapped
          // Keyed by the map's own (alpha-2) key: the payload's `country` is alpha-3 (Q304).
          const key = ooCountryKey(c.country);
          values[key] = c.articles;                        // distinct-article spread per country
          names[key] = (typeof ooRegionName === "function") ? ooRegionName(c.country) : String(c.country).toUpperCase();
        });
        const label = d.label || ringId;
        // Anti-capping: the polygons are a bounded LIST, so the figure announced beside
        // the map is the payload's exact n_countries, never the number of shapes drawn.
        // When the two differ the ratio is stated -- visibly, and in the map's own aria
        // label, so a screen reader is not the one reader left with the cap.
        const shownCountries = Object.keys(values).length;
        // NO fallback to the drawn count when n_countries is absent: that IS the cap
        // this change removes, so defaulting to it would put the defect back through
        // the error path. It cannot happen anyway -- the read cache is an in-process
        // SimpleCache, so a payload predating the field cannot outlive the deploy that
        // adds it -- and if it ever did, the label carries NO number rather than one
        // that might silently be a bound.
        const totalCountries = (d.n_countries != null) ? d.n_countries : null;
        const countLine = (totalCountries == null) ? ""
          : (d.truncated && tf)
            ? tf("Countries listed: {shown} of {total}", {shown: shownCountries, total: totalCountries})
            : `${totalCountries} ${t("countries")}`;
        const ariaLabel = countLine ? `${label} — ${countLine}` : label;
        // An empty concept's caveat carries its own fixed template and the count to fill it with: the frame
        // translates, the number stays data (tf), and the plain sentence is the fallback. It is shown in the empty
        // state too, because "every keyword of this group is hidden" must not read as "no located sources".
        const ringCaveat = d.caveat_i18n && tf ? tf(d.caveat_i18n, d.caveat_vars) : (d.caveat ? t(d.caveat) : "");
        if (!shownCountries) {
          host.innerHTML = `<div class="muted">${esc(t("No located sources for this concept yet."))}</div>`
            + (ringCaveat ? `<div class="hint" style="color:var(--caveat);margin-top:4px">${esc(ringCaveat)}</div>` : "");
        } else {
          host.innerHTML = "";
          // §D: every country polygon drills into the exact corpus (this group's
          // keyword ids ∩ that source country -> article ids) via openAnalysisForIds.
          await ooMap(host, {
            values, names, unit: t("articles"),
            valueLabel: (iso, v) => `${v} ${t("articles")}`,
            aria: ariaLabel,
            // The endpoint's method and caveat are fixed sentences, keyed x12 (row R, R5):
            // passed raw they read in English under every locale.
            method: d.method ? t(d.method) : "", caveat: ringCaveat,
            onCountry: (iso) => _conceptDrillCountry(ringId, iso),
          });
          // ooMap awaits its own geometry loads, so an older draw can finish after a newer pick (or a cleared
          // picker): it must not write its detail, and whatever it painted into the host is put right.
          if (ticket !== _ringSeq) {
            if (_ringMapLast) showRingMap(_ringMapLast.ringId, _ringMapLast.d);
            else host.innerHTML = _ringHostNote;
            return;
          }
        }
        // Detail: the per-language mention split (from /top?group=true) + unlocated + a table.
        const lb = _ringLangIndex[ringId];
        const langBd = (lb && Object.keys(lb).length)
          ? `<div class="hint" style="margin-top:4px">` + ooLabelHtml(`<b>${esc(t("By language"))}</b>`,
            // Q306's display step: every language CODE on screen is 639-2/T with the
            // name in the hover -- these two lines and the group chips printed the
            // stored 639-1 (`es 84 · en 47`), the one place the sweep missed (L10).
              Object.entries(lb).sort((a, b) => b[1] - a[1]).map(([lg, n]) =>
                `${lg === "?" ? esc(t("unknown")) : ooLangCell(lg)} <span class="muted">${n}</span>`).join(" · "))
            + ` <span class="muted">— ${esc(t("mentions per language"))}</span></div>`
          : "";
        const langs = (d.languages || []).length
          ? `<div class="hint">${ooLabelHtml(`<b>${esc(t("Languages"))}</b>`, (d.languages || []).map((l) => ooLangCell(l)).join(" · "))}</div>` : "";
        // §D: the "not mapped" bucket is CLICKABLE too -- often the largest bucket,
        // and it must be investigable, never a dead end.
        const unlocNote = unloc
          ? `<button class="secondary" style="display:block;width:100%;text-align:left;margin-top:6px" data-on-click="_conceptDrillCountry(${esc(JSON.stringify(ringId))}, null)">`
            + ooLabelHtml(esc(t("Not mapped (source country unknown)")), `${unloc.articles} ${esc(t("articles"))} · ${unloc.mentions} ${esc(t("mentions"))}`) + `</button>` : "";
        const rows = (d.countries || []).filter(c => c.country)
          .map(c => `<tr style="cursor:pointer" tabindex="0" data-on-click="_conceptDrillCountry(${esc(JSON.stringify(ringId))},${esc(JSON.stringify(c.country))})" data-on-key="Enter Space" data-on-keydown="ooPrevent(event);_conceptDrillCountry(${esc(JSON.stringify(ringId))},${esc(JSON.stringify(c.country))})">`
            + `<td>${ooCountryCell(c.country)}</td><td style="text-align:right">${c.articles}</td><td style="text-align:right">${c.mentions}</td></tr>`).join("");
        const tbl = rows
          ? `<table style="margin-top:8px"><thead><tr><th>${esc(t("Country"))}</th><th style="text-align:right">${esc(t("Articles"))}</th><th style="text-align:right">${esc(t("Mentions"))}</th></tr></thead><tbody>${rows}</tbody></table>` : "";
        // Item #8: an honest per-country dumbbell (articles vs mentions) above the table.
        const dumb = ringDumbbellSvg((d.countries || []).filter(c => c.country), names, ringId);
        // The same ratio the aria carries, VISIBLE by default (a bound on what is drawn
        // is a caveat, and this one governs the map, the dumbbell and the table alike).
        // Emitted only when the list really is short of the total -- a note that always
        // rendered would claim a truncation the data does not exhibit.
        const truncNote = (d.truncated && tf)
          ? `<div class="hint">${esc(countLine)}</div>` : "";
        if (detail) detail.innerHTML = langs + langBd + truncNote + unlocNote + dumb + tbl;
      } catch (e) {
        if (ticket !== _ringSeq) return;  // the newer pick's own draw stands, not this late error
        _ringMapLast = null;  // the host now shows an error, not that payload: a language switch must not redraw it
        host.innerHTML = _ringHostNote = `<div class="muted">${esc(e && e.message || e)}</div>`;
      }
    }
    // §D: the shared country-cell drill -- exact article ids behind (ring, country),
    // via the /ring-country-articles endpoint (same keyword resolution as the
    // summary table, so the drilled set can never disagree with the number beside
    // it), opened as a fresh corpus. country===null resolves the "not mapped"
    // bucket, never a silent drop.
    async function _conceptDrillCountry(ringId, country) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const d = await api("/api/insights/ring-country-articles?ring_id=" + encodeURIComponent(ringId)
          + (country ? "&country=" + encodeURIComponent(country) : ""));
        if (!d.article_ids || !d.article_ids.length) { toast(t("No articles found for this cell.")); return; }
        const place = country
          ? ((typeof ooRegionName === "function") ? ooRegionName(country) : String(country).toUpperCase())
          : t("not mapped");
        openAnalysisForIds(d.article_ids, `${ringId} · ${place}`);
      } catch (e) { toast(t("Drill failed: ") + (e && e.message || e), "err"); }
    }
    async function loadSuperGroups(now) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("sg-list");
      // Row 367: the list, its basis chip and its loading and failure lines are held, so they follow a language switch.
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        // series_top: only the top-mentioned groups get a windowed rate + sparkline
        // (S1.5, bounded — never all ~77 groups on every load).
        const [sgs, top, rings] = await Promise.all([
          api("/api/insights/supergroups?series_top=12&window_days=7&target_lang=" + encodeURIComponent(uiLangCode())),
          api(kwP("/api/insights/top?group=true&limit=200" + tgtLangParam())),
          api("/api/insights/rings"),
        ]);
        // (S5: the add-family/add-ring datalists moved to the Settings curation
        // panel — this data view no longer populates them.)
        // Item #4: index the per-language mention breakdown carried by grouped ring rows,
        // and fill the ring-map picker (kept selection across a refresh).
        _ringLangIndex = {};
        (top.terms || []).forEach(f => { if (f.ring_id && f.language_breakdown) _ringLangIndex[f.ring_id] = f.language_breakdown; });
        // §D: the two-tier circled browse replaces the flat 540-item dropdown --
        // super-group chips (⦾⦾) -> click one -> its group (ring) chips (⦾) below,
        // plus an "Ungrouped concepts" bucket so a ring with no super-group parent
        // stays reachable (never silently dropped from the picker).
        _conceptSupergroups = sgs.supergroups || [];
        _conceptRings = rings.rings || [];
        renderConceptBrowse();
        ooLiveHtml(box, () => (sgs.supergroups.length ? sgs.supergroups.map(sgCard).join("")
          : `<div class="muted">${esc(t("No super-groups yet. Create one above, then add families or groups to it."))}</div>`));
        const bc = $("sg-basis"); if (bc) ooLiveHtml(bc, () => basisChip(sgs.counts));
      } catch (e) {
        if (e && e.notRead && ooKwNotRead(box, e, () => loadSuperGroups(true))) return;
        const msg = e.message;
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Could not load") + ": " + msg)}</div>`);
      }
      _sgScrollToTarget();  // S3: land on the deep-linked group after it renders
      _conceptApplyPending();  // §D: land on the deep-linked concept-map ring, if any
    }

    // S3 (keyword -> super-group navigation): jump from anywhere (the Keywords-subtab
    // chip, a future card) to the Groups surface, scrolled to the exact group. Deep
    // link via a pending target so it works whether Groups was already loaded (an
    // instant scroll) or is loading now (loadSuperGroups scrolls when it finishes).
    let _sgScrollTo = null;
    function openSupergroup(sgId) {
      _sgScrollTo = sgId;
      showTab("insights");
      if (_insSubtabs) _insSubtabs.select("supergroups"); else showInsightCat("supergroups");
      if (_insLoaded.has("supergroups")) _sgScrollToTarget();
    }
    function _sgScrollToTarget() {
      if (_sgScrollTo == null) return;
      const id = _sgScrollTo; _sgScrollTo = null;
      const el = document.getElementById("sg-card-" + id);
      if (el && el.scrollIntoView) el.scrollIntoView({behavior: "smooth", block: "center"});
    }

    // S5 (curation relocated to Settings -> Keywords, §0 row 9): sgCard is now the
    // READ-ONLY DATA VIEW (Insights -> Groups) -- stats, dominance, trend, members
    // with provenance, but no create/add/remove/delete. sgCurationCard (below) is
    // the interactive counterpart rendered ONLY in Settings.
    function sgCard(g) {
      // Row 7 (display noise): zero-mention members collapse behind a count instead
      // of rendering a flat wall of empty chips.
      const shown = g.members.filter(m => m.mentions > 0);
      const zeroCount = g.members.length - shown.length;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const chips = shown.length ? shown.map(m => {
        const isRing = !!m.ring_id;
        // THE ONE LABEL (M7): a family member is a keyword like any other, translated or
        // tagged by the same rules; a ring member is the concept, named in the reader's
        // language with its id in the hover (the ring has no single source language, so
        // it draws no "translated from" tag -- the same rule a merged ring row follows).
        const label = kwLabelHtml(Object.assign({}, m, {term: isRing ? m.ring_id : m.normalized}), {inButton: true});
        const inner = isRing
          ? `⊕ ${label} <span class="muted">${esc(_kwTf("group · {n}", {n: (m.ring_members || []).length}))}</span>`
          : label;
        // Row 2 (cross-group overlap): a member also counted in other groups gets
        // that stated in its hover, never silently summed as if exclusive.
        const alsoIn = (m.also_in && m.also_in.length)
          ? " — " + _kwTf("also in: {groups}", {groups: m.also_in.join(", ")}) : "";
        // §B circle grammar: a ring/group member gets the box-shadow ring + the
        // translated level hover appended (colour reinforces, the hover carries it).
        const levelTip = isRing ? " — " + lvlTitle("group") : "";
        const tip = esc(t("Open this keyword's own analysis window") + alsoIn + levelTip);
        // A data chip navigates (its own analysis window) rather than mutating the
        // group -- curation actions live in Settings now.
        // §D: a separate map deep-link (never hijacking the chip's own openCorpus
        // action) -- "every ⦾ group chip in the app deep-links to this map".
        const mapLink = isRing
          ? ` <button class="ghost tiny" title="${esc(t("Open on the cross-country concept map"))}"
               data-on-click="openConceptMap(${esc(JSON.stringify(m.ring_id))})">🗺</button>` : "";
        return `<button class="chip${isRing ? " lvl-group" : ""}" data-on-click="openCorpus(${esc(JSON.stringify(m.normalized))})"
           title="${tip}">${inner} <span class="muted">${m.mentions}</span>${alsoIn ? " *" : ""}</button>${kwSensesAfterHtml(m)}${kwQidHtml(m, {noDossier: true})}${mapLink}`;
      }).join("")
        : `<span class="muted">${esc(t("No members yet."))}</span>`;
      const tf = (s2, v) => (window.OOI18N && OOI18N.tf) ? OOI18N.tf(s2, v)
        : String(s2).replace(/\{(\w+)\}/g, (m0, k) => (v && v[k] != null) ? String(v[k]) : m0);
      const zeroChip = zeroCount > 0
        ? `<span class="muted" translate="no" title="${esc(g.members.filter(m => m.mentions === 0).map(m => m.normalized).join(", "))}">${esc(tf("+{n} with no mentions yet", {n: zeroCount}))}</span>`
        : "";
      // Row 1 (dominance): the mandatory "which member accounts for the total"
      // disclosure — a group total without it misleads by construction. Keyed as one
      // frame (M14): the member is data, the sentence around it translates.
      // The member is named as its chip names it (M7): "voting" read "voting" in the French
      // line directly above a chip reading "vote".
      const domM = g.dominance ? g.members.find(m => m.normalized === g.dominance.member) : null;
      const domName = (domM && typeof kwLabelParts === "function")
        ? (kwLabelParts(Object.assign({}, domM, {term: domM.ring_id || domM.normalized})).shown || g.dominance.member)
        : (g.dominance && g.dominance.member);
      const domLine = g.dominance
        ? `<div class="hint muted" style="margin-top:2px">${esc(tf("Dominated by “{member}” ({share}% of this total)", {member: domName, share: Math.round(g.dominance.share * 100)}))}</div>`
        : "";
      // S1.5: a windowed rate + sparkline, present only on the top series_top groups
      // (bounded — never all groups); both summed over the SAME deduped id set the
      // headline total uses, so the chart can never disagree with the number beside it.
      const rateLine = g.rate
        ? `<div class="hint muted" style="margin-top:2px">${esc(growthFallback(g.rate, {window: true})
            || trendRateText(g.rate, {window: true}))}</div>`
        : "";
      // PRH-31: drawn on the SERVER'S window, not on the points. The series omits
      // its zero days, so an index-placed chart renders day 1 and day 5 adjacent —
      // a run where there was a gap. `series_window` is the axis those points were
      // sliced against; without it a term whose newest mention is older than the
      // window also silently rescales, hiding the quiet tail the rate beside it is
      // reporting. dashChartSvg's shared-time mode then breaks the line at real
      // gaps and says so ("a gap is not a zero").
      const spark = (g.series && g.series.length)
        ? `<div class="sg-spark" style="margin-top:6px">${dashChartSvg(
            g.series.map(p => ({observed_on: p.date, price: p.count})), "",
            g.series_window ? {t0: g.series_window.start, t1: g.series_window.end} : {})}${ooUndatedMark(g.undated)}</div>`
        : "";
      return `<div class="sg-card" id="sg-card-${g.id}">
        <div class="sg-head"><b class="lvl-super" title="${esc(lvlTitle("super"))}">${esc(g.name)}</b>
          <span class="muted">· ${esc(tf(g.count === 1 ? "{n} member · {m} mentions" : "{n} members · {m} mentions", {n: g.count, m: g.mentions}))}</span></div>
        ${domLine}${rateLine}${spark}
        <div class="fam-chips" style="margin-top:6px">${chips}${zeroChip ? " " + zeroChip : ""}</div></div>`;
    }

    async function createSuperGroup() {
      // S5 (curation relocated to Settings): the create input lives at Settings ->
      // Keywords now; Insights -> Groups keeps only the read-only data view.
      const name = $("sgc-name").value.trim();
      if (!name) { toast("Name the super-group.", "err"); return; }
      try {
        await api("/api/insights/supergroups", {method: "POST", body: JSON.stringify({name})});
        $("sgc-name").value = ""; toast("Super-group created."); loadSupergroupCuration();
        if (_insLoaded.has("supergroups")) loadSuperGroups();  // keep the data view in sync
      } catch (e) { toast(_failMsg("Create failed: {error}", e), "err"); }
    }

    // -- Super-group CURATION (Settings -> Keywords; the interactive counterpart of
    // the read-only sgCard data view in Insights -> Groups) ------------------------
    async function loadSupergroupCuration(now) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const box = $("sgc-list");
      if (!box) return;
      box.innerHTML = '<div class="muted">Loading…</div>';
      try {
        const [sgs, top, rings] = await Promise.all([
          api("/api/insights/supergroups"),  // no series_top -- curation needs no rate/sparkline
          api(kwP("/api/insights/top?group=true&limit=200" + tgtLangParam())),
          api("/api/insights/rings"),
        ]);
        $("sg-family-options").innerHTML = (top.terms || []).map(f =>
          `<option value="${esc(f.normalized)}" translate="no">${esc(f.term)} (${f.mentions})</option>`).join("");
        $("sg-ring-options").innerHTML = (rings.rings || []).map(r =>
          `<option value="${esc(r.id)}">${esc(r.id)} — ${esc((r.languages || []).join("/"))}</option>`).join("");
        box.innerHTML = sgs.supergroups.length ? sgs.supergroups.map(sgCurationCard).join("")
          : '<div class="muted">No super-groups yet. Create one above, then add families or groups to it.</div>';
      } catch (e) {
        if (e && e.notRead && ooKwNotRead(box, e, () => loadSupergroupCuration(true))) return;
        box.innerHTML = `<div class="muted">Could not load: ${esc(e.message)}</div>`;
      }
    }

    function sgCurationCard(g) {
      const chips = g.members.length ? g.members.map(m => {
        const isRing = !!m.ring_id;
        const inner = isRing
          ? `⊕ ${esc(m.ring_id)}${kwTransHtml(m)} <span class="muted">group·${(m.ring_members || []).length}</span>`
          : `<span translate="no">${esc(m.normalized)}</span>`;
        // §B circle grammar: the group ring + its translated level hover, appended
        // to the existing member-list tip (never replacing it).
        const baseTip = isRing ? esc((m.ring_members || []).join(" · ")) : "remove from this group";
        const tip = isRing ? baseTip + " — " + esc(lvlTitle("group")) : baseTip;
        // §D: a separate map deep-link (never hijacking the chip's own remove
        // action) -- "every ⦾ group chip in the app deep-links to this map".
        const mapLink = isRing
          ? ` <button class="ghost tiny" title="Open on the cross-country concept map"
               data-on-click="openConceptMap(${esc(JSON.stringify(m.ring_id))})">🗺</button>` : "";
        return `<button class="fam-chip${isRing ? " lvl-group" : ""}" data-sg="${g.id}" data-norm="${esc(m.normalized)}" data-on-click="sgRemoveMember(this)"
           title="${tip}">${inner} <span class="muted">${m.mentions}</span> ✕</button>${mapLink}`;
      }).join("")
        : '<span class="muted">No members yet — add a family or a group below.</span>';
      return `<div class="sg-card">
        <div class="sg-head"><b class="lvl-super" title="${esc(lvlTitle("super"))}">${esc(g.name)}</b>
          <span class="muted">· ${g.count} member${g.count === 1 ? "" : "s"}</span>
          <button class="ghost tiny" style="margin-left:auto" data-sg="${g.id}" data-name="${esc(g.name)}"
            data-on-click="deleteSuperGroup(this)">delete</button></div>
        <div class="fam-chips" style="margin-top:6px">${chips}</div>
        <div class="row" style="margin-top:8px">
          <div style="flex:2"><input class="sg-fam-in" list="sg-family-options" placeholder="add a family…"
            data-sg="${g.id}" data-on-key="Enter" data-on-keydown="sgAddMember(this)"></div>
          <div style="flex:0 0 auto;align-self:end"><button class="secondary"
            data-on-click="sgAddMemberFrom(this)">Add family</button></div>
          <div style="flex:2"><input class="sg-ring-in" list="sg-ring-options" placeholder="add a group (one concept, many languages)…"
            data-sg="${g.id}" data-on-key="Enter" data-on-keydown="sgAddRing(this)"></div>
          <div style="flex:0 0 auto;align-self:end"><button class="secondary"
            data-on-click="sgAddRingFrom(this)">Add group</button></div>
        </div></div>`;
    }

    // The row's Add buttons pass themselves; the input is the row's own field.
    function sgAddMemberFrom(btn) { return sgAddMember(btn.closest(".row").querySelector(".sg-fam-in")); }
    function sgAddRingFrom(btn) { return sgAddRing(btn.closest(".row").querySelector(".sg-ring-in")); }
    async function sgAddMember(input) {
      const sg = input.dataset.sg, norm = input.value.trim();
      if (!norm) return;
      try {
        await api(`/api/insights/supergroups/${sg}/members`, {method: "POST", body: JSON.stringify({normalized: [norm]})});
        toast("Added."); loadSupergroupCuration();
        if (_insLoaded.has("supergroups")) loadSuperGroups();
      } catch (e) { toast(_failMsg("Add failed: {error}", e), "err"); }
    }

    async function sgAddRing(input) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const sg = input.dataset.sg, ring = input.value.trim();
      if (!ring) return;
      try {
        await api(`/api/insights/supergroups/${sg}/members`, {method: "POST", body: JSON.stringify({rings: [ring]})});
        toast(t("Group added.")); loadSupergroupCuration();
        if (_insLoaded.has("supergroups")) loadSuperGroups();
      } catch (e) { toast(_failMsg("Add group failed: {error}", e), "err"); }
    }

    async function sgRemoveMember(btn) {
      try {
        await api(`/api/insights/supergroups/${btn.dataset.sg}/members?normalized=` + encodeURIComponent(btn.dataset.norm), {method: "DELETE"});
        loadSupergroupCuration();
        if (_insLoaded.has("supergroups")) loadSuperGroups();
      } catch (e) { toast(_failMsg("Remove failed: {error}", e), "err"); }
    }

    async function deleteSuperGroup(btn) {
      if (!confirm(`Delete super-group "${btn.dataset.name}"? (keyword data is untouched)`)) return;
      try {
        await api(`/api/insights/supergroups/${btn.dataset.sg}`, {method: "DELETE"});
        toast("Deleted."); loadSupergroupCuration();
        if (_insLoaded.has("supergroups")) loadSuperGroups();
      } catch (e) { toast(_failMsg("Delete failed: {error}", e), "err"); }
    }

    // -- Keyword explorer (Item AC: explore by tag, hide, apply baseline tags) ---- //
    let _kxAutoBackfilled = false;
    async function loadKeywordExplorer() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("kx-facets");
      if (!box) return;
      // Row 367: every line this explorer draws is held, so it follows a language switch.
      ooLiveHtml(box, () => '<div class="muted">' + esc(t("Loading…")) + '</div>');
      const kwBox = $("kx-keywords");
      if (kwBox) { ooLive(kwBox, null); kwBox.innerHTML = ""; }
      try {
        const f = await api("/api/insights/keyword-tags/facets");
        // §3.H: tagging at ingest is forward-only, so a pre-existing corpus shows no
        // tags until a backfill runs. Auto-apply the baseline tags ONCE (silent, local,
        // idempotent — the auto-index #21 pattern) when the explorer opens empty. The
        // backfill is now a ~1-min background job (returns {started, job}), so we POLL
        // it to completion BEFORE re-rendering — the old code re-rendered the instant it
        // STARTED (still empty) and the one-shot guard never retried.
        const empty = (f.axes || ["type", "topic"]).every(ax => !((f.facets && f.facets[ax]) || []).length);
        if (empty && !_kxAutoBackfilled) {
          _kxAutoBackfilled = true;
          ooLiveHtml(box, () => '<div class="muted">' + esc(t("Applying baseline tags in the background…")) + '</div>');
          try {
            await api("/api/insights/keyword-tags/backfill?limit=0", {method: "POST"});
            await pollJobStatus("/api/insights/keyword-tags/backfill/status");
          } catch (e) {}
          return loadKeywordExplorer();  // re-render with the freshly applied tags (guard prevents a loop)
        }
        ooLiveHtml(box, () => (f.axes || ["type", "topic"]).map(ax => {
          const tags = (f.facets && f.facets[ax]) || [];
          const chips = tags.length ? tags.map(tg =>
            `<button class="fam-chip" data-ax="${esc(ax)}" data-tag="${esc(tg.tag)}" data-on-click="kxShowTag(this)">${esc(tg.tag)} <span class="muted">${tg.keywords}</span></button>`).join("")
            : `<span class="muted">${esc(t("none yet — click “Apply baseline tags” above"))}</span>`;
          return `<div style="margin-bottom:8px"><b>${esc(ax)}</b><div class="fam-chips" style="margin-top:4px">${chips}</div></div>`;
        }).join(""));
      } catch (e) {
        const msg = e.message;
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Could not load:"))} ${esc(msg)}</div>`);
      }
    }

    async function kxShowTag(btn) {
      const ax = btn.dataset.ax, tag = btn.dataset.tag;
      const box = $("kx-keywords");
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const r = await api(`/api/insights/keyword-tags/keywords?axis=${encodeURIComponent(ax)}&tag=${encodeURIComponent(tag)}&limit=200`);
        // Row 367: the rows are drawn once (a row's open tag editor and a hidden keyword stay as they are); only the
        // buttons' words are held, each by its own button.
        ooLive(box, null);
        box.innerHTML = `<div class="muted" style="margin:6px 0">${r.total} keyword(s) tagged ${esc(ax)}=${esc(tag)}</div>` +
          (r.keywords || []).map(k =>
            `<div style="padding:3px 0;border-bottom:1px solid var(--line)">
               <div style="display:flex;gap:8px;align-items:center">
                 <span style="flex:1"><span translate="no">${esc(k.term)}</span> <span class="muted">${k.language ? ooLangCell(k.language) : "?"} · ${k.articles}a/${k.mentions}m · ${esc(k.source)}</span></span>
                 <button class="ghost tiny kx-tags-b" data-i18n-dyn data-norm="${esc(k.normalized)}" data-on-click="kxToggleTags(this)"></button>
                 <button class="ghost tiny kx-hide-b" data-norm="${esc(k.normalized)}" data-on-click="kxHide(this)"></button>
               </div>
               <div class="kx-tagbox" data-norm="${esc(k.normalized)}" hidden style="margin:4px 0 6px 2px"></div>
             </div>`).join("");
        box.querySelectorAll(".kx-tags-b").forEach((b) => ooLive(b, () => {
          b.setAttribute("title", t("Show this keyword's tags, and add or remove your own. A tag is a LABEL you assert, never a score."));
          return t("Tags");
        }));
        box.querySelectorAll(".kx-hide-b").forEach((b) => ooLive(b, () => t("Hide")));
      } catch (e) {
        const msg = e.message;
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Could not load:"))} ${esc(msg)}</div>`);
      }
    }

    // -- Per-keyword TAG editor (the docket's REMAINING half of Item AC) ------ //
    // The write endpoints have existed and been tested since the tags shipped; the
    // explorer could only EXPLORE, HIDE and BACKFILL, so an operator could read the
    // baseline's labels and never correct one. Opened per row and fetched lazily: the
    // tag list is a per-keyword read, and firing 200 of them to render a list would
    // be a self-inflicted stampede.
    //
    // PROVENANCE IS SHOWN, always: a tag reads "baseline" or "you", because the whole
    // point of a curation surface is knowing which labels are yours. Both can be true
    // of one tag and it says so, rather than picking a winner.
    async function kxToggleTags(btn) {
      const norm = btn.dataset.norm;
      const row = btn.closest("div").parentNode;
      const boxEl = row ? row.querySelector(".kx-tagbox") : null;
      if (!boxEl) return;
      boxEl.hidden = !boxEl.hidden;
      if (!boxEl.hidden) await kxRenderTags(boxEl, norm);
    }

    async function kxRenderTags(boxEl, norm) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      // Row 367: the editor draws its own words through held renders, so the page walker stays out of it; a tag being
      // typed is never redrawn.
      boxEl.setAttribute("data-i18n-dyn", "");
      ooLiveHtml(boxEl, () => `<span class="muted">${esc(t("Loading…"))}</span>`);
      try {
        const d = await api(`/api/insights/keyword-tags?normalized=${encodeURIComponent(norm)}`);
        const tags = d.tags || {}, srcs = d.sources || {};
        const axisOpts = ["type", "topic"].map(a => `<option value="${a}">${esc(a)}</option>`).join("");
        ooLive(boxEl, null);
        boxEl.innerHTML =
          `<span class="kx-tag-chips"></span>`
          + `<div class="row" style="gap:4px;margin-top:5px;align-items:center">
               <select class="kx-tag-ax" style="width:auto">${axisOpts}</select>
               <input class="kx-tag-val" type="text" maxlength="64" style="width:12em">
               <button class="ghost tiny kx-tag-add" data-norm="${esc(norm)}" data-on-click="kxAddTag(this)"></button>
             </div>`;
        const valEl = boxEl.querySelector(".kx-tag-val"), addEl = boxEl.querySelector(".kx-tag-add");
        ooLiveHtml(boxEl.querySelector(".kx-tag-chips"), () => {
          const chips = [];
          for (const ax of Object.keys(tags)) {
            for (const tg of (tags[ax] || [])) {
              // The endpoint keys provenance as "axis:tag" -> "baseline" | "user".
              const who = srcs[`${ax}:${tg}`] === "user" ? t("you") : t("baseline");
              chips.push(`<span class="pill" style="margin:0 4px 4px 0">${esc(ax)}=${esc(tg)}`
                + ` <span class="muted">· ${esc(who)}</span>`
                + ` <button class="ghost tiny" style="padding:0 4px" data-norm="${esc(norm)}"`
                + ` data-ax="${esc(ax)}" data-tag="${esc(tg)}" data-on-click="kxRemoveTag(this)"`
                + ` title="${esc(t("Remove this tag. Reversible — re-add it any time; a removed baseline tag is not re-applied."))}"`
                + ` aria-label="${esc(t("Remove"))}">×</button></span>`);
            }
          }
          return chips.length ? chips.join("") : `<span class="muted">${esc(t("No tags yet."))}</span>`;
        });
        ooLive(addEl, () => { if (valEl) valEl.setAttribute("placeholder", t("new tag")); return t("Add"); });
      } catch (e) {
        const msg = e.message;
        ooLiveHtml(boxEl, () => `<span class="muted">${esc(t("Could not load:"))} ${esc(msg)}</span>`);
      }
    }

    async function kxAddTag(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const boxEl = btn.closest(".kx-tagbox");
      if (!boxEl) return;
      const axEl = boxEl.querySelector(".kx-tag-ax"), valEl = boxEl.querySelector(".kx-tag-val");
      const tag = (valEl && valEl.value || "").trim();
      if (!tag) { if (valEl) valEl.focus(); return; }
      try {
        await api("/api/insights/keyword-tags", {method: "POST", body: JSON.stringify(
          {normalized: btn.dataset.norm, axis: axEl.value, tag})});
        await kxRenderTags(boxEl, btn.dataset.norm);
      } catch (e) { toast(_failMsg("Add failed: {error}", e), "err"); }
    }

    async function kxRemoveTag(btn) {
      try {
        await api("/api/insights/keyword-tags/remove", {method: "POST", body: JSON.stringify(
          {normalized: btn.dataset.norm, axis: btn.dataset.ax, tag: btn.dataset.tag})});
        const boxEl = btn.closest(".kx-tagbox");
        if (boxEl) await kxRenderTags(boxEl, btn.dataset.norm);
      } catch (e) { toast(_failMsg("Remove failed: {error}", e), "err"); }
    }

    async function kxHide(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        await api("/api/insights/exclude", {method: "POST", body: JSON.stringify({term: btn.dataset.norm})});
        ooLive(btn, () => t("hidden")); btn.disabled = true;
        // R685: the hidden keyword gets its undo right beside it (POST /api/insights/include).
        if (typeof ooKeywordUndoButton === "function" && !(btn.nextElementSibling && btn.nextElementSibling.classList.contains("kx-undo"))) {
          btn.insertAdjacentElement("afterend", ooKeywordUndoButton(btn.dataset.norm, btn));
        }
      } catch (e) { toast(_failMsg("Hide failed: {error}", e), "err"); }
    }

    async function kxBackfill() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        toast(t("Applying baseline tags in the background…"));
        // The backfill scans the whole keyword table (~1 min) in a background job
        // (returns {started, job}); poll to completion for the REAL numbers instead of
        // "Tagged undefined keyword(s) (undefined tags)." from the start-state.
        await api("/api/insights/keyword-tags/backfill?limit=0", {method: "POST"});
        const st = await pollJobStatus("/api/insights/keyword-tags/backfill/status");
        if (st.state === "error") { toast(t("Backfill failed:") + " " + (st.error || ""), "err"); return; }
        if (_jobStillRunning(st)) {
          // Stopped watching, not finished — never report the start-state's zeros.
          toast(t("Still running in the background — check the task manager for the result."));
          return;
        }
        const res = st.result || {};
        toast(t("Applied baseline tags:") + " " + (res.tagged_keywords || 0) + " " + t("keywords") + " · " + (res.tags_added || 0) + " " + t("tags"));
        loadKeywordExplorer();
      } catch (e) { toast(t("Backfill failed:") + " " + e.message, "err"); }
    }

    // -- S04-06 S6: the consented Wikidata ring load (Q406 = b, Q408 = a) ---- //
    //
    // TWO CALLS, TWO POSTURES, AND THE DIFFERENCE IS EGRESS. `loadRingGaps` reads what a
    // load WOULD ask for and makes no request off this machine, so it is not gated --
    // invariant #14e gates a pre-action estimate because estimates egress first, and the
    // rule is about the egress, not about the word "preview". `ringLoadStart` does
    // egress, so it passes the ONE consent and the backend refuses independently.
    async function loadRingGaps() {
      const box = $("ring-gaps");
      if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Row 367: every state of the gap line is held, so it follows a language switch.
      ooLiveHtml(box, () => '<div class="muted">' + esc(t("Loading…")) + "</div>");
      try {
        const d = await api("/api/insights/ring-gaps");
        const per = d.per_language || {};
        const langs = Object.keys(per);
        if (!d.candidates) {
          // An honest empty state, and it says WHICH of the two reasons it is: an
          // unindexed corpus and a fully covered one are different facts.
          ooLiveHtml(box, () => '<div class="muted">'
            + esc(t("No keyword in this corpus is missing a ring right now.")) + "</div>");
          return;
        }
        const chips = () => langs.slice(0, 12).map((code) => '<span class="pill">'
          + esc((typeof ooLangName === "function" ? ooLangName(code, code) : code))
          + " · " + per[code] + "</span>").join(" ");
        // THE RATE, NOT AN ETA. Invariant #20's rule for jobs is that a duration is drawn
        // only when it is MEASURED -- "about 7 minutes" here would be candidates x a
        // constant, which is a guess wearing a number, and the first slow response makes
        // it wrong. So the cost is stated as the rate it actually is, and the method
        // travels in the hover (invariant #17) rather than being dropped.
        ooLiveHtml(box, () =>
          '<div><strong>' + d.candidates + "</strong> " + esc(t("concepts have no ring")) + " · "
          + '<span title="' + esc(ooSaidText(d, "method")) + '">'
          + esc(t("two Wikidata requests each, one request every 10 seconds"))
          + "</span>"
          // Row 422 P6: candidates are picked by the maintained counters; while they await a re-index they say so.
          + (d.counts && d.counts.basis === "estimated" && typeof basisChip === "function" ? " " + basisChip(d.counts) : "")
          + "</div>"
          + '<div style="margin-top:6px;display:flex;flex-wrap:wrap;gap:4px">' + chips() + "</div>");
      } catch (e) {
        const msg = e.message;
        ooLiveHtml(box, () => '<div class="muted">' + esc(t("Could not read the ring gap:")) + " "
          + esc(msg) + "</div>");
      }
    }

    async function ringLoadStart() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const st = $("ring-status");
      const limit = Math.max(1, Math.min(500, parseInt(($("ring-limit") || {}).value, 10) || 20));
      // The ONE consent (invariant #14). The result is USED, not discarded -- the recorded
      // app-ai-tools defect where an awaited ensureOnline's answer was thrown away.
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Load keyword translations from Wikidata (one request every 10 seconds, over your transport)"))) return;
      // Row 367: the status line is held in each of its states, so it follows a language switch; a later write by
      // anything else lets it go.
      const say = (render) => { if (st) ooLive(st, render); };
      say(() => t("Loading in the background…"));
      try {
        await api("/api/insights/ring-load?limit=" + limit, {method: "POST"});
        const job = await pollJobStatus("/api/insights/ring-load/status");
        if (job.state === "error") {
          const why = job.error || "";
          say(() => t("Ring load failed:") + " " + why);
          return;
        }
        if (_jobStillRunning(job)) {
          // Never report the start-state's zeros as a result (the recorded shape).
          say(() => t("Still running in the background — check the task manager for the result."));
          return;
        }
        const res = job.result || {};
        if (st) {
          // The result's own caveat, shown verbatim rather than re-worded: it is a caveat. The line is marked out of the
          // page walker's reach so the hover is drawn only here, in the language of the draw.
          ooLive(st, null);   // a fresh hold keeps the marker (a held text line otherwise drops a marker it did not find)
          st.setAttribute("data-i18n-dyn", "");
          ooLive(st, () => {
            st.title = ooSaidText(res, "method") + (res.caveat ? "\n\n" + ooSaidText(res, "caveat") : "");
            return t("Rings loaded:") + " " + (res.written || 0) + "/" + (res.requested || 0)
              + (res.stopped ? " · " + t("stopped early") : "");
          });
        }
        loadRingGaps();
      } catch (e) {
        const msg = e.message;
        say(() => t("Ring load failed:") + " " + msg);
      }
    }

    // -- S05-03: places and people on the entity spine (Q724, Q818, R8) ------ //
    //
    // The same two postures as the ring load above. `loadEntitySpine` reads what a fetch
    // WOULD ask for from the local tables, so it is not gated; `entitySpineFetch` egresses,
    // so it passes the ONE consent, sends `consent: true`, and the endpoint refuses without
    // it. `entitySpineResolve` reads the gazetteer file on this machine and is not gated.
    let _entitySpineWired = false;
    function _entitySpineWire() {
      if (_entitySpineWired || !$("es-fetch")) return;
      _entitySpineWired = true;
      $("es-resolve").addEventListener("click", entitySpineResolve);
      $("es-fetch").addEventListener("click", entitySpineFetch);
    }

    // R776 (row 292): the built gazetteer's vintage as a sentence. An artifact built after daily OSM files were applied dates itself
    // "extract+last file" (or "+not-read"): the line names both dates in R775's words, never the raw compound value. Any other vintage
    // reads exactly as before.
    function _gazetteerArtifactLine(v, tf) {
      const m = /^([^+]+)\+(.+)$/.exec(String(v || ""));
      const line = tf("Gazetteer: the built artifact, vintage {date}", {date: m ? m[1] : (v || "?")});
      if (!m) return line;
      return line + " \u00b7 " + ooOsmUpdatesClause(m[2] === "not-read" ? {updates: "date_not_read", last_diff: null} : {updates: "dated", last_diff: m[2]});
    }
    async function loadEntitySpine() {
      _entitySpineWire();
      const box = $("es-pending");
      if (!box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      box.innerHTML = '<div class="muted">' + esc(t("Loading…")) + "</div>";
      try {
        const d = await api("/api/entities/items/pending");
        const g = d.gazetteer || {};
        // WHICH gazetteer, and its vintage (Q805) -- or that the shipped sample names no
        // OpenStreetMap object, which is why no place resolves without the built artifact.
        const gz = g.artifact
          ? _gazetteerArtifactLine(g.vintage, tf)
          : t("Gazetteer: the small shipped sample, which names no OpenStreetMap object, so no place resolves until the full gazetteer is built.");
        const src = d.sources || {};
        box.innerHTML = '<div data-i18n-dyn>' + esc(gz) + "</div>"
          + '<div data-i18n-dyn style="margin-top:4px">'
          + esc(tf("{mentioned} Wikidata items mentioned ({places} places, {entities} people and organisations) · {cached} on this machine · {pending} to fetch",
            {mentioned: d.mentioned || 0, places: src.from_places || 0, entities: src.from_entities || 0,
             cached: d.cached || 0, pending: d.pending || 0}))
          + (d.missing_on_wikidata ? " · " + esc(tf("{n} no longer on Wikidata", {n: d.missing_on_wikidata})) : "")
          + "</div>"
          // THE RATE, NOT AN ETA (invariant #20): the cost as the rate it is.
          + '<div data-i18n-dyn class="muted" style="margin-top:4px" title="' + esc(ooSaidText(d, "method")) + '">'
          + esc(tf("{n} requests, one every 10 seconds", {n: d.requests_needed || 0})) + "</div>";
      } catch (e) {
        box.innerHTML = '<div class="muted">' + esc(t("Could not read the pending items:")) + " " + esc(e.message) + "</div>";
      }
    }

    // Row 352 fix: #es-status (index.html marks it data-i18n-dyn) is drawn from a render function kept
    // with the last result, so a language switch repaints it from the oo:langchange listener
    // (esStatusRepaint) in the new language. Never fetches.
    // The hover title (the method, built with t()) is kept as a render function too: the host is
    // data-i18n-dyn, so the walker no longer translates its attributes either. A state that passes no
    // title leaves the last one in place, exactly as before.
    let _esStatusRender = null, _esStatusTitle = null;
    function _esStatus(render, title) {
      _esStatusRender = render;
      if (title) _esStatusTitle = title;
      esStatusRepaint();
    }
    function esStatusRepaint() {
      const st = $("es-status");
      if (!st || !_esStatusRender) return;
      st.textContent = _esStatusRender();
      if (_esStatusTitle) st.title = _esStatusTitle();
    }
    async function entitySpineResolve() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      _esStatus(() => t("Resolving places…"));
      try {
        await api("/api/entities/places/resolve-mentioned", {method: "POST"});
        const job = await pollJobStatus("/api/entities/places/resolve-mentioned/status");
        if (job.state === "error") { _esStatus(() => t("Could not resolve places:") + " " + (job.error || "")); return; }
        if (_jobStillRunning(job)) { _esStatus(() => t("Still running in the background — check the task manager for the result.")); return; }
        const r = job.result || {};
        const osm = r.osm_notable || null;
        // S05-04 S5 (Q817): the same job makes the notable places of the OpenStreetMap
        // countries read into Places; said beside the mentions, and a failure is named.
        const osmLine = () => !osm ? "" : (osm.error ? " · " + t("The OpenStreetMap part could not be read.")
          : (osm.countries || []).length ? " · " + tf("{n} notable places from OpenStreetMap", {n: osm.places || 0}) : "");
        _esStatus(() => tf("{places} places from {resolved} of {n} mentioned places", {places: r.places || 0, resolved: r.resolved || 0, n: r.distinct_mentions || 0}) + osmLine(),
          () => ooSaidText(r, "method"));
        loadEntitySpine();
      } catch (e) { _esStatus(() => t("Could not resolve places:") + " " + e.message); }
    }

    // Is this error the kill switch's refusal of the Wikidata fetch? A 409 from that route IS (it answers 409 and nothing else), and so is a
    // message that STARTS with our own sentence; a phrase anywhere in the text is not (a 502 that echoed a remote page, a redirect text
    // quoting the words: the same anchoring R298 gave the Python side, found by the read of #1546).
    function _wikidataRefusedByAirplaneMode(e) {
      if (!e) return false;
      if (e.status === 409) return true;
      return /^\s*(?:network refused:\s*)?airplane mode is engaged\b/i.test(String(e.message));
    }

    async function entitySpineFetch() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const refusedText = () => t("Refused: airplane mode is on. Turn the network on to fetch Wikidata items.");
      // The ONE consent (invariant #14); its answer is USED.
      if (typeof ensureOnline !== "function"
          || !await ensureOnline(t("Fetch Wikidata items for the places and people in your corpus (one request every 10 seconds, over your transport)"))) return;
      _esStatus(() => t("Fetching in the background…"));
      try {
        await api("/api/entities/items/fetch", {method: "POST", body: JSON.stringify({consent: true})});
        const job = await pollJobStatus("/api/entities/items/status");
        // A job that errors AFTER the switch engaged carries the refusal sentence as its error text: the same reader names it (no status on a job, so the text fallback decides).
        if (job.state === "error") {
          // The job's error is ``record_text(exc, typed=True)``, so it STARTS with the exception class (``AirplaneRefusal: <the pre-check sentence> (...)``, the sentence being NETWORK_REFUSED in src/ingest/fetch_verdict.py): only those two refusal classes are taken off the front, so the reader's anchor still rejects a phrase quoted inside another failure. THIS SET IS CLOSED (R320, R298): two class names of OUR refusals in front of an unchanged anchored reader; never widen it to any class (`\\w+:`), or a remote page's words behind an ordinary exception become a refusal. (`AirplaneModeError` cannot reach this job today, the batch loop swallows it; it stays because that text is a refusal wherever it appears.)
          const refusal = String(job.error == null ? "" : job.error).replace(/^\s*(?:AirplaneRefusal|AirplaneModeError):\s*/, "");
          _esStatus(_wikidataRefusedByAirplaneMode({message: refusal}) ? refusedText : () => t("Wikidata fetch failed:") + " " + (job.error || ""));
          return;
        }
        if (_jobStillRunning(job)) { _esStatus(() => t("Still running in the background — check the task manager for the result.")); return; }
        const r = job.result || {};
        _esStatus(() => tf("{fetched} fetched · {missing} no longer on Wikidata · {refused} refused · {pending} left", {
          fetched: r.fetched || 0, missing: r.missing_on_wikidata || 0, refused: r.refused || 0, pending: r.pending || 0})
          + (r.fetch_mode_changed ? " · " + ooFetchModeStopText() : r.stopped_by_airplane_mode ? " · " + t("stopped: airplane mode was turned on") : (r.stopped ? " · " + t("stopped early") : "")),
          () => ooSaidText(r, "method"));
        loadEntitySpine();
      } catch (e) {
        // A 409 is the kill switch, and it is NAMED as such (invariant #14e's corollary).
        _esStatus(_wikidataRefusedByAirplaneMode(e)
          ? refusedText
          : () => t("Wikidata fetch failed:") + " " + e.message);
      }
    }

    // -- Most-cited sources (corpus-wide co-citation) ----------------------- //
    async function loadCitedSources() {
      const box = $("cs-list");
      const by = $("cs-by").value;
      const win = $("cs-window").value.trim();
      const min = Math.max(1, parseInt($("cs-min").value, 10) || 2);
      box.innerHTML = '<div class="muted">Loading…</div>';
      try {
        let url = `/api/links/top-cited?by=${by}&min_citations=${min}&limit=60`;
        if (win) url += `&window_days=${encodeURIComponent(win)}`;
        const d = await api(url);
        if (!d.items.length) {
          box.innerHTML = `<div class="muted">No source cited by ≥${min} article(s) yet. Ingest more, or lower the threshold. (Links are indexed from article text on ingest.)</div>`;
          return;
        }
        const max = Math.max(...d.items.map(i => i.citations), 1);
        box.innerHTML = d.items.map(it => {
          const label = by === "domain" ? it.domain : (it.link_text || it.domain || it.sample_url || it.normalized_url);
          const key = by === "domain" ? `domain=${encodeURIComponent(it.domain)}` : `url=${encodeURIComponent(it.normalized_url)}`;
          const sub = by === "domain" ? "" : `<div class="cs-url muted">${esc(it.sample_url || it.normalized_url)}</div>`;
          return `<div class="cs-row"><div class="cs-head" data-key="${esc(key)}" data-on-click="expandCitedSource(this)" tabindex="0" role="button" data-on-key="Enter Space" data-on-keydown="ooPrevent(event);expandCitedSource(this)">
            <div class="cs-bar" style="width:${(it.citations/max*100).toFixed(1)}%"></div>
            <div class="cs-main"><span class="cs-label">${esc(label || "—")}</span>${sub}</div>
            <span class="cs-count">${it.citations}</span></div>
            <div class="cs-arts"></div></div>`;
        }).join("");
      } catch (e) { box.innerHTML = `<div class="muted">Could not load: ${esc(e.message)}</div>`; }
    }

    // Auto-integrate in-article SECONDARY sources: register domains cited by >= N
    // DISTINCT sources as new DISABLED "cited" sources (metadata only — never scraped
    // until the user enables them). Previews via dry_run, then confirms before creating.
    async function promoteCitedSources() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("cs-promote-result");
      try {
        if (out) ooLive(out, () => t("Scanning citations…"));   // row 367: held until the result replaces it
        const preview = await api("/api/sources/promote-cited?dry_run=true", {method: "POST"});
        const cands = preview.candidates || [];
        const gate = preview.min_source_citers;
        if (!cands.length) {
          if (out) out.textContent = `No new domain is cited by ≥${gate} distinct sources yet.`;
          return;
        }
        const sample = cands.slice(0, 8).map(c => `${c.domain} (${c.source_citers} sources)`).join("\n");
        const more = cands.length > 8 ? `\n…and ${cands.length - 8} more` : "";
        if (!confirm(`Register ${cands.length} frequently-cited domain(s) as new DISABLED “cited” sources?\n\n${sample}${more}\n\nMetadata only — they are never fetched until you enable them.`)) {
          if (out) out.textContent = "Cancelled.";
          return;
        }
        const res = await api("/api/sources/promote-cited", {method: "POST"});
        const n = (res.created || []).length;
        if (out) out.textContent = `Added ${n} disabled “cited” source(s) — find them in Settings → Sources.`;
        toast(`Registered ${n} cited source(s) — disabled; review them in Sources.`);
      } catch (e) { if (out) out.textContent = _failMsg("Could not register: {error}", e); }
    }

    async function expandCitedSource(head) {
      const tgt = head.parentElement.querySelector(".cs-arts");
      const key = head.dataset.key;
      if (head.classList.contains("open")) { head.classList.remove("open"); tgt.innerHTML = ""; return; }
      head.classList.add("open");
      tgt.innerHTML = '<div class="muted" style="padding:6px 0">Assembling citing articles…</div>';
      try {
        const d = await api(`/api/links/articles-by-link?${key}&limit=200`);
        if (!d.articles.length) { tgt.innerHTML = '<div class="muted" style="padding:6px 0">No stored articles.</div>'; return; }
        tgt.innerHTML = `<div class="cs-arts-h muted">${d.count} article(s) cite this${d.count>d.articles.length?` (showing ${d.articles.length})`:""}:</div>` +
          d.articles.map(a => `<div class="cs-art">
            <a href="/api/articles/${a.id}/view" target="_blank" rel="noopener" title="offline stored copy">${esc(a.title || a.url)}</a>
            <span class="muted"> — ${esc(a.source || "")}${a.published_at?" · "+esc(ooIsoDate(a.published_at)):""}</span>
            ${a.url?` · ${extLink(a.url, "source ↗", "muted")}`:""}</div>`).join("");
      } catch (e) { tgt.innerHTML = `<div class="muted" style="padding:6px 0">Could not load: ${esc(e.message)}</div>`; }
    }

    // Convergence (read-only, additive): clusters of articles converging on the
    // same PLACE within a time window on the MENTIONED event date. Independence is
    // measured by DISTINCT SOURCES, never article count; shared-origin links flag
    // possible false-triangulation (sources echoing one citation). The method +
    // caveat come FROM the API and are shown VISIBLE by default (informed consent —
    // co-occurrence is never causation). No score: only the counts the API returns.
    async function loadConvergences() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("cv-list"), meth = $("cv-method");
      const wEl = $("cv-window");
      const w = wEl ? (Math.max(1, parseInt(wEl.value, 10) || 7)) : 7;
      // Row 367: the list and its lines are held, so they follow a language switch.
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      if (meth) ooLive(meth, () => "");
      try {
        const d = await api("/api/insights/convergences?window_days=" + w + "&limit=20");
        const clusters = d.clusters || [];
        if (!clusters.length) {
          // Honest empty state: state the gate (≥min_articles AND ≥min_sources).
          ooLiveHtml(box, () => `<div class="muted">` + esc(
            _tfn("No convergences yet. A cluster needs at least {a} articles AND at least {s} sources sharing a place within the window.",
              { a: String(d.min_articles), s: String(d.min_sources) })) + `</div>`);
          if (meth && d.caveat) ooLive(meth, () => ooSaidText(d, "caveat"));
          return;
        }
        const rows = () => clusters.map(c => {
          const place = esc(c.place || "—") + (c.place_country ? ` <span class="muted">(${ooCountryCell(c.place_country)})</span>` : "");
          const win = esc(ooIsoDate(c.window_start)) + " → " + esc(ooIsoDate(c.window_end));
          const srcNames = (c.source_names || []).map(esc).join(", ");
          const srcShown = srcNames.length > 160 ? srcNames.slice(0, 160) + "…" : srcNames;
          // Title is clickable -> the exact converging article set (function exists).
          const head = `<div class="cs-main"><span class="cs-label" style="cursor:pointer;text-decoration:underline"
              data-on-click="openAnalysisForIds(${esc(JSON.stringify(c.article_ids || []))}, ${esc(JSON.stringify(c.place || ""))})"
              tabindex="0" role="button" data-on-key="Enter Space"
              data-on-keydown="ooPrevent(event);openAnalysisForIds(${esc(JSON.stringify(c.article_ids || []))}, ${esc(JSON.stringify(c.place || ""))})">${place}</span>
            <div class="cs-url muted">${win}</div></div>`;
          const counts = `<span class="muted">${c.n_articles} ${esc(t("articles"))} · ${c.distinct_sources} ${esc(t("sources"))}</span>`;
          const srcLine = srcShown ? `<div class="muted" style="font-size:11px;margin-top:2px">${srcShown}</div>` : "";
          // VISIBLE shared-origin warning when sources may echo one citation.
          const warn = (c.shared_origin_links > 0)
            ? `<div class="hint" style="color:var(--caveat);margin-top:2px">${esc(
                _tfn("⚠ {n} shared-origin links — sources may echo one citation, not independent confirmation.",
                  { n: String(c.shared_origin_links) }))}</div>`
            : "";
          // Row 99: links shared only because one outlet carries them on most of its pages, counted apart.
          const furn = (c.shared_origin_furniture_links > 0)
            ? `<div class="muted" style="font-size:11px;margin-top:2px" title="${esc(t("A link counts as an outlet's page furniture (a footer, app or subscription link) when at least half of the articles stored from that source carry it, and the source has at least 20 stored articles. Measured on your corpus."))}">${esc(
                _tfn("{n} more shared links are one outlet's page furniture and are not counted.", { n: String(c.shared_origin_furniture_links) }))}</div>`
            : "";
          return `<div class="cs-row" style="display:block;padding:8px 0;border-bottom:1px solid var(--border)">
            <div style="display:flex;align-items:baseline;justify-content:space-between;gap:8px">${head}${counts}</div>
            ${srcLine}${warn}${furn}</div>`;
        }).join("");
        const total = d.clusters_total != null ? d.clusters_total : clusters.length;
        const more = () => ((total > clusters.length)
          ? `<div class="muted" style="margin-top:8px">${esc(
              _tfn("Showing {n} of {t} clusters.", { n: String(clusters.length), t: String(total) }))}</div>`
          : "");
        ooLiveHtml(box, () => rows() + more());
        // Method + caveat VISIBLE by default (never behind a toggle).
        if (meth) {
          const parts = [];
          if (d.method) parts.push(d.method);
          if (d.caveat) parts.push(d.caveat);
          ooLive(meth, () => parts.join(" — "));   // the server's own words, held like the line's other states
        }
      } catch (e) {
        // Additive panel — degrade quietly, never throw.
        const msg = e.message;
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Could not load:") + " " + msg)}</div>`);
      }
    }

    // -- Lunar correlation (wave 5): first-class surface for the read-only
    // /api/insights/lunar-correlation screen (was a raw-JSON diagnostics button).
    // Screens the top keywords' daily coverage against the moon's illuminated
    // fraction, Benjamini-Hochberg FDR-corrected. The method + "correlation is not
    // causation" caveat live in the panel intro (VISIBLE by default); the common,
    // honest outcome (nothing survives) is stated, never hidden. The survivor flag
    // is the FDR verdict, NOT a ranking — counts + statistics only, no score.
    async function loadLunar() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const box = $("lunar-list"); if (!box) return;
      const limEl = $("lunar-limit"), fdrEl = $("lunar-fdr");
      const lim = Math.min(200, Math.max(1, parseInt(limEl ? limEl.value : "40", 10) || 40));
      let q = parseFloat(fdrEl ? fdrEl.value : "0.05");
      if (!(q > 0 && q <= 1)) q = 0.05;
      // Row 367: the screen's lines and table are held, so they follow a language switch.
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Screening the corpus… a permutation test runs per keyword, so this can take a few seconds."))}</div>`);
      try {
        const d = await api(`/api/insights/lunar-correlation?limit=${lim}&fdr_q=${q}`);
        const results = d.results || [];
        // Honest summary — counts only (tested · skipped · survivors).
        const summary = () => `<div class="muted" style="margin-bottom:8px">${d.tested || 0} ${esc(t("tested"))} · ${d.skipped || 0} ${esc(t("skipped"))} · <strong>${d.survivors || 0}</strong> ${esc(t("survivors"))}</div>`;
        if (!results.length) {
          // tested==0 -> too few active days; state it, never a blank pane.
          ooLiveHtml(box, () => summary() + `<div class="muted">${esc(t("No series had enough active days to test."))}</div>`);
          return;
        }
        // Never hide an empty result: when nothing survives, say so prominently.
        const noneNote = () => ((d.survivors === 0)
          ? `<div class="card-caveat" style="margin-bottom:8px">${esc(t("No series survived the multiple-testing correction — the honest, expected result."))}</div>`
          : "");
        const header = () => `<tr>
          <th>${esc(t("Term"))}</th><th style="text-align:right">r</th>
          <th style="text-align:right">${esc(t("p-value"))}</th><th style="text-align:right">n</th>
          <th style="text-align:right">${esc(t("active days"))}</th>
          <th style="text-align:right">${esc(t("q-value"))}</th><th>${esc(t("survived"))}</th></tr>`;
        const rows = () => results.map(r => {
          // The survivor flag is the FDR verdict, never a ranking.
          const surv = r.survives
            ? `<span class="pill ok">${esc(t("survived"))}</span>`
            : `<span class="muted">—</span>`;
          const qv = (r.q_value == null) ? "—" : (+r.q_value).toFixed(4);
          const num = (v, dp) => (v == null || isNaN(+v)) ? "—" : (+v).toFixed(dp);
          return `<tr>
            <td translate="no">${esc(r.term)}</td>
            <td style="text-align:right">${num(r.r, 3)}</td>
            <td style="text-align:right">${num(r.p_value, 4)}</td>
            <td style="text-align:right" class="muted">${r.n}</td>
            <td style="text-align:right" class="muted">${r.active_days}</td>
            <td style="text-align:right">${qv}</td>
            <td>${surv}</td></tr>`;
        }).join("");
        ooLiveHtml(box, () => summary() + noneNote() + `<div style="overflow:auto"><table>${header()}${rows()}</table></div>`);
      } catch (e) {
        // Additive panel — degrade quietly, never throw.
        const msg = e.message;
        ooLiveHtml(box, () => `<div class="muted">${esc(t("Could not load:") + " " + msg)}</div>`);
      }
    }

    // The test button is enabled only once a direction has been DECLARED. Making the
    // requirement structural is the point: a label saying "please declare first" is a
    // request, and a disabled button is the thing that actually happens before you look.
    function lunarSyncDirection() {
      const btn = $("lunar-test-btn"), sel = $("lunar-direction");
      if (btn && sel) btn.disabled = !sel.value;
    }

    async function lunarTestTerm() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const out = $("lunar-single"); if (!out) return;
      const termEl = $("lunar-term");
      const term = (termEl ? termEl.value : "").trim();
      if (!term) { ooLive(out, null); out.textContent = ""; return; }
      // Row 367: each line the single test draws is held, so it follows a language switch.
      const dirEl = $("lunar-direction");
      const dir = dirEl ? dirEl.value : "";
      if (!dir) {
        // Mirrors the backend's 400 rather than sending a request it will refuse.
        ooLiveHtml(out, () => `<div class="muted">${esc(t("Declare the direction you expect before running a single test."))}</div>`);
        return;
      }
      ooLiveHtml(out, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const d = await api("/api/insights/lunar-correlation?term=" + encodeURIComponent(term)
          + "&expected_direction=" + encodeURIComponent(dir));
        const r = d.result;
        if (!r) {
          // Honest skip: too few active days to test this one keyword.
          ooLiveHtml(out, () => `<div class="muted">${esc(t("Too few active days to test this keyword honestly."))}</div>`);
          return;
        }
        ooLiveHtml(out, () => {
        const stat = `<strong translate="no">${esc(r.term)}</strong> · r ${(+r.r).toFixed(3)} · ${esc(t("p-value"))} ${(+r.p_value).toFixed(4)} · n ${r.n} · ${r.active_days} ${esc(t("active days"))}`;
        // The pre-registered outcome, stated either way. A CONTRADICTED expectation is
        // reported exactly as plainly as a matched one -- reporting only the matches is
        // the bias pre-registration exists to prevent, so there is no styling here that
        // makes one look like the good result.
        const decl = esc(t(r.expected_direction === "negative" ? "negative" : "positive"));
        const verdict = r.matches_expectation === null || r.matches_expectation === undefined ? ""
          : `<div style="margin-top:4px">${esc(t("You declared:"))} <strong>${decl}</strong> · `
            + `${esc(r.matches_expectation ? t("the measured sign MATCHES your declaration.")
                                           : t("the measured sign CONTRADICTS your declaration."))}</div>`;
        return `<div>${stat}</div>${verdict}`
          + (d.preregistration ? `<div class="card-caveat" style="margin-top:4px">${esc(d.preregistration)}</div>` : "")
          + `<div class="card-caveat" style="margin-top:4px">${esc(t("A single test, not corrected for multiple comparisons — screen many keywords for an honest, FDR-corrected result."))}</div>`;
        });
      } catch (e) {
        const msg = e.message;
        ooLiveHtml(out, () => `<div class="muted">${esc(t("Could not load:") + " " + msg)}</div>`);
      }
    }

    // -- Watches (ruling #3): saved local conditions that fire a Lead card.
    // TRANSLATED 2026-09-09. This panel shipped English-only with its reason in
    // this comment: "so i18n stays 100% with zero new keys". That is a COST
    // argument against a non-negotiable ("every user-facing string ships x12"),
    // and the strings were not free either -- they were 24 of the 575 the
    // untranslatable ratchet counts, so the panel was already being paid for, just
    // in a column nobody reads. 24 keys added across all twelve locales; the
    // non-English drafts are machine-written and flagged for native review, the
    // same standing convention the GUI-gallery strings carry.
    const _wt = () => (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
    const _wtf = () => (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
      String(s2).replace(/\{(\w+)\}/g, (m2, k) => (v && v[k] != null) ? v[k] : m2));
    // Q510: a watch on "climate" watches the RING, and this is the row saying so. PURE
    // (payload -> html) so it can be driven in node.
    //
    // It is SHORTER than the analysis window's rail on purpose. That surface is a place
    // the reader went looking for an explanation; this one is a list they are scanning,
    // and a rail per row would be four paragraphs of identical prose. One sentence naming
    // the concept, the member words in the hover (the layering convention, invariant #17),
    // and the server's own caveat once at the foot of the panel rather than once per row.
    function _watchRingNote(cross) {
      const t = _wt(), tf = _wtf();
      if (!cross || !cross.expanded) return "";
      const terms = (cross.terms || []).filter((x) => x.expanded);
      if (!terms.length) return "";
      const bits = terms.map((x) => {
        const langs = Object.entries(x.by_language || {})
          .map(([lg, words]) => `${lg}: ${(words || []).join(", ")}`).join(" · ");
        return `<span title="${esc(langs)}">${esc(tf("the concept “{concept}”",
          { concept: x.concept || x.ring_id || x.term }))}</span>`;
      }).join(", ");
      return `<div class="hint" style="margin-top:4px">`
        + `${esc(t("This watch covers"))} ${bits} `
        + `<span class="muted">${esc(t("in every language its ring carries."))}</span></div>`;
    }
    // The last /api/watches payload drawn, so a LANGUAGE SWITCH can redraw the list
    // without a request (the 2026-09-26 click-through, N5): every row is built from tf()
    // frames plus the watch's own numbers, so the i18n DOM walker cannot reach it and the
    // list stayed in the language it was first drawn in until a reload.
    let _wtLast = null;
    // "Open" on a watch or a saved search (S05-01, Q606): the query AND its stored
    // filters, as a new analysis tab -- the same compiled search the engine evaluates.
    // One delegated listener on the list's stable host (no inline handler).
    let _wtOpenWired = false;
    function _wtWireOpen() {
      const box = $("wt-list"); if (!box || _wtOpenWired) return;
      _wtOpenWired = true;
      box.addEventListener("click", (e) => {
        const hb = e.target.closest("button[data-wt-hist]");
        if (hb) { _wtLoadFull(hb); return; }
        const b = e.target.closest("[data-wt-open]"); if (!b) return;
        const w = ((_wtLast && _wtLast.watches) || []).find((x) => String(x.id) === b.dataset.wtOpen);
        if (w) openAnalysisFor(w.query || "", {adv: _advFromWatchFilters(w.filters || {})});
      });
    }
    // The list endpoint carries this many firings per watch (list_watches history_limit);
    // a watch showing fewer has no earlier firing, so it gets no button.
    const WT_LIST_HISTORY = 5;
    const WT_FULL_LIMIT = 500;
    // watch id -> its whole history once read (cleared by loadWatches, kept by a repaint).
    let _wtFull = {};
    function wtHistMoreHtml(w, full, t, tf) {
      if (full) {
        return `<div class="hint muted" style="margin:4px 0 0 16px">${esc(full.length >= WT_FULL_LIMIT
          ? tf("The latest {n} firings, newest first. Earlier ones are kept but not shown here.", {n: full.length})
          : tf("All {n} firings, newest first.", {n: full.length}))}</div>`;
      }
      if (w.saved_search || (w.history || []).length < WT_LIST_HISTORY) return "";
      return `<button type="button" class="ghost tiny" style="margin:4px 0 0 16px" data-wt-hist="${esc(String(w.id))}">${esc(t("Show every firing"))}</button>`;
    }
    async function _wtLoadFull(btn) {
      const id = parseInt(btn.getAttribute("data-wt-hist"), 10);
      if (!(id >= 1)) return;
      const tf = _wtf();
      btn.disabled = true;
      try {
        const d = await api("/api/watches/" + id + "/history?limit=" + WT_FULL_LIMIT);
        _wtFull[id] = Array.isArray(d && d.history) ? d.history : [];
        _renderWatches();
      } catch (e) {
        btn.disabled = false;
        toast(tf("Could not load the watch history: {error}", {error: e.message}), "err");
      }
    }
    async function loadWatches() {
      const box = $("wt-list"); if (!box) return;
      _wtWireOpen();
      const t = _wt(), tf = _wtf();
      ooLiveHtml(box, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      _wtFull = {};
      try {
        _wtLast = await api("/api/watches");
        _renderWatches();
      } catch (e) {
        _wtLast = null;
        const error = e.message;
        ooLiveHtml(box, () => `<div class="muted">${esc(tf("Could not load watches: {error}", {error}))}</div>`);
      }
    }
    // Registered in app-boot's ONE `oo:langchange` listener. Redraws from the retained
    // payload only -- it never fetches, so a switch cannot ask the backend anything.
    function _renderWatches() {
      const box = $("wt-list"); if (!box || !_wtLast) return;
      ooLive(box, null);   // the loading line's hold (loadWatches) goes before the list is drawn
      const t = _wt(), tf = _wtf();
      const d = _wtLast;
      const ws = d.watches || [];
      if (!ws.length) {
        box.innerHTML = `<div class="muted">${esc(t("No watches yet — add one above. The engine runs after every collection pass."))}</div>`;
        return;
      }
      box.innerHTML = ws.map(w => {
        const last = w.last_matched_at ? fmtDateTime(w.last_matched_at) : t("never");
        // The list carries the last WT_LIST_HISTORY firings; "Show every firing" reads the
        // watch's whole history (GET /api/watches/{id}/history, R684) and keeps it for a
        // language repaint.
        const full = _wtFull[w.id];
        const histRows = full ? full : (w.history || []);
        const hist = histRows.map(h => wtHistRowHtml(h, w, t, tf)).join("");
        const more = wtHistMoreHtml(w, full, t, tf);
        // The watch's NAME and QUERY are the reader's own words, never chrome, so both
        // opt out of the i18n walker (`data-i18n-dyn`). The walker translates any text
        // node that equals a locale key, and a watch named "Climate" was drawn as
        // "مناخ" / "Climat" / "气候" (the 2026-09-26 click-through, N6).
        return `<div class="card" style="padding:10px;margin-bottom:8px">
          <div class="row" style="align-items:center;justify-content:space-between;gap:8px">
            <div><b data-i18n-dyn>${esc(w.name)}</b> <span class="muted" data-i18n-dyn>— “${esc(w.query)}”</span>
              <span class="pill ${w.enabled ? 'ok' : ''}">${esc(w.enabled ? t('on') : t('off'))}</span></div>
            <div style="flex:0 0 auto">
              <button type="button" class="secondary" data-wt-open="${w.id}" title="${esc(t("Open this search in the analysis window, with its filters."))}">${esc(t("Open"))}</button>
              <button class="secondary" data-on-click="toggleWatch(${w.id}, ${!w.enabled})">${esc(w.enabled ? t('Disable') : t('Enable'))}</button>
              <button class="secondary" data-on-click="editWatch(${w.id})">${esc(t('Edit'))}</button>
              <button class="secondary" data-on-click="deleteWatch(${w.id})">${esc(t('Delete'))}</button>
            </div>
          </div>
          ${w.saved_search
            // A SAVED SEARCH (Q606: a watch with threshold zero) is never evaluated, so it
            // has no firing line to show: it says what it is and offers to run it again.
            ? `<div class="hint" style="margin-top:4px"><span class="pill">${esc(t("Saved search"))}</span> `
              + `${esc(t("Never fires a Lead. Open it to run it again, with every filter it was saved with."))}`
              + ((typeof _advSummary === "function" && w.filters && Object.keys(w.filters).length)
                ? ` <span class="muted">${esc(_advSummary(_advFromWatchFilters(w.filters)).join(" · "))}</span>` : "")
              + `</div>`
            : `<div class="hint" style="margin-top:4px">${esc(tf("≥ {n} articles within {d} day(s) · last fired: {when}",
              {n: w.threshold, d: w.window_days, when: last}))}</div>`}
          ${_watchRingNote(w.cross_language)}
          ${w.query_refused ? `<div class="note err" style="margin-top:4px">${esc(w.saved_search ? t("This saved search cannot run its query, so opening it is refused. Edit it:") : t("This watch cannot run its query, so it never fires. Edit it:"))} ${esc(t(w.query_refused))}</div>` : ""}
          ${hist ? `<ul class="hint" style="margin:6px 0 0 16px">${hist}</ul>` : ""}
          ${more}
        </div>`;
      }).join("")
        // Server prose, so it goes through t() -- the same defect class the analysis
        // rail carried until a Chromium walk read it back in Arabic.
        + (d.caveat ? `<div class="hint" style="margin-top:8px">${esc(t(d.caveat))}</div>` : "")
        // The ring caveat ONCE for the panel, not once per row: it is the same sentence
        // for every watch, and repeating it is how a caveat stops being read.
        + (ws.some((w) => w.cross_language && w.cross_language.caveat)
            ? `<div class="hint muted" style="margin-top:4px">`
              + `${esc(t(ws.find((w) => w.cross_language && w.cross_language.caveat)
                  .cross_language.caveat))}</div>`
            : "");
    }
    // One watch firing as a list row (shared by the recent list and the full history).
    // It sits between loadWatches and createWatch, where test_ui_invariants reads the
    // watch view for its openAnalysisForIds link.
    function wtHistRowHtml(h, w, t, tf) {
      return `<li>${esc(fmtDateTime(h.matched_at))}: ${esc(tf("{n} articles ({new} new)", {n: h.n_articles, new: h.new_articles}))}`
        + (h.article_ids && h.article_ids.length
            ? ` · <a href="#" data-on-click="openAnalysisForIds(${esc(JSON.stringify(h.article_ids))}, ${esc(JSON.stringify(tf("Watch: {name}", {name: w.name})))});return false">${esc(t("open set ↗"))}</a>`
            : "")
        // Row 1138: n counts every match in the window, the set keeps the latest-ingested 5,000; say so when it is fewer.
        + (h.ids_capped && h.article_ids
            ? ` <span class="muted">(${esc(tf("opens the latest {n} ingested", {n: fmtNum(h.article_ids.length, 0)}))})</span>`
            : "")
        + `</li>`;
    }
    async function createWatch() {
      const t = _wt(), tf = _wtf();
      const name = ($("wt-name").value || "").trim();
      const query = ($("wt-query").value || "").trim();
      const threshold = parseInt($("wt-threshold").value || "3", 10);
      const window_days = parseInt($("wt-window").value || "7", 10);
      const msg = $("wt-msg");
      // Row 367: the line is held, so it follows a language switch until something else writes it.
      if (!query) { if (msg) ooLive(msg, () => t("Enter a condition (search query) first.")); return; }
      try {
        await api("/api/watches", { method: "POST", body: JSON.stringify({ name, query, threshold, window_days }) });
        $("wt-name").value = ""; $("wt-query").value = "";
        if (msg) ooLive(msg, () => t("Watch added. It runs after every collection pass, or use “Check now”."));
        loadWatches();
      } catch (e) {
        const error = e.message;
        if (msg) ooLiveHtml(msg, () => `<span class="note err">${esc(tf("Could not add: {error}", {error}))}</span>`);
      }
    }
    async function toggleWatch(id, enabled) {
      const tf = _wtf();
      try { await api("/api/watches/" + id, { method: "PATCH", body: JSON.stringify({ enabled }) }); loadWatches(); }
      catch (e) { toast(tf("Could not update watch: {error}", {error: e.message}), "err"); }
    }
    async function editWatch(id) {
      // Minimal inline edit via prompts (the panel is browser-unverified; keep it simple).
      const t = _wt();
      const q = prompt(t("New condition (search query) — leave blank to keep:"));
      const th = prompt(t("Min articles to fire (leave blank to keep):"));
      const wd = prompt(t("Window in days (leave blank to keep):"));
      const body = {};
      if (q && q.trim()) body.query = q.trim();
      if (th && th.trim()) body.threshold = parseInt(th, 10);
      if (wd && wd.trim()) body.window_days = parseInt(wd, 10);
      if (!Object.keys(body).length) return;
      try { await api("/api/watches/" + id, { method: "PATCH", body: JSON.stringify(body) }); loadWatches(); }
      catch (e) { toast(_wtf()("Could not edit watch: {error}", {error: e.message}), "err"); }
    }
    async function deleteWatch(id) {
      const t = _wt(), tf = _wtf();
      if (!confirm(t("Delete this watch and its history?"))) return;
      try { await api("/api/watches/" + id, { method: "DELETE" }); loadWatches(); }
      catch (e) { toast(tf("Could not delete watch: {error}", {error: e.message}), "err"); }
    }
    async function evaluateWatches() {
      const t = _wt(), tf = _wtf();
      const msg = $("wt-msg");
      if (msg) ooLive(msg, () => t("Checking…"));
      try {
        const d = await api("/api/watches/evaluate", { method: "POST" });
        const n = d.count;
        if (msg) {
          ooLive(msg, () => (n
            ? tf("{n} watch(es) fired — see Home, or the history below.", {n})
            : t("No watches fired (no new matching articles).")));
        }
        loadWatches();
      } catch (e) {
        const error = e.message;
        if (msg) ooLiveHtml(msg, () => `<span class="note err">${esc(tf("Check failed: {error}", {error}))}</span>`);
      }
    }

    // The header's words are KEYED FRAMES around the animated counters (W17): the English
    // text nodes between the spans were not keys, so "keywords", "entities" and "to index"
    // stayed English in every locale while "mentions" alone happened to match one. Each
    // counter is a marker substituted after escaping, so the spans the tween writes into
    // survive translation; data-i18n-dyn keeps the DOM walker from caching the translated
    // frame as an "original", and repaintInsightsStatusFromCache redraws it on a switch.
    let _insStatusBuilt = false, _insStatusLast = null;
    function _insStatusFrame(s) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const n = (id, key) => {
        // null is "not known yet" (the index scans run in the background), not zero: a zero would read as an empty index.
        if (s && s[key] == null && s.index_counts_state) return `<span id="${id}" data-v="">${esc(_insUnknownText(s))}</span>`;
        const v = Math.round((s && s[key]) || 0);
        return `<span id="${id}" data-v="${v}">${fmtNum(v, 0)}</span>`;
      };
      const fill = (frame, spans) => {
        const marks = {}; Object.keys(spans).forEach((k, i) => { marks[k] = String.fromCharCode(1 + i); });
        let html = esc(tf(frame, marks));
        Object.keys(spans).forEach((k) => { html = html.replace(marks[k], () => spans[k]); });
        return html;
      };
      const pill = fill("{indexed}/{total} articles indexed",
        { indexed: n("ins-n-indexed", "indexed_articles"), total: n("ins-n-total", "total_articles") });
      const kw = fill("{keywords} keywords ({entities} entities)",
        { keywords: n("ins-n-keywords", "keywords"), entities: n("ins-n-entities", "entities") });
      const men = fill("{mentions} mentions", { mentions: n("ins-n-mentions", "mentions") });
      return `<span data-i18n-dyn><span class="pill" id="ins-pill">${pill}</span> · ${kw} · ${men} ` +
        `<span id="ins-remaining" class="muted"></span> <span id="ins-held" class="muted"></span></span>`;
    }
    // R831(2): the article total is a STATUS total (how far the index has got over everything stored), so it counts every
    // article and says what it holds, with the Home strip's words. Each part only above 0; a part the server could not read
    // is absent, never a 0.
    function _insHeldText(s) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const parts = [];
      if (s && typeof s.quarantined === "number" && s.quarantined > 0)
        parts.push(tf("of which quarantined: {n}", { n: fmtNum(s.quarantined, 0) }));
      if (s && typeof s.not_screened === "number" && s.not_screened > 0)
        parts.push(tf("of which not screened yet: {n}", { n: fmtNum(s.not_screened, 0) }));
      if (s && typeof s.not_analysed === "number" && s.not_analysed > 0)   // R832, row 421
        parts.push(tf("of which not analysed yet: {n}", { n: fmtNum(s.not_analysed, 0) }));
      return parts.length ? "(" + parts.join("; ") + ")" : "";
    }
    function _insRemainingHtml(s) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      if (!s || !s.remaining) return "";
      return "· " + esc(tf("{n} to index", { n: "\u0001" }))
        .replace("\u0001", () => `<strong>${fmtNum(s.remaining, 0)}</strong>`);
    }
    // The three figures that need a full pass over the mention index (indexed, remaining, mentions) are computed in the background
    // and carried between passes, so the server states which of three things they are: counted at a time, being counted, or not
    // counted with the reason. The words are the Library tile's (same keys, already translated); the long form rides the hover bubble.
    function _insUnknownText(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      return s.index_counts_state === "failed" ? t("not counted") : t("counting…");
    }
    function _insCountsNote(s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      const clock = iso => { if (!iso) return "—"; try { return fmtClock(iso) || iso; } catch (e) { return iso; } };
      if (s.index_counts_state === "computing") {
        return t("Counting every keyword mention in the background since {t}; the other figures are exact now.")
          .replace("{t}", () => clock(s.pending_since));
      }
      if (s.index_counts_state === "failed" && s.index_counts_failure) {
        const f = s.index_counts_failure;
        const why = f.kind === "statement-deadline" ? t("passed its {s} s limit").replace("{s}", () => String(f.deadline_s))
          : f.kind === "memory-short" ? t("stopped because the machine was nearly out of memory") : String(f.kind);
        return t("Not counted: the keyword-mention count stopped ({why}) at {t}; it is tried again after {m} min.")
          .replace("{why}", () => why).replace("{t}", () => clock(f.at)).replace("{m}", () => String(Math.round((f.retry_after_s || 0) / 60)));
      }
      if (s.index_counts_state === "counted" && s.index_counts_computed_at) {
        return t("Counted at {t}; counting every keyword mention is slow, so it is repeated no more often than every {m} min.")
          .replace("{t}", () => clock(s.index_counts_computed_at))
          .replace("{m}", () => String(Math.max(1, Math.round((s.index_counts_recount_after_s || 0) / 60))));
      }
      return "";
    }
    function _paintInsStatus(s) {
      const known = (id, v) => {
        const el = $(id);
        if (v == null && s.index_counts_state) { el.dataset.v = ""; el.textContent = _insUnknownText(s); }
        else animateCount(el, v);
      };
      known("ins-n-indexed", s.indexed_articles);
      animateCount($("ins-n-total"), s.total_articles);
      animateCount($("ins-n-keywords"), s.keywords);
      animateCount($("ins-n-entities"), s.entities);
      known("ins-n-mentions", s.mentions);
      $("ins-pill").className = "pill " + (s.remaining === 0 ? "ok" : "warn");
      $("ins-remaining").innerHTML = _insRemainingHtml(s);
      { const held = $("ins-held"); if (held) held.textContent = _insHeldText(s); }
      const note = _insCountsNote(s);
      for (const id of ["ins-pill", "ins-n-mentions"]) { const el = $(id); if (el) { if (note) el.title = note; else el.removeAttribute("title"); } }
    }
    // A language switch redraws the frame from the last status, at its current values:
    // no fetch, and no tween back up from zero.
    function repaintInsightsStatusFromCache() {
      if (!_insStatusBuilt || !_insStatusLast || !$("ins-status")) return;
      $("ins-status").innerHTML = _insStatusFrame(_insStatusLast);
      _paintInsStatus(_insStatusLast);
    }
    async function loadInsights() {
      try {
        const s = await api("/api/insights/status");
        _insStatusLast = s;
        if (!_insStatusBuilt) {
          _insStatusBuilt = true;
          $("ins-status").innerHTML = _insStatusFrame(null);
        }
        _paintInsStatus(s);
        // background top-up; no button (§6). An unknown count (null: still counting, or the count failed) is not "nothing to index":
        // the top-up decides from the indexer's own never_attempted, so it must not wait on a scan that may take minutes.
        if ((s.remaining == null || s.remaining > 0) && !_indexing) autoIndexInsights();
      } catch (e) { if (!_insStatusBuilt) $("ins-status").textContent = _failMsg("Status unavailable: {error}", e); }
      loadMentionPlaces("insights");
      loadLandscape();
    }

    // THE MISSING COUNTRIES (audit R-COUNTRY): an import or a re-index of a version before 0.7.0 left the source's country off the
    // keyword mentions, so every per-country figure leaves those articles out. The notice stands on the page whose figures are
    // affected for as long as the server finds such mentions, and its one button starts the fill (or goes on with a stopped one).
    // Pure: the lines, and the button's action, from the status payload. Null when there is nothing to say.
    function ooMentionPlacesNote(s, refused, t, tf, n) {
      if (!s) return null;
      const walk = s.walk || {};
      if (s.running) {
        return {lines: [ooLabelText(t("Filling in missing countries"),
          tf("Checked so far: {percent}%", {percent: n(walk.end > 0 ? Math.min(99, Math.floor(100 * walk.cursor / walk.end)) : 0)}))], action: "stop"};
      }
      if (!s.needed) {
        const r = s.state === "done" && s.result && s.result.ended === "filled" ? s.result : null;
        return r ? {lines: [tf("Keyword mentions given their country: {filled}. Still without one, because no usable country is stored for their source: {left}.",
          {filled: n(r.countries), left: n(r.no_country)})], action: null} : null;
      }
      const lines = [t("Some keywords have no country although their source has one: an earlier version of the app left it out when it imported articles or indexed them again, or the source was given its country later. Until it is filled in, trends and maps by country leave those articles out or show too few mentions. The articles themselves are complete.")];
      if (s.state === "error") lines.push(t("It stopped on an error; the log has the details. The button continues from where it stopped."));
      else if (walk.cursor > 0 && !walk.finished_at) lines.push(t("Stopped part way. What was filled in is kept, and the button continues from there."));
      if (refused) lines.push(t("Not started: an import, its analysis or another job is using the library. Try again when it has finished."));
      return {lines, action: "start"};
    }
    // Drawn in three places: the Insights page (while anything is missing), Home (once: until dismissed on this device) and the
    // finished import's own report. The last two only when the fill could start now (`offer`): never beside an unfinished import.
    const _PLACES_HOSTS = {insights: "ins-places", home: "home-places", import: "ux-imp-places"};
    const _PLACES_DISMISSED = "oo.places.dismissed";
    const _placesAsked = new Set();
    // `_placesWatched`: a fill ran or was started on this page. `_placesReload`: its end has not been drawn from yet (once per fill:
    // the Insights page reads this status every few seconds).
    let _placesLast = null, _placesRead = 0, _placesRefused = false, _placesWatched = false, _placesReload = false, _placesTimer = null;
    // Pure: whether a place shows the notice at all. Insights always may; a dismissal on Home gives way only to a running fill.
    function ooMentionPlacesShown(where, s, st) {
      if (where === "insights" || s.running) return true;
      if (where === "home" && st.dismissed) return false;
      return !!(s.offer || st.watched || st.refused);
    }
    function _placesAgain(ms) { clearTimeout(_placesTimer); _placesTimer = setTimeout(() => loadMentionPlaces(), ms); }
    async function loadMentionPlaces(where) {
      if (where) _placesAsked.add(where);
      const read = ++_placesRead;  // reads can overlap: only the newest one's answer is drawn
      const offer = (_placesAsked.has("home") && !_placesDismissed()) || _placesAsked.has("import") || _placesRefused;
      let s;
      try { s = await api("/api/insights/mention-places" + (offer ? "?offer=true" : "")); }
      catch (_e) {
        if (read !== _placesRead) return;
        // What is shown stays; a fill under way, or an import whose analysis is awaited, is asked about again.
        if (_placesReload || (_placesLast && _placesLast.running)) _placesAgain(6000);
        else if (_placesAsked.has("import")) _placesAgain(60000);
        return;
      }
      if (read !== _placesRead) return;
      if (s.checking && !s.running) { _placesAgain(3000); return; }  // another request is looking: not known yet, what is shown stays
      _placesLast = s;
      if (s.running) { _placesWatched = _placesReload = true; }
      if (s.running || s.offer) _placesRefused = false;
      mentionPlacesRepaint();
      if (_placesReload && !s.running) {
        _placesReload = false;  // filled while this page was open: draw again, once, what was read from the old values
        if (_insLoaded.has("trends")) loadTrends();
        if (_insLoaded.has("map")) loadMap();
      }
      if (s.running) _placesAgain(3000);
      // An import ended but its analysis is still owed: ask again until the fill may start (or nothing is missing).
      else if (s.needed && !s.offer && _placesAsked.has("import")) _placesAgain(60000);
      else clearTimeout(_placesTimer);
    }
    // An import starts: the offer never stands beside one, and what was said about an earlier fill is not about this import.
    function mentionPlacesImportStarts() {
      _placesWatched = _placesRefused = false;
      for (const where of ["home", "import"]) { _placesAsked.delete(where); _placesClear($(_PLACES_HOSTS[where])); }
    }
    function _placesClear(host) { if (host) { host.hidden = true; host.replaceChildren(); host.dataset.sig = ""; } }
    // Also the language switch's (app-boot.js): from the status last read, never a fetch.
    function mentionPlacesRepaint() {
      if (_placesLast) for (const where of _placesAsked) _paintMentionPlaces(where, _placesLast);
    }
    function _paintMentionPlaces(where, s) {
      const host = $(_PLACES_HOSTS[where]);
      if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const dismissed = _placesDismissed();
      const note = ooMentionPlacesShown(where, s, {dismissed, watched: _placesWatched, refused: _placesRefused}) ? ooMentionPlacesNote(s, _placesRefused, t, tf, (v) => fmtNum(Number(v || 0), 0)) : null;
      if (!note) { _placesClear(host); return; }
      const how = note.action === "start"
        ? t("Uses only what is already stored: each article's source and its country. No article is changed or indexed again, and nothing goes online. It took about 3 seconds per million keyword mentions on a fast disk, and takes longer on a slow one. You can stop it and continue later.") : "";
      const buttons = [];
      if (note.action === "start") buttons.push(["secondary", fillMentionPlaces, t("Fill in the missing countries")]);
      if (note.action === "stop") buttons.push(["secondary", stopMentionPlaces, t("Stop")]);
      if (where === "home" && note.action !== "stop") buttons.push(["ghost tiny", dismissMentionPlaces, t("Dismiss")]);
      // The same words again leave the nodes alone: a poll must not take the focus off a button.
      const sig = JSON.stringify([note.lines, how, buttons.map((b) => b[2])]);
      if (host.dataset.sig === sig) return;
      host.dataset.sig = sig;
      const line = (txt, cls) => { const d = document.createElement("div"); d.className = cls; d.textContent = txt; return d; };
      const nodes = note.lines.map((l) => line(l, ""));
      if (how) nodes.push(line(how, "hint"));
      if (buttons.length) {
        const row = line("", "row");
        row.style.marginTop = "4px";
        for (const [cls, handler, label] of buttons) {
          const b = document.createElement("button");
          b.type = "button"; b.className = cls; b.textContent = label; b.addEventListener("click", () => handler());
          row.appendChild(b);
        }
        nodes.push(row);
      }
      host.replaceChildren(...nodes);
      host.hidden = false;
    }
    function _placesDismissed() {
      try { return localStorage.getItem(_PLACES_DISMISSED) === "1"; } catch (_e) { return false; }  // no storage: offered
    }
    function dismissMentionPlaces() {
      // The line about a finished fill is put away for now; the offer itself for good (on this device).
      if (!_placesLast || _placesLast.needed) try { localStorage.setItem(_PLACES_DISMISSED, "1"); } catch (_e) { /* per device, best effort */ }
      _placesAsked.delete("home");
      _placesWatched = _placesRefused = false;
      _placesClear($("home-places"));
    }
    async function fillMentionPlaces() {
      try {
        const r = await api("/api/insights/mention-places", {method: "POST"});
        _placesRefused = !!(r && !r.started && r.reason !== "running");
        if (r && r.started) _placesWatched = _placesReload = true;  // a small library is filled before the next read
      } catch (e) { toast((e && e.message) || String(e), "err"); }
      loadMentionPlaces();
    }
    async function stopMentionPlaces() {
      try { await api("/api/jobs/mention-places/cancel", {method: "POST"}); }
      catch (e) { toast((e && e.message) || String(e), "err"); }
      loadMentionPlaces();
    }

    // Insights indexing follows ingest automatically (the index_article hook
    // runs at ingest); this SILENT background top-up clears any legacy backlog of
    // not-yet-indexed articles when Insights is viewed — no button, the user
    // never thinks about it (UI_SHELL_REDESIGN §6). Best-effort + bounded; the
    // visible "N to index" count ticks down to 0 on its own.
    let _indexing = false;
    let _autoIndexCooldownUntil = 0;      // throttles the 6 s status poll's re-kick
