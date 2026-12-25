/* app-gov-law.js — Governments and World Law

   The Governments tab (indicators, per-country views, the choropleth) and the World
   Law tracker (documents, revisions, diffs, AI change summaries).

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
    let _govSubtabs = null, _govInds = null, _govMapData = null, _govMapInit = false, _govCountriesInit = false;

    function _govCompact(v) {
      const a = Math.abs(v);
      if (a >= 1e12) return (v / 1e12).toFixed(a >= 1e13 ? 0 : 1) + "T";
      if (a >= 1e9) return (v / 1e9).toFixed(a >= 1e10 ? 0 : 1) + "B";
      if (a >= 1e6) return (v / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M";
      if (a >= 1e3) return (v / 1e3).toFixed(a >= 1e4 ? 0 : 1) + "k";
      return fmtNum(v, 1);
    }
    // Every unit in the catalog gets a branch, and an UNKNOWN unit is appended
    // rather than dropped. The old fallthrough was `fmtNum(v, 2)`, which silently
    // discarded the unit for six of the catalog's eleven: GDP-PPP rendered as
    // "99 594 884 137 256.80" and mobile subscriptions as a bare "141.60", which
    // reads as a broken percentage rather than as subscriptions per 100 people
    // (field feedback 2026-08-07, item 8). A new unit added to the catalog now
    // degrades to "value unit" instead of to a naked number, and
    // test_governments_units.py fails if it has no explicit branch here.
    function _govFmt(v, unit) {
      // `t` is NOT a global in this file; bind it or every call throws at runtime
      // (test_no_app_function_calls_i18n_t_without_binding_it exists because that
      // has shipped before). Unkeyed units fall back to their English form.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (v == null || !isFinite(v)) return "—";
      if (unit === "%") return fmtNum(v, 1) + "%";
      if (unit === "years" || unit === "index") return fmtNum(v, 1);
      if (unit === "USD") return "$" + _govCompact(v);
      // International dollars are PPP-converted and are NOT US dollars; giving them
      // a "$" would silently equate two different units.
      if (unit === "intl$") return "Int$" + _govCompact(v);
      if (unit === "people") return _govCompact(v);
      // These use fmtNum's OWN magnitude-scaled precision rather than a fixed number
      // of decimals, per the app-wide units principle (sensible significant digits
      // scaled to magnitude). A fixed 1 decimal would render 141.6 correctly and turn
      // 3.78 physicians per 1,000 into 3.8, losing a real digit on the small end.
      if (unit === "per 100" || unit === "per 1,000" || unit === "per 100,000")
        return fmtNum(v) + " " + t(unit);
      if (unit === "births/woman") return fmtNum(v) + " " + t("births/woman");
      if (unit === "t/capita") return fmtNum(v) + " " + t("t/capita");
      return unit ? fmtNum(v, 2) + " " + t(unit) : fmtNum(v, 2);
    }

    async function loadGovIndicators() {
      if (_govInds) return _govInds;
      try { _govInds = (await api("/api/governments/indicators")).indicators || []; }
      catch (e) { _govInds = []; }
      return _govInds;
    }

    // Entry point (TAB_LOADERS.law): wire the subtabs once, then show the default.
    async function loadGovernments() {
      const nav = $("gov-subtabs");
      // {initial:"countries"} fires showGovView("countries") on creation; on a re-open
      // select() re-paints the nav highlight AND fires the loader (stays in sync).
      if (nav && !_govSubtabs) _govSubtabs = ooSubtabs(nav, showGovView, {initial: "countries"});
      else if (_govSubtabs) _govSubtabs.select("countries");
    }
    // The Countries view's pointer chip to the law tracker (a data-on-click binding).
    function govShowLaw() { if (_govSubtabs) _govSubtabs.select("law"); }
    function showGovView(cat) {
      ["countries", "compare", "groups", "map", "law", "statistics"].forEach(v =>
        { const el = $("gov-" + v); if (el) el.style.display = (v === cat) ? "" : "none"; });
      if (cat === "countries") loadGovCountries();
      // Ruling 4: two countries side by side. Ruling 32/43/44/45/47: groups, in two
      // lenses — the producer's own published aggregates, and figures computed here.
      else if (cat === "compare") loadGovCompare();
      else if (cat === "groups") loadGovGroupsTab();
      else if (cat === "map") loadGovMap();
      else if (cat === "law") loadLaw();
      // Official FIGURES (2026-07-31): vintages, revision anomalies, triangulation and the
      // tracked auto-refresh list are DATA about governments, so they live here rather than
      // in Settings (invariant #8). The producer directory stayed in Settings → Advanced.
      else if (cat === "statistics") { loadStatFigures(); loadStatSubs(); }
    }

    // ---- Countries subtab ---- //
    async function loadGovCountries() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      loadLawPointer();
      if (_govCountriesInit) return;
      _govCountriesInit = true;
      const sel = $("gov-country"); if (!sel) return;
      await loadGovIndicators();
      // Derive the available countries from a populous indicator's coverage.
      let rows = [];
      try { rows = (await api("/api/governments/map?indicator=SP.POP.TOTL")).by_country || []; }
      catch (e) { rows = []; }
      if (!rows.length) {
        // try GDP as a fallback before declaring the store empty
        try { rows = (await api("/api/governments/map?indicator=NY.GDP.MKTP.CD")).by_country || []; }
        catch (e) { rows = []; }
      }
      const codes = [...new Set(rows.map(r => r.country))].sort(
        ooCountryCompare);
      if (!codes.length) {
        sel.innerHTML = "";
        ooLiveHtml($("gov-country-data"), () =>
          `<div class="muted">${esc(t("Country data loads automatically in the background when online — or use “Load standard country data” to fetch it now."))}</div>`);
        return;
      }
      // Q308 for a picker: ordered by localised NAME with the code as the secondary
      // column. An <option> has no usable hover, so both are visible here where an
      // ordinary cell shows the code alone (Q302).
      sel.innerHTML = codes.map(c => `<option value="${esc(c)}">${esc(_govPickLabel(c))}</option>`).join("");
      loadGovCountry(codes[0]);
    }
    async function loadGovCountry(iso) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("gov-country-data"); if (!host || !iso) return;
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      let d; try { d = await api("/api/governments/country/" + encodeURIComponent(iso)); }
      catch (e) { _govCountryLast = null; ooLiveHtml(host, () => `<div class="muted">${esc(t("Could not load this country."))}</div>`); return; }
      _govCountryLast = {d, iso};
      host.innerHTML = _govCountryHtml(d, iso);
    }
    function _govCountryHtml(d, iso) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return _govIndicatorGrid(d)
        + `<div class="card-caveat" style="margin-top:10px">${esc(d.caveat ? t(d.caveat) : "")}</div>`
        + _govNonIsoNote([iso]);
    }

    // THE LAST PAYLOAD OF EVERY GOVERNMENTS VIEW, for a language switch (the 2026-09-27
    // leftovers, W8/W15/W16). Each caveat, note and aggregate name is t()'d at render, so
    // one drawn in French is no longer an English key the DOM walker can find, and a
    // switch left it French: measured booting in fr and switching to ar. Redrawn from
    // these -- never refetched -- by app-boot.js's ONE oo:langchange listener, next to
    // repaintGovGroupFromCache (which owns the computed-lens cards).
    let _govCountryLast = null, _govCmpLast = null, _govAggLast = null, _govMapLast = null;
    function repaintGovViewsFromCache() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const country = $("gov-country-data");
      if (country && _govCountryLast && country.querySelector(".card-caveat")) {
        country.innerHTML = _govCountryHtml(_govCountryLast.d, _govCountryLast.iso);
      }
      const cmp = $("gov-cmp-body");
      if (cmp && _govCmpLast && cmp.querySelector(".gov-cmp")) {
        cmp.innerHTML = _govCompareHtml(_govCmpLast);
      }
      if (_govAggs) {
        _govPaintAggNote();
        _govPaintAggregateOptions();
      }
      const agg = $("gov-agg-body");
      if (agg && _govAggLast && agg.querySelector(".gov-agg-head")) agg.innerHTML = _govAggHtml(_govAggLast);
      if (_govGroups) {
        _govPaintGroupNote();
        _govPaintGroupOptions();
      }
      // The two indicator pickers and the map's legend carry the catalogue's names (R5).
      _govPaintIndOptions($("gov-grp-ind"));
      _govPaintIndOptions($("gov-map-ind"));
      _govRepaintCountryPickers();
      _lawFillAddPickers();
      if (_govMapLast) {
        const host = $("gov-map-host");
        if (host && host.innerHTML) _govMapDraw(host, _govMapLast.meta, _govMapLast.data);
        const cav = $("gov-map-caveat");
        if (cav) cav.textContent = _govMapCaveatText(_govMapLast.meta, _govMapLast.data, t);
      }
    }

    // Q303's disclosure for the PICKERS (the 2026-09-26 leftovers, Y10). The country
    // pickers read "Kosovo (XKX)", and an <option> carries no hover, so the "not an ISO
    // code" every other surface puts in its hover had nowhere to go. It rides beside the
    // picked country's other caveats instead: one line per non-ISO code picked, the code
    // and the same `ooCountryTitle` sentence the hovers use, so the two cannot differ.
    function _govNonIsoNote(codes) {
      const seen = new Set();
      return (codes || []).filter((c) => {
        const k = ooCountryCode(c);
        if (!k || seen.has(k) || ooCountryKind(c) !== "non-iso") return false;
        seen.add(k);
        return true;
      }).map((c) => `<div class="card-caveat">${esc(ooCountryCode(c))} · ${esc(ooCountryTitle(c))}</div>`).join("");
    }

    // ONE indicator card, reused by the Countries, Compare and Aggregates surfaces.
    // Hoisted out of loadGovCountry when Compare and the aggregate view arrived: three
    // copies of a card that renders a producer's figure would drift, and the half that
    // drifts is always the caveat rather than the number.
    function _govIndCard(ind) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const latest = ind.latest;
      const val = latest ? _govFmt(latest.value, ind.unit) : "—";
      const yr = latest ? ` <span class="muted">(${esc(latest.year)})</span>` : "";
      // Gate the chart on the points that will actually be PLOTTED, not on the raw
      // series: a series of several entries with one non-null value used to pass
      // this check and then hand dashChartSvg a single point, which is how a
      // one-point card ended up drawing an axis at all.
      const pts = (ind.series || []).filter(p => p.value != null);
      const spark = pts.length > 1
        // PRH-31: a missing YEAR is the commonest gap in an official series, and
        // index placement renders 2010, 2015 and 2020 evenly spaced. The series'
        // own first and last year is the true axis.
        ? dashChartSvg(pts.map(p => ({observed_on: p.year + "-01-01", price: p.value})),
                       ind.unit || "", {nUnit: t("years"),
                                        t0: pts[0].year + "-01-01",
                                        t1: pts[pts.length - 1].year + "-01-01"})
        : "";
      // A definition where the number reads as an error and is not one. Rides the
      // #oo-tip hover convention (invariant #17), which marks the element for free.
      const note = ind.note ? ` title="${esc(_govIndLabel(ind.note))}"` : "";
      // The display bound, stated only where it BIT. `series_stored` is what the store
      // holds; the series is what this response carried. Silence here is what makes a
      // 30-year sparkline indistinguishable from a producer that started reporting in
      // 1996, so the shortfall is named — and only when there is one.
      const stored = ind.series_stored;
      const cut = (typeof stored === "number" && stored > (ind.series || []).length)
        ? `<div class="muted" style="font-size:10px;margin-top:3px">${esc(_govTf(
            "Years shown: {shown} of {stored} held",
            {shown: (ind.series || []).length, stored: stored}))}</div>`
        : "";
      return `<div class="gov-ind">
        <div class="gov-ind-label"${note}>${esc(_govIndLabel(ind.label))}</div>
        <div class="gov-ind-val">${esc(val)}${yr}</div>
        <div class="gov-ind-spark">${spark}</div>${cut}</div>`;
    }

    // Category-grouped grid over an /country|/aggregate payload's `indicators`.
    function _govIndicatorGrid(d) {
      const cats = {};
      (d.indicators || []).forEach(i => { (cats[i.category] = cats[i.category] || []).push(i); });
      return Object.keys(cats).map(c =>
        `<h3 style="font-size:13px;margin:14px 0 6px">${esc(_govCatLabel(c))}</h3>
         <div class="gov-ind-grid">${cats[c].map(_govIndCard).join("")}</div>`).join("");
    }

    // THE CATALOGUE'S WORDS (R5). The 36 indicator names, their two definitional notes
    // and the eleven category names are fixed English strings from
    // src/stats/indicators.py, so each is looked up as a key, like the caveats beside
    // them: a French page read "GDP (current US$)" under a French heading. Currency and
    // unit codes inside a name stay as the producer writes them. tests/
    // test_clickthrough_b18_fixes.py pins every one of them as a key in all 12 locales,
    // because the i18n gate cannot see a string that only arrives over the wire.
    function _govIndLabel(s) { return s ? _govT(s) : ""; }
    // The categories arrive as lowercase ids ("energy & environment") and were
    // capitalised by CSS, which capitalises every word and cannot translate any.
    const _GOV_CAT_LABEL = {
      economy: "Economy", prices: "Prices", demography: "Demography", health: "Health",
      labour: "Labour", education: "Education", "energy & environment": "Energy & environment",
      connectivity: "Connectivity", military: "Military", "public finance": "Public finance",
      inequality: "Inequality",
    };
    function _govCatLabel(c) { return _govT(_GOV_CAT_LABEL[c] || c); }
    // Relabel an indicator <select> in place, keeping what the reader picked: the
    // option TEXT is drawn in the UI language, so a switch must redraw it (R5).
    function _govPaintIndOptions(sel) {
      if (!sel || !_govInds || !sel.options.length) return;
      const byId = {};
      _govInds.forEach((i) => { byId[i.id] = i; });
      Array.from(sel.options).forEach((o) => {
        const i = byId[o.value];
        if (i) o.textContent = _govIndLabel(i.label);
      });
    }

    // Guarded composite lookup: the TEMPLATE is the key and the numbers are data, so
    // the frame translates ×12 and no figure ever passes through a translation table.
    function _govTf(str, vars) {
      return (window.OOI18N && OOI18N.tf) ? OOI18N.tf(str, vars)
        : String(str).replace(/\{(\w+)\}/g, (m, k) => (vars && vars[k] != null) ? String(vars[k]) : m);
    }

    // The country codes this store actually holds figures for, alpha-2, sorted by the
    // reader's own locale name. Derived from the map endpoint, which already drops
    // aggregates (they have no alpha-2), so a picker built from it cannot offer XD as a
    // nation — the field defect that started ruling 1(b).
    let _govCountryCodes = null;
    async function _govCodes() {
      if (_govCountryCodes) return _govCountryCodes;
      let rows = [];
      for (const code of ["SP.POP.TOTL", "NY.GDP.MKTP.CD"]) {
        try { rows = (await api("/api/governments/map?indicator=" + code)).by_country || []; }
        catch (e) { rows = []; }
        if (rows.length) break;
      }
      _govCountryCodes = [...new Set(rows.map(r => r.country))]
        .sort(ooCountryCompare);
      return _govCountryCodes;
    }
    function _govCountryOptions(codes, selected) {
      return codes.map(c =>
        `<option value="${esc(c)}"${c === selected ? " selected" : ""}>${esc(_govPickLabel(c))}</option>`
      ).join("");
    }
    function _govEmptyStore(t) {
      return `<div class="muted">${esc(t("Country data loads automatically in the background when online — or use “Load standard country data” to fetch it now."))}</div>`;
    }

    // A long member list is INFORMATION OVERFLOW, not a caveat to hide. The
    // non-negotiable's own answer is LAYERING: the sentence and the counts stay
    // visible, and the full roster rides the translated #oo-tip hover (invariant #17).
    // Ruling 44 is satisfied regardless — the missing members travel in the PAYLOAD,
    // which is what an export quotes; this only decides how many fit on one screen.
    // ONE label for every country <option> in this tab, so the two pickers cannot
    // drift into showing a country two ways on one screen.
    function _govPickLabel(code) {
      const c = ooCountryCode(code), name = ooCountryName(code, "");
      return name && name !== c ? `${name} (${c})` : c;
    }
    // The three country pickers (Countries, and Compare's two) are filled once, with
    // names AND order in the reader's language (Q308), so a switch left them reading
    // "Albania (ALB), Algeria (DZA)" on a French page (2026-09-27 re-walk, L-3). Each is
    // rebuilt from the codes it already holds -- its own option values, no fetch -- and
    // keeps its pick; a picker never filled has no options and is left alone.
    function _govRepaintCountryPickers() {
      ["gov-country", "gov-cmp-a", "gov-cmp-b"].forEach((id) => {
        const sel = $(id);
        if (!sel || !sel.options || !sel.options.length) return;
        const cur = sel.value;
        const codes = Array.from(sel.options, (o) => o.value).sort(ooCountryCompare);
        sel.innerHTML = _govCountryOptions(codes, cur);
        sel.value = cur;
      });
    }

    function _govNames(codes, head) {
      // A ROSTER of member codes -- an aggregate's membership, the suspended list,
      // the min/max holder. These are codes by nature (a list of 27 country names
      // is unreadable in a sentence), so they become alpha-3 and nothing else
      // changes about the shape.
      const all = (codes || []).map(c => ooCountryCode(c) || String(c).toUpperCase());
      head = head || 8;
      return {
        full: all.join(", "),
        short: all.length > head
          ? all.slice(0, head).join(", ") + " " + _govTf("… and {n} more", {n: all.length - head})
          : all.join(", "),
      };
    }

    // ---- Compare subtab (ruling 4) ---- //
    // Two countries, every curated indicator, side by side. DISPLAY only: nothing here
    // is derived, so the only way to get it wrong is to render a gap as a value.
    let _govCmpInit = false;
    async function loadGovCompare() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (_govCmpInit) return;
      _govCmpInit = true;
      const a = $("gov-cmp-a"), b = $("gov-cmp-b"); if (!a || !b) return;
      const codes = await _govCodes();
      if (!codes.length) { const h = $("gov-cmp-body"); if (h) h.innerHTML = _govEmptyStore(t); return; }
      a.innerHTML = _govCountryOptions(codes, codes[0]);
      b.innerHTML = _govCountryOptions(codes, codes[1] || codes[0]);
      renderGovCompare();
    }
    async function renderGovCompare() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("gov-cmp-body"); if (!host) return;
      const a = $("gov-cmp-a") && $("gov-cmp-a").value, b = $("gov-cmp-b") && $("gov-cmp-b").value;
      if (!a || !b) return;
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      let da, dbb;
      try {
        [da, dbb] = await Promise.all([
          api("/api/governments/country/" + encodeURIComponent(a)),
          api("/api/governments/country/" + encodeURIComponent(b)),
        ]);
      } catch (e) { _govCmpLast = null; ooLiveHtml(host, () => `<div class="muted">${esc(t("Could not load these countries."))}</div>`); return; }
      _govCmpLast = {da, dbb, a, b};
      host.innerHTML = _govCompareHtml(_govCmpLast);
    }
    function _govCompareHtml(cm) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const {da, dbb, a, b} = cm;
      const byId = (d) => { const m = {}; (d.indicators || []).forEach(i => { m[i.id] = i; }); return m; };
      const ma = byId(da), mb = byId(dbb);
      // A <th> carries no reliable hover either, so the compare headers take the
      // picker form: the name a reader recognises, with the code that identifies it.
      const nameA = _govPickLabel(da.iso2 || a), nameB = _govPickLabel(dbb.iso2 || b);
      // One row per indicator, grouped by category — the same vocabulary as the
      // Countries grid, so a reader moving between the two surfaces reads one layout.
      const cats = {};
      (da.indicators || []).forEach(i => { (cats[i.category] = cats[i.category] || []).push(i); });
      const cell = (ind) => {
        if (!ind || !ind.latest) return `<td class="gov-cmp-gap">—</td>`;
        return `<td><span class="gov-cmp-v">${esc(_govFmt(ind.latest.value, ind.unit))}</span>`
          + ` <span class="muted">(${esc(ind.latest.year)})</span></td>`;
      };
      const rows = Object.keys(cats).map(c =>
        `<tr class="gov-cmp-cat"><th colspan="3">${esc(_govCatLabel(c))}</th></tr>`
        + cats[c].map(ind => {
            const note = ind.note ? ` title="${esc(_govIndLabel(ind.note))}"` : "";
            const ia = ma[ind.id], ib = mb[ind.id];
            // A row where NEITHER side has a figure is still shown: an indicator both
            // countries lack is a real, readable fact about coverage, and dropping it
            // would quietly shorten the comparison to whatever happens to be held.
            return `<tr><th scope="row"${note}>${esc(_govIndLabel(ind.label))}</th>${cell(ia)}${cell(ib)}</tr>`;
          }).join("")
      ).join("");
      return `<div style="overflow-x:auto"><table class="gov-cmp">
           <thead><tr><th scope="col">${esc(t("Indicator"))}</th>
             <th scope="col">${esc(nameA)}</th><th scope="col">${esc(nameB)}</th></tr></thead>
           <tbody>${rows}</tbody></table></div>`
        + `<div class="card-caveat" style="margin-top:10px">${esc(t("Each side carries its own most recent year: the two producers do not publish on the same calendar, so a difference between two years is not a difference between two countries. A dash is a published gap, never a zero."))}</div>`
        + `<div class="card-caveat">${esc(da.caveat ? t(da.caveat) : "")}</div>`
        + _govNonIsoNote([a, b]);
    }

    // ---- Groups subtab: two lenses (rulings 32, 43, 44, 45, 47) ---- //
    let _govLens = "published", _govAggs = null, _govAggAll = false, _govGroupsInit = false;

    function showGovLens(lens) {
      _govLens = lens;
      const nav = $("gov-lens");
      if (nav) Array.prototype.forEach.call(nav.querySelectorAll("[data-lens]"), (b) =>
        b.setAttribute("aria-pressed", b.dataset.lens === lens ? "true" : "false"));
      const pub = $("gov-lens-published"), com = $("gov-lens-computed");
      if (pub) pub.style.display = lens === "published" ? "" : "none";
      if (com) com.style.display = lens === "computed" ? "" : "none";
      if (lens === "published") loadGovAggregates(); else loadGovGroups();
    }

    async function loadGovGroupsTab() {
      if (!_govGroupsInit) { _govGroupsInit = true; showGovLens(_govLens); }
      else showGovLens(_govLens);
    }

    // --- lens 1: the producer's OWN aggregates (ruling 32) --- //
    async function loadGovAggregates() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const sel = $("gov-agg-pick"); if (!sel) return;
      if (!_govAggs) {
        try { _govAggs = await api("/api/governments/aggregates"); }
        catch (e) { _govAggs = null; }
        _govPaintAggNote();
      }
      if (!_govAggs) { const h = $("gov-agg-body"); if (h) h.innerHTML = _govEmptyStore(t); return; }
      _govPaintAggregateOptions();
      if (sel.value) loadGovAggregate(sel.value);
    }
    // The lens's caveat is the endpoint's fixed sentence, each a key (W15/W16): it was set
    // as the server's English into a hint no walker pass could reach once drawn.
    function _govPaintAggNote() {
      const note = $("gov-agg-note");
      if (note) note.textContent = (_govAggs && _govAggs.caveat) ? _govT(_govAggs.caveat) : "";
    }
    function _govPaintAggregateOptions() {
      const sel = $("gov-agg-pick"); if (!sel || !_govAggs) return;
      const prev = sel.value;
      const all = _govAggs.aggregates || [];
      // The shortlist is the DEFAULT view, not a ranking — the full set ships in the
      // same payload so "Show all" cannot fail on its own.
      const rows = _govAggAll ? all : all.filter(a => a.shortlist);
      const held = rows.filter(a => a.has_data), empty = rows.filter(a => !a.has_data);
      // A producer's aggregate NAME is a fixed vocabulary (the World Bank registry), each a
      // key in the twelve locales (W8), so "European Union" reads in the UI language.
      const opt = (a) => `<option value="${esc(a.code)}">${esc(_govT(a.name))}</option>`;
      // An aggregate this install holds nothing for is OFFERED but grouped apart and
      // labelled: "the World Bank publishes no figure" and "this install has not fetched
      // it" are different facts, and an empty row cannot tell them apart on its own.
      sel.innerHTML = held.map(opt).join("")
        + (empty.length
          ? `<optgroup label="${esc(_govT("not fetched here yet"))}">${empty.map(opt).join("")}</optgroup>`
          : "");
      if (prev && sel.querySelector(`option[value="${CSS.escape(prev)}"]`)) sel.value = prev;
      else if (!sel.value && sel.options.length) sel.value = sel.options[0].value;
    }
    function _govT(s) { return (window.OOI18N && OOI18N.t) ? OOI18N.t(s) : s; }
    function govToggleAllAggregates(btn) {
      _govAggAll = !_govAggAll;
      if (btn) {
        btn.setAttribute("aria-pressed", _govAggAll ? "true" : "false");
        btn.textContent = _govAggAll ? _govT("Show the shortlist") : _govT("Show all");
      }
      _govPaintAggregateOptions();
      const sel = $("gov-agg-pick");
      if (sel && sel.value) loadGovAggregate(sel.value);
    }
    async function loadGovAggregate(code) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("gov-agg-body"); if (!host || !code) return;
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      let d;
      try { d = await api("/api/governments/aggregate/" + encodeURIComponent(code)); }
      catch (e) { _govAggLast = null; ooLiveHtml(host, () => `<div class="muted">${esc(t("Could not load this aggregate."))}</div>`); return; }
      _govAggLast = d;
      host.innerHTML = _govAggHtml(d);
    }
    function _govAggHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const any = (d.indicators || []).some(i => i.latest);
      // The caveat arrives as its PARTS (W15): the joined `caveat` is two fixed sentences
      // glued into a string no locale holds, so it rendered English in every language.
      // Each part is a key; the joined text stays the fallback for an older server.
      const caveats = Array.isArray(d.caveats) && d.caveats.length
        ? d.caveats.map((c) => t(c)).join(" ")
        : (d.caveat || "");
      return `<div class="gov-agg-head"><strong>${esc(d.name ? t(d.name) : d.code)}</strong>`
        + ` <span class="pill">${esc(t("published aggregate"))}</span>`
        + ` <span class="muted">${esc(_govTf("registry as of {as_of}", {as_of: d.as_of || "—"}))}</span></div>`
        + (any
            ? _govIndicatorGrid(d)
            : `<div class="muted" style="margin-top:10px">${esc(t("No figure for this aggregate is held here yet — it fills in as the background load reaches it."))}</div>`)
        + `<div class="card-caveat" style="margin-top:10px">${esc(caveats)}</div>`;
    }

    // --- lens 2: computed from members (rulings 43/44/45/47) --- //
    let _govGroups = null;
    async function loadGovGroups() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const gsel = $("gov-grp-pick"), isel = $("gov-grp-ind");
      if (!gsel || !isel) return;
      if (!_govGroups) {
        try { _govGroups = await api("/api/governments/groups"); }
        catch (e) { _govGroups = null; }
        _govPaintGroupNote();
      }
      if (!_govGroups) { const h = $("gov-grp-body"); if (h) h.innerHTML = _govEmptyStore(t); return; }
      if (!gsel.options.length) _govPaintGroupOptions();
      if (!isel.options.length) {
        await loadGovIndicators();
        isel.innerHTML = (_govInds || []).map(i =>
          `<option value="${esc(i.id)}">${esc(_govIndLabel(i.label))}</option>`).join("");
      }
      renderGovGroup();
    }

    // The lens hint and the picker's group names, each a key (W16): the hint is the
    // endpoint's fixed sentence and the names a fixed registry (continents, the World
    // Bank's regions, the blocs), so both read in the UI language and repaint on a switch.
    function _govPaintGroupNote() {
      const note = $("gov-grp-note");
      if (note) note.textContent = (_govGroups && _govGroups.caveat) ? _govT(_govGroups.caveat) : "";
    }
    function _govPaintGroupOptions() {
      const gsel = $("gov-grp-pick"); if (!gsel || !_govGroups) return;
      const prev = gsel.value;
      const gs = _govGroups.groups || [];
      const kind = (k, label) => {
        const rows = gs.filter(g => g.kind === k);
        if (!rows.length) return "";
        return `<optgroup label="${esc(label)}">` + rows.map(g =>
          // An UNPOPULATED group is offered, not hidden: "BRICS exists and its
          // membership dates are not sourced yet" is a more useful answer than
          // "no such group", and the refusal it produces says exactly that.
          `<option value="${esc(g.key)}">${esc(_govT(g.label))}${g.populated ? "" : " — " + _govT("membership not held")}</option>`
        ).join("") + `</optgroup>`;
      };
      gsel.innerHTML = kind("continent", _govT("Continents (ours)"))
        + kind("wb_region", _govT("World Bank regions (the producer's member lists)"))
        + kind("bloc", _govT("Political blocs"));
      if (prev) gsel.value = prev;
    }

    async function renderGovGroup(allowIncomplete) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("gov-grp-body"); if (!host) return;
      const g = $("gov-grp-pick") && $("gov-grp-pick").value;
      const i = $("gov-grp-ind") && $("gov-grp-ind").value;
      const yr = ($("gov-grp-year") && $("gov-grp-year").value || "").trim();
      if (!g || !i) return;
      ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      let d;
      const q = "/api/governments/group-aggregate?group=" + encodeURIComponent(g)
        + "&indicator=" + encodeURIComponent(i)
        + (yr ? "&year=" + encodeURIComponent(yr) : "")
        + (allowIncomplete ? "&allow_incomplete=true" : "");
      try { d = await api(q); }
      catch (e) { _govGrpLast = null; ooLiveHtml(host, () => `<div class="muted">${esc(t("Could not compute this group."))}</div>`); return; }
      _govGrpLast = {d, allowIncomplete};
      host.innerHTML = _govGroupHtml(d, allowIncomplete);
    }
    // The last group payload. Every sentence on the cards is drawn in the reader's
    // language at render (labels, methods, refusals, caveats), so a language switch left
    // them in the old one: measured in Chromium, fr -> ar kept the French cards
    // (click-through B14, Z4). Redrawn from this -- never refetched -- by app-boot.js's
    // ONE `oo:langchange` listener, and only while the card set it drew is on screen.
    let _govGrpLast = null;
    function repaintGovGroupFromCache() {
      const host = $("gov-grp-body");
      if (!host || !_govGrpLast || !host.querySelector(".gov-strat-grid")) return;
      host.innerHTML = _govGroupHtml(_govGrpLast.d, _govGrpLast.allowIncomplete);
    }

    // Pure renderer over a /group-aggregate payload, so it is testable without a DOM.
    function _govGroupHtml(d, allowIncomplete) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const roster = d.group || {}, agg = d.aggregate;
      // Ruling 45: EVERY group surface states the vintage it resolved against and the
      // roster it used. A figure computed with today's membership over a 1995 series is
      // wrong in a way no reader can detect, so the roster is never implicit.
      const vintage = `<div class="gov-grp-vintage">`
        + esc(_govTf("Members: {n} · membership as of {year} · registry curated {as_of}", {
            n: (roster.members || []).length,
            year: roster.resolved_year || t("today"),
            as_of: roster.as_of || "—",
          }))
        + (roster.suspended && roster.suspended.length
            ? ` <span class="warn">` + esc(_govTf("Suspended ({n}): {who}", {
                n: roster.suspended.length, who: roster.suspended.map(c => ooCountryCode(c) || c).join(", ")})) + `</span>`
            : "")
        + (roster.undated_members && roster.undated_members.length
            ? ` <span class="warn">` + esc(_govTf("Carried without a sourced accession date: {n}", {
                n: roster.undated_members.length})) + `</span>`
            : "")
        + `</div>`;

      if (!agg) {
        // A known group with no sourced roster. Named, with the reason, never hidden. The
        // reason is the registry's fixed sentence, a key (W16).
        const why = d.reason || roster.reason || "";
        return vintage + `<div class="card-caveat">${esc(why ? t(why) : "")}</div>`;
      }

      const cov = agg.coverage || {}, spread = agg.spread || {};
      const strategies = agg.strategies || {};
      // Presentation order is the engine's own STRATEGIES order — never a ranking. The
      // default is a starting VIEW and is marked as that word, not as a winner.
      const order = ["sum", "mean", "median", "population_weighted", "gdp_weighted", "labour_force_weighted"];

      // THE ENGINE'S VOCABULARY IN THE READER'S LANGUAGE (click-through B14, Z4). Each
      // result carries its English sentence AND a code (`refused_code`, or `method_code`
      // plus the weight it used), and the sentence is redrawn here as a keyed frame from
      // the code and the payload's own numbers. A result without a code (an older server,
      // or a refusal the engine has not coded) keeps the engine's sentence verbatim, so a
      // card is never blank. The helpers live inside this pure renderer on purpose: the
      // node suites extract it by name and must get all of it.
      const weightName = (w) => (w === "population" ? t("population")
        : w === "gdp" ? t("GDP") : w === "labour_force" ? t("labour force")
        : String(w || "").replace(/_/g, " "));
      const methodText = (r) => {
        const w = weightName(r.weight);
        let s;
        if (r.method_code === "sum") s = t("The members' reported values, added.");
        else if (r.method_code === "members") s = t("Each member counts once, whatever its size — a statement about COUNTRIES, not about people.");
        else if (r.method_code === "median") s = t("The middle member value; unlike the mean it is not moved by one extreme member.");
        else if (r.method_code === "weighted_exact") {
          s = _govTf("Sum of (value x {weight}) divided by the summed {weight}. This indicator is measured PER {weight}, so the reconstructed numerator is the real one and this is the group's true figure, not an estimate.", {weight: w});
        } else if (r.method_code === "weighted_table") {
          s = _govTf("Sum of (value x {weight}) divided by the summed {weight}. APPROXIMATE: some {weight} figures come from the operator's table, dated on its own rather than at this indicator's period, so the reconstructed numerator is not the real one.", {weight: w});
        } else if (r.method_code === "weighted_approx") {
          s = r.denominator
            ? _govTf("Sum of (value x {weight}) divided by the summed {weight}. APPROXIMATE: this indicator is measured per {denominator}, not per {weight}, so the reconstructed numerator is not the real one.", {weight: w, denominator: weightName(r.denominator)})
            : _govTf("Sum of (value x {weight}) divided by the summed {weight}. APPROXIMATE: this indicator is not measured per a quantity this app holds a series for, so the reconstructed numerator is not the real one.", {weight: w});
        } else return r.method || "";
        if (cov.complete === false) {
          s += " " + _govTf("PARTIAL: computed over {reported} of {members} members; {missing} did not report.", {
            reported: cov.reported || 0, members: cov.members || 0, missing: (cov.missing || []).length});
        }
        return s;
      };
      // The weighting stated ON a weighted figure (S06-04 S6): where the weights came from, how
      // old they are, which members they cover, and which members the operator's dated table
      // supplied. Visible, never behind a toggle (informed consent); absent for the unweighted ones.
      const weightingLine = (r) => {
        const w = r.weighting;
        if (!w) return "";
        // The server names its weights in one of two fixed shapes; each is drawn in the UI language
        // with the series id or the operator's own source name kept verbatim (the 0.6 row A walk
        // found "stored series SP.POP.TOTL" printed in English inside every translated line).
        const src = String(w.source || "");
        const source = src.startsWith("stored series ")
          ? _govTf("stored series {id}", {id: src.slice("stored series ".length)})
          : src.startsWith("operator table: ")
            ? _govTf("the operator's population table ({name})", {name: src.slice("operator table: ".length)})
            : src;
        const base = w.stated
          ? _govTf("Weights: {source}, as of {as_of}. Covers {covered} of {total} members.",
              {source: source, as_of: w.as_of || "—", covered: w.members_covered, total: w.members_total})
          : _govTf("Weights: source not stated. Covers {covered} of {total} members.",
              {covered: w.members_covered, total: w.members_total});
        const tbl = (w.from_table && w.from_table.length && w.table)
          ? " " + _govTf("{who} taken from the operator's population table ({source}, as of {as_of}).",
              {who: _govNames(w.from_table).short, source: w.table.source || "—", as_of: w.table.as_of || "—"})
          : "";
        return `<div class="gov-strat-weighting card-caveat" title="${esc(_govNames(w.from_table || []).full)}">${esc(base + tbl)}</div>`;
      };
      const refusalText = (r) => {
        // The partial-roster refusal is drawn from the coverage it describes, naming the
        // button below by its own label: the server's sentence is English and named the
        // request parameter instead (row L).
        if (r.refused_code === "incomplete") {
          return _govTf("{missing} of {members} members did not report this indicator for this period ({who}). A figure over the members that happen to have reported is not the group's figure, and nothing downstream could tell the difference. Choose “{action}” to compute it anyway — the missing members travel with the result.", {
            missing: (cov.missing || []).length, members: cov.members || 0,
            who: _govNames(cov.missing || []).short,
            action: t("Compute over the members that did report"),
          });
        }
        const w = weightName(r.weight);
        switch (r.refused_code) {
          case "no_data": return t("No member reported a value for this indicator and period, so there is nothing to aggregate. This is a published gap, not a zero.");
          // The catalog's own sentence for an indicator no aggregate can honestly produce
          // (the Gini index): a fixed sentence, so it is its own key.
          case "no_aggregate": return t(r.refused);
          case "intensive": return t("This indicator is intensive — a rate, share, index or per-capita value — so its members' values do not add up to anything. A summed percentage is not a large percentage; it is not a statistic at all.");
          case "no_weight_series": return _govTf("The {weight} series is not held for this group and period, so this weighting cannot be computed. It is not falling back to an unweighted mean, which would answer a different question under the same label.", {weight: w});
          case "missing_weight": return _govTf("{n} member(s) reported a value but have no {weight} weight ({who}). Dropping them would compute over a different membership than the label claims, and weighting them as unweighted would silently mix two methods.", {
            n: (r.missing_weight || []).length, weight: w, who: _govNames(r.missing_weight || []).short});
          case "zero_weight": return _govTf("The {weight} weights sum to zero for this group, so a weighted mean is undefined.", {weight: w});
          default: return r.refused;
        }
      };
      // A refusal of the WHOLE series -- a partial roster, no member reporting, an
      // indicator no aggregate can produce -- is one sentence for every strategy, and it
      // printed six times, once per card (Z4). It is said ONCE, above the cards; each
      // card keeps its label and says only that it was not computed.
      const present = order.filter(k => strategies[k]).map(k => strategies[k]);
      const whole = new Set(["incomplete", "no_data", "no_aggregate"]);
      const shared = (present.length && present.every(r => r.refused && whole.has(r.refused_code)
          && r.refused_code === present[0].refused_code)) ? present[0] : null;
      const sharedLine = shared
        ? `<div class="card-caveat gov-grp-refusal">${esc(refusalText(shared))}</div>` : "";
      const cards = order.filter(k => strategies[k]).map(k => {
        const r = strategies[k];
        const isDefault = agg.default_strategy === k;
        // The six labels are a fixed vocabulary (aggregate.STRATEGIES), each a key.
        const label = r.label ? t(r.label) : k;
        if (r.refused) {
          return `<div class="gov-strat gov-strat-refused">
            <div class="gov-strat-label">${esc(label)}</div>
            <div class="gov-strat-why">${esc(shared ? t("Not computed: the reason is stated above the cards.") : refusalText(r))}</div></div>`;
        }
        return `<div class="gov-strat${isDefault ? " gov-strat-default" : ""}">
          <div class="gov-strat-label">${esc(label)}${isDefault
            ? ` <span class="pill" title="${esc(t("A starting view, not a winner: the strategies answer different questions and are never ranked or blended."))}">${esc(t("opens here"))}</span>` : ""}</div>
          <div class="gov-strat-val">${esc(_govFmt(r.value, agg.unit))}</div>
          <div class="gov-strat-basis">${esc(r.basis === "exact" ? t("exact") : t("approximate"))}</div>
          <div class="gov-strat-why">${esc(methodText(r))}</div>${weightingLine(r)}</div>`;
      }).join("");

      // Ruling 47's corollary: the SPREAD rides beside every central figure, because a
      // headline hiding a ten-fold range is technically true and practically misleading.
      const spreadLine = (spread.n
        ? `<div class="gov-grp-spread">` + esc(_govTf(
            "Range across reporting members ({n}): {min} ({minArea}) to {max} ({maxArea})", {
              n: spread.n,
              min: _govFmt(spread.min, agg.unit), minArea: ooCountryCode(spread.min_area || ""),
              max: _govFmt(spread.max, agg.unit), maxArea: ooCountryCode(spread.max_area || ""),
            })) + `</div>`
        : "");

      const missing = cov.missing || [];
      const coverageLine = `<div class="gov-grp-cov">` + esc(_govTf(
        "Members reporting this indicator: {reported} of {members}", {
          reported: cov.reported || 0, members: cov.members || 0})) + `</div>`;
      // Refuse-by-default: the override is an explicit click and the missing members
      // travel in the PAYLOAD, so an export cannot read a partial figure as complete.
      const override = (!cov.complete && missing.length && !allowIncomplete)
        ? `<div class="gov-grp-override">
             <button type="button" class="secondary tiny" data-on-click="renderGovGroup(true)">${esc(t("Compute over the members that did report"))}</button>
             <span class="muted" title="${esc(_govNames(missing).full)}">${esc(_govTf("missing: {who}", {who: _govNames(missing).short}))}</span>
           </div>`
        : "";
      const partial = (!cov.complete && allowIncomplete)
        ? `<div class="card-caveat" title="${esc(_govNames(missing).full)}">` + esc(_govTf(
            "PARTIAL — members computed: {reported} of {members}. Missing: {who}. This is not the group's figure and nothing downstream can tell the difference from one; the missing members travel with the exported result.",
            {reported: cov.reported || 0, members: cov.members || 0,
             who: _govNames(missing).short})) + `</div>`
        : "";

      const period = d.aggregate && d.aggregate.period;
      const head = `<div class="gov-grp-head"><strong>${esc(roster.label ? t(roster.label) : (roster.group || ""))}</strong>`
        + ` — ${esc(agg.label ? t(agg.label) : (agg.indicator || ""))}`
        + (period ? ` <span class="muted">(${esc(period)})</span>` : "")
        + ` <span class="pill">${esc(t("computed here"))}</span></div>`;

      // A population table the app ignored says so, visibly, with the reason (never a silent fallback).
      const tableNote = (d.aggregate && d.aggregate.population_table)
        ? `<div class="card-caveat gov-grp-table-note">` + esc(_govTf(
            "The operator's population table was not used ({status}): {reason}",
            {status: d.aggregate.population_table.status, reason: d.aggregate.population_table.reason || ""})) + `</div>`
        : "";
      // The two caveats are the engine's and the endpoint's fixed sentences, each a key
      // (the informed-consent non-negotiable: a caveat ships in all twelve languages).
      return head + vintage + coverageLine + tableNote + spreadLine + sharedLine + override + partial
        + `<div class="gov-strat-grid">${cards}</div>`
        // The roster's notes are the registry's fixed sentences too, each a key (W16).
        + (roster.notes ? `<div class="card-caveat">${esc(t(roster.notes))}</div>` : "")
        + `<div class="card-caveat">${esc(agg.caveat ? t(agg.caveat) : "")}</div>`
        + `<div class="card-caveat">${esc(d.caveat ? t(d.caveat) : "")}</div>`;
    }

    // ---- Map subtab ---- //
    async function loadGovMap() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const sel = $("gov-map-ind"); if (!sel) return;
      if (!_govMapInit) {
        _govMapInit = true;
        await loadGovIndicators();
        sel.innerHTML = (_govInds || []).map(i => `<option value="${esc(i.id)}">${esc(_govIndLabel(i.label))}</option>`).join("");
      }
      const indicator = sel.value || (_govInds && _govInds[0] && _govInds[0].id);
      if (!indicator) return;
      const host = $("gov-map-host");
      // The previous indicator's map is no longer the one shown: a language switch while this one loads must not
      // draw it back over the loading line (repaintGovViewsFromCache redraws _govMapLast).
      _govMapLast = null;
      if (host) ooLiveHtml(host, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try { _govMapData = await api("/api/governments/map?indicator=" + encodeURIComponent(indicator)); }
      catch (e) { _govMapData = null; }
      // year selector from the data's years (latest first); "" = latest available per country
      const ysel = $("gov-map-year");
      if (ysel && _govMapData) {
        const years = (_govMapData.years || []).slice().reverse();
        // Held, so "Latest available" follows a language switch. A redraw rewrites the options, so it
        // marks the one picked at that moment as selected: a switch never moves the reader's year.
        let first = true;
        ooLiveHtml(ysel, () => {
          const cur = first ? "" : ysel.value;
          first = false;
          const opt = (v, label) => `<option value="${esc(v)}"${v === cur ? " selected" : ""}>${esc(label)}</option>`;
          return opt("", t("Latest available")) + years.map(y => opt(String(y), String(y))).join("");
        });
      }
      renderGovMap();
    }
    async function renderGovMap() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const host = $("gov-map-host"); if (!host) return;
      const sel = $("gov-map-ind"), ysel = $("gov-map-year");
      const indicator = sel && sel.value, year = ysel && ysel.value;
      let data = _govMapData;
      // a specific year needs its own fetch (the cached payload is "latest per country")
      if (year && (!data || data.year !== year)) {
        try { data = await api("/api/governments/map?indicator=" + encodeURIComponent(indicator) + "&year=" + encodeURIComponent(year)); }
        catch (e) { data = null; }
      }
      if (!data || !(data.by_country || []).length) {
        ooLiveHtml(host, () => `<div class="muted">${esc(t("Country data loads automatically in the background when online — the map fills in once it lands."))}</div>`);
        _govMapLast = null;
        $("gov-map-caveat").textContent = "";
        return;
      }
      await _govMapDraw(host, data.indicator || {}, data);
    }
    // The map itself, from one payload -- shared by renderGovMap and by the language
    // switch (repaintGovViewsFromCache), which redraws the last one without a request so
    // the legend's indicator name follows the switch (R5).
    async function _govMapDraw(host, meta, data) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const values = {}, names = {};
      (data.by_country || []).forEach(r => {
        // The map keys on alpha-2; the payload's `country` is alpha-3 (Q304).
        const key = ooCountryKey(r.country);
        if (r.value != null) values[key] = r.value;
        names[key] = ooRegionName(r.country);
      });
      await ooMap(host, {
        values, names,
        // The legend prints the unit after its max: the catalogue's unit WORD is keyed
        // (years, people, per 1,000, index …) and a symbol or code (%, USD, intl$) falls
        // through t() unchanged, so only the word translates (row R, R6).
        scale: "sequential", label: _govIndLabel(meta.label), unit: meta.unit ? t(meta.unit) : "",
        // A map tooltip IS the hover Q302 puts the name in, and it is also what a
        // screen reader is handed -- so the NAME stays here deliberately, with the
        // code beside it so the two readings agree. `ooCountryTitle`, not the bare
        // name: it is the name PLUS Q303's disclosure, and a map tooltip that says
        // "Kosovo" beside `XKX` with no "not an ISO code" is the one place the
        // disclosure went missing (2026-09-26 click-through, L13).
        valueLabel: (iso, v) => ooLabelText(`${ooCountryCode(iso)} · ${ooCountryTitle(iso) || iso}`, _govFmt(v, meta.unit)),
        // The producer caveat is the endpoint's fixed sentence, a key (W8).
        caveat: data.caveat ? t(data.caveat) : "",
        onCountry: (iso) => {   // click a country -> its detail in the Countries subtab
          if (_govSubtabs) _govSubtabs.select("countries");
          const cs = $("gov-country");
          // The picker's option values are the payload's `country` (alpha-3); the map hands over its own
          // polygon key (alpha-2). Compare in the picker's form, or no option matches and the grid keeps
          // showing the PREVIOUS country under the click.
          const want = ooCountryCode(iso);
          if (cs) { cs.value = want; if (cs.value === want) loadGovCountry(want); }
        },
      });
      _govMapLast = {meta, data};
      $("gov-map-caveat").textContent = _govMapCaveatText(meta, data, t);
    }
    function _govMapCaveatText(meta, data, t) {
      return (meta.label ? _govIndLabel(meta.label) + " · " : "")
        + (data.year ? data.year + " · " : t("Latest available") + " · ") + (data.caveat ? t(data.caveat) : "");
    }

    async function govLoadStandard(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The ONE consent, naming the action like every other gated button (invariant #14):
      // called bare, the popup read "This action needs the network:" and then nothing.
      // Fails closed: without the consent popup there is no load.
      if (typeof ensureOnline !== "function" || !(await ensureOnline(t("Load standard country data")))) return;
      // The button's words are held while the load runs, so they follow a language switch; the
      // progress is kept as numbers and put into words at each draw. Released at the end, which
      // brings back the button's own label.
      let progress = null;
      const busy = () => progress
        ? _govTf("Loading… {done} of {total}", { done: fmtNum(progress.done, 0), total: fmtNum(progress.total, 0) })
        : t("Loading…");
      if (btn) { btn.disabled = true; ooLive(btn, busy); }
      try {
        // The load runs ~3 min in a background job (returns {started, job}); poll the
        // job to completion and report the REAL stored figures — never the empty
        // start-state (which read "Loaded 0 figures." the instant the job began).
        await api("/api/governments/load-standard", {method: "POST", body: JSON.stringify({})});
        toast(t("Loading country data in the background…"), "ok",
          (typeof openTaskManager === "function") ? openTaskManager : null);
        const st = await pollJobStatus("/api/governments/load-standard/status", {
          onProgress: (s) => {
            if (btn && s.total) {
              progress = { done: s.done || 0, total: s.total };
              ooLive(btn, busy);
            }
          },
        });
        if (st.state === "error") {
          toast((st.error) || t("Could not load country data."), "err");
        } else if (_jobStillRunning(st)) {
          // Polling gave up before the job finished — say so; never toast the
          // not-yet-final tally as if it were the result ("Loaded 0 figures.").
          toast(t("Still loading in the background — check the task manager for the result."), "ok",
            (typeof openTaskManager === "function") ? openTaskManager : null);
        } else {
          const res = st.result || {};
          // ONE keyed frame per number (R14), not a label, a bare count and "figures."
          const nFig = res.stored || 0;
          let msg = nFig === 1 ? _govTf("Loaded country data: {n} figure.", { n: fmtNum(1, 0) })
            : _govTf("Loaded country data: {n} figures.", { n: fmtNum(nFig, 0) });
          if (res.complete === false) msg += " " + t("(stopped early — partial)");
          toast(msg, "ok");
        }
        _govCountriesInit = false; _govMapInit = false; _govMapData = null;
        loadGovCountries();
      } catch (e) {
        toast((e && e.message) || t("Could not load country data."), "err");
      } finally {
        if (btn) { btn.disabled = false; ooLive(btn, null); }
      }
    }

    let _lawStatus = null;
    // The coverage line: only the stored counts of /api/law/status, named by jurisdiction code. Empty when they
    // could not be read, never a number from fixed text.
    function _lawCoverageLine(s, tf) {
      const codes = Object.entries(s.jurisdictions || {}).map(([cc, n]) => `${ooCountryCell(cc)} ${esc(fmtNum(n, 0))}`);
      const head = tf("Law documents in the list: {documents} · jurisdictions: {jurisdictions} · with a copy stored: {baselined}",
        { documents: fmtNum(s.documents, 0), jurisdictions: fmtNum(codes.length, 0), baselined: fmtNum(s.tracked, 0) });
      return codes.length ? `${esc(head)} · <span dir="ltr" data-i18n-dyn>${codes.join(" · ")}</span>` : esc(head);
    }
    function _renderLawCoverage(s) {
      const host = $("law-coverage"); if (!host) return;
      if (!s) { ooLiveHtml(host, () => ""); return; }
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => x.replace(/\{(\w+)\}/g, (m, k) => v[k]));
      ooLiveHtml(host, () => _lawCoverageLine(s, tf));
    }
    async function loadLaw() {
      try {
        const s = await api("/api/law/status");
        _lawStatus = s;
        const jur = Object.entries(s.jurisdictions || {});
        $("law-status").innerHTML =
          `<div class="stat"><div class="n">${s.documents}</div><div class="k">laws</div></div>` +
          `<div class="stat"><div class="n">${s.tracked}</div><div class="k">with baseline</div></div>` +
          `<div class="stat"><div class="n">${s.changes}</div><div class="k">changes</div></div>` +
          `<div class="stat"><div class="n">${s.flagged}</div><div class="k">flagged</div></div>` +
          `<div class="stat"><div class="n">${jur.length}</div><div class="k">jurisdictions</div></div>`;
        _renderLawCoverage(s);
      } catch (e) { _lawStatus = null; $("law-status").innerHTML = '<div class="muted">Status unavailable.</div>'; _renderLawCoverage(null); }
      _lawFillAddPickers(); loadLawChanges(); loadLawDocs(); loadLawCollect();
    }
    // Field report 2026-07-17 (S2c): the law tracker is 2 clicks deep from the
    // Governments tab's default (Countries) view -- a small always-visible chip
    // makes it discoverable without changing the default subtab.
    // governments-law-pointer-misleading-zero-tracked (P1): this chip used to
    // label /api/law/status's `tracked` field (server-side: documents WITH A
    // COMPLETED BASELINE) as "tracked" -- reading "0 tracked" on a corpus with 23
    // real documents being watched, before any online pass has run a baseline. One
    // click away, the Law subtab uses the SAME API response correctly, showing
    // BOTH numbers ("23 documents tracked · 0 baselined"). Since the two concepts
    // are legitimately distinct, the pointer now shows both too, matching that
    // established wording exactly instead of collapsing to one misleading word.
    // The pointer's words for one /api/law/status reading, in the language of the moment. It also writes the hover,
    // because the hold marks the chip and the walker then leaves its title alone.
    function _lawPointerLine(host, s, t, tf) {
      host.title = t("Open the Law subtab — change tracking for statutes, gazettes and IP records.");
      return "⚖ " + tf("Law: {documents} tracked · {baselined} baselined · {changes} changes",
        { documents: s.documents, baselined: s.tracked, changes: s.changes });
    }
    async function loadLawPointer() {
      const host = $("gov-law-pointer"); if (!host) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => v[k]));
      try {
        const s = await api("/api/law/status");
        // Held as HTML so the host is marked and its hover is ours to redraw: both follow a language switch.
        ooLiveHtml(host, () => esc(_lawPointerLine(host, s, t, tf)));
      } catch (e) { host.textContent = ""; host.removeAttribute("title"); }
    }
    // Colourised unified diff (green added / red removed), bounded for the feed.
    function renderDiff(diff, max = 400) {
      if (!diff) return "";
      const lines = diff.split("\n").slice(0, max);
      const more = diff.split("\n").length > max ? `<div class="dl ctx">… (diff truncated)</div>` : "";
      return `<div class="law-diff">` + lines.map(ln => {
        // A counted diff's own notes (row 1278) show translated (ooLawDiffNote, app-core.js).
        const note = (typeof ooLawDiffNote === "function") ? ooLawDiffNote(ln) : null;
        if (note !== null) return `<div class="dl note">${esc(note)}</div>`;
        const c = ln[0] === "+" ? "add" : (ln[0] === "-" ? "del" : "ctx");
        return `<div class="dl ${c}">${esc(ln)}</div>`;
      }).join("") + more + `</div>`;
    }

    // The byte delta of a revision: "{delta} bytes" is the keyed frame, the number is
    // fmtNum's with its sign ("+120", "-640") isolated left-to-right.
    function _lawBytes(n) {
      const v = Number(n) || 0;
      const num = (v > 0 ? "+" : "") + fmtNum(v, 0);
      return _govTf("{delta} bytes", { delta: (v && typeof _ltrIsolate === "function") ? _ltrIsolate(num) : num });
    }
    // A flag REASON and a document CATEGORY are stored CODES. Each shows through a keyed
    // label with the code itself in the hover; a code with no label shows as stored.
    // Law revisions are flagged on size alone (src/law/track.py -> flag_revision with a
    // byte delta), so these two are the reasons it can write; a hyphenated spelling of
    // either reads the same. `data-i18n-dyn`: the label is already translated and the
    // hover is the stored code, so the walker must not "translate" either of them.
    // The category labels are capitalised on purpose: the walker translates ANY text
    // node equal to a key, and a bare "legislation" key would also translate a corpus
    // keyword spelled that way on a surface that does not opt out (LESSONS 2026-09-16).
    // R1136: a revision that only reordered the text is flagged; its 0-byte delta never reads as "no change".
    const _LAW_FLAG_LABEL = { large_removal: "large removal", large_addition: "large addition", reordered: "reordered; order not compared", moved: "lines moved; none added or removed" };
    const _LAW_CATEGORY_LABEL = { legislation: "Legislation", ip: "Intellectual property" };
    function _lawCodeLabel(map, code) {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const raw = String(code == null ? "" : code);
      const label = map[raw.replace(/-/g, "_")];
      return label ? `<span data-i18n-dyn title="${esc(raw)}">${esc(tr(label))}</span>` : esc(raw);
    }
    function _lawFlagReason(code) { return _lawCodeLabel(_LAW_FLAG_LABEL, code); }
    async function loadLawChanges() {
      const box = $("law-changes");
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => v[k]));
      const fo = $("law-flagged-only") ? $("law-flagged-only").checked : false;
      try {
        const d = await api("/api/law/changes?flagged_only=" + fo);
        if (!d.changes || !d.changes.length) {
          // Field report 2026-07-17 (S2a): distinguish "nothing changed" from
          // "never ran" -- a working tracker with zero real amendments must NOT
          // read like a broken/never-started one.
          const s = _lawStatus;
          if (s && s.documents) {
            const scope = fo ? t("no FLAGGED changes") : t("no changes");
            const when = s.last_checked_at
              ? tf("last pass {ago}", { ago: fmtAgo(s.last_checked_at) })
              : t("never checked yet");
            box.innerHTML = `<div class="muted">` + esc(tf(
              "{scope} — {documents} documents tracked · {tracked} baselined · {when}.",
              { scope, documents: s.documents, tracked: s.tracked, when })) + `</div>`;
          } else {
            box.innerHTML = `<div class="muted">${esc(t("No documents tracked yet."))}</div>`;
          }
          return;
        }
        // Every word on a change is keyed and the codes go through labels (2026-09-27
        // re-walk, L-7): the pill read "+120 bytes" and the links "open reader" in every
        // locale. The byte count is data -- fmtNum, its sign isolated so an Arabic page
        // cannot move it after the number (W9) -- and only the unit word translates.
        // Row 1531: a law's returns to an earlier text are one line that says how many there were, so the changes shown can be more than the lines.
        const shown = d.shown == null ? d.changes.length : d.shown;
        const cut = d.total > shown
          ? `<p class="hint">${esc(shown > d.changes.length   // a line that stands for older returns too is not "the newest" alone
              ? tf("{shown} of {total} shown.", { shown: fmtNum(shown, 0), total: fmtNum(d.total, 0) })
              : tf("The newest {n} of {total} changes.", { n: fmtNum(shown, 0), total: fmtNum(d.total, 0) }))}</p>` : "";
        box.innerHTML = `<p class="hint">${esc(d.caveat ? t(d.caveat) : "")}</p>` + cut + d.changes.map(ch =>
          `<div class="panel" style="background:var(--panel2); margin-top:8px">
            <b>${ooCountryCell(ch.jurisdiction)}</b> · ${esc(ch.title)}
            ${ch.delta_bytes == null ? "" : `<span class="pill ${ch.flagged?'warn':''}">${esc(_lawBytes(ch.delta_bytes))}</span>`}
            ${(ch.flag_reasons||[]).length?'<span class="hint">'+ch.flag_reasons.map(_lawFlagReason).join(', ')+'</span>':''}
            <div class="hint" style="margin-top:4px">${ch.observed_at?fmtDateTime(ch.observed_at):''} ·
              <a href="/api/law/documents/${ch.document_id}/view" target="_blank" rel="noopener" title="offline stored copy + history">${esc(t("open reader"))}</a> ·
              ${extLink(ch.official_url, t("official source ↗"), "muted")}</div>
            ${ch.kind === "return" ? lawReturnHtml(ch)
              : renderDiff(ch.diff) + `<div class="law-ai-summary" data-rev="${ch.id}">${lawAiSummaryHtml(ch.id, ch.ai_summary)}</div>`}
          </div>`).join("");
      } catch (e) { box.innerHTML = '<div class="muted">Could not load changes.</div>'; }
    }
    // Row 1531: a law that reads again as a text it had before. No new text was stored, so the line says which one came back, and
    // the words that differ are worked out when they are asked for. The Living sources list draws the same lines.
    function lawReturnHtml(ch) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const times = Number(ch.times) || 1;
      return `<div class="law-return"><b>${esc(_govTf("Went back to its text of {date}", { date: ch.text_of ? fmtDateTime(ch.text_of) : "—" }))}</b>`
        + (times > 1 ? ` <span class="hint">${esc(_govTf("Times it went back to an earlier text: {n}", { n: fmtNum(times, 0) }))}</span>` : "")
        + (_lawReturnRead.has(Number(ch.id)) ? `<div>${lawReturnDiffHtml(_lawReturnRead.get(Number(ch.id)))}</div>`
          : ` <button class="secondary tiny" data-on-click="lawReturnWords(${Number(ch.id)}, this)">${esc(t("Show the words that changed"))}</button>`) + `</div>`;
    }
    // The words the reader opened, by return: a language switch draws the whole list again, and closes nothing that was open.
    const _lawReturnRead = new Map();
    function lawReturnDiffHtml(d) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      return d.available ? renderDiff(d.diff) : `<div class="muted">${esc(t("One of the two texts is not stored on this machine, so the words cannot be compared."))}</div>`;
    }
    async function lawReturnWords(id, btn) {
      const t = (x) => (window.OOI18N && OOI18N.t) ? OOI18N.t(x) : x;   // looked up at each drawing, so a language switch redraws the words
      const box = document.createElement("div");
      btn.replaceWith(box);
      ooLive(box, () => t("Loading…"));
      try {
        const d = await api(`/api/law/returns/${Number(id)}`);
        _lawReturnRead.set(Number(id), d);
        ooLiveHtml(box, () => lawReturnDiffHtml(d));
      } catch (e) {
        ooLive(box, () => _lawFailedText(e.message || e));
      }
    }
    // AI change summaries (S3, ruled): auto-populated for UI-language-floor
    // jurisdictions; every other change offers an on-demand button. Loopback local
    // inference (airplane-safe since the §7 gate split) -- no ensureOnline gate,
    // matching the single-article summarize() precedent.
    function lawAiSummaryHtml(revId, s) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      if (s && s.summary) {
        return `“${esc(s.summary)}” <span class="muted">— ${esc(s.model)}</span>`
          + `<div class="hint muted">${esc(t("Generated by a local model — verify against the diff above."))}</div>`;
      }
      return `<button class="secondary tiny" data-on-click="lawSummarize(${revId}, this)">${esc(t("Summarize this change"))}</button>`;
    }
    // A toast's words, apart from lawSummarize so its button holds are the only words that function draws.
    function _lawFailedText(why) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      return t("Failed:") + " " + String(why);   // toast() writes text, so escaping would show "&#39;" as is
    }
    async function lawSummarize(revId, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const host = btn.closest(".law-ai-summary");
      btn.disabled = true; ooLive(btn, () => t("Summarizing locally…"));
      try {
        const r = await api(`/api/law/revisions/${revId}/summarize`, { method: "POST" });
        if (r.ai_summary) { if (host) host.innerHTML = lawAiSummaryHtml(revId, r.ai_summary); return; }
        toast(_lawFailedText(r.status || "unavailable"), "err");
      } catch (e) {
        toast(_lawFailedText(e.message || e), "err");
      }
      btn.disabled = false; ooLive(btn, null);   // its own label, drawn with the summary block, comes back
    }
    // Field report 2026-07-17 (S2b): the per-doc last_status was written to the
    // table but never surfaced loudly -- classify it (verdict, from the API) into
    // a small coloured badge, keeping the REAL message on hover (never invented).
    const _LAW_VERDICT_PILL = {
      never_checked: "", robots_blocked: "warn", robots_unread: "warn", error: "warn", empty: "warn", not_fully_read: "warn",
      changed: "ok", reverted: "", baselined: "ok", unchanged: "", other: "",
      re_extracted: "ok",
      // A deferral (R406, Q1013 = a) is neither a warning nor a success: the host's own Crawl-delay put the check off.
      deferred: "",
    };
    // Row 283 (row 72's unowned part): the ONE verdict-to-words table, read by the badge AND by "Add & track". A robots
    // refusal is named as the site's rule ("blocked by the site's robots.txt") or our fail-closed refusal ("robots.txt not
    // readable"), never as a fetch error, a failure or an empty document: nothing was requested, so nothing failed.
    // Row 290: `host` is the server's robots_host, the site whose robots.txt refused a REDIRECT HOP (host only, R734). Given,
    // the words name that site, since "the site" would read as the document's own; absent, the generic words stand.
    function lawVerdictLabel(verdict, host) {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      if (host && verdict === "robots_blocked") return tf("blocked by the robots.txt of {host} (reached by a redirect)", {host});
      if (host && verdict === "robots_unread") return tf("robots.txt of {host} not readable (reached by a redirect)", {host});
      const labels = {
        never_checked: tr("not checked yet"), robots_blocked: tr("blocked by the site's robots.txt"),
        // robots.txt could not be read, so the fetch was refused (fail-closed): not the host's rule.
        robots_unread: tr("robots.txt not readable"),
        error: tr("fetch error"), empty: tr("no usable text"), changed: tr("changed"),
        reverted: tr("reverted"), baselined: tr("baselined"), unchanged: tr("unchanged"),
        other: tr("other"), re_extracted: tr("re-read by us"), deferred: tr("deferred"),
        // Row 1276 (R1126): the latest fetch could not be fully read; nothing was stored from it.
        not_fully_read: tr("latest fetch not fully read; last good copy kept"),
      };
      return labels[verdict] || verdict;
    }
    function lawVerdictBadge(x) {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const cls = _LAW_VERDICT_PILL[x.verdict] || "";
      let label = lawVerdictLabel(x.verdict, x.robots_host);
      // R1126: when the latest fetch could not be fully read, say when, so a stale law never looks freshly checked.
      // With no baseline there is no earlier copy to keep: say so rather than claim one.
      if (x.verdict === "not_fully_read" && !x.has_baseline) label = tr("latest fetch not fully read; nothing stored yet");
      if (x.verdict === "not_fully_read" && x.last_checked_at) label += ` (${fmtAgo(x.last_checked_at)})`;
      const said = (typeof ooPdfReasonText === "function") ? ooPdfReasonText(x.last_status) : null;
      const hover = said ? esc(said) : (x.last_status ? esc(x.last_status) : tr("Never fetched yet."));
      return `<span class="pill ${cls}" title="${hover}">${esc(label)}</span>`;
    }
    // Row 1366: whose law a document is, as an <option> list: the two bodies whose law is no single country's first (their
    // documents are credited to no country, which the coverage counts say), then every country by its localised name.
    function _lawFillCountries(sel, selected) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const all = Object.keys(OO_ISO2_TO_ISO3).map(ooCountryCode).sort(ooCountryCompare);
      _lawFillOptions(sel, [["", t("Choose a country…")]].concat(["EUU", "INT"].concat(all).map((c) => [c, _govPickLabel(c)])), selected);
    }
    // [value, words] pairs as <option> nodes, so no name is ever read as markup.
    function _lawFillOptions(sel, pairs, selected) {
      sel.replaceChildren(...pairs.map(([value, words]) => {
        const o = document.createElement("option");
        o.value = value; o.textContent = words;
        return o;
      }));
      sel.value = selected || "";
    }
    // Drawn when the Law view opens and again on a language switch (names AND order are the reader's language's), keeping the pick.
    function _lawFillAddPickers() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const cs = $("law-add-country"), ls = $("law-add-lang");
      if (cs) _lawFillCountries(cs, cs.value);
      if (ls) {
        const name = (c) => ooLangDisplayName(c, "") || ooLangCode(c);
        const lc = (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
        const codes = Object.keys(OO_LANG1_TO_3).sort((a, b) => name(a).localeCompare(name(b), lc));
        _lawFillOptions(ls, [["", t("not stated")]].concat(codes.map((c) => [c, `${name(c)} (${ooLangCode(c)})`])), ls.value);
      }
    }
    // The coverage list's "add a law for this country": the Law view's own form, with the country already chosen.
    function lawAddFor(code) {
      showTab("law"); govShowLaw(); _lawFillAddPickers();
      const cs = $("law-add-country"), title = $("law-add-title");
      if (cs) cs.value = ooCountryCode(code);
      if (title) { title.scrollIntoView({ block: "center" }); title.focus(); }
    }
    // A law card on Home (row 1478): the list of changes, small ones included, whatever the box was left at.
    function openLawChanges() {
      const box = $("law-flagged-only"); if (box) box.checked = false;
      showTab("law"); govShowLaw();
    }
    // The coverage list's "collect its laws": the same view, at the publishers' lists.
    function lawCollectShow() {
      showTab("law"); govShowLaw();
      const p = $("law-collect-panel");
      if (p) { p.scrollIntoView({ block: "start" }); const b = p.querySelector("button"); if (b) b.focus(); }
    }
    // A tracked law's country, where it is missing or the reader stated it: the link becomes a picker, and a pick is saved.
    function lawPickCountry(id, link) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const x = _lawDocsById[id]; if (!x) return;
      const sel = document.createElement("select");
      sel.setAttribute("aria-label", t("Which country is this law from?"));
      _lawFillCountries(sel, x.country ? ooCountryCode(x.country) : "");
      sel.addEventListener("change", () => { if (sel.value) lawSaveCountry(id, sel.value); });
      link.replaceWith(sel); sel.focus();
    }
    async function lawSaveCountry(id, country) {
      try { await api(`/api/law/documents/${id}/country`, { method: "PUT", body: JSON.stringify({ country }) }); }
      catch (e) { toast(e.message, "err"); }
      loadLawDocs();
    }
    // The cell: whose law it is (the jurisdiction), then the country it counts for when that is missing or differs.
    function _lawWhoseCell(x) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const same = x.country && ooCountryCode(x.country) === ooCountryCode(x.jurisdiction);
      const said = x.country ? (same ? "" : `<div class="muted">${esc(_govTf("counted for {country}", {country: ooCountryCode(x.country)}))}</div>`)
        : `<div><span class="pill warn" title="${esc(t("The coverage counts credit this law to no country until its country is stated."))}">${esc(t("country not stated"))}</span></div>`;
      const act = x.country_editable
        ? `<div><a href="#" data-on-click="lawPickCountry(${x.id}, this); return false">${esc(x.country ? t("change country") : t("set country"))}</a></div>` : "";
      return ooCountryCell(x.jurisdiction) + said + act;
    }
    let _lawDocsById = {};
    async function loadLawDocs() {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const d = await api("/api/law/documents");
        const tbl = $("law-docs");
        _lawDocsById = {};
        d.documents.forEach(x => { _lawDocsById[x.id] = x; });
        // The row's words are keyed and its category is a label over the stored code
        // (2026-09-27 re-walk, L-7 / U-9): "legislation … 2 (1 flagged) reader ·
        // official ↗" read in English in every locale. The listener re-runs this on a
        // switch, so the headers are t()'d here rather than left to the walker.
        const th = (k) => `<th>${esc(tr(k))}</th>`;
        tbl.innerHTML = `<thead><tr>${th("Jurisdiction")}${th("Title")}${th("Category")}${th("Status")}${th("Changes")}<th><span class="sr-only">${esc(tr("Actions"))}</span></th></tr></thead><tbody>` +
          d.documents.map(x =>
            `<tr${x.watched?'':' style="opacity:.55"'}><td>${_lawWhoseCell(x)}</td><td>${esc(x.title)}</td><td>${_lawCodeLabel(_LAW_CATEGORY_LABEL, x.category)}</td>
              <td>${lawVerdictBadge(x)}${x.watched?'':' <span class="pill">'+esc(tr("not tracked"))+'</span>'}</td>
              <td>${esc(fmtNum(x.changes || 0, 0))}${x.flagged?` ${esc(_govTf("({n} flagged)", {n: fmtNum(x.flagged, 0)}))}`:''}</td>
              <td><a href="/api/law/documents/${x.id}/view" target="_blank" rel="noopener" title="offline stored copy + history">${esc(tr("reader"))}</a>
                · ${extLink(x.official_url||x.url, tr("official ↗"), "muted")}
                · <a href="#" data-on-click="lawSetWatched(${x.id}, ${!x.watched}); return false" title="${x.watched?esc(tr('Stop tracking this document (its history stays).')):esc(tr('Resume tracking this document.'))}">${x.watched?esc(tr('stop')):esc(tr('resume'))}</a></td></tr>`).join("") +
          "</tbody>";
        const note = $("law-docs-note");
        if (note) ooLiveHtml(note, () => {
          return [d.total > d.documents.length ? _govTf("{shown} of {n} shown, the ones being tracked first.", { shown: fmtNum(d.documents.length, 0), n: fmtNum(d.total, 0) }) : "",
            d.collected_unread ? tr("The publishers' lists could not be read on this computer, so the laws collected from them may be shown in this table too.") : "",
            d.collected ? _govTf("{n} more laws were collected from a publisher's list: find them with the list search above.", { n: fmtNum(d.collected, 0) }) : ""]
            .filter(Boolean).map((s) => `<div>${esc(s)}</div>`).join("");
        });
      } catch (e) { /* table optional */ }
    }
    async function lawAddDocument(btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const msg = $("law-add-msg");
      const country = $("law-add-country").value;
      const language = $("law-add-lang").value || null;
      const title = $("law-add-title").value.trim();
      const url = $("law-add-url").value.trim();
      const official_url = $("law-add-official").value.trim() || null;
      if (!country || !title || !url) {
        ooLive(msg, () => t("Country, title and URL are all required."));
        return;
      }
      const online = await ensureOnline(t("Track a document now"));
      if (!online) { ooLive(msg, () => t("Not added: this needs the network, and you stayed offline.")); return; }
      btn.disabled = true;
      ooLive(btn, () => t("Adding & tracking…"));
      try {
        const r = await api("/api/law/documents", {
          method: "POST",
          // Row 1366: the picked country is sent as the country too. Until now only the jurisdiction was, so the law
          // counted for no country at all.
          body: JSON.stringify({ jurisdiction: country, country, language, title, url, official_url }),
        });
        // A robots refusal reads as the stored "fetch error: robots.txt disallows ..." text; its own words say what it is.
        // Keyed on the tracker's exact tag (the exception it caught), never the text-parsed verdict, whose catch-all would
        // call a real failure at an address that merely contains "robots" a robots block (Opus read of #2244).
        const rtag = r.track_result && r.track_result.robots;
        // Held, and the robots words are put into words at each draw, so the whole line follows a switch.
        ooLive(msg, () => {
          if (r.track_result && r.track_result.fetch_mode_changed) return `${t("Added.")} ${ooFetchModeStopText()}`;
          const robotsWords = rtag === "blocked" ? lawVerdictLabel("robots_blocked", r.robots_host)
            : rtag === "unread" ? lawVerdictLabel("robots_unread", r.robots_host) : "";
          return `${t("Added.")} ${t("Status:")} ${robotsWords || r.last_status || r.track_result.status}`;
        });
        $("law-add-country").value = ""; $("law-add-lang").value = ""; $("law-add-title").value = "";
        $("law-add-url").value = ""; $("law-add-official").value = "";
        loadLaw();
      } catch (e) {
        ooLive(msg, () => e.message);
      } finally {
        btn.disabled = false; ooLive(btn, null);
      }
    }
    // -- collecting a country's laws from the publisher's own list (row 1367) --
    // Drawn from GET /api/law/collections, which asks nothing of anyone. Two buttons lead to requests: reading the list (one
    // request, behind ensureOnline) and turning collecting on (requests on every later pass, so a confirm() that says so, then
    // ensureOnline). The two counts, held and listed, stand side by side and are never divided.
    let _lawCollect = null;          // the last report
    let _lawCollectSeq = 0;          // a report asked for earlier never draws over a later one
    let _lawListPage = null;         // {key, total, entries} of the list search on screen
    const _LAW_LIST_STEP = 50;
    function _lawKindWords(kind, t) {
      if (kind === "act") return t("acts and codes");
      if (kind === "regulation") return t("regulations and notices");
      if (kind === "treaty") return t("treaties and agreements");
      if (kind === "other") return t("other texts");
      return String(kind);
    }
    function _lawOutcomeWords(outcome, t) {
      if (outcome === "robots") return t("refused by the site's robots.txt");
      if (outcome === "no-answer") return t("no answer from the site");
      if (outcome === "not-the-law") return t("the answer was not the law's text");
      if (outcome === "failed") return t("the request failed");
      return String(outcome);
    }
    function _lawScopeCount(b, scope) {
      if (scope === "all") return b.listed || 0;
      if (scope === "picked") return b.picked || 0;
      return ((b.kinds || {}).act || {}).listed || 0;
    }
    function lawCollectHtml(b, t, tf) {
      const n = (v) => fmtNum(v || 0, 0);
      const key = esc(JSON.stringify(b.key));
      const text = (v) => `<span lang="en" dir="ltr">${esc(String(v))}</span>`;   // the server's own English sentence, as data
      const parts = [`<h3 style="margin-bottom:4px">${ooCountryCell(b.country)} · ${esc(b.publisher)} <span class="muted" dir="ltr">${esc(b.host)}</span></h3>`];
      // Said until a law was really read here (R1179, the samples' ruling): a copy proves the readers, not the live site.
      if (!b.read_from_file) parts.push(`<p class="card-caveat">${esc(t("This app's readers were tested on copies of this publisher's files, never on its live site: your first reading is also the first real test."))}</p>`);
      parts.push(`<p class="hint">${b.licence ? ooLabelHtml(esc(t("Licence")), `<span dir="ltr">${esc(b.licence)}</span>`) : esc(t("Licence not recorded"))}</p>`);
      const read = b.list_read_at != null;
      if (!read) parts.push(`<p>${esc(t("The publisher's list has not been read here yet, so the number of laws is not known."))}</p>`);
      else {
        parts.push(`<p><b>${esc(tf("{held} held of {listed} listed by the publisher on {date}", { held: n(b.held), listed: n(b.listed), date: fmtDateTime(b.list_read_at) }))}</b></p>`);
        const kinds = ["act", "regulation", "treaty", "other"].filter((k) => (b.kinds || {})[k])
          .map((k) => `<span>${esc(tf("{kind}: {held} held of {listed}", { kind: _lawKindWords(k, t), held: n(b.kinds[k].held), listed: n(b.kinds[k].listed) }))}</span>`);
        parts.push(`<p class="hint">${kinds.join(" · ")}<br>${esc(t("The list does not say what kind of text each entry is: this app reads it from the first word of the title that tells."))}</p>`);
      }
      if (b.list_error) parts.push(`<p class="card-caveat">${ooLabelHtml(esc(tf("The last attempt to read the list, on {date}, gave none", { date: fmtDateTime(b.list_tried_at) })), text(b.list_error))}</p>`);
      if (b.no_longer_listed_held) parts.push(`<p class="hint">${esc(tf("{n} held laws are no longer on the list. They are kept, and this does not mean that they were repealed.", { n: n(b.no_longer_listed_held) }))}</p>`);
      const failed = Object.keys(b.failures || {});
      if (failed.length) parts.push(`<p class="hint">${ooLabelHtml(esc(t("Could not be read, and asked again later")),
        failed.map((k) => `${esc(_lawOutcomeWords(k, t))} <b>${esc(n(b.failures[k]))}</b>`).join(" · "))}</p>`);
      if (b.collecting) {
        const paused = b.paused_until && new Date(b.paused_until) > new Date();
        parts.push(`<p><span class="pill ok">${esc(t("collecting"))}</span> ${esc(!_lawScopeCount(b, b.scope) ? t("No law is chosen yet. Pick laws in the search below, or choose something else to collect.")
          : b.waiting ? tf("{n} chosen laws are still to be read, at most {per} in each collection pass.", { n: n(b.waiting), per: n(b.per_pass) })
          : t("Every chosen law is held. Each one is read again about once a month, the list every week."))}</p>`);
        if (paused) parts.push(`<p class="card-caveat">${ooLabelHtml(esc(tf("Paused until {date}", { date: fmtDateTime(b.paused_until) })), text(b.pause_reason || ""))}</p>`);
      }
      if (read) {
        const sel = $(`law-scope-${b.key}`), chosen = (sel && sel.value) || b.scope;   // a choice not sent yet outlives a redraw
        const opt = (v, words) => `<option value="${v}"${chosen === v ? " selected" : ""}>${esc(tf("{what} ({n})", { what: words, n: n(_lawScopeCount(b, v)) }))}</option>`;
        parts.push(`<div class="row"><div style="flex:1;max-width:420px"><label for="law-scope-${esc(b.key)}">${esc(t("What to collect"))}</label>`
          + `<select id="law-scope-${esc(b.key)}">${opt("acts", t("Acts and codes, by their titles"))}${opt("all", t("Everything listed"))}${opt("picked", t("Only the laws I pick below"))}</select></div></div>`);
        parts.push(`<button data-on-click="lawCollectStart(${key}, this)" style="margin-top:0">${esc(b.collecting ? t("Change what is collected") : t("Start collecting"))}</button> `);
        if (b.collecting) parts.push(`<button class="secondary" data-on-click="lawCollectStop(${key})" style="margin-top:0">${esc(t("Stop collecting"))}</button> `);
      }
      parts.push(`<button class="${read ? "secondary" : ""}" data-on-click="lawListRead(${key}, this)" style="margin-top:0">${esc(read ? t("Read the list again") : t("Read the publisher's list"))}</button>`);
      return parts.join("");
    }
    function _lawCollectDraw() {
      const box = $("law-collect"), find = $("law-collect-find");
      if (!box) return;
      ooLiveHtml(box, () => {
        const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
        return ((_lawCollect || {}).collections || []).map((b) => `<div class="living-row" data-i18n-dyn>${lawCollectHtml(b, t, _govTf)}</div>`).join("")
          + `<p class="hint">${esc(t("Laws are read while the app is collecting and “Watched laws on every pass” is on in Settings."))}</p>`;
      });
      if (find) find.hidden = !((_lawCollect || {}).collections || []).some((b) => b.list_read_at != null);
    }
    async function loadLawCollect() {
      const box = $("law-collect");
      if (!box) return;
      const seq = ++_lawCollectSeq;
      try {
        const d = await api("/api/law/collections");
        if (seq === _lawCollectSeq) { _lawCollect = d; _lawCollectDraw(); }
      } catch (e) { if (seq !== _lawCollectSeq) return; _lawCollect = null; ooLiveHtml(box, () => `<div class="muted">${esc(e.message)}</div>`); }
    }
    async function lawListRead(key, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const msg = $("law-collect-msg");
      if (!(await ensureOnline(t("Read the publisher's list of laws")))) { ooLive(msg, () => t("Not read: this needs the network, and you stayed offline.")); return; }
      btn.disabled = true;
      ooLive(msg, () => t("Reading the publisher's list…"));
      try {
        const d = await api(`/api/law/collections/${encodeURIComponent(key)}/list`, { method: "POST", body: JSON.stringify({ consent: true }) });
        _lawCollectSeq++; _lawCollect = d; _lawCollectDraw();
        const r = d.result || {};
        ooLive(msg, () => r.status === "read"
          ? _govTf("The list was read: {n} laws, {added} of them new to this list.", { n: fmtNum(r.listed || 0, 0), added: fmtNum(r.added || 0, 0) })
          : r.fetch_mode_changed ? ooFetchModeStopText()
          : r.offline ? (r.released ? t("Refused: airplane mode was on.") : t("Airplane mode is on: nothing was fetched."))
          : r.status === "deferred" ? t("The site asks for a pause between two requests. Try again in a while.") : t("The list could not be read. The reason is shown above."));
      } catch (e) { ooLive(msg, () => e.message); }
      finally { btn.disabled = false; }
    }
    async function lawCollectStart(key, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const b = ((_lawCollect || {}).collections || []).find((x) => x.key === key), sel = $(`law-scope-${key}`), msg = $("law-collect-msg");
      if (!b || !sel) return;
      const scope = sel.value, what = sel.options[sel.selectedIndex].textContent;
      if (!_lawScopeCount(b, scope)) { ooLive(msg, () => t("No law is chosen yet. Pick laws in the search below, or choose something else to collect.")); return; }
      // The one moment to ask (#14f): from here on every pass sends requests with no further click.
      if (!confirm(what + "\n\n" + _govTf("Collect laws from {host}? While this stays on, every collection pass asks this site for up to {per} laws until the {n} you chose are held. Then each law is read again about once a month and the list every week. The site sees your address, or the proxy's, each time.",
        { host: b.host, per: fmtNum(b.per_pass || 0, 0), n: fmtNum(_lawScopeCount(b, scope), 0) }))) return;
      if (!(await ensureOnline(t("Collect a country's laws")))) { ooLive(msg, () => t("Not started: this needs the network, and you stayed offline.")); return; }
      btn.disabled = true;
      try {
        const d = await api(`/api/law/collections/${encodeURIComponent(key)}/start`, { method: "POST", body: JSON.stringify({ scope, consent: true }) });
        _lawCollectSeq++; _lawCollect = d;
        _lawCollectDraw();
        ooLive(msg, () => t("Collecting is on. The next collection pass reads the first laws."));
      } catch (e) { ooLive(msg, () => e.message); }
      finally { btn.disabled = false; }
    }
    async function lawCollectStop(key) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const msg = $("law-collect-msg");
      try {
        const d = await api(`/api/law/collections/${encodeURIComponent(key)}/stop`, { method: "POST" });
        _lawCollectSeq++; _lawCollect = d;
        _lawCollectDraw();
        ooLive(msg, () => t("Collecting is off. The laws already held stay in the library."));
      } catch (e) { ooLive(msg, () => e.message); }
    }
    function lawListHtml(page, t, tf) {
      if (!page.entries.length) return `<div class="muted">${esc(t("The list names no such law."))}</div>`;
      const title = (e) => `<bdi lang="${esc(page.lang || "")}">${esc(e.title)}</bdi>`;
      const row = (e) => `<div class="living-row" data-i18n-dyn>`
        + (e.document_id != null ? `<a href="/api/law/documents/${Number(e.document_id)}/view" target="_blank" rel="noopener">${title(e)}</a> <span class="pill ok">${esc(t("held"))}</span>` : title(e))
        + ` · <span class="muted">${esc(_lawKindWords(e.kind, t))}</span>`
        + (e.unlisted_at ? ` · <span class="muted">${esc(tf("not on the list since {date}", { date: fmtDateTime(e.unlisted_at) }))}</span>` : "")
        + (e.outcome ? `<div class="muted">${esc(_lawOutcomeWords(e.outcome, t))} (${esc(fmtDateTime(e.asked_at))})${e.detail ? ` <span lang="en" dir="ltr">${esc(e.detail)}</span>` : ""}</div>` : "")
        + `<div><bdi dir="ltr">${extLink(e.page, e.page, "muted")}</bdi>`
        + (e.document_id == null && !e.unlisted_at
          ? ` · <a href="#" data-on-click="lawListPick(${esc(JSON.stringify(e.key))}, ${!e.picked}); return false">${esc(e.picked ? t("take the pick back") : t("pick this law"))}</a>` : "")
        + `</div></div>`;
      const more = page.total > page.entries.length
        ? `<button class="secondary" data-on-click="lawListSearch(true)" style="margin-top:8px">${esc(t("Show more"))}</button>` : "";
      return `<p class="hint">${esc(tf("{shown} of {n} shown", { shown: fmtNum(page.entries.length, 0), n: fmtNum(page.total, 0) }))}</p>` + page.entries.map(row).join("") + more;
    }
    function _lawListDraw() {
      const box = $("law-collect-entries");
      if (box && _lawListPage) ooLiveHtml(box, () => lawListHtml(_lawListPage, (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s), _govTf));
    }
    let _lawListSeq = 0;
    async function lawListSearch(more) {
      const b = ((_lawCollect || {}).collections || []).find((x) => x.list_read_at != null), box = $("law-collect-entries");
      if (!b || !box) return;
      const seq = ++_lawListSeq;   // a slow answer never draws over a newer search
      // "Show more" continues the search on screen, whatever the box says by now.
      const on = more ? _lawListPage : null, had = on ? on.entries : [];
      const q = on ? on.q : $("law-collect-q").value.trim(), state = on ? on.state : $("law-collect-state").value;
      try {
        const d = await api(`/api/law/collections/${encodeURIComponent(b.key)}/entries?q=${encodeURIComponent(q)}&state=${encodeURIComponent(state)}&limit=${_LAW_LIST_STEP}&offset=${had.length}`);
        if (seq !== _lawListSeq) return;
        _lawListPage = { key: b.key, q, state, lang: b.language, total: d.total, entries: had.concat(d.entries) };
        _lawListDraw();
      } catch (e) { if (seq === _lawListSeq) { _lawListPage = null; ooLiveHtml(box, () => `<div class="muted">${esc(e.message)}</div>`); } }
    }
    async function lawListPick(entry, picked) {
      const page = _lawListPage;
      if (!page) return;
      try {
        await api(`/api/law/collections/${encodeURIComponent(page.key)}/pick`, { method: "POST", body: JSON.stringify({ entry, picked }) });
        for (const e of page.entries) if (e.key === entry) e.picked = picked;
        _lawListDraw(); loadLawCollect();
      } catch (e) { toast(e.message, "err"); }
    }
    async function lawSetWatched(id, watched) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        if (watched) {
          // Resuming re-adds by URL (the backend reactivates the SAME row rather
          // than duplicating it) -- a real fetch happens immediately, so gate it
          // like any other "track now" action.
          const x = _lawDocsById[id];
          if (!x) return;
          const online = await ensureOnline(t("Resume tracking this document"));
          if (!online) return;
          await api("/api/law/documents", {
            method: "POST",
            body: JSON.stringify({
              jurisdiction: x.jurisdiction, title: x.title, url: x.url,
              official_url: x.official_url || null,
              // Said again, not guessed: the server fills them in only where the stored row states none.
              country: x.country || null, language: x.language || null,
            }),
          });
        } else {
          await api(`/api/law/documents/${id}`, { method: "DELETE" });
        }
      } catch (e) {
        toast(e.message, "err");
      }
      loadLaw();
    }
    async function lawTrack(btn) {
      // Long synchronous op (ethical, rate-limited fetch of each watched document):
      // give a persistent busy state so it never reads as "nothing happened".
      const label = btn ? btn.textContent : null;
      if (btn) { btn.disabled = true; btn.textContent = _govT("Tracking…"); }
      const st = $("law-status");
      if (st) st.innerHTML = `<div class="muted">${esc(_govT("Tracking watched laws — ethical, rate-limited fetch; this can take a moment…"))}</div>`;
      try { const r = await api("/api/law/track", {method:"POST"});
        // The kill switch refused it: `documents` and `errors` still count those, so a clean-looking "23 errors" would
        // blame the documents for the person's own airplane mode (invariant #14e's corollary).
        const off = r.skipped_offline || 0;
        // A deferral is no attempt and no error (R293, R406): `documents` and `errors` leave it out, so without its own
        // clause a pass where every host deferred would read "Tracked 0 law(s) ... 0 errors" and say nothing about why.
        const dfr = r.deferred || 0;
        const dfrClause = dfr ? _govTf("{n} deferred (the host's own Crawl-delay)", {n: dfr}) : "";
        const modeChanged = !!r.fetch_mode_changed;
        if (off && off >= r.documents && modeChanged) toast(ooFetchModeStopText() + (dfrClause ? " " + dfrClause : ""), "warn");
        else if (off && off >= r.documents) toast(_govT("Airplane mode is on: nothing was fetched. Click the plane in the top bar to go online, then try again.") + (dfrClause ? " " + dfrClause : ""), "warn");
        else {
          // Row 283: a robots refusal still sits inside `errors` (like `skipped_offline`, the old field is unchanged); it is
          // taken out here and named, because nothing was requested and nothing failed.
          const rb = r.robots_blocked || 0, ru = r.robots_unread || 0;
          const extra = [off ? (modeChanged ? _govTf("{n} not fetched (the fetch mode changed or could not be read)", {n: off}) : _govTf("{n} not fetched (airplane mode)", {n: off})) : "",
            rb ? _govTf("{n} blocked by the site's robots.txt", {n: rb}) : "",
            ru ? _govTf("{n} not fetched: the site's robots.txt could not be read", {n: ru}) : "",
            dfrClause].filter(Boolean).join(", ");
          const errs = Math.max(0, (r.errors || 0) - rb - ru);
          // Row 290: the headline is a keyed frame too, so the whole message reads in the reader's language.
          toast(_govTf("Tracked {n} law(s): {baselines} baselines, {changed} changed, {flagged} flagged, {errors} errors.",
            {n: r.documents, baselines: r.baselines, changed: r.changed, flagged: r.flagged, errors: errs}) + (extra ? " " + extra : ""));
        }
        loadLaw(); loadLawChanges && loadLawChanges();
      } catch (e) { toast(_failMsg("Tracking failed: {error}", e), "err"); if (st) loadLaw(); }
      finally { if (btn) { btn.disabled = false; btn.textContent = label || _govT("Track changes now"); } }
    }
    async function lawSeed() {
      try { const r = await api("/api/law/seed", {method:"POST"});
        toast(`Seeded ${r.sources.created} sources, ${r.documents.created} laws.`); loadLaw(); }
      catch (e) { toast(e.message, "err"); }
    }

    // -- In-app documentation reader ---------------------------------------- //
