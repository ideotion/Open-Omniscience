/* app-sources.js — coverage, sources, scheduler

   The coverage map and regional breakdown, source management and batch ingest, and
   the collection scheduler with its rate-mode knob.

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
    let _covMapStamp = "";
    // ONE reader for the active locale, used by BOTH coverage repaint guards, because
    // the two of them getting different answers is exactly the failure above.
    function _covUiLang() {
      return (window.OOI18N && OOI18N.current && OOI18N.current()) || "en";
    }
    async function renderCoverageMap() {
      const mapHost = $("coverage-map");
      if (!mapHost) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : (x => x);
      let d;
      try { d = await api("/api/insights/map-coverage"); }
      catch (e) { mapHost.innerHTML = `<div class="note err">${esc(e.message)}</div>`; return; }
      // THE LOCALE IS PART OF THE FINGERPRINT. Without it this guard is right about a
      // live poll (same data, no repaint) and wrong about a language switch: the walk
      // of 2026-09-16 went en -> fr -> ar -> zh and left all 218 country hovers reading
      // FRENCH, because the payload never changed. That is the frozen-locale family
      // `app-boot.js`'s oo:langchange handler already documents for the Lead titles and
      // the Composition figures, and it became load-bearing here the moment the
      // localised name moved into a hover (Q302). Fixed in the GUARD rather than by
      // adding a third entry to that handler, so the next surface behind this stamp
      // cannot inherit the bug by being written correctly.
      // THE WORLDVIEW TOO, for the same reason: it changes what the map draws (which claim
      // a contested area is attributed to, and the legend line saying so) without changing
      // the payload, so a stamp without it kept the old convention here after another map
      // switched it (row R, R3).
      const worldview = (typeof ooMapWorldview === "function") ? ooMapWorldview() : "";
      const stamp = JSON.stringify([d.by_country, d.unlocated, _covUiLang(), worldview]);
      if (stamp === _covMapStamp) return;   // live poll: unchanged, no repaint
      _covMapStamp = stamp;
      const values = {}, names = {}, points = [];
      (d.by_country || []).forEach(r => {
        // The localised NAME, deliberately: this map feeds ooMap's screen-reader
        // "top values" list and its <title> tooltip, and a tooltip IS the hover
        // Q302 puts the name in. The CODE goes on the drawn label and the ranked
        // table, where a code can be read and a hover can carry the name.
        // Keyed on alpha-2, the map's own key; the payload's `country` is alpha-3 (Q304).
        const key = ooCountryKey(r.country);
        names[key] = ooRegionName(r.country, r.name);
        const v = r.articles;
        if (v != null && isFinite(v) && v > 0) {
          values[key] = v;
          if (r.lat != null && r.lon != null) {
            points.push({ iso2: key, lat: r.lat, lon: r.lon, value: v, label: names[key] });
          }
        }
      });
      const unloc = (d.unlocated && d.unlocated.articles) || 0;
      ooMap(mapHost, {
        values, names, points, unit: t("articles"),
        valueLabel: (iso, v) => `${fmtNum(v)} ${t("articles")}`,
        // click a country -> filter the catalogue table below to it (ties the map to the table).
        onCountry: (code) => { const f = $("cov-filter"); if (f) { f.value = names[code] || code; renderCoverageTable(); } },
        aria: t("Articles collected per country."),
        method: t("Articles collected, grouped by each source's catalogued country, shown as ISO 3166-1 alpha-3. Counts only, no score."),
        caveat: t("Country is operator/catalogue-asserted; articles whose source has no country are counted but never placed on the map — see the language breakdown below.")
          + (unloc ? `  ${fmtNum(unloc)} ${t("with no country.")}` : ""),
      });
      // donut: the 'no country' articles by language (full names via ooLangName).
      const donutHost = $("coverage-unlocated");
      if (donutHost) {
        const byLang = (d.unlocated && d.unlocated.by_language) || {};
        const ddata = Object.keys(byLang).map(code => ({
          value: byLang[code], label: code ? ooLangName(code) : t("Unknown language"),
        })).filter(x => x.value > 0);
        if (!ddata.length) {
          donutHost.innerHTML = `<div class="muted">${esc(t("All collected articles have a country."))}</div>`;
        } else {
          const tot = ddata.reduce((s, x) => s + x.value, 0);
          donutHost.innerHTML =
            `<div class="hint" style="margin-bottom:6px">${esc(fmtNum(tot))} ${esc(t("articles with no country, by language"))}</div>`
            + `<div id="cov-donut-svg"></div>`;
          ooDonut("cov-donut-svg", ddata, { unit: t("articles"), centerLabel: t("articles"),
            aria: t("Articles with no country, by language.") });
        }
      }
    }

    async function loadCoverage() {
      renderCoverageMap();   // fire-and-forget the world map + unlocated donut (own stamp)
      const el = $("coverage-summary");
      if (!_covStamp) el.innerHTML = '<div class="muted">Loading…</div>';
      try {
        const [c, d] = await Promise.all([
          api("/api/database/coverage"),
          api("/api/database/countries"),
        ]);
        // The locale is part of THIS fingerprint too, and forgetting it here is what
        // the first fix missed: the panel has TWO guards, and only the map's was made
        // locale-aware, so the map followed the language and the 218-row TABLE beneath
        // it kept the hovers it was first painted with. Re-measured in Chromium rather
        // than reasoned about -- the walk is what said the fix was half a fix.
        const stamp = JSON.stringify([c, d.countries, d.missing, _covUiLang()]);
        if (stamp === _covStamp) return;   // live poll: nothing changed, no repaint
        _covStamp = stamp;
        const covTf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
        const covT = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
        el.innerHTML =
          `<div class="stat"><div class="n">${c.covered}/${c.total_countries}</div><div class="k">countries</div></div>` +
          `<div class="stat"><div class="n">${c.coverage_pct}%</div><div class="k">coverage</div></div>` +
          `<div class="stat"><div class="n">${c.missing_count}</div><div class="k">not covered</div></div>` +
          // A keyed frame: interpolated, the label was never a key the walker could match,
          // so it read "THIN (<3)" in every locale (2026-09-27 re-walk L-9).
          `<div class="stat"><div class="n">${(c.thin||[]).length}</div><div class="k">${esc(covTf("thin (<{n})", {n: c.thin_threshold}))}</div></div>` +
          // R773 (row 39): a country is covered by sources only; candidates nobody has checked yet are
          // their own figure beside it, with the one line that says what a candidate is.
          (c.candidates_not_checked != null
            ? `<div class="stat"><div class="n">${c.candidates_not_checked}</div><div class="k">${esc(covT("candidates not yet checked"))}</div></div>` +
              `<p class="hint" style="grid-column:1/-1;flex-basis:100%;margin:0">${esc(covT(c.candidate_line || ""))}</p>`
            : "");
        renderCoverageRegions(c);
        COV_COUNTRIES = d.countries || [];
        COV_MISSING = (d.missing || []).map(code =>
          ({code, name: (d.missing_names || {})[code] || code}));
        renderCoverageTable();
      } catch (e) {
        _covStamp = "";   // error rendered: force a repaint on the next good poll
        el.innerHTML = `<div class="note err">${esc(_failMsg("Coverage unavailable: {error}", e))}</div>`;
      }
    }

    // Regional balance vs the configured floors (configs/catalog_targets.yml) —
    // the de-US-centring metric. Floors are labelled aspirations, never claims.
    // Sorted bars for "sources per region, against that region's floor".
    //
    // GUI audit 2026-07-28 finding V-2: this surface emitted a table and no
    // chart, yet the question it answers -- WHICH regions sit below their
    // floor -- is a length comparison against a target, which the project's
    // own chart-decision framework puts squarely in bar territory (position
    // on a common scale beats reading paired numbers out of a table).
    //
    // Added BESIDE the table, never replacing it (invariant #8 + the Desk
    // lesson: the table stays the precise, screen-readable, sortable record;
    // the chart is the glance). Honest by construction: real counts only, no
    // score; the floor is drawn as its own marked line so "below floor" is
    // visible rather than asserted; a region with no floor configured is
    // still plotted, just without a marker (never a fabricated target).
    function _regionFloorBars(regions) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const rows = (regions || []).filter(r => r && (r.sources > 0 || r.countries_total > 0));
      if (rows.length < 2) return "";          // one bar compares nothing
      rows.sort((a, b) => (b.sources || 0) - (a.sources || 0));
      // Scale to the largest of value-or-floor so a floor above every bar is
      // still on-canvas -- otherwise a badly-missed target would fall off the
      // right edge and read as "no floor".
      const max = Math.max(1, ...rows.map(r => Math.max(r.sources || 0, r.min_sources || 0)));
      const scale = (window.ooViz && ooViz.linearScale)
        ? ooViz.linearScale(0, max, 0, 100)
        : (v => (v / max) * 100);
      const bars = rows.map(r => {
        const below = r.sources_met === false;
        const w = Math.max(0.5, scale(r.sources || 0));
        const floorPct = (r.min_sources != null) ? scale(r.min_sources) : null;
        const marker = floorPct == null ? "" :
          `<span title="${esc(ooLabelText(t("floor"), r.min_sources))}" style="position:absolute;`
          + `left:${floorPct.toFixed(1)}%;top:-2px;bottom:-2px;width:2px;background:var(--fg);opacity:.55"></span>`;
        return `<div style="display:flex;align-items:center;gap:8px;font-size:12px;line-height:1.8">`
          + `<span style="flex:0 0 30%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.region)}</span>`
          + `<span style="flex:1;position:relative;background:var(--panel3);border-radius:3px;height:10px">`
          + `<span style="display:block;height:100%;border-radius:3px;width:${w.toFixed(1)}%;`
          + `background:${below ? "var(--warn)" : "var(--accent)"}"></span>${marker}</span>`
          + `<span class="muted" style="flex:0 0 auto">${esc(String(r.sources || 0))}`
          + `${r.min_sources != null ? " / " + esc(String(r.min_sources)) : ""}</span></div>`;
      }).join("");
      return `<div style="margin-top:8px" role="img" aria-label="${esc(t("Sources per region against each region's floor."))}">`
        + bars
        + `<div class="hint" style="margin-top:4px">${esc(t("Bar = sources collected; the vertical mark is that region's floor. Counts only, no score."))}</div></div>`;
    }

    // Row 289: the regional targets file's read state, as one line, or "" when it was read. A floor that was not read
    // is never "no floor set": every region's mark is then "—" for a reason this line names.
    function covTargetsLine(reg, t, tf) {
      const st = (reg && reg.targets && reg.targets.state) || "present";
      const refused = (reg && reg.targets_refused) || [];
      if (st === "absent") return t("The regional targets file was not found on this install, so no region is compared with a floor.");
      if (st === "empty") return t("The regional targets file on this install was read and sets no floor.");
      // Every value refused also reads as unreadable on the server: here the refusal is the accurate sentence.
      if (refused.length) return tf("{n} values in the regional targets file were refused and are not compared.", {n: refused.length});
      if (st === "unreadable") return t("The regional targets file on this install could not be read, so no region is compared with a floor.");
      return "";
    }

    function renderCoverageRegions(c) {
      const reg = c.regional;
      const host = $("coverage-regions");
      if (!reg || !(reg.regions || []).length) { host.innerHTML = ""; return; }
      const mark = ok => ok === null ? '<span class="muted">—</span>'
        : ok ? '<span class="pill ok">ok</span>' : '<span class="pill warn">below floor</span>';
      const rows = reg.regions.filter(r => r.countries_total > 0 || r.sources > 0).map(r =>
        `<tr><td>${esc(r.region)}</td>` +
        `<td>${r.sources}${r.min_sources != null ? ` <span class="muted">/ ${r.min_sources}</span>` : ""} ${mark(r.sources_met)}</td>` +
        `<td>${r.countries_covered}/${r.countries_total}${r.min_countries != null ? ` <span class="muted">/ ${r.min_countries}</span>` : ""} ${mark(r.countries_met)}</td></tr>`
      ).join("");
      const tc = reg.top_country || {};
      // The top country is a country like any other on this panel: its CODE on screen,
      // the localised name in the hover (it printed the server's English name, in every
      // locale), and the sentence around it in keyed frames, because the walker cannot
      // match a line welded around live numbers (L17).
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const over = tc.max_share_pct != null && tc.share_pct > tc.max_share_pct;
      const targetsLine = covTargetsLine(reg, t, tf);
      const targetsErr = (reg.targets && reg.targets.error) || "";
      const located = reg.located_share_pct != null
        ? " · " + esc(tf("{pct}% of sources carry a country", {pct: reg.located_share_pct})) +
          (reg.min_located_share_pct != null ? ` <span class="muted">(${ooLtrPct(esc(tf("floor {pct}%", {pct: reg.min_located_share_pct})))})</span>` : "")
        : "";
      host.innerHTML =
        `<strong>Regional balance</strong> <span class="muted">(floors are working targets from configs/catalog_targets.yml)</span>` +
        (targetsLine ? `<div class="card-caveat" style="margin-top:4px"${targetsErr ? ` title="${esc(targetsErr)}"` : ""}>${esc(targetsLine)}</div>` : "") +
        _regionFloorBars(reg.regions) +
        `<div style="overflow:auto;margin-top:6px"><table>` +
        `<tr><th>Region</th><th>Sources / floor</th><th>Countries / floor</th></tr>${rows}</table></div>` +
        // The reader's own separator (ooLabelHtml): welded, zh read "首位国家： DEU" (re-walk O-5).
        `<div style="margin-top:6px">${ooLabelHtml(esc(t("Top country")), `<strong>${ooCountryCell(tc.code, {empty: "—"})}</strong>`)} — ` +
        esc(tf("{n} sources, {pct}% of located", {n: tc.sources, pct: tc.share_pct})) +
        (tc.max_share_pct != null
          ? ` <span class="pill ${over ? "warn" : "ok"}">${ooLtrPct(esc(tf(over ? "above the {pct}% guard" : "within the {pct}% guard", {pct: tc.max_share_pct})))}</span>` : "") +
        `${located}</div>`;
    }

    function renderCoverageTable() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const q = ($("cov-filter").value || "").trim().toLowerCase();
      // The filter matches what the reader can SEE, not only what is stored: the
      // alpha-3 on screen and the localised name in the hover, beside the stored
      // alpha-2 and the server's English name. Typing the `DEU` the table shows used
      // to answer "No matching countries." (L11) -- and a map click fills this box
      // with the LOCALISED name, which matched nothing outside English.
      const matches = (code, name) => {
        const cc = String(code || "");
        if (cc.includes(q)) return true;
        if ((name || "").toLowerCase().includes(q)) return true;
        if (cc === "(none)") return false;
        return ooCountryCode(cc).toLowerCase().includes(q)
          || ooCountryName(cc, "").toLowerCase().includes(q);
      };
      const rows = COV_COUNTRIES.filter(c => {
        if (!q) return true;
        if (matches(c.code, c.name)) return true;
        return (c.top_tags || []).some(([t]) => t.toLowerCase().includes(q));
      });
      const t = $("coverage-table");
      t.innerHTML = "<tr><th>Country</th><th>Region</th><th>Sources</th><th>Candidates not yet checked</th><th>Enabled</th><th>Topic keywords (source tags)</th></tr>" +
        (rows.length ? rows.map(c => {
          // Q302's note inverts what this cell used to do: the CODE is the label
          // and the NAME rides the hover, where it used to be the other way round.
          // `ooCountryCell` writes that title, and `ooTipInit`'s MutationObserver
          // picks it up as an `.oo-tip-target` with nothing to register here.
          //
          // `(none)` is the rollup's sentinel for sources with NO country. It is an
          // absent value, not an unreadable code, so it renders as that -- through the
          // helper's `empty` -- instead of hovering "not a recognised country code" (L11).
          const none = c.code === "(none)";
          const label = ooCountryCell(none ? "" : c.code, {empty: t9("no country recorded")});
          const where = ooCountryName(c.code, c.name || c.code);
          const tags = (c.top_tags || []).map(([t, n]) =>
            `<span class="pill" style="cursor:pointer" title="${esc(none ? tf("show {tag} sources", {tag: t})
              : tf("show {tag} sources in {country}", {tag: t, country: where}))}"
                data-on-click="openSourcesForKeyword(${esc(JSON.stringify(c.code))}, ${esc(JSON.stringify(t))})" tabindex="0" role="button" data-on-key="Enter Space" data-on-keydown="ooPrevent(event);openSourcesForKeyword(${esc(JSON.stringify(c.code))}, ${esc(JSON.stringify(t))})">${esc(t)} ${n}</span>`
          ).join(" ") || '<span class="muted">—</span>';
          const codeCell = `<strong style="cursor:pointer" title="${esc(none ? t9("no country recorded")
              : tf("show sources in {country}", {country: where}))}"
                data-on-click="openSourcesForKeyword(${esc(JSON.stringify(c.code))}, null)" tabindex="0" role="button"
                data-on-key="Enter Space" data-on-keydown="ooPrevent(event);openSourcesForKeyword(${esc(JSON.stringify(c.code))}, null)">${label}</strong>`;
          return `<tr><td>${codeCell}</td><td class="muted">${esc(c.region || "—")}</td><td>${c.sources}</td>
                  <td class="muted">${c.candidates != null ? c.candidates : "—"}</td>
                  <td class="muted">${c.enabled}</td><td>${tags}</td></tr>`;
        }).join("") : `<tr><td colspan="6" class="muted">No matching countries.</td></tr>`);
      // Not-covered list (same filter, matched on name or code).
      const miss = COV_MISSING.filter(x => !q || matches(x.code, x.name));
      $("coverage-gaps").innerHTML = miss.length
        ? `<strong>${esc(tf("Not covered ({n})", {n: miss.length}))}</strong>: ` +
          miss.slice(0, 120).map(x =>
            ooCountryCell(x.code, {cls: "pill"})).join(" ") +
          (miss.length > 120 ? ` <span class="muted">${esc(tf("… and {n} more", {n: miss.length - 120}))}</span>` : "")
        : `<span class="pill ok">every listed country has at least one source</span>`;
    }

    // -- Sources: ingest dropdown + add + seed ------------------------------ //
    // sources-boot-payload (audit 2026-09-08, frontend half shipped 2026-09-09):
    // this ran in the boot essentials and pulled 714,399 bytes -- 98.8% of every
    // boot API byte on the live fixture -- to fill a <select> inside a FOLDED
    // Settings section nobody had opened. It is now called from _ADV_LOADERS.collect,
    // on the same "folded must not mean fetched" rule that section already applies
    // to the scheduler, and it asks for the THREE keys it reads instead of all eight
    // (301,256 bytes measured, 42.1%). The row COUNT is unchanged -- a projection is
    // not a cap, so the dropdown still lists every source that has a feed.
    async function loadSources() {
      let sources = [];
      try { sources = await api("/api/sources?fields=id,name,domain,rss_url"); }
      catch (e) { toast(_failMsg("Could not load sources: {error}", e), "err"); }
      const sel = $("ing-source");
      sel.innerHTML = sources.filter(s => s.rss_url).map(s =>
        `<option value="${s.id}">${esc(ooSourceName(s).label)}</option>`).join("")
        || '<option value="">(no sources with an RSS feed)</option>';
      loadUnmanagedLanguages();
    }

    // Surface how many enabled sources are in languages the keyword engine cannot
    // analyse (no stoplist / unsegmented) — junk that pollutes analytics + slows the
    // app. The panel only appears when there's something to disable.
    async function loadUnmanagedLanguages() {
      const panel = $("unmanaged-lang-panel"); if (!panel) return;
      let r; try { r = await api("/api/sources/unmanaged-languages"); } catch (e) { panel.style.display = "none"; return; }
      if (!r || !r.enabled_unmanaged) { panel.style.display = "none"; return; }
      // The languages as 639-2/T codes with the name in the hover (Q306's display step),
      // and the sentence as a keyed frame -- it was English in every locale (L17).
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
      const langs = Object.entries(r.by_language).map(([k, n]) => `${ooLangCell(k)} (${n})`).join(", ");
      $("unmanaged-lang-summary").innerHTML =
        esc(tf("{n} enabled source(s) in languages we can't analyse yet:", {n: r.enabled_unmanaged}))
        + ` ${langs}.`;
      panel.style.display = "";
    }

    async function disableUnmanagedLanguages() {
      const btn = $("unmanaged-lang-btn"); if (btn) btn.disabled = true;
      try {
        const r = await api("/api/sources/disable-unmanaged-languages", {method: "POST"});
        toast(`Disabled ${r.disabled} source(s) in unmanaged languages (kept — re-enable any time).`);
        loadUnmanagedLanguages();
        if (typeof loadManagedSources === "function") loadManagedSources();
      } catch (e) { toast(e.message, "err"); }
      finally { if (btn) btn.disabled = false; }
    }

    async function seedDefaults() {
      try {
        const r = await api("/api/sources/seed-defaults", {method: "POST"});
        toast(`Seeded ${r.seeded.created} new source(s) (${r.seeded.skipped_existing} already present).`);
        loadSources(); loadManagedSources(); loadDbStats(); loadCoverage();
      } catch (e) { toast(_failMsg("Seed failed: {error}", e), "err"); }
    }

    async function addSource() {
      const body = {
        name: $("s-name").value.trim(),
        domain: $("s-domain").value.trim(),
        rss_url: $("s-rss").value.trim() || null,
        tags: $("s-tags").value.trim(),
      };
      if (!body.name || !body.domain) { toast("Name and domain are required.", "err"); return; }
      try {
        await api("/api/sources/", {method: "POST", body: JSON.stringify(body)});
        toast("Source added.");
        ["s-name","s-domain","s-rss","s-tags"].forEach(id => $(id).value = "");
        loadSources(); loadManagedSources(); loadDbStats();
      } catch (e) { toast(_failMsg("Add failed: {error}", e), "err"); }
    }

    // -- Sources: management table ------------------------------------------ //
    // Source-management list state: filters + sort + paging.
    const SRC = {offset: 0, limit: 50, sort: "name", order: "asc"};

    // Multi-select dropdown filters (#23): each <details class="msel"> is a checklist.
    // Within a filter the checked values are OR'd; across filters AND'd; tags add an
    // any|all toggle. Read only the checklist's own checkboxes (NOT the tag-mode box).
    function mselValues(id) {
      const det = $(id); if (!det) return [];
      const list = det.querySelector(".msel-list");
      return list ? [...list.querySelectorAll("input:checked")].map(c => c.value) : [];
    }
    function updateMselSummary(id) {
      const det = $(id); if (!det) return;
      const sum = det.querySelector("summary"); if (!sum) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const v = mselValues(id);
      // One value: shown in the SAME form as the checklist beside it -- the alpha-3 /
      // 639-2/T code, never the stored value the checkbox submits (L7: a closed filter
      // read `fr` while every row under it read `FRA`).
      const one = v.length !== 1 ? "" : (id === "src-msel-country" ? ooCountryCode(v[0])
        : (id === "src-msel-language" ? ooLangCode(v[0]) : v[0]));
      // Held (row 367): "Any" and "selected" follow a language switch; the picked values are taken now.
      ooLive(sum, () => (v.length === 0 ? t("Any") : (v.length === 1 ? one : v.length + " " + t("selected"))));
    }
    async function loadSrcFacets() {
      let f; try { f = await api("/api/sources/facets"); } catch (e) { return; }
      // A re-fill KEEPS what is ticked. Two callers can have a facets request in flight
      // at once -- the coverage → sources jump ticks its country after its own load,
      // while opening the section fires the section loader's load -- and whichever
      // response lands LAST used to rebuild the list unticked and reset the label to
      // "Any" over a table already filtered to that country (L3). The capture is taken
      // after the await, so it sees every tick made while the request was out.
      const fill = (id, rows, labeler) => {
        const det = $(id); if (!det) return;
        const list = det.querySelector(".msel-list"); if (!list) return;
        const kept = new Set(mselValues(id));
        list.innerHTML = (rows || []).length
          ? rows.map(x => `<label class="msel-opt"><input type="checkbox" value="${esc(x.key)}"${kept.has(String(x.key)) ? " checked" : ""} data-on-change="srcMselChanged('${id}')"> ${esc(labeler ? labeler(x.key) : x.key)} <span class="muted">·${x.n}</span></label>`).join("")
          : `<div class="muted" style="padding:4px">—</div>`;
      };
      // Q308 for a picker: ordered by localised NAME with the code beside it. A
      // checkbox label is plain text with no usable hover, so both are visible --
      // the same reading the agenda's country <select> takes. The VALUE stays the
      // stored code; a picker that changed what it submits would break the filter
      // reading it.
      const _pickLabel = (code, name) => (name && name !== code ? `${name} (${code})` : code);
      fill("src-msel-language", f.languages,
        k => _pickLabel(ooLangCode(k), ooLangDisplayName(k, "")));
      fill("src-msel-country",
        (f.countries || []).slice().sort((a, b) => ooCountryCompare(a.key, b.key)),
        k => _pickLabel(ooCountryCode(k), ooCountryName(k, "")));
      fill("src-msel-source_type", f.types);
      fill("src-msel-tag", f.tags);
      ["src-msel-language", "src-msel-country", "src-msel-source_type", "src-msel-tag"].forEach(updateMselSummary);
    }
    function srcMselChanged(id) { updateMselSummary(id); applySrcFilters(); }

    function srcQuery() {
      const p = new URLSearchParams();
      const q = $("src-search").value.trim(); if (q) p.set("q", q);
      const lang = mselValues("src-msel-language"); if (lang.length) p.set("language", lang.join(","));
      const country = mselValues("src-msel-country"); if (country.length) p.set("country", country.join(","));
      const types = mselValues("src-msel-source_type"); if (types.length) p.set("source_type", types.join(","));
      const tags = mselValues("src-msel-tag");
      if (tags.length) { p.set("tag", tags.join(",")); if ($("src-tag-all") && $("src-tag-all").checked) p.set("tag_mode", "all"); }
      const en = $("src-enabled").value; if (en) p.set("enabled", en);
      p.set("sort", SRC.sort); p.set("order", SRC.order);
      p.set("limit", SRC.limit); p.set("offset", SRC.offset);
      return p;
    }

    function applySrcFilters() { SRC.offset = 0; loadManagedSources(); }
    function clearSrcFilters() {
      $("src-search").value = "";
      ["src-msel-language", "src-msel-country", "src-msel-source_type", "src-msel-tag"].forEach(id => {
        const det = $(id); if (det) det.querySelectorAll(".msel-list input").forEach(c => { c.checked = false; });
        updateMselSummary(id);
      });
      if ($("src-tag-all")) $("src-tag-all").checked = false;
      $("src-enabled").value = ""; SRC.offset = 0; loadManagedSources();
    }
    function srcPage(dir) {
      const next = SRC.offset + dir * SRC.limit;
      if (next < 0) return;
      SRC.offset = next; loadManagedSources();
    }
    function setSrcSort(col) {
      if (SRC.sort === col) SRC.order = (SRC.order === "asc" ? "desc" : "asc");
      else { SRC.sort = col; SRC.order = "asc"; }
      SRC.offset = 0; loadManagedSources();
    }
    function srcTh(label, col) {
      const arrow = SRC.sort === col ? (SRC.order === "asc" ? " ▲" : " ▼") : "";
      // The label is its OWN text node: welded to the arrow ("Name ▲") it no longer
      // matched the "Name" key, so the sorted column stayed English in every locale (L17).
      return `<th style="cursor:pointer" data-on-click="setSrcSort('${col}')"><span>${label}</span>${arrow}</th>`;
    }

    async function loadManagedSources() {
      const t = $("src-table");
      try {
        const d = await api("/api/catalog/sources?" + srcQuery().toString());
        const shownFrom = d.total ? SRC.offset + 1 : 0;
        const shownTo = Math.min(SRC.offset + SRC.limit, d.total);
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
          : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : v[k])));
        // Row 71: the count says how many of its rows are discovery candidates (disabled, awaiting review).
        const tt = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
        const cand = (typeof d.candidates === "number" && d.candidates > 0)
          ? ` · ${tt("Discovery candidates")}: ${fmtNum(d.candidates, 0)}` : "";
        $("src-meta").textContent = (d.total
          ? tf("{total} source(s) · showing {from}–{to}", {total: d.total, from: shownFrom, to: shownTo})
          : tf("{total} source(s)", {total: d.total})) + cand;
        // The pager is the analysis window's keyed frame, not an English literal beside a
        // translated count line (2026-09-27 re-walk L-8).
        $("src-page").textContent = tf("Page {n} of {total}", {
          n: fmtNum(Math.floor(SRC.offset / SRC.limit) + 1, 0),
          total: fmtNum(Math.max(1, Math.ceil(d.total / SRC.limit)), 0)});
        t.innerHTML = "<tr>" + srcTh("Name","name") + srcTh("Domain","domain") + srcTh("Type","source_type") +
          srcTh("Country","country") + srcTh("Lang","language") + srcTh("Pri","priority") +
          srcTh("Articles","articles") + "<th>Enabled</th><th><span class='sr-only'>Actions</span></th></tr>" +
          (d.sources.length ? d.sources.map(s => sourceRow(s)).join("")
            : `<tr><td colspan="9" class="muted">No sources match. Adjust filters, add one, or seed the starter set.</td></tr>`);
      } catch (e) { toast(_failMsg("Could not load sources: {error}", e), "err"); }
    }

    function sourceRow(s) {
      const tags = (s.tags || []).map(x =>
        `<span class="pill" style="cursor:pointer" title="filter by this tag" data-on-click="srcFilterTag(${esc(JSON.stringify(x))})" tabindex="0" role="button" data-on-key="Enter Space" data-on-keydown="ooPrevent(event);srcFilterTag(${esc(JSON.stringify(x))})">${esc(x)}</span>`).join(" ");
      const prio = [1,2,3].map(p =>
        `<option value="${p}" ${s.priority===p?"selected":""}>${p}</option>`).join("");
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      return `<tr>
        <td>${(() => { const n = ooSourceName(s); return n.qid ? `<span title="${esc(n.qid)}">${esc(n.label)}</span>` : esc(n.label); })()}<div class="muted" style="font-size:12px">${tags}</div>${srcHoldHtml(s, t)}</td>
        <td>${esc(s.domain)}${s.rss_url?` <span class="pill ok" title="${esc(s.rss_url)}">rss</span>`:''}</td>
        <td class="muted">${esc(s.source_type || "—")}</td>
        <td class="muted">${s.country ? ooCountryCell(s.country) : "—"}</td>
        <td class="muted">${s.language ? ooLangCell(s.language) : "—"}</td>
        <td><select class="tiny" style="width:auto;padding:3px"
              data-on-change="updateSourcePriority(${s.id}, this.value)">${prio}</select></td>
        <td class="muted">${s.deletion_pending ? esc(t(s.deletion_pending.dismissed ? "partly deleted" : "deletion pending")) : s.count_basis === "not_read" ? esc(t("not read")) : (s.article_count!=null?s.article_count:'—')}</td>
        <td><input type="checkbox" style="width:auto" ${s.enabled?"checked":""}
              data-on-change="updateSourceEnabled(${s.id}, this.checked)"></td>
        <td><button class="tiny ghost" data-on-click="toggleSourceTrail(${s.id})" title="${esc(t("Discovery"))}">${esc(t("Trail"))}</button>
        <button class="tiny ghost" data-on-click="qualifyAssist(${s.id}, this)" title="${esc(t("Ask the local model whether this source's stored articles read as articles or as navigation soup. A PROPOSAL to review beside the auditor's own evidence — it never changes this source's status or tags."))}">${esc(t("AI check"))}</button>
        <button class="tiny danger" data-on-click="deleteSource(${s.id}, ${esc(JSON.stringify(s.name))}, ${_isLawLane(s)})">Delete</button></td>
      </tr>
      <tr id="src-trail-${s.id}" style="display:none"><td colspan="9"></td></tr>`;
    }

    // R728 A (field test 2026-11-14): the OFF-SITE HOLD, shown IN THE ROW -- visible by default, never behind the
    // Trail toggle -- with the two sites, the counts it rests on, and what it did (stopped, set aside, nothing
    // deleted). The way back is one logged, reversible confirmation of the pair (R193's table).
    function srcHoldHtml(s, t) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
      let html = "";
      // R826 stage 4b: a delete that started and has not finished. The source is neither deleted nor intact, and says so.
      // R856 (2): a deletion this copy did not start (another copy's, or one found in a file that was put back) waits for a
      // click: "Finish deleting" or "Dismiss"; a dismissed one reads "partly deleted", never deleted, never intact.
      const dp = s.deletion_pending;
      if (dp) {
        const name = s.display_name || s.name;
        const notOurs = dp.reason === "other_copy" || dp.reason === "put_back";
        let line;
        if (dp.dismissed) line = t("Partly deleted. Its remaining articles stay out of search and counts until you finish deleting it.");
        else if (dp.reason === "put_back") line = t("A deletion started earlier is pending. It was found unfinished in a file that was put back.");
        else if (dp.reason === "other_copy") line = t("A deletion started earlier is pending. It was started in another copy of this corpus.");
        else if (dp.seg_no != null) line = tf("Deletion pending: segment {n} unavailable.", {n: dp.seg_no});
        else line = t("Deletion pending: delete it again to finish.");
        // Counts without a plural form (one wording fits 1 and 5 in every language). This copy's own delete gives the remaining
        // count it read here; another copy's (or a put-back file's) gives the main file's count now and, apart, what was
        // recorded for its parts where the delete started, never presented as a count of the parts on this computer.
        let left;
        if (dp.reason === "interrupted" || dp.reason === "unavailable") {
          left = dp.remaining == null
            ? t("How many of its articles remain could not be read.")
            : (dp.remaining_exact
              ? tf("Articles of {name} still to delete: {n}.", {n: dp.remaining, name: name})
              : tf("Articles of {name} still to delete: up to {n}.", {n: dp.remaining, name: name}));
        } else {
          left = tf("Articles of {name} still in the main file: {n}.", {n: dp.main_file_remaining, name: name});
          if (dp.recorded_in_parts != null && dp.recorded_in_parts > 0)
            left += " " + tf("Recorded in its parts when the deletion started: {n} (not counted on this computer).", {n: dp.recorded_in_parts});
        }
        const missed = (dp.not_reached || 0) > 1 ? " " + tf("Segments not reached: {n}.", {n: dp.not_reached}) : "";
        let btns = "";
        if (notOurs || dp.dismissed) {
          btns += ` <button class="tiny danger" title="${esc(t("Deletes this source's remaining articles everywhere. This cannot be undone."))}"`
            + ` data-on-click="deleteSource(${s.id}, ${esc(JSON.stringify(s.name))}, ${_isLawLane(s)})">${esc(t("Finish deleting"))}</button>`;
        }
        if (notOurs && !dp.dismissed && dp.readable !== false) {
          btns += ` <button class="tiny ghost" title="${esc(t("Hides this prompt. Nothing is deleted and nothing comes back: the source is shown as partly deleted."))}"`
            + ` data-on-click="dismissDeletion(${s.id})">${esc(t("Dismiss"))}</button>`;
        }
        html += `<div class="note warn" style="font-size:12px;margin-top:4px">${esc(line)} ${esc(left)}${esc(missed)}${btns}</div>`;
      }
      const h = s.hold;
      if (h && h.other_site) {
        const site = JSON.stringify(h.other_site);
        html += `<div class="note warn" style="font-size:12px;margin-top:4px">`
          + `<span class="pill err">${esc(t("Held"))}</span> `
          + esc(tf("Its recent pages came from {site}: {n} of {k} with a known address.",
              {site: h.other_site, n: h.n_other, k: h.n_known}))
          + ` <span class="card-caveat">${esc(t("Collection is stopped and those pages are set aside, never deleted. The site may have changed hands."))}</span> `
          + `<button class="tiny secondary" title="${esc(tf("Records that {site} legitimately publishes for this source. Collection resumes and the set-aside pages come back. You can withdraw it later.", {site: h.other_site}))}"`
          + ` data-on-click='confirmSameOutlet(${s.id}, ${esc(site)}, ${esc(JSON.stringify(s.domain || ""))})'>${esc(t("This is the same outlet"))}</button>`
          + `</div>`;
      }
      for (const cs of (s.confirmed_sites || [])) {
        html += `<div class="muted" style="font-size:12px">`
          + esc(tf("Same outlet as {site} (you confirmed).", {site: cs}))
          + ` <button class="tiny ghost" title="${esc(t("Withdraw the confirmation. The source is checked again at once and held if its pages still come from that site."))}"`
          + ` data-on-click='withdrawSameOutlet(${s.id}, ${esc(JSON.stringify(cs))})'>${esc(t("Withdraw"))}</button></div>`;
      }
      return html;
    }
    async function confirmSameOutlet(id, site, domain) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
      if (!confirm(tf("Resume collecting {domain}, whose pages now come from {site}?", {domain, site}))) return;
      try {
        const r = await api("/api/quarantine/host-pairs", {method: "POST", body: JSON.stringify({source_id: id, article_site: site})});
        // A candidate held while being judged goes back to the qualification queue, not straight to collection.
        const msg = (r && r.requeued) ? "Confirmed. The source goes back to the qualification queue." : "Confirmed. Collection resumes.";
        toast(window.OOI18N ? OOI18N.t(msg) : msg);
        loadManagedSources();
      } catch (e) { toast(_failMsg("Update failed: {error}", e), "err"); }
    }
    async function withdrawSameOutlet(id, site) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
      if (!confirm(tf("Withdraw that {site} is the same outlet? The source is checked again and held if its pages still come from there.", {site}))) return;
      try {
        await api("/api/quarantine/host-pairs?source_id=" + encodeURIComponent(id) + "&article_site=" + encodeURIComponent(site), {method: "DELETE"});
        toast(window.OOI18N ? OOI18N.t("Withdrawn. The source was checked again.") : "Withdrawn. The source was checked again.");
        loadManagedSources();
      } catch (e) { toast(_failMsg("Update failed: {error}", e), "err"); }
    }

    // E-S5 (2026-08-01): the qualification ASSIST finally has a home. It has existed
    // since B7.2 with no UI trigger at all — a propose-only classifier nobody could
    // reach, which is a dead end rather than a feature. It stays propose-only: the
    // verdict lands in a dated artifact for review BESIDE the auditor's own evidence,
    // and Source.status / Source.tags are never touched by it.
    async function qualifyAssist(sourceId, btn) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const row = document.getElementById("src-trail-" + sourceId);
      if (btn) { btn.disabled = true; ooLive(btn, () => t("Checking…")); }
      try {
        const r = await api("/api/diagnostics/qualification-assist/run",
          {method: "POST", body: JSON.stringify({source_id: sourceId})});
        // Read against the module's REAL keys (article_count / junk_count /
        // unparseable_count / canary), not an assumed {counts: …} shape.
        // ONE keyed sentence: welded out of "AI check" + ": " + number + noun pieces it
        // put a Latin colon and commas into every locale's line (2026-09-27 re-walk O-5).
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (_, k) => v[k]));
        const num = (x) => (x != null ? fmtNum(x, 0) : "?");
        // A function, so a held line puts it into words again at each draw.
        const msg = () => tf("AI check: {checked} checked — {articles} read as articles, {junk} as navigation soup, {unreadable} unreadable — a proposal only; nothing about this source was changed.",
          { checked: num(r.checked), articles: num(r.article_count), junk: num(r.junk_count), unreadable: num(r.unparseable_count) });
        // A failed canary means the run itself is untrustworthy, which matters more
        // than any of its numbers — so it is stated first, not buried.
        const bad = r.canary && r.canary.ok === false;
        if (row) {
          row.style.display = "";
          ooLiveHtml(row.firstElementChild, () =>
            (bad ? `<div class="card-caveat">${esc(t("The canary check FAILED — treat this run's numbers as unreliable."))}</div>` : "")
            + `<div class="small">${esc(msg())}</div>`);
        } else if (typeof toast === "function") { toast(msg()); }
      } catch (e) {
        if (typeof toast === "function") toast(_apiErrorMessage ? _apiErrorMessage(e) : String(e), "err");
      }
      if (btn) { btn.disabled = false; ooLive(btn, () => t("AI check")); }
    }

    // -- Discovery-trail / qualified-citations panel (2026-07-20 ruling, items 1+2) -- //
    // Per-source provenance (where it was discovered + the citing trail) and the
    // qualified-citations tally, expandable inline in the Sources management row.
    // Reuses the row's own table (no new UI paradigm); the qualification status
    // (L1's Source.status) is surfaced here too, since this panel is exactly where
    // "is this admitted yet" belongs.
    const _srcTrailData = {};   // {sourceId: {qualified:[], disqualified:[], pending:[], never_registered:[]}}
    async function toggleSourceTrail(id) {
      const row = $("src-trail-" + id); if (!row) return;
      if (row.style.display !== "none") { row.style.display = "none"; return; }
      row.style.display = "";
      const cell = row.querySelector("td");
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      ooLiveHtml(cell, () => `<div class="muted">${esc(t("Loading…"))}</div>`);
      try {
        const [prov, tally, ips] = await Promise.all([
          api(`/api/sources/${id}/provenance`),
          api(`/api/sources/${id}/citation-tally`),
          // the server IPs this source answered from (Lane M, R684); optional: a failure
          // leaves the line out rather than failing the panel
          api(`/api/sources/${id}/observed-ips`).catch(() => null),
        ]);
        // Every class -- including never_registered/filtered -- keeps its own dict
        // shape from the API (domain + sample_article_ids, +source_id/name when
        // matched), so the drill list always matches the chip's own count.
        _srcTrailData[id] = {
          qualified: tally.qualified || [], disqualified: tally.disqualified || [],
          pending: tally.pending || [], never_registered: tally.never_registered || [],
        };
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
        // Held from what was read: a language switch redraws the panel without a request. A drill list opened inside it
        // changes its text, so the switch lets the panel go rather than redraw it, and the drill list follows on its own.
        // (Today the same switch also redraws the managed-sources table, which closes the panel: app-boot.js.)
        ooLiveHtml(cell, () => _srcTrailHtml(id, prov, tally) + (ips ? srcIpsHtml(ips, t, tf) : ""));
      } catch (e) { cell.innerHTML = `<div class="note err">${esc(e.message)}</div>`; }
    }
    function _srcTrailHtml(id, prov, tally) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const qs = prov.qualification_status || "unqualified";
      const qsLabel = qs === "unqualified" ? t("pending") : t(qs);
      const qsClass = qs === "qualified" ? "ok" : (qs === "disqualified" ? "err" : "");
      // The BASIS rides beside the verdict (informed consent by layering, invariant #17):
      // a catalogue stamp (ruling 2026-09-10) reads "qualified · by catalogue" with the
      // long form on hover; an adopted verdict says so too. A measured verdict needs no
      // qualifier -- it is the thing the pill was built to show.
      const basis = prov.qualification_basis || "";
      const basisSuffix = basis === "curated" ? " · " + t("by catalogue") : "";
      const basisTitle = basis === "curated"
        ? t("Qualified because it ships in the curated catalogue (maintainer ruling 2026-09-10). It is re-checked on the same three-month clock as every qualified source, and a failed re-check disqualifies it like any other.")
        : (basis === "inherited"
          ? t("Verdict adopted from a backup or the shipped overlay, not measured on this instance. It is re-checked on the three-month clock.")
          : "");
      const basisAttr = basisTitle ? ` title="${esc(basisTitle)}"` : "";
      // R845: the newest attempt gave no verdict for lack of data; the status beside it is kept.
      const nedNote = prov.qualification_latest_attempt === "not_enough_data"
        ? ` <span class="pill" title="${esc(t("Fewer than 5 articles, or none in the last 180 days: no pass or fail is given until there are."))}">${esc(t("not enough data yet"))}</span>`
        : "";
      let html = `<div><span class="pill ${qsClass}"${basisAttr}>${esc(qsLabel)}${esc(basisSuffix)}</span>${nedNote}</div>`;
      html += `<div style="margin-top:6px">${ooLabelHtml(`<strong>${esc(t("Discovery"))}</strong>`,
        `${esc(prov.channel || "—")} <span class="muted">— ${esc(prov.detail || "")}</span>`)}</div>`;
      if (prov.citing_trail) {
        const ct = prov.citing_trail;
        const citerLink = ct.citing_source_domain
          ? ` (<a href="#" data-on-click="srcJumpToDomain(${esc(JSON.stringify(ct.citing_source_domain))});return false">${esc(ct.citing_source_name || ct.citing_source_domain)}</a>)`
          : (ct.citing_source_name ? ` (${esc(ct.citing_source_name)})` : "");
        html += `<div class="muted" style="margin-top:2px">${ooLabelHtml(esc(t("First cited by")),
          `<a href="/api/articles/${ct.article_id}/view" target="_blank" rel="noopener">${esc(ct.article_title || ("#" + ct.article_id))}</a>`
          + citerLink)}</div>`;
      }
      // Four DRILLABLE classes (qualified/disqualified/pending/never-registered) --
      // each chip's number is exactly the length of the list it expands to (never a
      // rolled-up total that the drill can't account for). The filtered classes
      // (commerce/social/infrastructure -- guardrail b's "tallied separately", NOT
      // folded into never-registered) get their own always-visible, non-drilling line.
      const classes = [
        ["qualified", tally.qualified || []],
        ["disqualified", tally.disqualified || []],
        ["pending", tally.pending || []],
        ["never_registered", tally.never_registered || []],
      ];
      const chips = classes.map(([k, arr]) => {
        const label = k === "never_registered" ? t("never-registered") : t(k);
        return `<button class="tiny ghost" data-on-click="_srcTrailToggleClass(${id},'${k}')">${ooLabelHtml(esc(label), fmtNum(arr.length, 0))}</button>`;
      }).join(" ");
      html += `<div style="margin-top:8px">${chips}</div>`;
      html += `<div id="src-trail-cls-${id}" class="muted" style="display:none;margin:4px 0;font-size:.85em"></div>`;
      const c = tally.counts || {};
      html += `<div class="muted" style="font-size:.82em;margin-top:4px">`
        + `filtered (excluded from the funnel, not guilt either way): `
        + `commerce ${c.filtered_commerce || 0} · social ${c.filtered_social || 0} · infrastructure ${c.filtered_infrastructure || 0}</div>`;
      html += `<div class="muted" style="font-size:.82em;margin-top:2px">${ooSaidHtml(tally, "caveat")}</div>`;
      return html;
    }
    // One compact line: each distinct server IP with its country and article count, first and
    // last capture on hover; the articles with no IP are counted, never guessed. The caveat is
    // the short visible half; the server's method is the hover (invariant #17).
    function srcIpsHtml(d, t, tf) {
      const ips = (d && d.ips) || [];
      const un = (d && d.unavailable) || {};
      const shown = ips.map((x) => {
        const when = tf("first seen {a}, last seen {b}", {a: ooIsoDate(x.first_seen || "?"), b: ooIsoDate(x.last_seen || "?")});
        // the code visible, the country's name in the hover (Q302), through the one helper
        const where = x.country ? " " + ooCountryCell(x.country) : "";
        return `<span title="${esc(when)}"><code>${esc(x.ip)}</code>${where} ×${esc(String(x.articles))}</span>`;
      }).join(" · ");
      const gaps = [];
      if (un.tor_or_proxy) gaps.push(tf("{n} via Tor or a proxy (no IP by design)", {n: un.tor_or_proxy}));
      if (un.not_captured) gaps.push(tf("{n} not captured", {n: un.not_captured}));
      return `<div style="margin-top:8px">`
        + ooLabelHtml(`<strong title="${esc(String(d.method || ""))}">${esc(tf("Server IPs ({n})", {n: ips.length}))}</strong>`,
          (shown || `<span class="muted">—</span>`) + (gaps.length ? ` <span class="muted">· ${esc(gaps.join(" · "))}</span>` : ""))
        + `</div><div class="card-caveat" style="font-size:.82em">${esc(t("The server that answered (or, for a newsletter, the sending server in its mail headers): often a CDN or mail service, not where the publisher is. Several IPs over time is normal."))}`
        // CC BY 4.0 asks for the credit wherever a looked-up country is shown
        + (ips.some((x) => x.country) && d.attribution ? ` <span class="muted">${esc(String(d.attribution))}</span>` : "")
        + `</div>`;
    }
    function _srcTrailToggleClass(id, cls) {
      const host = $("src-trail-cls-" + id); if (!host) return;
      const arr = (_srcTrailData[id] && _srcTrailData[id][cls]) || [];
      host.style.display = "";
      // Held (row 367): it sits inside the held trail panel, where the walker does not go, so its hover is keyed here.
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      ooLiveHtml(host, () => arr.length
        ? arr.map(d => {
            const jump = `<a href="#" data-on-click="srcJumpToDomain(${esc(JSON.stringify(d.domain))});return false">${esc(d.domain)}</a>`;
            // "the sources' sources" grammar: also link to THIS source's own
            // citing articles for that domain, not just the domain's own row.
            const ids = d.sample_article_ids || [];
            const artsLink = ids.length
              ? ` <a href="#" data-on-click="openAnalysisForIds(${esc(JSON.stringify(ids))}, ${esc(JSON.stringify(d.domain))});return false" title="${esc(t("Open the articles that cite this domain"))}">↗</a>`
              : "";
            return jump + artsLink;
          }).join(", ")
        : `<span class="muted">—</span>`);
    }
    // Jump to a cited domain's OWN management row (the drill's "linking to that
    // source's own management row" -- the pending/qualified/disqualified classes'
    // domains ARE sources; never_registered domains simply won't match anything).
    function srcJumpToDomain(domain) {
      $("src-search").value = domain;
      applySrcFilters();
    }

    // Check one option in a multi-select checklist by value (used by tag pills + the
    // coverage→sources jump). If the facets list hasn't loaded the value yet, no-op.
    function srcMselCheck(id, value) {
      const det = $(id); if (!det) return false;
      // The country picker is compared through the key (the facet and the coverage rollup may speak
      // different forms); every other picker compares the value as it is.
      const same = id === "src-msel-country" ? (c) => ooCountryKey(c.value) === ooCountryKey(value) : (c) => c.value === value;
      const cb = [...det.querySelectorAll(".msel-list input")].find(same);
      if (cb) { cb.checked = true; updateMselSummary(id); return true; }
      return false;
    }
    function srcFilterTag(tag) { srcMselCheck("src-msel-tag", tag); applySrcFilters(); }

    // Jump from the Database coverage view to the matching sources.
    function openSourcesForKeyword(code, tag) {
      clearSrcFilters();
      showTab("sources");
      // Facets fill on tab open; wait a tick so the checkboxes exist, then check them.
      loadSrcFacets().then(() => {
        if (code && code !== "(none)") srcMselCheck("src-msel-country", code);
        if (tag) srcMselCheck("src-msel-tag", tag);
        applySrcFilters();
      });
    }

    // The sources table's priority select and enabled box (bindings carry data only).
    function updateSourcePriority(id, v) { return updateSource(id, {priority: Number(v)}); }
    function updateSourceEnabled(id, on) { return updateSource(id, {enabled: !!on}); }
    async function updateSource(id, body) {
      try { await api("/api/sources/" + id, {method: "PUT", body: JSON.stringify(body)});
        toast("Source updated."); }
      catch (e) { toast(_failMsg("Update failed: {error}", e), "err"); loadManagedSources(); }
    }

    // The app's own shelf for one country's tracked laws (law.<jurisdiction>.local): its articles are copies of laws read elsewhere.
    function _isLawLane(s) { return /^law\..+\.local$/.test(s.domain || ""); }
    async function deleteSource(id, name, lawLane) {
      const lt = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      const back = lawLane ? "\n\n" + lt("These are copies of laws. A law you still follow or collect puts its copy back when it is read again: stop following or collecting it first if you want the copy gone.") : "";
      if (!confirm(`Delete source "${name}"? This also removes its stored articles.${back}`)) return;
      try { await api("/api/sources/" + id + "?confirm=true", {method: "DELETE"});
        toast("Source deleted."); loadManagedSources(); loadSources(); loadDbStats(); }
      catch (e) {
        // R826 stage 4b: the two segment answers, in the UI's words (x12), never the server's English.
        const code = e && e.detail && e.detail.code;
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((x, v) => String(x).replace(/\{(\w+)\}/g, (m, k) => (v && k in v ? v[k] : m)));
        if (code === "segment_unavailable") {
          toast(tf("Not deleted: segment {n} is unavailable. Nothing was changed.", {n: e.detail.seg_no}), "err");
        } else if (code === "deletion_pending") {
          toast(e.detail.seg_no != null
            ? tf("Deletion pending: segment {n} unavailable.", {n: e.detail.seg_no})
            : tf("Deletion pending: it finishes when every segment can be read.", {}), "err");
          loadManagedSources();
        } else toast(_failMsg("Delete failed: {error}", e), "err");
      }
    }

    // R856 (2): set the prompt aside. The server refuses a deletion this copy finishes by itself (409 not_dismissable).
    async function dismissDeletion(id) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x);
      try { await api("/api/sources/" + id + "/deletion/dismiss", {method: "POST"});
        toast(t("Dismissed. The source is shown as partly deleted.")); loadManagedSources(); }
      catch (e) {
        const code = e && e.detail && e.detail.code;
        toast(code === "not_dismissable" ? t("Nothing to dismiss: no deletion of this source waits for you.")
          : _failMsg("Dismiss failed: {error}", e), "err");
        loadManagedSources();
      }
    }

    // Row 1029: the one-time notice of the source values the old-store repair cleared, and the Settings line that keeps the
    // list reachable after it. Counts only come from the server; the list itself is the CSV download.
    async function floorClearedCheck() {
      let d;
      try { d = await api("/api/system/floor-cleared"); } catch (e) { return; }  // a locked or older server: nothing to say
      if (!d || !d.present) return;
      const line = $("floor-cleared-line");
      if (line) line.hidden = false;
      const dlg = $("floor-cleared");
      if (d.dismissed || !dlg || typeof dlg.showModal !== "function") return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) =>
        String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      ooLive($("floor-cleared-counts"), () =>
        tf(t("{r} rating(s) of 5 cleared; {c} country value(s) “us” cleared or replaced."), {r: d.reliability || 0, c: d.country || 0}));
      dlg.showModal();
    }

    async function floorClearedDismiss() {
      try {
        await api("/api/system/floor-cleared/dismiss", {method: "POST"});
        const dlg = $("floor-cleared");
        if (dlg && dlg.close) dlg.close();
      } catch (e) { toast(_failMsg("Could not save: {error}", e), "err"); }
    }

    // Row 1487: the one-time notice of settings an earlier version's import may have brought in from a backup. The server names
    // areas only; nothing is changed here or there.
    let _adoptedPrompts = false;  // the notice on screen also lists AI extractors (row 1512)
    let _adoptedSettingsFiles = [];  // the settings files the notice on screen is about: "Got it" answers for those only
    async function adoptedSettingsCheck() {
      let d;
      try { d = await api("/api/system/adopted-settings"); } catch (e) { return; }  // a locked or older server: nothing to say
      const areas = (d && Array.isArray(d.areas)) ? d.areas : [];
      const dlg = $("adopted-settings");
      const prompts = (d && Array.isArray(d.prompts)) ? d.prompts : [];
      if (!(areas.length || prompts.length) || !dlg || typeof dlg.showModal !== "function") return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const say = {
        network: () => t("Network fetch mode"),
        discovery: () => t("External topic discovery"),
        anchoring: () => t("OpenTimestamps anchoring"),
        custody: () => t("Chain of custody"),
        collection: () => t("Automatic collection"),
        ai: () => t("AI"),
        preferences: () => t("Preferences"),
      };
      _adoptedSettingsFiles = d.files;
      _adoptedPrompts = prompts.length > 0;
      for (const [id, shown] of [["adopted-settings-p", areas.length], ["adopted-settings-list", areas.length],
        ["adopted-prompts-p", prompts.length], ["adopted-prompts-list", prompts.length]]) $(id).hidden = !shown;
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => String(s).replace("{n}", () => v.n));
      ooLiveHtml($("adopted-prompts-list"), () => prompts.map((p) => `<li><bdi>${esc(p)}</bdi></li>`).join("")
        + (d.prompts_more ? `<li>${esc(tf("and {n} more", {n: fmtNum(d.prompts_more, 0)}))}</li>` : ""));
      ooLiveHtml($("adopted-settings-list"), () =>
        areas.filter((a) => Object.hasOwn(say, a)).map((a) => `<li>${esc(say[a]())}</li>`).join(""));
      dlg.showModal();
    }

    async function adoptedSettingsDismiss() {
      try {
        await api("/api/system/adopted-settings/dismiss", {method: "POST", body: JSON.stringify({files: _adoptedSettingsFiles, prompts: _adoptedPrompts})});
        const dlg = $("adopted-settings");
        if (dlg && dlg.close) dlg.close();
      } catch (e) { toast(_failMsg("Could not save: {error}", e), "err"); }
    }

    async function importSources() {
      // Its own tf: there is no global one, and a bare call threw after the rows were stored, so a good import read as failed.
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) =>
        String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      const f = $("imp-file").files[0];
      if (!f) { toast("Choose a CSV file first.", "err"); return; }
      $("imp-result").textContent = "Importing…";
      try {
        const fd = new FormData(); fd.append("file", f);
        const res = await fetch("/api/catalog/import", {method: "POST", body: fd});
        const d = await res.json();
        if (!res.ok) throw new Error(d.detail || res.statusText);
        const errs = (d.parse_errors || []).concat(d.errors || []);
        const unread = (d.unreadable_country && d.unreadable_country.count > 0) ? d.unreadable_country.count : 0;
        $("imp-result").innerHTML =
          `<span class="pill ok">imported</span> created ${d.created}, updated ${d.updated}, ` +
          `skipped ${d.skipped}.` +
          (errs.length ? ` <span class="muted">First issues: ${errs.slice(0,5).map(esc).join("; ")}</span>` : "") +
          // Countries that are not a code or a name are kept as typed and never overwrite a stored country: say so.
          (unread ? ` <span class="muted imp-unread"></span>` : "");
        // Held (row 367): this sentence follows a language switch; the rest of the line is the walker's.
        if (unread) ooLive($("imp-result").querySelector(".imp-unread"), () =>
          tf("{n} country value(s) in the sheet are not a country code or name: kept as typed, and a country already stored is never overwritten.", {n: unread}));
        toast(`Import: +${d.created} new, ${d.updated} updated.`);
        loadManagedSources(); loadSources(); loadDbStats(); loadCoverage();
      } catch (e) { $("imp-result").textContent = ""; toast(_failMsg("Import failed: {error}", e), "err"); }
    }

    // `skipped_offline` is the pipeline saying the kill switch refused the feed (invariant #14e's corollary): the
    // callers below say it in words, so it is never printed as a count beside the real outcomes.
    // `stopped_unwalked` is the pipeline saying a Stop ended the walk of the feed's entries (R327): the rest were
    // never asked for, so they are not an outcome either (R320/R337). It leaves the list and is said in words
    // after the counts (R353 = B); the long form rides on the hover (`tallyHover`). The returned line is PLAIN
    // text: a caller writing it into innerHTML escapes it there.
    // The outcome keys get words in the reader's language (R665): a CLOSED map of the pipeline's own
    // keys (IngestResult + entries/not_modified/errors). A key outside it (a newer server, the
    // per-reason `ff:` breakdown) is shown as sent, never mapped onto the nearest known word.
    function tally(t) {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) =>
        String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      const words = {
        entries: "entries in the feed",
        stored: "new articles stored",
        duplicate: "already stored",
        not_modified: "feed unchanged since the last check",
        blocked_robots: "refused by the site's robots.txt",
        robots_unavailable: "robots.txt could not be read",
        fetch_failed: "could not be downloaded",
        crawl_delay_deferred: "left for later (the site asked to wait)",
        extract_failed: "no readable text",
        non_article: "not an article (menu, index or notice page)",
        errors: "could not be saved",
        off_site_entries: "entries on another site, skipped",
        feed_not_read: "answered but not read by the app (unreadable, or past its own time, memory or size limit)",
      };
      const label = (k) => Object.prototype.hasOwnProperty.call(words, k) ? tr(words[k]) : k;
      const counts = Object.entries(t || {})
        .filter(([k,v]) => v > 0 && k !== "skipped_offline" && k !== "stopped_unwalked" && k !== "fetch_mode_changed")
        .map(([k,v]) => `${label(k)}: ${v}`).join(", ");
      const cut = (t && t.stopped_unwalked) || 0;
      if (!(cut > 0)) return counts || tr("nothing new");
      if (t.fetch_mode_changed) {   // the fetch mode, not the Stop button (row 1349)
        const said = tf("{n} not fetched (the fetch mode changed or could not be read)", {n: cut});
        return counts ? counts + " · " + said : said;
      }
      return counts
        ? tf("{counts} · {n} entries not asked for (you stopped collection)", {counts, n: cut})
        : tf("{n} entries not asked for (you stopped collection)", {n: cut});
    }
    function tallyHover(t) {
      const tr = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (t && t.stopped_unwalked > 0 && t.fetch_mode_changed) return ooFetchModeStopText();
      return (t && t.stopped_unwalked > 0)
        ? tr("Stop was pressed while this feed was being read: the remaining entries were never requested, and they are not failures. The feed is read again on the next collection pass.")
        : "";
    }

    // One feed's result line, in the words of the moment; it also writes the line's hover (the line is held and marked).
    function _srcFeedResultLine(el, tl) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      el.title = tallyHover(tl);
      return t("Feed result —") + " " + tally(tl);
    }
    // The batch's result line, the same way.
    function _srcBatchResultLine(el, r, allOff, off) {
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
        String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      el.title = allOff ? "" : tallyHover(r.aggregate);
      const changed = !!(r.aggregate && r.aggregate.fetch_mode_changed);
      return allOff ? (changed ? ooFetchModeStopText() : _srcAirplaneNothing())
        : tf("Done: {fetched} of {requested} fetched", {fetched: r.ingested - off, requested: r.requested}) + (off ? ` · ${changed ? tf("{n} not fetched (the fetch mode changed or could not be read)", {n: off}) : tf("{n} not fetched (airplane mode)", {n: off})}` : "") + ` · ${tally(r.aggregate)}`;
    }
    // A refusal by airplane mode, in the words of the moment (a held line calls it again at each draw).
    function _srcAirplaneNothing() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      return t("Airplane mode is on: nothing was fetched. Click the plane in the top bar to go online, then try again.");
    }
    async function ingestSource() {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const id = $("ing-source").value;
      if (!id) { toast("No RSS source selected.", "err"); return; }
      $("ingest-result").textContent = "Fetching feed… (rate-limited, may take a moment)";
      $("ingest-result").title = "";   // a Stop hover from the last run never explains this one
      try {
        const r = await api(`/api/sources/${id}/ingest`, {method: "POST"});
        if (r.tally && r.tally.skipped_offline) {   // refused by airplane mode: a clean zero would read as "the feed is quiet"
          const why = r.tally.fetch_mode_changed ? ooFetchModeStopText : _srcAirplaneNothing;
          ooLive($("ingest-result"), why); toast(why(), "warn"); return;
        }
        // Held (row 367) as HTML, so the line is marked: the walker then leaves its hover to the render, and both follow
        // a language switch (an unmarked line's title is the walker's, which puts back the first one it saw).
        const res = $("ingest-result");
        ooLiveHtml(res, () => esc(_srcFeedResultLine(res, r.tally)));
        toast("Ingest complete."); doSearch({refresh: true});
      } catch (e) { $("ingest-result").textContent = ""; toast(_failMsg("Ingest failed: {error}", e), "err"); }
    }

    async function ingestUrl(btn) {
      // Fields from the panel the pressed button sits in, not the first element of the page with
      // the id (audit A-004).
      const panel = btn && btn.closest ? btn.closest("section") : null;
      const urlBox = panel && panel.querySelector("#ing-url");
      const srcBox = panel && panel.querySelector("#ing-source");
      if (!urlBox || !srcBox) return;
      const url = urlBox.value.trim();
      const id = srcBox.value;
      if (!url) { toast("Enter a URL.", "err"); return; }
      if (!id) { toast("Select a source to attribute it to.", "err"); return; }
      $("ingest-result").textContent = "Fetching…";
      $("ingest-result").title = "";   // the line is shared with ingestSource: never keep its Stop hover
      try {
        const r = await api("/api/ingest", {method: "POST",
          body: JSON.stringify({source_id: Number(id), url})});
        $("ingest-result").innerHTML = `Result: <span class="pill ${r.result==='stored'?'ok':'warn'}">${esc(r.result)}</span>` +
          (r.detail ? ` — ${esc(ooFetchModeWords(r.detail))}` : "");
        if (r.result === "stored") { urlBox.value = ""; doSearch({refresh: true}); }
      } catch (e) { $("ingest-result").textContent = ""; toast(_failMsg("Ingest failed: {error}", e), "err"); }
    }

    // -- Batch ingest picker ------------------------------------------------ //
    // THE FILTERS RUN ON THE SERVER (2026-09-09). They used to run in the browser
    // over `GET /api/sources/?limit=1000`, whose ceiling IS 1000 — against 3,618
    // catalogue rows on the live fixture. So 2,618 sources were unreachable through
    // this picker, and narrowing the filters until nothing was left printed "No
    // sources match these filters.", a claim about the CATALOGUE made from one page
    // of it. The route has carried whole-catalogue filters all along ("filtering
    // happens in SQL BEFORE pagination, so a filter spans the whole catalogue, not
    // just the first page" — its own docstring); the picker simply never used them.
    //
    // The page is still bounded (the route's own ceiling), so the bound is now SAID:
    // a full page discloses that more may exist and that refining reaches it,
    // instead of the reader inferring a complete list from a silent one.
    const _BI_PAGE = 1000;
    const BI = { sources: [], selected: new Set(), capped: false, failed: false, types: null };

    // The `Type` box is a SUBSTRING match ("stock" finds stock_exchange), which the
    // server's `types=` cannot express — it matches exactly. Rather than silently
    // changing what that box means, the substring is resolved against the catalogue's
    // OWN list of types (the facets endpoint the Sources section already reads) and
    // the resolved exact values are what gets sent. A substring matching no type at
    // all is then a true empty answer about the whole catalogue, not about one page.
    async function _biTypes() {
      if (BI.types) return BI.types;
      try {
        const f = await api("/api/sources/facets");
        BI.types = ((f && f.types) || []).map(x => String(x.key || ""));
      } catch (_e) { BI.types = []; }
      return BI.types;
    }

    async function _biQuery() {
      const p = new URLSearchParams();
      const q = ($("bi-search").value || "").trim();
      const lang = ($("bi-lang").value || "").trim();
      const country = ($("bi-country").value || "").trim();
      const type = ($("bi-type").value || "").trim().toLowerCase();
      const en = $("bi-enabled").value;
      if (q) p.set("q", q);
      if (lang) p.set("languages", lang.toLowerCase());
      if (country) p.set("countries", country.toLowerCase());
      if (en === "1") p.set("enabled", "true");
      if (en === "0") p.set("enabled", "false");
      p.set("limit", String(_BI_PAGE));
      if (type) {
        const matched = (await _biTypes()).filter(k => k.toLowerCase().includes(type));
        if (!matched.length) return null;      // no such type in the catalogue at all
        p.set("types", matched.join(","));
      }
      return p.toString();
    }

    let _biTimer = null;
    function reloadBatchPicker() {
      clearTimeout(_biTimer);
      _biTimer = setTimeout(() => loadBatchPicker(false), 250);
    }

    async function loadBatchPicker(reset) {
      if (reset !== false) BI.selected = new Set();
      const qs = await _biQuery();
      if (qs === null) { BI.sources = []; BI.capped = false; BI.failed = false; renderBatchPicker(); return; }
      try {
        BI.sources = await api("/api/sources/?" + qs);
        BI.failed = false;
      } catch (e) { BI.sources = []; BI.failed = true; }
      // A full page means the ceiling may have cut the answer short. Reported, never
      // absorbed: an unsaid bound reads as a complete list.
      BI.capped = !BI.failed && BI.sources.length >= _BI_PAGE;
      renderBatchPicker();
    }

    // The server has already applied every filter; this stays as the ONE accessor so
    // renderBatchPicker/batchSelectAll keep reading the same set.
    function _biFiltered() { return BI.sources; }

    function renderBatchPicker() {
      const list = $("bi-list"); if (!list) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const rows = _biFiltered();
      if (!rows.length) {
        // A FAILED read and an EMPTY answer are different facts and must not print
        // as one: the catch used to fall through to "No sources match these
        // filters.", which reports the catalogue as searched when nothing was read.
        const failed = BI.failed;
        ooLiveHtml(list, () => `<div class="muted">${esc(failed
          ? t("Could not load the source catalogue.")
          : t("No sources match these filters."))}</div>`);
      }
      else {
        list.innerHTML = rows.map(s => {
          const feed = !!s.rss_url;
          const meta = [s.language ? ooLangName(s.language) : null,
                        s.country ? ooRegionName(s.country) : null,
                        s.source_type].filter(Boolean).map(esc).join(" · ");
          return `<label class="bi-row${feed ? "" : " bi-nofeed"}" title="${feed ? esc(s.rss_url) : "no RSS feed — cannot batch-fetch"}">
            <input type="checkbox" ${feed ? "" : "disabled"} ${BI.selected.has(s.id) ? "checked" : ""}
              data-on-change="batchToggle(${s.id}, this.checked)">
            <span class="bi-name"${ooSourceName(s).qid ? ` title="${esc(ooSourceName(s).qid)}"` : ""}>${esc(ooSourceName(s).label)}</span>
            <span class="bi-meta muted">${meta}${feed ? "" : " · no feed"}${s.enabled ? "" : " · disabled"}</span></label>`;
        }).join("");
      }
      const ingestable = rows.filter(s => s.rss_url).length;
      $("bi-count").textContent = `${BI.selected.size} selected · ${ingestable} feed-bearing of ${rows.length} shown`;
      // The bound, said out loud when it is actually in play.
      const cap = $("bi-capped");
      if (cap) {
        const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
          String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
        const n = rows.length;
        if (BI.capped) {
          ooLive(cap, () => tf("Showing the first {n} matching sources. Refine the filters to reach the rest of the catalogue.", {n}));
        } else { ooLive(cap, null); cap.textContent = ""; }
        cap.hidden = !BI.capped;
      }
    }

    function batchToggle(id, on) { on ? BI.selected.add(id) : BI.selected.delete(id); renderBatchPicker(); }

    function batchSelectAll(on) {
      const rows = _biFiltered().filter(s => s.rss_url);
      if (on) rows.forEach(s => BI.selected.add(s.id));
      else rows.forEach(s => BI.selected.delete(s.id));
      renderBatchPicker();
    }

    // Row 322: a batch result's status in words (src/api/ingestion.py: ok | not_found | no_feed | error). A status this build
    // has no word for is shown as sent, so a newer server is never mislabelled.
    function batchIngestStatusWords(st, t) {
      if (st === "not_found") return t("Source not found");
      if (st === "no_feed") return t("No feed to fetch");
      if (st === "error") return t("Fetch failed");
      return String(st == null ? "" : st);
    }

    async function ingestBatch(btn) {
      const ids = [...BI.selected];
      if (!ids.length) { toast("Select at least one source with a feed.", "err"); return; }
      btn.disabled = true;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s2) => s2);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s2, v) =>
        String(s2).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? v[k] : m));
      const st = $("bi-status");
      st.title = "";
      ooLive(st, () => tf("Fetching feeds: {n}… (polite and rate-limited; this may take a while)", {n: ids.length}));
      $("bi-results").innerHTML = "";
      try {
        const r = await api("/api/sources/ingest-batch", {method: "POST", body: JSON.stringify({source_ids: ids})});
        // A feed the kill switch refused still counts in `ingested` (it ran through the pipeline) with an all-zero
        // tally; `skipped_offline` is what says it was not fetched (invariant #14e's corollary).
        const off = (r.aggregate && r.aggregate.skipped_offline) || 0;
        const allOff = off > 0 && off >= r.ingested;
        // Held (row 367), the line, its hover and the table: all follow a language switch, drawn from this answer. The
        // line is held as HTML so it is marked and its hover is the render's, not the walker's.
        ooLiveHtml(st, () => esc(_srcBatchResultLine(st, r, allOff, off)));
        ooLiveHtml($("bi-results"), () => `<table class="bi-res"><tr><th>${esc(t("Source"))}</th><th>${esc(t("Result"))}</th></tr>` +
          r.results.map(x => { const hov = (x.status === "ok" && x.tally && !x.tally.skipped_offline) ? tallyHover(x.tally) : "";
            return `<tr><td>${esc(x.source || ("#" + x.source_id))}</td>` +
            `<td${hov ? ` title="${esc(hov)}"` : ""}>${x.status === "ok"
              ? ((x.tally && x.tally.skipped_offline) ? `<span class="pill warn">${esc(x.tally.fetch_mode_changed ? t("Not fetched (the fetch mode changed or could not be read)") : t("Not fetched (airplane mode)"))}</span>` : esc(tally(x.tally)))
              : `<span class="pill warn">${esc(batchIngestStatusWords(x.status, t))}</span>${x.detail ? " " + ooLabelHtml(esc(t("Error")), `<code dir="ltr">${esc(x.detail)}</code>`) : ""}`}</td></tr>`; }).join("") +
          `</table>`);
        if (allOff) { toast(r.aggregate.fetch_mode_changed ? ooFetchModeStopText() : _srcAirplaneNothing(), "warn"); return; }
        toast("Batch ingest complete."); doSearch({refresh: true});
      } catch (e) { st.textContent = ""; toast(_failMsg("Batch ingest failed: {error}", e), "err"); }
      finally { btn.disabled = false; }
    }

    // -- Scheduler ---------------------------------------------------------- //
    // Q1020 = a: the Mode select is retired. An install migrated from one is told what
    // changed (the server's own sentence, keyed x12) until the operator dismisses it.
    function renderRetiredMode(c) {
      const box = $("sch-retired"), txt = $("sch-retired-text");
      if (!box || !txt) return;
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const lines = (c && c.retired) || [];
      box.hidden = !lines.length;
      ooLive(txt, () => lines.map((s) => t(s)).join(" "));   // held (row 367): the server's sentences follow a switch
    }
    async function dismissRetiredMode(btn) {
      btn.disabled = true;
      try {
        renderRetiredMode(await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({retired_mode: ""})}));
      } catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
      finally { btn.disabled = false; }
    }

    // Row 94 (field test 2026-11-14): a save that replaced an unreadable settings value
    // leaves a notice (the server's repair_notice). It is drawn here from field NAMES, never
    // from server prose, so every word is a locale key x12; the six switch labels match the
    // server's _ONLINE_OFF_ON_REPLACE. Plain and short: one line per kind of change.
    const _REPAIR_OFF_LABELS = {
      continuous: "Continuous collection",
      auto_track_signals: "Hazard feeds on every pass",
      auto_track_law: "Watched laws on every pass",
      auto_import_calendars: "Calendar feeds on every pass",
      crawl_supplement: "Crawl supplement",
      auto_refresh_stat_subscriptions: "Subscribed statistics on every pass",
    };
    function settingsRepairLines(n) {
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v[k] == null ? m : String(v[k]))));
      const reset = (n && n.reset) || [], off = (n && n.written_off) || [];
      if (!reset.length && !off.length) return [];
      const lines = [t("Your collection settings could not be read, so your last save rebuilt them.")];
      const named = ["wiki_lane_editions", "wiki_lane_budget_gb"];
      if (reset.indexOf("wiki_lane_editions") >= 0) lines.push(t("Wikipedia editions: back to the default (all of them)."));
      if (reset.indexOf("wiki_lane_budget_gb") >= 0) lines.push(t("Wikipedia storage budget: back to the default."));
      const offNames = off.filter((k) => _REPAIR_OFF_LABELS[k]).map((k) => t(_REPAIR_OFF_LABELS[k]));
      if (offNames.length) lines.push(tf("Turned off, so the repair started nothing online: {list}.", {list: offNames.join(", ")}));
      if (off.indexOf("wiki_lane_state") >= 0) lines.push(t("The Wikipedia lane was paused. Check its editions and budget before you resume it."));
      const others = reset.filter((k) => named.indexOf(k) < 0 && off.indexOf(k) < 0).length;
      if (others) lines.push(tf("{n} other settings are back at their defaults.", {n: others}));
      return lines;
    }
    // The notice the panel last drew: a Dismiss clears THAT one only (the server compares
    // its `at`), so a stale panel can never clear a newer repair nobody has read.
    let _repairShownAt = "";
    function renderSettingsRepair(c) {
      const box = $("sch-repaired"), txt = $("sch-repaired-text");
      if (!box || !txt) return;
      const lines = settingsRepairLines(c && c.repair_notice);
      _repairShownAt = lines.length ? String(c.repair_notice.at || "") : "";
      box.hidden = !lines.length;
      txt.textContent = lines.join(" ");
    }
    // Once per repair, per device, wherever the operator is: a clickable toast that opens the
    // panel holding the full notice. The panel line stays until Dismiss; the toast does not
    // repeat for the same repair. Storage can be unavailable: then it shows each boot, which
    // errs toward telling.
    function noteSettingsRepair(c) {
      const n = c && c.repair_notice;
      if (!settingsRepairLines(n).length) return;
      const key = "oo.settingsRepairSeen", at = String(n.at || "?");
      try { if (localStorage.getItem(key) === at) return; localStorage.setItem(key, at); } catch (_e) {}
      const t = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      toast(t("Your collection settings were rebuilt and some went back to their defaults. Click to see what changed."), "warn",
        () => { showTab("settings"); _openAdvanced("collect"); });
    }
    async function dismissSettingsRepair(btn) {
      btn.disabled = true;
      try {
        renderSettingsRepair(await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({repair_notice: {at: _repairShownAt}})}));
      } catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
      finally { btn.disabled = false; }
    }

    // Timezone-proof: the backend reports UTC; the browser knows the operator's
    // zone. Show a relative time ("in ~N min") and keep the exact local moment
    // in the tooltip (maintainer ruling 2026-06-10: no naked zone-less clock).
    // FUTURE times only (row 478): a past moment goes through fmtAgo below. Each phrase is ONE keyed frame.
    function fmtRelative(iso, asGiven) {
      const t = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => v[k]));
      // Row 496: a server-written zone-less time is UTC (ooServerTime); asGiven keeps a provider's own string as is.
      const d = (!asGiven && typeof ooServerTime === "function") ? ooServerTime(iso) : new Date(iso); if (isNaN(d)) return "";
      const mins = Math.round((d.getTime() - Date.now()) / 60000);
      if (mins <= 0) return t("any moment now", {});
      if (mins < 60) return t("in ~{n} min", { n: mins });
      const h = Math.floor(mins / 60), m = mins % 60;
      return m ? t("in ~{h} h {m} min", { h: h, m: m }) : t("in ~{h} h", { h: h });
    }
    // Honest PAST relative time ("2 h ago") -- fmtRelative above is future-oriented
    // ("in ~X min") and reads wrong applied to a past timestamp.
    function fmtAgo(iso, asGiven) {
      const t = (window.OOI18N && OOI18N.tf) ? OOI18N.tf : ((s, v) => s.replace(/\{(\w+)\}/g, (m, k) => v[k]));
      // Row 496: a server-written zone-less time is UTC (ooServerTime); asGiven keeps a provider's own string as is.
      const d = (!asGiven && typeof ooServerTime === "function") ? ooServerTime(iso) : new Date(iso); if (isNaN(d)) return "";
      const mins = Math.max(0, Math.round((Date.now() - d.getTime()) / 60000));
      if (mins < 1) return t("just now", {});
      if (mins < 60) return t("{n} min ago", { n: mins });
      const h = Math.floor(mins / 60);
      if (h < 24) return t("{n} h ago", { n: h });
      return t("{n} d ago", { n: Math.floor(h / 24) });
    }
    function fmtLocal(iso) {
      return fmtDateTime(iso);   // app language + full month (not the browser locale)
    }
    function renderSchedStatus(st) {
      if (typeof st.online === "boolean") _paintNetwork(st.online);  // repaint NOW, not at the next poll
      setBackgroundActivity(st.active ? "Collecting…" : null);
      const pill = st.running
        ? (st.active ? '<span class="pill ok">running — scrape in progress</span>'
                     : '<span class="pill ok">running</span>')
        : '<span class="pill">stopped</span>';
      const next = st.next_run
        ? ` · <span title="${esc(fmtLocal(st.next_run))}">next ${esc(fmtRelative(st.next_run))}</span>`
        : "";
      $("sched-status").innerHTML = pill + next;
      const r = st.last_result;
      $("sched-last").innerHTML = st.last_error
        ? `<span class="pill err">last run failed</span> ${esc(st.last_error)}`
        : (r ? `Last run: <strong>${r.articles_stored}</strong> stored` +
               (r.pages_fetched ? `, ${r.pages_fetched} pages fetched` : "") +
               `, ${r.sources_processed} source(s), ${esc(String(r.duration_s))}s ` +
               `<span class="muted">at ${esc(fmtLocal(r.finished_at || ""))}</span>`
             : '<span class="muted">No run yet.</span>');
      renderMachineFloor(st.machine_floor);
    }

    // S1.3 (2026-09-02 ruling 1): the memory-floor caveat, VISIBLE by default
    // beside the collection state — never behind a toggle, and never a hard
    // block. The FRAME is a keyed template (so it translates x12) and the
    // NUMBERS are interpolated data: a sentence with the numbers welded in
    // could never be keyed at all.
    function renderMachineFloor(mf) {
      const el = $("sched-floor");
      if (!el) return;
      const T = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s => s);
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_, k) => v[k]));
      // Absent (an older server) or above the floor -> say nothing. A caveat
      // about a machine we did not measure would be a fabricated warning.
      if (!mf || !mf.declines) { el.hidden = true; el.textContent = ""; return; }
      const avail = (mf.available_mb == null) ? "?" : Math.round(mf.available_mb);
      const total = (mf.total_mb == null) ? "?" : Math.round(mf.total_mb);
      el.textContent =
        TF("Limited memory: {available} MB free of {total} MB.", {available: avail, total: total})
        + " "
        + T("Whole-corpus background scans (source qualification) are paused, and "
            + "the collection fan-out is capped. On a large corpus that can mean "
            + "qualification never runs here — that is the cost of the setting, not "
            + "a failure. Set OO_ALLOW_BIG_SCANS=1 to run them anyway.");
      el.hidden = false;
    }

    // Collection-speed slider stops (kbps = kilobits/s, the consumer "download
    // speed" unit). The last stop is "Maximum" (governor mode = maximum).
    const SCHED_SPEED_STOPS = [100, 250, 500, 1000, 2500, 5000, "max"];
    function schedSpeedLabel() {
      const T = (window.OOI18N && OOI18N.t) ? OOI18N.t : (s => s);
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v2) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v2[k]));
      const sl = $("sch-speed"); if (!sl) return;
      const v = SCHED_SPEED_STOPS[Number(sl.value)];
      const el = $("sch-speed-val");
      // The UNIT rides inside the frame, not welded to the number. `v + " kbps"` is
      // untranslatable by construction and neither i18n gate can see it: the shapes
      // that catch a bare literal all require it to sit in a t() call or an attribute.
      // Measured consequence: ru.json renders the static placeholder "500 kbps" as
      // "500 кбит/с", so the field a reader sees before the slider moves disagreed
      // with the one it shows after -- same number, two unit systems, one panel.
      if (el) el.textContent = (v === "max") ? T("Maximum") : TF("{n} kbps", {n: v});
    }
    // Live "Now: X kbps" readout — polls the activity endpoint ONLY while the
    // Collect settings panel is visible (self-stops when it isn't).
    let _schedRateTimer = null;
    async function _pollSchedRate() {
      const TF = (window.OOI18N && OOI18N.tf)
        ? OOI18N.tf : ((tpl, v) => tpl.replace(/\{(\w+)\}/g, (_m, k) => v[k]));
      const el = $("sch-speed-now"), view = $("set-collect");
      if (!el || !view || view.style.display === "none") { stopSchedRatePoll(); return; }
      let a; try { a = await api("/api/scheduler/activity"); } catch { return; }
      const r = a && a.download_rate_kbps, cp = a && a.collect_perf;
      if (r == null || !a.active) { el.textContent = ""; return; }
      let txt = TF("Now: {n} kbps", {n: r});
      if (cp && cp.active_workers != null) txt += " · " + TF("{n} workers", {n: cp.active_workers});
      el.textContent = txt;
    }
    // Field diagnostics 2026-09-11 (A4, same defect one file over): this was a
    // setInterval firing an ASYNC _pollSchedRate every 3 s without awaiting it, so a
    // slow server stacked the calls -- and it polls /api/scheduler/activity, the very
    // endpoint that carried 160 of the 187 recorded stalls at status 500. At a 3 s
    // interval against a 30 s pool timeout that is ten concurrent requests for one
    // number. Rewritten as the self-scheduling awaited chain the rest of the app uses
    // (_adaptivePoll, _ensureVitalsPoll), so 3 s is the GAP between polls, not the rate
    // they are issued at, and a generation token retires a chain a restart superseded.
    let _schedRateGen = 0;
    function startSchedRatePoll() {
      stopSchedRatePoll();
      const gen = ++_schedRateGen;
      const tick = async () => {
        if (gen !== _schedRateGen) return;
        if (!document.hidden) {
          try { await _pollSchedRate(); } catch (_e) { /* transient -- keep polling */ }
        }
        if (gen !== _schedRateGen) return;
        _schedRateTimer = setTimeout(tick, 3000);
      };
      tick();
    }
    function stopSchedRatePoll() {
      _schedRateGen++;                                 // retires any in-flight chain
      if (_schedRateTimer) { clearTimeout(_schedRateTimer); _schedRateTimer = null; }
    }

    function applySchedConfig(c) {
      $("sch-interval").value = c.interval_minutes;
      // Row 1312: passes run back to back while collection is continuous (the default), so the minutes between them mean
      // nothing then: the field is there only when the saved settings turned that off.
      $("sch-interval-row").hidden = c.continuous !== false;
      if ($("sch-market-rules")) $("sch-market-rules").checked = !!c.auto_run_market_rules;
      if ($("sch-stat-refresh")) $("sch-stat-refresh").checked = !!c.auto_refresh_stat_subscriptions;
      if ($("sch-auto-calendars")) $("sch-auto-calendars").checked = !!c.auto_import_calendars;
      if ($("sch-auto-law")) $("sch-auto-law").checked = !!c.auto_track_law;
      if ($("sch-auto-signals")) $("sch-auto-signals").checked = !!c.auto_track_signals;
      renderRetiredMode(c);
      renderSettingsRepair(c);
      $("sch-depth").value = c.crawl_max_depth;
      $("sch-pages").value = c.crawl_max_pages;
      $("sch-langs").value = (c.select_languages || []).join(", ");
      $("sch-types").value = (c.select_source_types || []).join(", ");
      $("sch-tags").value = (c.select_tags || []).join(", ");
      if ($("sch-export-dir")) $("sch-export-dir").value = c.export_dir || "";
      // Collection speed: map the stored rate mode/target onto the slider stops.
      if ($("sch-speed")) {
        let idx = 2; // 500 kbps default
        if (c.collect_rate_mode === "maximum") {
          idx = SCHED_SPEED_STOPS.length - 1;
        } else {
          const t = Number(c.collect_target_kbps) || 500;
          idx = SCHED_SPEED_STOPS.findIndex(v => v !== "max" && v >= t);
          if (idx < 0) idx = SCHED_SPEED_STOPS.length - 2;  // largest numeric stop
        }
        $("sch-speed").value = idx;
        schedSpeedLabel();
      }
    }

    const _csv = id => $(id).value.split(",").map(x => x.trim()).filter(Boolean);

    // -- Top-bar collection-speed knob (maintainer ruling 2026-07-23) ------- //
    // One click toggles the bandwidth governor between "maximum" (ramp to the
    // worker ceiling; contention back-off + per-host politeness untouched) and
    // the considerate 500 kbit/s "target". PUT /api/scheduler/config is a
    // loopback settings write with no egress side effect (verified S4.7), so
    // no consent popup; the governor reads the mode at the next pass.
    let _rateMode = null;
    function _paintRateMode(mode) {
      const btn = $("rate-toggle");
      if (!btn) return;
      _rateMode = mode;
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const max = mode === "maximum";
      btn.classList.toggle("rate-max", max);
      const needle = document.getElementById("rate-needle");
      if (needle) needle.setAttribute("transform", max ? "rotate(48 12 15.5)" : "rotate(-48 12 15.5)");
      btn.title = max
        ? t9("Collection speed: Maximum — uses your connection fully (politeness per host unchanged). Click for the considerate 500 kbit/s target.")
        : t9("Collection speed: 500 kbit/s target — deliberately gentle. Click for Maximum (full speed).");
      btn.setAttribute("aria-pressed", max ? "true" : "false");
    }
    // The knob carries `data-i18n-dyn`, so the walker never retranslates its hover: after
    // one click the title held the language of that click through every later switch
    // (2026-09-27 re-walk T-1). It is repainted from the state it holds by app-boot.js's
    // `oo:langchange` listener, and once more when the locale is in, because the boot
    // paint can land before the locale file and would otherwise stay English.
    async function loadRateMode() {
      try {
        const c = await api("/api/scheduler/config");
        _paintRateMode(c.collect_rate_mode || "maximum");
        // The boot read every install makes: where a settings repair is first told (row 94).
        if (window.OOI18N && OOI18N.ready && OOI18N.ready.then) {
          OOI18N.ready.then(() => noteSettingsRepair(c)).catch(() => noteSettingsRepair(c));
        } else noteSettingsRepair(c);
        if (window.OOI18N && OOI18N.ready && OOI18N.ready.then) {
          OOI18N.ready.then(() => { if (_rateMode) _paintRateMode(_rateMode); }).catch(() => {});
        }
      } catch (_e) { /* chrome stays at the default paint; Settings still works */ }
    }
    async function toggleRateMode() {
      const next = _rateMode === "maximum" ? "target" : "maximum";
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const c = await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({collect_rate_mode: next})});
        _paintRateMode((c && c.collect_rate_mode) || next);
        noteSettingsRepair(c);   // this save may be the one that repaired the settings
        // Keep the Settings → Collect speed slider in sync if that panel is live.
        try { if ($("sch-speed") && c) applySchedConfig(c); } catch (_e) {}
        toast(next === "maximum"
          ? t9("Collection speed set to Maximum — applies from the next pass.")
          : t9("Collection speed set to the 500 kbit/s target — applies from the next pass."));
      } catch (e) { toast(_failMsg("Could not change the collection speed: {error}", e), "err"); }
    }


    // -- Top-bar Wikipedia-stream toggle (Q702's NOTE, ruled 2026-09-15) ---- //
    //
    // THE NOTE IS THE RULING. Q702's answer label said "a dedicated Wikipedia
    // toggle, default off"; the note attached to it says "make it default on, and
    // add a toggle on the taskbar -like the AI toggle, with a nice and consistent
    // animation- , to allow users to stop / start / halt / resume wikipedia
    // streaming". Where the two disagree the note wins (the beta pathway's working
    // mode states this explicitly), so: DEFAULT ON, four verbs, top bar.
    //
    // WHAT "LIKE THE AI TOGGLE" MAPS ONTO, stated because the brief says this
    // slice may not decide it and the maintainer may move it. The only AI element
    // in the top bar is `#llm`, which is a STATUS PILL and not a toggle — it has no
    // click behaviour to mirror. The controls that ARE top-bar toggles are
    // `#net-toggle` (airplane mode) and `#rate-toggle` (collection speed), and they
    // share one grammar: an icon button of constant footprint (invariant #3) whose
    // GLYPH never changes and whose FILL/accent carries the state (invariant #14 —
    // never an action glyph), with the action named in a translated hover. This
    // follows that grammar, and the "consistent animation" is the same accent
    // transition `.rate-max` uses, plus a slow pulse while the stream is live.
    //
    // THREE STATES, FOUR VERBS. The backend stores `wiki_lane_state` ∈ {running,
    // halted, stopped}; start and resume both ARRIVE at running and differ only in
    // what the lane can promise about continuity (see the field's own comment in
    // src/scheduler/settings.py). A click cycles running -> halted -> running;
    // the full stop is Shift+click (index.html's onclick), because an accidental
    // click on a top-bar icon should never be the thing that ends a multi-day
    // stream. There is no hover menu: the hover NAMES the gesture while a stop
    // would change anything, since a gesture nothing on screen mentions is one an
    // operator cannot find (delegated click-through, row P).
    let _wikiLaneState = null;
    let _wikiLaneActive = false;
    // WHY the lane is not collecting, as the status reported it: `reason` is a token
    // (airplane-mode, not-started, transport-waiting) and `waitingOn` the stream's
    // latest failure, verbatim, while it waits (S04-08's S5, Q1014). Kept beside the
    // state rather than passed through every repaint, so a language switch or a click
    // repaints with the last reason the backend actually gave.
    let _wikiLaneWhy = {reason: null, waitingOn: null};
    let _wikiLaneTimer = 0;

    //: The three states the backend can store (src/scheduler/settings.py's
    //: WIKI_LANE_STATES). Named here rather than derived by elimination, because an
    //: else-branch cannot tell "stopped" from "a state this build does not know" and
    //: would draw the second as the first -- a control quietly claiming the lane is
    //: off when it is something else. tests/test_wiki_toggle_ui.py pins the two lists
    //: against each other so they cannot drift apart in silence.
    const WIKI_LANE_STATES = ["running", "halted", "stopped"];

    // CHOSEN is not CONNECTED, and the toggle says which (the operator could not tell a
    // stream that was arriving from one that was only switched on -- both drew a filled
    // W). HELD = the stream is chosen and nothing is connected, because airplane mode
    // holds it or it has not started in this session; a click on a held stream STARTS it
    // rather than pausing something that is not running. A stream that is connecting but
    // failing is WAITING (``transport-waiting``) and keeps Pause.
    function _wikiLaneHeld(state, active, why) {
      const r = (why && why.reason) || null;
      return state === "running" && active !== true && r !== "transport-waiting";
    }
    // The ONE word for what the lane is doing, used by the hover and by Settings. The pip
    // in the corner of the toggle draws the same five values by SHAPE, never by colour alone.
    function _wikiLaneShape(state, active, why) {
      if (state === "halted") return "paused";
      if (state === "stopped") return "stopped";
      if (_wikiLaneHeld(state, active, why)) return "held";
      if (why && why.reason === "transport-waiting") return "waiting";
      return "live";
    }
    // R772(a): why a held stream is held, and what a click would start it over, both from the status (never a proxy address).
    function _wikiLaneHoldLines(held) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!held) return null;
      const why = held.by === "protected"
        ? t9("Held: protected mode was switched on after this stream started over a direct connection. It does not reconnect on its own.")
        : held.by === "unprotected"
        ? t9("Held: protected mode was switched off after this stream started through your proxy. It does not reconnect on its own.")
        : held.by === "proxy"
        ? t9("Held: the proxy was changed after this stream started through another proxy. It does not reconnect on its own.")
        : t9("Held: the safety settings could not be read while this stream ran. It does not reconnect on its own.");
      const over = held.transport === "proxy" ? t9("A click starts it again through your proxy.")
        : held.transport === "direct" ? t9("A click starts it again over the direct connection.")
        : t9("The safety settings cannot be read now, so a click cannot start it.");
      return {why: why, over: over};
    }
    function _wikiLaneHeading(state, active, why) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (state === "halted") return t9("Wikipedia stream: paused");
      if (state === "stopped") return t9("Wikipedia stream: stopped");
      return _wikiLaneHeld(state, active, why)
        ? t9("Wikipedia stream: chosen, not connected")
        : t9("Wikipedia stream: running");
    }
    // The page walk is a SEPARATE switch (Settings → Wikipedia) that runs only while the
    // stream runs; a stream toggle that says nothing about it left an operator unable to
    // tell whether the multi-day run they wanted was on. ``walk`` is {enabled, state}.
    function _wikiWalkLine(walk) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!walk) return "";
      if (!walk.enabled) return t9("Page walk: off. Its switch is in Settings → Wikipedia.");
      const words = (typeof _LIVING_WALK_STATE !== "undefined") ? _LIVING_WALK_STATE : {};
      // The walker reads its switch once per window, so for a moment after the box is
      // ticked it still reports "off": that is "not started", as Living sources reads it
      // (src/api/living.py's _state_since_switch), never "Off" beside a ticked box. No
      // runner at all is "not running now". A state this build does not know is shown
      // as the raw key, never relabelled as a real one (the same refusal as the toggle's).
      const key = (!walk.state || walk.state === "off")
        ? (walk.state === "off" ? "not_started" : "not_running") : walk.state;
      return t9("Page walk: {state}").replace("{state}", () => words[key] ? t9(words[key]) : String(key));
    }
    function _paintWikiLane(state, active) {
      const btn = $("wiki-toggle");
      if (!btn) return;
      if (WIKI_LANE_STATES.indexOf(state) === -1) {
        // REFUSE rather than guess. The button keeps whatever it last showed, which
        // is the most recent thing we actually knew, and the console says why. Drawing
        // an unknown state as "stopped" would be the one failure direction this
        // control must not have: telling an operator the lane is off when it is not.
        try { console.warn("wiki lane: unknown state", state, "- the toggle was left as it was"); } catch (_e) {}
        return;
      }
      _wikiLaneState = state;
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const running = state === "running";
      const halted = state === "halted";
      // ``active`` is whether a collector is ACTING on the choice, which on this
      // build is never, because no scheduler job constructs a stream yet. Kept
      // separate from ``state`` so the hover can say "chosen" where it cannot
      // honestly say "happening" -- the alternative is a top-bar control telling an
      // operator that every edit is arriving while nothing is connected.
      _wikiLaneActive = active === true;
      // FILL = state, one constant glyph (invariant #14's grammar).
      const mark = document.getElementById("wiki-mark");
      if (mark) mark.setAttribute("fill", running ? "currentColor" : "none");
      // The BREATHING accent means "something is happening right now", so it is
      // gated on ``active`` and not on the choice. The FILL still carries the
      // chosen state, which is what invariant #14's grammar is about.
      btn.classList.toggle("wiki-live", running && _wikiLaneActive);
      btn.classList.toggle("wiki-chosen", running && !_wikiLaneActive);
      btn.classList.toggle("wiki-halted", halted);
      // A CONTROL THAT RENDERS CLAIMS ITS CAPABILITY. Every state names the action
      // the click performs AND what the lane is doing, so the button is never a
      // promise the app will refuse on click.
      const why = _wikiLaneWhy || {};
      // A stream whose connections keep failing is WAITING, and the hover names on
      // what: the failure verbatim (an error message, not translated prose) inside a
      // translated sentence that says it retries and never goes direct.
      const holdLines = _wikiLaneHoldLines(why.held);
      const detail = holdLines ? holdLines.why + " " + holdLines.over
        : (running && why.reason === "transport-waiting")
        ? t9("Waiting for a connection: {why}. It retries on its own and never falls back to a direct connection.")
            .replace("{why}", () => why.waitingOn || t9("no reason was reported"))
        : (running && !_wikiLaneActive)
        ? (why.reason === "airplane-mode"
            ? t9("Chosen; airplane mode is holding it until you go online.")
            : t9("Chosen, but no stream is running in this session."))
        : running
        ? t9("Every edit in the editions you chose arrives as it happens.")
        : halted
          ? t9("The connection is closed and your place is kept; Resume continues from where it stopped.")
          : t9("Nothing is connected. Starting again may leave a gap, which this lane records rather than hides.");
      const heading = _wikiLaneHeading(state, _wikiLaneActive, why);
      const held = _wikiLaneHeld(state, _wikiLaneActive, why);
      // What a click DOES: a held stream is started, a live or waiting one is paused.
      const action = holdLines ? t9("Start the Wikipedia stream")
                   : (running && !held) ? t9("Pause the Wikipedia stream")
                             : halted ? t9("Resume the Wikipedia stream")
                                      : t9("Start the Wikipedia stream");
      btn.setAttribute("data-wiki", _wikiLaneShape(state, _wikiLaneActive, why));
      // The hover carries the CAVEAT (invariant #17's bubble reads the live title),
      // including what the lane contacts — a hover is a consent surface, so it
      // names the hosts rather than only the state.
      // Named only where Shift+click does something: a stopped lane has nothing to stop.
      const stopHint = (running || halted) ? t9("Shift+click stops the stream completely.") + "\n" : "";
      const walkLine = _wikiWalkLine(why.walk);
      btn.title = heading + " — " + detail + "\n" + (walkLine ? walkLine + "\n" : "")
        + action + "\n" + stopHint
        + t9("This lane contacts stream.wikimedia.org, each edition's Action API, and wikimedia.org for daily pageviews.");
      btn.setAttribute("aria-label", action);
      // HOME SAYS SO TOO. After a crash or an update the app starts offline and a chosen run
      // waits for the one click on the airplane button; the top-bar hover alone left that to
      // be discovered. Shown only while the run is chosen AND airplane mode is what holds it.
      const wait = $("home-wiki-wait");
      if (wait) {
        const show = running && held && why.reason === "airplane-mode";
        wait.hidden = !show;
        wait.textContent = show
          ? t9("The Wikipedia run is waiting: the app starts offline after a restart. Click the airplane button to go online and resume it.")
          : "";
      }
      // Pressed = the stream is running (live or waiting). A held stream is NOT pressed, and
      // its label says Start, so a screen reader hears an unpressed button that starts it.
      btn.setAttribute("aria-pressed", (running && !held) ? "true" : "false");
    }

    // The walk's switch and, while a runner exists, what it is doing (the status's own
    // ``service.walk``); null when the status carries no lane block at all.
    function _wikiWalkOf(lane) {
      if (!lane || typeof lane.walk_enabled === "undefined") return null;
      const w = (lane.service && lane.service.walk) || null;
      return {enabled: !!lane.walk_enabled, state: (w && w.state) || null};
    }

    // A start or a stop takes a moment to show in the status: read it now and again
    // shortly after, so the toggle shows what the server then reports.
    function _wikiLaneRefreshSoon() {
      loadWikiLane();
      setTimeout(loadWikiLane, 2500);
    }

    async function loadWikiLane() {
      try {
        // The STATUS, not the config: the config holds the operator's choice and the
        // status holds the choice AND whether anything is acting on it. Reading only
        // the first is what would let this button claim a stream that is not running.
        const st = await api("/api/scheduler/status");
        const lane = (st && st.wiki_lane) || {};
        // AIRPLANE MODE WINS over a stream still listed as live: a stopping stream stays
        // registered until its blocking read returns (up to a minute), and the socket guard
        // already refuses everything, so "live" under airplane mode would be a claim the app
        // does not have. The server's own ``online`` (the kill switch) decides.
        const offline = !!st && st.online === false;
        // R772(a): a stream HELD by a transport change stays held whatever airplane mode says (going online does not lift it),
        // so its reason wins, and the click resumes it over the transport the status names.
        _wikiLaneWhy = {reason: lane.reason === "transport-held" ? "transport-held"
                          : (offline && (lane.state || "running") === "running")
                          ? "airplane-mode" : (lane.reason || null),
                        waitingOn: lane.waiting_on || null, walk: _wikiWalkOf(lane),
                        held: lane.held_by ? {by: lane.held_by, transport: lane.resume_transport || "settings",
                                              token: lane.resume_token || ""} : null};
        // A WAITING stream is registered but delivers nothing, so it is not drawn
        // as live: the breathing accent means "happening now".
        _paintWikiLane(lane.state || "running",
                       !offline && lane.active === true && lane.reason !== "transport-waiting");
        _scheduleWikiLaneRefresh();
      } catch (_e) {
        // The chrome keeps the boot paint. NOT a silent "stopped": claiming the
        // lane is off when we simply could not ask would be a fabricated state on
        // the one control whose whole job is to tell the truth about egress.
      }
    }

    // While the lane is chosen RUNNING, re-read its status once a minute (only while
    // the page is visible), so a wait that starts after the page loaded -- a proxy
    // that stops answering -- reaches the hover. Loopback only, and no timer at all
    // while the lane is paused or stopped.
    function _scheduleWikiLaneRefresh() {
      if (_wikiLaneState === "running") {
        if (!_wikiLaneTimer) {
          _wikiLaneTimer = setInterval(() => { if (!document.hidden) loadWikiLane(); }, 60000);
        }
      } else if (_wikiLaneTimer) {
        clearInterval(_wikiLaneTimer);
        _wikiLaneTimer = 0;
      }
    }

    // The Wikipedia lane button: Shift-click stops the lane, a plain click toggles it.
    function wikiLaneClick(ev) { if (ev && ev.shiftKey) stopWikiLane(); else toggleWikiLane(); }
    async function toggleWikiLane() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // Resolve the truth before acting rather than trusting the paint: a click
      // that lands before the first config read would otherwise act on a guess.
      if (_wikiLaneState === null) { await loadWikiLane(); }
      const from = _wikiLaneState || "running";
      // A stream that is CHOSEN but not connected (airplane mode holds it, or it has not
      // started in this session) is STARTED by a click, not paused: pausing something
      // that is not running looked like "nothing happens".
      const held = _wikiLaneHeld(from, _wikiLaneActive, _wikiLaneWhy);
      // R772(a): a stream held by a transport change is started again only here, over the transport the hover named. Shift+click
      // still stops it (wikiLaneClick); a halted held stream is resumed the same way.
      if (_wikiLaneWhy && _wikiLaneWhy.held) { await resumeHeldWikiLane(); return; }
      const next = (from === "running" && !held) ? "halted" : "running";
      if (next === "running") {
        // GOING TO RUNNING IS AN EGRESS. Invariant #14: every offline -> online
        // transition passes the ONE consent popup, and this is one, because the
        // stream opens a connection to stream.wikimedia.org the moment it starts.
        // The airplane check is the gate; the settings write below is loopback.
        // `enabling` makes the popup list this lane as it WILL be once the operator
        // agrees, not under "Switched off right now" (delegated click-through, row P).
        const why = from === "halted" ? t9("Resume the Wikipedia stream")
                                      : t9("Start the Wikipedia stream");
        if (!await ensureOnline(why, {enabling: "wikipedia"})) return;
      }
      try {
        const c = await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({wiki_lane_state: next})});
        const now = (c && c.wiki_lane_state) || next;
        _paintWikiLane(now, _wikiLaneActive);
        // The reason the last paint carried belongs to the old state: read the status
        // BEFORE the toast, which names what the status then says. "running" said at once
        // for a stream that had not connected (or could not start) claimed a state the
        // app did not have; a start that is still connecting reads "chosen, not connected".
        await loadWikiLane();
        toast(_wikiLaneHeading(_wikiLaneState || now, _wikiLaneActive, _wikiLaneWhy));
        // A start needs a moment to connect: read again, so the toggle shows what the
        // server then reports rather than the moment before it connected.
        if (now === "running") setTimeout(loadWikiLane, 2500);
      } catch (e) {
        toast(_failMsg("Update failed: {error}", e), "err");
      }
    }

    async function resumeHeldWikiLane() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const held = _wikiLaneWhy && _wikiLaneWhy.held;
      const lines = _wikiLaneHoldLines(held);
      if (!lines) return;
      if (held.transport === "settings") { toast(lines.why + " " + lines.over, "warn"); return; }
      // The reason and the transport the click starts it over, said BEFORE it: the stream does not go on over a transport the
      // operator was not shown. The server refuses (409) when the transport changed after this was drawn.
      if (!confirm(lines.why + "\n\n" + lines.over + "\n\n" + t9("Start the Wikipedia stream again?"))) return;
      if (!await ensureOnline(t9("Start the Wikipedia stream"), {enabling: "wikipedia"})) return;
      try {
        await api("/api/scheduler/wiki-lane/resume",
          {method: "POST", body: JSON.stringify({transport: held.token || ""})});
        await loadWikiLane();
        toast(_wikiLaneHeading(_wikiLaneState || "running", _wikiLaneActive, _wikiLaneWhy));
        setTimeout(loadWikiLane, 2500);
      } catch (e) {
        toast(_failMsg("Update failed: {error}", e), "err");
        loadWikiLane();
      }
    }

    async function stopWikiLane() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const c = await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({wiki_lane_state: "stopped"})});
        const now = (c && c.wiki_lane_state) || "stopped";
        _paintWikiLane(now, _wikiLaneActive);
        toast(now === "stopped" ? t9("Wikipedia stream: stopped")
              : now === "halted" ? t9("Wikipedia stream: paused")
                                 : t9("Wikipedia stream: running"));
        loadWikiLane();
      } catch (e) {
        toast(_failMsg("Update failed: {error}", e), "err");
      }
    }

    // ----------------------------------------------------------------- //
    // Q725's first-run wizard: which editions, and how much disk.
    //
    // NOT A CONSENT SURFACE. Every call it makes is loopback -- it reads and writes
    // three settings. Going online is the ONE popup's job (invariant #14) and the
    // lane starts there, so this screen is deliberately never ``ensureOnline``-gated:
    // gating it would teach an operator that choosing a setting costs them a network
    // decision, which is exactly backwards.
    //
    // THE DEFAULTS ARE THE RULED ONES AND THE SCREEN SAYS SO: all twelve editions
    // (Q725 = a) and 150 GB total (Q707 = a set 20; R53 raised it, still lowerable, published). An operator who reads the
    // three disclosures and presses "Use these settings" unchanged has still been
    // through the wizard, and the stored ``wiki_lane_wizard_done`` records that --
    // which is a different fact from "the values differ from the defaults", and the
    // two would be indistinguishable if it were inferred.
    // ----------------------------------------------------------------- //
    let _wizEditions = [];        // [{code, name, autonym}] for the twelve, in app order
    let _wizChosen = new Set();

    // The file's own idiom, and app-core.js records why it is written this way:
    // OOI18N is dereferenced off ``window`` rather than relied on as a bare global,
    // which a browser happens to provide and a module scope does not.
    function _wizTf(template, vars) {
      const i18n = (typeof window !== "undefined" && window.OOI18N) || null;
      const F = (i18n && i18n.tf)
        ? i18n.tf
        : ((s2, v) => s2.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m)));
      return F(template, vars || {});
    }

    function _wizShare() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const gb = Math.max(0, parseInt(($("wiki-wizard-budget") || {}).value, 10) || 0);
      const n = _wizChosen.size;
      const countEl = $("wiki-wizard-count");
      if (countEl) countEl.textContent = _wizTf("{n} of {total} editions",
        {n: n, total: _wizEditions.length});
      const el = $("wiki-wizard-share");
      if (!el) return;
      if (!n || !gb) {
        // An ABSENCE with a reason, not a "0 GB each": a share of nothing divided
        // between nothing is not a measurement.
        el.textContent = t9("Pick at least one edition and a budget to see the share.");
        return;
      }
      // Shown to ONE decimal (two below 0.1) so a twelve-way split of a small budget
      // stays a real number the operator can read. Written by fmtNum, the app's ruled
      // number formatter: a decimal POINT in every locale, as every size and every other
      // figure in the app now reads (units/precision ruling). The earlier
      // toLocaleString() took the BROWSER's locale, which the app's language switcher
      // never changes, so the same line read "1.7" or "1,7" by browser, not by language.
      const share = gb / n;
      const digits = share < 0.1 ? 2 : 1;
      el.textContent = _wizTf(
        "About {share} GB for each of {n} editions — the total divided by the editions you follow.",
        {share: fmtNum(share, digits), n: n});
    }

    function _wizSelectAll(on) {
      _wizChosen = on ? new Set(_wizEditions.map((l) => l.code)) : new Set();
      _wizRender();
    }

    function _wizRender() {
      const host = $("wiki-wizard-editions");
      if (!host) return;
      host.innerHTML = "";
      _wizEditions.forEach((lang) => {
        const label = document.createElement("label");
        label.style.cssText = "display:flex;align-items:center;gap:6px;cursor:pointer";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = lang.code;
        box.style.width = "auto";
        box.checked = _wizChosen.has(lang.code);
        box.addEventListener("change", () => {
          if (box.checked) _wizChosen.add(lang.code); else _wizChosen.delete(lang.code);
          _wizShare();
        });
        const text = document.createElement("span");
        // THE NATIVE NAME LEADS (invariant #15's rule, applied here too): the autonym
        // is the identifier a speaker recognises; the English name and the code are
        // the disambiguators beside it.
        text.textContent = (lang.autonym || lang.name || lang.code) + " (" + lang.code + ")";
        if (lang.name && lang.name !== lang.autonym) text.title = lang.name;
        label.appendChild(box);
        label.appendChild(text);
        host.appendChild(label);
      });
      _wizShare();
    }

    // Q1001: the hosts come from the ONE table, never from a literal in the markup.
    // A second copy in index.html would be a second thing to keep in step with
    // docs/SECURITY.md -- and the copy nobody updates is the one an operator reads
    // before deciding. Renders the lane's own row, in the table's own order.
    function _wizPaintHosts() {
      const el = $("wiki-wizard-hosts");
      if (!el) return;
      let hosts = [];
      try {
        const rows = (typeof OO_NET_LANES !== "undefined" && OO_NET_LANES)
          || window.OO_NET_LANES || [];
        (Array.isArray(rows) ? rows : []).forEach((row) => {
          if (row && row.id === "wikipedia" && Array.isArray(row.hosts)) hosts = row.hosts;
        });
      } catch (_e) { hosts = []; }
      // An ABSENCE with a reason rather than a blank line: an operator reading a
      // disclosure is entitled to know when it could not be filled in.
      // Each host sits in a left-to-right ISOLATE (U+2066 … U+2069), exactly as the
      // consent bubble writes the same table (_laneHostTitle, app-core.js): in the Arabic
      // dialog the bidi algorithm moved the "*." of "*.wikipedia.org" to the far end of
      // the line (2026-09-27 re-walk P-3, U-5). The list still flows in the page's order.
      el.textContent = hosts.length
        ? hosts.map((h) => "⁦" + h + "⁩").join(" · ")
        : ((window.OOI18N && OOI18N.t) ? OOI18N.t : ((x) => x))("The host list could not be read.");
    }

    // Is this wizard open, or still to open for the fresh-corpus hand-off (/?wikiwizard=1)?
    // The one-time guide asks before it opens (checkEmptyCorpus) and waits for this one to
    // close: both first-run dialogs sat behind their own fetch, so whichever answered first
    // ended up underneath the other (2026-09-26 click-through U8). One at a time, this first.
    let _wizShown = false;
    function wikiWizardPending() {
      const dlg = $("wiki-wizard");
      if (!dlg) return false;
      if (dlg.open) return true;
      try { return !_wizShown && new URLSearchParams(location.search).get("wikiwizard") === "1"; }
      catch (_e) { return false; }
    }

    async function openWikiWizard() {
      const dlg = $("wiki-wizard");
      if (!dlg) return;
      _wizPaintHosts();
      try {
        const langs = await api("/api/wiki/languages");
        const all = (langs && langs.languages) || [];
        const cfg = await api("/api/scheduler/config");
        const chosen = (cfg && cfg.wiki_lane_editions) || [];
        // The twelve the LANE can follow are the app's own locales, which is the set
        // the stored default names. Filtering the curated list against it keeps this
        // picker honest about what the lane actually supports -- offering an edition
        // the lane will not follow would be a control that does nothing.
        const supported = new Set(chosen.length ? chosen : []);
        const defaults = ["en","fr","de","es","pt","ru","ar","zh","ja","hi","bn","id"];
        defaults.forEach((c) => supported.add(c));
        _wizEditions = all.filter((l) => supported.has(l.code));
        _wizChosen = new Set(chosen.length ? chosen : defaults);
        const budget = $("wiki-wizard-budget");
        if (budget) budget.value = (cfg && cfg.wiki_lane_budget_gb) || 150;
        _wizRender();
      } catch (e) {
        // The dialog still opens with the ruled defaults rather than not at all: a
        // first-run screen that refuses to appear because a read failed leaves the
        // operator with no way to answer the question at all.
        toast(_failMsg("Update failed: {error}", e), "err");
      }
      _wizShown = true;
      try { dlg.showModal(); } catch (_e) { dlg.setAttribute("open", "open"); }
    }

    async function saveWikiWizard() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const budget = parseInt(($("wiki-wizard-budget") || {}).value, 10);
      if (!_wizChosen.size) {
        // REFUSED, not silently defaulted. A lane following no editions would report
        // itself as running while following nothing; the top-bar control already says
        // "off" honestly and is where that belongs.
        toast(t9("Pick at least one edition — a lane with none follows nothing."), "err");
        return;
      }
      try {
        await api("/api/scheduler/config", {method: "PUT", body: JSON.stringify({
          wiki_lane_editions: _wizEditions.map((l) => l.code).filter((c) => _wizChosen.has(c)),
          wiki_lane_budget_gb: budget,
          wiki_lane_wizard_done: true,
        })});
        const dlg = $("wiki-wizard");
        if (dlg) { try { dlg.close(); } catch (_e) { dlg.removeAttribute("open"); } }
        toast(t9("Saved. The stream starts when you go online."));
        loadWikiLane();
        loadWikiLaneSummary();
      } catch (e) {
        toast(_failMsg("Update failed: {error}", e), "err");
      }
    }

    async function loadWikiLaneSummary() {
      const el = $("wiki-lane-summary");
      if (!el) return;
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const st = await api("/api/scheduler/status");
        const lane = (st && st.wiki_lane) || {};
        const n = (lane.editions || []).length;
        const bits = [_wizTf("{n} editions · {gb} GB budget", {n: n, gb: lane.budget_gb})];
        const b = lane.budget || {};
        if (b.measured && typeof b.disk_bytes === "number") {
          bits.push(_wizTf("holding {used}", {used: humanBytes(b.disk_bytes)}));
        } else {
          // ABSENT with a reason, never "0 bytes": a lane that has never run holds
          // no bytes, and a zero here would read as one that ran and stored nothing.
          bits.push(t9("not yet measured — this lane has not run"));
        }
        if (!lane.wizard_done) bits.push(t9("using the defaults"));
        // WHAT THE STREAM AND THE WALK ARE DOING, in words, beside the budget: the two
        // switches are different controls (the top-bar W and the box below) and the
        // operator could not see either one's state from here.
        const why = {reason: lane.reason || null, walk: _wikiWalkOf(lane)};
        const known = WIKI_LANE_STATES.indexOf(lane.state || "running") !== -1;
        if (known) bits.unshift(_wikiLaneHeading(lane.state || "running", lane.active === true, why));
        if (known && lane.reason === "transport-waiting") {
          bits.splice(1, 0, t9("Waiting for a connection: {why}. It retries on its own and never falls back to a direct connection.")
            .replace("{why}", () => lane.waiting_on || t9("no reason was reported")));
        }
        const wl = _wikiWalkLine(why.walk);
        if (wl) bits.splice(known ? (lane.reason === "transport-waiting" ? 2 : 1) : 0, 0, wl);
        el.textContent = bits.join(" · ");
        // The walk's switch mirrors the STORED setting, never the box's last click: a
        // save that failed must not leave a ticked box over a walk that is off.
        const walk = $("wiki-walk-enabled");
        if (walk) walk.checked = !!lane.walk_enabled;
        const warm = $("wiki-warm-enabled");
        if (warm) warm.checked = !!lane.warm_enabled;
      } catch (_e) {
        el.textContent = t9("The lane's settings could not be read.");
      }
    }

    // Q701 = c's walk switch (Settings → Wikipedia). Saved the moment it changes: the
    // walker re-reads it every window, so nothing restarts. No consent popup of its own --
    // the walk runs only while the lane runs, and the lane is only ever online through
    // the one popup (invariant #14); the visible text beside the box is the disclosure.
    async function saveWikiWalk(on) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const cfg = await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({wiki_walk_enabled: !!on})});
        const stored = !!(cfg && cfg.wiki_walk_enabled);
        const box = $("wiki-walk-enabled");
        if (box) box.checked = stored;
        if (typeof livingRefreshIfShown === "function") livingRefreshIfShown();
        // The top-bar toggle's hover and the summary above both name the walk's state:
        // repaint them from the status now, not at the next minute's poll.
        loadWikiLane();
        loadWikiLaneSummary();
        toast(stored ? t9("The walk is on. It starts with the live stream, when you are online.")
                     : t9("The walk is off. Pages it already listed are kept."));
      } catch (e) {
        const box = $("wiki-walk-enabled");
        if (box) box.checked = !on;
        toast(_failMsg("Update failed: {error}", e), "err");
      }
    }

    // WARM's switch, beside the walk's and saved the same way: WARM re-reads it every
    // window, and it runs only while the lane runs, so it needs no consent popup of its own.
    async function saveWikiWarm(on) {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const cfg = await api("/api/scheduler/config",
          {method: "PUT", body: JSON.stringify({wiki_warm_enabled: !!on})});
        const stored = !!(cfg && cfg.wiki_warm_enabled);
        const box = $("wiki-warm-enabled");
        if (box) box.checked = stored;
        if (typeof livingRefreshIfShown === "function") livingRefreshIfShown();
        loadWikiLaneSummary();
        toast(stored ? t9("Fetching other changed pages is on. It starts with the live stream, when you are online.")
                     : t9("Fetching other changed pages is off. Texts already fetched are kept."));
      } catch (e) {
        const box = $("wiki-warm-enabled");
        if (box) box.checked = !on;
        toast(_failMsg("Update failed: {error}", e), "err");
      }
    }

    async function loadScheduler() {
      try { const s = await api("/api/scheduler/status"); renderSchedStatus(s); _paintCollectToggle(!!(s && s.running)); }
      catch (e) { $("sched-status").textContent = _failMsg("Scheduler status unavailable: {error}", e); }
      try { applySchedConfig(await api("/api/scheduler/config")); }
      catch (e) { /* config panel stays at defaults */ }
      previewTargets();
      loadBatchPicker();
      startSchedRatePoll();
    }

    // The single primary Collection control: on/off. The schedule / mode / manual /
    // batch knobs are demoted to the "Advanced (legacy)" sections — collection is
    // continuous & automatic; this just switches it on or off.
    function _paintCollectToggle(running) {
      const btn = $("collect-toggle");
      if (!btn) return;
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      btn.textContent = running ? t9("Collection is ON — click to turn off")
                                : t9("Collection is OFF — click to turn on");
      btn.setAttribute("aria-pressed", running ? "true" : "false");
      // The state this label was painted FROM, so the `oo:langchange` listener
      // (app-boot.js) can repaint it without asking the scheduler. The label is t()'d
      // text, and the DOM walker records first sight as "the English", so a label
      // painted in French stayed French after every later switch (re-walk T-3). Set
      // only here: the static markup's aria-pressed="false" is not a reading.
      btn.setAttribute("data-collect-state", running ? "on" : "off");
    }
    async function collectToggle() {
      // A button that says "ON, click to turn off" turns off, without asking first: the question could wait behind other requests (row 1337).
      const btn = $("collect-toggle");
      let running = !!btn && btn.getAttribute("data-collect-state") === "on";
      if (!running) try { running = !!(await api("/api/scheduler/status")).running; } catch (e) {}
      if (running) { await schedulerStop(); } else { await schedulerStart(); }
      loadScheduler();
    }

    // The targets line is ONE keyed sentence with the pill and the bold figure dropped in
    // by marker, so each locale orders it itself. It was English literals welded to the
    // numbers, in every language, and it renders whenever the panel opens -- not only on
    // "Preview targets" (2026-09-27 re-walk O-2, S-4). The last payload is kept so a
    // language switch redraws it without asking the server again (app-boot.js).
    let _schedTargetsLast = null;
    function _renderSchedTargets() {
      const el = $("sched-targets"), d = _schedTargetsLast;
      if (!el || !d) return;
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      const tf = (window.OOI18N && OOI18N.tf) ? OOI18N.tf
        : ((s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m));
      const n = Number(d.matched) || 0;
      const pill = `<span class="pill ${n ? "ok" : "warn"}">${esc(n === 1
        ? tf("{n} source targeted", {n: fmtNum(n, 0)}) : tf("{n} sources targeted", {n: fmtNum(n, 0)}))}</span>`;
      const head = esc(tf("{targeted} of {total} enabled · this run will process up to {n}",
        {targeted: "\u0001", total: fmtNum(Number(d.total_enabled) || 0, 0), n: "\u0002"}))
        .replace("\u0001", () => pill)
        .replace("\u0002", () => `<strong>${esc(fmtNum(Number(d.will_process_this_run) || 0, 0))}</strong>`);
      // The "?" bucket is the server's word for "no value recorded": said, never printed bare.
      // A language is its code on screen with the name in the hover (Q302), like every table.
      const pairs = (obj, cell) => Object.entries(obj || {})
        .map(([k, v]) => `<span style="white-space:nowrap">${cell(k)} ${esc(fmtNum(Number(v) || 0, 0))}</span>`)
        .join(" · ");
      const langs = pairs(d.by_language, (k) => (k === "?" ? esc(t9("Unknown language")) : ooLangCell(k)));
      const types = pairs(d.by_source_type, (k) => esc(k === "?" ? t9("unknown") : k));
      el.innerHTML = head +
        `<div class="muted" style="font-size:12px;margin-top:4px">${ooLabelHtml(esc(t9("By language")), langs || "—")}</div>` +
        `<div class="muted" style="font-size:12px">${ooLabelHtml(esc(t9("By type")), types || "—")}</div>`;
    }
    async function previewTargets() {
      const el = $("sched-targets");
      try {
        _schedTargetsLast = await api("/api/scheduler/targets");
        _renderSchedTargets();
      } catch (e) { _schedTargetsLast = null; el.textContent = _failMsg("Could not preview targets: {error}", e); }
    }

    // R756: a refused start says what the network is doing NOW, read by the server from the kill switch after the refusal
    // ("Airplane mode is on, as it was before this start." or "The network stays on, ..."). Each sentence is one locale key.
    // The reason goes through t9 as well: when it is one of the route's own sentences (a Stop that landed during the start) it is a
    // key; a refusal's own words (an exception) are not, and t9 hands them back unchanged.
    function _startRefusalMsg(template, e, t9) {
      const d = e && e.detail && typeof e.detail === "object" && !Array.isArray(e.detail) ? e.detail : null;
      if (!d || !d.network) return _failMsg(template, e);
      return _failMsg(template, {message: t9(String(d.error || ""))}) + " " + t9(d.network);
    }
    async function schedulerStart() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      if (!await ensureOnline(t9("Start continuous background collection"))) return;
      try { renderSchedStatus(await api("/api/scheduler/start", {method: "POST"}));
        toast("Scheduler started."); } catch (e) { toast(_startRefusalMsg("Start failed: {error}", e, t9), "err"); }
    }
    async function schedulerStop() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      try {
        const st = await api("/api/scheduler/stop", {method: "POST"});
        renderSchedStatus(st);
        // Row 1026: the Stop goes offline; an AI install it asked to stop that is still going is said, never hidden
        if (st && st.ai_install_still_running) toast(t9("Offline for this app, but the AI install it started has not stopped yet: it may still be downloading. Check the task manager."), "err");
        else toast("Scheduler stopped.");
      } catch (e) { toast(_failMsg("Stop failed: {error}", e), "err"); }
    }
    async function schedulerRunNow() {
      const t9 = (window.OOI18N && OOI18N.t) ? OOI18N.t : ((s) => s);
      // The network question is last: a yes, or an app already online, must still hold when the request below is sent.
      if (!await arbitrate(t9("Start a collection pass (RSS, crawl, markets, watched Wikipedia pages)"))) return;
      if (!await ensureOnline(t9("Start a collection pass (RSS, crawl, markets, watched Wikipedia pages)"))) return;
      try {
        const st = await api("/api/scheduler/run-now", {method: "POST"});
        renderSchedStatus(st);
        toast(st.started ? "Scrape started — results will appear shortly." : "A run is already in progress.");
        // Poll the status a few times so the last-run summary updates without a manual refresh.
        let tries = 0;
        const poll = setInterval(async () => {
          try { const s = await api("/api/scheduler/status"); renderSchedStatus(s);
            if ((!s.active && s.last_run) || ++tries > 20) { clearInterval(poll); doSearch({refresh: true}); loadDbStats(); } }
          catch { clearInterval(poll); }
        }, 1500);
      } catch (e) { toast(_startRefusalMsg("Run now failed: {error}", e, t9), "err"); }
    }

    async function saveScheduler() {
      const body = {
        interval_minutes: $("sch-interval-row").hidden ? undefined : Number($("sch-interval").value),
        auto_run_market_rules: $("sch-market-rules") ? $("sch-market-rules").checked : undefined,
        auto_refresh_stat_subscriptions: $("sch-stat-refresh") ? $("sch-stat-refresh").checked : undefined,
        auto_import_calendars: $("sch-auto-calendars") ? $("sch-auto-calendars").checked : undefined,
        auto_track_law: $("sch-auto-law") ? $("sch-auto-law").checked : undefined,
        auto_track_signals: $("sch-auto-signals") ? $("sch-auto-signals").checked : undefined,
        crawl_max_depth: Number($("sch-depth").value),
        crawl_max_pages: Number($("sch-pages").value),
        select_languages: _csv("sch-langs"),
        select_source_types: _csv("sch-types"),
        select_tags: _csv("sch-tags"),
        export_dir: $("sch-export-dir") ? $("sch-export-dir").value.trim() : "",
      };
      // Collection speed: the slider's last stop is "Maximum" (governor mode),
      // every other stop is a download-rate target in kbps.
      if ($("sch-speed")) {
        const sv = SCHED_SPEED_STOPS[Number($("sch-speed").value)];
        if (sv === "max") { body.collect_rate_mode = "maximum"; }
        else { body.collect_rate_mode = "target"; body.collect_target_kbps = sv; }
      }
      try { applySchedConfig(await api("/api/scheduler/config", {method: "PUT", body: JSON.stringify(body)}));
        toast("Schedule saved."); previewTargets(); } catch (e) { toast(_failMsg("Save failed: {error}", e), "err"); }
    }

    // -- Markets (analysis-first dashboard) --------------------------------- //
