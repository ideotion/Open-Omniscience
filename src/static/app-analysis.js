/* app-analysis.js — the analysis window

   The analysis window end to end: its tab strip and facets, the price, trend,
   related, mindmap and articles subtabs, plus search, synthesis and the bulk-LLM
   queue that run from it.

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
    let _searchTimeScope = null;
    let _searchTsBounds = {min: null, max: null};
    let _searchTsTimer = null;
    function buildSearchTimeScope() {
      const box = $("search-timescope");
      if (!box || _searchTimeScope) return;
      const today = new Date();
      const max = today.toISOString().slice(0, 10);
      const lo = new Date(today); lo.setUTCFullYear(today.getUTCFullYear() - 5);
      const min = lo.toISOString().slice(0, 10);
      _searchTsBounds = {min, max};
      // Default window = the full span; re-run the search live on change (matches
      // how the omnibar/other live filters behave — the user sees results update).
      _searchTimeScope = ooTimeScope(box, {
        min, max, from: min, to: max,
        // Debounced: a drag fires this on every step, and on Explore every search that
        // lands spawns its own analysis tab (R47) -- undebounced, one drag across a few
        // days opened a tab per day and evicted the reader's other analyses at the cap.
        onChange: () => {   // the search's page is Explore (R47)
          if (!_loaded.has("explore")) return;
          clearTimeout(_searchTsTimer);
          _searchTsTimer = setTimeout(() => doSearch(), 350);
        },
      });
    }

    // The Search-tab date filter is the SAME ooTimeScope control used app-wide
    // (Markets/Insights/corpus window) — periods are first-class. The control's
    // from/to feed the UNCHANGED backend params start_date / end_date (YYYY-MM-DD,
    // accepted by /api/articles + /api/articles/export). A bound is sent ONLY when
    // the user has narrowed it off the absolute min/max — so a plain search never
    // silently excludes articles outside the default window.
    function searchTimeScopeParams(p) {
      if (!_searchTimeScope) return;
      const sel = _searchTimeScope.get();   // {from,to} ISO, or {null,null} on unusable span
      if (sel && sel.from && sel.from > _searchTsBounds.min) p.set("start_date", sel.from);
      if (sel && sel.to && sel.to < _searchTsBounds.max) p.set("end_date", sel.to);
    }
    function searchParams() {
      const p = new URLSearchParams();
      const q = $("q").value.trim(); if (q) p.set("query", q);
      const src = $("f-source").value.trim(); if (src) p.set("source", src);
      const lang = $("f-lang").value.trim(); if (lang) p.set("language", lang);
      searchTimeScopeParams(p);
      return p;
    }
    // The SAME params, built from the analysis window's own Advanced inputs — so the
    // window's exports describe exactly the article set it is analysing (the Search-tab
    // capabilities are absorbed here, toward the one-search-entry goal).
    // Populate the Advanced-search language <select> once: "Any language" + the 12 UI
    // languages as flag + native name (maintainer 2026-06-20). Built in JS so the autonym
    // labels stay native (invariant #15) and out of the static-HTML dropdown i18n gate.
    // A MULTI-select since the advanced search (Q601: "languages, multi-select"): no
    // selection means any language, so the old "Any language" row would be a selectable
    // option that meant the same as selecting nothing. The corpus' own languages beyond
    // the twelve, with their counts, are appended by `_advFillFacets` once they are known.
    function _anFillLangSelect() {
      const sel = $("an-adv-lang");
      if (!sel || sel.tagName !== "SELECT" || sel.options.length) return;   // once
      const opts = [];
      for (const [code, flag, name] of LANGS_12)
        opts.push('<option value="' + code + '">' + flag + " " + esc(name) + "</option>");
      sel.innerHTML = opts.join("");
    }
    function anQuery() { return ($("an-adv-query").value || "").trim(); }
    // The EXACT article set behind a clicked card (maintainer-ruled 2026-06-16). When
    // set, the analysis window's corpus IS precisely these articles — every subtab
    // passes article_ids, and the backend's _resolve_corpus prefers them over a
    // search. null = the normal omnibar/Advanced search path.
    let _anIds = null;
    const _AN_IDS_MAX = 5000;  // how many ids a tab keeps and the list endpoint reads (main.py's _ID_SET_MAX)
    let _anCommodity = null;   // {symbol,name,unit} when seeded by a commodity click (Price subtab)
    let _anLastParams = null;  // last analysis params — for the lazily-rendered Trend subtab
    let _anSubtabs = null;     // ooSubtabs handle for the analysis window (to fall back off Price)
    let _anBootTab = null;     // ?tab= deep-link target, applied once _anSubtabs exists
    let _anFacets = {who: [], where: [], when: []};  // When/Where/Who clickable facet drill (P5.1b)
    function anParams() {
      const p = new URLSearchParams();
      if (_anIds && _anIds.length) { p.set("article_ids", _anIds.join(",")); return p; }
      const q = anQuery(); if (q) p.set("query", q);
      // The advanced filters come from the ACTIVE TAB'S SEED, not from the builder's
      // controls: the builder fills asynchronously (its lists wait for the facets), and
      // a request built from half-filled controls would describe a different set than
      // the tab says it holds. The builder writes the seed on "Run analysis".
      _advToParams(_advActive(), p);
      // Metadata sort (brief §2.D) — honest ordering, never a score. Only the
      // Articles list (/api/articles) reads these; insights endpoints ignore them.
      const sb = $("an-adv-sort") && $("an-adv-sort").value;
      if (sb) { p.set("sort_by", sb); p.set("sort_dir", ($("an-adv-dir") && $("an-adv-dir").value) || "desc"); }
      return p;
    }
    // === THEME-3 (2026-06-19): analysis-window-per-query ====================== //
    // Each search / Lead / keyword spawns a NAMED, closeable, persisted TAB over the
    // ONE #an render area. A SEED captures what to show; activating a tab applies its
    // seed + re-renders. Replaces the singleton #an AND the retired #corpus-win modal
    // (ruling: "retire both — one analysis surface"). Per-card landing = generic: a
    // spawned tab lands on the OVERVIEW screen showing the card's EXACT corpus (Q1).
    let _anTabs = [];          // [{id,key,label,kind,query,ids,commodity,src,lang,from,to}]
    let _anActiveId = null;
    let _anTabSeq = 1;
    let _anHydrated = false;    // restored tabs load lazily the first time Analysis is opened
    let _anRunSeq = 0;          // loadAnalysis generation: a superseded run never writes (see loadAnalysis)
    const _AN_TABS_KEY = "oo.an.tabs.v1";
    const _AN_TAB_CAP = 10;    // soft cap (a multi-document workspace, not unbounded)

    // Row 1027 (R1021): the tabs hold the reader's queries, filters and article ids, so they are kept in this browser's
    // storage only while search history is on. Off, they live in this page's memory and the stored copy is removed; not
    // known yet (the server not asked), nothing is written and nothing removed, until _advHistLoad says which.
    function _anForgetStoredTabs() {
      try { localStorage.removeItem(_AN_TABS_KEY); } catch (_e) { /* storage may be unavailable */ }
    }
    function _anTabsFollowHistory() {
      if (!_advHist) return;                       // not known: leave the browser's storage as it is
      if (_advHist.enabled) _anSaveTabs(false); else _anForgetStoredTabs();
    }
    // Another window of the app removed the stored tabs (history turned off there, or a panic wipe): this window's idea of
    // the setting may be stale, so it stops writing and asks the server again before it stores anything.
    try {
      window.addEventListener("storage", (e) => {
        if (e.key !== null && (e.key !== _AN_TABS_KEY || e.newValue !== null)) return;
        // forget only: this window does not store its tabs again until its reader changes one (a history clear or a panic
        // wipe made elsewhere is not undone by this window's copy)
        _anStoreSuppressed = true;
        _advHist = null;
        _advHistLoad();
      });
    } catch (_e) { /* no window: nothing to follow */ }
    let _anStoreSuppressed = false;
    function _anSaveTabs(byReader) {
      if (byReader !== false) _anStoreSuppressed = false;   // a tab the reader opened, closed or changed
      if (!_advHist || !_advHist.enabled) {        // off, or not known yet: memory only
        if (_advHist) _anForgetStoredTabs();
        return;
      }
      if (_anStoreSuppressed) return;              // another window removed the stored copy: not written back on its own
      try {
        // Persist only the lightweight SEEDS (never the rendered data).
        const slim = _anTabs.map(tb => ({
          id: tb.id, key: tb.key, label: tb.label, kind: tb.kind, query: tb.query || "",
          ids: tb.kind === "ids" ? (tb.ids || []).slice(0, _AN_IDS_MAX) : null,
          idsOf: tb.idsOf || 0,   // how many the set named, when that is more than a tab keeps
          idsKept: tb.idsKept || 0,   // how many of them the tab kept, once a filter has narrowed those
          commodity: tb.commodity || null, src: tb.src || "", lang: tb.lang || "",
          from: tb.from || "", to: tb.to || "",
          // The advanced search's filters (S05-01): the whole builder state, as the API
          // parameters it sends, so a restart re-opens the same search (Q616).
          adv: (tb.adv && Object.keys(tb.adv).length) ? tb.adv : null,
          // Ruling 16: the Lead's provenance is part of the seed, so a reload does not
          // silently drop the header and leave the analysis looking self-originated.
          prov: tb.prov || null,
          // Q504: the cross-language lens is part of the seed too. Without it a reader
          // who narrowed a tab to the words they typed got the widened search back on
          // the next reload, with nothing to say the view had changed under them.
          lens: tb.lens || null,
        }));
        localStorage.setItem(_AN_TABS_KEY, JSON.stringify({tabs: slim, active: _anActiveId}));
      } catch (_e) { /* private mode — tabs just won't persist */ }
    }
    function _anRenderStrip() {
      const strip = $("an-tabstrip"); if (!strip) return;
      if (!_anTabs.length) { strip.innerHTML = ""; strip.style.display = "none"; return; }
      strip.style.display = "";
      strip.innerHTML = _anTabs.map(tb => {
        const on = tb.id === _anActiveId;
        const lbl = (tb.label || tb.query || "set").slice(0, 28);
        // a11y-analysis-nested-interactive (measured 2026-09-09, axe-core serious,
        // n=1): the wrapper <span> carried role="tab" AND held two <button>s, so an
        // interactive widget contained two more — the tab's accessible name was
        // assembled from both buttons' text and neither control was coherently
        // reachable.
        // The ARIA tabs pattern cannot express a CLOSABLE tab: `tablist` requires
        // its children to be `tab`, `tab` is a widget role, and the close control
        // has to live inside the tab visually. Moving role="tab" onto the label
        // button and marking the wrapper role="presentation" was tried FIRST and
        // MEASURED: it removed nested-interactive and immediately raised
        // aria-required-children (1) instead, because axe does not promote a
        // presentational wrapper's descendants into the tablist's owned set. So the
        // strip is described as what it actually is — a LIST of open analyses, each
        // with an open control and a close control — which is valid, carries the
        // same structure to a screen reader, and leaves no widget nested in a
        // widget. `aria-current` marks the active entry in place of aria-selected.
        // (This is NOT one of invariant #18's ooSubtabs surfaces: the window's own
        // subtabs are #an-subtabs and keep the tablist grammar unchanged.)
        // The label is the reader's own query (or a Lead's name), so it opts out of the
        // i18n walker: a search for "Climate" must not be drawn as "Climat" (N6's class).
        return `<span class="an-tab${on ? " active" : ""}" role="listitem">`
          + `<button class="an-tab-label" data-i18n-dyn${on ? ' aria-current="true"' : ""} data-on-click="_anActivate(${esc(JSON.stringify(tb.id))})" title="${esc(tb.label || tb.query || "")}">${esc(lbl)}</button>`
          + `<button class="an-tab-x" data-on-click="_anCloseTab(${esc(JSON.stringify(tb.id))})" title="Close this analysis tab" aria-label="Close">✕</button></span>`;
      }).join("");
    }
    function _anApplySeed(tb) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _anIds = (tb.kind === "ids" && Array.isArray(tb.ids)) ? tb.ids.slice(0, _AN_IDS_MAX) : null;
      _anCommodity = tb.commodity || null;
      // The lens belongs to the TAB: switching between two analyses must not carry one
      // reader's narrowing onto the other's corpus.
      _anApplyLensSeed(tb.lens);
      _anWriteLensToUrl();
      _anFillLangSelect();   // ensure the language <select> is built before seeding it
      // A tab saved before the advanced search keeps its filters, now in the one form.
      tb.adv = _advLegacy(tb); tb.src = ""; tb.lang = ""; tb.from = ""; tb.to = "";
      $("an-adv-query").value = tb.query || "";
      _advWrite(tb.adv);
      _advRenderChips();
      // Row 361: both lines follow a language switch (ooLive); the label and the query are the person's own words.
      const label = tb.label, query = tb.query, isIds = tb.kind === "ids";
      ooLive($("an-query"), () => label ? `“${label}”` : (query ? `“${query}”` : t("(the selected article set)")));
      ooLive($("an-adv-note"), () => isIds ? t("Showing the exact article set behind this Lead.") : "");
      _anRenderProvenance(tb.prov || null);
      if (_exploreFromSearch) { _exploreSearchKey = tb.key; _exploreListAll = false; }
      _exploreSync();
      loadAnalysis(anParams());
      if (_anSubtabs) _anSubtabs.select("overview"); else anSelectTab("overview");   // generic landing (Q1)
    }
    // -- Explore (R47): the search list and the analysis under it describe ONE set ----- //
    // The list above belongs to the search typed on this page; the analysis below belongs
    // to whichever analysis tab is active. When they are the same set the page reads as
    // one: a query, its articles, their analysis. When the active analysis came from
    // somewhere else (a Lead, a keyword, a link, an earlier search's tab) the list would
    // describe a different set, so it is set aside and one line says whose analysis is
    // shown. Nothing is deleted: re-activating the search's own tab brings the list back.
    let _exploreSearchKey = null;   // the analysis tab that belongs to the list above
    let _exploreListAll = false;    // the list above is an unfiltered search, analysed by nothing
    let _exploreFromSearch = false; // true only while doSearch spawns the analysis of its own set
    function _exploreSync() {
      const out = $("search-out"), note = $("explore-note");
      if (!out || !note) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const tb = _anActiveId ? _anTabs.find(x => x.id === _anActiveId) : null;
      const mine = !tb || tb.key === _exploreSearchKey;
      out.hidden = !mine && !_exploreListAll;
      if (mine) { note.hidden = true; note.textContent = ""; return; }
      const label = tb.label || tb.query || t("(the selected article set)");
      note.textContent = _exploreListAll
        ? tf("The list above is every article. Below: the analysis of “{label}”. Type words or set a filter to analyse your own set.", {label})
        : tf("Below: the analysis of “{label}”. Its articles are listed under Articles; a search here lists and analyses a new set.", {label});
      note.hidden = false;
    }
    // A subtab clicked on the Explore strip must SHOW what it opened. The analysis sits under
    // the search list, which can run to thousands of pixels (50 rows), so a click that only
    // swapped the panel below the fold looked like a click that did nothing (walked
    // 2026-09-30: "Advanced" opened 6,000 px down). Brings the top of the analysis just under
    // the sticky strip when it is not already near it; a reader already looking at the
    // analysis is left where they are. Only a click calls this, never a programmatic select,
    // so a search that spawns its analysis does not scroll away from the list it just drew.
    function _exploreRevealAnalysis() {
      const part = $("tab-analyze");
      if (!part || !part.offsetParent) return;
      // The sticky block is the whole chrome (top bar, strip and any banner under it), not the strip alone.
      const chrome = document.querySelector(".chrome");
      const edge = chrome ? chrome.getBoundingClientRect().bottom : 0;
      const top = part.getBoundingClientRect().top;
      if (top > edge + window.innerHeight * 0.4 || top < edge - 8) {
        const calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        window.scrollBy({ top: top - edge - 8, behavior: calm ? "auto" : "smooth" });
      }
    }
    // The PERSISTENT provenance header (ruling 15). Sits above the subtabs, so it stays
    // on screen whichever subtab the reader is on -- an analysis opened from a Lead
    // should never lose track of which Lead, and on what basis, it came from.
    //
    // Every field is the CARD'S OWN, carried verbatim (ruling 16). Nothing here is
    // recomputed, so the header can never disagree with the card that produced it.
    // A missing field is simply omitted: an analysis opened from a search has no card
    // provenance at all and the whole header stays hidden, because attributing a search
    // to a producer that never ran would be a fabricated attribution.
    function _anRenderProvenance(prov) {
      const host = $("an-prov"); if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!prov || !(prov.card || prov.producer || prov.method || prov.caveat)) {
        host.hidden = true; ooLiveHtml(host, () => ""); host.style.removeProperty("--fam");
        return;
      }
      // The family colour comes from the same famHue as Home, keyed on the same stable
      // bucket name, so a Lead and its analysis are recognisably the same family.
      if (prov.bucket) host.style.setProperty("--fam", famHue(prov.bucket));
      else host.style.removeProperty("--fam");
      // Row 361: the panel follows a language switch (ooLiveHtml), drawn again from the provenance it was given.
      ooLiveHtml(host, () => _anProvenanceHtml(prov));
      host.hidden = false;
    }
    function _anProvenanceHtml(prov) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const famLabel = prov.family || prov.bucket || "";
      const bits = [];
      if (famLabel) {
        bits.push(`<span class="an-prov-fam"><span class="fam-dot"`
          + `${prov.bucket ? ` style="background:${famHue(prov.bucket)}"` : ""}></span>`
          + `${esc(t(famLabel))}</span>`);
      }
      if (prov.producer) {
        // The producer identity, shown as the card TYPE the reader already saw on the
        // card's own chip -- same vocabulary on both surfaces.
        // Through Home's keyed type labels (re-walk L-2), so the chip reads in the UI language.
        const typeLabel = (typeof cardTypeLabel === "function")
          ? cardTypeLabel(prov.producer) : String(prov.producer).replace(/_/g, " ");
        bits.push(`<span class="chip">${esc(typeLabel)}</span>`);
      }
      // The trigger's plain sentence is ONE constant per card type (keyable), and each
      // math row is a constant label + a language-neutral value -- so both translate.
      const mathRows = ((prov.trigger && prov.trigger.math) || []).map(r =>
        // Row 1248: a row's constant hint is the label's hover here too, as on the Home card back.
        `<tr><td${r.hint ? ` title="${esc(t(r.hint))}"` : ""}>${esc(t(r.label))}</td><td class="why-val">${esc(r.value)}</td></tr>`).join("");
      const why = (prov.trigger && prov.trigger.plain)
        ? `<p class="why-plain">${esc(t(prov.trigger.plain))}</p>` : "";
      const math = mathRows
        ? `<details class="card-info"><summary>${esc(t("The exact math"))}</summary>`
          + `<table class="why-math">${mathRows}</table></details>` : "";
      // The CAVEAT is visible by default here, exactly as on the card's back face --
      // never behind the details toggle (invariant #23).
      const caveat = prov.caveat ? `<p class="card-caveat">${esc(t(prov.caveat))}</p>` : "";
      const method = prov.method
        ? `<div class="mc">${ooLabelHtml(`<b>${esc(t("Method"))}</b>`, esc(t(prov.method)))}</div>` : "";
      // The reader's own separator after each label, through the ONE keyed frame
      // (`ooLabelHtml`; the 2026-09-27 re-walk, N-5) -- never a ": " welded after t().
      return `<div class="an-prov-top">`
        + ooLabelHtml(`<span class="an-prov-from">${esc(t("From this Lead"))}</span>`,
                      `<b class="an-prov-card">${esc(prov.card || "")}</b>`) + ` ${bits.join(" ")}</div>`
        + caveat + method
        + ((why || math) ? `<div class="why-mathlabel">${esc(t("Why am I seeing this?"))}</div>` : "")
        + why + math;
    }
    function _anActivate(id) {
      const tb = _anTabs.find(x => x.id === id); if (!tb) return;
      _anActiveId = id; _anHydrated = true;
      // Explore (R47): the analysis is the page's second part. Switching tabs from the
      // strip, or a search run on this page, stays where the reader is; an analysis
      // opened from anywhere else opens Explore and brings the analysis into view, since
      // the search part sits above it.
      const onExplore = !!($("tab-explore") && $("tab-explore").classList.contains("active"));
      // Any analysis the search did not spawn is another set than an unfiltered list.
      if (!_exploreFromSearch) _exploreListAll = false;
      if (!onExplore) showTab("explore");
      _anRenderStrip();
      _anApplySeed(tb);
      _anSaveTabs();
      if (!onExplore && !_exploreFromSearch) {
        const part = $("tab-analyze");
        if (part && part.scrollIntoView) part.scrollIntoView({block: "start"});
      }
    }
    function _anCloseTab(id) {
      const i = _anTabs.findIndex(x => x.id === id); if (i < 0) return;
      _anTabs.splice(i, 1);
      if (_anActiveId === id) {
        const next = _anTabs[i] || _anTabs[i - 1] || null;
        _anActiveId = next ? next.id : null;
        _anRenderStrip();
        if (next) _anApplySeed(next); else _anShowEmpty();
      } else { _anRenderStrip(); }
      _anSaveTabs();
    }
    function _anShowEmpty() {
      // No tabs: the surface is a launcher (the empty singleton #an is retired).
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _anIds = null; _anCommodity = null; ooLive($("an-query"), () => "");
      _anRenderProvenance(null);
      const ov = $("an-overview");
      // Row 361: the launcher line follows a language switch (ooLiveHtml) until an analysis draws over it.
      if (ov) ooLiveHtml(ov, () => `<div class="muted">${esc(t("Search above, or open a Lead or keyword, to start an analysis. Each opens its own tab here."))}</div>`);
      if (_anSubtabs) _anSubtabs.select("overview"); else anSelectTab("overview");
      _exploreSync();
    }
    // Spawn (or focus) a tab for a seed; dedupe by key so the SAME query/set reuses
    // its tab while DIFFERENT searches coexist as parallel tabs (the workspace).
    function _anSeedKey(seed) {
      return seed.kind === "ids"
        ? ("ids:" + (seed.label || (seed.ids || []).slice(0, 4).join(",")))
        : _advTabKey(seed.query, _advLegacy(seed));
    }
    function _anSpawn(seed) {
      const key = _anSeedKey(seed);
      let tb = _anTabs.find(x => x.key === key);
      if (!tb) {
        tb = Object.assign({id: "t" + (_anTabSeq++) + Date.now().toString(36), key}, seed);
        _anTabs.push(tb);
        if (_anTabs.length > _AN_TAB_CAP) {
          const drop = _anTabs.find(x => x.id !== tb.id);   // evict the oldest non-new tab
          if (drop) _anTabs = _anTabs.filter(x => x.id !== drop.id);
        }
      } else { Object.assign(tb, seed, {id: tb.id, key}); }
      _anActivate(tb.id);
      return tb;
    }
    // Open the analysis window over an EXACT article set (echo / convergence / a card's
    // precise selection). The corpus is exactly these ids, not a re-run search.
    function openAnalysisForIds(ids, label, prov, lens) {
      const all = Array.isArray(ids) ? ids : [];
      _anSpawn({kind: "ids", ids: all.slice(0, _AN_IDS_MAX), idsOf: all.length, idsKept: 0, label: label || "",
                query: "", prov: prov || null, lens: lens || null});
    }
    // Open the analysis window seeded with a query (omnibar Enter, keyword/card click).
    // A commodity click carries {commodity:{symbol,name,unit}} for the Price subtab.
    function openAnalysisFor(query, opts) {
      const q = (query || "").trim();
      const adv = (opts && opts.adv && typeof opts.adv === "object") ? _advClean(opts.adv) : null;
      _anSpawn({kind: "query", query: q, label: q || (adv ? "(filtered)" : ""),
                commodity: (opts && opts.commodity) || null,
                prov: (opts && opts.prov) || null, lens: (opts && opts.lens) || null, adv});
    }
    // Retired #corpus-win modal -> a keyword now spawns its own analysis tab (one
    // surface). All openCorpus call sites get the spawn behaviour for free.
    function openCorpus(term) { openAnalysisFor(term); }
    function _anRestoreTabs() {
      try {
        const raw = JSON.parse(localStorage.getItem(_AN_TABS_KEY) || "null");
        if (raw && Array.isArray(raw.tabs) && raw.tabs.length) {
          _anTabs = raw.tabs;
          _anActiveId = raw.active && _anTabs.some(t => t.id === raw.active) ? raw.active : _anTabs[0].id;
          _anRenderStrip();   // show the strip; the active tab loads lazily when Analysis opens
        }
      } catch (_e) { /* corrupt state — start clean */ }
    }
    function openAnalysis() {
      // The search "Analyze" path -> spawn a tab seeded from the current search.
      return _anSpawn(_searchSeed());
    }
    // The seed of the search the Search part's boxes hold right now. doSearch takes it
    // when it is CALLED, so the analysis it spawns is of the set it listed, not of
    // whatever the box was edited to while the request was in flight.
    function _searchSeed() {
      const qtxt = $("q").value.trim();
      const _ts = _searchTimeScope && _searchTimeScope.get();
      // The Search tab's three filters travel as the SAME parameters the tab sends, so
      // the analysis opens on exactly the set the Search tab listed.
      const adv = _advClean({
        source: ($("f-source").value || "").trim(), language: ($("f-lang").value || "").trim(),
        start_date: (_ts && _ts.from && _ts.from > _searchTsBounds.min) ? _ts.from : "",
        end_date: (_ts && _ts.to && _ts.to < _searchTsBounds.max) ? _ts.to : "",
      });
      return {kind: "query", query: qtxt, label: qtxt || "(filtered)", adv};
    }
    // Advanced tab: refine the ACTIVE tab in-place (updates its seed, never spawns a
    // new tab). loadAnalysis re-runs EVERY subtab from the params.
    // The active filters/sort, summarised — so the corpus SCOPE is always visible in
    // the analysis window (§2.D; the filters are analysis-scoped, so the honest place
    // for the indicator is here, not a misleading app-wide chip).
    function _anFilterSummary() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const parts = _advSummary(_advActive());
      const sb = $("an-adv-sort") && $("an-adv-sort").value;
      const asc = ($("an-adv-dir") && $("an-adv-dir").value) === "asc";
      // Newest-first by date is the DEFAULT order (Q508, N4), not a refinement the reader
      // made, so it is not listed under "Filtered".
      if (sb && !(sb === "date" && !asc)) parts.push(ooLabelText(t("sorted"), sb + " " + (asc ? "↑" : "↓")));
      return parts;
    }
    function anRunAdvanced() {
      _anIds = null;   // refining via Advanced search replaces any fixed article set
      _anCommodity = null;   // a refined search is no longer the commodity overlay
      const tt = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const q = $("an-adv-query").value.trim();
      const adv = _advRead();
      let tb = _anTabs.find(x => x.id === _anActiveId);
      if (!tb) {
        // No tab open yet (the empty launcher): Run opens one, rather than analysing
        // into a window with no tab to remember the search by.
        _anSpawn({kind: "query", query: q, label: q || "(filtered)", adv});
        _advHistRecord(q, adv);
        return;
      }
      Object.assign(tb, {kind: "query", query: q, label: q || "(filtered)", ids: null,
        commodity: null, src: "", lang: "", from: "", to: "", adv,
        key: _advTabKey(q, adv)});
      _anRenderStrip(); _anSaveTabs(); _anWriteLensToUrl();
      _exploreSync();   // the refined tab is a new set: the list above no longer describes it
      _advHistRecord(q, adv);
      $("an-query").textContent = q ? `“${q}”` : "(all articles matching your filters)";
      const fs = _anFilterSummary();
      $("an-adv-note").innerHTML = fs.length
        ? `<span class="pill">${esc(tt("Filtered"))}</span> ${fs.map(esc).join(" · ")}`
        : tt("Analysis updated — see the other tabs.");
      loadAnalysis(anParams());
    }
    // A lens chip's binding (it was "_anSubtabs && _anSubtabs.select(…)" inline).
    function anSelectLens(key) { if (_anSubtabs) _anSubtabs.select(key); }
    function anSelectTab(key) {
      _anShownTab = key;
      _anPaintPartsNote();
      document.querySelectorAll("#tab-analyze .an-panel").forEach(el =>
        el.style.display = (el.id === "an-" + key) ? "" : "none");
      // A LAZY TAB SELECTED WHILE AN ANALYSIS IS LOADING WAITS FOR ITS PARAMS. Before
      // this, selecting Trend inside that window called `renderAnTrend(null)`, which
      // falls back to the typed term with NO lens -- so the tab fetched, charted and
      // cached the LITERAL word while the list beside it counted the concept, which is
      // the exact split Q501 exists to close. Measured in Chromium as `hi` issuing the
      // trend request twice, once bare and once with the locale.
      // Nothing is lost by waiting: `loadAnalysis` renders whichever lazy panel is
      // visible the moment it has the lensed params, and it nulls this on entry so a
      // second run cannot serve the PREVIOUS corpus' chart in the meantime.
      if (!_anLastParams) return;
      if (key === "overview") renderAnOverview(_anLastParams);  // headline tile per lens
      if (key === "trend") renderAnTrend(_anLastParams);   // lazy: only fetch when the Trend tab is shown
      if (key === "related") renderAnRelated(_anLastParams);   // lazy: coordination/related computed on show
      if (key === "competitive") renderAnCompetitive(_anLastParams);   // lazy: source-competitive on show
      if (key === "papers" && typeof renderAnPapers === "function") renderAnPapers(_anLastParams);   // lazy: medical papers on show
    }
    // The OVERVIEW screen (THEME-3): an honest headline tile per lens (counts only, no
    // synthesis), each deep-linking to its subtab. Bounded summary fetches; degrades
    // gracefully (shows whatever resolves). The card's EXACT corpus is the scope (Q1).
    let _anOverviewKey = null;
    async function renderAnOverview(p) {
      const host = $("an-overview"); if (!host || !p) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const key = p.toString();
      if (_anOverviewKey === key && host.dataset.done === "1") return;  // already shown for this set
      _anOverviewKey = key; host.dataset.done = "";
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // row 361: follows a language switch until the result is drawn over it
      // Honest slow-load notice (field test 2026-06-24, remark 8: a keyword's analysis
      // hung on a bare "Loading…" at 60K). After a few seconds we say it's a large-corpus
      // aggregation and how to speed it up (narrow the window) — never a fake spinner and
      // never a hard abort that would discard the in-flight result.
      const slow = setTimeout(() => {
        if (host.dataset.done !== "1") {
          ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))} `
            + `<span class="bp-detail">${esc(t("still computing over your full corpus — narrow the time window to speed this up"))}</span></div>`);
        }
      }, 6000);
      const qs = p.toString();
      const grab = (path) => api(path + "?" + qs).then(d => d).catch(() => null);
      const [kw, www, src, sent] = await Promise.all([
        grab("/api/insights/corpus-keywords"), grab("/api/insights/corpus-www"),
        grab("/api/insights/corpus-sources"), grab("/api/insights/corpus-sentiment"),
      ]);
      clearTimeout(slow);
      // A newer Overview (another corpus) owns the panel; this reply is dropped.
      if (_anOverviewKey !== key) return;
      _anOverviewLast = { key, kw, www, src, sent };
      host.innerHTML = _anOverviewHtml(_anOverviewLast);
      host.dataset.done = "1";
    }
    // The payloads the Overview was last drawn from, kept beside its own cache key so a
    // LANGUAGE SWITCH redraws its tiles with no request (the 2026-09-27 re-walk, N-4): a
    // tile's sub-line and its "Open" are t() text composed here, beyond the i18n walker.
    let _anOverviewLast = null;
    function _anOverviewHtml(o) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const { kw, www, src, sent } = o;
      const topKw = kw && kw.terms && kw.terms.length ? kw.terms[0] : null;
      const topPlace = ((www && www.where && www.where.places) || [])[0];   // as _anWwwHtml reads them (row 1486, A13a-19)
      const topWho = ((www && www.who && www.who.entities) || [])[0];
      const topSrc = src && src.sources && src.sources.length ? src.sources[0] : null;
      const tone = sent && (sent.summary || sent.mean != null) ? sent : null;
      const tile = (lens, headline, sub) =>
        `<button class="an-ov-tile" data-on-click="anSelectLens(${esc(JSON.stringify(lens))})">`
        + `<div class="an-ov-h">${esc(headline)}</div>`
        + (sub ? `<div class="an-ov-s muted">${esc(sub)}</div>` : "")
        + `<div class="an-ov-go muted">${esc(t("Open"))} →</div></button>`;
      const tiles = [];
      tiles.push(tile("keywords", t("Keywords"), topKw ? `${topKw.term} · ${kw.terms.length}+ ${t("Keywords").toLowerCase()}` : t("No keywords yet")));
      tiles.push(tile("www", t("When/Where/Who"), [topPlace ? (topPlace.place_name || topPlace.name) : null,
        topWho ? ((topWho.translation_tier === "verified" && topWho.translation) || topWho.name) : null].filter(Boolean).join(" · ") || t("Nothing extracted yet")));
      tiles.push(tile("sources", t("Sources"), topSrc ? `${topSrc.name || topSrc.domain}` : t("No sources yet")));
      tiles.push(tile("sentiment", t("Sentiment"), tone ? (tone.summary || "") : t("English-only (VADER) — see the tab")));
      tiles.push(tile("trend", t("Trend"), t("How coverage moved over time")));
      tiles.push(tile("mindmap", t("Mindmap"), t("Keyword associations")));
      tiles.push(tile("links", t("Links"), t("Shared outbound origins")));
      tiles.push(tile("related", t("Related"), t("Near-duplicate clusters")));
      tiles.push(tile("articles", t("Articles"), t("The matched articles")));
      return `<div class="hint" style="margin-bottom:8px">${esc(t("A headline from each lens. Open any to dig in."))}</div>`
        + `<div class="an-ov-grid">${tiles.join("")}</div>`;
    }

    // --- Commodity price × coverage overlay (Markets item, Group G) --------- //
    // Shown ONLY when the analysis window was seeded by a commodity click (the
    // card title ⊞ / Analyse ↗ pass {commodity:{symbol,name,unit}}). The Price
    // subtab overlays the commodity PRICE curve with the corpus COVERAGE (article
    // volume) timeline on a SHARED time axis — "what and when to deduce why and
    // how". The non-causation principle still governs the design; the repeated
    // on-graph "never causation" caveat was removed (maintainer 2026-06-17).
    // Reuses existing endpoints (no new backend).
    function _toggleAnPrice() {
      const on = !!(_anCommodity && _anCommodity.symbol);
      const btn = $("an-price-tab");
      if (btn) btn.style.display = on ? "" : "none";
      if (on) { renderAnPrice(); return; }
      // Hidden now: if the Price tab was the active one, fall back to Keywords.
      const panel = $("an-price");
      if (panel) {
        if (panel.style.display !== "none" && _anSubtabs) _anSubtabs.select("keywords");
        panel.innerHTML = "";
      }
    }
    async function renderAnPrice(now) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const el = $("an-price"); if (!el || !_anCommodity) return;
      const c = _anCommodity;
      ooLiveHtml(el, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // row 361: follows a language switch until the result is drawn over it
      const term = anQuery() || c.name || c.symbol;
      // Row 394: a newer analysis run, or another commodity, owns the panel by the time an
      // old answer (or its failure) lands; it is dropped rather than drawn over them.
      const run = _anRunSeq, stale = () => run !== _anRunSeq || _anCommodity !== c;
      try {
        // Price (the commodity's own series) + corpus coverage (this term's article
        // volume over time). Either may be absent — degrade loudly, never fake.
        const [pd, td] = await Promise.all([
          api(`/api/commodities/${encodeURIComponent(c.symbol)}/prices`).catch(() => null),
          api(kwP(`/api/insights/trend?bucket=week&term=${encodeURIComponent(term)}${_anSetSuffix(_anLastParams)}`)).catch((e) => { if (e && e.notRead) throw e; return null; })  /* row 546: not read is passed on */,
        ]);
        if (stale()) return;
        const prices = (pd && pd.prices) || [];
        const vol = (td && td.resolved) ? ooTrendPoints(td).map((p) => ({ date: p.t, count: p.v, part: p.part })) : [];
        const scope = td ? { scope: td.scope, set_size: td.set_size } : null;
        const unit = c.unit || (prices[0] ? `${prices[0].currency}/${prices[0].unit}` : "");
        _anPriceLast = {symbol: c.symbol, name: c.name || c.symbol, prices, vol, unit,
                        total: td ? td.total : null, scope, part: (td && td.part_counted) || []};
        _anPriceHtml(el, _anPriceLast);
      } catch (e) {
        if (stale()) return; _anPriceLast = null;
        if (e && e.notRead && ooKwNotRead(el, e, () => renderAnPrice(true))) return;
        el.innerHTML = `<div class="note err">${esc(e.message)}</div>`;
      }
    }
    // The last price overlay drawn, so a LANGUAGE SWITCH can redraw it with no request:
    // its axis label ("Price USD/kg") is text drawn INTO the SVG from t(), which the i18n
    // walker cannot reach, and it stayed "Price" in fr/ar/zh until the panel was reopened
    // (the 2026-09-26 click-through, U9).
    let _anPriceLast = null;
    function _anPriceHtml(el, d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const head = `<div class="hint"><b>${esc(t("Price × coverage"))}</b> — ${esc(d.name)}</div>`;
      // MENTIONS, not articles: `total` is the trend endpoint's sum of mention counts,
      // the same figure the Trend tab mislabelled (the 2026-09-27 re-walk, N-3).
      const note = d.vol.length
        ? `<div class="hint muted" style="font-size:11px;margin-top:4px">${ooLabelHtml(esc(t("Mentions")), esc(fmtNum(d.total, 0)))} · ${d.vol.length}×</div>`
          + `<div class="hint an-trend-scope">${esc(_anTrendScopeText(d.scope))}</div>` + ooPartCountedLine(d.part)
        : `<div class="muted" style="font-size:12px;margin:6px 0">${esc(t("No corpus coverage to overlay yet."))}</div>`;
      el.innerHTML = head + commodityOverlaySvg(d.prices, d.vol, d.unit) + note;
    }
    // Registered in app-boot's ONE `oo:langchange` listener. Only while the panel still
    // shows the commodity it was drawn for; never fetches.
    function _anRepaintPrice() {
      const el = $("an-price");
      if (!el || !_anPriceLast || !_anCommodity || _anCommodity.symbol !== _anPriceLast.symbol) return;
      if (!el.querySelector("svg")) return;
      _anPriceHtml(el, _anPriceLast);
    }
    // A self-contained, deterministic dual-axis SVG (does NOT touch ooChart). The
    // PRICE reads its OWN left axis (line + real sample dots so the true n is
    // honest), the COVERAGE its OWN right axis (bars, 0-based) — each on its own
    // LABELLED scale, so magnitudes are never conflated (no fabricated shared
    // baseline). Shared time X so spikes line up. Empty/sparse degrade honestly.
    function commodityOverlaySvg(prices, vol, priceUnit) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const P = (prices || []).map(p => ({t: Date.parse(p.observed_on), v: +p.price}))
        .filter(p => isFinite(p.t) && isFinite(p.v)).sort((a, b) => a.t - b.t);
      const V = (vol || []).map(p => ({t: _trendBucketMs(p.date), v: +p.count, part: !!p.part}))  /* row 1475: a week key ("2026-W52") is no date to Date.parse */
        .filter(p => isFinite(p.t) && isFinite(p.v)).sort((a, b) => a.t - b.t);
      if (!P.length && !V.length) return `<div class="muted">${esc(t9("no data points yet"))}</div>`;
      const W = 660, H = 230, padL = 54, padR = 50, padT = 16, padB = 28;
      const allT = P.concat(V).map(p => p.t);
      const tMin = Math.min(...allT), tMax = Math.max(...allT), tSpan = (tMax - tMin) || 1;
      const X = ms => padL + (W - padL - padR) * (ms - tMin) / tSpan;
      const pv = P.map(p => p.v);
      const pMin = P.length ? Math.min(...pv) : 0, pMax = P.length ? Math.max(...pv) : 1;
      const pSpan = (pMax - pMin) || 1;
      const vMax = V.length ? Math.max(...V.map(p => p.v), 1) : 1;
      const Yp = v => padT + (H - padT - padB) * (1 - (v - pMin) / pSpan);
      const Yv = v => padT + (H - padT - padB) * (1 - v / vMax);
      const baseY = H - padB;
      const fmt = (typeof fmtNum === "function") ? fmtNum : (x => String(x));
      // Coverage bars (RIGHT axis) drawn first so the price line sits on top.
      const slot = (W - padL - padR) / Math.max(V.length, 1);
      const bw = Math.max(2, Math.min(slot * 0.6, 16));
      const bars = V.map(p => {
        const cx = X(p.t), by = Yv(p.v), x0 = Math.max(padL, cx - bw / 2);
        return `<rect x="${x0.toFixed(1)}" y="${by.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(0, baseY - by).toFixed(1)}" fill="var(--muted)" fill-opacity="${p.part ? "0.12" : "0.30"}"></rect>`;
      }).join("");
      // Price series (LEFT axis). RC08.6 / register L5 (2026-09-15) brings this
      // renderer under the SAME sparse rule the rest of the app already uses:
      // `_SPARSE_BAR_MAX` (app-markets.js, shared) -- under 10 real points a BAR
      // graph, at 10 or more the full-resolution line. It used to draw a polyline
      // from TWO points, which is the curve-faked-through-a-handful-of-points that
      // invariant #16 forbids. The invariant is unchanged; only this renderer was
      // still outside it.
      //
      // Price is a LEVEL series, so the bars anchor to the window MIN that the left
      // axis already LABELS -- never a fabricated zero, which for a price would
      // exaggerate every difference. A 2px cap marks each bar's true value so a
      // point sitting flush on the min, an all-equal window, or a single point
      // stays VISIBLE rather than drawing as a zero-height bar.
      //
      // The coverage bars beside them are on the RIGHT axis, drawn first, muted and
      // wider; these are accent-coloured and narrower, so a reader cannot take the
      // pair for one stacked total (the misreading the toolkit's own grouped-bar
      // note records).
      const priceBars = P.length < _SPARSE_BAR_MAX;
      const pslot = (W - padL - padR) / Math.max(P.length, 1);
      const pbw = Math.max(2, Math.min(pslot * 0.35, 9));
      const line = (!priceBars && P.length >= 2)
        ? `<polyline fill="none" stroke="var(--accent)" stroke-width="1.6" points="${P.map(p => `${X(p.t).toFixed(1)},${Yp(p.v).toFixed(1)}`).join(" ")}"></polyline>` : "";
      const pbarsSvg = priceBars ? P.map(p => {
        const cx = X(p.t), py = Yp(p.v), x0 = Math.max(padL, cx - pbw / 2);
        return `<rect x="${x0.toFixed(1)}" y="${py.toFixed(1)}" width="${pbw.toFixed(1)}" height="${Math.max(0, baseY - py).toFixed(1)}" fill="var(--accent)" fill-opacity="0.55"></rect>`
          + `<rect x="${x0.toFixed(1)}" y="${(py - 1).toFixed(1)}" width="${pbw.toFixed(1)}" height="2" fill="var(--accent)"></rect>`;
      }).join("") : "";
      // In LINE mode the dots keep the true n honest; in BAR mode each bar IS a
      // sample, so a dot on top of its own cap would claim nothing extra.
      const dots = priceBars ? "" : P.map(p => `<circle cx="${X(p.t).toFixed(1)}" cy="${Yp(p.v).toFixed(1)}" r="1.5" fill="var(--accent)"></circle>`).join("");
      const leftAxis = P.length ? [pMin, pMin + pSpan / 2, pMax].map(v =>
        `<text x="${(padL - 5).toFixed(1)}" y="${(Yp(v) + 3).toFixed(1)}" text-anchor="end" font-size="8.5" fill="var(--accent)">${fmt(v)}</text>`).join("") : "";
      const rightAxis = V.length ? [0, vMax].map(v =>
        `<text x="${(W - padR + 5).toFixed(1)}" y="${(Yv(v) + 3).toFixed(1)}" text-anchor="start" font-size="8.5" fill="var(--muted)">${fmt(v)}</text>`).join("") : "";
      const dts = [tMin, (tMin + tMax) / 2, tMax].map((ms, i) =>
        `<text x="${X(ms).toFixed(1)}" y="${(H - 6).toFixed(1)}" text-anchor="${i === 0 ? "start" : i === 2 ? "end" : "middle"}" font-size="8.5" fill="var(--muted)">${new Date(ms).toISOString().slice(0, 7)}</text>`).join("");
      // THE PLOT IS DRAWN LEFT TO RIGHT IN EVERY LANGUAGE (the 2026-09-27 re-walk, U-6).
      // Its time axis runs left to right, so the svg is `direction:ltr`: an svg inherits
      // the page's direction, and under Arabic's rtl every `text-anchor` above flipped
      // its meaning -- "end" became the text's LEFT edge, so the price ticks grew
      // rightward over the first bar. The two axis TITLES are words, so each keeps the
      // reader's own direction and takes the mirrored anchor, which puts it in the same
      // place it sits in English while an Arabic title still reads right to left.
      const rtl = typeof document !== "undefined" && document.documentElement
        && document.documentElement.dir === "rtl";
      const words = rtl ? ' direction="rtl"' : "";
      const tf9 = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const aria = tf9("Price × coverage: {prices} price points, {coverage} coverage points",
        {prices: P.length, coverage: V.length});
      // The coverage bars are the trend endpoint's MENTION counts, so their axis says so
      // (the 2026-09-27 re-walk, N-3: "Articles" here was the same wrong unit).
      return `<svg viewBox="0 0 ${W} ${H}" width="100%" style="direction:ltr;max-width:${W}px;background:var(--panel2);border:1px solid var(--border);border-radius:8px" role="img" aria-label="${esc(aria)}">`
        + (P.length ? `<text x="${padL}" y="11"${words} text-anchor="${rtl ? "end" : "start"}" font-size="8.5" fill="var(--accent)">${esc(t9("Price"))} ${esc(priceUnit || "")}</text>` : "")
        + (V.length ? `<text x="${W - padR}" y="11"${words} text-anchor="${rtl ? "start" : "end"}" font-size="8.5" fill="var(--muted)">${esc(t9("Mentions"))}</text>` : "")
        + bars + pbarsSvg + line + dots + leftAxis + rightAxis + dts + `</svg>`;
    }

    // --- Combined time-aligned TREND overlay (Analysis window; maintainer-ruled
    // 2026-06-17). ONE chart for a keyword + its related keywords/tags (all MENTION
    // counts = a shared unit, so an honest shared axis), with an INDEXED mode (each
    // series rebased to 100 at the window start) that ALSO overlays commodity PRICE
    // series of a DIFFERENT unit WITHOUT conflating magnitudes — plus the precise
    // dual-axis price×coverage panel. The shared axis is TIME. Counts only / no
    // score; the design respects co-occurrence ≠ causation, but the on-graph caveat
    // text was removed (maintainer 2026-06-17). Lazy: rendered on tab-show, cached.
    const _anTrend = { key: null, term: null, counts: [], suggested: [], picked: {}, mode: "counts",
                       byLang: null, concept: null, articles: null, autoIndexed: false };
    function commoditiesForTerm(term, related) {
      // Reverse of the COMMODITY_QUERY seed: suggest a commodity when its family
      // word appears in the analyzed term or its related terms (e.g. a "Middle East"
      // corpus whose associations include "oil" -> WTI/BRENT). Deterministic
      // whole-word match; never fabricates a link.
      const hay = (" " + (term || "") + " " + (related || []).join(" ") + " ").toLowerCase();
      const out = [];
      for (const sym of Object.keys(COMMODITY_QUERY)) {
        const words = COMMODITY_QUERY[sym].toLowerCase().split(/\s+/).filter(w => w.length > 2);
        if (words.some(w => hay.includes(" " + w) || hay.includes(w + " "))) out.push(sym);
      }
      return out.slice(0, 8);
    }
    // The Trend tab builds its URLs from a TERM, not from the params object, so the lens
    // `loadAnalysis` applied does not travel with them on its own. This lifts it back off
    // those params as a suffix. Without it the Trend tab charts the literal term while
    // the Articles list beside it counts the concept -- the exact disagreement Q501
    // exists to remove, one tab further along than the one that was fixed first.
    function _anLensSuffix(p) {
      if (!p || !p.get) return "";
      const out = new URLSearchParams();
      ["expand", "literal_cap", "ui_lang"].forEach((k) => {
        const v = p.get(k); if (v != null) out.set(k, v);
      });
      // A pin is `term:ring_id`, so one aimed at the typed term simply does not apply to
      // a related keyword -- the server reports it rather than silently widening.
      (p.getAll ? p.getAll("sense") : []).forEach((v) => out.append("sense", v));
      const qs = out.toString();
      return qs ? "&" + qs : "";
    }
    // Row 1475: the analysed set itself, for the trend endpoint: the search, its filters and its lens (or the exact ids),
    // so the chart counts the articles the other tabs describe and the dates the reader chose. An order chooses nothing.
    function _anSetSuffix(p) {
      const out = new URLSearchParams(p || "");
      ["sort_by", "sort_dir"].forEach((k) => out.delete(k));
      const qs = out.toString();
      return qs ? "&" + qs : "";
    }
    // What the figures were counted over, said beside the chart: the set, or the whole library when the set was too large.
    function _anTrendScopeText(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) => s2.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      if (d && d.scope === "library") return t("This analysis could not be charted on its own articles (too many, or too slow to list): the chart counts the whole library, over all dates.");
      return d && d.scope === "set" ? tf("Counted only in the articles analysed here ({n}).", {n: fmtNum(d.set_size, 0)}) : "";
    }
    async function renderAnTrend(p, now) {
      const kwP = (p) => (now ? ooReadNowPath(p) : p);  // row 546: the not-read button's one read
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("an-trend"); if (!host) return;
      const term = (p && p.get && p.get("query")) || anQuery() || "";
      const lens = _anLensSuffix(p), set = _anSetSuffix(p);
      // Cached on the term AND THE SET (its lens included). Keyed on the term alone, a reader who narrowed
      // to the words they typed would be handed the widened chart straight from the
      // cache -- which reads as the toggle being broken rather than as a stale cache.
      const key = term + "\u0000" + set;
      if (_anTrend.key === key && _anTrend.counts.length) { drawAnTrend(); return; }
      if (!term) { ooLiveHtml(host, () => `<div class="muted">${esc(t("Open the analysis from a keyword or a search to see its combined trend."))}</div>`); return; }
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // row 361: follows a language switch until the result is drawn over it
      _anTrend.key = key; _anTrend.term = term; _anTrend.counts = []; _anTrend.suggested = []; _anTrend.picked = {}; _anTrend.mode = "counts"; _anTrend.autoIndexed = false;
      try {
        const [main, assoc] = await Promise.all([
          api(kwP("/api/insights/trend?bucket=week&term=" + encodeURIComponent(term) + set)).catch((e) => { if (e && e.notRead) throw e; return null; }),
          api(kwP("/api/insights/associations?term=" + encodeURIComponent(term) + "&limit=8" + lens)).catch((e) => { if (e && e.notRead) throw e; return null; }),
        ]);
        if (_anTrend.key !== key) return;   // row 394: a newer term or lens owns the chart
        const series = [];
        // THE UNIT IS MENTIONS (the 2026-09-27 re-walk, N-3, P1). Every point's `count`
        // is SUM(KeywordMention.count) -- `_mention_series` and the single-keyword path
        // in queries.py -- so a word used three times in one article adds three. Labelled
        // "articles", the hover said "22 articles" for a week holding 7, beside the
        // Insights hover reading "22 mentions · 7 articles" for the same term, and the
        // By-language view of the SAME sums already said "mentions".
        // The unit is kept as its KEY and translated where the chart is drawn: put in as
        // t() text here it froze in the fetch language, so after a live switch the legend,
        // the hover and the data table still said "mentions" under a Chinese caption.
        if (main && main.resolved && (main.points || []).length)
          series.push({ label: term, labelIsData: true, unitKey: "mentions", color: "var(--accent)", undated: main.undated, part: main.part_counted, points: ooTrendPoints(main) });
        // Related keywords are corpora too: overlay each one's own coverage series.
        const rel = ((assoc && assoc.nodes) || []).map(n => n.label || n.id)
          .filter(x => x && x.toLowerCase() !== term.toLowerCase()).slice(0, 4);
        const palette = ["var(--ok)", "var(--warn)", "#6ea8fe", "#c084fc"];
        // A set that could not be listed for the term is not asked for again: every line then counts the library.
        const relSet = main && main.scope === "library" ? lens : set;
        const relTrends = await Promise.all(rel.map(rt =>
          api(kwP("/api/insights/trend?bucket=week&term=" + encodeURIComponent(rt) + relSet)).catch((e) => { if (e && e.notRead) throw e; return null; })));
        if (_anTrend.key !== key) return;
        relTrends.forEach((rd, i) => {
          // A line counted over something else than the term's own (its set could not be listed this time) is not drawn.
          if (rd && rd.resolved && (rd.points || []).length && main && rd.scope === (main.scope === "library" ? undefined : main.scope))
            series.push({ label: rel[i], labelIsData: true, unitKey: "mentions", color: palette[i % palette.length], undated: rd.undated, part: rd.part_counted, points: ooTrendPoints(rd) });
        });
        _anTrend.counts = series;
        // Q502/Q417: the per-language halves the aggregate already publishes. Captured
        // rather than re-fetched -- the stacked view and the hover must describe the
        // SAME resolution as the line above them, and a second call under a different
        // lens is how two views of one term come to disagree.
        _anTrend.byLang = (main && main.by_language) || null;
        _anTrend.scope = main ? { scope: main.scope, set_size: main.set_size } : null;
        _anTrend.concept = (main && main.concept) || null;
        _anTrend.articles = (main && main.articles != null) ? main.articles : null;
        _anTrend.suggested = commoditiesForTerm(term, rel);
        if (_anCommodity && _anCommodity.symbol && _anTrend.suggested.indexOf(_anCommodity.symbol) < 0)
          _anTrend.suggested.unshift(_anCommodity.symbol);
      } catch (e) {
        if (_anTrend.key !== key) return;
        if (e && e.notRead) {
          // Row 546 (R879): no chart from the lines that did arrive (that would be partial figures); not cached.
          _anTrend.key = ""; _anTrend.counts = [];
          ooNotReadPaint(host, e.rebuilding, () => renderAnTrend(p, true));
          return;
        }
        host.innerHTML = `<div class="note err">${esc(e.message)}</div>`; return;
      }
      drawAnTrend();
    }

    // Row 459 (R853): under the trend chart, one line per drawn keyword whose articles include some with no
    // date of their own (drawn at their collection date), the keyword named, the method on hover.
    function _anTrendUndated(chart, counts) {
      if (!chart) return;
      const lines = (counts || []).map((s) => {
        const text = ooUndatedText(s.undated);
        return text ? `<div class="hint undated-line" title="${esc(ooUndatedMethod(s.undated))}">${esc(s.label)}: ${esc(text)}</div>` : "";
      }).join("");
      const scope = _anTrendScopeText(_anTrend.scope);
      const above = (scope ? `<div class="hint an-trend-scope">${esc(scope)}</div>` : "")
        + ooPartCountedLine((counts || []).flatMap((s) => s.part || []));
      if (above + lines) chart.insertAdjacentHTML("afterend", above + lines);
    }
    function anTrendSetMode(m) { _anTrend.mode = m; _anTrend.autoIndexed = false; drawAnTrend(); }
    async function anTrendPick(sym) {
      if (!sym) return;
      if (_anTrend.picked[sym]) {
        delete _anTrend.picked[sym];
        // The switch to Indexed was OURS (a price needed the axis): with the last priced
        // overlay gone the chart goes back to the Counts the reader left, rather than
        // staying Indexed with nothing overlaid and a note explaining a switch that has
        // no reason left. A mode the reader chose is never touched (autoIndexed is false).
        if (_anTrend.autoIndexed && !Object.keys(_anTrend.picked).some(k => ((_anTrend.picked[k] || {}).prices || []).length)) {
          _anTrend.mode = "counts"; _anTrend.autoIndexed = false;
        }
        drawAnTrend();
        return;
      }
      try {
        const pd = await api("/api/commodities/" + encodeURIComponent(sym) + "/prices").catch(() => null);
        const prices = (pd && pd.prices) || [];
        _anTrend.picked[sym] = { prices, unit: prices[0] ? (prices[0].currency + "/" + prices[0].unit) : "" };
      } catch (e) { _anTrend.picked[sym] = { prices: [], unit: "" }; }
      // A price cannot share the counts axis, so a commodity that HAS prices switches the
      // chart to Indexed -- and says so, beside the chart, because a reader who screenshots
      // it would otherwise quote an axis that changed under them. A commodity with no
      // stored prices overlays nothing, so it changes nothing: the chart stays in Counts
      // and the note next to it says why (the journalist walk, 2026-09-30, WTI).
      if (_anTrend.mode === "counts" && (_anTrend.picked[sym].prices || []).length) {
        _anTrend.mode = "indexed"; _anTrend.autoIndexed = true;
      }
      drawAnTrend();
    }
    // A control row's leading label ("View:", "Show:", "source:") in the READER's own
    // separator: the ONE keyed '{prefix}: {text}' frame with nothing after it, so fr reads
    // "Affichage :" and zh "视图：" (the 2026-09-27 re-walk, N-5, where every one of these
    // welded an English ": " after its t() label). No wrap inside the label itself.
    function _anCtlLabel(label, size) {
      return `<span class="muted" style="font-size:${size || "11px"};white-space:nowrap">`
        + `${esc(ooLabelText(label, "").trim())}</span>`;
    }
    function drawAnTrend() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
        String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      const host = $("an-trend"); if (!host) return;
      const counts = _anTrend.counts || [];
      if (!counts.length) { host.innerHTML = `<div class="muted">${esc(t("No coverage to chart for this term yet."))}</div>`; return; }
      const picks = Object.keys(_anTrend.picked);
      const indexed = _anTrend.mode === "indexed";
      // Counts always; commodity PRICE series only in indexed mode (different unit).
      // Each count series' unit is translated HERE, from the key it was kept under, so a
      // redraw after a language switch names it in the new language (N-4).
      const list = counts.map((s) => (s.unitKey ? Object.assign({}, s, { unit: t(s.unitKey) }) : s));
      if (indexed) for (const sym of picks) {
        const c = _anTrend.picked[sym];
        const pts = (c.prices || []).map(p => ({ t: p.observed_on, v: +p.price })).filter(p => isFinite(p.v));
        if (pts.length) list.push({ label: sym, unit: c.unit || t("price"), color: "var(--err)", points: pts });
      }
      const seg = (m, lbl) => `<button class="ghost tiny${_anTrend.mode === m ? " on" : ""}" data-on-click="anTrendSetMode('${m}')">${esc(lbl)}</button>`;
      // Q502's view, offered only when the concept is actually carried in more than one
      // language: a one-band stack is an area chart wearing a stack's clothes and asks
      // the reader to look for parts that are not there.
      const langKeys = Object.keys(_anTrend.byLang || {}).filter(
        (k) => ((_anTrend.byLang[k] || {}).points || []).length);
      const byLangOffered = langKeys.length > 1;
      // A MODE THE VIEW NO LONGER OFFERS FALLS BACK, rather than leaving the row with no
      // button lit beside a chart drawn in a mode the reader cannot see named. The mode
      // is reset per analysis run, so this only bites when the same corpus comes back
      // carrying one language -- but a control row that lights nothing reads as broken.
      if (_anTrend.mode === "bylang" && !byLangOffered) _anTrend.mode = "counts";
      const modeRow = `<div class="row" style="gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:6px">`
        + _anCtlLabel(t("View")) + seg("counts", t("Counts")) + seg("indexed", t("Indexed"))
        + (byLangOffered ? seg("bylang", t("By language")) : "") + `</div>`;
      const chip = (sym) => `<button class="chip${_anTrend.picked[sym] ? " on" : ""}" data-on-click="anTrendPick(${esc(JSON.stringify(sym))})"`
        + `${_anTrend.picked[sym] ? ' style="border-color:var(--accent)"' : ''}>${esc(sym)}</button>`;
      // A commodity chosen from the drop-down leaves the drop-down at "more…" (it is an
      // adder), so it needs a lit chip of its own: that chip IS the statement of what is
      // overlaid, and clicking it takes the overlay off again.
      const chipSyms = _anTrend.suggested.concat(picks.filter((x) => _anTrend.suggested.indexOf(x) < 0));
      const suggRow = `<div class="row" style="gap:5px;align-items:center;flex-wrap:wrap;margin-bottom:6px">`
        + _anCtlLabel(t("Overlay a commodity"))
        + chipSyms.map(chip).join(" ")
        + ` <select data-on-change="anTrendPick(this.value);ooClearValue(this)" style="width:auto;font-size:12px">`
        + `<option value="">${esc(t("more…"))}</option>`
        + Object.keys(COMMODITY_QUERY).map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join("")
        + `</select></div>`;
      const caveat = indexed
        ? t("Indexed to 100 at the window start — relative movement, not absolute levels. Hover shows the real value.")
        : t("Mention counts on a shared time axis.");
      // Row 1475: such a line does not start at 100 (ooChart's _indexBase), which the caption above would otherwise say.
      const baseNote = indexed && (counts || []).some((s) => (s.points || []).length && s.points[0].part && s.points.some((p) => p.v && !p.part))
        ? `<p class="hint muted" style="margin:4px 0 0">${esc(t("A partly counted first week is not taken as 100: the first whole week is."))}</p>` : "";
      if (_anTrend.mode === "bylang" && byLangOffered) return _drawAnTrendByLang(host, modeRow, langKeys);
      const hasPrices = (sym) => ((_anTrend.picked[sym] || {}).prices || []).length > 0;
      const priced = picks.filter(hasPrices);
      const noNotes = picks.filter((x) => !hasPrices(x)).map((sym) =>
        `<p class="card-caveat" style="margin-top:6px">${esc(tf("{symbol}: no price rows stored yet, so there is nothing to overlay.", {symbol: sym}))}</p>`).join("");
      const autoNote = (_anTrend.autoIndexed && indexed && priced.length)
        ? `<p class="hint muted" style="margin:4px 0 0">${esc(t("Switched to Indexed so the commodity price can share the axis with the counts. Choose Counts to go back."))}</p>` : "";
      host.innerHTML = modeRow + suggRow + `<div id="an-trend-chart"></div>` + noNotes
        + `<p class="card-caveat" style="margin-top:6px">${esc(caveat)}</p>` + baseNote + autoNote
        + (_anTrend.mode === "counts" && priced.length ? `<p class="hint muted" style="margin:4px 0 0">${esc(t("Switch to Indexed to overlay commodity prices honestly (different units)."))}</p>` : "")
        + `<div id="an-trend-dual" style="margin-top:10px"></div>`;
      ooChart($("an-trend-chart"), list, { height: 240, indexed: indexed, zeroBase: !indexed });
      _anTrendUndated($("an-trend-chart"), counts);
      // Precise dual-axis (2 series): the first picked commodity's price × this
      // term's coverage, each on its OWN real-unit scale (the shipped overlay).
      const dual = $("an-trend-dual");
      // The first picked commodity that HAS prices: a dual axis headed by a commodity with
      // none claims a comparison it cannot draw (its "no data points yet" is the note above).
      if (priced.length && counts.length) {
        const c = _anTrend.picked[priced[0]];
        const cov = (counts[0].points || []).map(p => ({ date: p.t, count: p.v, part: p.part }));
        dual.innerHTML = `<div class="hint"><b>${esc(t("Dual-axis"))}</b> — ${esc(priced[0])} · ${esc(t("Price × coverage"))} `
          + `<span class="muted">${esc(t("each on its own real-unit scale"))}</span></div>` + commodityOverlaySvg(c.prices, cov, c.unit);
      } else dual.innerHTML = "";
    }

    // Q502 = a — "stacked per language with a legend", through the ONE chart toolkit
    // (invariant #16), and the sentence that keeps the stack honest.
    //
    // A STACK ASSERTS PART-TO-WHOLE, AND THESE PARTS DO NOT SUM TO THIS WHOLE. An
    // article carrying two languages' forms of the concept is counted in BOTH bands and
    // ONCE in the article total, so the stack's height is a sum of per-language mention
    // counts and NOT the distinct article count. Drawn without saying so, the picture
    // makes a claim the data cannot support -- so the distinct total is printed beside
    // it, labelled, and the caveat names the overlap rather than leaving a reader to
    // discover it by adding the bands up.
    //
    // The "absent bucket = zero" declaration `stacked` requires is TRUE here and is why
    // this caller may pass it: these are mention counts over a complete weekly grid, so
    // a week a language does not appear in is a week it was not mentioned. A published
    // NULL would be different, and `_stackSeries` refuses that case outright.
    function _drawAnTrendByLang(host, modeRow, langKeys) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
        String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      const ordered = langKeys.slice().sort((a, b) => {
        const na = ((_anTrend.byLang[a] || {}).articles) || 0;
        const nb = ((_anTrend.byLang[b] || {}).articles) || 0;
        return nb - na || String(a).localeCompare(String(b));
      });
      const series = ordered.map((lg) => ({
        label: ooLangCode(lg),
        unit: t("mentions"),
        points: (((_anTrend.byLang[lg] || {}).points) || [])
          .map((pt) => ({ t: pt.date, v: pt.count })),
      }));
      const totals = ordered.map((lg) =>
        `${ooLangCell(lg)} ${esc(String(((_anTrend.byLang[lg] || {}).articles) || 0))}`).join(" · ");
      host.innerHTML = modeRow + `<div id="an-trend-chart"></div>`
        + `<div class="hint" style="margin-top:6px">${totals}`
        + (_anTrend.articles != null
            ? ` <span class="muted">· ${esc(tf("{n} articles in total, counted once each",
                { n: _anTrend.articles }))}</span>` : "")
        + `</div>`
        + `<p class="card-caveat" style="margin-top:6px">`
        // ONE LINE, however long: a concatenated literal is invisible to every instrument
        // that harvests translation calls by READING THE SOURCE -- the i18n report and
        // the guards that check a rendered string has twelve entries both see the pieces
        // and neither sees the sentence. The same blind spot cost a module-level constant
        // its translations earlier in this slice; splitting a caveat across `+` is that
        // trap with a different shape.
        //
        // AND THE INSTRUMENT DOES NOT STRIP COMMENTS: the first draft of this note quoted
        // the call shape it describes, and `--max-unkeyed-t-calls` harvested the quote as
        // a real call and demanded a key for the ellipsis inside it. A comment about a
        // source-reading guard is source the guard reads.
        + esc(t("Bands are mention counts per language and they overlap: an article carrying two languages' forms of the concept is counted in both, so the stack's height is not the article total beside it."))
        + `</p><div id="an-trend-refusal" class="hint muted"></div>`;
      ooChart($("an-trend-chart"), series, { height: 240, stacked: true, zeroBase: true });
      _anTrendUndated($("an-trend-chart"), (_anTrend.counts || []).slice(0, 1));
      // A REFUSAL IS REPORTED, never silently swallowed: without this the reader sees an
      // ordinary multi-line chart under a control labelled "By language" and has no way
      // to learn that the stack was declined or why.
      const host2 = $("an-trend-chart");
      const why = host2 && host2.dataset ? host2.dataset.stackRefusal : null;
      const box = $("an-trend-refusal");
      if (box && why) {
        // Each refusal is a KEYED sentence of its own rather than an interpolated code:
        // "gap" and "indexed" are reasons a reader has to be able to act on, and a raw
        // token in eleven locales is not one.
        const said = {
          gap: t("One of these series has a published gap, and a gap is not a zero."),
          indexed: t("Indexed values cannot be added, so they are not stacked."),
          log: t("Heights on a logarithmic axis do not add, so they are not stacked."),
          "one-series": t("Only one language is present, so there is nothing to stack."),
          empty: t("No points in this window."),
        }[why];
        box.textContent = t("These series could not be stacked, so they are drawn as lines.")
          + (said ? " " + said : "");
      } else if (box) {
        box.textContent = "";
      }
    }

    // --- Related & coordination (Analysis window; maintainer-ruled 2026-06-17):
    // make the coordination "scan" AMBIENT in analysis (not a manual tab) AND let the
    // user BRANCH related articles into a NEW corpus for associated research. Computed
    // automatically when the Related subtab opens (lazy, cached per corpus). Surfaces
    // near-identical clusters as "N near-identical copies across M sources = one voice"
    // — independence by DISTINCT SOURCES, structural only, NO score; the non-collusion +
    // absence-is-not-absence caveat is visible. Each cluster branches via
    // openAnalysisForIds (the exact-set spawn) = a fresh corpus = associated research.
    const _anRelated = { key: null };
    const _anCompetitive = { key: null };   // batch F item 4: Source-competitive ported into #an
    let _anRelatedClusters = [];
    let _anRelatedLinks = [];
    async function renderAnRelated(p) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("an-related"); if (!host) return;
      const key = (p && p.toString && p.toString()) || "";
      if (_anRelated.key === key && host.dataset.done === "1") return;   // cached on this corpus
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // row 361: follows a language switch until the result is drawn over it
      _anRelated.key = key; host.dataset.done = "";
      const qs = p ? p.toString() : "";
      try {
        // Two independence-honest "related" lenses over the corpus: near-identical
        // copies (text) AND shared outbound origins (citation). Both reuse existing
        // endpoints; each cluster/origin BRANCHES into a fresh corpus.
        const [cd, ld] = await Promise.all([
          api("/api/insights/corpus-coordination?" + qs).catch(() => null),
          api("/api/links/corpus?" + qs).catch(() => null),
        ]);
        // A NEWER RUN OWNS THE PANEL: `loadAnalysis` nulls the key, so a reply that comes
        // back after it is dropped rather than painted -- and kept -- over the new corpus.
        if (_anRelated.key !== key) return;
        _anRelatedClusters = (cd && cd.clusters) || [];
        _anRelatedLinks = (ld && ld.items) || [];
        _anPanelsLast.related = { cd, ld };
        host.innerHTML = _anRelatedHtml(cd, ld);
        host.dataset.done = "1";
      } catch (e) { if (_anRelated.key !== key) return; host.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
    }
    // The Related tab from its two payloads, so a LANGUAGE SWITCH redraws it with no
    // request (the 2026-09-27 re-walk, N-4): its counts, method line and caveats are t()
    // text composed here, which the i18n walker cannot reach. The row indices are the
    // payloads' own, so the branch buttons and a kept selection still point at the same rows.
    function _anRelatedHtml(cd, ld) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const clusters = (cd && cd.clusters) || [], links = (ld && ld.items) || [];
      // Both payloads count the same corpus, so either one says how many results were left out.
      let html = anNotCountedYetHtml(cd && typeof cd.not_counted_yet === "number" ? cd : ld) + `<div class="row" style="gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap">`
        + `<button class="secondary tiny" data-on-click="branchSelectedRelated()">${esc(t("Branch selected into a new corpus →"))}</button>`
        + ` <span id="an-rel-selcount" class="muted" style="font-size:11px"></span></div>`
        + `<div class="hint"><b>${clusters.length}</b> ${esc(t("Near-identical clusters"))}`
        // The method and the caveat below are fixed server sentences, keyed x12 (N-2).
        + ` <span class="muted">· ${esc((cd && cd.method) ? t(cd.method) : "")}</span></div>`;
      if (!clusters.length) {
        html += `<div class="muted" style="margin:6px 0 2px">`
          + `${esc(t("No near-identical clusters detected in this corpus — not proof there is no coordination, only that none was found at this threshold."))}</div>`;
      } else {
        html += clusters.map((c, i) => {
          const voice = c.single_source
            ? _tfn("{n} near-identical copies from one source = one voice", { n: c.size })
            : _tfn("{n} near-identical copies across {m} sources = effectively one voice", { n: c.size, m: c.distinct_sources });
          const ex = (c.members || []).map((m) =>
            `<li><a href="/api/articles/${m.id}/view" target="_blank" rel="noopener">${esc(m.title || t("(untitled)"))}</a>`
            + ` <span class="muted">· ${esc(m.source || "")}</span></li>`).join("");
          return `<div class="card" style="padding:10px;margin-top:8px">`
            + `<div class="row" style="justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">`
            + `<span style="display:flex;align-items:center;gap:6px"><input type="checkbox" class="an-rel-pick" data-kind="c" data-idx="${i}" data-on-change="anRelUpdateSel()" aria-label="${esc(t("Select for branching"))}"><b>${esc(voice)}</b></span>`
            + `<button class="secondary tiny" data-on-click="branchFromRelated(${i})" title="${esc(t("Open these articles as a new analysis corpus"))}">${esc(t("Branch into a new corpus →"))}</button></div>`
            + `<details style="margin-top:6px"><summary class="muted" style="cursor:pointer">${esc(t("Show all"))}</summary>`
            + `<ul style="margin:6px 0 0">${ex}</ul></details></div>`;
        }).join("") + `<p class="card-caveat" style="margin-top:8px">${esc((cd && cd.caveat) ? t(cd.caveat) : "")}</p>`;
      }
      // --- Shared origins: articles citing the SAME outbound page (one origin,
      // not independent confirmation — the anti-false-triangulation lens). ---
      html += `<div class="hint" style="margin-top:16px"><b>${links.length}</b> ${esc(t("Shared origins"))}`
        + ` <span class="muted">· ${esc(t("articles in this corpus citing the same outbound page"))}</span></div>`;
      if (!links.length) {
        html += `<div class="muted" style="margin:6px 0 2px">${esc(t("No outbound page is cited by 2+ articles in this corpus yet."))}</div>`;
      } else {
        html += links.map((it, i) => {
          const label = it.domain || it.link_text || it.normalized_url;
          return `<div class="card" style="padding:10px;margin-top:8px">`
            + `<div class="row" style="justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">`
            + `<span style="display:flex;align-items:center;gap:6px"><input type="checkbox" class="an-rel-pick" data-kind="o" data-idx="${i}" data-on-change="anRelUpdateSel()" aria-label="${esc(t("Select for branching"))}">`
            + `<span>${extLink(it.sample_url || it.normalized_url, esc(label), "", "")} `
            + `<span class="muted">· ${it.citations}× ${esc(t("cited"))}</span></span></span>`
            + `<button class="secondary tiny" data-on-click="branchFromOrigin(${i})" title="${esc(t("Open every article citing this origin as a new corpus"))}">${esc(t("Branch into a new corpus →"))}</button></div></div>`;
        }).join("")
          // The SAME /api/links/corpus sentence the Links tab draws, keyed x12 (N-2).
          + `<p class="card-caveat" style="margin-top:8px">${esc((ld && ld.caveat) ? t(ld.caveat) : t("Several articles citing the same page are not independent confirmation — one origin, several echoes."))}</p>`;
      }
      return html;
    }
    function branchFromRelated(i) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const c = _anRelatedClusters[i];
      if (!c || !c.article_ids || !c.article_ids.length) return;
      openAnalysisForIds(c.article_ids, t("Near-identical cluster") + " · " + c.size);
    }
    // Facet DRILL (P5.1b): narrow the current corpus to the articles that MENTION a
    // who/where/when value, then spawn a refined analysis window over them — the drill
    // that makes a facet co-equal with the text query. Re-uses anParams() so it intersects
    // whatever corpus is active (an exact id set OR the search + Advanced filters).
    async function branchByFacet(group, idx) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const it = _anFacets && _anFacets[group] && _anFacets[group][idx];
      if (!it) return;
      const p = anParams();
      p.set("facet", it.facet);
      p.set("value", it.value);
      try {
        const d = await api("/api/insights/corpus-facet-articles?" + p.toString());
        const ids = d.article_ids || [];
        if (!ids.length) {
          if (typeof toast === "function") toast(t("No articles mention this in the current corpus."));
          return;
        }
        // Row 1143 (R1077 (1)): the drill reads the articles the analysis read (the most relevant ones only when the corpus
        // passed that bound), so a count from a part of the matches is said as a lower bound, as the list says its own.
        openAnalysisForIds(ids, _anDrillLabel(it.label, ids.length, d));
      } catch (e) { if (typeof toast === "function") toast(e.message); }
    }
    // Branch every article that cites one shared outbound origin into a fresh corpus
    // (the "sources' sources" trail). Fetches the citing-article ids on click.
    async function branchFromOrigin(i) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const it = _anRelatedLinks[i]; if (!it) return;
      try {
        const d = await api("/api/links/articles-by-link?url=" + encodeURIComponent(it.normalized_url || it.sample_url));
        const ids = _anCitingIds(d);
        if (!ids.length) { if (typeof toast === "function") toast(t("No articles cite this origin.")); return; }
        openAnalysisForIds(ids, (it.domain || t("Shared origin")) + " · " + ids.length + _anCitingCut(d, ids.length));
      } catch (e) { if (typeof toast === "function") toast(e.message); }
    }
    // Row 404: every article citing an origin, not the 200 the list endpoint shows -- the
    // server's ``article_ids`` (newest first, up to the analysis window's 5000). An older
    // payload falls back to the listed articles.
    function _anCitingIds(d) {
      if (!d) return [];
      if (Array.isArray(d.article_ids)) return d.article_ids.slice();
      return (d.articles || []).map((a) => a.id);
    }
    function _anCitingCut(d, shown) {
      if (!d || d.ids_complete !== false || typeof d.count !== "number") return "";
      return " · " + _tfn("{shown} of {total} shown.", { shown: fmtNum(shown, 0), total: fmtNum(d.count, 0) });
    }
    // Multi-select branch: union the SELECTED clusters' + origins' article sets into
    // ONE fresh corpus (associated research over a hand-picked combination).
    function anRelUpdateSel() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const n = document.querySelectorAll("#an-related .an-rel-pick:checked").length;
      const el = $("an-rel-selcount");
      if (el) el.textContent = n ? _tfn("{n} selected", { n: n }) : "";
    }
    async function branchSelectedRelated() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const picks = Array.from(document.querySelectorAll("#an-related .an-rel-pick:checked"));
      if (!picks.length) { if (typeof toast === "function") toast(t("Select one or more rows to branch.")); return; }
      const ids = new Set();
      const originIdx = [];
      for (const cb of picks) {
        if (cb.dataset.kind === "c") {
          const c = _anRelatedClusters[+cb.dataset.idx];
          (c && c.article_ids || []).forEach((id) => ids.add(id));
        } else { originIdx.push(+cb.dataset.idx); }
      }
      try {
        const lists = await Promise.all(originIdx.map((i) => {
          const it = _anRelatedLinks[i];
          return it ? api("/api/links/articles-by-link?url=" + encodeURIComponent(it.normalized_url || it.sample_url)).catch(() => null) : null;
        }));
        for (const d of lists) _anCitingIds(d).forEach((id) => ids.add(id));
      } catch (e) { /* origins are best-effort; cluster ids still branch */ }
      const arr = Array.from(ids);
      if (!arr.length) { if (typeof toast === "function") toast(t("No articles in the selected rows.")); return; }
      // The analysis window keeps at most 5000 ids; past that the label says so (row 404).
      const cut = arr.length > 5000
        ? " · " + _tfn("{shown} of {total} shown.", { shown: fmtNum(5000, 0), total: fmtNum(arr.length, 0) }) : "";
      openAnalysisForIds(arr, t("Selected related") + " · " + fmtNum(Math.min(arr.length, 5000), 0) + cut);
    }

    // Self-contained radial mind-map for the analysis window. Distinct from the
    // Insights renderGraph() (which owns _mm* state + a force/zoom canvas): this
    // draws ONE static, deterministic SVG into the container it is handed — no
    // shared globals, no animation loop. Maintainer mind-map rules: centre →
    // arms → ALWAYS outward; first-ring neighbours on a circle; edges centre→
    // neighbour only (radial, no cross-tangle); never interpolate fake structure.
    // Consumes the /api/insights/graph shape: nodes {id,label,size,center}, edges
    // {a,b,weight}, plus level/method/caveat. Font size scales with node size.
    // In-map controls (mind-map rules): a Cloud SECOND view, a text-size control and
    // ⛶ Enlarge. State is kept so the controls re-render from the same graph.
    const _anMM = { graph: null, gp: null, cloud: false, concept: false, arms: null, scale: 100, big: false,
                   ro: null };   // `ro`: a hidden map waiting for a width to centre in (N-7)
    // data-on-* bindings carry data, not expressions, so the two computed patches get names.
    function anMMsetScale(v) { anMMset({scale: +v}); }
    function anMMtoggleBig() { anMMset({big: !_anMM.big}); }
    function anMMset(patch) { Object.assign(_anMM, patch); if (_anMM.graph) renderAnMindmap(_anMM.graph); }
    // Q512: THE RING AT THE CENTRE, ONE ARM PER LANGUAGE, ASSOCIATIONS OFF THE ARMS.
    // A third view beside Map and Cloud rather than a replacement for Map: they answer
    // different questions (Map = "what does this term sit with?", Concept = "where does
    // this concept live?"), and the mind-map rules say the cloud is a SECOND view, which
    // is a rule about not replacing the map with something else.
    //
    // PURE (payload + geometry -> svg) so the geometry that the mind-map rules constrain
    // can be driven in node: centre -> arm -> association, ALWAYS outward, every edge
    // radial, nothing crossing. An association sits inside its OWN arm's angular sector,
    // so which arm it hangs off is read off the picture rather than from a legend.
    function _anConceptTreeSvg(d, geo) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const { cx, cy, R, scale } = geo;
      const arms = (d && d.arms) || [];
      if (!arms.length) return "";
      const edges = [];
      const nodes = [];
      const line = (x1, y1, x2, y2, w) =>
        `<line stroke="var(--border)" stroke-width="${w}" x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}"`
        + ` x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}"></line>`;
      const label = (x, y, text, size, weight, col, title) =>
        `<g transform="translate(${x.toFixed(1)},${y.toFixed(1)})"${title ? ` title="${esc(title)}"` : ""}>`
        + `<text text-anchor="middle" dominant-baseline="central" font-size="${size.toFixed(1)}"`
        + ` font-weight="${weight}" fill="${col}">${esc(text)}</text></g>`;
      const step = (2 * Math.PI) / arms.length;
      arms.forEach((a, i) => {
        const ang = i * step - Math.PI / 2;
        const ax = cx + R * Math.cos(ang), ay = cy + R * Math.sin(ang);
        edges.push(line(cx, cy, ax, ay, 1.6));
        const forms = (a.forms || []).join(", ");
        // The hover carries the layered detail (invariant #17): the form(s) this arm is,
        // and -- when several languages share one spelling -- which other arms are the
        // same word, so three arms of one article do not read as three languages of
        // coverage.
        const shared = (a.form_shared_with || []).length
          ? " — " + t("the same word in") + " "
            + a.form_shared_with.map((x) => ooLangCode(x)).join(", ") : "";
        // Q302 INSIDE AN SVG. `ooLangCell` renders an HTML `<span title=…>`, which an
        // SVG `<text>` cannot hold -- so the ruling is expressed in the markup this
        // surface actually emits: the CODE (`ooLangCode`) is what is drawn, and the
        // localised NAME (`ooLangDisplayName`) joins the `<title>` the node already
        // carries. Same rule, same two facts, a different element.
        const lname = ooLangDisplayName(a.language, "");
        nodes.push(label(ax, ay, `${ooLangCode(a.language)} ${a.articles}`, 13 * scale, 600,
                         "var(--ok)", `${lname ? lname + " — " : ""}${forms}${shared}`));
        const assoc = (a.associations || []);
        // The arm's OWN angular sector, so an association can never drift under a
        // neighbouring language. One arm -> its whole circle; the fan never exceeds the
        // sector, so two arms' associations cannot interleave.
        const fan = Math.min(step * 0.72, Math.PI / 3);
        assoc.forEach((x, j) => {
          const f = assoc.length === 1 ? 0 : (j / (assoc.length - 1) - 0.5) * fan;
          const bang = ang + f, br = R * 1.72;
          const bx = cx + br * Math.cos(bang), by = cy + br * Math.sin(bang);
          edges.push(line(ax, ay, bx, by, 1));
          nodes.push(label(bx, by, x.term, 9.5 * scale, 400, "var(--accent)",
                           `${x.term} · ${x.articles}`));
        });
      });
      const c = (d.center || {});
      nodes.push(label(cx, cy, c.label || "", 17 * scale, 700, "var(--fg)",
                       `${c.ring_id || ""} · ${c.articles || 0}`));
      return edges.join("") + nodes.join("");
    }
    function renderAnMindmap(graph, hostEl) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = hostEl || $("an-mindmap");
      if (!host) return;
      // Row 361: the map follows a language switch by being FETCHED again in the new language
      // (`anMindmapRepaint`, from app-corpus.js's ooKwRepaintOnLangChange): its keyword labels
      // carry translations made for the language they were fetched in, so redrawing the payload
      // held here would paint the old words, and the walker must not read a keyword as chrome.
      // So the host is let go of any loading line drawn through ooLiveHtml and marked off the walker.
      ooLive(host, null);
      host.setAttribute("data-i18n-dyn", "");
      if (graph) _anMM.graph = graph;
      const g = _anMM.graph || {};
      const all = (g.nodes || []);
      // A selection still queued for screening is left off the map: say so, so it never reads as
      // "too few keywords" (R830 group D).
      const controls = anNotCountedYetHtml(g) + `<div class="row" style="gap:8px;align-items:center;margin-bottom:6px;flex-wrap:wrap">`
        + `<button class="ghost tiny${(!_anMM.cloud && !_anMM.concept) ? " on" : ""}" data-on-click="anMMset({cloud:false,concept:false})">${esc(t("Mind-map"))}</button>`
        + `<button class="ghost tiny${_anMM.cloud ? " on" : ""}" data-on-click="anMMset({cloud:true,concept:false})">${esc(t("Cloud"))}</button>`
        // Offered only when the term IS in a ring the corpus carries more than one form
        // of: a Concept view over a single language is a straight line drawn as though
        // it were a structure.
        + ((_anMM.arms && _anMM.arms.expanded)
            ? `<button class="ghost tiny${_anMM.concept ? " on" : ""}" data-on-click="anMMset({cloud:false,concept:true})">`
              + `${esc(t("Concept"))}</button>`
            : "")
        + `<label class="hint" style="display:flex;align-items:center;gap:4px">${esc(t("Text size"))}`
        + ` <input type="range" min="60" max="180" value="${_anMM.scale}" data-on-input="anMMsetScale(this.value)" style="width:90px"></label>`
        // The hover names what a click does NOW, and the pressed state says which view
        // this is (the 2026-09-27 re-walk, N-6: it offered "Enlarge" over an enlarged map).
        + `<button class="ghost tiny${_anMM.big ? " on" : ""}" data-on-click="anMMtoggleBig()" aria-pressed="${_anMM.big ? "true" : "false"}"`
        + ` title="${esc(_anMM.big ? t("Shrink the mindmap") : t("Enlarge the mindmap"))}">⛶</button></div>`;
      // The Concept view reads a DIFFERENT payload, so it must not be gated on the
      // association graph having content: a corpus can carry a concept in six languages
      // and still have no keyword co-occurring often enough to draw an association map.
      // Gated below the "no associations" line, the view offered by the button above
      // would have been unreachable in exactly the young corpus it is most useful on.
      const _concept = (_anMM.concept && _anMM.arms && _anMM.arms.expanded) ? _anMM.arms : null;
      if (all.length < 2 && !_concept) {
        host.innerHTML = controls + `<div class="muted">${esc(t("No strong associations yet."))}</div>`;
        return;
      }
      const center = all.find((n) => n.center) || all[0] || {id: "", label: "", size: 1};
      const neighbours = all.filter((n) => n.id !== center.id)
        .sort((a, b) => (b.size || 1) - (a.size || 1)).slice(0, 24);
      const scale = (_anMM.scale || 100) / 100, big = _anMM.big;
      const W = big ? 1100 : 680, H = big ? 720 : 460, cx = W / 2, cy = H / 2;
      // ⛶ ENLARGES THE PICTURE, NOT THE COORDINATE SPACE (the 2026-09-26 click-through,
      // N8). The bigger viewBox gives the layout more room, but drawn at width 100% it was
      // squeezed back into the same box, so every label SHRANK (33 px to 24 px at 1440 px).
      // The enlarged SVG is drawn W/680 times as wide as the host, so its scale -- and every
      // label's size -- is exactly the normal view's. It scrolls in its OWN box, opened on
      // its centre, so the controls (⛶ among them) stay in reach and the reader starts at
      // the seed, not at the picture's empty top-left corner.
      const svgW = big ? `${(100 * W / 680).toFixed(1)}%` : "100%";
      // NEVER DRAWN BELOW ITS OWN SCALE (the 2026-09-27 re-walk, N-7). The label sizes are
      // viewBox units, so on a 375 px phone the 680-wide map was drawn into a ~300 px column
      // at 0.44 -- labels of 5 to 7 px -- and ⛶ kept that same scale by the rule above. The
      // svg's floor is now its own width in px (680, or 1100 enlarged): a column narrower
      // than that scrolls the picture sideways in its OWN box, opened on the centre, rather
      // than shrinking the words below reading size. A wider column changes nothing.
      const svgMin = `min-width:${W}px;`;
      const boxOpen = `<div class="an-mm-box${big ? " an-mm-big" : ""}"`
        + ` style="overflow:auto;max-width:100%${big ? ";max-height:80vh" : ""}">`;
      const boxClose = "</div>";
      // A MAP DRAWN WHILE ITS SUBTAB IS HIDDEN has no width to centre in: `loadAnalysis`
      // draws it behind whichever tab is open, so on a phone the Map view opened at its
      // start edge with the seed out of view (the 2026-09-27 re-walk, N-7). It is centred
      // the first time its box HAS a width instead -- once, so a reader's own scroll is
      // never undone (the browser keeps it across a hide and a show).
      const centreBox = () => {
        if (_anMM.ro) { _anMM.ro.disconnect(); _anMM.ro = null; }   // a previous draw's wait
        const sc = host.querySelector(".an-mm-box");
        if (!sc) return;
        const centre = () => {
          const rtl = getComputedStyle(sc).direction === "rtl";   // RTL scrollLeft runs negative
          sc.scrollLeft = (rtl ? -1 : 1) * (sc.scrollWidth - sc.clientWidth) / 2;
          sc.scrollTop = (sc.scrollHeight - sc.clientHeight) / 2;
        };
        if (sc.clientWidth || typeof ResizeObserver !== "function") { centre(); return; }
        const ro = new ResizeObserver(() => {
          if (!sc.clientWidth) return;
          ro.disconnect(); if (_anMM.ro === ro) _anMM.ro = null;
          centre();
        });
        _anMM.ro = ro;
        ro.observe(sc);
      };
      const R = Math.min(W, H) * 0.36;
      const maxSize = Math.max(center.size || 1, ...neighbours.map((n) => n.size || 1), 1);
      const fsOf = (n) => ((n.id === center.id ? 17 : 9 + 9 * Math.sqrt((n.size || 1) / maxSize)) * scale);
      let edges = "";
      if (_concept) {
        const d = _concept;
        const tree = _anConceptTreeSvg(d, {cx, cy, R: R * 0.62, scale});
        // THE PICTURE NAMES WHAT IT OMITS. A ring language the corpus carries nothing in
        // gets no arm, because an empty arm asserts the concept exists there and is
        // merely quiet -- a different fact. Naming them keeps the omission visible
        // instead of cropping the sky to what happens to be in it.
        // The not-observed line is ordinary HTML, so it uses the ordinary renderer:
        // `ooLangCell` already escapes, which is why the forms beside it are escaped
        // here and the whole string is not escaped again around it.
        const missing = (d.not_observed || []).map((n) =>
          ooLabelHtml(ooLangCell(n.language), esc((n.forms || []).join(", "))));
        const omitted = missing.length
          ? `<div class="hint muted" style="margin-top:4px">`
            + `${esc(t("Not observed in this corpus:"))} ${missing.join(" · ")}</div>`
          : "";
        // THE VIEW SAYS WHEN IT DOES NOT FOLLOW THE LITERAL TOGGLE (the 2026-09-26
        // click-through, N12). The ring IS this picture (Q512), so it cannot narrow to the
        // typed word -- and with "only the words I typed" on, every other tab has. Saying
        // so, with the one click back, keeps the reader from reading the ring as the
        // corpus the rest of the window describes.
        const literal = _anExpand ? ""
          : `<div class="hint" style="margin-bottom:4px">`
            + `${esc(t("This view always shows the concept in every language; the other tabs are showing only the words you typed."))} `
            + `<button type="button" class="linkish" data-on-click="_anSetExpand(true)">`
            + `${esc(t("Search the concept in every language"))}</button></div>`;
        host.innerHTML = controls + literal + boxOpen
          + `<svg viewBox="0 0 ${W} ${H}" width="${svgW}" style="background:var(--panel2);max-width:none;${svgMin}`
          + `border:1px solid var(--border);border-radius:8px">${tree}</svg>` + boxClose
          + omitted
          + `<div class="hint muted" style="margin-top:6px">`
          + `${esc(t("The concept at the centre, one arm per language, associations off the arms."))} `
          + `${esc(d.method ? t(d.method) : "")} <b>${esc(d.caveat ? t(d.caveat) : "")}</b></div>`;
        centreBox();
        return;
      }
      let anView = null;   // the radial map's own extent once labels have moved out
      if (_anMM.cloud) {
        // Word cloud SECOND view: golden-angle spiral by size, no edges.
        [center, ...neighbours].sort((a, b) => (b.size || 1) - (a.size || 1)).forEach((n, i) => {
          const ang = i * 2.39996, r = 15 * Math.sqrt(i);
          n._x = cx + r * Math.cos(ang) * 1.5; n._y = cy + r * Math.sin(ang);
        });
      } else {
        // Radial tree: centre → arms → ALWAYS outward (deterministic, no cross-tangle).
        // NO LABEL IS DRAWN ON TOP OF ANOTHER (the journalist walk 2026-09-30, 4g: 13
        // overlapping pairs at the top and bottom of the ring, where 24 centred labels
        // share the least width). A label reads AWAY from the centre (left of a node on
        // the left half, right of it on the right), and a label that would still touch
        // one already placed moves further out along its OWN arm, so the tree stays
        // radial and nothing crosses. The largest neighbours are placed first and keep
        // the ring. The box grows to hold whatever moved out.
        center._x = cx; center._y = cy;
        const lpOf = (n) => (typeof kwLabelParts === "function")
          ? kwLabelParts(Object.assign({term: n.label || n.id}, n)) : {shown: n.label || n.id, tag: ""};
        const boxOf = (n, x, y) => {
          const lp = lpOf(n), fs = fsOf(n);
          const w = Math.max(String(lp.shown || "").length * fs * 0.58, String(lp.tag || "").length * fs * 0.3) + 4;
          const h = fs * (lp.tag ? 2.1 : 1.25);
          const left = n._anchor === "end" ? x - 6 - w : n._anchor === "start" ? x + 6 : x - w / 2;
          return {l: left, r: left + w, t: y - fs * 0.65, b: y - fs * 0.65 + h};
        };
        const hit = (a, b) => a.l < b.r && b.l < a.r && a.t < b.b && b.t < a.b;
        const placed = [boxOf(center, cx, cy)];
        const order = neighbours.map((n, i) => [n, i]);   // already largest first
        for (const [n, i] of order) {
          const ang = (i / neighbours.length) * 2 * Math.PI - Math.PI / 2;
          const ca = Math.cos(ang), sa = Math.sin(ang);
          n._anchor = ca > 0.2 ? "start" : ca < -0.2 ? "end" : "middle";
          let r = R, bx = null;
          for (let step = 0; step < 12; step++) {
            bx = boxOf(n, cx + r * ca, cy + r * sa);
            if (!placed.some((q) => hit(q, bx))) break;
            r += fsOf(n) * 1.1;
          }
          // the box recorded is the one at the radius drawn, also when all 12 tries collided
          n._x = cx + r * ca; n._y = cy + r * sa; bx = boxOf(n, n._x, n._y); placed.push(bx);
        }
        const ext = placed.reduce((e, q) => ({l: Math.min(e.l, q.l), r: Math.max(e.r, q.r),
          t: Math.min(e.t, q.t), b: Math.max(e.b, q.b)}), {l: 0, r: W, t: 0, b: H});
        anView = [Math.floor(ext.l - 8), Math.floor(ext.t - 8),
          Math.ceil(ext.r - ext.l + 16), Math.ceil(ext.b - ext.t + 16)];
        edges = neighbours.map((n) =>
          `<line stroke="var(--border)" stroke-width="1.4" x1="${cx}" y1="${cy}"`
          + ` x2="${n._x.toFixed(1)}" y2="${n._y.toFixed(1)}"></line>`).join("");
      }
      // THE SAME LABEL EVERY KEYWORD LIST DRAWS (M7), through the ONE rule set
      // (`kwLabelParts`): the translation where a verified ring allows, the word itself
      // otherwise, and the small tag saying which -- a second line here, since an SVG
      // `<text>` cannot hold the HTML span. The hover (`<title>`) carries the rest.
      // `data-i18n-dyn`: the walker must never translate a keyword.
      const drawNode = (n) => {
        const col = n.id === center.id ? "var(--ok)" : "var(--accent)";
        const lp = (typeof kwLabelParts === "function")
          ? kwLabelParts(Object.assign({term: n.label || n.id}, n)) : {shown: n.label || n.id, tag: "", hover: ""};
        const fam = (n.members || []).length > 1;
        const tip = [lp.tag ? lp.tag + " — " + lp.hover : "", fam ? (n.members || []).join(", ") : ""]
          .filter(Boolean).join(" — ");
        const title = tip ? ` title="${esc(tip)}"` : "";
        const fs = fsOf(n);
        const tag = lp.tag
          ? `<text text-anchor="middle" dominant-baseline="central" y="${(fs * 0.95).toFixed(1)}"`
            + ` font-size="${Math.max(8, fs * 0.5).toFixed(1)}" fill="var(--muted)">${esc(lp.tag)}</text>`
          : "";
        const anc = (n.id !== center.id && n._anchor && !_anMM.cloud) ? n._anchor : "middle";
        const dx = anc === "start" ? 6 : anc === "end" ? -6 : 0;
        const dot = (anc !== "middle")
          ? `<circle r="2.5" fill="var(--accent)"></circle>` : "";
        const tagA = tag && anc !== "middle"
          ? tag.replace('text-anchor="middle"', () => `text-anchor="${anc}" x="${dx}"`) : tag;
        return `<g transform="translate(${n._x.toFixed(1)},${n._y.toFixed(1)})" data-i18n-dyn${title}>${dot}`
          + `<text text-anchor="${anc}" x="${dx}" dominant-baseline="central" font-size="${fs.toFixed(1)}"`
          + ` font-weight="${n.id === center.id ? 700 : 500}" fill="${col}">${esc(lp.shown || n.label || n.id)}</text>`
          + `${tagA}</g>`;
      };
      const nodesSvg = drawNode(center) + neighbours.map(drawNode).join("");
      const desc = _anMM.cloud
        ? t("Word cloud: keywords sized by shared-article volume; no links.")
        : t("Radial map: the seed keyword at the centre, its strongest relatives outward.");
      // The viewBox follows the labels that moved out; its floor in px is its own width, so a
      // column narrower than that scrolls the picture rather than shrinking the words (N-7).
      const vb = anView || [0, 0, W, H];
      host.innerHTML = controls + boxOpen
        + `<svg viewBox="${vb.join(" ")}" width="${svgW}" style="background:var(--panel2);max-width:none;min-width:${Math.max(W, vb[2])}px;`
        + `border:1px solid var(--border);border-radius:8px">${edges}${nodesSvg}</svg>` + boxClose
        + `<div class="hint muted" style="margin-top:6px">${esc(desc)} `
        + `<b>${esc(t("Font size = shared-article volume."))}</b> ${esc(g.method ? t(g.method) : "")} ${esc(g.caveat ? t(g.caveat) : "")}</div>`;
      centreBox();
    }
    // A LANGUAGE SWITCH RE-FETCHES THE MAP (M7). Its nodes carry translations INTO the
    // language they were fetched for, so re-drawing the payload it holds would paint the
    // old language's words under the new language's tags; the controls' own words are
    // re-keyed by the same render. Nothing loaded (or no scope kept) -> nothing fetched.
    async function anMindmapRepaint() {
      if (!_anMM.graph || !_anMM.gp) return;
      const host = $("an-mindmap");
      if (!host || !host.children.length) return;
      const gp = new URLSearchParams(_anMM.gp);
      gp.set("target_lang", uiLangCode());
      try {
        const g = await api("/api/insights/graph?" + gp.toString());
        renderAnMindmap(g, host);
      } catch (_e) {
        if (!(_e && _e.notRead && ooKwNotRead(host, _e, () => _anMindmapReadNow(host)))) renderAnMindmap(null, host);
      }
    }
    // Row 546 (R879): the not-read block's one read of the map, for the scope the analysis kept.
    async function _anMindmapReadNow(host) {
      if (!_anMM.gp || !host) return;
      const gp = new URLSearchParams(_anMM.gp);
      gp.set("target_lang", uiLangCode());
      try {
        renderAnMindmap(await api(ooReadNowPath("/api/insights/graph?" + gp.toString())), host);
      } catch (e) {
        if (!(e && e.notRead && ooKwNotRead(host, e, () => _anMindmapReadNow(host)))) host.innerHTML = `<div class="note err">${esc(e.message)}</div>`;
      }
    }
    // Inline near-dup annotation (maintainer-ruled: "1 voice" inline in lists, PR 3):
    // badge article-row links that are near-identical COPIES (= effectively one voice,
    // not independent corroboration) so echo is never mistaken for confirmation.
    // NON-BLOCKING (the list renders first) + reuses corpus-coordination; reuses the
    // Related subtab's cache when present so it adds no extra fetch in the common path.
    // Best-effort: any failure leaves the list exactly as rendered. Reusable across any
    // host whose article links are /api/articles/{id}/view.
    async function annotateArticleDups(params, host) {
      if (!host) return;
      const key = params ? params.toString() : "";
      try {
        let clusters;
        if (_anRelated && _anRelated.key === key && _anRelatedClusters && _anRelatedClusters.length) {
          clusters = _anRelatedClusters;            // reuse the Related cache (no extra fetch)
        } else {
          const d = await api("/api/insights/corpus-coordination?" + key).catch(() => null);
          clusters = (d && d.clusters) || [];
        }
        if (!clusters.length) return;
        const sizeById = {};
        for (const c of clusters) for (const id of (c.article_ids || [])) sizeById[id] = c.size;
        _anDupSizes.set(host, { key, sizeById });
        _anApplyDupBadges(host, sizeById);
      } catch (e) { /* annotation is best-effort, never breaks the list */ }
    }
    // Per HOST and per CORPUS: the Search tab annotates its own table with the same
    // helper, and a corpus with no clusters stores nothing, so a redraw can only ever put
    // back the sizes measured for the very list it is redrawing.
    const _anDupSizes = new WeakMap();
    // The DOM half of the annotation, split out so a LANGUAGE SWITCH that redraws the
    // Articles list from its payload (`_anRepaintArticles`) can put the badges back from
    // the sizes it already holds -- no second corpus-coordination request.
    function _anApplyDupBadges(host, sizeById) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        let flagged = 0;
        const badges = [];
        host.querySelectorAll("a[href]").forEach((a) => {
          const m = (a.getAttribute("href") || "").match(/\/api\/articles\/(\d+)\/view/);
          if (!m || a.dataset.dupBadged) return;
          const sz = sizeById[+m[1]];
          if (!sz) return;
          a.dataset.dupBadged = "1";
          const b = document.createElement("span");
          b.className = "pill"; b.style.marginInlineStart = "6px"; b.style.cursor = "default";
          b.textContent = "≈" + sz;
          b.title = _tfn(_AN_DUP_PILL, { n: sz });
          a.after(b);
          badges.push({ el: b, size: sz });
          flagged++;
        });
        let note = null;
        if (flagged) {
          note = document.createElement("div");
          note.className = "card-caveat"; note.style.marginTop = "6px";
          note.textContent = _tfn(_AN_DUP_NOTE, { n: flagged });
          host.appendChild(note);
        }
        // Retained so a language switch can repaint these IN PLACE. Both strings are
        // composed (a keyed frame plus a measured count), which is a text node the i18n
        // DOM walker can never match against its English key -- so without this the
        // CAVEAT stays in the boot language even though every locale already carries a
        // translation for it. Measured in the Chromium walk (S04-14 session 2): in `ar`
        // it kept reading "21 of these are near-identical copies …" in English.
        _anDupBadges = { note, flagged, badges, host, sizeById };
      } catch (e) { /* annotation is best-effort, never breaks the list */ }
    }
    // The Articles subtab is PAGINATED (maintainer 2026-06-20): a 1000-result search is
    // browsable page by page with Prev/Next + "Page X of Y" controls BOTH above and below
    // the list. /api/articles already supports limit+offset; `total` drives the page count.
    // _anArtParams remembers the active corpus so paging re-fetches the same selection.
    const _AN_ART_PAGE = 50;
    let _anArtParams = null, _anArtPage = 0;
    function _anArtPager(total, pages) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      // See the note on the same change in app-settings.js: toLocaleString() reads the
      // BROWSER locale, which the language switcher never touches, so it prints an
      // English separator inside a translated sentence. fmtNum is the ruled one.
      const _anNum = (n) => (typeof fmtNum === "function") ? fmtNum(n, 0) : String(n);
      if (pages <= 1) return "";
      const cur = _anArtPage;
      // ONE FRAME per sentence, not five pieces welded to two numbers. The old form put
      // the word "of" through t() on its own -- two characters, where --audit-chrome
      // floors at three -- so the audit could not see it at all, and it had no en.json
      // key either: every locale rendered "Page 1 of 5" with an English "of" wedged
      // between two translated words. A gate that cannot see a string is not evidence
      // the string is fine. (Written out rather than pasted as a call: both i18n scans
      // read RAW SOURCE, so a literal in a comment is counted as a live UI string.)
      const lbl = esc(TF("Page {n} of {total}", {n: cur + 1, total: pages}))
        + ' <span class="muted">(' + esc(TF("{n} Articles", {n: _anNum(total)})) + ")</span>";
      return '<div class="an-pager" style="display:flex;align-items:center;gap:10px;margin:8px 0;flex-wrap:wrap">'
        + '<button class="tiny ghost" ' + (cur <= 0 ? "disabled" : "") + ' data-on-click="_anArtGo(' + (cur - 1) + ')">' + esc(t("← Previous")) + "</button>"
        + "<span>" + lbl + "</span>"
        + '<button class="tiny ghost" ' + (cur >= pages - 1 ? "disabled" : "") + ' data-on-click="_anArtGo(' + (cur + 1) + ')">' + esc(t("Next →")) + "</button></div>";
    }
    function _anArtGo(page) {
      if (!_anArtParams) return;
      _anLoadArticles(_anArtParams, page);
      var a = $("an-articles"); if (a && a.scrollIntoView) a.scrollIntoView({ block: "start", behavior: "smooth" });
    }
    // Tone chip (stored sentiment, VADER English-only — a signal, never a verdict) +
    // a "deduced" language hint (the §2.6 secondary/detected language, shown only when
    // the source left the article untagged). Null-safe: renders nothing when absent.
    // The STORED tone, on its own. Split out of _anToneChip so a surface that already
    // shows the language (the feed card) can render the tone without the deduced-language
    // half repeating what is two segments to its left -- and so there stays exactly ONE
    // implementation of how a tone is drawn and captioned, rather than a second one
    // growing on the next surface that wants it.
    //
    // The caveat travels WITH the value on every surface: VADER is an English lexicon, so
    // a score on non-English coverage is unreliable, and the hover says "a signal, not a
    // verdict" wherever the chip appears. Absent label -> nothing drawn: an article that
    // was never scored (a core install has no VADER, and non-English returns None by
    // design) shows no tone rather than a neutral-looking zero.
    function _toneChip(a) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!a || !a.sentiment_label) return "";
      const c = a.sentiment_label === "positive" ? "var(--ok-text)"
        : (a.sentiment_label === "negative" ? "var(--err-text)" : "var(--muted)");
      const sc = (a.sentiment_score != null) ? " " + Number(a.sentiment_score).toFixed(2) : "";
      return ` <span style="color:${c};font-size:.85em" title="${esc(t("Tone (VADER, English-only) — a signal, not a verdict."))}">${esc(t(a.sentiment_label))}${esc(sc)}</span>`;
    }
    function _anToneChip(a) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      let out = _toneChip(a);
      if (a && a.detected_language && !a.language) {
        out += ` <span class="muted" style="font-size:.85em" title="${esc(t("Language deduced offline — the source did not tag it."))}">${ooLabelHtml(esc(t("deduced")), ooLangCell(a.detected_language))}</span>`;
      }
      return out;
    }
    // Articles-subtab lenses (LOCAL to this list — they never touch the params the
    // other subtabs use): a content-provenance toggle (all/wikipedia/web/newsletter/
    // statistics — a descriptive ingestion-channel filter, NEVER a quality score) and a
    // keyword-count sort. The ×N badge + the count sort appear only when the corpus
    // resolves to a single searched keyword (the keyword-click case).
    let _anProvenance = "";    // "" = all resources
    let _anKwSort = false;     // order the list by the searched keyword's per-article count
    let _anKwForCount = "";    // the keyword whose counts are shown (from the API), or ""
    // Corpus source/language filter (2026-07-20 ruling, item 3): facet controls live
    // IN the Articles subtab (not buried in Advanced), populated from what the CURRENT
    // corpus actually contains (a facet list, never free text). Selecting chips only
    // stages the choice; "Apply filter" (anApplyArticlesFilter) commits it.
    let _anArtFacetSel = { source: "", language: "" };
    let _anArtFacetData = { sources: [], languages: [] };
    // "Wikipedia" is a proper noun (kept untranslated); the rest go through t().
    function _anShowKinds(t) {
      return [["", t("All")], ["wikipedia", "Wikipedia"], ["web", t("Web articles")],
        ["newsletter", t("Newsletters")], ["statistics", t("Statistics")], ["cited", t("Cited sources")]];
    }
    // The order the list is in, read from the controls rather than from captured params: those were taken when the corpus
    // loaded, so they would order by whatever was chosen THEN and ignore the header just clicked.
    function _anListSort(q) {
      const by = $("an-adv-sort") && $("an-adv-sort").value;
      if (by) { q.set("sort_by", by); q.set("sort_dir", ($("an-adv-dir") && $("an-adv-dir").value) || "desc"); }
      else { q.delete("sort_by"); q.delete("sort_dir"); }
      if (_anKwSort) { q.set("sort_by", "keyword_count"); q.set("sort_dir", "desc"); }
    }
    // Row 1335: what the window's export buttons send: its scope, the "Show" choice and (row 1465) the list's order, so a
    // file holds the articles the list shows, as it shows them. Not in anParams(): the choice is the list's, and the other subtabs keep the whole analysis.
    function anExportParams() {
      const p = anParams();
      if (_anProvenance) p.set("provenance", _anProvenance);
      _anListSort(p);
      return p;
    }
    // The choice named beside the export buttons, which every subtab shows, so no file is narrowed unseen.
    function _anPaintExportShow() {
      const el = $("an-export-show"); if (!el) return;
      el.hidden = !_anProvenance;
      ooLive(el, () => {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        const kind = _anShowKinds(t).find(([v]) => v === _anProvenance);
        return _anProvenance ? ooLabelText(t("Show"), kind ? kind[1] : _anProvenance) : "";
      });
    }
    function _anSetProvenance(v) {
      _anProvenance = v || "";
      _anPaintExportShow();
      // Wikipedia view orders by keyword count when a count is available (the ruling).
      if (_anProvenance === "wikipedia" && _anKwForCount) {
        _anKwSort = true;
        // ONE visible sort at a time, as in _anToggleKwSort: with Date now the select's
        // default (Q508, N4) it would otherwise read "Date" over a count-ordered list.
        const sb = $("an-adv-sort"); if (sb) sb.value = "";
      }
      if (_anArtParams) _anLoadArticles(_anArtParams, 0);
    }
    function _anToggleKwSort() {
      _anKwSort = !_anKwSort;
      // ONE visible sort at a time. The searched-keyword count and the column sort
      // answer different questions and the request can only carry one, so turning this
      // on clears the header/select choice rather than silently overriding it -- two
      // controls that disagree while one quietly wins is the shape this move was
      // supposed to remove, not relocate.
      if (_anKwSort) { const sb = $("an-adv-sort"); if (sb) sb.value = ""; }
      if (_anArtParams) _anLoadArticles(_anArtParams, 0);
    }
    // The sort controls now live in the Articles subtab (ruling 20) and are read LIVE by
    // _anLoadArticles, so changing one re-orders the LIST without re-running the whole
    // analysis -- the other subtabs do not read sort at all, and re-fetching six of them
    // to change a column order would be work nobody asked for.
    function _anSortChanged() {
      _anKwSort = false;                       // the select/headers win once touched
      if (_anArtParams) _anLoadArticles(_anArtParams, 0);
    }
    // A column header IS the sort control (ruling 21): clicking cycles this column
    // ascending/descending, and the arrow in the header says which way, so the header
    // and the select can never show different answers -- they are the same two fields.
    function _anSortBy(field) {
      const sb = $("an-adv-sort"), dr = $("an-adv-dir");
      if (!sb || !dr) return;
      if (sb.value === field) dr.value = (dr.value === "asc") ? "desc" : "asc";
      else { sb.value = field; dr.value = (field === "title" || field === "language" || field === "source") ? "asc" : "desc"; }
      _anSortChanged();
    }
    function _anArtControls(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const buckets = _anShowKinds(t);
      let h = '<div class="an-prov" style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;margin:2px 0 6px">'
        + _anCtlLabel(t("Show"), ".85em");
      for (const [v, lbl] of buckets) {
        const on = (_anProvenance || "") === v;
        h += `<button class="tiny${on ? "" : " ghost"}" aria-pressed="${on}" data-on-click="_anSetProvenance('${v}')">${esc(lbl)}</button>`;
      }
      if (d && d.keyword_for_count) {
        const on = _anKwSort;
        h += `<button class="tiny${on ? "" : " ghost"}" style="margin-inline-start:8px" aria-pressed="${on}" `
          + `data-on-click="_anToggleKwSort()" title="${esc(t("Order articles by how often the searched keyword appears in each."))}">`
          + `↕ “${esc(d.keyword_for_count)}” ${esc(t("count"))}</button>`;
      }
      return h + "</div>";
    }
    // Sources + languages PRESENT in the current corpus, with counts -- a facet LIST
    // of what the corpus actually contains (2026-07-20 ruling, item 3), never free
    // text. Fetched once per fresh corpus (from loadAnalysis); chip selection alone
    // never refetches or re-filters -- only "Apply filter" commits it.
    async function _anLoadArtFacets(p, run) {
      try {
        const d = await api("/api/insights/corpus-source-language-facets?" + p.toString());
        if (run != null && run !== _anRunSeq) return;   // superseded by a newer loadAnalysis
        _anArtFacetData = _anFacetDataOf(d);
      } catch (e) {
        if (run != null && run !== _anRunSeq) return;   // row 394: a superseded run's failure never blanks the newer chips
        _anArtFacetData = { sources: [], languages: [] };
      }
      _anRenderArtFacetChips();
    }
    function _anToggleArtFacetChip(kind, value) {
      _anArtFacetSel[kind] = (_anArtFacetSel[kind] === value) ? "" : value;
      _anRenderArtFacetChips();
    }
    // Row 1143 (R1077 (1), R864's treatment): a facet endpoint counts within the articles it read (``corpus_n``); when those are
    // fewer than the matches (``corpus_total``) or the match total is itself a lower bound, every count it gives is one too.
    function _anCountPartial(d) {
      if (!d) return false;
      if (d.total_exact === false) return true;
      const n = Number(d.corpus_n), total = Number(d.corpus_total);
      return Number.isFinite(n) && Number.isFinite(total) && n < total;
    }
    // Row 1143: the chips' data from one facet response (the counts' bound travels with them).
    function _anFacetDataOf(d) {
      return { sources: d.sources || [], languages: d.languages || [], partial: _anCountPartial(d), corpusN: Number(d.corpus_n) || 0 };
    }
    // Row 1143: a facet drill's window title; its count is a lower bound when the facet response counted within part of the matches.
    function _anDrillLabel(label, n, d) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) => String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      return label + " · " + (_anCountPartial(d) ? tf("At least {n} articles", {n: n}) : n);
    }
    function _anRenderArtFacetChips() {
      const host = $("an-art-facets"); if (!host) return;
      // Row 361: the chips' labels follow a language switch (ooLiveHtml), drawn from the facets this list holds.
      ooLiveHtml(host, _anArtFacetChipsHtml);
    }
    function _anArtFacetChipsHtml() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) => String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const partial = !!_anArtFacetData.partial;
      // A lower bound is marked on the number itself (never only in a hover), the reason beside the chips.
      const cnt = (n) => partial ? `≥${n}` : String(n);
      const srcChips = (_anArtFacetData.sources || []).slice(0, 20).map(s => {
        // Selection/drill key is source_id (never name) -- Source.name carries no
        // uniqueness constraint, so two chips can legitimately share a display name;
        // only the id disambiguates them (2026-07-20 ruling review fix).
        const on = _anArtFacetSel.source === String(s.source_id);
        return `<button type="button" class="an-facet" aria-pressed="${on}" `
          + `data-on-click="_anToggleArtFacetChip('source', ${esc(JSON.stringify(String(s.source_id)))})">${esc(s.name)} `
          + `<span class="muted">${esc(cnt(s.n))}</span></button>`;
      }).join(" ");
      const langChips = (_anArtFacetData.languages || []).slice(0, 20).map(l => {
        const on = _anArtFacetSel.language === l.language;
        return `<button type="button" class="an-facet" aria-pressed="${on}" `
          + `data-on-click="_anToggleArtFacetChip('language', ${esc(JSON.stringify(l.language))})">${ooLangCell(l.language)} `
          + `<span class="muted">${esc(cnt(l.n))}</span></button>`;
      }).join(" ");
      if (!srcChips && !langChips) return "";
      return `<div style="margin:4px 0 8px">`
        + (srcChips ? `<div style="margin-bottom:4px">${_anCtlLabel(t("source"), ".85em")} ${srcChips}</div>` : "")
        + (langChips ? `<div>${_anCtlLabel(t("language"), ".85em")} ${langChips}</div>` : "")
        + (partial && _anArtFacetData.corpusN > 0 ? `<div class="hint muted" id="an-art-facets-partial">${esc(tf("Counted only among the {n} articles this analysis read, so each count is a lower bound.", {n: (typeof fmtNum === "function" ? fmtNum(_anArtFacetData.corpusN, 0) : _anArtFacetData.corpusN)}))}</div>` : "")
        + `<button class="tiny" style="margin-top:4px" data-on-click="anApplyArticlesFilter()">${esc(t("Apply filter"))}</button>`
        + `</div>`;
    }
    // The drill -- ids ∩ facet -> the narrowed set, in corpus order (never a clear).
    async function _anFacetDrillIds(ids, facet, value) {
      const out = [];
      // The drill reads the first 900 ids it is given (_SQLITE_SAFE_IN_CAP), so a longer set goes in parts, all of them read.
      for (let i = 0; i < ids.length; i += 900) {
        const p = new URLSearchParams({article_ids: ids.slice(i, i + 900).join(","), facet, value});
        out.push(...((await api("/api/insights/corpus-facet-articles?" + p.toString())).article_ids || []));
      }
      return out;
    }
    // Commit the staged facet selection. For an id-seeded corpus (a card's exact
    // article set) this INTERSECTS via the drill grammar -- ids ∩ source ∩ language --
    // rather than clearing the seeded set (the 2026-07-20 ruling's own wording); for a
    // query-seeded corpus it mirrors into the existing Advanced fields and reuses the
    // already-correct refine path.
    async function anApplyArticlesFilter() {
      const selSrc = _anArtFacetSel.source, selLang = _anArtFacetSel.language;
      if (!selSrc && !selLang) return;
      // selSrc is a source_id (the drill key -- see the chip's onclick); an-adv-source
      // is a NAME field (an-adv-source / _resolve_corpus's own "source" param semantics,
      // unchanged), so mirror the chip's matching source NAME into it, not the id.
      // Each field is only touched when its own facet was actually selected -- never
      // blank the other dimension's pre-existing Advanced value.
      if (_anIds && _anIds.length) {
        const was = _anIds, tb = _anTabs.find(x => x.id === _anActiveId);
        let ids = was.slice(), failed = null;
        try {
          if (selSrc) ids = await _anFacetDrillIds(ids, "source", selSrc);
          if (selLang) ids = await _anFacetDrillIds(ids, "language", selLang);
        } catch (e) { failed = e; }
        // Another tab, or another set in this one, came up while the parts were read: this answer is not about it.
        if (_anIds !== was || (tb && tb.id !== _anActiveId)) return;
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        // Row 1572: a read that failed narrows nothing (one filter of two would be half an answer), and says so.
        if (failed) { toast(t("Could not apply that:") + " " + (failed.message || failed), "err"); return; }
        if (!ids.length) { toast(t("No matches."), "err"); return; }   // the set stays: an empty one would be read as the whole library
        _anIds = ids;
        if (tb) {
          // A narrowed set was still taken from the part the tab kept: the line about the cut keeps that part's size.
          if (tb.idsOf) tb.idsKept = tb.idsKept || (tb.ids || []).length;
          tb.ids = ids.slice(); tb.kind = "ids"; _anRenderStrip(); _anSaveTabs();
        }
        const fs = _anFilterSummary();
        // Row 361: the note follows a language switch (ooLiveHtml); the filter values are data.
        ooLiveHtml($("an-adv-note"), () => fs.length
          ? `<span class="pill">${esc(t("Filtered"))}</span> ${fs.map(esc).join(" · ")}`
          : "");
        loadAnalysis(anParams());
      } else {
        // A query-seeded corpus: the chips narrow the tab's own filter set, by source ID
        // (the drill key) and language, then re-run -- the builder shows the same state.
        const tb = _anTabs.find(x => x.id === _anActiveId);
        if (!tb) return;
        const adv = Object.assign({}, _advLegacy(tb));
        if (selSrc) { adv.sources = selSrc; delete adv.source; }
        if (selLang) { adv.langs = selLang; delete adv.language; delete adv.lang_basis; }
        tb.adv = _advClean(adv); tb.key = _advTabKey(tb.query, tb.adv);
        _anRenderStrip(); _anSaveTabs(); _anWriteLensToUrl();
        _advWrite(tb.adv);
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        const fs = _anFilterSummary();
        ooLiveHtml($("an-adv-note"), () => fs.length
          ? `<span class="pill">${esc(t("Filtered"))}</span> ${fs.map(esc).join(" · ")}` : "");
        loadAnalysis(anParams());
      }
    }
    // /api/articles names an explicit id set `ids`; the analysis params name it
    // `article_ids`, which is what the INSIGHTS endpoints accept. FastAPI silently DROPS
    // an unrecognised query key, so sending `article_ids` to /api/articles did not error
    // -- the id set simply never arrived and the query fell into its browse-by-recency
    // branch, returning the WHOLE corpus. The tab labelled "the matched articles" showed
    // 180 unrelated articles for a 3-article selection, and the CSV/JSON export wrote all
    // of them. Verified against the running app: `article_ids=82,5,164` -> total 180,
    // `ids=82,5,164` -> total 3.
    //
    // It failed OPEN, with plausible data, which is why it survived: every insights
    // subtab beside it was correct, so the counts agreed and only the article LIST lied.
    // Pre-existing and not specific to the brush -- it hit every id-seeded corpus,
    // including every Home card that seeds an exact set (the 2026-06-16 exact-set
    // ruling) and every "Branch into a new corpus".
    //
    // ONE translation, used by every /api/articles caller, so the next one cannot forget.
    // synthesizeResults already carried this fix inline; it now shares this.
    // R1 (2026-09-05): cross-language expansion is ON by default (the ruling) and the
    // reader can narrow to exactly what they typed. The flag lives here rather than in the
    // captured params because it is a LENS on the current corpus, like the sort — flipping
    // it must not re-run the whole analysis.
    let _anExpand = true;
    // {normalized term: ring id} -- the reader's answers to the several-senses refusal
    // (R2a: the reader picks the sense). Keyed on the NORMALIZED term the payload
    // publishes, so the key the UI sends is the key the ring index is built on.
    let _anSenses = {};
    // Q503's NOTE: the reader may switch the 40-form fan-out cap OFF. ON by default, as
    // the ruling asks. A THIRD lens value beside the two above, because "search every
    // language" and "search every FORM of every language" are different questions.
    let _anCap = true;
    // Grouped or interleaved (Q508's note). Interleaved by date is the ruled default;
    // the group-by is the note's addition, and it is a VIEW over the same rows -- it
    // never changes which articles matched.
    let _anGroupByLang = false;
    // The last payload the expansion rail was drawn from — see `_anRepaintXLang`.
    let _anLastCross = null;
    // The two near-duplicate strings, named ONCE so the render and the repaint below
    // cannot drift into being two different keys (which is how a repaint silently stops
    // matching what it is meant to repaint).
    const _AN_DUP_PILL = "One of {n} near-identical copies = effectively one voice. Open Related to inspect the cluster.";
    const _AN_DUP_NOTE = "{n} of these are near-identical copies — fewer independent voices than the count suggests (see Related).";
    // The last near-duplicate annotation drawn — see `_anRepaintDupNote`.
    let _anDupBadges = null;
    // Registered in app-boot's ONE `oo:langchange` listener, for the same reason as
    // `_anRepaintXLang` below. Repaints only text, from values it already holds: no
    // fetch, no re-annotation, and a node that has since been replaced is skipped
    // (`isConnected`) rather than resurrected.
    function _anRepaintDupNote() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!_anDupBadges) return;
      (_anDupBadges.badges || []).forEach(({ el, size }) => {
        if (el && el.isConnected) el.title = _tfn(_AN_DUP_PILL, { n: size });
      });
      const note = _anDupBadges.note;
      if (note && note.isConnected && _anDupBadges.flagged) {
        note.textContent = _tfn(_AN_DUP_NOTE, { n: _anDupBadges.flagged });
      }
    }
    // Registered in app-boot's ONE `oo:langchange` listener (never a second listener:
    // a second enumerator is a second thing to forget). Redraws the rail IN PLACE from
    // the retained payload — no fetch, and nothing else on the page moves.
    function _anRepaintXLang() {
      const host = $("an-xlang");
      if (!host || !_anLastCross) return;
      const html = _crossLangNotice(_anLastCross.cross, _anLastCross.narrowed, _anLastCross.capOff);
      if (!html) { host.outerHTML = ""; return; }
      const tmp = document.createElement("div");
      tmp.innerHTML = html;
      const next = tmp.firstElementChild;
      if (next) host.replaceWith(next);
      _anRefillFormSlots();   // the new rail's slots are empty; put the counts back
    }

    // ONE lens, applied to EVERY request the analysis window makes -- the Articles list
    // AND each tab's own endpoint. Before this, `_articleQuery` carried the lens and the
    // insights fetches built their URLs straight from the captured params, so flipping
    // the toggle changed the Articles tab and nothing else: the two halves of one window
    // answered about different concepts while looking like one view. Q501's whole point
    // is that they cannot.
    function _anApplyLens(q) {
      // IDEMPOTENT. `loadAnalysis` applies the lens once to the params every tab reads,
      // and `_articleQuery` applies it again to its own copy -- so `sense`, which is
      // APPENDED rather than set, has to be cleared first or a second pass doubles every
      // pin and the server sees each choice twice.
      q.delete("expand"); q.delete("literal_cap"); q.delete("ui_lang"); q.delete("sense");
      // An id-seeded corpus is an exact set with no term to widen, so sending the lens
      // would offer a choice that does not exist.
      if (!q.get("query")) return q;
      if (!_anExpand) q.set("expand", "false");
      if (!_anCap) q.set("literal_cap", "false");
      const lang = (window.OOI18N && OOI18N.current) ? OOI18N.current() : "";
      if (lang) q.set("ui_lang", lang);
      // Repeatable, one per chosen term. Sending a sense with expansion off would be
      // meaningless (nothing is expanded), so it rides inside the same guard.
      if (_anExpand) {
        Object.keys(_anSenses).forEach((k) => q.append("sense", k + ":" + _anSenses[k]));
      }
      return q;
    }
    function _articleQuery(p) {
      const q = new URLSearchParams(p);
      const seeded = q.get("article_ids");
      if (seeded) { q.set("ids", seeded); q.delete("article_ids"); }
      return _anApplyLens(q);
    }
    // The lens as a SEED value: persisted with the tab and round-tripped through the URL
    // (Q504). `senses` is a small {term: ring_id} map and `expand`/`cap` are booleans, so
    // all three inline in a query string -- no need for the localStorage-token shape the
    // provenance payload uses, and a link a reader sends someone else then opens the same
    // search rather than the default one.
    function _anLensSeed() {
      return {expand: _anExpand, cap: _anCap, senses: Object.assign({}, _anSenses)};
    }
    function _anApplyLensSeed(seed) {
      const L = seed || {};
      // `!== false` rather than truthiness: a seed written before this shipped carries
      // NEITHER key, and an absent lens means the DEFAULT (both on), not "off".
      _anExpand = L.expand !== false;
      _anCap = L.cap !== false;
      _anSenses = (L.senses && typeof L.senses === "object") ? Object.assign({}, L.senses) : {};
    }
    // Q504: the lens lives in the URL as well as in the tab, so a reload, a Back and a
    // shared link all reproduce the search rather than the default. Written with
    // replaceState -- flipping a lens is not a navigation, and pushing one would make
    // Back undo a toggle instead of leaving the tab.
    function _anWriteLensToUrl() {
      try {
        const sp = new URLSearchParams(location.search);
        _anUrlNamesActiveTab(sp);
        if (_anExpand) sp.delete("expand"); else sp.set("expand", "0");
        if (_anCap) sp.delete("cap"); else sp.set("cap", "0");
        sp.delete("sense");
        // The pins are written EVEN WITH EXPANSION OFF, and that is not the same rule as
        // `_anApplyLens`'s. The URL is STATE, the request is an ACTION: a pin is
        // meaningless to send when nothing is being expanded, but it is still the sense
        // this reader chose, and `_anLensSeed` (the tab's own persistence) keeps it
        // unconditionally. Gating it here too would leave the two persistence paths
        // disagreeing -- a reload would restore the pin and a shared link would not.
        Object.keys(_anSenses).forEach((k) => sp.append("sense", k + ":" + _anSenses[k]));
        const qs = sp.toString();
        history.replaceState(null, "", (qs ? "?" + qs : location.pathname) + location.hash);
      } catch (_e) { /* a hostile history state must never break a toggle */ }
    }
    // THE URL DESCRIBES ONE TAB (the 2026-09-26 delegated click-through, row N, N2). A
    // deep link names the tab it opened (?analyze= or ?corpus=), and the lens above is
    // written BESIDE that name. Once the reader switches to another tab in the strip the
    // name is stale: a sense pinned on "election" was written as
    // "?analyze=climate&sense=election:…", and the next reload seeded CLIMATE with it and
    // saved it into that tab's persisted lens. So the name follows the active tab. A
    // plain query tab is named by its query; any other tab (an exact article set, a
    // filtered search, a commodity, a Lead) cannot be spelled in a short link, so the
    // stale name is dropped and a reload restores the strip's own active tab instead.
    // A URL that names no tab is left alone: there is nothing in it to go stale.
    function _anUrlNamesActiveTab(sp) {
      if (!sp.has("analyze") && !sp.has("corpus")) return;
      const tb = _anTabs.find((x) => x.id === _anActiveId);
      if (!tb) return;
      const ids = (s) => String(s || "").split(",").map(Number)
        .filter((n) => Number.isFinite(n) && n > 0).slice(0, _AN_IDS_MAX).join(",");
      // S05-01 (Q616): a search's filters are part of its name, so the URL spells the
      // whole search -- the query AND every filter -- and a reload or a shared link opens
      // that search, not the bare query.
      const named = sp.has("analyze")
        ? _advTabKey((sp.get("analyze") || "").trim(), _advPick(sp))
        : "ids:" + ids(sp.get("corpus"));
      const mine = tb.kind === "ids" ? "ids:" + ids((tb.ids || []).join(","))
        : _advTabKey(tb.query || "", _advLegacy(tb));
      if (named === mine) return;
      ["analyze", "corpus", "label", "prov", "tab"].concat(ADV_URL_KEYS).forEach((k) => sp.delete(k));
      const adv = tb.kind !== "ids" ? _advLegacy(tb) : {};
      const linkable = tb.kind !== "ids" && (tb.query || Object.keys(adv).length)
        && !tb.commodity && !tb.prov;
      if (linkable) { sp.set("analyze", tb.query || ""); _advToParams(adv, sp, true); }
    }
    // The other direction, and PURE (a query string -> a lens seed, or null when the URL
    // carries no lens at all). It deliberately does NOT assign the globals: a deep link's
    // lens has to become the SEED of the tab the link opens, not a setting applied beside
    // it -- otherwise `_anApplySeed` would immediately overwrite it with the new tab's
    // (absent) lens and `_anWriteLensToUrl` would erase it from the URL in the same
    // breath, which is exactly what the first version of this did.
    function _anParseLens(search) {
      const sp = new URLSearchParams(search || "");
      if (!sp.has("expand") && !sp.has("cap") && !sp.has("sense")) return null;
      const senses = {};
      // A pin is validated SERVER-side against the rings the term already belongs to
      // (a stale or hand-edited one is reported, never applied), so the only thing to
      // do here is refuse a malformed pair rather than guess at it.
      sp.getAll("sense").forEach((raw) => {
        const i = String(raw).lastIndexOf(":");
        if (i <= 0) return;
        const term = String(raw).slice(0, i).trim().toLowerCase();
        const ring = String(raw).slice(i + 1).trim();
        if (term && ring) senses[term] = ring;
      });
      return {expand: sp.get("expand") !== "0", cap: sp.get("cap") !== "0", senses};
    }
    function _anReadLensFromUrl() {
      try { return _anParseLens(location.search); } catch (_e) { return null; }
    }

    // The R1 honesty rail, rendered by default: expansion changed WHICH articles matched,
    // so the surface says so, names the concept and its per-language members, and offers
    // one click back to the literal term. PURE (payload -> html) so it can be driven in
    // node without a browser — the render is the disclosure, so it is worth testing.
    function _crossLangNotice(cross, narrowed, capOff) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (narrowed) {
        return `<div class="hint" id="an-xlang">${esc(t("Showing only the words you typed."))} `
          + `<button type="button" class="linkish" data-on-click="_anSetExpand(true)">`
          + `${esc(t("Search the concept in every language"))}</button></div>`;
      }
      if (!cross) {
        // The cap is a lens the READER set, so its state is known here even when the
        // payload has nothing to disclose -- and a reader who turned the limit off and
        // then searched a term that touches no ring would otherwise have no way back to
        // the default, with nothing on screen to say the lens was still on.
        if (capOff) {
          return `<div class="hint" id="an-xlang">${esc(t("Searching every form of the concept."))} `
            + `<button type="button" class="linkish" data-on-click="_anSetCap(true)">`
            + `${esc(t("Limit the search to the most-mentioned forms"))}</button></div>`;
        }
        return "";
      }
      // A sentence carrying a VALUE cannot be keyed as a whole (the term and the concept
      // vary), so the FRAME is a keyable {placeholder} template and the data is
      // interpolated after translation — OOI18N.tf, the composite-string discipline.
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
        String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      const langsOf = (term) => Object.entries(term.by_language || {})
        .map(([lg, words]) => ooLabelHtml(esc(lg), esc((words || []).join(", "))))
        .join(" · ");
      // A pin that named a ring the term does not belong to. The search still ran, so the
      // only dishonest thing available is silence: the reader would be looking at results
      // for a concept they did not choose, believing they had chosen it.
      const missNote = (term) => (term.pinned_ring && !term.pin_applied)
        ? ` <span class="muted">${esc(t("The sense you chose is not one this word belongs to, so it was ignored."))}</span>`
        : "";
      const parts = [];
      for (const term of (cross.terms || [])) {
        if (term.pin_applied) {
          // R2a, answered: the reader picked this sense, so the sentence says so rather
          // than "also matched", which would read as something the app decided.
          parts.push(`<div>${esc(tf("{term}: searching the concept “{concept}”, which you chose",
            { term: term.term, concept: term.concept }))} — <span class="muted">${langsOf(term)}</span>`
            + ` <button type="button" class="linkish" data-on-click="_anClearSense(${esc(JSON.stringify(term.normalized))})">`
            + `${esc(t("Show all senses"))}</button></div>`);
        } else if (term.expanded) {
          parts.push(`<div>${esc(tf("{term} also matched as the concept “{concept}”",
            { term: term.term, concept: term.concept }))} — <span class="muted">${langsOf(term)}</span>`
            + missNote(term) + `</div>`);
        } else if (term.declined === "several-senses") {
          // The refusal is honest and, on its own, a dead end: it names the concepts and
          // leaves the reader nowhere to go. Each one is a button (R2a). The concept
          // LABEL is data -- an English identifier derived from the ring id -- so it is
          // interpolated, never keyed; only the frame around it translates.
          const picks = (term.senses || []).map((s2) =>
            `<button type="button" class="linkish"`
            + ` data-on-click="_anPickSense(${esc(JSON.stringify(term.normalized))}, ${esc(JSON.stringify(s2.ring_id))})">`
            + `“${esc(s2.concept)}”</button>`).join(" · ");
          // The full stop is INSIDE the keyed frame, so each locale ends the sentence
          // with its own punctuation ("。" in zh and ja). A literal ". " after the frame
          // drew "因此未做扩展. 搜索其中之一" (the 2026-09-26 click-through, N14).
          parts.push(`<div>${esc(tf("{term} denotes several concepts, so it was not expanded.",
            { term: term.term }))} <span class="muted">${esc(t("Search one of them:"))}</span> ${picks}`
            + missNote(term) + `</div>`);
        } else if (term.pinned_ring) {
          // No expansion and no refusal, but a pin was sent: the term touches no ring at
          // all. Nothing else in this loop would render, so the rejected choice would
          // vanish entirely.
          parts.push(`<div><span translate="no">${esc(term.term)}</span>${missNote(term)}</div>`);
        }
      }
      if (!parts.length && !capOff) return "";
      const back = cross.expanded
        ? ` <button type="button" class="linkish" data-on-click="_anSetExpand(false)">`
          + `${esc(t("Show only the words I typed"))}</button>`
        : "";
      // Q503's NOTE, both ways round. The payload says `capped` only when a cap actually
      // BIT -- so the sentence that offers to lift it comes from the payload, and the one
      // that offers to restore it comes from the reader's own lens, because with the cap
      // off there is nothing for the server to report. The two are never both drawn.
      let cap = "";
      if (cross.capped) {
        // Q503 words the disclosure with its NUMBERS ("expanded to 40 of 63 forms"), and
        // the payload carries them on every capped term; they used to reach the reader
        // only after a click on "Count each form" (N13). A frame per term, the counts
        // interpolated after translation.
        const n = (x) => (typeof fmtNum === "function" ? fmtNum(x, 0) : String(x));
        const nums = (cross.terms || []).filter((x) => x.capped
            && x.searched_forms != null && x.total_forms != null)
          .map((x) => tf("{term}: expanded to {searched} of {total} forms.",
            { term: x.term, searched: n(x.searched_forms), total: n(x.total_forms) }));
        cap = `<div class="muted">${nums.length ? esc(nums.join(" ")) + " " : ""}`
          + `${esc(cross.cap_caveat ? t(cross.cap_caveat) : "")} `
          + `<button type="button" class="linkish" data-on-click="_anSetCap(false)">`
          + `${esc(t("Search every form"))}</button></div>`;
      } else if (capOff) {
        cap = `<div class="muted">${esc(t("Searching every form of the concept."))} `
          + `<button type="button" class="linkish" data-on-click="_anSetCap(true)">`
          + `${esc(t("Limit the search to the most-mentioned forms"))}</button></div>`;
      }
      // Q509: how many articles each FORM matches. LAZY -- it is N counts over the corpus,
      // so it is a click, never part of the search. One trigger per expanded term, because
      // the endpoint answers about one term; `_anFormCounts` writes into the slot below it.
      const counts = (cross.terms || []).filter((x) => x.expanded).map((x) =>
        `<div class="muted" style="margin-top:4px">`
        + `<button type="button" class="linkish"`
        + ` data-on-click="_anFormCounts(${esc(JSON.stringify(x.term))}, ${esc(JSON.stringify(x.normalized || x.term))})"`
        + ` title="${esc(t("Counts the articles each form of the concept matches. It runs no new search on this list."))}">`
        + `${esc(t("Count each form"))}</button>`
        + `<span id="an-xforms-${esc(_anSlug(x.normalized || x.term))}"></span></div>`).join("");
      // The caveat is SERVER prose, so it goes through `t()` exactly as the Lead's own
      // caveat does in `_anRenderProvenance`. Without it the rail reads in English on a
      // page whose every other string is translated -- measured in ar/zh/ja/hi.
      //
      // Only when the search WAS widened (N13): the sentence says "this search matched
      // the concept in every language", and under a term that was declined ("so it was
      // not expanded") it stated the opposite of the line right above it. The server
      // sends it whenever the block exists, so the payload's own `expanded` decides.
      const cav = (cross.caveat && cross.expanded) ? t(cross.caveat) : "";
      return `<div class="hint" id="an-xlang"${cav ? ` title="${esc(cav)}"` : ""}>`
        + parts.join("") + counts + cap
        + ((cav || back) ? `<div class="muted">${esc(cav)}${back}</div>` : "") + `</div>`;
    }
    // A DOM-id-safe slug for a term that may be Arabic, Japanese or hyphenated. Not a
    // hash: the id has to be reproducible from the same term on the next render, and
    // collisions only matter within one notice (a handful of terms).
    function _anSlug(s) {
      return String(s == null ? "" : s).replace(/[^a-zA-Z0-9_-]/g, (c) =>
        "u" + c.codePointAt(0).toString(36));
    }
    // PURE (payload -> html), so the sentence that carries the numbers is testable without
    // a browser. THREE things it may never do, each one a way this readout could lie:
    //   * present the per-form figures as parts of a whole -- they OVERLAP (an article
    //     carrying two forms is counted under each), so the payload's caveat travels with
    //     them and the total is labelled as the distinct count;
    //   * print a 0 for a form the server could not count -- that is a different fact, and
    //     the payload marks it `unmeasured` for exactly this reason;
    //   * let the measured list read as the whole concept when the cap bit -- so
    //     "N of M forms" is stated whenever those two numbers differ.
    function _anFormCountsHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
        String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      if (!d || !Array.isArray(d.forms) || !d.forms.length) {
        return ` <span class="muted">${esc(t("No forms to count."))}</span>`;
      }
      // The app-wide shared formatter (the units/precision ruling), guarded the same way
      // the price chart above guards it -- these are integer article counts, so 0 decimals.
      const n = (x) => (typeof fmtNum === "function" ? fmtNum(x, 0) : String(x));
      const chips = d.forms.map((f) => (f.articles == null)
        ? `<span class="muted" title="${esc(f.unmeasured ? t(f.unmeasured) : t("This form could not be counted."))}">`
          + `${esc(f.form)} —</span>`
        : `<span>${esc(f.form)} <b>${esc(n(f.articles))}</b></span>`).join(" · ");
      let out = ` ${chips}`;
      if (d.total != null) {
        out += ` <span>· ${esc(tf("{n} articles in total, counted once each",
          { n: n(d.total) }))}</span>`;
      }
      if (d.total_forms != null && d.measured_forms != null && d.total_forms !== d.measured_forms) {
        out += ` <span class="muted">· ${esc(tf("{n} of {total} forms counted",
          { n: n(d.measured_forms), total: n(d.total_forms) }))}</span>`;
      }
      if (d.caveat) out += ` <span class="muted">${esc(t(d.caveat))}</span>`;
      return out;
    }
    async function _anFormCounts(term, key) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const q = new URLSearchParams({ term: String(term || "") });
      const lang = (window.OOI18N && OOI18N.current) ? OOI18N.current() : "";
      if (lang) q.set("ui_lang", lang);
      if (!_anCap) q.set("literal_cap", "false");
      // The counts must describe the SAME resolution the list ran, so the sense pins ride
      // along: without them a pinned term would be counted across every sense it has.
      Object.keys(_anSenses).forEach((k) => q.append("sense", k + ":" + _anSenses[k]));
      const id = "an-xforms-" + _anSlug(key == null ? term : key);
      const slot = $(id);
      // Row 361: the waiting line follows a language switch (ooLiveHtml); the answer is drawn over it as before.
      if (slot) ooLiveHtml(slot, () => ` <span class="muted">${esc(t("Counting…"))}</span>`);
      // The slot is looked up AGAIN when the answer lands: a redraw of the rail in the
      // meantime (a page turn, a language switch) replaced the one above. An answer that
      // lands after a NEW run (a lens change) describes the old lens and is dropped.
      const run = _anRunSeq;
      try {
        const d = await api("/api/insights/concept-forms?" + q.toString());
        if (run !== _anRunSeq) return;
        _anFormCountsLast[id] = d;
        if ($(id)) $(id).innerHTML = _anFormCountsHtml(d);
      } catch (_e) {
        // A failed count says so. Blanking the trigger would read as "there is nothing
        // to count", which is a different answer from "it could not be counted".
        if (run !== _anRunSeq) return;
        _anFormCountsLast[id] = null;
        if ($(id)) $(id).innerHTML = _anFormCountsFailedHtml();
      }
    }
    function _anFormCountsFailedHtml() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return ` <span class="muted">${esc(t("The forms could not be counted."))}</span>`;
    }
    // The per-form readouts already fetched, by slot id (null = the count failed). The
    // rail is redrawn whole on a page turn and on a LANGUAGE SWITCH, and each redraw made
    // the slot anew and EMPTY, so the numbers the reader had asked for vanished (the
    // 2026-09-27 re-walk, N-4). They describe the term under this run's lens, not the
    // page, so they survive a page turn and are dropped only by a new run (`loadAnalysis`).
    let _anFormCountsLast = {};
    function _anRefillFormSlots() {
      Object.keys(_anFormCountsLast).forEach((id) => {
        const slot = $(id);
        if (!slot || slot.innerHTML) return;
        const d = _anFormCountsLast[id];
        slot.innerHTML = d ? _anFormCountsHtml(d) : _anFormCountsFailedHtml();
      });
    }
    // THE LENS NOW RE-RUNS THE WHOLE WINDOW, and the comment above `_anExpand` used to
    // say the opposite for a good reason that has since expired: the flag was a lens on
    // the ARTICLES LIST alone, so re-running the analysis would have been wasted work.
    // It now decides which articles EVERY tab describes, so re-running only the list
    // would leave the Keywords, mind map, When/Where/Who, Links, Sentiment and Sources
    // tabs answering about the previous lens with nothing on screen to say so.
    function _anRerunForLens() {
      _anSaveLensOnTab();
      _anWriteLensToUrl();
      if (_anLastParams) loadAnalysis(_anLastParams);
      else if (_anArtParams) _anLoadArticles(_anArtParams, 0);
    }
    function _anSaveLensOnTab() {
      const tb = _anTabs.find((x) => x.id === _anActiveId);
      if (tb) { tb.lens = _anLensSeed(); _anSaveTabs(); }
    }
    function _anSetExpand(on) {
      _anExpand = !!on;
      _anRerunForLens();
    }
    // Q503's NOTE: the reader turns the 40-form fan-out cap off (and back on).
    function _anSetCap(on) {
      _anCap = !!on;
      _anRerunForLens();
    }
    // Q508's NOTE: group the SAME rows by language, or leave them interleaved by date
    // (the ruled default). A VIEW, so it re-renders the list and never re-runs a search.
    function _anSetGroupByLang(on) {
      _anGroupByLang = !!on;
      if (_anArtParams) _anLoadArticles(_anArtParams, _anArtPage || 0);
    }
    // R2a: the reader picks the sense, and the pick survives paging and re-sorting
    // because it lives in the query the list rebuilds from, not in the rendered notice.
    function _anPickSense(term, ringId) {
      if (!term || !ringId) return;
      _anSenses[term] = ringId;
      _anRerunForLens();
    }
    function _anClearSense(term) {
      if (!term) return;
      delete _anSenses[term];
      _anRerunForLens();
    }

    // A sortable column header. `field` is the /api/articles sort_by value; the arrow
    // reflects the LIVE control state, so the header row is a readout of the sort as
    // well as the way to change it.
    function _anTh(field, label) {
      const sb = $("an-adv-sort"), dr = $("an-adv-dir");
      const on = sb && sb.value === field;
      const arrow = on ? ((dr && dr.value === "asc") ? " ↑" : " ↓") : "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return `<th><button type="button" class="an-th" aria-pressed="${!!on}" `
        + `data-on-click="_anSortBy('${field}')" title="${esc(t("Sort by this column"))}">`
        + `${esc(label)}${arrow}</button></th>`;
    }
    // Q508: a language chip on EVERY row. PURE (article -> html) so it can be driven in
    // node. Three states, kept apart because they are three different facts:
    //   * the source ASSERTED a language -> show it plainly;
    //   * the source asserted nothing and the app DEDUCED one -> show it marked as
    //     deduced, with the caveat in the hover (the app's own reading, never the
    //     publisher's claim);
    //   * neither -> an em dash, never a guess and never a blank cell that reads as "en".
    function _anLangCell(a) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // `ooLangCell` and nothing else, unguarded, exactly as every other surface calls
      // it: Q302 says the CODE is what is displayed and the localised name is the hover,
      // and a local fallback that printed the raw value would be a second, quieter answer
      // to that question sitting beside the one the ruling names.
      if (a && a.language) return ooLangCell(a.language);
      if (a && a.detected_language) {
        return `<span class="muted" title="${esc(t("Language deduced offline — the source did not tag it."))}">`
          + `${ooLangCell(a.detected_language)} <span class="muted">${esc(t("deduced"))}</span></span>`;
      }
      return '<span class="muted">—</span>';
    }
    // The ruled DEFAULT is interleaved by date; this is the note's addition. It groups the
    // SAME rows that are already on screen -- it issues no request and changes no total,
    // so a reader flipping it can never end up looking at a different set.
    function _anGroupByLangControl() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // A SEGMENTED PAIR with stable labels, the same grammar the Trend tab's view
      // switch already uses -- not one button whose label flips. A flipping label has to
      // name the action ("Interleave by date") while `aria-pressed` describes the state,
      // so a screen reader announces "Interleave by date, pressed" about a view the
      // reader is not in. Two labelled options, each pressed or not, say the same thing
      // to both readers.
      const seg = (on, mode, label) => `<button type="button" class="ghost tiny${on ? " on" : ""}"`
        + ` aria-pressed="${on ? "true" : "false"}" data-on-click="_anSetGroupByLang(${mode})"`
        + ` title="${esc(t("Groups the articles already listed. It runs no new search and changes no count."))}">`
        + `${esc(label)}</button>`;
      // The ungrouped label names the order the list is REALLY in (the 2026-09-26
      // leftovers, Y8, after N4). "Interleave by date" is the ruled default and true only
      // while the list is sorted by date; with "Relevance / recency", a column sort or the
      // keyword-count sort picked, the same pressed button claimed a date order the list
      // did not have. It still only (un)groups -- the order stays the Sort by control's.
      const sb = $("an-adv-sort");
      const byDate = !_anKwSort && !!sb && sb.value === "date";
      return `<div class="row" style="gap:6px;align-items:center;margin-top:6px">`
        + _anCtlLabel(t("View"))
        + seg(!_anGroupByLang, "false", byDate ? t("Interleave by date") : t("Interleave languages"))
        + seg(_anGroupByLang, "true", t("Group by language"))
        + `</div>`;
    }
    // Groups the rendered rows under one heading per language, in DESCENDING row count so
    // the reader meets the languages this corpus actually carries first, with ties broken
    // alphabetically so two runs over one corpus produce the same order.
    function _anGroupRowsByLanguage(items, rowHtml, cards) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const buckets = new Map();
      items.forEach((a, i) => {
        // An article whose language is neither asserted nor deduced gets its OWN bucket
        // rather than being filed under a plausible one -- the grouped view must not
        // invent a language the row itself refuses to claim.
        const key = (a && a.language) || (a && a.detected_language) || "";
        if (!buckets.has(key)) buckets.set(key, []);
        buckets.get(key).push(rowHtml[i]);
      });
      const order = [...buckets.keys()].sort((x, y) => {
        const d = buckets.get(y).length - buckets.get(x).length;
        return d !== 0 ? d : String(x).localeCompare(String(y));
      });
      return order.map((k) => {
        const n = buckets.get(k).length;
        const label = k ? ooLangCell(k) : `<span class="muted">${esc(t("Language not recorded"))}</span>`;
        // A group of ONE read "spa 1 articles" (N14): a count of one takes the singular
        // key, the one form every locale has (there are no CLDR plural rules here).
        const count = _tfn(n === 1 ? "{n} article" : "{n} articles", { n: n });
        // The list view's cards are not table rows, so its heading is not one either.
        if (cards) {
          return `<div class="an-lang-group"><b>${label}</b> <span class="muted">${esc(count)}</span></div>`
            + buckets.get(k).join("");
        }
        return `<tr class="an-lang-group"><td colspan="${_AN_TABLE_COLS}"><b>${label}</b>`
          + ` <span class="muted">${esc(count)}</span></td></tr>`
          + buckets.get(k).join("");
      }).join("");
    }

    async function _anLoadArticles(p, page, run) {
      // The list renders into an-art-list, INSIDE an-articles -- the sort bar above it
      // is static markup and must survive a re-render (it is what triggered this one).
      const arts = $("an-art-list") || $("an-articles"); if (!arts) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _anArtParams = p; _anArtPage = Math.max(0, page | 0);
      // Row 361: the loading and failure lines follow a language switch (ooLiveHtml); the list is drawn over them.
      ooLiveHtml(arts, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const q = _articleQuery(p);
        q.set("limit", String(_AN_ART_PAGE));
        q.set("offset", String(_anArtPage * _AN_ART_PAGE));
        if (_anProvenance) q.set("provenance", _anProvenance);
        _anListSort(q);
        const d = await api("/api/articles?" + q.toString());
        if (run != null && run !== _anRunSeq) return;   // superseded by a newer loadAnalysis
        _anKwForCount = d.keyword_for_count || "";
        if (!_anKwForCount) _anKwSort = false;   // no keyword resolved -> no count sort
        const total = d.total || 0, pages = Math.max(1, Math.ceil(total / _AN_ART_PAGE));
        if (_anArtPage > pages - 1) return _anLoadArticles(p, pages - 1, run);   // clamp after a narrower filter
        // Retained so a LANGUAGE SWITCH can redraw the rail without re-running the
        // search: the rail's text is derived at render time (a tf() frame plus server
        // prose through t()), so the i18n DOM walker cannot reach it and it would
        // otherwise stay frozen in whichever locale painted it first -- the recorded
        // frozen-locale class, of which this would have been the next member.
        _anLastCross = {cross: d.cross_language || null,
                        narrowed: !_anExpand && !!q.get("query"),
                        capOff: !_anCap && !!q.get("query")};
        _anArtLast = { d, total, pages };
        _anDrawArticles(arts, _anArtLast);
        annotateArticleDups(p, arts);   // inline "1 voice" near-dup badges (non-blocking, PR 3)
      } catch (e) {
        if (run != null && run !== _anRunSeq) return;   // row 394: a superseded run's failure never writes
        // Same honest, rate-limit-aware message as the Search tab (search-lockout
        // fix) -- this subtab hits the SAME /api/articles endpoint, including from a
        // boot-time deep link (?corpus=/?analyze=, app-boot.js._hydrateCardCorpus),
        // so a refusal here deserves the same disclosure, not a bare exception string.
        _anArtLast = null;
        ooLiveHtml(arts, () => `<div class="note err">${esc(_articleFailureMessage(e))}</div>`);
      }
    }
    // The last /api/articles page the list drew -- see `_anRepaintArticles`.
    let _anArtLast = null;
    // THE LIST, DRAWN FROM A PAYLOAD. Split out of `_anLoadArticles` so a LANGUAGE SWITCH
    // redraws it with no request (the 2026-09-27 re-walk, N-4): every label, the tone
    // chips, the language cells' hovers, the pager and the column headers are t()/tf()
    // text composed at render time, so the i18n DOM walker could not reach them and the
    // whole list kept its first language until a reload.
    // R826 stage 4c: a text search over the corpus's several files says how many parts it searched, only when it could
    // not search them all, and says when the merged matches passed the cap. The relevance order across files can differ from one file's (R1045):
    // that is the method on hover, present whenever the corpus has several files. Plain words, never "segment" (#8).
    // Absent (an empty string) when the corpus is one file.
    // R826 stage 4c: the tabs other than Articles count over the main file only until stage 4f; with several files that is
    // said above the tabs while one of them is shown (the Articles list says its own coverage, _anSegmentsNote below).
    var _anManyParts = false;  // var: anSelectTab (above) may run before this line in some load orders
    var _anShownTab = "overview";
    function _anPaintPartsNote() {
      const el = document.getElementById("an-parts-note");
      if (!el) return;
      const show = _anManyParts && _anShownTab !== "articles";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      el.textContent = show ? t("This kind of search does not cover the other parts of your corpus yet.") : "";
      el.hidden = !show;
    }
    // Row 557: the corpus files a search could not read leave their matches out of the total, which is then a lower bound
    // ("At least N") said with this line beside it. m counts the main file too, as "Searched {n} of {m} parts" does. "" when
    // every file was read.
    function _segUnreadText(d, tf) {
      const n = Math.max(0, Number(d && d.segments_unread) || 0);
      const seg = d && d.segments;
      if (!n || !seg || typeof seg.total !== "number") return "";
      return tf("{n} of {m} corpus files could not be searched.", {n: fmtNum(n, 0), m: fmtNum(seg.total + 1, 0)});
    }
    // Row 1465: a chosen set longer than a tab keeps is cut, and the count line says so.
    function _anIdsCutText(tf) {
      const tb = _anTabs.find((x) => x.id === _anActiveId);
      const kept = tb ? tb.idsKept || (tb.ids || []).length : 0;
      if (!tb || tb.kind !== "ids" || !(tb.idsOf > kept)) return "";
      return tf("Showing the first {shown} of {total}.", {shown: fmtNum(kept, 0), total: fmtNum(tb.idsOf, 0)});
    }
    // Row 1055 (audit D4-4): a date range cannot hold an article with no publication date; how many matched everything else
    // is said on the count line (`undated_left_out` = {count, exact[, reason]}), never left silent. Empty without a range.
    function _undatedLeftOutText(d, tf) {
      const u = d && d.undated_left_out;
      if (!u || typeof u !== "object") return "";
      if (u.count == null) return tf("Articles with no publication date are left out by the date range; how many was not counted across your corpus files.");
      const n = Math.max(0, Number(u.count) || 0);
      if (!n) return "";
      return u.exact === false
        ? tf("At least {n} article(s) with no publication date also matched; the date range leaves them out.", {n: fmtNum(n, 0)})
        : tf("{n} article(s) with no publication date also matched; the date range leaves them out.", {n: fmtNum(n, 0)});
    }
    // R1044/R1045 (row 1083): the "ranked separately" line is shown (not only on hover) whenever the payload says a relevance order
    // was merged across files (`ordering.parts_statement`); every other order is exact across files and says nothing.
    function _anSegmentsNote(seg, t, TFW, ordering) {
      if (!seg || typeof seg.total !== "number" || seg.total < 1) return "";
      const parts = [];
      const partial = seg.searched < seg.total;
      if (partial) {
        // The payload counts the segment FILES; the reader's "parts" are those plus the main file, which every search reads.
        parts.push(TFW("Searched {n} of {m} parts of your corpus", {n: fmtNum(seg.searched + 1, 0), m: fmtNum(seg.total + 1, 0)}));
      }
      if (seg.capped && typeof seg.cap === "number") parts.push(TFW("Showing the first {n}.", {n: fmtNum(seg.cap, 0)}));
      const across = !!(ordering && ordering.parts_statement);
      // Row 1123: past the cap each part kept only its own best matches, so the payload names the other sentence.
      const capped = across && ordering.parts_statement !== "Ranked separately in each part of your library, so the order can differ from a single-file search; the set of results is the same.";
      const method = !across ? "" : capped
        ? t("Ranked separately in each part of your library, and only the best matches of each part were kept, so the order and which articles are shown and counted can differ from a single-file search.")
        : t("Ranked separately in each part of your library, so the order can differ from a single-file search; the set of results is the same.");
      // Two reasons a part was not searched, each said only when it applies: this kind of search does not reach it yet
      // (`not_covered`), or it could not be read (the rest).
      const notCovered = Math.max(0, Number(seg.not_covered) || 0);
      const unread = Math.max(0, seg.total - seg.searched - notCovered);
      const why = [];
      if (notCovered > 0) why.push(t("This kind of search does not cover the other parts of your corpus yet."));
      if (unread > 0) why.push(t("Your corpus is stored in several files; some could not be read for this search."));
      const hover = (partial ? why.concat(method ? [method] : []) : [method]).join(" ").trim();
      const text = parts.length ? (across ? parts.concat([method]) : parts).join(" · ") : method;
      if (!text) return "";
      return `<div class="hint muted" id="an-art-segments" title="${esc(hover)}">${esc(text)}</div>`;
    }
    function _anDrawArticles(arts, st) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const TFW = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const { d, total, pages } = st;
      _anManyParts = !!(d.segments && typeof d.segments.total === "number" && d.segments.total >= 1);
      _anPaintPartsNote();
      const kwc = _anKwForCount;
      const cross = _anLastCross || {};
      const rowHtml = (d.results || []).map((a) => {
        // Small, discrete per-article keyword count beside the title (counts only).
        const badge = (kwc && a.keyword_count != null)
          ? ` <span class="muted" style="font-size:.82em" title="${esc(t("Mentions of") + " “" + kwc + "” " + t("in this article"))}">×${a.keyword_count}</span>`
          : "";
        // The article's OWN top keyword (ruling 23/38/39), precomputed at index time.
        // A tie is SHOWN as a tie: several keywords share that count and the one named
        // is the lowest-id among them, so calling it "the" top keyword would assert a
        // ranking the count never made. An article the re-index has not reached yet has
        // no value at all -- rendered as an em dash, never as a 0, which would read as
        // "measured, and it has no keywords".
        let top = '<span class="muted">—</span>';
        if (a.top_keyword) {
          const tied = (a.top_keyword_tied_n || 1) > 1;
          const tip = tied
            ? _tfn("{n} keywords are tied at this count in this article — this is one of them, not a winner.", { n: a.top_keyword_tied_n })
            : t("This article's most-mentioned keyword, counted when it was indexed.");
          top = `<span title="${esc(tip)}">${esc(a.top_keyword)}`
            + ` <span class="muted">×${a.top_keyword_count}</span>`
            + (tied ? ` <span class="muted">${esc(t("tied"))}</span>` : "")
            + `</span>`;
        }
        // Q617: a quarantined row (only ever listed when the reader asked for them)
        // carries the reason the app set it aside, on the row itself.
        const qr = _anQuarantineNote(a);
        const words = (a.word_count != null) ? fmtNum(a.word_count, 0) : "—";
        if (_anArtView === "list") {
          return `<div class="an-card" data-aid="${a.id}"><a href="/api/articles/${a.id}/view" target="_blank" rel="noopener">`
            + `${esc(a.title) || '<span class="muted">(untitled)</span>'}</a>${badge}`
            + `<div class="an-card-meta">${esc(a.source || "")}${ooFetchedOffSiteNote(a)} · ${_anLangCell(a)} · `
            + `${ooArticleDateHtml(a)} · ${esc(TFW("{n} words", {n: words}))}${_toneChip(a)}</div>`
            + qr + `</div>`;
        }
        return `<tr data-aid="${a.id}"><td><a href="/api/articles/${a.id}/view" target="_blank" rel="noopener">`
        + `${esc(a.title) || '<span class="muted">(untitled)</span>'}</a>${badge}${qr}</td>`
        + `<td>${esc(a.source || "")}${ooFetchedOffSiteNote(a)}</td>`
        + `<td>${_anLangCell(a)}</td>`
        + `<td class="muted">${ooArticleDateHtml(a)}</td>`
        // Q615: words and tone are columns of their own, each sortable. The tone keeps
        // its caveat on hover (`_toneChip`), and an unscored article is an em dash.
        + `<td class="muted">${esc(words)}</td>`
        + `<td>${_toneChip(a) || '<span class="muted">—</span>'}</td>`
        + `<td>${top}</td></tr>`;
      });
      const rows = _anGroupByLang
        ? _anGroupRowsByLanguage(d.results || [], rowHtml, _anArtView === "list") : rowHtml.join("");
      const pager = _anArtPager(total, pages);
      // RULING 22: the "source ↗" column and the per-row Summarize / Translate buttons
      // are gone -- the reader carries both (its "Original source:" line shows the FULL
      // url, and its Summary / Translation tabs run the same local model on the same
      // article), so this is an absorption, not a removal. Nothing was lost: the bulk
      // Summarize all / Translate all actions are untouched in the export bar below.
      // Rows 1140/1141: the window's run panels say it before a run over this set.
      _anCut = (d.total_exact === false && typeof d.candidate_cap === "number")
        ? { cap: d.candidate_cap, key: anParams().toString() } : null;
      arts.innerHTML = _anArtControls(d)
        + _crossLangNotice(d.cross_language, cross.narrowed, cross.capOff)
        + `<div id="an-art-facets"></div>`
        // `an-art-total` is the ONE number a reader takes away from this list, and it
        // had no anchor: a walk trying to read it had to guess which `.hint` on the
        // surface it was, and the expansion rail above carries that class too.
        // R864 (1), row 508: past the candidate cap this is a lower bound, said as one (never a plain count).
        + `<div class="hint" id="an-art-total">${d.total_exact === false
            ? `<b>${esc(TFW("At least {n} articles", {n: fmtNum(total, 0)}))}</b>`
            : `<b>${fmtNum(total, 0)}</b> ${esc(t("Articles"))}`}${_segUnreadText(d, TFW) ? ` <span class="card-caveat" id="an-art-unread">· ${esc(_segUnreadText(d, TFW))}</span>` : ""}${_anIdsCutText(TFW) ? ` <span class="card-caveat" id="an-art-ids-cut">· ${esc(_anIdsCutText(TFW))}</span>` : ""} <span class="muted">· ${esc(t("Open an article to read it, see its original source, and summarize or translate it."))}</span></div>`
        + _anSegmentsNote(d.segments, t, TFW, d.ordering)
        // Q618: the ORDER the list is in, stated on the list itself -- a ranked list is
        // not a sample of the corpus, and the reader should not have to infer which it is.
        + _anOrderingHtml(d.ordering)
        + _advDymHtml(d.did_you_mean)
        + pager
        + `<div class="row" style="gap:12px;align-items:center;flex-wrap:wrap">`
        + _anGroupByLangControl() + _anViewControl() + `</div>`
        + (_anArtView === "list"
          ? `<div class="an-cards">${rows}</div>`
          : `<table style="margin-top:6px"><tr>`
            + _anTh("title", t("Title")) + _anTh("source", t("Source"))
            + _anTh("language", t("Language"))
            + _anTh("date", t("Published")) + _anTh("words", t("Words"))
            + _anTh("sentiment", t("Tone")) + _anTh("top_keyword", t("Top keyword"))
            + `</tr>${rows}</table>`)
        + pager;
      _anRefillFormSlots();   // the per-form counts already fetched for this lens
      _anRenderArtFacetChips();   // redraw from already-fetched facet data (sync, no network)
    }
    // Registered in app-boot's ONE `oo:langchange` listener. Only a list that is on screen
    // (its total line is drawn -- not "Loading…", not a failure) and only from the page it
    // was drawn from; the near-duplicate badges go back from the sizes already measured
    // for this corpus. Never fetches.
    function _anRepaintArticles() {
      const arts = $("an-art-list") || $("an-articles");
      if (!arts || !_anArtLast || !arts.querySelector("#an-art-total")) return;
      _anDrawArticles(arts, _anArtLast);
      const dup = _anDupSizes.get(arts);
      if (dup && _anArtParams && dup.key === _anArtParams.toString()) _anApplyDupBadges(arts, dup.sizeById);
    }
    // The catalogue cell of the analysis window's Sources table, as a PURE function of
    // one row -- extracted so it can be executed in a test rather than only grepped.
    //
    // REGION AND TAGS COMPLETE THE COLUMN (2026-09-09, second pass). The first pass at
    // this gap named "country / region / language / type / tags" as what the retired
    // #corpus-win modal showed, and then shipped three of the five. Both missing fields
    // were already on the row -- corpus_sources selects Source.region and Source.tags
    // beside the rest -- so the loss was in the renderer alone. A half-closed gap is the
    // harder kind to notice the second time, which is why this is now executable: a
    // source-text guard for "tags are rendered" passes against code that reads s.tags
    // and discards it.
    //
    // TWO-CLASS HONESTY: every field here is catalogue/source-ASSERTED (set from the
    // catalogue, a ccTLD, or the operator), never deduced from the article text. A
    // source the catalogue holds nothing for reads as an em dash, never as an empty
    // claim.
    function _anSourceCatalogHtml(s) {
      s = s || {};
      const facts = [
        s.country ? (typeof ooRegionName === "function"
          ? ooRegionName(s.country) : s.country) : null,
        s.region || null,
        s.language ? (typeof ooLangName === "function"
          ? ooLangName(s.language) : s.language) : null,
        s.source_type || null,
      ].filter(Boolean).join(" \u00b7 ");
      const tags = (s.tags && s.tags.length)
        ? s.tags.map((x) => `<span class="pill" style="font-size:11px">${esc(x)}</span>`).join(" ")
        : "";
      if (!facts && !tags) return "\u2014";
      return (facts ? esc(facts) : "")
        + (tags ? `<div style="margin-top:3px">${tags}</div>` : "");
    }
    async function loadAnalysis(p) {
      // A SUPERSEDED RUN NEVER WRITES. Two runs can overlap (a deep-linked tab spawned
      // while the restored one was loading, or a quick tab switch), and every panel below
      // is shared DOM, so whichever finished last used to paint its corpus under the other
      // tab's label (the 2026-09-26 delegated click-through, row N, P1). Each await is
      // followed by a check that this is still the newest run.
      const run = ++_anRunSeq, stale = () => run !== _anRunSeq;
      // ...and the lazy subtabs hold until this run has params of its own (see
      // `anSelectTab`). Nulled BEFORE the await below, so the window in which a click
      // could reach the previous corpus' params does not exist.
      _anLastParams = null;
      // THE BOOT RACE, measured in Chromium (2026-09-17): walking straight to an analysis
      // deep link in `hi` rendered the expansion rail's frame in ENGLISH while ar, zh and
      // ja came out translated — the analysis fetch simply beat the locale fetch, and
      // which locale loses is a matter of file size and timing. `OOI18N.ready` is the
      // promise this project added for exactly this, and it is a promise rather than an
      // event so that asking late still works.
      //
      // IT WAITS FIRST, BEFORE ANYTHING READS THE LOCALE. The wait originally sat a few
      // lines lower, which fixed the frame text it was written for and left the two
      // readers ABOVE it unguarded: `t` captured the fallback, and -- the one that
      // reaches the server -- `_anApplyLens` read `OOI18N.current()` too early and built
      // the params for EVERY tab with no `ui_lang`. The second Chromium walk caught it as
      // `hi` issuing the trend request TWICE (once bare, once with the locale) where the
      // other four locales issued it once: the reader's first chart described a
      // resolution computed without their language, and a repaint quietly replaced it.
      try { if (window.OOI18N && OOI18N.ready) await OOI18N.ready; } catch (_e) { /* never block a render */ }
      if (stale()) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Q501/Q516: apply the lens ONCE, here, to the params EVERY tab below reads -- the
      // keywords chips, the mind map's graph, When/Where/Who, Links, Sentiment, Sources
      // and the lazy Trend/Related/Competitive renderers that read `_anLastParams`.
      // Before this the lens travelled only through `_articleQuery`, so flipping the
      // toggle changed the Articles tab and left every other tab describing a different
      // concept while looking like one view.
      p = _anApplyLens(new URLSearchParams(p));
      const kw = $("an-keywords"), arts = $("an-art-list") || $("an-articles");
      ooLiveHtml(kw, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      ooLiveHtml(arts, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      _anProvenance = ""; _anKwSort = false; _anKwForCount = "";   // fresh corpus -> reset the Articles-list lenses
      _anPaintExportShow();
      _anArtFacetSel = { source: "", language: "" };   // fresh corpus -> reset the staged facet selection too
      _anLastParams = p; _anTrend.key = null; _anRelated.key = null; _anCompetitive.key = null;   // a new analysis run -> the lazy subtabs refetch on next show
      _anFormCountsLast = {}; _anPanelsLast = {};   // a new run's panels repaint only from its own payloads
      // The Overview is the landing subtab. select("overview") runs BEFORE this params
      // exists (anSelectTab returns early without them), so without this line an analysis
      // opened onto Overview drew the launcher text -- or nothing -- until another subtab
      // was visited and left. Explore puts that panel under a search the reader just ran.
      if ($("an-overview") && $("an-overview").style.display !== "none") setTimeout(() => renderAnOverview(p), 0);
      if ($("an-trend") && $("an-trend").style.display !== "none") setTimeout(() => renderAnTrend(p), 0);
      if ($("an-related") && $("an-related").style.display !== "none") setTimeout(() => renderAnRelated(p), 0);
      if ($("an-competitive") && $("an-competitive").style.display !== "none") setTimeout(() => renderAnCompetitive(p), 0);
      if ($("an-papers") && $("an-papers").style.display !== "none" && typeof renderAnPapers === "function") setTimeout(() => renderAnPapers(p), 0);
      _toggleAnPrice();   // commodity overlay: show + render the Price subtab, or hide it
      try {
        const d = await api("/api/insights/corpus-keywords?" + p.toString() + tgtLangParam());
        if (stale()) return;
        _anKwData = d; _anKwHost = kw;   // stash for the tentative-fill action
        anRenderKwChips();
        loadAnContext(p, run);   // S4.4: term-in-context concordance under the chips (progressive)
      } catch (e) { if (stale()) return; kw.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
      // Mindmap: a deterministic radial keyword-association graph seeded on the
      // TOP keyword of the matched set (KEYWORDS ARE CORPORA). Self-contained
      // renderer — never touches the Insights mind-map state. Window params pass
      // through (the /graph endpoint accepts start/end/days, like _mmWindowQS).
      const mm = $("an-mindmap");
      ooLiveHtml(mm, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const dk = await api("/api/insights/corpus-keywords?" + p.toString());
        if (stale()) return;
        const top = (dk.terms && dk.terms.length) ? dk.terms[0].term : null;
        if (!top) {
          ooLiveHtml(mm, () => `<div class="muted">${esc(t("No strong associations yet."))}</div>`);
        } else {
          // an-mindmap-wrong-corpus-scope (P1): clone the analysis window's OWN scope
          // (article_ids, or query/source/language/date-range) instead of a fresh,
          // scope-less params object — else the mindmap silently reverted to a
          // corpus-wide keyword graph for every seeded/searched analysis.
          const gp = new URLSearchParams(p);
          gp.set("level", "keyword"); gp.set("term", top); gp.set("hops", "2");
          // Kept WITHOUT the label language, so a language switch re-asks for the same
          // scope in the new one (`anMindmapRepaint`).
          _anMM.gp = gp.toString();
          gp.set("target_lang", uiLangCode());
          // Q512: the Concept view's own payload, fetched beside the graph and keyed on
          // the TYPED term rather than on the corpus's top keyword -- "the ring" means
          // the ring of the word the reader searched, not of whatever happens to be
          // most frequent in the result set. Best-effort: the map still draws without it,
          // and the Concept button simply does not appear.
          const _ct = (p.get && p.get("query")) || top;
          const cq = new URLSearchParams({ term: String(_ct) });
          ["ui_lang", "literal_cap"].forEach((k) => {
            const v = p.get(k); if (v != null) cq.set(k, v);
          });
          (p.getAll ? p.getAll("sense") : []).forEach((v) => cq.append("sense", v));
          const [g, cm] = await Promise.all([
            api("/api/insights/graph?" + gp.toString()),
            api("/api/insights/concept-map?" + cq.toString()).catch(() => null),
          ]);
          if (stale()) return;
          _anMM.arms = cm;
          renderAnMindmap(g, mm);
        }
      } catch (e) {
        if (stale()) return;
        if (!(e && e.notRead && ooKwNotRead(mm, e, () => _anMindmapReadNow(mm)))) mm.innerHTML = `<div class="note err">${esc(e.message)}</div>`;
      }
      _anLoadArticles(p, 0, run);   // paginated Articles list — Prev/Next + "Page X of Y", above + below
      _anLoadArtFacets(p, run);   // sources/languages present in this corpus, with counts (item 3 facet controls)
      // When/Where/Who deduced across the matched articles, as CLICKABLE FACETS:
      // clicking a value narrows the corpus to the articles that mention it (the drill
      // that makes a facet co-equal with the text query). Counts only, never confirmed.
      try {
        const d = await api("/api/insights/corpus-www?" + p.toString());
        if (stale()) return;
        _anPanelsLast.www = d;
        $("an-www").innerHTML = anNotCountedYetHtml(d) + _anWwwHtml(d);
      } catch (e) { if (stale()) return; $("an-www").innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
      // Links: outbound URLs SHARED by 2+ of the matched articles (shared-origin
      // structure; convergence is corroboration only when paths are independent).
      try {
        const d = await api("/api/links/corpus?" + p.toString());
        if (stale()) return;
        _anPanelsLast.links = d;
        $("an-links").innerHTML = anNotCountedYetHtml(d) + _anLinksHtml(d);
      } catch (e) { if (stale()) return; $("an-links").innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
      // Sentiment: distribution of the STORED per-article VADER tone over the set,
      // with the English-lexicon limitation disclosed (non-English scores unreliable).
      try {
        const d = await api("/api/insights/corpus-sentiment?" + p.toString());
        if (stale()) return;
        _anPanelsLast.sentiment = d;
        $("an-sentiment").innerHTML = anNotCountedYetHtml(d) + _anSentimentHtml(d);
      } catch (e) { if (stale()) return; $("an-sentiment").innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
      // Sources: how each source covers the matched set -- volume, mean tone, span,
      // and the catalogue facts the source ASSERTS about itself.
      // Coverage, never credibility; no ranking (ordered by volume only).
      //
      // THE CATALOGUE COLUMN CLOSES AN ABSORPTION GAP (2026-09-09). index.html's
      // retirement note says every subtab of the retired #corpus-win modal is
      // "covered by the ONE #an window (a strict superset)". For Sources it was
      // not: the modal's version showed each source's country / region / language
      // / type / tags, and this one showed name, volume, tone and span only. So a
      // capability the consolidation promised to keep was quietly dropped.
      // It costs no extra request -- corpus_sources() already joins Source and
      // groups by Source.id, so the fields ride on the row it had already read.
      // TWO-CLASS HONESTY, unchanged from the modal: every field here is
      // catalog/source-ASSERTED (set from the catalogue, a ccTLD, or the
      // operator), never deduced from the text, and a source the catalogue holds
      // nothing for reads as an em dash rather than as an empty claim.
      try {
        const d = await api("/api/insights/corpus-sources?" + p.toString());
        if (stale()) return;
        _anPanelsLast.sources = d;
        $("an-sources").innerHTML = anNotCountedYetHtml(d) + _anSourcesHtml(d);
      } catch (e) { if (stale()) return; $("an-sources").innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
    }
    // The payloads the Links, Sentiment and Sources panels last drew, so a LANGUAGE
    // SWITCH redraws them with no request (the 2026-09-27 re-walk, N-4): their labels and
    // headers are t() text composed at render time, which the i18n DOM walker cannot
    // reach, so a panel drawn in English stayed English after a switch. Emptied by each
    // new run, so a panel still loading is never painted over with the previous corpus.
    let _anPanelsLast = {};
    // R830 group D: an analysis figure counts only the matched articles the junk screening has
    // reached; the Articles list beside it still shows every result. The payload says how many it
    // left out (``not_counted_yet``) and this line says so, inside the panel, so a copy or an enlarged
    // view of the panel carries it too. Nothing at 0.
    // R832 (row 421): the second reason, beside it and never the same article twice (the server counts it over the results the
    // figure DOES count): ``not_analysed_yet``, the results the re-index has not finished, which the figure may count only in part.
    function anNotCountedYetHtml(d) {
      const n = d && typeof d.not_counted_yet === "number" ? d.not_counted_yet : 0;
      const na = d && typeof d.not_analysed_yet === "number" ? d.not_analysed_yet : 0;
      if (n <= 0 && na <= 0) return "";
      const i18n = window.OOI18N || null;
      const F = (i18n && i18n.tf) ? i18n.tf
        : ((s2, v) => String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const T = (i18n && i18n.t) ? i18n.t : ((x) => x);
      const num = (x) => (typeof fmtNum === "function") ? fmtNum(x, 0) : String(x);
      let html = "";
      if (n > 0) {
        html += `<div class="hint an-not-counted" title="${esc(T("These results were imported and the junk screening has not reached them yet. The list shows them; this figure leaves them out until they are screened, which happens in the background after an import."))}">`
          + `${esc(F("{n} of these results not counted yet", {n: num(n)}))}</div>`;
      }
      if (na > 0) {
        html += `<div class="hint an-not-analysed" title="${esc(T("Imported articles the re-index has not finished yet. They are readable and searchable, but some or all of their keywords, dates, places and people may not be there yet, so the analyses may leave them out or count them only in part until it does."))}">`
          + `${esc(F("{n} of these results not analysed yet", {n: num(na)}))}</div>`;
      }
      return html;
    }
    // THE THREE CAVEATS ARE FIXED SERVER SENTENCES, so each is keyed x12 and goes through
    // t() -- appended verbatim they read in English in every locale, beside labels that
    // were translated (the 2026-09-27 re-walk, N-2). A caveat that holds a translation
    // and still shows English is the informed-consent non-negotiable failing quietly.
    // When/Where/Who from its payload: the chips AND the facet list the drill reads, so a
    // redraw after a language switch (N-4) rebuilds the same indices from the same payload.
    function _anWwwHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      _anFacets = {
        // S05-03 (Q415): a person or organisation on the ladder shows the item's label in
        // the reader's language, and the hover says it is a translation of which name and
        // which Wikidata item; the drill still sends the name the text used.
        who: ((d.who && d.who.entities) || []).map((e) => ({
          facet: "entity", value: e.name,
          label: (e.translation_tier === "verified" && e.translation) ? e.translation : e.name,
          hover: entityLadderHoverText(e), qid: e.qid || "",
          sub: e.class || "", n: e.articles})),
        // S05-03: a place the gazetteer resolves into a Place shows its name in the
        // reader's language (Q827: OSM first, Wikidata second) -- the DRILL still sends the
        // mention's own name, so the facet narrows exactly as before.
        where: ((d.where && d.where.places) || []).map((pl) => ({
          facet: "place", value: pl.name, label: pl.place_name || pl.name,
          nameSource: pl.place_name_source || "", placeId: pl.place_id || "",
          hover: (!pl.place_id && pl.place_reason) ? placeUnresolvedText(pl.place_reason) : "",
          mention: {name: pl.name, country: pl.country || null, kind: pl.kind || null},
          sub: pl.country ? ooCountryCode(pl.country) : "", n: pl.articles})),
        when: ((d.when && d.when.years) || []).map((yr) => ({
          facet: "when", value: String(yr.year), label: String(yr.year),
          sub: "", n: yr.articles})),
      };
      const chips = (group) => {
        const items = _anFacets[group];
        if (!items.length) return `<span class="muted">—</span>`;
        return items.map((it, i) => {
          // The name's SOURCE rides the hover (Q827), layered, never hidden: which source
          // spoke, or that neither did and the local name is shown.
          const src = (it.nameSource ? " · " + placeNameSourceText(it.nameSource) : "")
            + (it.hover ? " · " + it.hover : "");
          const chip = `<button type="button" class="chip an-facet" data-on-click="branchByFacet('${group}',${i})" `
            + `title="${esc(t("Narrow the corpus to articles that mention this") + " — " + it.value + src)}">`
            + `<span data-i18n-dyn dir="auto">${esc(it.label)}</span>${it.sub ? ` <span class="muted">(${esc(it.sub)})</span>` : ""}`
            + ` <span class="muted">· ${it.n}</span></button>`;
          // S05-11 S4: a person or organisation whose name resolves to ONE Wikidata item
          // opens that item's dossier; a name several items share gets none.
          if (group === "who" && it.qid) {
            return chip + `<button type="button" class="chip an-dossier" data-who-i="${i}" `
              + `aria-label="${esc(t("Open the dossier"))}" title="${esc(t("Open the dossier") + " — " + it.qid)}">&#9636;</button>`;
          }
          // A place the gazetteer resolves gets its card; one it cannot resolve gets none,
          // rather than a card about a place nobody identified.
          if (group !== "where" || !it.placeId) return chip;
          return chip + `<button type="button" class="chip an-place-card" data-place-i="${i}" `
            + `aria-label="${esc(t("Open the place card"))}" title="${esc(t("Open the place card"))}">&#9678;</button>`;
        }).join(" ");
      };
      // Row 397 (anti-capping): a column cut to its biggest values says how many the
      // matched set holds -- the same x12 line as the Sources table (row 395). An older
      // payload without ``total`` says nothing rather than guess.
      const cut = (f, shown) => (f && f.truncated && f.total != null)
        ? `<div class="hint muted">${esc(_tfn("{shown} of {total} shown.", { shown: fmtNum(shown, 0), total: fmtNum(f.total, 0) }))}</div>`
        : "";
      const col = (title, group, f) =>
        `<div style="min-width:200px;flex:1"><div class="vsect">${esc(title)}</div>`
        + `<div class="an-facet-row" style="display:flex;flex-wrap:wrap;gap:6px;margin:4px 0">`
        + `${chips(group)}</div>${cut(f, _anFacets[group].length)}</div>`;
      // A fixed server sentence, keyed x12 like the Links / Sentiment / Sources caveats
      // below (the 2026-09-27 re-walk, N-2) -- verbatim it read English everywhere.
      return `<div class="hint muted">${esc(d.caveat ? t(d.caveat) : "")} `
        + `${esc(t("Click a value to narrow the corpus to articles that mention it."))}</div>`
        + `<div style="display:flex;gap:28px;flex-wrap:wrap;margin-top:8px">`
        + col(t("Who"), "who", d.who) + col(t("Where"), "where", d.where)
        + col(t("When"), "when", d.when) + `</div>`;
    }
    function _anLinksHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // THE INDEPENDENCE READOUT, per row. The retired #corpus-win modal showed a
      // distinct-SOURCE count beside the distinct-ARTICLE count and said, for each
      // link, which of the two situations it was in; this view showed the article
      // count alone under one blanket caveat, which reads the same for five articles
      // from one outlet as for five from five. That is the difference between echo
      // and corroboration, so it is stated per link, in the reader's language, from
      // the endpoint's machine-readable verdict rather than from server prose.
      const indep = (it) => it.independence === "distinct_sources"
        ? `<span class="pill" title="${esc(t("Every citing article comes from a different outlet, so the citations are as many paths as they appear to be. They may still share an upstream origin this view cannot see."))}">${esc(t("distinct outlets"))}</span>`
        : `<span class="pill warn" title="${esc(t("The citing articles do not come from as many outlets as there are citations — one outlet cites this page more than once, or only one outlet does. Their agreement is one path, not independent confirmation."))}">${esc(t("one path"))}</span>`;
      const rows = (d.items || []).map((it) =>
        `<tr><td>${extLink(it.sample_url || it.normalized_url, esc(it.domain || it.link_text || it.normalized_url), "", "")}</td>`
        + `<td style="text-align:right;font-variant-numeric:tabular-nums">${it.citations}</td>`
        + `<td style="text-align:right;font-variant-numeric:tabular-nums">${it.citing_sources}</td>`
        + `<td>${indep(it)}</td></tr>`).join("");
      return `<div class="hint muted">${esc(d.caveat ? t(d.caveat) : "")}</div>`
        + (rows
          ? `<table class="data" style="margin-top:8px"><thead><tr><th>${esc(t("Link"))}</th>`
            + `<th style="text-align:right" title="${esc(t("How many distinct matched articles cite this link — an exact count, never a score."))}">${esc(t("Cited by"))}</th>`
            + `<th style="text-align:right" title="${esc(t("How many distinct sources those citing articles come from. This is the ceiling on how many independent paths the citations could represent."))}">${esc(t("Citing sources"))}</th>`
            + `<th title="${esc(t("Whether the citations come from as many outlets as there are citations. Structure only — never a credibility judgement."))}">${esc(t("Independence"))}</th></tr></thead><tbody>${rows}</tbody></table>`
            + _anLinksCutHtml((d.items || []).length, d.items_total)
          : `<div class="muted" style="margin-top:8px">${esc(t("No links shared by 2+ matched articles."))}</div>`)
        // Row 99: an outlet's own footer links (an app badge, a subscription page) are listed apart, with
        // the counts that put them there -- never dropped from the view without a word.
        + _anFurnitureHtml(d.furniture_items || [], t, d.furniture_total)
        // The WHOLE-corpus citation graph as a file (R684, Lane M): /api/links/export.graphml
        // and .json had no button. It sits under this table because that is where a reader
        // looks for links, and its caveat says loudly that it is NOT this analysis's set.
        // Same-origin downloads: no network call, nothing leaves the machine.
        + `<div class="an-graph-export" style="margin-top:12px">`
        + `<b>${esc(t("Download the citation graph of your whole corpus"))}</b> `
        // R1046 (row 1090): fetched, not plain links, so a refusal (a library stored in several parts) shows its reason
        // in the reader's language instead of saving the error as the file.
        + `<button type="button" class="btnlike tiny" data-graph-url="/api/links/export.graphml" data-graph-name="citation-graph.graphml" `
        + `title="${esc(t("GraphML opens in Gephi, yEd or NetworkX."))}">GraphML</button> `
        + `<button type="button" class="btnlike tiny" data-graph-url="/api/links/export.json" data-graph-name="citation-graph.json">JSON</button>`
        + `<p class="hint" data-graph-why hidden></p>`
        + `<p class="card-caveat" style="margin:4px 0 0">${esc(t("This file covers your whole corpus, not only this analysis: each stored article and the sites it links to. It keeps the 2,000 most-cited sites and at most 2,000 of their articles. Links counted, never a credibility score."))}</p>`
        + `</div>`;
    }
    // R1046 (row 1090): the citation-graph downloads (buttons above), one delegated listener for every render.
    if (!window._anGraphExportWired) {
      window._anGraphExportWired = true;
      document.addEventListener("click", async (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest("[data-graph-url]") : null;
        if (!btn) return;
        ev.preventDefault();
        const box = btn.closest(".an-graph-export");
        const why = box ? box.querySelector("[data-graph-why]") : null;
        if (why) { why.hidden = true; why.textContent = ""; }
        btn.disabled = true;
        try {
          const res = await fetch(btn.getAttribute("data-graph-url"), {credentials: "same-origin"});
          if (!res.ok) {
            let data = null;
            try { data = await res.json(); } catch (_) { /* a non-JSON error body */ }
            throw new Error(_apiErrorMessage(data, res));
          }
          const blob = await res.blob();
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url; a.download = btn.getAttribute("data-graph-name") || "citation-graph";
          document.body.appendChild(a); a.click(); a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 30000);
        } catch (e) {
          if (why) { why.textContent = (e && e.message) || String(e); why.hidden = false; }
        } finally { btn.disabled = false; }
      });
    }
    // Row 404 (anti-capping): a Links list cut at its limit says how many there are in all.
    // An older payload without the total says nothing.
    function _anLinksCutHtml(shown, total) {
      if (typeof total !== "number" || total <= shown) return "";
      return `<div class="hint muted" style="margin-top:6px">`
        + `${esc(_tfn("{shown} of {total} shown.", { shown: fmtNum(shown, 0), total: fmtNum(total, 0) }))}</div>`;
    }
    function _anFurnitureHtml(items, t, total) {
      if (!items.length) return "";
      const all = (typeof total === "number" && total > items.length) ? total : items.length;
      const li = items.map((it) =>
        `<li>${extLink(it.sample_url || it.normalized_url, esc(it.domain || it.link_text || it.normalized_url), "", "")}`
        + ` <span class="muted">· ${esc(_tfn("carried by {n} articles", { n: String(it.carried_by) }))}</span></li>`).join("");
      return `<details class="an-furniture" style="margin-top:8px"><summary class="muted" style="cursor:pointer" `
        + `title="${esc(t("A link counts as an outlet's page furniture (a footer, app or subscription link) when at least half of the articles stored from that source carry it, and the source has at least 20 stored articles. Measured on your corpus."))}">`
        + `${esc(_tfn("{n} link(s) that one outlet carries on most of its pages (its page furniture) are not counted as citations", { n: String(all) }))}</summary>`
        + `<ul style="margin:6px 0 0">${li}</ul>${_anLinksCutHtml(items.length, total)}</details>`;
    }
    function _anSentimentHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const cav = `<div class="hint muted">${esc(d.caveat ? t(d.caveat) : "")}</div>`;
      if (!d.n_scored) {
        return cav + `<div class="muted" style="margin-top:8px">${esc(t("No tone scores in this set."))}</div>`;
      }
      const lab = d.labels || {};
      const LK = { positive: "Positive", neutral: "Neutral", negative: "Negative" };
      const keys = ["positive", "neutral", "negative"].filter((k) => k in lab)
        .concat(Object.keys(lab).filter((k) => !(k in LK)));
      const rows = keys.map((k) => {
        const pct = Math.round((100 * lab[k]) / d.n_scored);
        return `<div style="display:flex;justify-content:space-between;max-width:320px">`
          + `<span>${esc(LK[k] ? t(LK[k]) : k)}</span><span class="muted">${lab[k]} · ${ooLtrIsolate(pct + "%")}</span></div>`;
      }).join("");
      const engPct = Math.round((100 * d.english_scored) / d.n_scored);
      // The reader's own separator, through the ONE keyed label frame (N-5).
      return cav + `<div style="margin-top:8px">${rows}</div>`
        + `<div class="muted" style="margin-top:8px">${ooLabelHtml(esc(t("Mean tone")), esc(String(d.mean_score)))}`
        + ` · n=${d.n_scored}/${d.n_articles} · `
        + `${ooLabelHtml(esc(t("English-scored (reliable)")), `${d.english_scored} (${ooLtrIsolate(engPct + "%")})`)}</div>`;
    }
    // Row 395 (anti-capping): the sources table is cut to its biggest rows (40 here, 200
    // in Competitive), and a cut table that says nothing reads as the corpus's whole
    // coverage. The server counts every source in the set; when it holds more than the
    // table shows, one line says so. Nothing when the table is whole, or when the payload
    // predates the count.
    function _anSourcesCutHtml(d) {
      if (!d || !d.truncated || d.sources_total == null) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const shown = (d.sources || []).length;
      // The total counts feeds (rows of the sources list), never outlets; the server's own
      // sentence says so beside it (R146 (b)), keyed x12.
      return `<div class="hint muted" style="margin-top:6px">`
        + `${esc(_tfn("{shown} of {total} shown.", { shown: fmtNum(shown, 0), total: fmtNum(d.sources_total, 0) }))}`
        + `${d.sources_note ? " " + esc(t(d.sources_note)) : ""}</div>`;
    }
    function _anSourcesHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = (d.sources || []).map((s) => {
        const span = (s.first && s.last) ? ooLtrIsolate(`${ooIsoDate(s.first)} – ${ooIsoDate(s.last)}`) : "—";
        const tone = (s.mean_tone === null || s.mean_tone === undefined) ? "—" : s.mean_tone;
        return `<tr><td>${esc(s.name || s.domain || "")}</td>`
          + `<td style="text-align:right;font-variant-numeric:tabular-nums">${s.articles}</td>`
          + `<td style="text-align:right;font-variant-numeric:tabular-nums">${tone}</td>`
          + `<td class="muted">${esc(span)}</td>`
          + `<td class="muted">${_anSourceCatalogHtml(s)}</td></tr>`;
      }).join("");
      return `<div class="hint muted">${esc(d.caveat ? t(d.caveat) : "")}</div>`
        + (rows
          ? `<table class="data" style="margin-top:8px"><thead><tr><th>${esc(t("Source"))}</th>`
            + `<th style="text-align:right">${esc(t("Articles"))}</th>`
            + `<th style="text-align:right">${esc(t("Mean tone"))}</th><th>${esc(t("Span"))}</th>`
            + `<th title="${esc(t("Stated by the source catalog (asserted, not deduced from text)."))}">${esc(t("Catalog"))}</th></tr></thead>`
            + `<tbody>${rows}</tbody></table>` + _anSourcesCutHtml(d)
          : `<div class="muted" style="margin-top:8px">${esc(t("No sources in this set."))}</div>`);
    }
    // Registered in app-boot's ONE `oo:langchange` listener, beside `_anRepaintXLang`.
    // Redraws, from what each surface already holds and NEVER with a request, the analysis
    // panels whose words are composed at render time (the 2026-09-27 re-walk, N-4): the
    // Articles list, an open Trend chart, the Overview tiles, and the When/Where/Who, Links,
    // Sentiment, Sources, Related and Competitive panels. Each only when it is actually
    // drawn -- a panel showing "Loading…" or a failure keeps it, and one never opened
    // stays empty.
    function _anRepaintOnLangChange() {
      _exploreSync();   // Explore's "whose analysis is this" line, from state
      _anRepaintArticles();
      // The Trend chart measures its host, so it is redrawn only while it is SHOWN; a
      // hidden one redraws itself from the same cache when its subtab is next opened.
      const tr = $("an-trend");
      if (tr && tr.offsetParent !== null && $("an-trend-chart") && (_anTrend.counts || []).length) drawAnTrend();
      const _nc = (draw) => (d) => anNotCountedYetHtml(d) + draw(d);
      [["an-www", "www", _nc(_anWwwHtml)], ["an-links", "links", _nc(_anLinksHtml)],
       ["an-sentiment", "sentiment", _nc(_anSentimentHtml)], ["an-sources", "sources", _nc(_anSourcesHtml)],
       ["an-competitive", "competitive", (d) => anNotCountedYetHtml(d.cs) + _anCompetitiveHtml(d.cs, d.fr, d.query)]].forEach(([id, k, draw]) => {
        const el = $(id), d = _anPanelsLast[k];
        if (el && d) el.innerHTML = draw(d);
      });
      // The Overview keeps its own cache key, so its payload is matched against that key.
      const ov = $("an-overview");
      if (ov && _anOverviewLast && ov.dataset.done === "1" && _anOverviewLast.key === _anOverviewKey)
        ov.innerHTML = _anOverviewHtml(_anOverviewLast);
      // Related keeps what the reader ticked and unfolded: its checkboxes feed the Branch
      // action, so a language switch must not quietly drop a selection.
      const rel = $("an-related"), rd = _anPanelsLast.related;
      if (rel && rd && rel.dataset.done === "1") {
        const ticked = Array.from(rel.querySelectorAll(".an-rel-pick:checked"))
          .map((cb) => cb.dataset.kind + cb.dataset.idx);
        const open = Array.from(rel.querySelectorAll("details")).map((d) => d.open);
        rel.innerHTML = _anRelatedHtml(rd.cd, rd.ld);
        rel.querySelectorAll(".an-rel-pick").forEach((cb) => { cb.checked = ticked.includes(cb.dataset.kind + cb.dataset.idx); });
        rel.querySelectorAll("details").forEach((d, i) => { d.open = !!open[i]; });
        anRelUpdateSel();
      }
    }

    // Source-competitive subtab — ported from the retired #corpus-win modal into the
    // #an flagship (batch F item 4, the ONE capability the modal had that #an lacked;
    // absorption so the two-window consolidation loses nothing). How each source
    // APPROACHES this corpus, side by side: VOLUME (exact article count) + TONE (VADER
    // mean/label) + TIMING (first→last span) from /api/insights/corpus-sources (scoped
    // to the #an corpus, article_ids OR query, via _resolve_corpus) + distinctive
    // EMPHASIS terms from /api/framing (query-only, so shown when a query defines the
    // corpus and honestly absent for an article-set corpus — never wrong data). Rows
    // are ordered by volume ONLY — a DESCRIPTIVE comparison of divergence, never a
    // ranking, a winner or a composite score. Tone carries the VADER English-only
    // disclosure. n=1 ⇒ "nothing to compare". Lazy (rendered on show), cached per
    // corpus. Reuses EXISTING endpoints — no new backend.
    async function renderAnCompetitive(p) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("an-competitive"); if (!host) return;
      p = p || _anLastParams;
      if (!p) { ooLiveHtml(host, () => `<div class="muted">${esc(t("Open the analysis from a keyword or a search first."))}</div>`); return; }
      const key = p.toString();
      if (_anCompetitive.key === key) return;   // already rendered for this corpus
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);   // row 361: follows a language switch until the result is drawn over it
      const query = p.get("query");   // framing is query-only; absent for an article-set corpus
      let cs, fr;
      try {
        [cs, fr] = await Promise.all([
          api("/api/insights/corpus-sources?" + p.toString() + "&limit=200"),
          query ? api("/api/framing?query=" + encodeURIComponent(query)).catch(() => null) : Promise.resolve(null),
        ]);
      } catch (e) {
        if (_anLastParams && _anLastParams.toString() !== key) return;   // row 394: same rule on the failure path
        host.innerHTML = `<div class="note err">${esc(e.message)}</div>`; return;
      }
      // A NEWER RUN OVER ANOTHER CORPUS OWNS THE PANEL (its own render is on the way).
      if (_anLastParams && _anLastParams.toString() !== key) return;
      _anPanelsLast.competitive = { cs, fr, query };
      host.innerHTML = anNotCountedYetHtml(cs) + _anCompetitiveHtml(cs, fr, query);
      _anCompetitive.key = key;   // cache AFTER a successful render (retry on error)
    }
    // The Competitive tab from its two payloads, so a LANGUAGE SWITCH redraws it with no
    // request (the 2026-09-27 re-walk, N-4) -- the not-a-ranking line, the headers and
    // both caveats (the sources one and /api/framing's, keyed x12 for N-2) are t() text.
    function _anCompetitiveHtml(cs, fr, query) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = (cs && cs.sources) || [];
      if (!rows.length) return `<div class="muted">${esc(t("No sources for this corpus yet."))}</div>`;
      if (rows.length === 1) return `<div class="muted">${esc(t("Only one source in this corpus — nothing to compare."))}</div>`;
      const byName = {}; ((fr && fr.framing) || []).forEach(f => { if (f.source) byName[f.source] = f; });
      const fmt = (n) => fmtNum(n || 0, 0);
      // Row 395: the corpus span is the server's, read over EVERY matched article. Taken
      // from the rows it was the span of the sources that made the cut, under a label that
      // says corpus. The rows are only a fallback for a payload that predates the field.
      const firsts = rows.map(r => r.first).filter(Boolean).sort();
      const lasts = rows.map(r => r.last).filter(Boolean).sort();
      const hasSpan = cs && ("corpus_first" in cs);
      const corpusFirst = hasSpan ? cs.corpus_first : (firsts[0] || null);
      const corpusLast = hasSpan ? cs.corpus_last : (lasts[lasts.length - 1] || null);
      const day = (s) => ooIsoDate(s);
      const tonePill = (label, val) => {
        if (val == null) return `<span class="muted">—</span>`;
        const cls = label === "positive" ? "ok" : label === "negative" ? "err" : "";
        const lab = label === "positive" ? t("Positive") : label === "negative" ? t("Negative")
          : label === "neutral" ? t("Neutral") : (label || "");
        return `<span class="pill ${cls}">${esc(lab)} ${val.toFixed(2)}</span>`;
      };
      const chips = (arr) => (arr || []).slice(0, 6).filter(Boolean)
        .map(x => `<span class="pill" style="font-size:11px">${esc(x)}</span>`).join(" ");
      const notRanking = t("Descriptive comparison — how these sources DIFFER, never a ranking or a credibility judgement. Rows are ordered by volume only (most-covering first); there is no winner and no composite score.");
      const emphasisNA = query ? (fr ? t("No distinctive terms.") : t("Needs the [analysis] extra."))
        : t("Distinctive terms need a keyword/search corpus (not an article set).");
      const body = rows.map(r => {
        const f = byName[r.name] || {};
        const emphasis = (f.top_terms && f.top_terms.length) ? chips(f.top_terms)
          : `<span class="muted" style="font-size:12px">${esc(emphasisNA)}</span>`;
        // real value, never invented -- and never the WRONG denominator: see the sibling
        // renderer above. A framing row that honestly reports no tone renders the em-dash
        // rather than borrowing corpus-sources' whole-set mean.
        const hasFraming = Object.prototype.hasOwnProperty.call(byName, r.name);
        const toneVal = (f.avg_tone != null) ? f.avg_tone : (hasFraming ? null : r.mean_tone);
        const toneLbl = f.tone_label || null;
        const span = (r.first && r.last) ? `${esc(day(r.first))} → ${esc(day(r.last))}` : `<span class="muted">—</span>`;
        return `<tr style="border-bottom:1px solid var(--line)">
          <td style="padding:5px 8px"><b style="font-size:13px">${esc(r.name || r.domain || "—")}</b>${r.domain ? `<div class="muted" style="font-size:11px">${esc(r.domain)}</div>` : ""}</td>
          <td style="text-align:right;padding:5px 8px">${fmt(r.articles)}</td>
          <td style="padding:5px 8px">${tonePill(toneLbl, toneVal)}</td>
          <td style="padding:5px 8px;white-space:nowrap;font-size:12px">${span}</td>
          <td style="padding:5px 8px">${emphasis}</td>
        </tr>`;
      }).join("");
      return         `<div class="hint" title="${esc(t("How each source APPROACHES this concept, side by side: volume (exact article count), tone (VADER mean + label), timing (first→last publication span) and the outlet's distinctive emphasised terms. A microscope on divergence, not a verdict — no source is ranked above another, no quality is judged, no composite score is computed."))}">${esc(notRanking)}</div>` +
        `<table style="width:100%;border-collapse:collapse;font-size:13px">
           <thead><tr style="border-bottom:1px solid var(--line)">
             <th style="text-align:start;padding:5px 8px">${esc(t("Source"))}</th>
             <th style="text-align:right;padding:5px 8px" title="${esc(t("How many articles in this corpus come from this source — an exact count, never a score."))}">${esc(t("Volume"))}</th>
             <th style="text-align:start;padding:5px 8px" title="${esc(t("Mean VADER tone for this source's coverage, with the label. VADER is an ENGLISH-lexicon method — tone for non-English coverage is unreliable or absent. A real value, never a verdict."))}">${esc(t("Tone"))} <span class="muted" style="font-weight:normal">${esc(t("(VADER tone)"))}</span></th>
             <th style="text-align:start;padding:5px 8px" title="${esc(t("The first → last publication date for this source's coverage in the corpus — real dates, never a score."))}">${esc(t("Timing"))}</th>
             <th style="text-align:start;padding:5px 8px" title="${esc(t("This outlet's most distinctive terms when covering the concept (from framing). Descriptive emphasis, not a judgement."))}">${esc(t("Emphasis"))}</th>
           </tr></thead>
           <tbody>${body}</tbody>
         </table>` + _anSourcesCutHtml(cs) +
        `<div class="hint" style="margin-top:6px">${esc(t("n ="))} ${fmt(cs.n_articles)} ${esc(t("articles"))}` +
          `${(corpusFirst && corpusLast) ? ` · ${esc(day(corpusFirst))} → ${esc(day(corpusLast))}` : ""}` +
          `${cs.capped ? ` · ${esc(t("(scoped to the top matched articles)"))}` : ""}. ` +
          `${esc(cs.caveat ? t(cs.caveat) : "")} ${esc((fr && fr.caveat) ? t(fr.caveat) : "")}</div>`;
    }

    // === Search-lockout fix (audit P0 finding 3) ============================= //
    // GET /api/articles is rate-limited to 100/hour and this is the app's densest,
    // most iterative surface (135 controls, 5 inputs, boolean query grammar, five
    // time-range presets) -- built for exactly the refinement pattern that burns the
    // budget. Before this fix a refusal here rendered as an EMPTY search: the results
    // table and the "N result(s)" line were left untouched (blank, on a first search,
    // or simply stale) and the only signal was a toast that auto-dismisses in a few
    // seconds -- leaving a state indistinguishable from a real zero-result query, and
    // one that stays indistinguishable forever if the tab is left open or reloaded
    // after the toast is gone. Fail closed, never open: a failed search must say so,
    // and keep saying so, exactly where a real result would have appeared. Shared by
    // every /api/articles-driven surface in this file (the Search tab here, and the
    // analysis window's Articles subtab below) so the message is the same wherever
    // this exact backend call can be refused.
    function _searchRetryAfterSeconds(e) {
      // An optional Retry-After hint, IF a caller has attached one to the thrown
      // error. This file does not own app-core.js's api() (a sibling fix does) and
      // cannot pin its exact contract, so every plausible shape is tried and absence
      // is honest silence -- never a fabricated wait (CLAUDE.md: never invent a
      // countdown you do not have; if you only know "later", say only that).
      if (!e) return null;
      const detail = e.detail;
      const cands = [e.retryAfter, e.retry_after, e.retryAfterSeconds,
        (detail && typeof detail === "object") ? detail.retry_after : null,
        (detail && typeof detail === "object") ? detail.retryAfter : null];
      for (const c of cands) {
        const n = Number(c);
        if (isFinite(n) && n >= 0) return n;
      }
      return null;
    }
    function _isRateLimited(e) { return !!(e && e.status === 429); }
    // ONE translatable message for a failed article search, wherever it renders. An
    // EXACT known wait (a real server Retry-After) is stated as a clock time, computed
    // once at render time -- never a live-ticking countdown, and never a guess when no
    // Retry-After is present (then the message says only "later").
    function _isExclusionsOnly(e) {
      // Row 1121: an exclusion no search can run (code exclusion_shape) is a refusal of the query too, never a failure.
      // Row 1198: so is a query too long or nested too deep (a 422, code query_too_complex).
      return !!(e && e.detail && typeof e.detail === "object"
        && ((e.status === 400 && (e.detail.code === "exclusions_only" || e.detail.code === "exclusion_shape"))
          || (e.status === 422 && e.detail.code === "query_too_complex")));
    }
    function _articleFailureMessage(e) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      // Row 1030: a query of exclusions alone is refused by the server (it names nothing to look for); said in the
      // reader's language, as a refusal of the query rather than a failure of the search.
      // Inline, not _isExclusionsOnly(e): node harnesses lift this function alone (tests/test_search_lockout_state.py).
      if (e && e.status === 400 && e.detail && typeof e.detail === "object" && e.detail.code === "exclusions_only") return t("Query not searchable as typed: it is made only of exclusions (NOT …), so it names nothing to look for. Add a word to find, or a filter such as source:.");
      // Row 1121: the server names which exclusion cannot be run; its sentence is a translation key.
      if (e && e.status === 400 && e.detail && typeof e.detail === "object" && e.detail.code === "exclusion_shape"
        && typeof e.detail.error === "string") return t(e.detail.error);
      // Row 1198: a query too long or nested too deep; the server's sentence is a translation key, read live.
      if (e && e.status === 422 && e.detail && typeof e.detail === "object" && e.detail.code === "query_too_complex"
        && typeof e.detail.error === "string") return t(e.detail.error);
      if (_isRateLimited(e)) {
        const secs = _searchRetryAfterSeconds(e);
        if (secs != null && secs > 0) {
          const when = new Date(Date.now() + secs * 1000);
          return tf(t("Search has hit its rate limit — try again after {time}."), { time: fmtClock(when) });
        }
        return t("Search has hit its rate limit. Try again later.");
      }
      return tf(t("Search failed: {error}"), { error: (e && e.message) || String(e) });
    }
    // S05-08 S2 (Q513 = b): the ≈ title a local model wrote, UNDER the original and never
    // instead of it. The hover carries who wrote it and the one-sentence gist of the
    // article's opening -- named as the opening, because the model never read the rest.
    function _approxTitleHtml(a) {
      const tt = a && a.title_translation;
      if (!tt || !tt.title) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const lines = [tf("≈ Tentative translation from {lang}, written by your local model {model}. It may be wrong; the original title is above.",
        { lang: (typeof ooLangName === "function" && tt.source_lang) ? ooLangName(tt.source_lang) : (tt.source_lang || "?"),
          model: tt.model || "?" })];
      if (tt.summary) lines.push(tf("≈ What the opening says: {gist}", { gist: tt.summary }));
      return `<div class="approx-title" lang="${esc(window.OOI18N && OOI18N.current ? OOI18N.current() : "")}" title="${esc(lines.join("\n"))}">`
        + `<span class="approx-mark" aria-label="${esc(t("tentative translation"))}">≈</span> ${esc(tt.title)}</div>`;
    }
    let _searchSeq = 0;            // the latest doSearch call: an older answer is dropped
    let _countCtl = null;          // R864 (2), row 509: the exact count in flight for the shown list, aborted by a new search
    // R864 (2), row 509: the list said "At least N" (the cap was reached); ask for the exact figure in a second request,
    // off the page's path. It is aborted when the query changes; if it fails the lower bound stays, said as not made.
    async function _fillExactTotal(p, shown, seq) {
      const stf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      const q = new URLSearchParams(p);
      for (const k of ["limit", "offset", "sort_by", "sort_dir"]) q.delete(k);
      const ctl = new AbortController();
      _countCtl = ctl;
      let d = null;
      try {
        d = await api("/api/articles/count?" + q.toString(), {signal: ctl.signal});
      } catch (e) {
        if (ctl.signal.aborted) return;   // a newer search took over: nothing to say about this one
      }
      if (seq !== _searchSeq || ctl.signal.aborted) return;
      _countCtl = null;
      const tot = $("search-total"), state = $("search-count-state");
      if (d && d.total_exact === true && typeof d.total === "number") {
        // Exact now: the lower bound and its "the full count was not made" hover both go.
        if (tot) {
          tot.removeAttribute("title");
          tot.textContent = (d.total > shown)
            ? stf("{n} result(s) (showing {shown})", {n: d.total, shown})
            : stf("{n} result(s)", {n: d.total});
        }
        if (state) state.remove();
      } else if (state) {
        state.textContent = " · " + stf("the full count could not be made");
        // Why, in the hover, from keys the Home feed already says its own stops with. A count over segment files has
        // no reason line yet (lane S's stage makes that count).
        const tt = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
        const why = d && d.reason === "timeout" ? tt("it ran out of time")
          : d && d.reason === "memory" ? tt("the machine was short of memory") : "";
        if (why) state.title = why;
      }
    }
    let _searchSpawnDue = false;   // a reader's own search waits to spawn its analysis
    // opts.refresh: a background re-list (an ingest finishing, a restore). It redraws the
    // list and spawns nothing, so it can neither open an analysis nor switch away from
    // the one the reader is looking at.
    async function doSearch(opts) {
      const refresh = !!(opts && opts.refresh);
      const seq = ++_searchSeq;
      const _cutKey = searchParams().toString();   // rows 1140/1141: the search a run panel's note speaks of
      _searchCut = null;
      if (_countCtl) { _countCtl.abort(); _countCtl = null; }
      if (!refresh) _searchSpawnDue = true;
      const seed = _searchSeed();
      // Through _articleQuery like every other /api/articles caller. The Search tab never
      // carries an id-seeded corpus, so this is a no-op here -- but making the rule
      // uniform means there is no exception to remember, which is what let the analysis
      // tab drift in the first place.
      const p = _articleQuery(searchParams()); p.set("limit", String(DEFAULT_LIMIT));
      // R52: the texts the Wikipedia lane holds, searched with the same words and
      // listed beside these results (app-living.js). Not awaited: this list never waits.
      if (typeof searchLaneHits === "function") {
        searchLaneHits(p.get("query") || "",
          ["source", "language", "start_date", "end_date"].some((k) => p.get(k)));
      }
      // The reader's language rides every search, query or not, so the list can carry a
      // ≈ title where the opt-in title sweep wrote one (S05-08 S2). It only ever ADDS a
      // line under the original title; the server attaches nothing when the sweep is off.
      if (!p.get("ui_lang") && window.OOI18N && OOI18N.current) p.set("ui_lang", OOI18N.current());
      // Row 1104 B: a search that still ranks every match (a very common short prefix in a large library) can take seconds;
      // after one second the count line says it is still searching, until the list or its failure replaces it.
      const _slow = setTimeout(() => {
        const m = seq === _searchSeq ? $("search-meta") : null;   // a newer search owns the line
        const tt = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        if (m) m.innerHTML = `<span id="search-busy" class="muted" role="status">${esc(tt("Searching…"))}</span>`;
      }, 1000);
      try {
        const data = await api("/api/articles?" + p.toString());
        clearTimeout(_slow);
        if (seq !== _searchSeq) return;   // a newer search owns the list (and its analysis)
        // Keyed frames with the counts interpolated after translation -- the line was a
        // hard-coded English template on a page read in eleven other languages (N11).
        const stf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
        // R864 (1), row 508: a total counted among the most relevant matches only is a LOWER bound, said as one.
        const _atLeast = data.total_exact === false;
        // Row 557: a lower bound for two reasons, said apart. At the cap the hover names it and the exact count is asked for;
        // a corpus file that could not be read is said on the line itself, and no count over segment files can fix it.
        const _capped = _atLeast && typeof data.candidate_cap === "number";
        // Rows 1140/1141: the run panels say it before a run, for this search only. No count is given there: this list's is the
        // expanded search's, and a run reads the words as typed.
        _searchCut = _capped ? { cap: data.candidate_cap, key: _cutKey } : null;
        const _unread = _segUnreadText(data, stf);
        // A kind of search that does not reach the segment files yet (a field-only browse) leaves their matches out too:
        // a lower bound with its own reason, said on the line, as the analysis list says it.
        const _notCovered = _atLeast && !_capped && !_unread && data.segments && Number(data.segments.not_covered) > 0
          ? stf("This kind of search does not cover the other parts of your corpus yet.") : "";
        const _capHover = _capped ? stf("Only the {n} most relevant matches are listed and sorted; the full count was not made.",
          {n: data.candidate_cap}) : "";
        $("search-meta").innerHTML = (_atLeast ? `<span id="search-total"${_capHover ? ` title="${esc(_capHover)}"` : ""}>` : "") + esc(_atLeast
          ? stf("At least {n} results (showing {shown})", {n: data.total, shown: data.results.length})
          : (data.total > data.results.length)
          ? stf("{n} result(s) (showing {shown})", {n: data.total, shown: data.results.length})
          : stf("{n} result(s)", {n: data.total})) + (_atLeast ? "</span>" : "")
          + (_unread ? `<span id="search-unread" class="card-caveat"> · ${esc(_unread)}</span>` : "")
          + (_notCovered ? `<span id="search-not-covered" class="card-caveat"> · ${esc(_notCovered)}</span>` : "")
          + (_undatedLeftOutText(data, stf) ? `<span id="search-undated" class="card-caveat"> · ${esc(_undatedLeftOutText(data, stf))}</span>` : "")
          // R864 (2), row 509: the exact count follows in a second request; until it answers, say so.
          + (_capped && !_unread ? `<span id="search-count-state" class="muted"> · ${esc(stf("counting all…"))}</span>` : "")
          // Q618: relevance is the default order for a query, and a ranked list is not a
          // sample -- so the order is stated here too, not only in the analysis window.
          + _anOrderingHtml(data.ordering) + _advDymHtml(data.did_you_mean);
        if (_capped && !_unread) _fillExactTotal(p, data.results.length, seq);   // not awaited: the list never waits for it
        // Row 178: when the words name exactly one Wikidata item, the count line offers its dossier.
        if (typeof dossierSearchHint === "function") {
          dossierSearchHint(p.get("query") || "", $("search-meta"), () => seq === _searchSeq);
        }
        _advHistRecord(($("q").value || "").trim(), _advClean({
          source: ($("f-source").value || "").trim(), language: ($("f-lang").value || "").trim(),
          start_date: p.get("start_date") || "", end_date: p.get("end_date") || "",
        }));
        const t = $("results");
        t.innerHTML = "<tr><th>Title</th><th>Source</th><th>Published</th><th>Lang</th><th><span class='sr-only'>Actions</span></th></tr>" +
          (data.results.length ? data.results.map(a =>
            `<tr><td><div>${esc(a.title) || '<span class="muted">(untitled)</span>'}</div>${_approxTitleHtml(a)}
                 <div class="muted" style="font-size:12px">${esc((a.content||"").slice(0,160))}…</div></td>
             <td>${esc(a.source)}${ooFetchedOffSiteNote(a)}${_anToneChip(a)}</td><td class="muted">${ooArticleDateHtml(a)}</td>
             <td>${ooLangCell(a.language)}</td>
             <td><a href="/api/articles/${a.id}/view" target="_blank" rel="noopener" title="offline stored copy">open</a>
                 ${a.url ? `· ${extLink(a.url, "source ↗", "muted")}` : ""}
                 <button class="secondary tiny" style="margin-top:4px"
                   data-on-click="summarize(${a.id}, this)">Summarize</button>
                 <button class="secondary tiny" style="margin-top:4px"
                   data-on-click="translateArticle(${a.id}, this)">Translate</button>
                 <div class="summary muted" style="font-size:12px;margin-top:4px"></div></td></tr>`
          ).join("") : `<tr><td colspan="5" class="muted">No matches.</td></tr>`);
        annotateArticleDups(p, t);   // inline "1 voice" near-dup badges (non-blocking, reuses the helper)
        // Explore (R47): the analysis of the same set renders under the list, with no
        // button to press. A search with no words and no filter lists every article and
        // analyses nothing -- an analysis of the whole corpus is Insights' job, and would
        // be the heaviest request on the page for a click that asked for a list.
        // Only on Explore itself: doSearch also refreshes this list in the background (an
        // ingest finishing, a restore), and that must neither open a page the reader did
        // not ask for nor add an analysis tab behind their back.
        const hasSet = ["query", "source", "language", "start_date", "end_date"].some((k) => p.get(k));
        const onExplore = !!($("tab-explore") && $("tab-explore").classList.contains("active"));
        const spawn = _searchSpawnDue; _searchSpawnDue = false;
        if (spawn && onExplore && hasSet) {
          _exploreFromSearch = true;
          try { _anSpawn(seed); } finally { _exploreFromSearch = false; }
        } else if (spawn && onExplore) {
          _exploreSearchKey = null; _exploreListAll = true; _exploreSync();
        } else if (!spawn) {
          // A refresh re-listed the boxes' set. If that is no longer the set the paired
          // analysis was spawned for (the box was edited since), the pairing is dropped,
          // so the note says whose analysis is shown instead of the two reading as one.
          const k = hasSet ? _anSeedKey(seed) : null;
          if (k === null || k !== _exploreSearchKey) {
            _exploreSearchKey = null; _exploreListAll = !hasSet; _exploreSync();
          }
        }
      } catch (e) {
        clearTimeout(_slow);
        if (seq !== _searchSeq) return;   // a newer search owns the list
        _searchCut = null;
        // The reader's own search failed: its failure is shown where its list would be,
        // even while an outside analysis had set that list aside.
        if (_searchSpawnDue) { const so = $("search-out"); if (so) so.hidden = false; }
        _searchSpawnDue = false;
        // PERSISTENT, honest failure state -- rendered into the exact two spots a
        // successful search fills, so it survives exactly as long as a real result
        // would (unlike the toast below, which is a transient echo of the same fact,
        // kept for the reader who is looking at the toast tray when it happens).
        const msg = _articleFailureMessage(e);
        const meta = $("search-meta"); if (meta) meta.textContent = msg;
        const t = $("results");
        if (t) t.innerHTML = "<tr><th>Title</th><th>Source</th><th>Published</th><th>Lang</th><th><span class='sr-only'>Actions</span></th></tr>"
          + `<tr><td colspan="5" class="note err">${esc(msg)}</td></tr>`;
        if (!_isExclusionsOnly(e)) toast(_failMsg("Search failed: {error}", e), "err");
      }
    }

    function exportResults(fmt, p) {
      // Through _articleQuery, so an id-seeded corpus exports THAT corpus. Without it the
      // export dropped the selection and wrote every article the reader holds -- a
      // "download the matched articles" button that quietly handed over the whole corpus.
      const params = _articleQuery(p || searchParams());
      params.set("format", fmt);
      window.open("/api/articles/export?" + params.toString(), "_blank");
    }

    // --- Synthesis window (maintainer 2026-06-21) ----------------------------- //
    // "Synthesize results" opens a roomy, article-style WINDOW. Step 1 makes the member
    // selection TRANSPARENT (which articles, of how many, by search relevance) and lets
    // the user pick exactly which to include — no silent "top 20" truncation. Step 2
    // shows the synthesis + caveat + provenance + the FULL corpus of synthesized
    // articles WITH metadata, plus export (.md / standalone page) + copy. The synthesis
    // is written in the UI language (the backend appends a native-language directive +
    // a robust "synthesize ALL excerpts" prompt so a weak model no longer bails).
    const _SYNTH_MAX = 20;        // mirrors the backend bound (small-CPU-model context)
    let _synthData = null;        // last result, for export/copy
    let _synthCandidates = null;  // {params, total, results} for the selection step
    let _synthBusy = false;       // a run is in flight: the selection step draws its button busy (row 361)
    const _synthT = () => ((window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s));

    function _synthCandidateParams(arg) {
      // arg: a URLSearchParams (analysis window) | a query string | null (search tab).
      if (arg instanceof URLSearchParams) return arg;
      if (arg != null) { const p = new URLSearchParams(); const q = (arg || "").trim(); if (q) p.set("query", q); return p; }
      return searchParams();   // search tab: respect query + active filters
    }
    async function synthesizeResults(btn, arg) {
      const t = _synthT();
      const p = _synthCandidateParams(arg);
      const hasSel = p.get("query") || p.get("source") || p.get("language")
        || p.get("start_date") || p.get("end_date") || p.get("article_ids");
      if (!hasSel) { toast(t("Run a search first."), "err"); return; }
      const dlg = $("synth-window"); if (!dlg) return;
      // Row 361: the window's title and body are drawn through ooLive/ooLiveHtml, so a language
      // switch redraws them from the render they keep (never a fetch).
      ooLiveHtml($("synth-win-actions"), () => "");
      ooLive($("synth-win-title"), () => t("Synthesis"));
      ooLiveHtml($("synth-win-body"), () => `<p class="muted">${esc(t("Loading articles…"))}</p>`);
      if (!dlg.open) dlg.showModal();
      // Fetch a candidate pool a bit larger than the synthesis bound so the user has a
      // real choice; /api/articles uses `ids` for an explicit set, else the query.
      const cp = _articleQuery(p);
      cp.set("limit", "60");
      try {
        const data = await api("/api/articles?" + cp.toString());
        _synthCandidates = { total: data.total, totalExact: data.total_exact !== false, results: data.results || [],
          unread: _segUnreadText(data, _tfn) };
        _synthRenderSelect();
      } catch (e) {
        const msg = e.message;   // the server's words are data, kept as they are
        ooLiveHtml($("synth-win-body"), () => `<p class="card-caveat">${esc(t("Could not load articles."))} ${esc(msg)}</p>`);
      }
    }

    function _synthRenderSelect() {
      const t = _synthT();
      const c = _synthCandidates; if (!c) return;
      ooLiveHtml($("synth-win-actions"), () => "");
      ooLive($("synth-win-title"), () => t("Synthesis"));
      const body = $("synth-win-body"); if (!body) return;
      if (!c.results.length) { ooLiveHtml(body, () => `<p class="muted">${esc(t("No matching articles to synthesize."))}</p>`); return; }
      // Row 361: the step is drawn as a frame of LEAF parts, each through ooLive/ooLiveHtml, so a
      // language switch redraws each from the render it keeps. No part holds another: a part
      // whose text changed under it (the count, the busy button) reads as a foreign write and
      // stops following the switch.
      _synthSelectFrame(body);
      ooLiveHtml($("synth-sel-intro"), () => _synthSelectIntroHtml(c));
      ooLive($("synth-sel-first"), () => _tfn("Select first {n}", { n: _SYNTH_MAX }));
      ooLive($("synth-sel-clear"), () => t("Clear"));
      ooLive($("synth-run-btn"), () => (_synthBusy ? t("Synthesizing…") : t("Run synthesis")));
      ooLiveHtml($("synth-sel-list"), () => _synthSelectListHtml(c));
      _synthCount();
    }
    // The selection step's frame: no words of its own, so it is written plainly once the body's
    // earlier render (the loading line, or the result step) is let go.
    function _synthSelectFrame(body) {
      ooLive(body, null);
      body.innerHTML = `
        <div id="synth-sel-intro"></div>
        <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap">
          <span id="synth-count" class="chip"></span>
          <button class="ghost tiny" id="synth-sel-first" data-on-click="_synthSelectAll(true)"></button>
          <button class="ghost tiny" id="synth-sel-clear" data-on-click="_synthSelectAll(false)"></button>
          <span style="margin-inline-start:auto"></span>
          <button class="primary" id="synth-run-btn" data-on-click="_synthRun()"></button>
        </div>
        <div id="synth-sel-list"></div>`;
    }
    function _synthSelectIntroHtml(c) {
      const t = _synthT();
      const shown = c.results.length;
      return `
        <div class="hint" style="margin-bottom:10px">${esc(t("A synthesis reads a bounded set of articles with a local model and writes what they agree on, where they disagree, and what they leave open — citing each source by number. It is reading assistance, never a verdict."))}</div>
        <div class="card" style="margin-bottom:12px">
          <div>${ooLabelHtml(esc(t("Matched")), c.totalExact === false ? `<b>${esc(_tfn("At least {n} articles", {n: c.total}))}</b>` : `<b>${c.total}</b>`)}${c.unread ? ` <span class="card-caveat" id="synth-unread">· ${esc(c.unread)}</span>` : ""}${c.total > shown ? ` <span class="muted">(${esc(_tfn("showing the top {n} by search relevance", {n: shown}))})</span>` : ""}</div>
          <div class="muted" style="font-size:12px;margin-top:4px">${esc(_tfn("Pick up to {n} articles. The most relevant are pre-selected — refine your search to change the pool. (A small local model can only synthesize a bounded set well.)", {n: _SYNTH_MAX}))}</div>
        </div>`;
    }
    // The candidate list. A switch calls it again: the reader's ticks are read from the boxes on
    // screen first, so a redraw keeps them; a first draw ticks the most relevant.
    function _synthSelectListHtml(c) {
      const t = _synthT();
      const rows = c.results;
      const preset = Math.min(_SYNTH_MAX, rows.length);
      const onScreen = Array.from(document.querySelectorAll("#synth-sel-list .synth-cb"));
      const ticked = onScreen.length ? new Set(onScreen.filter((cb) => cb.checked).map((cb) => String(cb.value))) : null;
      return rows.map((a, i) => `
        <label style="display:flex;gap:8px;padding:6px 0;border-bottom:1px solid var(--line);align-items:flex-start">
          <input type="checkbox" class="synth-cb" value="${a.id}" ${(ticked ? ticked.has(String(a.id)) : i < preset) ? "checked" : ""} data-on-change="_synthCount()">
          <span style="flex:1">
            <span style="font-weight:600">${esc(a.title) || `<span class="muted">${esc(t("(untitled)"))}</span>`}</span>
            <span class="muted" style="display:block;font-size:12px">${esc(a.source || "")}${ooFetchedOffSiteNote(a)} · ${ooArticleDateHtml(a) || esc(t("undated"))} · ${a.language ? ooLangCell(a.language) : "?"}
              · <a href="/api/articles/${a.id}/view" target="_blank" rel="noopener">${esc(t("open"))}</a></span>
          </span>
        </label>`).join("");
    }

    function _synthSelectAll(on) {
      const cbs = Array.from(document.querySelectorAll("#synth-win-body .synth-cb"));
      let n = 0;
      for (const cb of cbs) { cb.checked = on && n < _SYNTH_MAX; if (cb.checked) n++; }
      _synthCount();
    }
    function _synthCount() {
      const t = _synthT();
      const n = document.querySelectorAll("#synth-win-body .synth-cb:checked").length;
      ooLive($("synth-count"), () => ooLabelText(t("Selected"), `${n} / ${_SYNTH_MAX}`));
      const btn = $("synth-run-btn");
      if (btn) { btn.disabled = (_synthBusy || n < 1 || n > _SYNTH_MAX); btn.title = n > _SYNTH_MAX ? t("Too many — uncheck some.") : ""; }
    }

    async function _synthRun() {
      const t = _synthT();
      const ids = Array.from(document.querySelectorAll("#synth-win-body .synth-cb:checked"))
        .map((cb) => Number(cb.value)).filter((n) => n);
      if (!ids.length) { toast(t("Select at least one article."), "err"); return; }
      if (ids.length > _SYNTH_MAX) { toast(t("Too many — uncheck some."), "err"); return; }
      _synthBusy = true;
      const btn = $("synth-run-btn"); if (btn) { btn.disabled = true; ooLive(btn, () => t("Synthesizing…")); }
      const code = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
      try {
        const r = await api("/api/llm/synthesize", { method: "POST",
          body: JSON.stringify({ article_ids: ids, output_language: _uiLangName(), ui_lang: code }) });
        _synthBusy = false;
        _synthData = r;
        _synthRenderResult();
      } catch (e) {
        _synthBusy = false;
        toast(t("Synthesis failed: ") + e.message, "err");
        const b = $("synth-run-btn");   // the button on screen now: a switch may have redrawn it
        if (b) { b.disabled = false; ooLive(b, () => t("Run synthesis")); }
      }
    }

    function _synthRenderResult() {
      const t = _synthT();
      const r = _synthData; if (!r) return;
      ooLive($("synth-win-title"), () => t("Synthesis"));
      ooLiveHtml($("synth-win-actions"), () => _synthResultActionsHtml());
      ooLiveHtml($("synth-win-body"), () => _synthResultHtml(r));
    }
    // The result step's buttons and body. A language switch calls each again (row 361); the
    // synthesis text, the model name and the server's caveat are data and are never translated.
    function _synthResultActionsHtml() {
      const t = _synthT();
      return `
        <button class="ghost tiny" data-on-click="_synthCopy()" title="${esc(t("Copy the synthesis text"))}">${esc(t("Copy"))}</button>
        <button class="ghost tiny" data-on-click="_synthExport('md')">${esc(t("Export .md"))}</button>
        <button class="ghost tiny" data-on-click="_synthExport('html')">${esc(t("Open as a page ↗"))}</button>`;
    }
    function _synthResultHtml(r) {
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const t = _synthT();
      const members = (r.members || []).map((m) => `
        <li style="padding:6px 0;border-bottom:1px solid var(--line)">
          <span style="font-weight:600">[${m.n}] ${esc(m.title) || `<span class="muted">${esc(t("(untitled)"))}</span>`}</span>
          <div class="muted" style="font-size:12px">${esc(m.source || "")} · ${esc(ooIsoDate(m.published_at)) || t("undated")} · ${m.language ? ooLangCell(m.language) : "?"}
            · <a href="/api/articles/${m.id}/view" target="_blank" rel="noopener">${esc(t("open"))}</a>${m.url ? " · " + extLink(m.url, t("source ↗"), "muted") : ""}</div>
        </li>`).join("");
      return `
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:8px">
          <span class="chip">${esc(t("synthesis"))} · ${esc(r.model || "")}</span>
          <span class="chip">${esc(TF("{n} articles", {n: r.member_count}))}</span>
          ${r.truncated ? `<span class="chip" title="${esc(t("Only the bounded set was synthesized."))}">${esc(r.total_exact === false
            ? TF("top {n} of at least {total}", {n: r.max_articles, total: r.total_matched})
            : TF("top {n} of {total}", {n: r.max_articles, total: r.total_matched}))}</span>` : ""}
        </div>
        <div style="white-space:pre-wrap;line-height:1.55">${esc(r.result || "")}</div>
        <div class="card-caveat" style="margin-top:10px">${ooSaidHtml(r, "caveat")}</div>
        <h3 style="margin:16px 0 6px;font-size:14px">${esc(t("Synthesized corpus"))} (${(r.members || []).length})</h3>
        <ul style="list-style:none;padding:0;margin:0">${members}</ul>
        <div style="margin-top:12px"><button class="secondary tiny" data-on-click="_synthRenderSelect()">${esc(t("← Change selection"))}</button></div>`;
    }

    // "12 articles" as ONE keyed frame, the singular taking its own key -- not a count
    // welded to a translated plural noun (the same class as the label colons, N-5).
    function _synthCountLabel(t, n) {
      return _tfn(n === 1 ? "{n} article" : "{n} articles", { n: n });
    }
    function _synthAsMarkdown() {
      const t = _synthT(); const r = _synthData; if (!r) return "";
      const out = [`# ${t("Synthesis")}`, "",
        `*${ooLabelText(t("Local model"), r.model || "?")} · ${_synthCountLabel(t, r.member_count)} · ${ooLocalDay()}*`,
        "", (r.result || ""), "", `> ${r.caveat || ""}`, "", `## ${t("Synthesized corpus")}`];
      for (const m of (r.members || []))
        out.push(`${m.n}. ${m.title || "(untitled)"} — ${m.source || ""}${m.published_at ? " (" + m.published_at.slice(0, 10) + ")" : ""}${m.language ? " [" + ooLangCode(m.language) + "]" : ""}${m.url ? " " + m.url : ""}`);
      return out.join("\n");
    }
    function _synthAsHtml() {
      const t = _synthT(); const r = _synthData; if (!r) return "";
      const rows = (r.members || []).map((m) =>
        `<li><b>[${m.n}] ${esc(m.title || "(untitled)")}</b><br><small>${esc(m.source || "")} · ${esc((m.published_at || "").slice(0, 10))} · ${esc(ooLangCode(m.language || ""))}${m.url ? " · " + esc(m.url) : ""}</small></li>`).join("");
      return `<!doctype html><html><head><meta charset="utf-8"><title>${esc(t("Synthesis"))}</title>`
        + `<style>body{font:16px/1.6 system-ui,sans-serif;max-width:760px;margin:32px auto;padding:0 16px;color:#1a1a1a}`
        + `.meta{color:#666;font-size:13px}blockquote{color:#555;border-left:3px solid #ddd;padding-left:12px}`
        + `pre{white-space:pre-wrap;font:inherit}ul{padding-left:18px}li{margin:6px 0}</style></head><body>`
        + `<h1>${esc(t("Synthesis"))}</h1>`
        + `<p class="meta">${ooLabelHtml(esc(t("Local model")), esc(r.model || "?"))} · ${esc(_synthCountLabel(t, r.member_count))} · ${ooLocalDay()}</p>`
        + `<pre>${esc(r.result || "")}</pre>`
        + `<blockquote>${ooSaidHtml(r, "caveat")}</blockquote>`
        + `<h2>${esc(t("Synthesized corpus"))}</h2><ul>${rows}</ul></body></html>`;
    }
    function _synthDownload(name, mime, text) {
      const blob = new Blob([text], { type: mime });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a"); a.href = url; a.download = name;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    function _synthExport(fmt) {
      const t = _synthT(); if (!_synthData) return;
      if (fmt === "md") { _synthDownload("synthesis.md", "text/markdown", _synthAsMarkdown()); return; }
      const html = _synthAsHtml();
      const w = window.open("", "_blank");
      if (w && w.document) { w.document.open(); w.document.write(html); w.document.close(); }
      else { _synthDownload("synthesis.html", "text/html", html); toast(t("Saved synthesis.html"), "ok"); }
    }
    function _synthCopy() {
      const t = _synthT(); if (!_synthData) return;
      const txt = _synthData.result || "";
      if (navigator.clipboard && navigator.clipboard.writeText)
        navigator.clipboard.writeText(txt).then(() => toast(t("Copied."), "ok"), () => toast(t("Copy failed."), "err"));
    }

    // --- Bulk summarize / translate over the matched set (local model) --------- //
    // Unlike Synthesize (ONE combined output), this runs the local model over EACH
    // matched article and stores a per-article result — kept forever, never replacing
    // a prior one (the reader shows the latest + folds the rest). Honest streaming
    // progress (invariant #20). Ollama is loopback (no egress), but airplane mode
    // still refuses it — surfaced loudly. These rows are NEVER keyword-indexed.
    // The custom-extractor run of each panel ("an" / "search"), one object PER RUN so a run still stopping can never share
    // state with the next one: { task: its task-manager id (the X-OO-Task header, once the response began), stopping: its
    // Cancel was pressed, the server is asked to stop it and the page reads on to its end }. Absent = that panel is idle.
    const _aiRuns = {};
    // The reason detached_stream.py's closing line carries for a Stop (the page's Cancel or the task manager's).
    const _STOPPED_REASON = "stopped from the task manager";
    // A bulk or extractor run OUTLIVES ITS TAB (src/api/detached_stream.py), so aborting the fetch would only stop the PAGE
    // reading it while the model kept writing, and the queue would start the next run beside it. A Cancel asks the SERVER to
    // stop the run, through the task manager's own Stop (POST /api/jobs/task:N/cancel), and the page reads on until the run's
    // aborted end arrives. False when there is no run to stop or the server refused (its reason is shown).
    async function _stopServerRun(taskId) {
      if (!taskId) return false;
      try { await api(`/api/jobs/${encodeURIComponent(taskId)}/cancel`, {method: "POST"}); return true; }
      catch (e) { toast(e.message, "err"); return false; }
    }
    // The current UI language as an ENGLISH name the model reliably understands
    // ("French", not "Français") — the v2 language pin: summaries/synthesis come back
    // in the user's language. Translate carries its own explicit target instead.
    const _LANG_EN = {en:"English",fr:"French",de:"German",es:"Spanish",pt:"Portuguese",
      ru:"Russian",ar:"Arabic",zh:"Chinese",ja:"Japanese",hi:"Hindi",bn:"Bengali",id:"Indonesian"};
    function _uiLangCode() {
      return (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
    }
    function _uiLangName() {
      return _LANG_EN[_uiLangCode()] || "English";
    }
    function _bulkParams(ctx) { return ctx === "an" ? anParams() : searchParams(); }
    // Row 1364: what a local-model run is asked to cover, null when nothing chooses articles. A listed set goes as its ids. A
    // search goes with how it was read and EVERY filter beside it, in the form the exports send (_reportReading,
    // _reportFilters), so a run takes the articles the search lists; it used to send one source, one language and the dates.
    function _bulkSelection(ctx) {
      const p = _bulkParams(ctx);
      const ids = (p.get("article_ids") || "").split(",").map(Number).filter((n) => n);
      if (ids.length) return { article_ids: ids };
      const query = (p.get("query") || "").trim(), filters = _reportFilters(p);
      // Three choose no article by themselves: which language fact is read, showing set-aside items too, "at least 0 words".
      const chooses = Object.entries(filters || {}).some(([k, v]) =>
        k !== "lang_basis" && k !== "include_quarantined" && !(k === "words_min" && v === 0));
      if (!query && !chooses) return null;
      return Object.assign(query ? { query } : {}, { scope: Object.assign(_reportReading(p), filters ? { filters } : {}) });
    }
    // --- Bulk summarize / translate QUEUE (maintainer 2026-06-21) -------------- //
    // Several batch runs can be QUEUED: start a long translation, keep searching, and
    // queue more from new results — they run ONE AT A TIME (a single local CPU model
    // can't do them well in parallel). Each run SNAPSHOTS its selection when it is added,
    // so it targets the right articles even after you change the search.
    // THE QUEUE LIVES ON THE SERVER (R600's second PR, src/jobs/llm_bulk_queue.py): it used
    // to be an array in this tab, so closing the browser lost every run waiting behind the
    // one in flight. The page now only adds, cancels and reads; the server runs the queue to
    // its end with the tab closed, shows it in the task manager, and after a restart keeps
    // it paused until Resume. The queue renders in a persistent sibling (.bulk-queue) so it
    // survives the config panel being hidden or the custom-extractor panel reusing the mount.
    let _bulkQueue = [];        // the server's entries, as last read (see _bulkRefresh)
    let _searchCut = null;      // rows 1140/1141: {cap, key} when the shown search ranks only its best cap matches
    let _anCut = null;          // the same for the analysis window's set
    let _bulkPaused = false;    // a restart paused the queue: Resume carries it on
    let _bulkPoll = null;       // the read timer, set only while a run waits or runs
    let _bulkJobAbort = null;   // kept for the extractor panel's mount sharing (its runs live in _aiRuns)

    function _bulkSelLabel(op, body) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const verb = op === "translate" ? t("Translate") : t("Summarize");
      let what;
      if (body.article_ids) what = body.article_ids.length + " " + t("selected");
      else if (body.query) what = '"' + body.query + '"';
      else what = t("filtered set");
      const into = op === "translate" && body.target_language ? " → " + body.target_language : "";
      return verb + " " + what + into;
    }

    function bulkLlm(op, ctx) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const mount = $(ctx === "an" ? "bulk-llm-an" : "bulk-llm-search");
      if (!mount) return;
      if (!_bulkSelection(ctx)) { toast(t("Run a search first."), "err"); return; }
      mount.style.display = "";
      // Row 361: drawn through ooLiveHtml, so a language switch redraws the panel from this render;
      // the reader's own entries (the target language, the skip box) are read back from the panel
      // on screen first, so a redraw never undoes them (a fresh open starts from the defaults).
      let fresh = true;
      ooLiveHtml(mount, () => { const h = _bulkPanelHtml(op, ctx, fresh); fresh = false; return h; });
      _bulkRenderQueue();
      _bulkRefresh();  // the server's queue, also what an earlier tab (or a restart) left in it
    }
    function _bulkPanelHtml(op, ctx, fresh) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const isTr = op === "translate";
      const heading = isTr ? t("Translate all matched articles") : t("Summarize all matched articles");
      const tgtEl = fresh ? null : $("bulk-tgt-" + ctx), skipEl = fresh ? null : $("bulk-skip-" + ctx);
      const tgtVal = tgtEl ? tgtEl.value : _uiLangName();
      const skipOn = skipEl ? skipEl.checked : true;
      const tgt = isTr
        ? `<label class="muted" style="margin-inline-end:4px" for="bulk-tgt-${ctx}">${esc(t("Into"))}</label>`
          + `<input id="bulk-tgt-${ctx}" value="${esc(tgtVal)}" style="max-width:150px">`
        : "";
      return `<div class="card">
        <div style="font-weight:600;margin-bottom:4px">${esc(heading)}</div>
        <div class="hint" style="margin-bottom:8px">${esc(t("Runs a local model over each article — this can take a while. Each result is stored with its model and date; nothing leaves your machine, and keyword analysis is never affected. You can queue several runs; they process one at a time."))}</div>
        ${_bulkCutHint(ctx)}
        <div class="row" style="gap:12px;align-items:center;flex-wrap:wrap">
          ${tgt}
          <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="bulk-skip-${ctx}"${skipOn ? " checked" : ""}> ${esc(t("Skip articles already done"))}</label>
          <button class="primary" id="bulk-start-${ctx}" data-on-click="bulkLlmRun('${op}','${ctx}')">${esc(t("Add to queue"))}</button>
          <button class="ghost tiny" data-on-click="bulkPanelHide('${ctx}')">${esc(t("Hide"))}</button>
        </div>
      </div>`;
    }
    // Hides the CONFIG panel only — queued/running jobs persist (the maintainer keeps
    // searching while a translation runs). Never cancels work.
    function bulkPanelHide(ctx) {
      const mount = $(ctx === "an" ? "bulk-llm-an" : "bulk-llm-search");
      if (mount) mount.style.display = "none";
    }
    // The custom-extractor panel's Cancel stops its run ON THE SERVER (see _stopServerRun) and hides the panel.
    function bulkLlmStop(ctx) {
      const run = _aiRuns[ctx];
      if (run && !run.stopping) {
        run.stopping = true;
        // Before the response has started there is no task id yet: aiRunPromptStart sends the stop the moment it has one.
        if (run.task) _stopServerRun(run.task).then((ok) => { if (!ok) run.stopping = false; });
      }
      const mount = $(ctx === "an" ? "bulk-llm-an" : "bulk-llm-search");
      if (mount) mount.style.display = "none";
    }

    // Add a bulk run to the SERVER's queue (snapshot the current selection).
    async function bulkLlmRun(op, ctx) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const skipEl = $("bulk-skip-" + ctx);
      const sel = _bulkSelection(ctx);
      const body = Object.assign({ op, skip_existing: !!(skipEl && skipEl.checked) }, sel || {});
      if (!sel) { toast(t("Run a search first."), "err"); return; }
      // `ui_lang` goes on BOTH ops now (ruling 14, 2026-07-31): it no longer only
      // pins the OUTPUT language of a summary, it also selects which language the
      // built-in prompt BODY is written in — which a translation run needs too.
      if (op === "translate") { const e = $("bulk-tgt-" + ctx); body.target_language = (e && e.value.trim()) || _uiLangName(); }
      else { body.output_language = _uiLangName(); }
      body.ui_lang = _uiLangCode();
      try {
        const r = await api("/api/llm/bulk/queue", { method: "POST", body: JSON.stringify(body) });
        if (r.paused) toast(t("Queued. The queue is paused: press Resume to carry it on."), "ok");
        else toast(r.ahead ? `${t("Queued")} (${r.ahead} ${t("ahead")})` : t("Started."), "ok");
      } catch (e) { toast((e && e.message) || t("error"), "err"); }
      _bulkRefresh();
    }

    // Read the server's queue and repaint; keep reading while a run waits or runs. The tab's
    // reads are the only thing it does: closing it changes nothing on the server.
    async function _bulkRefresh() {
      try {
        const d = await api("/api/llm/bulk/queue", { polled: true });
        _bulkQueue = Array.isArray(d.entries) ? d.entries : [];
        _bulkPaused = !!d.paused;
      } catch (e) { /* keep the last read; the next one tries again */ }
      _bulkRenderQueue();
      const active = !_bulkPaused && _bulkQueue.some((j) => j.state === "queued" || j.state === "running");
      if (active && !_bulkPoll) _bulkPoll = setInterval(_bulkRefresh, 2000);
      else if (!active && _bulkPoll) { clearInterval(_bulkPoll); _bulkPoll = null; }
    }

    // Cancel a waiting run, or stop the running one ON THE SERVER after the articles in
    // flight (what it finished stays stored); the server starts the next run only once it
    // has really ended.
    async function bulkJobCancel(id) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try { await api(`/api/llm/bulk/queue/${encodeURIComponent(id)}/cancel`, { method: "POST" }); }
      catch (e) { toast((e && e.message) || t("error"), "err"); }
      _bulkRefresh();
    }
    async function bulkQueueResume() {
      try { await api("/api/llm/bulk/queue/resume", { method: "POST" }); } catch (e) { /* the read below shows the state */ }
      _bulkRefresh();
    }
    async function bulkJobClearDone() {
      try { await api("/api/llm/bulk/queue/clear-finished", { method: "POST" }); } catch (e) { /* idem */ }
      _bulkRefresh();
    }

    // Rows 1140/1141 (R1065): the text search ranks at most its best N matches BEFORE the source, date and language filters.
    // A run over a search covers every match when they number N or fewer; otherwise it takes those among the N most relevant
    // and says so: before the run (the run panels, from the search or set shown) and in its result (the server's ``cut``:
    // {cap, matching, taken}; matching null when it could not be counted).
    function _ooCutTf() {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
    }
    function _ooCutText(cut) {
      if (!cut || typeof cut.cap !== "number") return "";
      const tf = _ooCutTf();
      const n = fmtNum(cut.cap, 0), taken = fmtNum(Number(cut.taken) || 0, 0);
      const text = typeof cut.matching !== "number"
        ? tf("This run took {taken} articles: those among this search's {n} most relevant matches. The full count could not be made, so other matches may have been left out.", { n, taken })
        : cut.listed === false
          ? tf("This run took {taken} of the {matching} articles this search matches: those among its {n} most relevant matches. The others could not be listed for this run.", { n, taken, matching: fmtNum(cut.matching, 0) })
          : tf("This run took {taken} of the {matching} articles this search matches: those among its {n} most relevant matches. A run covers every match only when they number {n} or fewer.", { n, taken, matching: fmtNum(cut.matching, 0) });
      return text;
    }
    function _ooCutHtml(cut) {
      const text = _ooCutText(cut);
      return text ? `<div class="note" style="flex-basis:100%">${esc(text)}</div>` : "";
    }
    // Row 1571: a run over a named set leaves out the articles set aside, as its list does, and says how many.
    function _runLeftOutHtml(n) {
      return Number(n) > 0 ? `<div class="hint muted" style="flex-basis:100%">${esc(_ooCutTf()("{n} held back as quarantined", {n: fmtNum(Number(n), 0)}))}</div>` : "";
    }
    function _bulkCutText(ctx) {
      const c = ctx === "an" ? _anCut : ctx === "search" ? _searchCut : null;
      if (!c || typeof c.cap !== "number") return "";
      const p = _bulkParams(ctx);
      if (p.get("article_ids") || p.toString() !== c.key) return "";   // a selection, or not the search the cut was read for
      return _ooCutTf()("This search matches more than {n} articles before its filters are applied. A run over it covers every match when, after its filters, they number {n} or fewer; otherwise it takes only those among the {n} most relevant, and says so.", { n: fmtNum(c.cap, 0) });
    }
    function _bulkCutHint(ctx) {
      const text = _bulkCutText(ctx);
      return text ? `<div class="note" style="margin-bottom:8px">${esc(text)}</div>` : "";
    }
    function _bulkJobLine(job) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tally = `(${job.stored || 0} ${t("stored")} · ${job.skipped || 0} ${t("skipped")} · ${job.failed || 0} ${t("failed")})`;
      let state = "";
      if (job.state === "queued") state = `<span class="chip">${esc(t("Queued"))}</span>`;
      else if (job.state === "paused") state = `<span class="chip"${job.error ? ` title="${esc(job.error)}"` : ""}>${esc(t("Paused"))}</span> <span class="muted">${esc(tally)}</span>`;
      else if (job.state === "running") {
        const head = job.total ? `${job.done || 0}/${job.total}` : t("starting…");
        state = `<span class="chip" style="background:var(--accent);color:#fff">${esc(t(job.stopping ? "Stopping…" : "Running"))} ${esc(head)}</span> <span class="muted">${esc(tally)}</span>`;
      } else if (job.state === "done") state = `<b>${esc(t("Done."))}</b> <span class="muted">${esc(tally)}</span>`;
      else if (job.state === "cancelled") state = `<span class="muted">${esc(t("Cancelled."))}</span> <span class="muted">${esc(tally)}</span>`;
      else if (job.state === "error") state = `<span class="note err">${esc(t("Stopped:"))} ${esc(typeof ooServerText === "function" ? ooServerText(job.error || "") : (job.error || ""))}</span> <span class="muted">${esc(tally)}</span>`;
      const cancel = (job.state === "queued" || job.state === "paused" || (job.state === "running" && !job.stopping))
        ? `<button class="ghost tiny" data-on-click="bulkJobCancel(${Number(job.id)})" style="margin-inline-start:auto">${esc(t("Cancel"))}</button>` : "";
      return `<div class="row" style="gap:8px;align-items:center;padding:4px 0;border-bottom:1px solid var(--line);flex-wrap:wrap">
        <span style="font-weight:600">${esc(_bulkSelLabel(job.op, job.body || {}))}</span> ${state} ${cancel}${_ooCutHtml(job.cut)}${_runLeftOutHtml(job.left_out_set_aside)}</div>`;
    }
    function _bulkRenderQueue() {
      const conts = document.querySelectorAll(".bulk-queue");
      if (!conts.length) return;
      // Row 361: each copy is drawn through ooLiveHtml from the queue as last read, so a language
      // switch redraws it in the new language without asking the server again.
      conts.forEach((c) => ooLiveHtml(c, _bulkQueueHtml));
    }
    function _bulkQueueHtml() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!_bulkQueue.length) return "";
      const anyDone = _bulkQueue.some((j) => j.state === "done" || j.state === "cancelled" || j.state === "error");
      const paused = _bulkPaused && _bulkQueue.some((j) => j.state === "queued" || j.state === "paused");
      return `<div class="card"><div style="font-weight:600;margin-bottom:4px">${esc(t("Translation & summary queue"))}</div>`
        + `<div class="hint" style="margin-bottom:6px">${esc(t("The queue runs on the server: you can close this tab or the browser and it goes on. Stop a run here or in the task manager."))}</div>`
        + (paused ? `<div class="row" style="gap:8px;align-items:center;margin-bottom:6px"><span class="note">${esc(t("Paused. Resume carries on where it stopped, without redoing an article."))}</span>`
            + `<button class="tiny" data-on-click="bulkQueueResume()">${esc(t("Resume"))}</button></div>` : "")
        + _bulkQueue.map(_bulkJobLine).join("")
        + (anyDone ? `<div style="margin-top:6px"><button class="ghost tiny" data-on-click="bulkJobClearDone()">${esc(t("Clear finished"))}</button></div>` : "")
        + `</div>`;
    }

    // --- Run a user-defined custom extractor over the analysis OR search selection (the
    // on-demand path for the #386 managed list). ``ctx`` is "an" or "search" (mirrors
    // bulkLlm): same selection (_bulkParams), same NDJSON stream + stop (_aiRuns /
    // bulkLlmStop), ctx-scoped element ids so both surfaces can be open at once. Results
    // store as ai_keyword rows of the prompt's kind — AI-derived, labelled unreliable,
    // NEVER the trusted keyword index (the backend writes ai_keyword, not KeywordMention). //
    async function aiRunPrompt(ctx) {
      ctx = ctx || "an";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const mount = $(ctx === "an" ? "bulk-llm-an" : "bulk-llm-search"); if (!mount) return;
      if (!_bulkSelection(ctx)) { toast(t("Run a search first."), "err"); return; }
      let prompts = [];
      try { const d = await api("/api/ai/prompts"); prompts = (d && d.prompts) || []; }
      catch (e) { toast(t("Could not load your extractors."), "err"); return; }
      const usable = prompts.filter((x) => x.enabled);
      mount.style.display = "";
      // E-S5 (2026-08-01): the BUILT-IN AI-keyword extractor had an endpoint and no
      // caller anywhere in the UI, so a user with no custom prompt could not reach it
      // at all — the custom-prompt path absorbs the MECHANISM but not this prompt.
      // Listing it here gives it a caller rather than retiring a capability nothing
      // else provides.
      // Row 361: the panel is a frame of LEAF parts, each drawn through ooLive/ooLiveHtml, so a
      // language switch redraws each from the render it keeps. The progress line is one of them and
      // keeps its render per panel, so it survives a switch (and a reopened panel shows a run still
      // in flight). The reader's pick is read back from the list on screen before a redraw.
      _aiRunFrame(mount, ctx);
      ooLiveHtml($("ai-run-head-" + ctx), () =>
        `<div style="font-weight:600;margin-bottom:4px">${esc(t("Run a custom extractor"))}</div>`
        + `<div class="hint" style="margin-bottom:8px">${esc(t("Runs your prompt with the local model over each matched article. Results are stored as AI-derived metadata of that type, labelled unreliable — the trusted keyword index is never affected; nothing leaves your machine."))}</div>`);
      // Rows 1140/1141: the run's cut said before it starts, as text in its own leaf.
      const cutEl = $("ai-run-cut-" + ctx);
      if (cutEl) { cutEl.hidden = !_bulkCutText(ctx); ooLive(cutEl, () => _bulkCutText(ctx)); }
      ooLiveHtml($("ai-run-pick-" + ctx), () => _aiRunOptionsHtml(ctx, usable));
      ooLive($("ai-run-skiplbl-" + ctx), () => t("Skip articles already done"));
      ooLive($("ai-run-start-" + ctx), () => t("Start"));
      ooLive($("ai-run-cancel-" + ctx), () => t("Cancel"));
      if (!_aiRuns[ctx]) delete _aiProg[ctx];
      ooLiveHtml($("ai-run-prog-" + ctx), _aiProg[ctx] || (() => ""));
    }
    // The extractor panel's frame: no words of its own, so it is written plainly once the mount's
    // earlier render (the bulk panel) is let go.
    function _aiRunFrame(mount, ctx) {
      ooLive(mount, null);
      mount.innerHTML = `<div class="card">
        <div id="ai-run-head-${ctx}"></div>
        <div id="ai-run-cut-${ctx}" class="note" style="margin-bottom:8px" hidden></div>
        <div class="row" style="gap:12px;align-items:center;flex-wrap:wrap">
          <select id="ai-run-pick-${ctx}"></select>
          <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" id="ai-run-skip-${ctx}" checked> <span id="ai-run-skiplbl-${ctx}"></span></label>
          <button class="primary" id="ai-run-start-${ctx}" data-on-click="aiRunPromptStart('${ctx}')"></button>
          <button class="ghost tiny" id="ai-run-cancel-${ctx}" data-on-click="bulkLlmStop('${ctx}')"></button>
        </div>
        <div id="ai-run-prog-${ctx}" class="hint" style="margin-top:8px"></div>
      </div>`;
    }
    // E-S5 (2026-08-01): the BUILT-IN AI-keyword extractor had an endpoint and no
    // caller anywhere in the UI, so a user with no custom prompt could not reach it
    // at all — the custom-prompt path absorbs the MECHANISM but not this prompt.
    // Listing it here gives it a caller rather than retiring a capability nothing
    // else provides.
    function _aiRunOptionsHtml(ctx, usable) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const cur = $("ai-run-pick-" + ctx);
      const was = cur && cur.options && cur.options.length ? String(cur.value) : "builtin";
      const sel = (v) => (String(v) === was ? " selected" : "");
      return `<option value="builtin"${sel("builtin")}>${esc(t("Built-in: AI keywords"))} · ai-keyword</option>`
        + usable.map((x) =>
          `<option value="${x.id}"${sel(x.id)}>${esc(x.label)} · ${esc(x.output_kind)}</option>`).join("");
    }
    // The extractor's progress line, per panel: kept so a switch (or a reopened panel) draws it again.
    const _aiProg = {};
    function _aiProgSet(ctx, render) {
      _aiProg[ctx] = render;
      ooLiveHtml($("ai-run-prog-" + ctx), render);
    }
    async function aiRunPromptStart(ctx) {
      ctx = ctx || "an";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const pick = $("ai-run-pick-" + ctx), startBtn = $("ai-run-start-" + ctx);
      const id = pick && pick.value;
      if (!id) return;
      const skipEl = $("ai-run-skip-" + ctx);
      const sel = _bulkSelection(ctx);
      if (!sel) { toast(t("Run a search first."), "err"); return; }   // the search was cleared since the panel opened
      const body = Object.assign({ skip_existing: !!(skipEl && skipEl.checked) }, sel);
      // One run per panel: a Cancel ends a run only once the server has finished the article in flight, and a reopened
      // panel's fresh Start must not launch a second model run beside it.
      if (_aiRuns[ctx]) { const busy = _aiRuns[ctx].stopping; _aiProgSet(ctx, () => esc(t(busy ? "Stopping…" : "Running"))); return; }
      const run = { task: null, stopping: false };
      _aiRuns[ctx] = run;
      if (startBtn) startBtn.disabled = true;
      _aiProgSet(ctx, () => esc(t("Starting…")));
      let done = 0, total = 0;
      try {
        const url = (id === "builtin")
          ? "/api/ai/keywords/extract" : `/api/ai/prompts/${id}/run`;
        const resp = await fetch(url, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!resp.ok || !resp.body) {
          let detail = "HTTP " + resp.status;
          try {
            const j = await resp.json();
            // Rows 1121/1198: an object detail ({error, code, i18n}: exclusion_shape, query_too_complex) is read by the
            // shared reader, never shown as "[object Object]"; a plain-string detail goes on to ooServerText as before.
            if (j.detail) detail = (typeof j.detail === "object") ? _apiErrorMessage(j, resp) : j.detail;
          } catch (e) { /* keep status */ }
          // Rows 1140/1141: a fixed server refusal (a cut that left the run nothing) in the reader's language.
          _aiProgSet(ctx, () => `<span class="note err">${esc(typeof ooServerText === "function" ? ooServerText(detail) : detail)}</span>`);
          if (startBtn) startBtn.disabled = false; return;
        }
        run.task = resp.headers.get("X-OO-Task");
        if (run.stopping && !(await _stopServerRun(run.task))) run.stopping = false;  // Cancel pressed before the response began
        const reader = resp.body.getReader(), dec = new TextDecoder(); let buf = "";
        for (;;) {
          const { done: fin, value } = await reader.read();
          if (fin) break;
          buf += dec.decode(value, { stream: true });
          const lines = buf.split("\n"); buf = lines.pop();
          for (const line of lines) {
            if (!line.trim()) continue;
            let o; try { o = JSON.parse(line); } catch (e) { continue; }
            if (o.event === "start") {
              total = o.total;
              const n = total;
              run.cut = o.cut || null;  // rows 1141: the run took a search's best matches only
              run.aside = o.left_out_set_aside;
              _aiProgSet(ctx, () => esc(t("Processing") + " 0/" + n + "…") + _ooCutHtml(run.cut) + _runLeftOutHtml(run.aside));
            } else if (o.event === "item") {
              done++;
              const d = done, n = total;
              _aiProgSet(ctx, () => esc(t("Processing") + " " + d + "/" + n + "…") + _ooCutHtml(run.cut) + _runLeftOutHtml(run.aside));
            } else if (o.event === "done") {
              if (o.aborted && run.stopping && o.reason === _STOPPED_REASON) {
                _aiProgSet(ctx, () => esc(t("Cancelled.")));
              } else if (o.aborted) {
                _aiProgSet(ctx, () => `<span class="note err">${esc(t("Stopped:"))} ${ooSaidHtml(o, "reason")}</span>`);
              } else {
                _aiProgSet(ctx, () => {
                  const tally = `${o.terms || 0} ${t("items")} · ${o.stored || 0} ${t("stored")} · `
                    + `${o.skipped || 0} ${t("skipped")} · ${o.failed || 0} ${t("failed")}`;
                  return `<b>${esc(t("Done."))}</b> ${esc(tally)} `
                    + `<span class="muted">${esc(t("Open an article to see its AI-derived metadata."))}</span>`
                    + _ooCutHtml(o.cut || run.cut) + _runLeftOutHtml(run.aside);
                });
              }
            }
          }
        }
      } catch (e) {
        if (e && e.name === "AbortError") _aiProgSet(ctx, () => esc(t("Cancelled.")));
        else { const msg = e && e.message; _aiProgSet(ctx, () => `<span class="note err">${esc(msg)}</span>`); }
      } finally {
        if (startBtn) startBtn.disabled = false;
        if (_aiRuns[ctx] === run) delete _aiRuns[ctx];
        loadLlmHealth();
      }
    }


    // ======================================================================== //
    // THE ADVANCED SEARCH BUILDER (S05-01, rulings Q601-Q618)
    //
    // ONE filter set, in ONE form: the API parameters `/api/articles` takes. The
    // builder reads its controls into that dict (`_advRead`), the tab keeps it as its
    // seed (`tb.adv`), every request adds it (`_advToParams`), the permalink spells it
    // (Q616) and the saved search stores it (`_advToWatchFilters`, Q606). Nothing here
    // keeps a second opinion about what a filter means -- that lives server-side in
    // `AdvancedSearch`, and the export reproduces the view because it is fed the same
    // parameters (Q607).
    //
    // No inline handlers (the S05-09 ratchet): the controls are wired once, by
    // `_advInit`, and everything drawn later (the chips, the history, the "did you
    // mean" and view buttons) is answered by delegated listeners reading data-*.
    // ======================================================================== //

    // The API parameters the builder emits, which are also the permalink's keys. The
    // last two are the Search tab's own filters (a source NAME, one asserted language),
    // carried when an analysis is opened from there.
    const ADV_KEYS = ["langs", "lang_basis", "sources", "countries", "regions",
      "start_date", "end_date", "collected_from", "collected_to", "words_min", "words_max",
      "sentiment", "mentions_from", "mentions_to", "include_quarantined", "exact", "near",
      "source", "language"];
    // State the URL carries that is not a filter: the scale each range is read in.
    const ADV_UI_KEYS = ["published_scale", "collected_scale"];
    const ADV_URL_KEYS = ADV_KEYS.concat(ADV_UI_KEYS, ["sort_by", "sort_dir", "view"]);
    // The server's NEAR default when a request names none (fts.NEAR_DEFAULT).
    const ADV_NEAR_SERVER_DEFAULT = 10;

    // -- pure helpers (driven in node by tests/advanced_search_node_test.js) ----- //

    // A filter dict with the empty values dropped and every value a string, so two
    // dicts that mean the same search compare equal.
    function _advClean(adv) {
      const out = {};
      if (!adv || typeof adv !== "object") return out;
      for (const k of ADV_KEYS.concat(ADV_UI_KEYS)) {
        let v = adv[k];
        if (v == null || v === false) continue;
        if (Array.isArray(v)) v = v.join(",");
        v = String(v).trim();
        if (!v) continue;
        if (k === "lang_basis" && v === "any") continue;
        if ((k === "published_scale" || k === "collected_scale") && v === "day") continue;
        out[k] = v;
      }
      if (!out.langs) delete out.lang_basis;   // a basis alone restricts nothing
      return out;
    }
    // A tab written before the advanced search named its filters src/lang/from/to.
    function _advLegacy(tb) {
      if (!tb) return {};
      if (tb.adv && typeof tb.adv === "object") return _advClean(tb.adv);
      return _advClean({source: tb.src, language: tb.lang, start_date: tb.from, end_date: tb.to});
    }
    // The search's identity: the tab strip's dedupe key and the URL's "which tab".
    function _advTabKey(query, adv) {
      const a = _advClean(adv);
      const ks = Object.keys(a).sort();
      return "q:" + String(query || "").trim().toLowerCase()
        + (ks.length ? "|" + ks.map((k) => k + "=" + a[k]).join("&") : "");
    }
    // Adds the filters to a URLSearchParams. `withUi` also writes the UI-only keys (the
    // permalink wants them; a request does not).
    function _advToParams(adv, p, withUi) {
      const a = _advClean(adv);
      for (const k of ADV_KEYS) if (a[k] != null) p.set(k, a[k]);
      if (withUi) for (const k of ADV_UI_KEYS) if (a[k] != null) p.set(k, a[k]);
      return p;
    }
    // The other direction: the filters a query string names.
    function _advPick(sp) {
      const o = {};
      for (const k of ADV_KEYS.concat(ADV_UI_KEYS)) { const v = sp.get(k); if (v != null) o[k] = v; }
      return _advClean(o);
    }
    // The whole search as a local link (Q616): query, every filter, the order, the view.
    function _advPermalink(query, adv, extra) {
      const sp = new URLSearchParams();
      sp.set("analyze", query || "");
      _advToParams(adv, sp, true);
      const x = extra || {};
      if (x.sort_by) { sp.set("sort_by", x.sort_by); sp.set("sort_dir", x.sort_dir || "desc"); }
      if (x.view && x.view !== "table") sp.set("view", x.view);
      return sp.toString();
    }
    // API form -> the stored form of a saved search (`AdvancedSearch`'s own field
    // names). The Search tab's source NAME has no stored form: the caller resolves it
    // to ids first and refuses when it cannot.
    function _advToWatchFilters(adv) {
      const a = _advClean(adv), f = {};
      const list = (v) => String(v || "").split(",").map((x) => x.trim()).filter(Boolean);
      const langs = a.langs ? list(a.langs) : (a.language ? [a.language] : []);
      if (langs.length) f.langs = langs;
      if (a.language && !a.langs) f.lang_basis = "asserted";
      else if (a.lang_basis) f.lang_basis = a.lang_basis;
      if (a.sources) f.source_ids = list(a.sources).map(Number).filter((n) => Number.isFinite(n));
      if (a.countries) f.countries = list(a.countries);
      if (a.regions) f.regions = list(a.regions);
      if (a.start_date) f.published_from = a.start_date;
      if (a.end_date) f.published_to = a.end_date;
      for (const k of ["collected_from", "collected_to", "mentions_from", "mentions_to"]) if (a[k]) f[k] = a[k];
      for (const k of ["words_min", "words_max", "near"]) if (a[k] != null) f[k] = Number(a[k]);
      if (a.sentiment) f.sentiments = list(a.sentiment);
      if (a.include_quarantined === "true") f.include_quarantined = true;
      if (a.exact === "true") f.exact = true;
      return f;
    }
    function _advFromWatchFilters(f) {
      f = f || {};
      const j = (v) => Array.isArray(v) ? v.join(",") : v;
      return _advClean({
        langs: j(f.langs), lang_basis: f.lang_basis, sources: j(f.source_ids),
        countries: j(f.countries), regions: j(f.regions),
        start_date: f.published_from, end_date: f.published_to,
        collected_from: f.collected_from, collected_to: f.collected_to,
        words_min: f.words_min, words_max: f.words_max, sentiment: j(f.sentiments),
        mentions_from: f.mentions_from, mentions_to: f.mentions_to,
        include_quarantined: f.include_quarantined ? "true" : "",
        exact: f.exact ? "true" : "", near: f.near,
      });
    }

    // The query grammar's token class, mirrored from `fts._GRAMMAR_TOKEN_RE` so the
    // chips split the box exactly where the server will. Positions are kept, because a
    // chip edits its own span of the box and nothing else (Q602: two-way).
    const _ADV_TOKEN_RE = /NEAR\([^()]*\)|(?:title|author|source|url|tag):=?(?:"[^"]*"\**|[^\s()"]+)|"[^"]*"\**|\(|\)|[^\s()"]+/gi;
    function _advTokens(q) {
      const out = [], re = new RegExp(_ADV_TOKEN_RE.source, "gi");
      let m;
      while ((m = re.exec(String(q || ""))) !== null) out.push({text: m[0], start: m.index, end: m.index + m[0].length});
      return out;
    }
    // The chips a query holds: field filters and NEAR groups, each with the span of the
    // box it came from (a NOT just before it included, as that NOT belongs to it).
    function _advParse(q) {
      const toks = _advTokens(q), chips = [];
      for (let i = 0; i < toks.length; i++) {
        let tk = toks[i];
        // Row 1054: a leading "-" excludes as NOT does (fts._minus_as_not): "-title:oil" is a NOT'd chip.
        const minus = tk.text.length > 1 && tk.text[0] === "-" && /^-(?:title|author|source|url|tag):/i.test(tk.text)
          && (tk.start === 0 || /[\s(]/.test(String(q)[tk.start - 1]));
        if (minus) tk = {text: tk.text.slice(1), start: tk.start + 1, end: tk.end};
        const neg = minus || (i > 0 && toks[i - 1].text === "NOT");
        const start = minus ? tk.start - 1 : (neg ? toks[i - 1].start : tk.start);
        // Sliced, not matched: the token regex only yields NEAR( ... ) here (the server's
        // twin of a `NEAR\((.*)\)` pattern was a polynomial-backtracking finding).
        const isNear = tk.text.slice(0, 5).toUpperCase() === "NEAR(" && tk.text.endsWith(")");
        if (isNear) {
          let inner = tk.text.slice(5, -1), dist = null;
          // After the LAST comma, when that is a bare integer (split, not one lazy regex
          // over the body: the server's twin was a polynomial-backtracking finding).
          const cut = inner.lastIndexOf(",");
          const tail = cut >= 0 ? /^\s*(-?\d+)\s*$/.exec(inner.slice(cut + 1)) : null;
          if (tail) { dist = parseInt(tail[1], 10); inner = inner.slice(0, cut); }
          const items = (inner.match(/"[^"]*"|[^\s",]+/g) || []).map((x) => x.replace(/^"|"$/g, ""));
          chips.push({kind: "near", items, dist, neg, start, end: tk.end});
          continue;
        }
        const m = /^(title|author|source|url|tag):(=?)([\s\S]*)$/i.exec(tk.text);
        if (m) {
          let raw = m[3], mode = m[2] ? "exact" : "contains";
          if (!m[2] && raw.endsWith("*")) { mode = "prefix"; raw = raw.replace(/\*+$/, ""); }
          if (raw.length >= 2 && raw[0] === '"' && raw.endsWith('"')) raw = raw.slice(1, -1);
          chips.push({kind: "field", field: m[1].toLowerCase(), mode, value: raw.trim(), neg, start, end: tk.end});
        }
      }
      return chips;
    }
    function _advQuoteVal(v, guardStar) {
      v = String(v == null ? "" : v).replace(/"/g, "");
      return (!v || /[\s()]/.test(v) || (guardStar && /\*$/.test(v))) ? '"' + v + '"' : v;
    }
    function _advFieldToken(c) {
      return (c.neg ? "NOT " : "") + c.field + ":" + (c.mode === "exact" ? "=" : "")
        + _advQuoteVal(c.value, true) + (c.mode === "prefix" ? "*" : "");
    }
    function _advNearToken(c) {
      const items = (c.items || []).map((x) => String(x).replace(/[",]/g, "").trim()).filter(Boolean)
        .map((x) => (/[\s()]/.test(x) ? '"' + x + '"' : x));
      return (c.neg ? "NOT " : "") + "NEAR(" + items.join(" ")
        + (c.dist != null && c.dist !== "" ? ", " + c.dist : "") + ")";
    }
    // Replaces [start, end) of the box with `text`. Removing a chip also drops an AND /
    // OR it leaves dangling at the seam, so a removal never leaves a query that fails.
    function _advSplice(q, start, end, text) {
      let a = String(q || "").slice(0, start).replace(/\s+$/, "");
      let b = String(q || "").slice(end).replace(/^\s+/, "");
      if (!text) {
        const aOp = /(?:^|\s)(AND|OR)$/.test(a), bOp = /^(AND|OR)(?:\s|$)/.test(b);
        if (aOp && (!b || bOp)) a = a.replace(/(?:^|\s)(AND|OR)$/, "");
        else if (!a && bOp) b = b.replace(/^(AND|OR)(?:\s+|$)/, "");
      }
      return [a.trim(), text, b.trim()].filter(Boolean).join(" ");
    }
    function _advAppend(q, token) {
      q = String(q || "").trim();
      return q ? q + " " + token : token;
    }

    // -- the ordering statement and "did you mean" (shared by both lists) -------- //

    function _anOrderingHtml(o) {
      if (!o || !o.statement) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const dir = o.direction ? " " + t(o.direction === "asc" ? "Ascending" : "Descending") : "";
      // R864 (3), row 508: at the cap a sort other than relevance ordered the most relevant matches only -- a
      // visible line, never a hover, because it changes which articles the reader sees.
      const tfx = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => (v && v[k] != null ? String(v[k]) : _m)));
      const cap = o.cap_statement
        ? `<div class="an-order-cap" data-cap="${esc(String(o.among_most_relevant || ""))}">${esc(tfx(o.cap_statement, {n: o.among_most_relevant}))}</div>`
        : "";
      return `<div class="an-order muted" data-order-by="${esc(o.by || "")}">${esc(t(o.statement))}`
        + (dir ? ` <span>(${esc(dir.trim())})</span>` : "") + `</div>` + cap;
    }
    // Q605 = b: OFFERED, never run. The suggested query is a button the reader may
    // press; the results beside it are the query exactly as typed. The caveat (the
    // table's freshness) and the method are visible, not behind a toggle.
    function _advDymHtml(d) {
      if (!d || !d.query) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const lim = d.limits || {};
      const method = (lim.max_distance != null)
        ? tf("Words within {d} edits (1 for words of {n} letters or fewer) among your keywords seen in at least {m} articles. Nearest first, then the one in more articles.",
          {d: lim.max_distance, n: lim.short_word, m: lim.min_articles})
        : "";
      const built = d.built_at ? tf("Suggestion table built {when}.", {when: ooIsoDateTime(d.built_at)}) : "";
      return `<div class="adv-dym note">${esc(t("Did you mean"))} `
        + `<button type="button" class="tiny" data-adv-dym="${esc(d.query)}" data-i18n-dyn>${esc(d.query)}</button>`
        + `<div class="adv-caveat">${esc(t(d.caveat || ""))} ${esc(built)}</div>`
        + (method ? `<div class="hint muted">${esc(method)}</div>` : "") + `</div>`;
    }
    function _anQuarantineNote(a) {
      if (!a || !a.quarantined) return "";
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return `<div class="an-q-reason">${ooLabelHtml(esc(t("Quarantined")), esc(a.quarantine_reason || t("no reason recorded")))}</div>`;
    }
    // Q615: list (cards) or table. A VIEW over the same page of rows: it issues no
    // request and changes no count. Remembered per viewer, and carried by the link.
    let _anArtView = (() => { try { return localStorage.getItem("oo.an.artview") === "list" ? "list" : "table"; } catch (_e) { return "table"; } })();
    const _AN_TABLE_COLS = 7;
    function _anViewControl() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const seg = (v, label) => `<button type="button" class="ghost tiny${_anArtView === v ? " on" : ""}"`
        + ` aria-pressed="${_anArtView === v}" data-an-view="${v}">${esc(label)}</button>`;
      return `<div class="row" style="gap:6px;align-items:center;margin-top:6px">`
        + _anCtlLabel(t("Show as")) + seg("table", t("Table")) + seg("list", t("List")) + `</div>`;
    }
    function _anSetView(v) {
      _anArtView = v === "list" ? "list" : "table";
      try { localStorage.setItem("oo.an.artview", _anArtView); } catch (_e) { /* private mode */ }
      const arts = $("an-art-list") || $("an-articles");
      if (arts && _anArtLast) _anDrawArticles(arts, _anArtLast);
    }

    // -- the builder's controls ------------------------------------------------ //

    let _advFacets = null, _advFacetsP = null, _advPending = null;
    let _advPubTs = null, _advColTs = null, _advLegacySrc = "", _advWired = false;
    function _advActive() {
      const tb = _anTabs.find((x) => x.id === _anActiveId);
      return tb ? _advLegacy(tb) : {};
    }
    function _advMulti(id) {
      const el = $(id); if (!el) return [];
      return Array.from(el.selectedOptions || []).map((o) => o.value).filter(Boolean);
    }
    function _advSetMulti(id, csv) {
      const el = $(id); if (!el) return;
      const want = new Set(String(csv || "").split(",").map((x) => x.trim()).filter(Boolean));
      // A value the list does not hold yet (a language the corpus has since lost, a
      // source id from a shared link) is ADDED as an option rather than dropped, so a
      // filter is never silently widened because its value is not in today's facets.
      // The country list is matched through the key: a saved filter written when the facet
      // spoke alpha-2 must tick today's alpha-3 row, not add a bare duplicate beside it.
      const same = id === "adv-countries" ? (a, b) => ooCountryKey(a) === ooCountryKey(b) : (a, b) => a === b;
      const has = (v, o) => same(v, o.value);
      for (const v of want) {
        if (!Array.from(el.options).some((o) => has(v, o))) {
          const o = document.createElement("option"); o.value = v; o.textContent = v; el.appendChild(o);
        }
      }
      Array.from(el.options).forEach((o) => { o.selected = Array.from(want).some((v) => has(v, o)); });
    }
    function _advTsRead(ts, fromKey, toKey, scaleKey, out) {
      if (!ts || !ts.get) return;
      const g = ts.get(), b = ts.bounds ? ts.bounds() : {};
      // A bound is sent only when narrowed off the span's own edge, so a plain search
      // never silently excludes an article the span did not know about yet.
      if (g.from && b.min && g.from > b.min) out[fromKey] = g.from;
      if (g.to && b.max && g.to < b.max) out[toKey] = g.to;
      if (g.scale && g.scale !== "day") out[scaleKey] = g.scale;
    }
    function _advRead() {
      const a = {};
      const langs = _advMulti("an-adv-lang");
      if (langs.length) { a.langs = langs.join(","); a.lang_basis = ($("adv-lang-basis") || {}).value || "any"; }
      for (const [id, key] of [["adv-sources", "sources"], ["adv-countries", "countries"], ["adv-regions", "regions"]]) {
        const v = _advMulti(id); if (v.length) a[key] = v.join(",");
      }
      if (_advLegacySrc) a.source = _advLegacySrc;
      _advTsRead(_advPubTs, "start_date", "end_date", "published_scale", a);
      _advTsRead(_advColTs, "collected_from", "collected_to", "collected_scale", a);
      for (const [id, key] of [["adv-words-min", "words_min"], ["adv-words-max", "words_max"],
        ["adv-mentions-from", "mentions_from"], ["adv-mentions-to", "mentions_to"]]) {
        const el = $(id); if (el && el.value !== "") a[key] = el.value;
      }
      const sent = Array.from(document.querySelectorAll("#an-advanced .adv-sent:checked")).map((x) => x.value);
      if (sent.length) a.sentiment = sent.join(",");
      if ($("adv-quarantined") && $("adv-quarantined").checked) a.include_quarantined = "true";
      if ($("an-adv-exact") && $("an-adv-exact").checked) a.exact = "true";
      // NEAR's distance is sent only as a per-search OVERRIDE of the reader's saved
      // default: the server applies that default itself to every search that names none.
      const nd = $("adv-near-default");
      const pref = (_advFacets && _advFacets.near) ? String(_advFacets.near.default) : null;
      if (nd && nd.value !== "" && nd.value !== pref) a.near = nd.value;
      return _advClean(a);
    }
    function _advWrite(adv) {
      const a = _advClean(adv);
      const set = (id, v) => { const el = $(id); if (el) el.value = v == null ? "" : v; };
      set("adv-lang-basis", a.lang_basis || (a.language && !a.langs ? "asserted" : "any"));
      set("adv-words-min", a.words_min); set("adv-words-max", a.words_max);
      set("adv-mentions-from", a.mentions_from); set("adv-mentions-to", a.mentions_to);
      const sent = new Set(String(a.sentiment || "").split(","));
      document.querySelectorAll("#an-advanced .adv-sent").forEach((x) => { x.checked = sent.has(x.value); });
      if ($("adv-quarantined")) $("adv-quarantined").checked = a.include_quarantined === "true";
      if ($("an-adv-exact")) $("an-adv-exact").checked = a.exact === "true";
      if (a.near != null) set("adv-near-default", a.near);
      else if (_advFacets && _advFacets.near) set("adv-near-default", _advFacets.near.default);
      _advLegacySrc = a.source || "";
      _advRenderLegacySrc();
      // The lists and the two time ranges need the facets (their options, the spans).
      _advPending = a;
      if (_advFacets) _advApplyPending();
      else _advLoadFacets();
    }
    function _advApplyPending() {
      const a = _advPending; if (!a) return;
      _advPending = null;
      _anFillLangSelect();
      _advSetMulti("an-adv-lang", a.langs || a.language || "");
      _advSetMulti("adv-sources", a.sources || "");
      _advSetMulti("adv-countries", a.countries || "");
      _advSetMulti("adv-regions", a.regions || "");
      if (_advPubTs && _advPubTs.set) {
        const b = _advPubTs.bounds();
        _advPubTs.set(a.start_date || b.min, a.end_date || b.max, a.published_scale || "day");
      }
      if (_advColTs && _advColTs.set) {
        const b = _advColTs.bounds();
        _advColTs.set(a.collected_from || b.min, a.collected_to || b.max, a.collected_scale || "day");
      }
    }
    function _advRenderLegacySrc() {
      const host = $("adv-legacy-src"); if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      host.innerHTML = _advLegacySrc
        ? `<span class="pill">${ooLabelHtml(esc(t("Source name")), `<span data-i18n-dyn>${esc(_advLegacySrc)}</span>`)}`
          + ` <button type="button" class="adv-x ghost tiny" data-adv-legacy-x title="${esc(t("Remove"))}" aria-label="${esc(t("Remove"))}">✕</button></span>`
        : "";
    }
    // The facets: the lists' options (with counts), the caveats, the NEAR default and
    // the two spans. One request, cached for the page; a failure leaves the lists as
    // they were and says so, never a silently empty filter.
    function _advLoadFacets() {
      if (_advFacetsP) return _advFacetsP;
      _advFacetsP = api("/api/search/facets").then((d) => {
        _advFacets = d; _advFillFacets(d); _advApplyPending(); return d;
      }).catch((e) => {
        _advFacetsP = null;
        const n = $("an-adv-note");
        if (n) n.textContent = _failMsg("Could not load the filter lists: {error}", e);
        return null;
      });
      return _advFacetsP;
    }
    function _advFillFacets(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const n = (v) => (typeof fmtNum === "function") ? fmtNum(v, 0) : String(v);
      // Languages: the twelve first (flag + native name, invariant #15), then every
      // other language the corpus holds; each with the corpus' own count.
      _anFillLangSelect();
      const ls = $("an-adv-lang");
      if (ls) {
        const counts = {};
        (d.languages || []).forEach((l) => { counts[l.code] = (l.asserted || 0) + (l.detected || 0); });
        Array.from(ls.options).forEach((o) => {
          if (o.dataset.base == null) o.dataset.base = o.textContent;
          o.textContent = o.dataset.base + (counts[o.value] ? " · " + n(counts[o.value]) : "");
        });
        const have = new Set(Array.from(ls.options).map((o) => o.value));
        (d.languages || []).forEach((l) => {
          if (have.has(l.code)) return;
          const o = document.createElement("option");
          o.value = l.code; o.dataset.base = l.code;
          o.textContent = l.code + " · " + n((l.asserted || 0) + (l.detected || 0));
          ls.appendChild(o);
        });
      }
      const fill = (id, rows, val, label) => {
        const el = $(id); if (!el) return;
        const keep = new Set(_advMulti(id));
        // dir="auto": a Latin source name in the Arabic interface sat right-aligned and
        // was clipped on its LEFT, hiding the start of the name (walked 2026-09-30).
        el.innerHTML = rows.map((r) => `<option value="${esc(String(val(r)))}" dir="auto"${keep.has(String(val(r))) ? " selected" : ""}>${esc(label(r))}</option>`).join("");
      };
      fill("adv-sources", d.sources || [], (r) => r.id,
        (r) => (r.name || r.domain || ("#" + r.id)) + (r.domain && r.name !== r.domain ? " (" + r.domain + ")" : "") + " · " + n(r.articles || 0));
      fill("adv-countries", d.countries || [], (r) => r.code,
        (r) => (r.display || r.code) + " " + (r.name || "") + " · " + n(r.sources || 0));
      fill("adv-regions", d.regions || [], (r) => r.region, (r) => r.region + " · " + n(r.sources || 0));
      const cav = d.caveats || {};
      for (const k of ["words", "sentiment", "mentions", "quarantine"]) {
        const el = $("adv-cav-" + k); if (el) ooLive(el, () => cav[k] ? t(cav[k]) : "");
      }
      const nd = $("adv-near-default");
      if (nd && d.near) { nd.min = d.near.min; nd.max = d.near.max; if (nd.value === "") nd.value = d.near.default; }
      const spans = d.spans || {};
      const mk = (id, sp) => ooTimeScope($(id), sp && sp.min && sp.max
        ? {min: sp.min, max: sp.max, from: sp.min, to: sp.max} : {});
      _advPubTs = mk("adv-published", spans.published);
      _advColTs = mk("adv-collected", spans.collected);
    }
    // Language switch: the caveats are the server's sentences through t(), drawn by
    // JS, so the DOM walker cannot reach them. Redrawn from the cached facets.
    function _advRepaintCaveats() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const cav = (_advFacets && _advFacets.caveats) || {};
      for (const k of ["words", "sentiment", "mentions", "quarantine"]) {
        const el = $("adv-cav-" + k); if (el && cav[k]) el.textContent = t(cav[k]);
      }
      _advRenderChips(); _advRenderLegacySrc(); _advNewFieldCost();
    }

    // -- the chips (Q602): the box's field filters and NEAR groups, editable ------ //

    const _ADV_FIELD_LABEL = {title: "Title", author: "Author", source: "Source", url: "Address (URL)", tag: "Source tag"};
    const _ADV_MODE_LABEL = {contains: "contains", prefix: "starts with", exact: "is exactly"};
    // Each mode's meaning AND its cost (Q611's note, S2): the title's contains and
    // starts-with are answered by the search index; everything else compares the
    // stored field of every candidate article, which is not an index operation.
    function _advModeTip(field, mode) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const what = mode === "exact" ? t("The whole field must equal the value, and nothing else.")
        : mode === "prefix" ? t("The field must begin with the value.")
        : t("The value may appear anywhere in the field.");
      const cost = (field === "title" && mode !== "exact")
        ? t("Answered by the search index: fast on any corpus.")
        : t("Not an index operation: the field of every candidate article is compared, so it is slower on a large corpus.");
      return what + " " + cost;
    }
    function _advNewFieldCost() {
      const el = $("adv-nf-cost"); if (!el) return;
      el.textContent = _advModeTip(($("adv-nf-field") || {}).value || "title", ($("adv-nf-mode") || {}).value || "contains");
      const m = $("adv-nf-mode"); if (m) m.title = el.textContent;
    }
    function _advRenderChips() {
      const host = $("adv-chips"), box = $("an-adv-query"); if (!host || !box) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const chips = _advParse(box.value);
      host.innerHTML = chips.map((c, i) => {
        const x = `<button type="button" class="adv-x" data-adv-chip-x="${i}" title="${esc(t("Remove"))}" aria-label="${esc(t("Remove"))}">✕</button>`;
        const neg = `<label title="${esc(t("Leaves out the articles this matches."))}"><input type="checkbox" data-adv-chip="${i}" data-k="neg"${c.neg ? " checked" : ""}> ${esc(t("leave out"))}</label>`;
        if (c.kind === "near") {
          return `<span class="adv-chip${c.neg ? " neg" : ""}" role="group" aria-label="NEAR">`
            + `<b title="${esc(t("Two or more words within a number of words of each other, in any order. The number is the most words allowed between them."))}">NEAR</b>`
            + `<input class="adv-v" data-adv-chip="${i}" data-k="items" value="${esc((c.items || []).join(" "))}" aria-label="${esc(t("Words"))}" dir="auto" data-i18n-dyn>`
            + `<span class="muted">${esc(t("within"))}</span>`
            + `<input type="number" class="adv-near-n" data-adv-chip="${i}" data-k="dist" min="0" max="1000" step="1" `
            + `value="${c.dist != null ? c.dist : ""}" placeholder="${esc(String(($("adv-near-default") || {}).value || ADV_NEAR_SERVER_DEFAULT))}" aria-label="${esc(t("Distance in words"))}">`
            + neg + x + `</span>`;
        }
        const fsel = Object.keys(_ADV_FIELD_LABEL).map((f) => `<option value="${f}"${f === c.field ? " selected" : ""}>${esc(t(_ADV_FIELD_LABEL[f]))}</option>`).join("");
        const msel = Object.keys(_ADV_MODE_LABEL).map((m) => `<option value="${m}"${m === c.mode ? " selected" : ""}>${esc(t(_ADV_MODE_LABEL[m]))}</option>`).join("");
        return `<span class="adv-chip${c.neg ? " neg" : ""}" role="group" aria-label="${esc(t(_ADV_FIELD_LABEL[c.field] || c.field))}">`
          + `<select data-adv-chip="${i}" data-k="field" aria-label="${esc(t("Field"))}">${fsel}</select>`
          + `<select data-adv-chip="${i}" data-k="mode" aria-label="${esc(t("Match mode"))}" title="${esc(_advModeTip(c.field, c.mode))}">${msel}</select>`
          + `<input class="adv-v" data-adv-chip="${i}" data-k="value" value="${esc(c.value)}" aria-label="${esc(t("Field value"))}" dir="auto" data-i18n-dyn>`
          + neg + x + `</span>`;
      }).join("");
    }
    function _advChipEdit(i, key, value) {
      const box = $("an-adv-query"); if (!box) return;
      const chips = _advParse(box.value), c = chips[i]; if (!c) return;
      if (key === "neg") c.neg = !!value;
      else if (key === "items") c.items = String(value || "").split(/\s+/).filter(Boolean);
      else if (key === "dist") c.dist = (value === "" || value == null) ? null : Math.max(0, Math.min(1000, parseInt(value, 10) || 0));
      else c[key] = value;
      box.value = _advSplice(box.value, c.start, c.end, c.kind === "near" ? _advNearToken(c) : _advFieldToken(c));
      _advRenderChips();
    }
    function _advChipRemove(i) {
      const box = $("an-adv-query"); if (!box) return;
      const c = _advParse(box.value)[i]; if (!c) return;
      box.value = _advSplice(box.value, c.start, c.end, "");
      _advRenderChips();
    }
    function _advInsertAtCaret(text) {
      const box = $("an-adv-query"); if (!box) return;
      const s0 = box.selectionStart != null ? box.selectionStart : box.value.length;
      const s1 = box.selectionEnd != null ? box.selectionEnd : s0;
      const before = box.value.slice(0, s0).replace(/\s+$/, ""), after = box.value.slice(s1).replace(/^\s+/, "");
      box.value = [before, text, after].filter(Boolean).join(" ");
      const at = (before ? before.length + 1 : 0) + text.length;
      try { box.focus(); box.setSelectionRange(at, at); } catch (_e) { /* not focusable yet */ }
      _advRenderChips();
    }

    // -- the saved search, the link, the NEAR default ----------------------------- //

    async function _advSave() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const note = $("an-adv-note");
      const q = ($("an-adv-query").value || "").trim();
      const adv = _advRead();
      // The Search tab's source NAME has no stored form: resolve it to the source ids
      // that carry that name, or refuse -- a saved search that quietly lost a filter
      // would re-run wider than the search it claims to be.
      if (adv.source) {
        const ids = ((_advFacets && _advFacets.sources) || []).filter((s) => s.name === adv.source).map((s) => s.id);
        if (!ids.length) { if (note) ooLive(note, () => t("Pick the source from the Sources list first: a saved search keeps sources by their identity, not by name.")); return; }
        adv.sources = ids.join(","); delete adv.source;
      }
      const filters = _advToWatchFilters(adv);
      if (!q && !Object.keys(filters).length) { if (note) ooLive(note, () => t("Type a search or pick a filter first.")); return; }
      const name = prompt(t("Name this saved search:"), q || t("Filtered search"));
      if (name == null) return;
      try {
        await api("/api/watches", {method: "POST", body: JSON.stringify({
          name: name.trim() || q || t("Filtered search"), query: q, threshold: 0, window_days: 7, filters})});
        if (note) ooLive(note, () => t("Saved. Find it in Insights → Watches; it never fires a Lead."));
        if (typeof loadWatches === "function" && $("wt-list")) loadWatches();
      } catch (e) {
        if (note) ooLive(note, () => tf("Could not save: {error}", {error: e.message}));
      }
    }
    async function _advCopyLink() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const q = ($("an-adv-query").value || "").trim();
      const sb = $("an-adv-sort"), dr = $("an-adv-dir");
      const url = location.origin + "/?" + _advPermalink(q, _advRead(),
        {sort_by: sb && sb.value, sort_dir: dr && dr.value, view: _anArtView});
      const note = $("an-adv-note");
      try { await navigator.clipboard.writeText(url); if (note) ooLive(note, () => t("Link copied. It opens this search on this machine.")); }
      catch (_e) { prompt(t("Copy this link:"), url); }
    }
    async function _advSaveNearDefault() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const v = parseInt(($("adv-near-default") || {}).value, 10);
      const note = $("an-adv-note");
      try {
        await api("/api/settings", {method: "PUT", body: JSON.stringify({search_near_default: v})});
        if (_advFacets && _advFacets.near) _advFacets.near.default = v;
        if (note) ooLive(note, () => tf("Saved: a NEAR without its own number now means {n} words.", {n: v}));
      } catch (e) { if (note) ooLive(note, () => tf("Could not save: {error}", {error: e.message})); }
    }

    // -- the local history (Q614 = a + its note) ---------------------------------- //

    let _advHist = null;   // {enabled, entries, caveat} once read
    async function _advHistLoad() {
      try { _advHist = await api("/api/search/history"); }
      catch (_e) { _advHist = null; }
      _advHistRender();
      _anTabsFollowHistory();   // row 1027: on keeps the open tabs stored, off removes the stored copy
      return _advHist;
    }
    function _advHistRender() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const on = $("adv-hist-on"), list = $("adv-hist-list"); if (!list) return;
      if (on) on.checked = !!(_advHist && _advHist.enabled);
      const es = (_advHist && _advHist.enabled && _advHist.entries) || [];
      list.innerHTML = es.length ? es.map((e, i) => {
        const bits = _advSummary(e.params || {});
        return `<li><button type="button" class="ghost tiny" data-adv-hist="${i}">`
          + `<span data-i18n-dyn>${esc(e.query || t("(filtered)"))}</span></button>`
          + (bits.length ? ` <span class="muted">${esc(bits.join(" · "))}</span>` : "")
          + ` <span class="muted">${esc(ooIsoDateTime(e.at))}</span></li>`;
      }).join("") : `<li class="muted">${esc(_advHist && _advHist.enabled ? t("No searches kept yet.") : t("History is off."))}</li>`;
    }
    // Records a search the reader RAN -- only when they turned history on. Best effort:
    // a history write must never fail the search it describes.
    function _advHistRecord(query, adv) {
      // Not read yet (the Search tab used before the analysis window): read it first,
      // then record -- the on/off state is the server's, never assumed.
      if (_advHist === null) { _advHistLoad().then((h) => { if (h) _advHistRecord(query, adv); }); return; }
      if (!_advHist || !_advHist.enabled) return;
      const params = _advClean(adv);
      if (!String(query || "").trim() && !Object.keys(params).length) return;
      api("/api/search/history", {method: "POST", body: JSON.stringify({query: query || "", params})})
        .then(() => { if ($("adv-hist") && $("adv-hist").open) _advHistLoad(); })
        .catch(() => { /* off in another window, or the store is busy: nothing to do */ });
    }
    async function _advHistToggle(on) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      try {
        await api("/api/settings", {method: "PUT", body: JSON.stringify({search_history_enabled: !!on})});
      } catch (e) {
        const n = $("an-adv-note"); if (n) ooLive(n, () => tf("Could not save: {error}", {error: e.message}));
      }
      await _advHistLoad();
      const n = $("an-adv-note");
      if (n) ooLive(n, () => on ? t("Search history is on. It stays on this machine.") : t("Search history is off. Nothing new is kept."));
    }
    async function _advHistClear() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!confirm(t("Delete every entry of your search history, and close the open search tabs?"))) return;
      try { await api("/api/search/history", {method: "DELETE"}); } catch (_e) { /* reported by the reload */ }
      // Row 1027 (R1021): the stored tabs are search history too. They go with it: closed here and removed from this
      // browser's storage, so the next save cannot write them back.
      _anTabs = []; _anActiveId = null; _anRenderStrip(); _anShowEmpty(); _anForgetStoredTabs();
      await _advHistLoad();
    }
    // Q614's note: the choice offered at first launch (unlock.html, after the legal
    // step) is made BEFORE the corpus exists, so the page keeps it in this browser and
    // the app applies it on its first load, once, then forgets it.
    const ADV_HIST_FIRSTRUN_KEY = "oo.search.history.firstrun";
    async function _advApplyFirstRunHistoryChoice() {
      let v = null;
      try { v = localStorage.getItem(ADV_HIST_FIRSTRUN_KEY); } catch (_e) { return; }
      if (v !== "on" && v !== "off") return;
      try {
        if (v === "on") await api("/api/settings", {method: "PUT", body: JSON.stringify({search_history_enabled: true})});
        localStorage.removeItem(ADV_HIST_FIRSTRUN_KEY);
      } catch (_e) { /* kept for the next load: the choice is not lost to a busy store */ }
    }

    // A one-line summary of a filter set, for the tab's "Filtered" note and history.
    function _advSummary(adv) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const a = _advClean(adv), parts = [];
      const names = (csv, rows, key, label) => String(csv).split(",").map((v) => {
        const r = (rows || []).find((x) => String(x[key]) === v); return r ? label(r) : v;
      }).join(", ");
      if (a.langs) parts.push(ooLabelText(t("language"), a.langs));
      if (a.language) parts.push(ooLabelText(t("language"), a.language));
      if (a.sources) parts.push(ooLabelText(t("source"), names(a.sources, _advFacets && _advFacets.sources, "id", (r) => r.name || r.domain)));
      if (a.source) parts.push(ooLabelText(t("source"), a.source));
      if (a.countries) parts.push(ooLabelText(t("country"), a.countries.toUpperCase()));
      if (a.regions) parts.push(ooLabelText(t("region"), a.regions));
      if (a.start_date || a.end_date) parts.push(ooLabelText(t("published"), (a.start_date || "…") + " → " + (a.end_date || "…")));
      if (a.collected_from || a.collected_to) parts.push(ooLabelText(t("collected"), (a.collected_from || "…") + " → " + (a.collected_to || "…")));
      if (a.words_min || a.words_max) parts.push(ooLabelText(t("words"), ooLtrIsolate((a.words_min || "0") + "–" + (a.words_max || "∞"))));
      if (a.sentiment) parts.push(ooLabelText(t("tone"), a.sentiment.split(",").map((x) => t(x)).join(", ")));
      if (a.mentions_from || a.mentions_to) parts.push(ooLabelText(t("mentions a date"), (a.mentions_from || "…") + " → " + (a.mentions_to || "…")));
      if (a.include_quarantined) parts.push(t("quarantined included"));
      if (a.exact) parts.push(t("exact accents and case"));
      if (a.near) parts.push(ooLabelText("NEAR", a.near));
      return parts;
    }

    // -- wiring: once, with delegated listeners (no inline handlers) -------------- //

    function _advInit() {
      if (_advWired || !$("an-advanced")) return;
      _advWired = true;
      const panel = $("an-advanced");
      const box = $("an-adv-query");
      box.addEventListener("input", _advRenderChips);
      box.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); anRunAdvanced(); } });
      panel.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b || !panel.contains(b)) return;
        if (b.dataset.op) _advInsertAtCaret(b.dataset.op);
        else if (b.id === "adv-add-near") {
          const d = ($("adv-near-default") || {}).value || ADV_NEAR_SERVER_DEFAULT;
          box.value = _advAppend(box.value, "NEAR(, " + d + ")"); _advRenderChips();
          const inp = panel.querySelector('#adv-chips .adv-chip:last-child input.adv-v'); if (inp) inp.focus();
        }
        else if (b.id === "adv-add-prefix") _advInsertAtCaret("*");
        else if (b.id === "adv-nf-add") {
          const v = ($("adv-nf-value").value || "").trim(); if (!v) { $("adv-nf-value").focus(); return; }
          box.value = _advAppend(box.value, _advFieldToken({field: $("adv-nf-field").value,
            mode: $("adv-nf-mode").value, value: v, neg: $("adv-nf-neg").checked}));
          $("adv-nf-value").value = ""; $("adv-nf-neg").checked = false; _advRenderChips();
        }
        else if (b.dataset.advChipX != null) _advChipRemove(parseInt(b.dataset.advChipX, 10));
        else if (b.dataset.advLegacyX != null) { _advLegacySrc = ""; _advRenderLegacySrc(); }
        else if (b.id === "adv-run") anRunAdvanced();
        else if (b.id === "adv-reset") { _advWrite({}); _advRenderChips(); }
        else if (b.id === "adv-save") _advSave();
        else if (b.id === "adv-link") _advCopyLink();
        else if (b.id === "adv-near-save") _advSaveNearDefault();
        else if (b.id === "adv-hist-clear") _advHistClear();
        else if (b.dataset.advHist != null) {
          const en = ((_advHist && _advHist.entries) || [])[parseInt(b.dataset.advHist, 10)];
          if (en) { box.value = en.query || ""; _advWrite(en.params || {}); _advRenderChips(); anRunAdvanced(); }
        }
      });
      panel.addEventListener("change", (e) => {
        const el = e.target;
        if (el.dataset && el.dataset.advChip != null) {
          _advChipEdit(parseInt(el.dataset.advChip, 10), el.dataset.k, el.type === "checkbox" ? el.checked : el.value);
        } else if (el.id === "adv-nf-field" || el.id === "adv-nf-mode") _advNewFieldCost();
        else if (el.id === "adv-hist-on") _advHistToggle(el.checked);
      });
      $("adv-src-filter").addEventListener("input", (e) => {
        const f = (e.target.value || "").trim().toLowerCase();
        Array.from(($("adv-sources") || {}).options || []).forEach((o) => {
          o.hidden = !!f && !o.textContent.toLowerCase().includes(f) && !o.selected;
        });
      });
      $("adv-hist").addEventListener("toggle", () => { if ($("adv-hist").open) _advHistLoad(); });
      _advNewFieldCost();
      _advHistLoad();
      _advLoadFacets();
    }
    // The list/table switch and "did you mean" live in the two lists, which redraw: one
    // listener on each list's stable host answers every button they ever draw. Wired at
    // boot (it makes no request), because the Search tab can be used before Analysis.
    let _advListsWired = false;
    function _advWireLists() {
      if (_advListsWired) return;
      _advListsWired = true;
      const lists = [$("an-articles"), $("search-meta")].filter(Boolean);
      lists.forEach((host) => host.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        if (b.dataset.anView) _anSetView(b.dataset.anView);
        else if (b.dataset.advDym != null) {
          // The suggestion runs only now, on the reader's press, as a NEW search tab.
          const tb = _anTabs.find((x) => x.id === _anActiveId);
          if (host.id === "search-meta") { $("q").value = b.dataset.advDym; doSearch(); }
          else openAnalysisFor(b.dataset.advDym, {adv: tb ? _advLegacy(tb) : null});
        }
      }));
    }

    // A permalink's list state: the sort and the view. Only values the controls offer
    // are applied -- a hand-edited link cannot put the select into a state it lacks.
    function _anApplyUrlListState(sp) {
      const sb = $("an-adv-sort"), dr = $("an-adv-dir");
      const by = sp.get("sort_by");
      if (sb && by != null && Array.from(sb.options).some((o) => o.value === by)) {
        sb.value = by;
        if (dr) dr.value = sp.get("sort_dir") === "asc" ? "asc" : "desc";
      }
      const v = sp.get("view");
      if (v === "list" || v === "table") {
        _anArtView = v;
        try { localStorage.setItem("oo.an.artview", v); } catch (_e) { /* private mode */ }
      }
    }

    // ===== S05-03: the Place card and the entity ladder's hover (Q415, Q818, Q827) ===== //
    //
    // ONE card, opened from the Where facet's ◎ button and from a Places hit in the command
    // palette. Everything it shows is read from THIS machine (the Place row, the Wikidata item
    // cache, the Wikipedia lane): no request leaves it, so it is not gated by the network
    // consent, and it says so nowhere because there is nothing to disclose. Its lines are t()
    // text composed at render time, so a language switch redraws them from the payload it
    // holds (repaintPlaceCardFromCache, called from app-boot.js's one langchange listener) --
    // and a switch also re-reads the card, because the NAME shown depends on the language.
    // No inline handlers (the CSP since #1199): _placeCardWire binds once.
    let _placeCardLast = null;
    let _placeCardSeq = 0;
    let _placeCardWired = false;

    // Where a place's name came from, in words (Q827: "the source shown in the hover").
    function placeNameSourceText(src) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (src === "osm") return t("Name from OpenStreetMap");
      if (src === "wikidata") return t("Name from Wikidata");
      if (src === "local") return t("No name in your language from OpenStreetMap or Wikidata: this is the local name");
      return "";
    }

    // The ladder's hover for a person or organisation: which item, and which name it was.
    function entityLadderHoverText(e) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      if (!e) return "";
      if (e.translation_declined === "several-items") {
        return t("This name matches several Wikidata items, so none was chosen");
      }
      const parts = [];
      if (e.qid) parts.push(tf("Wikidata item {qid}", {qid: e.qid}));
      if (e.translation_tier === "verified" && e.translation) {
        parts.push(tf("translated from “{name}”", {name: e.name}));
      }
      return parts.join(" · ");
    }

    function _placeCardWire() {
      if (_placeCardWired) return;
      const dlg = $("place-card");
      if (!dlg) return;
      _placeCardWired = true;
      $("pc-close").addEventListener("click", () => dlg.close());
      // S05-11 S3: the Conjunction Lens over the articles naming this place.
      $("pc-body").addEventListener("click", (ev) => {
        const dz = ev.target && ev.target.closest ? ev.target.closest(".pc-dossier") : null;
        if (dz && _placeCardLast && _placeCardLast.qid && typeof openDossier === "function") {
          dlg.close();
          openDossier(_placeCardLast.qid);
          return;
        }
        const b = ev.target && ev.target.closest ? ev.target.closest(".pc-conj") : null;
        const d = _placeCardLast;
        if (!b || !d) return;
        dlg.close();
        openConjunctionLens({place_id: d.id, place_label: (d.title && d.title.name) || d.local_name || d.id});
      });
      // The ◎ buttons are drawn into #an-www by _anWwwHtml; ONE delegated listener serves
      // every redraw, rather than one per button per render.
      const www = $("an-www");
      if (www) {
        www.addEventListener("click", (ev) => {
          const dz = ev.target && ev.target.closest ? ev.target.closest(".an-dossier") : null;
          if (dz) {
            const who = _anFacets && _anFacets.who && _anFacets.who[+dz.getAttribute("data-who-i")];
            if (who && who.qid && typeof openDossier === "function") openDossier(who.qid);
            return;
          }
          const b = ev.target && ev.target.closest ? ev.target.closest(".an-place-card") : null;
          if (!b) return;
          const it = _anFacets && _anFacets.where && _anFacets.where[+b.getAttribute("data-place-i")];
          if (it) openPlaceCardForMention(it.mention);
        });
      }
    }

    // A mention's Place: resolved (and written from the local gazetteer) on the click, then
    // the card. The resolve is a LOCAL write -- the gazetteer is a file on this machine.
    async function openPlaceCardForMention(m) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const r = await api("/api/entities/places/resolve", {method: "POST", body: JSON.stringify(m || {})});
        if (!r.place_id) {
          if (typeof toast === "function") toast(placeUnresolvedText(r.reason));
          return;
        }
        openPlaceCard(r.place_id);
      } catch (e) {
        if (typeof toast === "function") toast(t("Could not open the place card:") + " " + e.message, "err");
      }
    }

    function placeUnresolvedText(reason) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (reason === "country-level") return t("A country has no place card yet: country boundaries arrive with the OpenStreetMap lane.");
      if (reason === "no-osm-object") return t("The gazetteer knows this place but names no OpenStreetMap object for it, so it has no place card.");
      return t("The gazetteer does not know this place, so it has no place card.");
    }

    async function openPlaceCard(placeId) {
      const dlg = $("place-card");
      if (!dlg || !placeId) return;
      _placeCardWire();
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const seq = ++_placeCardSeq;
      $("pc-title").textContent = t("Loading…");  // row 1042: the dialog is named by this heading when it opens
      $("pc-body").innerHTML = "";
      if (!dlg.open) dlg.showModal();
      const lang = (typeof uiLangCode === "function") ? String(uiLangCode()).split("-")[0].toLowerCase() : "en";
      try {
        const d = await api("/api/entities/places/card?" + new URLSearchParams({id: placeId, lang}).toString());
        if (seq !== _placeCardSeq) return;
        _placeCardLast = d;
        renderPlaceCard();
      } catch (e) {
        if (seq !== _placeCardSeq) return;
        $("pc-title").textContent = "";  // no "Loading…" left above the failure
        $("pc-body").innerHTML = `<div class="note err">${esc(t("Could not open the place card:") + " " + e.message)}</div>`;
      }
    }

    function repaintPlaceCardFromCache() {
      const dlg = $("place-card");
      if (!dlg || !dlg.open || !_placeCardLast) return;
      // The shown NAME depends on the language, so the card is re-read, not only redrawn.
      if (_placeCardLast._osmObject) { renderOsmObjectCard(); return; }
      openPlaceCard(_placeCardLast.id);
    }

    // The OSM data's date on the object and place cards (row 286, R775): the extract's date alone while no daily
    // change file was applied, else the extract's date named as the extract's, then the last applied file's own date.
    // Returns HTML (escaped inside); ooOsmUpdatesHtml is in app-core.js, the one wording every OSM surface uses.
    function _osmCardDate(vintage, dd) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const head = !vintage ? t("The extract states no date")
        : ooOsmUpdated(dd) ? tf("OpenStreetMap extract of {date}", {date: ooIsoDate(vintage)})
        : tf("OpenStreetMap data of {date}", {date: ooIsoDate(vintage)});
      return esc(head) + ooOsmUpdatesHtml(dd);
    }

    // R776 (row 292): the gazetteer's date on the place card. A place artifact built after daily OSM change files were applied
    // records "extract+last file" ("2026-10-01+2026-11-19", or "+not-read" when the file's date was not read;
    // src/entities/gazetteer_build.py:compound_vintage), so the card names both, in R775's words, never one date older than
    // the data. A value with no plus sign (every gazetteer built before R776, the world file, nothing applied) reads exactly as before.
    function _gazetteerDate(v) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, vv) => x.replace(/\{(\w+)\}/g, (m, k) => (vv[k] == null ? m : vv[k])));
      if (!v) return esc(t("gazetteer without a vintage"));
      const m = /^([^+]+)\+(.+)$/.exec(String(v));
      if (!m) return esc(tf("gazetteer of {date}", {date: v}));
      const dd = m[2] === "not-read" ? {updates: "date_not_read", last_diff: null} : {updates: "dated", last_diff: m[2]};
      return esc(tf("gazetteer of {date}", {date: m[1]})) + ooOsmUpdatesHtml(dd);
    }

    // S05-04 S5 (Q817): a place of an OSM country that is NOT a notable Place stays a row of
    // the lane, and this card shows that row -- every tag as metadata, the data's date, the
    // caveat visible. A notable object says where its Place card is. Same dialog, no network.
    async function openOsmObjectCard(ref) {
      const dlg = $("place-card");
      if (!dlg || !ref) return;
      _placeCardWire();
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const seq = ++_placeCardSeq;
      $("pc-title").textContent = t("Loading…");  // row 1042: the dialog is named by this heading when it opens
      $("pc-body").innerHTML = "";
      if (!dlg.open) dlg.showModal();
      try {
        const d = await api("/api/osm/objects/" + String(ref).split("/").map(encodeURIComponent).join("/"));
        if (seq !== _placeCardSeq) return;
        _placeCardLast = Object.assign({ _osmObject: true, id: ref }, d);
        renderOsmObjectCard();
      } catch (e) {
        if (seq !== _placeCardSeq) return;
        $("pc-title").textContent = "";  // no "Loading…" left above the failure
        $("pc-body").innerHTML = `<div class="note err">${esc(t("Could not open the place card:") + " " + e.message)}</div>`;
      }
    }

    function renderOsmObjectCard() {
      const d = _placeCardLast;
      if (!d || !d._osmObject) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      $("pc-title").textContent = d.name || d.object;
      const row = (k, v) => v == null || v === "" ? ""
        : `<tr><th style="text-align:start;font-weight:500;padding-inline-end:10px">${esc(k)}</th><td dir="auto">${v}</td></tr>`;
      const coord = d.point ? `${(+d.point.lat).toFixed(5)}, ${(+d.point.lon).toFixed(5)}` : "";
      let html = `<div class="vsect">${esc(t("Metadata"))}</div><table class="data" style="margin:4px 0 10px"><tbody>`
        + row(t("Kind"), d.tag ? esc(d.tag) : "")
        + row(t("Country"), d.country ? ooCountryCell(d.country) : "")
        + row(t("Coordinates"), coord ? esc(coord) : esc(t("no point of its own")))
        + row(t("OpenStreetMap object"), esc(d.object))
        + row(t("Version"), d.version != null ? esc(String(d.version)) : "")
        + `</tbody></table>`;
      html += `<div class="vsect">${esc(t("Tags"))}</div><table class="data" style="margin:4px 0 10px"><tbody>`
        + (d.tags || []).map((x) => `<tr><th style="text-align:start;font-weight:500;padding-inline-end:10px" dir="ltr">${esc(x.key)}</th><td dir="auto">${esc(x.value)}</td></tr>`).join("")
        + `</tbody></table>`;
      if (d.place_id) {
        html += `<p><button type="button" class="tiny secondary" data-on-click="openPlaceCard(${esc(JSON.stringify(d.place_id))})">${esc(t("Open the place card"))}</button></p>`;
      }
      html += `<div class="muted small">${_osmCardDate(d.vintage, d.data_date)}</div>`;
      html += `<p class="card-caveat" style="margin-top:8px">${esc(t(d.caveat || ""))}</p>`;
      $("pc-body").innerHTML = html;
    }

    function renderPlaceCard() {
      const d = _placeCardLast;
      if (!d) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((str, v) => String(str).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const langName = (c) => (typeof ooLangName === "function" ? ooLangName(c, c) : c);
      const title = $("pc-title");
      title.textContent = (d.title && d.title.name) || d.local_name || d.id;
      title.title = placeNameSourceText(d.title && d.title.source);
      const row = (k, v) => v == null || v === "" ? ""
        : `<tr><th style="text-align:start;font-weight:500;padding-inline-end:10px">${esc(k)}</th><td dir="auto">${v}</td></tr>`;
      const body = d.body || {};
      const meta = {};
      (body.metadata || []).forEach((m) => { meta[m.key] = m.value; });
      const coord = meta.coordinates ? `${(+meta.coordinates.lat).toFixed(4)}, ${(+meta.coordinates.lon).toFixed(4)}` : "";
      const pop = meta.population != null ? fmtNum(Number(meta.population)) : "";
      const pKind = ooPlaceKind(meta.kind);
      const inception = meta.inception && meta.inception.time ? String(meta.inception.time).replace(/^\+/, "").slice(0, meta.inception.precision >= 11 ? 10 : 4) : "";
      let html = "";
      // The description is prose a source wrote, so it is quoted as that source's, with its
      // language named when it is not the reader's. With none, the card says so.
      if (body.description) {
        html += `<p style="margin:0 0 8px" dir="auto">${esc(body.description)}`
          + ` <span class="muted small">— ${esc(t("Wikidata"))}${body.description_lang && body.description_lang !== (d.title || {}).lang ? " · " + esc(langName(body.description_lang)) : ""}</span></p>`;
      } else {
        html += `<p class="muted" style="margin:0 0 8px">${esc(d.item && d.item.status === "missing" ? t("Wikidata has no item with this id.") : t("No description on this machine yet: fetch the Wikidata items in Settings → Advanced."))}</p>`;
      }
      html += `<div class="vsect">${esc(t("Metadata"))}</div><table class="data" style="margin:4px 0 10px"><tbody>`
        + row(t("Kind"), pKind.text ? `<span${pKind.title ? ` title="${esc(pKind.title)}"` : ""}>${esc(pKind.text)}</span>` : "")
        + row(t("Country"), meta.country ? esc(meta.country) : "")
        + row(t("Population"), pop ? esc(pop) : "")
        + row(t("Coordinates"), coord ? esc(coord) : "")
        + row(t("Inception"), inception ? esc(inception) : "")
        + row(t("OpenStreetMap object"), esc(d.id))
        + row(t("Wikidata item"), d.qid ? esc(d.qid) : esc(t("none known")))
        + `</tbody></table>`;
      // Names ×12, each with its source; a language neither source names says so.
      html += `<div class="vsect">${esc(t("Names"))}</div><table class="data" style="margin:4px 0 10px"><tbody>`
        + (d.names || []).map((n) => `<tr><th style="text-align:start;font-weight:500;padding-inline-end:10px">${esc(langName(n.lang))}</th>`
          + (n.name ? `<td dir="auto" title="${esc(placeNameSourceText(n.source))}">${esc(n.name)}</td>`
            : `<td class="muted">${esc(t("no name in this language"))}</td>`) + `</tr>`).join("")
        + `</tbody></table>`;
      if ((d.keywords || []).length) {
        html += `<div class="vsect">${esc(t("Keywords from the description"))}</div><div style="display:flex;flex-wrap:wrap;gap:4px;margin:4px 0 10px">`
          + d.keywords.map((k) => `<span class="pill" dir="auto" translate="no">${esc(k.term)} · ${k.count}</span>`).join("") + `</div>`;
      }
      // Q819 step 2: the Wikipedia pages carrying the same QID -- the same Place.
      const w = d.wiki || {};
      html += `<div class="vsect">${esc(t("Wikipedia pages about this place"))}</div>`;
      if (!w.available) {
        html += `<div class="muted" style="margin:4px 0 10px">${esc(t("The Wikipedia lane has not run on this machine."))}</div>`;
      } else if (!(w.pages || []).length) {
        html += `<div class="muted" style="margin:4px 0 10px">${esc(d.qid ? t("No page the lane holds carries this place's Wikidata item.") : t("This place has no Wikidata item, so no page can be matched to it."))}</div>`;
      } else {
        html += `<ul style="margin:4px 0 10px;padding-inline-start:18px">` + w.pages.map((p) =>
          `<li dir="auto">${esc(p.title || p.external_id)} <span class="muted small">${esc(p.edition || "")}${p.followed ? "" : " · " + esc(t("listed by the walk"))}</span></li>`).join("") + `</ul>`;
      }
      // Where the Place came from: a mention the gazetteer resolved, or a notable object of an
      // OSM country read into this machine (Q817) -- each states its own date.
      const origin = d.origin === "osm-lane"
        ? _osmCardDate(d.osm && d.osm.vintage, d.osm && d.osm.data_date)   // HTML, escaped inside
        : _gazetteerDate(d.gazetteer_vintage);   // HTML, escaped inside
      html += `<div class="muted small">${esc(tf("Mentioned in {n} articles", {n: d.articles || 0}))}`
        + ` · ${origin}`
        + (d.item && d.item.as_of ? ` · ${esc(tf("Wikidata item read {date}", {date: ooIsoDate(d.item.as_of)}))}` : "")
        + `</div>`;
      if (d.articles || d.qid) {
        html += `<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap">`
          + (d.articles ? `<button type="button" class="secondary pc-conj">${esc(t("Combine keywords in these articles"))}</button>` : "")
          + (d.qid ? `<button type="button" class="secondary pc-dossier">${esc(t("Open the dossier"))}</button>` : "")
          + `</div>`;
      }
      // The caveat is VISIBLE, never behind the hover (the informed-consent rule).
      html += `<p class="card-caveat" style="margin-top:8px">${esc(t(d.caveat || ""))}</p>`;
      $("pc-body").innerHTML = html;
    }
    _placeCardWire();
